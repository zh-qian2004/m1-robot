import asyncio
import importlib.util
import json
from pathlib import Path
import time
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "collect-audio-pipeline-timing.py"
SPEC = importlib.util.spec_from_file_location("collect_audio_pipeline_timing", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

WRAPPER_SCRIPT = SCRIPT.with_name("run-external-audio-timing-collection.py")
WRAPPER_SPEC = importlib.util.spec_from_file_location("run_external_audio_timing_collection", WRAPPER_SCRIPT)
WRAPPER = importlib.util.module_from_spec(WRAPPER_SPEC)
WRAPPER_SPEC.loader.exec_module(WRAPPER)

AGGREGATE_SCRIPT = SCRIPT.with_name("analyze-external-audio-timing-session.py")
AGGREGATE_SPEC = importlib.util.spec_from_file_location("analyze_external_audio_timing_session", AGGREGATE_SCRIPT)
AGGREGATE = importlib.util.module_from_spec(AGGREGATE_SPEC)
AGGREGATE_SPEC.loader.exec_module(AGGREGATE)


class RecordingPollerTests(unittest.IsolatedAsyncioTestCase):
    def test_external_wrapper_shell_quotes_operator_metadata(self):
        args = SimpleNamespace(duration=10., source_device="phone; echo unsafe",
            source_placement="front 0.5 m 'quoted'", signal_id="probe.wav")
        command = WRAPPER._remote_command(args, "/safe/output")
        self.assertIn("'phone; echo unsafe'", command)
        self.assertIn("'front 0.5 m '\"'\"'quoted'\"'\"''", command)
        self.assertTrue(command.endswith("--output /safe/output"))

    def test_test_signal_is_aperiodic_and_bounded(self):
        pcm = MODULE._test_signal(sample_rate=1000)
        self.assertEqual(len(pcm), 4 * 1000 * 2)
        samples = memoryview(pcm).cast("h")
        active_windows = []
        active = False
        for index, value in enumerate(samples):
            if value and not active:
                active_windows.append(index)
                active = True
            elif not value:
                active = False
        self.assertGreaterEqual(len(active_windows), 5)
        self.assertLessEqual(max(abs(value) for value in samples), 5500)

    async def test_recording_poll_does_not_block_event_loop(self):
        calls = 0

        def slow_http(_url, _payload=None, _timeout=3):
            nonlocal calls
            calls += 1
            time.sleep(.12)
            status = "completed" if calls >= 2 else "recording"
            return 200, json.dumps({"status": status}).encode(), "application/json"

        ticks = 0

        async def ticker():
            nonlocal ticks
            end = time.monotonic() + .35
            while time.monotonic() < end:
                ticks += 1
                await asyncio.sleep(.01)

        with mock.patch.object(MODULE, "_http", side_effect=slow_http):
            result, _ = await asyncio.gather(
                MODULE._wait_for_recording("http://recording", time.monotonic() + 2),
                ticker(),
            )

        self.assertEqual(result["status"], "completed")
        # Windows CI timer granularity varies; a synchronous pair of 120 ms
        # polls would leave almost no opportunity for this ticker to run.
        self.assertGreaterEqual(ticks, 10)


class InteractiveTimingWrapperTests(unittest.TestCase):
    def args(self, directory):
        root = Path(directory)
        known_hosts, identity = root / "known_hosts", root / "identity"
        known_hosts.write_text("robot test key\n", encoding="utf-8")
        identity.write_text("test identity\n", encoding="utf-8")
        return SimpleNamespace(
            host="192.168.137.169", duration=12., repeats=3,
            source_device="phone", source_placement="front fixed placement",
            signal_id="external-broadband-chirp-v1:9b2cc981bfc3e568",
            signal_file=WRAPPER.DEFAULT_SIGNAL,
            known_hosts=known_hosts, identity=identity,
            output_root=root / "output", resume=None,
        )

    def test_default_wizard_confirms_each_repeat_and_writes_shared_session_index(self):
        with tempfile.TemporaryDirectory() as directory:
            args = self.args(directory)
            answers = iter(["", "", "", "", "", ""])
            def attempt(_args, _session, repeat, number):
                return {"repeat": repeat, "attempt": number, "phase": f"repeat-{repeat:02d}",
                        "path": f"repeat-{repeat:02d}", "remote_output": "/remote",
                        "analysis_exit_code": 0,
                        "quality_gate": {"passed": True, "continuity_passed": True,
                                         "consensus_channels": [0, 1, 2]},
                        "processed_minus_raw_audio_content_ms": 42., "included": False}
            with mock.patch.object(WRAPPER, "_run_attempt", side_effect=attempt) as run_attempt:
                code = WRAPPER.run_interactive(args, prompt=lambda _message: next(answers))
            self.assertEqual(code, 0)
            self.assertEqual(run_attempt.call_count, 3)
            sessions = list((args.output_root / "audio-pipeline-timing-sessions").iterdir())
            self.assertEqual(len(sessions), 1)
            index = json.loads((sessions[0] / WRAPPER.INDEX_NAME).read_text(encoding="utf-8"))
            manifest = json.loads((sessions[0] / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(index["completed"])
            self.assertEqual([item["repeat"] for item in index["accepted_attempts"]], [1, 2, 3])
            self.assertTrue(all(item["included"] for item in index["accepted_attempts"]))
            self.assertEqual(manifest["status"], "completed")

    def test_quit_before_recording_saves_resumable_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            args = self.args(directory)
            with mock.patch.object(WRAPPER, "_run_attempt") as run_attempt:
                code = WRAPPER.run_interactive(args, prompt=lambda _message: "q")
            self.assertEqual(code, 0)
            run_attempt.assert_not_called()
            session = next((args.output_root / "audio-pipeline-timing-sessions").iterdir())
            index = json.loads((session / WRAPPER.INDEX_NAME).read_text(encoding="utf-8"))
            manifest = json.loads((session / "manifest.json").read_text(encoding="utf-8"))
            self.assertFalse(index["completed"])
            self.assertEqual(manifest["status"], "draft_saved")


class AggregateTimingAnalysisTests(unittest.TestCase):
    def test_rejects_incomplete_dataset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / AGGREGATE.INDEX_NAME).write_text(json.dumps({
                "schema": "m1-external-audio-timing-dataset/v1", "completed": False,
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not complete"):
                AGGREGATE.analyze(root)

    def test_supporting_run_does_not_become_strict_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            signal = root / "signal.wav"
            signal.write_bytes(b"signal")
            signal_hash = AGGREGATE._sha256(signal)
            accepted = []
            for repeat, strict, offset, z in (
                    (1, True, 303.0, 15.0), (2, True, 271.0, 10.0), (3, False, 297.0, 7.5)):
                child = root / f"repeat-{repeat:02d}"
                child.mkdir()
                manifest = {"schema": "m1-audio-pipeline-timing-collection/v1", "completed": True}
                quality = {"passed": strict, "continuity_passed": True,
                           "processed_stream_dropped_frames": 0,
                           "consensus_channels": [0, 1, 2, 3] if strict else []}
                analysis = {
                    "schema": "m1-audio-pipeline-timing-analysis/v1",
                    "processed_minus_raw_audio_content_ms": offset,
                    "quality_gate": quality,
                    "best": {"lag_ms": 500, "peak_robust_z": z},
                    "channels": [{"raw_channel": channel, "lag_ms": 500 + channel,
                                  "peak_robust_z": z} for channel in range(4)],
                    "processed_start_estimation": {"estimates": 10, "spread_ms": 1.0},
                }
                (child / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                (child / "analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
                hashes = {name: AGGREGATE._sha256(child / name)
                          for name in ("manifest.json", "analysis.json")}
                accepted.append({"repeat": repeat, "included": True, "path": child.name,
                                 "sha256": hashes})
            (root / AGGREGATE.INDEX_NAME).write_text(json.dumps({
                "schema": "m1-external-audio-timing-dataset/v1", "completed": True,
                "planned_repeats": 3, "accepted_attempts": accepted,
                "signal": {"path": signal.name, "sha256": signal_hash, "signal_id": "test"},
            }), encoding="utf-8")
            result = AGGREGATE.analyze(root)
            self.assertFalse(result["strict_dataset_gate_passed"])
            self.assertFalse(result["relative_timing_verified"])
            self.assertEqual(result["strict_quality_passes"], 2)
            self.assertTrue(result["development_relative_timing_estimate_available"])
            self.assertEqual(result["processed_minus_raw_bias_ms"], 297.0)
            self.assertEqual(result["development_time_uncertainty_ms"], 50.0)
            self.assertTrue(result["repetitions"][2]["supporting_coherence_only"])
            self.assertFalse(result["profile_activation_allowed"])


if __name__ == "__main__":
    unittest.main()
