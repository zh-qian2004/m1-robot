"""交互脚本的协议顺序、草稿保护与隧道生命周期回归。"""
import contextlib
import copy
from datetime import datetime, timezone
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import urllib.error
import wave


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "calibrate-localization.py"
SPEC = importlib.util.spec_from_file_location("calibrate_localization_cli", SCRIPT)
CLI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLI)


class FakeClient:
    def __init__(self, drafts=None, fail_first=False):
        self.drafts = copy.deepcopy(drafts or [])
        self.collecting = None
        self.last_capture = None
        self.fail_first = fail_first
        self.calls = []
        self.starts = 0
        self.events = []
        self.commit_error = False

    def state(self):
        state = {"collecting": self.collecting is not None, "draft_templates": copy.deepcopy(self.drafts),
                 "last_capture": copy.deepcopy(self.last_capture), "can_commit": len(self.drafts) >= 3}
        if self.collecting:
            state.update(copy.deepcopy(self.collecting))
        return state

    def get(self, path):
        self.calls.append(("GET", path, None))
        if path == "/api/health":
            return {"service": "sound_localization", "status": "ok", "online": True}
        if self.collecting:
            capture = self.collecting
            self.collecting = None
            failed = self.fail_first and self.starts == 1
            self.last_capture = {**capture, "progress": 1, "status": "failed" if failed else "completed",
                                 "reason": "insufficient_speech" if failed else None,
                                 "accepted_frames": 0 if failed else 60, "rejected_frames": 2,
                                 "rejection_counts": {"not_speech": 2}}
            if not failed:
                self.drafts = [item for item in self.drafts if item["label"] != capture["label"]]
                self.drafts.append({"label": capture["label"], "azimuth_deg": capture["azimuth_deg"],
                                    "accepted_frames": 60, "delays_samples": [0.1, 0.2, 0.1]})
        return self.state()

    def post(self, path, payload=None):
        self.calls.append(("POST", path, copy.deepcopy(payload)))
        if path.endswith("/start"):
            self.events.append("start:" + payload["label"])
            self.starts += 1
            self.collecting = {**payload, "collecting": True, "status": "collecting", "progress": 0,
                               "remaining_seconds": payload["duration_seconds"],
                               "accepted_frames": 0, "rejected_frames": 0, "rejection_counts": {}}
            return self.state()
        if path.endswith("/commit"):
            self.events.append("commit")
            if self.commit_error:
                raise CLI.CalibrationError("模板无法区分")
            return {"calibration": {"calibrated": True, "scope": "front_calibration_height"}}
        raise AssertionError("不应调用其他写接口：" + path)


def templates():
    return [{"label": label, "azimuth_deg": angle, "accepted_frames": 60, "delays_samples": [1, 2, 1]}
            for label, _title, angle in CLI.POSITIONS]


class CalibrationWizardTest(unittest.TestCase):
    def wizard(self, client, answers=None, positions=None):
        messages = []
        pending = iter(answers) if answers is not None else None

        def prompt(message):
            messages.append(message)
            client.events.append("prompt:" + message)
            return next(pending) if pending is not None else ""

        def output(message):
            messages.append(message)
            client.events.append("output:" + message)

        wizard = CLI.CalibrationWizard(client, prompt=prompt, output=output,
                                       sleep=lambda seconds: client.events.append(f"sleep:{seconds}"), positions=positions)
        return wizard, messages

    def test_three_positions_start_after_readiness_and_countdown_then_commit_after_confirmation(self):
        client = FakeClient()
        wizard, messages = self.wizard(client)
        wizard.run()
        starts = [call[2] for call in client.calls if call[0] == "POST" and call[1].endswith("/start")]
        self.assertEqual(starts, [{"label": label, "azimuth_deg": angle, "duration_seconds": 8}
                                  for label, _title, angle in CLI.POSITIONS])
        for label, _title, _angle in CLI.POSITIONS:
            position = client.events.index("start:" + label)
            self.assertEqual(client.events[position - 1], "sleep:1")
            self.assertEqual(sum(event == "sleep:1" for event in client.events[:position]) % 3, 0)
            self.assertTrue(client.events[position + 1].startswith("output:现在开始连续讲话"))
        self.assertTrue(client.events[client.events.index("commit") - 1].startswith("prompt:请检查以上模板"))
        self.assertTrue(any("拒绝原因：未检测到讲话 2" in message for message in messages))
        self.assertTrue(messages[-1].startswith("标定已成功应用"))
        self.assertFalse(any(call[1].endswith("/reset") for call in client.calls))
        self.assertTrue(any("是你的右侧" in message for message in messages))
        self.assertTrue(any("暂停 Agent 对话" in message for message in messages))

    def test_progress_translates_current_diagnostic_reason_codes(self):
        wizard, messages = self.wizard(FakeClient())
        wizard.progress({"collecting": True, "rejection_counts": {"peak": 2, "stale": 3, "clip": 1}})
        self.assertIn("时差峰值不明确 2", messages[-1])
        self.assertIn("采集数据已过期 3", messages[-1])
        self.assertIn("声音削波 1", messages[-1])

    def test_failed_capture_offers_retry_and_never_commits_failed_first_attempt(self):
        client = FakeClient(fail_first=True)
        wizard, messages = self.wizard(client)
        wizard.run()
        labels = [call[2]["label"] for call in client.calls if call[1].endswith("/start")]
        self.assertEqual(labels, ["front", "front", "left", "right"])
        self.assertTrue(any("不合格" in message for message in messages))
        self.assertEqual(client.events[-2], "commit")

    def test_existing_drafts_can_all_be_kept_and_exit_without_any_write(self):
        client = FakeClient(drafts=templates())
        before = copy.deepcopy(client.drafts)
        wizard, _messages = self.wizard(client, ["", "", "", "q"])
        with self.assertRaises(CLI.UserQuit):
            wizard.run()
        self.assertEqual(client.drafts, before)
        self.assertFalse(any(call[0] == "POST" for call in client.calls))

    def test_resampling_existing_direction_reuses_its_label(self):
        drafts = templates()
        drafts[0]["label"] = "原来的正前模板"
        client = FakeClient(drafts=drafts)
        wizard, _messages = self.wizard(client, ["r", "", "", "", ""])
        wizard.run()
        starts = [call[2] for call in client.calls if call[1].endswith("/start")]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["label"], "原来的正前模板")
        self.assertEqual(len(client.drafts), 3)

    def test_existing_collection_can_be_exited_without_overwriting(self):
        client = FakeClient()
        # Keep GET from completing this other client's collection.
        state = {"collecting": True, "label": "另一个位置", "remaining_seconds": 3}
        client.get = lambda path: copy.deepcopy(state)
        wizard, messages = self.wizard(client, ["q"])
        with self.assertRaises(CLI.UserQuit):
            wizard.run()
        self.assertTrue(any("不会覆盖" in message for message in messages))
        self.assertEqual(client.calls, [])

    def test_existing_collection_waits_before_sampling(self):
        client = FakeClient(drafts=templates())
        original = client.get
        count = 0

        def get(path):
            nonlocal count
            count += 1
            if count == 1:
                return {"collecting": True, "label": "已有方向", "remaining_seconds": 1,
                        "accepted_frames": 3, "rejected_frames": 1}
            return original(path)

        client.get = get
        wizard, messages = self.wizard(client)
        wizard.run()
        self.assertTrue(any("已有方向正在采样" in message for message in messages))
        self.assertFalse(any(call[1].endswith("/start") for call in client.calls))
        self.assertIn("sleep:0.5", client.events)

    def test_commit_failure_does_not_claim_success_or_reset_draft(self):
        client = FakeClient(drafts=templates())
        client.commit_error = True
        wizard, messages = self.wizard(client)
        with self.assertRaisesRegex(CLI.CalibrationError, "无法区分"):
            wizard.run()
        self.assertFalse(any(message.startswith("标定已成功应用") for message in messages))
        self.assertEqual(len(client.drafts), 3)
        self.assertFalse(any(call[1].endswith("/reset") for call in client.calls))

    def test_right_only_preserves_front_left_and_confirms_all_three_templates_before_commit(self):
        saved = templates()[:2]
        client = FakeClient(drafts=saved)
        wizard, messages = self.wizard(client, ["", ""], positions=["right"])
        wizard.run()
        self.assertEqual([call[2]["label"] for call in client.calls if call[1].endswith("/start")], ["right"])
        self.assertEqual(client.drafts[:2], saved)
        self.assertEqual(len(client.drafts), 3)
        self.assertEqual(client.events[-2], "commit")
        confirmation = next(index for index, message in enumerate(messages) if message.startswith("请检查以上模板"))
        last_summary = max(index for index, message in enumerate(messages[:confirmation]) if message == "当前草稿模板：")
        self.assertTrue(all(any(f"  {label}：" in message for message in messages[last_summary:confirmation])
                            for label in ("front", "left", "right")))

    def test_right_only_still_requires_user_commit_confirmation(self):
        client = FakeClient(drafts=templates()[:2])
        wizard, _messages = self.wizard(client, ["", "q"], positions=["right"])
        with self.assertRaises(CLI.UserQuit):
            wizard.run()
        self.assertEqual(len(client.drafts), 3)
        self.assertFalse(any(call[1].endswith("/commit") or call[1].endswith("/reset") for call in client.calls))

    def test_right_only_with_missing_other_directions_saves_draft_and_explains_next_step(self):
        client = FakeClient()
        wizard, messages = self.wizard(client, [""], positions=["right"])
        self.assertEqual(wizard.run(), "draft_saved")
        self.assertEqual([call[2]["label"] for call in client.calls if call[1].endswith("/start")], ["right"])
        self.assertFalse(any(call[1].endswith("/commit") for call in client.calls))
        self.assertTrue(any("还缺少方向草稿：正前方、机器人左前方" in message for message in messages))
        self.assertTrue(any("--positions front left" in message for message in messages))

    def test_partial_selection_does_not_force_repeat_when_all_drafts_exist_but_service_rejects_them(self):
        client = FakeClient(drafts=templates())
        state = client.state
        client.state = lambda: {**state(), "can_commit": False}
        wizard, messages = self.wizard(client, [""], positions=["right"])
        self.assertEqual(wizard.run(), "draft_saved")
        self.assertTrue(any("三个方向草稿均存在" in message for message in messages))
        self.assertFalse(any(call[0] == "POST" for call in client.calls))


class ConnectionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        logger = CLI.SessionLog
        patch = mock.patch.object(CLI, "SessionLog", side_effect=lambda config: logger(config, base_dir=temporary.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_ssh_options_use_loopback_strict_known_host_and_only_owned_process_is_stopped(self):
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(CLI.subprocess, "Popen", return_value=process) as popen:
            with CLI.SshTunnel("192.168.137.169", "root", SCRIPT) as tunnel:
                tunnel.check()
                command = popen.call_args.args[0]
                self.assertIn("BatchMode=yes", command)
                self.assertIn("ExitOnForwardFailure=yes", command)
                self.assertIn("StrictHostKeyChecking=yes", command)
                self.assertIn("ServerAliveInterval=15", command)
                self.assertIn(f"UserKnownHostsFile={SCRIPT.resolve().as_posix()}", command)
                self.assertIn(f"127.0.0.1:{tunnel.port}:127.0.0.1:8095", command)
                self.assertEqual(command[-1], "root@192.168.137.169")
                self.assertNotIn("shell", popen.call_args.kwargs)
            process.terminate.assert_called_once()
            process.kill.assert_not_called()
            self.assertIsNone(tunnel.error_log)

    def test_ssh_force_kill_is_limited_to_owned_process_when_terminate_times_out(self):
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("ssh", 3), 0]
        with mock.patch.object(CLI.subprocess, "Popen", return_value=process):
            with CLI.SshTunnel("robot", "root"):
                pass
        process.terminate.assert_called_once()
        process.kill.assert_called_once()

    def test_unrelated_http_service_is_not_accepted_as_ready(self):
        client = mock.Mock()
        client.get.return_value = {"status": "ok", "service": "dashboard", "online": True}
        with self.assertRaisesRegex(CLI.CalibrationError, "不是三麦"):
            CLI.wait_ready(client)
        client.get.assert_called_once_with("/api/health")

    def test_http_error_preserves_server_message(self):
        client = CLI.HttpClient("http://127.0.0.1:1")
        client.opener = mock.Mock()
        client.opener.open.side_effect = urllib.error.HTTPError("http://local", 409, "", {},
            io.BytesIO('{"error":{"code":"calibration_busy","message":"正在采集"}}'.encode("utf-8")))
        with self.assertRaisesRegex(CLI.CalibrationError, "409.*正在采集"):
            client.post(CLI.CALIBRATION + "/start", {"label": "front"})

    def test_url_mode_creates_no_tunnel_and_ctrl_c_preserves_state(self):
        client = FakeClient()
        with mock.patch.object(CLI, "SshTunnel") as tunnel, \
                mock.patch.object(CLI, "HttpClient", return_value=client), \
                mock.patch.object(CLI.CalibrationWizard, "run", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(CLI.main(["--url", "http://127.0.0.1:18095"]), 130)
        tunnel.assert_not_called()
        self.assertIn("草稿和已生效标定保持原样", output.getvalue())
        self.assertFalse(any(call[0] == "POST" for call in client.calls))

    def test_ctrl_c_closes_created_tunnel(self):
        tunnel = mock.MagicMock()
        tunnel.__enter__.return_value = tunnel
        tunnel.url = "http://127.0.0.1:12345"
        with mock.patch.object(CLI, "SshTunnel", return_value=tunnel), \
                mock.patch.object(CLI, "HttpClient", return_value=FakeClient()), \
                mock.patch.object(CLI.CalibrationWizard, "run", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(CLI.main(["--host", "192.168.137.169"]), 130)
        tunnel.__exit__.assert_called_once()

    def test_argument_defaults_and_invalid_duration(self):
        args = CLI.parse_args([])
        self.assertEqual(args.duration, 8)
        self.assertEqual(args.host, "192.168.137.169")
        expected = SCRIPT.resolve().parents[2] / ".tools" / "robot_known_hosts"
        if expected.is_file():
            self.assertEqual(Path(args.known_hosts), expected)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            CLI.parse_args(["--duration", "nan"])

    def test_diagnostic_flag_dispatches_read_only_wizard(self):
        with mock.patch.object(CLI, "HttpClient", return_value=FakeClient()), \
                mock.patch.object(CLI.DiagnosticWizard, "run") as diagnostic, \
                mock.patch.object(CLI.CalibrationWizard, "run") as calibration, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(CLI.main(["--url", "http://127.0.0.1:18095", "--diagnostic"]), 0)
        diagnostic.assert_called_once()
        calibration.assert_not_called()
        self.assertIn("本机会话日志：", output.getvalue())

    def test_raw_flag_requires_diagnostic_and_limits_duration(self):
        for args in (["--record-raw"], ["--diagnostic", "--record-raw", "--duration", "13"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                CLI.parse_args(args)
        with mock.patch.object(CLI, "HttpClient", return_value=FakeClient()), \
                mock.patch.object(CLI.RawDiagnosticWizard, "run") as raw, \
                mock.patch.object(CLI.DiagnosticWizard, "run") as diagnostic, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(CLI.main(["--url", "http://127.0.0.1:18095", "--diagnostic", "--record-raw"]), 0)
        raw.assert_called_once()
        diagnostic.assert_not_called()

    def test_positions_validation_and_draft_saved_session_outcome(self):
        self.assertEqual(CLI.parse_args([]).positions, ["front", "left", "right"])
        self.assertEqual(CLI.parse_args(["--positions", "right"]).positions, ["right"])
        for args in (["--positions", "right", "right"], ["--diagnostic", "--positions", "right"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                CLI.parse_args(args)
        with mock.patch.object(CLI, "HttpClient", return_value=FakeClient()), \
                mock.patch.object(CLI.CalibrationWizard, "run", return_value="draft_saved"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(CLI.main(["--url", "http://127.0.0.1:18095", "--positions", "right"]), 0)
        path = next(line.split("：", 1)[1] for line in output.getvalue().splitlines() if line.startswith("本机会话日志："))
        manifest = json.loads((Path(path) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "draft_saved")
        self.assertEqual(manifest["config"]["positions"], ["right"])

    def test_verify_arguments_are_independent_and_metadata_only_by_default(self):
        args = CLI.parse_args(["--verify"])
        self.assertFalse(args.record_raw)
        self.assertEqual(args.repeats, 2)
        self.assertEqual(args.positions, ["front", "left", "right"])
        args = CLI.parse_args(["--verify", "--positions", "right", "--repeats", "3", "--record-raw"])
        self.assertTrue(args.record_raw)
        self.assertEqual(args.positions, ["right"])
        for args in (["--verify", "--diagnostic"], ["--repeats", "2"], ["--verify", "--repeats", "1"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                CLI.parse_args(args)
        with mock.patch.object(CLI, "HttpClient", return_value=FakeClient()), \
                mock.patch.object(CLI.VerificationWizard, "run") as verify, \
                mock.patch.object(CLI.CalibrationWizard, "run") as calibration, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(CLI.main(["--url", "http://127.0.0.1:18095", "--verify"]), 0)
        verify.assert_called_once()
        calibration.assert_not_called()


class SessionLogTest(unittest.TestCase):
    def test_retry_history_survives_service_last_capture_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({"duration_seconds": 8}, base_dir=directory)
            underlying = FakeClient(fail_first=True)
            client = CLI.RecordingClient(underlying, session)
            wizard = CLI.CalibrationWizard(client, prompt=lambda _message: "", output=lambda _text: None,
                                           sleep=lambda _seconds: None, session=session)
            wizard.run()
            session.finish("completed", 0)
            records = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            captures = [entry for entry in records if entry["event"] == "sample_result"]
            self.assertEqual([entry["label"] for entry in captures], ["front", "front", "left", "right"])
            self.assertEqual([entry["service"]["last_capture"]["status"] for entry in captures],
                             ["failed", "completed", "completed", "completed"])
            self.assertEqual(captures[0]["service"]["last_capture"]["rejection_counts"], {"not_speech": 2})
            self.assertTrue(all(entry["utc"].endswith("Z") for entry in records))
            manifest = json.loads((session.path / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "completed")
            self.assertFalse(manifest["audio_recorded"])
            self.assertEqual(manifest["mode"], "metadata")

    def test_metadata_summary_keeps_diagnostics_but_excludes_audio_and_samples(self):
        value = {"label": "front", "status": "failed", "pcm": "secret audio", "samples": [1] * 500,
                 "diagnostics_summary": {"snr_db": {"mean": 9, "min": 2, "max": 13, "frames": 25}},
                 "last_capture": {"reason": "insufficient_speech", "raw_audio": "secret audio", "rejected_frames": 20},
                 "capture": {"online": True, "audio_data": "secret audio"}}
        result = CLI.service_summary(value)
        self.assertEqual(result["diagnostics_summary"]["snr_db"]["mean"], 9)
        self.assertEqual(result["last_capture"]["rejected_frames"], 20)
        self.assertNotIn("secret audio", json.dumps(result))
        self.assertNotIn("samples", result)

    def test_utc_session_directories_do_not_overwrite_when_timestamp_collides(self):
        instant = datetime(2026, 11, 15, 1, 2, 3, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            first = CLI.SessionLog({}, base_dir=directory, utc_now=lambda: instant)
            second = CLI.SessionLog({}, base_dir=directory, utc_now=lambda: instant)
            self.assertNotEqual(first.path, second.path)
            self.assertTrue(first.path.name.startswith("20261115T010203"))
            second.finish("interrupted", 130)
            result = json.loads((second.path / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(result["exit_code"], 130)
            self.assertEqual(result["status"], "interrupted")

    def test_http_failure_is_logged_before_error_is_reraised(self):
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({}, base_dir=directory)
            session.current_label = "left"
            underlying = mock.Mock()
            underlying.post.side_effect = CLI.CalibrationError("机器人正在播放")
            client = CLI.RecordingClient(underlying, session)
            with self.assertRaisesRegex(CLI.CalibrationError, "正在播放"):
                client.post(CLI.CALIBRATION + "/start", {"label": "left", "duration_seconds": 8})
            records = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(records[-1]["event"], "api_error")
            self.assertEqual(records[-1]["label"], "left")
            self.assertIn("正在播放", records[-1]["error"])


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class DiagnosticTest(unittest.TestCase):
    def test_full_analysis_window_and_explicit_end_age_drive_phase_boundaries(self):
        client = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({}, base_dir=directory)
            wizard = CLI.DiagnosticWizard(client, session)
            totals = {"polls": 0, "unique_observations": 0, "within_phase": 0, "duplicates": 0, "excluded": 0}
            base = {"pid": 3, "online": True, "observation_reference": "window_end", "observation_age_ms": 999,
                    "window_end_age_ms": 10, "window_centre_age_ms": 170, "window_start_age_ms": 330,
                    "analysis_window_ms": 320, "analysis_window_frames": 5120, "analysis_window_chunks": 5,
                    "analysis_window": {"start_mono": 1, "end_mono": 1.32, "span_ms": 320},
                    "capture": {"sample_rate": 16000, "chunk_frames": 1024}}
            wizard.observe("front", {**base, "metrics": {"processed_chunks": 1}}, .3, .31, 0, 1, totals)
            wizard.observe("front", {**base, "metrics": {"processed_chunks": 2}}, .5, .51, 0, 1, totals)
            records = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            snapshots = [entry for entry in records if entry["event"] == "diagnostic_snapshot"]
            self.assertEqual([entry["timing"]["classification"] for entry in snapshots], ["boundary_old", "within_phase"])
            self.assertEqual(snapshots[0]["timing"]["frame_duration_ms"], 320)
            self.assertEqual(snapshots[0]["timing"]["frame_duration_basis"], "analysis_window_ms")
            self.assertEqual(snapshots[1]["timing"]["age_basis"], "window_end_age_ms")
            self.assertEqual(snapshots[1]["timing"]["observation_age_ms"], 10)
            self.assertEqual(snapshots[1]["snapshot"]["analysis_window"]["span_ms"], 320)
            self.assertEqual(totals["within_phase"], 1)

    def test_warmup_and_unknown_centre_reference_are_excluded_from_phase_observations(self):
        client = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({}, base_dir=directory)
            wizard = CLI.DiagnosticWizard(client, session)
            totals = {"polls": 0, "unique_observations": 0, "within_phase": 0, "duplicates": 0, "excluded": 0}
            base = {"pid": 3, "online": True, "analysis_window_ms": 320, "observation_age_ms": 10}
            for count, extra in enumerate([{"warmup": True}, {"dsp_reason": "warming_up"},
                                           {"observation_reference": "window_centre"}], 1):
                wizard.observe("front", {**base, **extra, "metrics": {"processed_chunks": count}},
                               .5, .51, 0, 1, totals)
            records = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([entry["timing"]["classification"] for entry in records if entry["event"] == "diagnostic_snapshot"],
                             ["warmup", "warmup", "timing_unknown"])
            self.assertEqual(totals["within_phase"], 0)

    def test_polling_deduplicates_and_marks_boundary_stale_and_unknown_observations(self):
        clock = FakeClock()
        values = iter([(10, 0), (10, 0), (11, 40), (12, 600), (13, None)])

        def get(path):
            self.assertEqual(path, "/api/audio/localization")
            count, age = next(values)
            return {"pid": 123, "online": True, "observation_age_ms": age,
                    "age_ms": 10000, "metrics": {"processed_chunks": count},
                    "capture": {"sample_rate": 16000, "chunk_frames": 1024},
                    "speech_band_level_db": -53, "snr_db": 9, "dsp_reason": "low_snr",
                    "channel_levels_db": [-50, -51, -52], "raw_tdoa_samples": [1, 2, 1],
                    "raw_pcm": "must not be saved", "nested": {"audio_base64": "must not be saved"}}

        client = mock.Mock()
        client.get.side_effect = get
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({}, base_dir=directory)
            wizard = CLI.DiagnosticWizard(client, session, prompt=lambda _message: "", output=lambda _text: None,
                                          sleep=clock.sleep, clock=clock)
            wizard.phase("front", "正前讲话", 0.5)
            records = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            snapshots = [entry for entry in records if entry["event"] == "diagnostic_snapshot"]
            self.assertEqual([entry["timing"]["classification"] for entry in snapshots],
                             ["boundary_old", "within_phase", "stale", "timing_unknown"])
            self.assertEqual(len([entry for entry in records if entry["event"] == "diagnostic_poll"]), 1)
            self.assertEqual(snapshots[1]["snapshot"]["speech_band_level_db"], -53)
            self.assertEqual(snapshots[1]["snapshot"]["raw_tdoa_samples"], [1, 2, 1])
            # last_valid 的 age_ms 很大，不可替代当前观测年龄来判断边界。
            self.assertEqual(snapshots[1]["timing"]["age_ms"], 10000)
            self.assertEqual(snapshots[1]["timing"]["observation_age_ms"], 40)
            self.assertTrue(all(entry["phase"] == "front" and entry["label"] == "front" for entry in snapshots))
            self.assertNotIn("must not be saved", json.dumps(records))
            self.assertEqual(records[-1]["unique_observations"], 4)
            self.assertEqual(records[-1]["within_phase"], 1)
            self.assertEqual(records[-1]["duplicates"], 1)
        client.post.assert_not_called()

    def test_three_phase_protocol_is_read_only_and_uses_requested_speech_duration(self):
        clock = FakeClock()
        count = 0

        def get(path):
            nonlocal count
            self.assertEqual(path, "/api/audio/localization")
            count += 1
            return {"pid": 1, "online": True, "metrics": {"processed_chunks": count},
                    "observation_age_ms": 5, "capture": {"sample_rate": 16000, "chunk_frames": 1024}}

        client = mock.Mock()
        client.get.side_effect = get
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({}, base_dir=directory)
            wizard = CLI.DiagnosticWizard(client, session, duration=1, prompt=lambda _message: "",
                                          output=lambda _text: None, sleep=clock.sleep, clock=clock)
            wizard.run()
            records = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            started = [entry for entry in records if entry["event"] == "phase_started"]
            self.assertEqual([(entry["phase"], entry["duration_seconds"]) for entry in started],
                             [("silence", 5), ("front", 1), ("left", 1)])
            self.assertAlmostEqual(clock(), 9 + 5 + 1 + 1)
        client.post.assert_not_called()

    def test_unknown_counter_is_never_counted_as_a_new_observation(self):
        clock = FakeClock()
        client = mock.Mock()
        client.get.return_value = {"online": True, "observation_age_ms": 0,
                                   "capture": {"sample_rate": 16000, "chunk_frames": 1024}}
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({}, base_dir=directory)
            wizard = CLI.DiagnosticWizard(client, session, prompt=lambda _message: "", output=lambda _text: None,
                                          sleep=clock.sleep, clock=clock)
            wizard.phase("silence", "静默", 0.1)
            records = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(records[-1]["unique_observations"], 0)
            self.assertEqual(records[-1]["within_phase"], 0)
            self.assertEqual(next(entry for entry in records if entry["event"] == "diagnostic_snapshot")
                             ["timing"]["classification"], "counter_unknown")


class FakeRawClient:
    def __init__(self):
        self.calls, self.events, self.recordings = [], [], {}
        self.snapshot_counter = 0
        self.bad_wav = False
        self.frozen = False
        self.snapshot_error = False
        self.fail_recording = False

    def post(self, path, payload):
        self.calls.append(("POST", path, copy.deepcopy(payload)))
        if path != "/api/audio/localization/recording/start":
            raise AssertionError("不允许调用标定或其他写接口")
        self.events.append("start:" + payload["label"])
        recording_id = str(len(self.recordings) + 1).zfill(32)
        state = {"id": recording_id, "status": "recording", "label": payload["label"],
                 "duration_seconds": payload["duration_seconds"], "target_frames": round(payload["duration_seconds"] * 16000),
                 "recorded_frames": 0, "remaining_seconds": payload["duration_seconds"], "progress": 0,
                 "format": {"sample_rate": 16000, "channels": 6, "sample_width_bytes": 2, "sample_format": "s16le",
                            "channel_indices": [0, 1, 2, 3, 4, 5]},
                 "metadata": {"first_sequence": 12, "sequence_gaps": 0, "queue_overruns": 0,
                              "requested_at_utc": "2026-11-14T10:00:00Z"}}
        self.recordings[recording_id] = {"state": state, "step": 0}
        return copy.deepcopy(state)

    def get(self, path):
        self.calls.append(("GET", path, None))
        if path == "/api/audio/localization":
            if self.snapshot_error:
                raise CLI.CalibrationError("状态暂不可用")
            self.snapshot_counter += 1
            return {"pid": 3, "online": True, "observation_age_ms": 5,
                    "metrics": {"processed_chunks": self.snapshot_counter},
                    "capture": {"sample_rate": 16000, "chunk_frames": 1024}, "snr_db": 8}
        recording = self.recordings[path.rsplit("/", 1)[-1]]
        state = recording["state"]
        recording["step"] += 1
        if self.fail_recording:
            state.update(status="failed", error="录制输入中断")
        elif not self.frozen:
            step = recording["step"]
            state.update(status="recording" if step == 1 else "writing" if step == 2 else "completed",
                         recorded_frames=state["target_frames"] // 2 if step == 1 else state["target_frames"],
                         remaining_seconds=state["duration_seconds"] / 2 if step == 1 else 0,
                         progress=0.5 if step == 1 else 1)
        self.events.append(f"state:{state['label']}:{state['status']}")
        return copy.deepcopy(state)

    def download(self, path, destination, max_bytes):
        self.calls.append(("DOWNLOAD", path, str(destination)))
        state = self.recordings[path.split("/")[-2]]["state"]
        assert state["status"] == "completed"
        self.events.append("download:" + state["label"])
        with wave.open(str(destination), "wb") as writer:
            channels = 1 if self.bad_wav else 6
            writer.setnchannels(channels)
            writer.setsampwidth(2)
            writer.setframerate(16000)
            writer.writeframes(b"\0" * state["target_frames"] * channels * 2)
        return Path(destination).stat().st_size


class FakeVerificationClient(FakeRawClient):
    def snapshot(self):
        model = {"templates": templates(), "noise_profile_id": "noise-sha", "processing_version": "chunks=5:v1"}
        return {"pid": 3, "online": True, "valid": True, "label": "front", "azimuth_deg": 0,
                "observation_age_ms": 5, "window_end_age_ms": 5, "analysis_window_ms": 64,
                "measurement_age_ms": 5, "metrics": {"processed_chunks": self.snapshot_counter},
                "noise_profile_id": "noise-sha", "processing_version": "chunks=5:v1",
                "runtime_policy": {"temporal_policy": "temporal-hit-v1", "temporal_confirmation_frames": 2,
                                   "recent_observation_max_age_ms": 3000, "stale_after_ms": 500},
                "calibration": {"calibrated": True, "active_model": model},
                "candidate_label": "left", "recent_observation": {"available": True, "label": "right",
                    "azimuth_deg": -45, "age_ms": 1000, "max_age_ms": 3000}}

    def get(self, path):
        if path == "/api/audio/localization":
            self.calls.append(("GET", path, None))
            self.snapshot_counter += 1
            return self.snapshot()
        return super().get(path)


class VerificationTest(unittest.TestCase):
    def test_v3_reference_without_templates_freezes_file_hash_and_estimator(self):
        value = FakeVerificationClient().snapshot()
        value["calibration"]["active_model"] = {
            "schema": "m1-localization-calibration/v3", "mode": "empirical_cross_spectrum",
            "fingerprint_file": "data/localization-steering-fingerprint.json",
            "fingerprint_sha256": "a" * 64, "angles_deg": list(range(-180, 180, 30)),
        }
        value["estimator_version"] = "cross-spectrum-fingerprint-v2:chunks=12:step=1:interp=16"
        identity, model = CLI.VerificationWizard.fingerprint(value)
        self.assertNotIn("templates", model)
        self.assertEqual(identity["fingerprint_sha256"], "a" * 64)
        self.assertEqual(identity["estimator_version"], value["estimator_version"])
        changed = copy.deepcopy(value)
        changed["calibration"]["active_model"]["fingerprint_sha256"] = "b" * 64
        self.assertNotEqual(identity["fixed_sha256"], CLI.VerificationWizard.fingerprint(changed)[0]["fixed_sha256"])
        changed = copy.deepcopy(value)
        changed["estimator_version"] = "cross-spectrum-fingerprint-v2:chunks=8:step=1:interp=16"
        self.assertNotEqual(identity["fixed_sha256"], CLI.VerificationWizard.fingerprint(changed)[0]["fixed_sha256"])

    def test_v3_reference_rejects_missing_identity_instead_of_accepting_templates(self):
        value = FakeVerificationClient().snapshot()
        model = {"schema": "m1-localization-calibration/v3", "mode": "empirical_cross_spectrum",
                 "fingerprint_file": "data/localization-steering-fingerprint.json",
                 "fingerprint_sha256": "a" * 64, "angles_deg": [-180, 0], "templates": templates()}
        value["estimator_version"] = "cross-spectrum-fingerprint-v2:chunks=12:step=1:interp=16"
        for field, invalid in (("fingerprint_sha256", "missing"), ("angles_deg", []),
                               ("angles_deg", [True, 0]), ("angles_deg", [0, 0]),
                               ("mode", "unknown"), ("fingerprint_file", "../other.json")):
            with self.subTest(field=field, invalid=invalid):
                value["calibration"]["active_model"] = {**model, field: invalid}
                with self.assertRaises(CLI.CalibrationError):
                    CLI.VerificationWizard.fingerprint(value)
        value["calibration"]["active_model"] = model
        value.pop("estimator_version")
        with self.assertRaises(CLI.CalibrationError):
            CLI.VerificationWizard.fingerprint(value)

    def test_runtime_policy_change_invalidates_frozen_version(self):
        client = FakeVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({"verify": True}, base_dir=directory)
            wizard = CLI.VerificationWizard(client, session)
            value = client.snapshot()
            wizard.frozen, _model = wizard.fingerprint(value)
            self.assertEqual(wizard.frozen["runtime_policy"]["temporal_confirmation_frames"], 2)
            value["runtime_policy"]["temporal_confirmation_frames"] = 3
            with self.assertRaisesRegex(CLI.CalibrationError, "运行策略.*发生变化"):
                wizard.check_version(value)
            self.assertFalse(wizard.version_consistent)

    def test_legacy_policy_is_saved_as_null_with_one_clear_warning(self):
        client = FakeVerificationClient()
        snapshot = client.snapshot

        def legacy_snapshot():
            value = snapshot()
            value.pop("runtime_policy")
            return value

        client.snapshot = legacy_snapshot
        clock = FakeClock()
        messages = []
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({"verify": True}, base_dir=directory)
            wizard = CLI.VerificationWizard(client, session, duration=1, positions=["front"], repeats=2,
                prompt=lambda _message: "", output=messages.append, sleep=clock.sleep, clock=clock)
            wizard.run()
            frozen = json.loads((session.path / "verification-version.json").read_text(encoding="utf-8"))
            self.assertIsNone(frozen["identity"]["runtime_policy"])
            self.assertEqual(sum("未提供运行策略" in message for message in messages), 1)

    def test_metadata_verification_freezes_versions_and_reports_independent_positive_negative_trials(self):
        client = FakeVerificationClient()
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({"verify": True}, base_dir=directory)
            wizard = CLI.VerificationWizard(client, session, duration=1, positions=["front"], repeats=2,
                prompt=lambda _message: "", output=lambda _message: None, sleep=clock.sleep, clock=clock)
            wizard.run()
            report = json.loads((session.path / "verification-summary.json").read_text(encoding="utf-8"))
            frozen = json.loads((session.path / "verification-version.json").read_text(encoding="utf-8"))
            self.assertTrue(report["completed"])
            self.assertTrue(report["version_consistent"])
            self.assertEqual(report["positive_trials_completed"], 2)
            self.assertEqual(report["negative_trials_completed"], 2)
            self.assertEqual(report["no_output_rate"], 0)
            self.assertEqual(report["silence_false_output_rate"], 1)
            self.assertEqual(report["recent_held_wrong_direction_rate"], 1)
            self.assertEqual(report["confusion"]["candidate"]["front"]["left"], report["positive_windows"])
            self.assertTrue(all(item["first_reliable_ms"] > 0 for item in report["trials"] if item["expected"] == "front"))
            self.assertEqual(report["fixed_version"]["fixed_sha256"], frozen["identity"]["fixed_sha256"])
            self.assertEqual(frozen["identity"]["runtime_policy"]["recent_observation_max_age_ms"], 3000)
            self.assertFalse(report["training_allowed"])
            self.assertFalse(session.manifest["audio_recorded"])
            self.assertEqual(session.manifest["mode"], "verification_metadata")
            self.assertFalse(any(call[0] in ("POST", "DOWNLOAD") for call in client.calls))

    def test_candidate_recent_and_stale_measurement_never_replace_direct_output(self):
        client = FakeVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({"verify": True}, base_dir=directory)
            wizard = CLI.VerificationWizard(client, session, positions=["front"])
            base = client.snapshot()
            wizard.frozen, _model = wizard.fingerprint(base)
            wizard.labels = {"front": "front", "left": "left", "right": "right"}
            trial = {"phase": "front_01", "expected": "front", "status": "completed", "repeat": 1,
                     "eligible_windows": 0, "first_reliable_ms": None, "first_correct_ms": None,
                     **{kind: {label: 0 for label in ("front", "left", "right", "none")} for kind in ("direct", "candidate", "held")}}
            wizard.current_trial = trial
            wizard.trials.append(trial)
            totals = {"polls": 0, "unique_observations": 0, "within_phase": 0, "duplicates": 0, "excluded": 0}
            for count, extra in enumerate(({}, {"valid": False}, {"measurement_age_ms": 900}, {"warmup": True}), 1):
                value = {**base, **extra, "metrics": {"processed_chunks": count}}
                wizard.observe("front_01", value, .5, .51, 0, 1, totals)
            report = wizard.report(True)
            self.assertEqual(report["positive_windows"], 3)
            self.assertEqual(report["no_output_rate"], 2 / 3)
            self.assertEqual(report["confusion"]["direct"]["front"], {"front": 1, "left": 0, "right": 0, "none": 2})
            self.assertEqual(report["confusion"]["held"]["front"]["right"], 3)
            self.assertEqual(report["confusion"]["candidate"]["front"]["left"], 3)
            self.assertEqual(report["recent_held_age_ms"]["mean"], 1000)

    def test_version_change_stops_evaluation_before_mixing_new_model(self):
        client = FakeVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({"verify": True}, base_dir=directory)
            wizard = CLI.VerificationWizard(client, session)
            value = client.snapshot()
            wizard.frozen, _model = wizard.fingerprint(value)
            value["calibration"]["active_model"]["templates"][0]["azimuth_deg"] = 10
            with self.assertRaisesRegex(CLI.CalibrationError, "发生变化"):
                wizard.check_version(value)
            self.assertFalse(wizard.version_consistent)

    def test_cancelled_verify_writes_partial_report_without_training_or_recording(self):
        client = FakeVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({"verify": True}, base_dir=directory)
            wizard = CLI.VerificationWizard(client, session, prompt=lambda _message: "q", output=lambda _message: None)
            with self.assertRaises(CLI.UserQuit):
                wizard.run()
            report = json.loads((session.path / "verification-summary.json").read_text(encoding="utf-8"))
            self.assertFalse(report["completed"])
            self.assertIsNone(report["no_output_rate"])
            self.assertFalse(any(call[0] in ("POST", "DOWNLOAD") for call in client.calls))

    def test_raw_verify_keeps_replayable_repeats_and_separate_silent_negative_labels(self):
        client = FakeVerificationClient()
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({"verify": True, "record_raw": True}, base_dir=directory)
            wizard = CLI.VerificationWizard(client, session, duration=1, positions=["right"], repeats=2, record_raw=True,
                prompt=lambda _message: "", output=lambda _message: None, sleep=clock.sleep, clock=clock)
            wizard.run()
            expected = ["silence_pre", "right_01", "right_02", "silence_post"]
            self.assertEqual([call[2]["label"] for call in client.calls if call[0] == "POST"], expected)
            self.assertTrue(all((session.path / f"{phase}.wav").exists() and (session.path / f"{phase}.json").exists()
                                for phase in expected))
            metadata = json.loads((session.path / "right_01.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["dataset_role"], "verification_only")
            self.assertFalse(metadata["training_allowed"])
            self.assertEqual(metadata["expected_label"], "right")
            self.assertTrue(session.manifest["audio_recorded"])
            self.assertFalse(any("calibration" in call[1] for call in client.calls))


class ReviewVerificationClient(FakeVerificationClient):
    """给每段保留至少一个完整窗，便于验证撤回会实际减少汇总样本。"""
    def __init__(self):
        super().__init__()
        self.confirmation_frames = 2

    def snapshot(self):
        value = super().snapshot()
        value["runtime_policy"]["temporal_confirmation_frames"] = self.confirmation_frames
        return value

    def get(self, path):
        value = super().get(path)
        if path.startswith("/api/audio/localization/recording/") and not path.endswith("/audio") and value["status"] == "writing":
            state = self.recordings[value["id"]]["state"]
            state.update(status="recording", recorded_frames=state["target_frames"] * 3 // 4,
                         remaining_seconds=state["duration_seconds"] / 4, progress=.75)
            return copy.deepcopy(state)
        return value


class VerificationReviewTest(unittest.TestCase):
    def make_wizard(self, directory, client, answers):
        clock = FakeClock()
        session = CLI.SessionLog({"verify": True, "record_raw": True}, base_dir=directory)
        pending = iter(answers)
        messages = []

        def prompt(message):
            messages.append(message)
            answer = next(pending, "")
            if isinstance(answer, BaseException):
                raise answer
            return answer() if callable(answer) else answer

        wizard = CLI.VerificationWizard(CLI.RecordingClient(client, session), session, duration=1,
            positions=["front"], repeats=2, record_raw=True, prompt=prompt, output=messages.append,
            sleep=clock.sleep, clock=clock)
        return wizard, session, messages, clock

    @staticmethod
    def report(session):
        return json.loads((session.path / "verification-summary.json").read_text(encoding="utf-8"))

    def assert_only_confirmed_trials_are_counted(self, report):
        included = [trial for trial in report["trials"] if trial["status"] == "completed"]
        self.assertTrue(all(trial["included_in_statistics"] == (trial["status"] == "completed")
                            for trial in report["trials"]))
        for expected, key in (("silence", "negative_windows"), ("front", "positive_windows")):
            self.assertEqual(report[key], sum(trial["eligible_windows"] for trial in included if trial["expected"] == expected))
        self.assertEqual(report["confusion"]["direct"]["silence"]["front"],
                         sum(trial["direct"]["front"] for trial in included if trial["expected"] == "silence"))
        self.assertEqual(report["confusion"]["direct"]["front"]["front"],
                         sum(trial["direct"]["front"] for trial in included if trial["expected"] == "front"))

    def test_retry_withdraws_only_current_attempt_and_keeps_old_audio_and_events(self):
        client = ReviewVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages, _clock = self.make_wizard(directory, client, ["", "r"])
            wizard.run()
            report = self.report(session)
            attempts = [trial for trial in report["trials"] if trial["phase"] == "silence_pre"]
            self.assertEqual([trial["attempt"] for trial in attempts], [1, 2])
            self.assertEqual([trial["status"] for trial in attempts], ["withdrawn", "completed"])
            self.assertGreater(attempts[0]["eligible_windows"], 0)
            self.assertEqual([trial["capture_phase"] for trial in attempts], ["silence_pre", "silence_pre__attempt02"])
            for attempt in attempts:
                phase = attempt["capture_phase"]
                self.assertTrue((session.path / f"{phase}.wav").is_file())
                metadata = json.loads((session.path / f"{phase}.json").read_text(encoding="utf-8"))
                self.assertEqual(metadata["logical_phase"], "silence_pre")
                self.assertEqual(metadata["attempt"], attempt["attempt"])
                self.assertEqual(metadata["attempt_status"], attempt["status"])
                self.assertEqual(metadata["included_in_statistics"], attempt["status"] == "completed")
                self.assertFalse(metadata["training_allowed"])
            self.assertEqual(report["withdrawn_attempts"], 1)
            self.assertEqual(report["negative_trials_completed"], 2)
            self.assertEqual(report["positive_trials_completed"], 2)
            self.assert_only_confirmed_trials_are_counted(report)
            manifest = json.loads((session.path / "manifest.json").read_text(encoding="utf-8"))
            recordings = [item for item in manifest["recordings"] if item["logical_phase"] == "silence_pre"]
            self.assertEqual([item["attempt_status"] for item in recordings], ["withdrawn", "completed"])
            self.assertEqual([item["included_in_statistics"] for item in recordings], [False, True])
            events = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len([item for item in events if item["event"] == "recording_downloaded"]), 5)

    def test_back_after_recording_withdraws_current_and_previous_phase_from_both_confusions(self):
        client = ReviewVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages, _clock = self.make_wizard(directory, client, ["", "", "", "b"])
            wizard.run()
            report = self.report(session)
            withdrawn = [trial for trial in report["trials"] if trial["status"] == "withdrawn"]
            self.assertEqual([trial["phase"] for trial in withdrawn], ["silence_pre", "front_01"])
            self.assertTrue(all(trial["eligible_windows"] > 0 for trial in withdrawn))
            self.assertEqual(report["withdrawn_attempts"], 2)
            self.assertTrue(report["completed"])
            self.assertEqual(report["positive_trials_completed"], 2)
            self.assertEqual(report["negative_trials_completed"], 2)
            self.assert_only_confirmed_trials_are_counted(report)
            captures = [call[2]["label"] for call in client.calls if call[0] == "POST"]
            self.assertEqual(captures, ["silence_pre", "front_01", "silence_pre__attempt02",
                                       "front_01__attempt02", "front_02", "silence_post"])
            self.assertTrue(all((session.path / f"{trial['capture_phase']}.wav").exists() for trial in report["trials"]))

    def test_back_before_recording_returns_to_previous_without_starting_current(self):
        client = ReviewVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages, _clock = self.make_wizard(directory, client, ["", "", "b"])
            wizard.run()
            report = self.report(session)
            starts = [call[2]["label"] for call in client.calls if call[0] == "POST"]
            self.assertEqual([label.split("__attempt")[0] for label in starts],
                             ["silence_pre", "silence_pre", "front_01", "front_02", "silence_post"])
            self.assertFalse((session.path / "front_01.wav").exists())
            self.assert_only_confirmed_trials_are_counted(report)
            self.assertFalse(any("calibration" in call[1] for call in client.calls))

    def test_back_at_first_phase_does_not_count_down_or_start_recording(self):
        client = ReviewVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, messages, clock = self.make_wizard(directory, client, ["b", "q"])
            with self.assertRaises(CLI.UserQuit):
                wizard.run()
            self.assertEqual(clock(), 0)
            self.assertFalse(any(call[0] in ("POST", "DOWNLOAD") for call in client.calls))
            self.assertTrue(any("第一阶段" in message or "首段" in message or "上一段" in message for message in messages))
            report = self.report(session)
            self.assertEqual(report["positive_windows"], 0)
            self.assertEqual(report["negative_windows"], 0)

    def test_quit_or_interrupt_after_recording_keeps_unconfirmed_audio_out_of_summary(self):
        for decision in ("q", KeyboardInterrupt()):
            with self.subTest(decision=type(decision).__name__):
                client = ReviewVerificationClient()
                with tempfile.TemporaryDirectory() as directory:
                    wizard, session, _messages, _clock = self.make_wizard(directory, client, ["", decision])
                    expected_error = KeyboardInterrupt if isinstance(decision, KeyboardInterrupt) else CLI.UserQuit
                    with self.assertRaises(expected_error):
                        wizard.run()
                    report = self.report(session)
                    self.assertFalse(report["completed"])
                    self.assertGreater(report["trials"][0]["eligible_windows"], 0)
                    self.assertEqual(report["trials"][0]["status"], "recorded")
                    self.assertFalse(report["trials"][0]["included_in_statistics"])
                    self.assertEqual(report["negative_windows"], 0)
                    self.assertEqual(report["positive_windows"], 0)
                    self.assertTrue((session.path / "silence_pre.wav").is_file())
                    self.assertTrue(session.manifest["audio_recorded"])
                    self.assert_only_confirmed_trials_are_counted(report)

    def test_last_phase_requires_confirmation_before_verification_is_complete(self):
        client = ReviewVerificationClient()
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages, _clock = self.make_wizard(directory, client, [""] * 7 + ["q"])
            with self.assertRaises(CLI.UserQuit):
                wizard.run()
            report = self.report(session)
            self.assertFalse(report["completed"])
            self.assertEqual(report["positive_trials_completed"], 2)
            self.assertEqual(report["negative_trials_completed"], 1)
            self.assertEqual(report["trials"][-1]["phase"], "silence_post")
            self.assertEqual(report["trials"][-1]["status"], "recorded")
            self.assertFalse(report["trials"][-1]["included_in_statistics"])
            self.assertTrue((session.path / "silence_post.wav").is_file())
            self.assert_only_confirmed_trials_are_counted(report)

    def test_version_change_while_waiting_for_confirmation_invalidates_current_attempt(self):
        client = ReviewVerificationClient()

        def change_policy():
            client.confirmation_frames = 3
            return ""

        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages, _clock = self.make_wizard(directory, client, ["", change_policy])
            with self.assertRaisesRegex(CLI.CalibrationError, "发生变化"):
                wizard.run()
            report = self.report(session)
            self.assertFalse(report["completed"])
            self.assertFalse(report["version_consistent"])
            self.assertEqual(report["negative_windows"], 0)
            self.assertEqual(report["positive_windows"], 0)
            self.assertFalse(report["trials"][0]["included_in_statistics"])
            self.assertTrue((session.path / "silence_pre.wav").is_file())
            self.assertFalse(report["training_allowed"])


class RawDiagnosticTest(unittest.TestCase):
    def make_wizard(self, directory, client, answers=None):
        session = CLI.SessionLog({"record_raw": True}, base_dir=directory)
        clock = FakeClock()
        choices = iter(answers) if answers is not None else None
        messages = []

        def output(message):
            messages.append(message)
            client.events.append("output:" + message)

        def sleep(seconds):
            client.events.append(f"sleep:{seconds}")
            clock.sleep(seconds)

        wizard = CLI.RawDiagnosticWizard(CLI.RecordingClient(client, session), session, duration=1,
            prompt=lambda _message: next(choices) if choices is not None else "", output=output, sleep=sleep, clock=clock)
        return wizard, session, messages

    def test_raw_protocol_downloads_three_valid_wavs_and_records_audio_only_after_download(self):
        client = FakeRawClient()
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, messages = self.make_wizard(directory, client)
            self.assertFalse(session.manifest["audio_recorded"])
            wizard.run()
            starts = [call[2] for call in client.calls if call[0] == "POST"]
            self.assertEqual(starts, [{"label": "silence", "duration_seconds": 3},
                                      {"label": "front", "duration_seconds": 1}, {"label": "left", "duration_seconds": 1}])
            for phase, seconds in (("silence", 3), ("front", 1), ("left", 1)):
                position = client.events.index("start:" + phase)
                self.assertEqual(client.events[position - 1], "sleep:1")
                self.assertTrue(client.events[position + 1].startswith("output:现在开始"))
                complete = client.events.index(f"state:{phase}:writing")
                self.assertTrue(client.events[complete + 1].startswith("output:本阶段结束"))
                self.assertLess(complete, client.events.index("download:" + phase))
                wav = session.path / f"{phase}.wav"
                CLI.validate_raw_wav(wav, seconds * 16000)
                metadata = json.loads((session.path / f"{phase}.json").read_text(encoding="utf-8"))
                self.assertEqual(metadata["validated_frames"], seconds * 16000)
                self.assertEqual(metadata["service"]["metadata"]["first_sequence"], 12)
            manifest = json.loads((session.path / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["audio_recorded"])
            self.assertEqual(len(manifest["recordings"]), 3)
            self.assertEqual(manifest["mode"], "raw_audio_diagnostic")
            self.assertTrue(any("循环朗读" in message for message in messages))
            records = [json.loads(line) for line in (session.path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len([entry for entry in records if entry["event"] == "recording_downloaded"]), 3)
            self.assertTrue(any(entry["event"] == "diagnostic_snapshot" for entry in records))

    def test_bad_wav_is_not_finalized_or_marked_as_recorded(self):
        client = FakeRawClient()
        client.bad_wav = True
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages = self.make_wizard(directory, client)
            with self.assertRaisesRegex(CLI.CalibrationError, "录音格式不符"):
                wizard.phase("front", "准备讲话", 1)
            self.assertFalse(session.manifest["audio_recorded"])
            self.assertFalse((session.path / "front.wav").exists())
            self.assertTrue((session.path / "front.wav.part").exists())

    def test_cancel_preserves_previously_downloaded_wav(self):
        client = FakeRawClient()
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages = self.make_wizard(directory, client, ["", "q"])
            with self.assertRaises(CLI.UserQuit):
                wizard.run()
            session.finish("cancelled", 0)
            self.assertTrue((session.path / "silence.wav").is_file())
            self.assertTrue(session.manifest["audio_recorded"])
            self.assertEqual(len(session.manifest["recordings"]), 1)
            self.assertEqual(len([call for call in client.calls if call[0] == "POST"]), 1)

    def test_stalled_recording_times_out_without_download_or_calibration_mutations(self):
        client = FakeRawClient()
        client.frozen = True
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages = self.make_wizard(directory, client)
            with self.assertRaisesRegex(CLI.CalibrationError, "超时"):
                wizard.phase("front", "准备讲话", 1)
            self.assertFalse(session.manifest["audio_recorded"])
            self.assertFalse(any(call[0] == "DOWNLOAD" for call in client.calls))
            self.assertEqual([call[1] for call in client.calls if call[0] == "POST"],
                             ["/api/audio/localization/recording/start"])

    def test_snapshot_failure_does_not_discard_valid_raw_recording(self):
        client = FakeRawClient()
        client.snapshot_error = True
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, messages = self.make_wizard(directory, client)
            wizard.phase("front", "准备讲话", 1)
            self.assertTrue((session.path / "front.wav").exists())
            self.assertTrue(any("继续等待当前录音完成" in message for message in messages))

    def test_failed_recording_never_downloads_or_marks_audio_success(self):
        client = FakeRawClient()
        client.fail_recording = True
        with tempfile.TemporaryDirectory() as directory:
            wizard, session, _messages = self.make_wizard(directory, client)
            with self.assertRaisesRegex(CLI.CalibrationError, "录制输入中断"):
                wizard.phase("front", "准备讲话", 1)
            self.assertFalse(session.manifest["audio_recorded"])
            self.assertFalse(any(call[0] == "DOWNLOAD" for call in client.calls))

    def test_binary_download_is_bounded_and_never_written_into_jsonl(self):
        with tempfile.TemporaryDirectory() as directory:
            session = CLI.SessionLog({}, base_dir=directory)
            underlying = CLI.HttpClient("http://127.0.0.1:1")
            underlying.opener = mock.Mock()
            payload = b"RIFF binary content not JSON"
            underlying.opener.open.return_value = io.BytesIO(payload)
            client = CLI.RecordingClient(underlying, session)
            destination = session.path / "test.wav.part"
            self.assertEqual(client.download("/audio", destination, 100), len(payload))
            self.assertEqual(destination.read_bytes(), payload)
            self.assertNotIn("RIFF", (session.path / "events.jsonl").read_text(encoding="utf-8"))
            underlying.opener.open.return_value = io.BytesIO(payload)
            with self.assertRaisesRegex(CLI.CalibrationError, "超过预期大小"):
                client.download("/audio", session.path / "oversize.part", 5)


if __name__ == "__main__":
    unittest.main()
