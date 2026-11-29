"""Exercise reversible vendor config deployment without ROS or robot access."""
import base64
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location("vendor_config", Path(__file__).resolve().parents[1]
                                            / "scripts" / "configure-vendor-approach.py")
config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(config)

SOURCE = b"""/**:
  ros__parameters:
    data_source:
      follow_distance_: 0.8 # follow point, not StopHold
      stop_hold_distance_threshold_: 1.35 # distance trigger
      enable_head_buffer_stop_: true # image trigger
      head_buffer_stop_thresh_: 70
    wheel_mode:
      plan_debug_: false
      stop_hold_distance_threshold_: 9.0 # must remain unchanged
"""

HEAD_PROFILES = b"""    head_only:
      startup_head_pitch_cmd_: -25 # integer command degrees
      yaw_pid_kp_: 0.45
      pitch_realign_thresh_deg_: 10.0
    head_plan:
      startup_head_pitch_cmd_: -25
      yaw_pid_kp_: 0.60
      pitch_realign_thresh_deg_: 7.0
"""


class VendorConfigurationTests(unittest.TestCase):
    def test_thirty_centimetres_changes_standoff_but_preserves_waypoint_radii(self):
        original = (SOURCE + HEAD_PROFILES).replace(b"      follow_distance_: 0.8", b"      follow_min_radius_: 0.4\n"
            b"      follow_max_radius_: 1.0\n      follow_distance_: 0.8")
        candidate, changes, expected = config.prepare(original, .3, head_pitch=25)
        self.assertEqual(expected["data_source.follow_distance_"], .3)
        self.assertEqual(expected["data_source.stop_hold_distance_threshold_"], .3)
        self.assertIn(b"follow_min_radius_: 0.4", candidate)
        self.assertIn(b"follow_max_radius_: 1.0", candidate)
        self.assertEqual({row["parameter"] for row in changes}, {
            "data_source.follow_distance_", "data_source.stop_hold_distance_threshold_",
            "data_source.enable_head_buffer_stop_", "head_only.startup_head_pitch_cmd_",
            "head_plan.startup_head_pitch_cmd_"})

    def test_plan_default_distance_does_not_restore_old_eighty_centimetres(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "planner.yaml"
            original, _, _ = config.prepare(SOURCE + HEAD_PROFILES, .3, head_pitch=25)
            path.write_bytes(original)
            output = io.StringIO()
            with mock.patch("sys.argv", ["configure-vendor-approach.py", "plan", "--config", str(path),
                                         "--head-pitch", "25"]), redirect_stdout(output):
                self.assertEqual(config.main(), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["changes"], [])
            self.assertEqual(report["expected_parameters"]["data_source.stop_hold_distance_threshold_"], .3)
            self.assertEqual(path.read_bytes(), original)

    def test_optional_head_pitch_preserves_yaw_and_realign_parameters(self):
        original = SOURCE + HEAD_PROFILES
        baseline, _, baseline_expected = config.prepare(original, .8)
        self.assertTrue(baseline.endswith(HEAD_PROFILES))
        self.assertNotIn("head_only.startup_head_pitch_cmd_", baseline_expected)
        candidate, changes, expected = config.prepare(original, .8, head_pitch=26)
        self.assertEqual(candidate, baseline.replace(b"startup_head_pitch_cmd_: -25", b"startup_head_pitch_cmd_: 26"))
        self.assertEqual(len(changes), 4)
        self.assertEqual(expected["head_only.startup_head_pitch_cmd_"], 26)
        self.assertEqual(expected["head_plan.startup_head_pitch_cmd_"], 26)
        self.assertIn(b"pitch_realign_thresh_deg_: 10.0", candidate)
        self.assertIn(b"pitch_realign_thresh_deg_: 7.0", candidate)

    def test_head_pitch_rejects_fraction_and_missing_profile(self):
        for value in (25.6, True, 4000):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.prepare(SOURCE + HEAD_PROFILES, .8, head_pitch=value)
        with self.assertRaisesRegex(ValueError, "head_only"):
            config.prepare(SOURCE, .8, head_pitch=26)

    def test_second_receipt_rolls_back_pitch_without_reverting_stop_distance(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "planner.yaml"
            stop_receipt, pitch_receipt = root / "stop.json", root / "pitch.json"
            source.write_bytes(SOURCE + HEAD_PROFILES)
            config.apply(source, stop_receipt, .8, config.sha256(source.read_bytes()))
            stop_candidate = source.read_bytes()
            stop_backup = stop_receipt.read_bytes()
            config.apply(source, pitch_receipt, .8, config.sha256(stop_candidate), head_pitch=26)
            pitch = json.loads(pitch_receipt.read_text(encoding="utf-8"))
            self.assertEqual(len(pitch["changes"]), 2)
            self.assertEqual(pitch["expected_parameters"]["head_plan.startup_head_pitch_cmd_"], 26)
            self.assertEqual(stop_receipt.read_bytes(), stop_backup)
            config.rollback(pitch_receipt)
            self.assertEqual(source.read_bytes(), stop_candidate)

    def test_candidate_only_changes_actual_stop_and_image_trigger(self):
        candidate, changes, expected = config.prepare(SOURCE, .8)
        self.assertEqual(candidate, SOURCE.replace(b"1.35 # distance", b"0.8 # distance")
                         .replace(b"true # image", b"false # image"))
        self.assertEqual(len(changes), 2)
        self.assertEqual(expected["data_source.head_buffer_stop_thresh_"], 70)
        self.assertEqual(expected["data_source.follow_distance_"], .8)

    def test_preserves_crlf_and_comments(self):
        crlf = SOURCE.replace(b"\n", b"\r\n")
        candidate, _, _ = config.prepare(crlf, .8)
        self.assertEqual(candidate.count(b"\r\n"), crlf.count(b"\r\n"))
        self.assertIn(b"# follow point, not StopHold", candidate)

    def test_rejects_ambiguous_or_missing_fields(self):
        for source in (SOURCE + SOURCE, SOURCE.replace(b"      enable_head_buffer_stop_: true # image trigger\n", b""),
                       SOURCE.replace(b"      head_buffer_stop_thresh_: 70", b"      head_buffer_stop_thresh_: 70\n      head_buffer_stop_thresh_: 71")):
            with self.subTest(source=source), self.assertRaises(ValueError):
                config.prepare(source, .8)

    def test_rejects_nonfinite_and_nonpositive_distance(self):
        for value in (0, -1, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.prepare(SOURCE, value)

    def test_apply_backup_and_exact_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, receipt_path = root / "planner.yaml", root / "receipt.json"
            source.write_bytes(SOURCE)
            report = config.apply(source, receipt_path, .8, config.sha256(SOURCE))
            self.assertTrue(report["config_written"])
            self.assertFalse(report["runtime_reload_verified"])
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(base64.b64decode(receipt["backup_base64"]), SOURCE)
            result = config.rollback(receipt_path)
            self.assertTrue(result["config_restored"])
            self.assertEqual(source.read_bytes(), SOURCE)
            self.assertTrue(config.rollback(receipt_path)["config_restored"])

    def test_stale_plan_does_not_touch_file_or_create_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, receipt = root / "planner.yaml", root / "receipt.json"
            source.write_bytes(SOURCE)
            with self.assertRaisesRegex(ValueError, "changed since plan"):
                config.apply(source, receipt, .8, "stale")
            self.assertEqual(source.read_bytes(), SOURCE)
            self.assertFalse(receipt.exists())

    def test_backup_not_overwritten_and_rollback_respects_newer_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, receipt = root / "planner.yaml", root / "receipt.json"
            source.write_bytes(SOURCE)
            config.apply(source, receipt, .8, config.sha256(SOURCE))
            receipt_bytes = receipt.read_bytes()
            with self.assertRaises(FileExistsError):
                config.apply(source, receipt, .8, config.sha256(source.read_bytes()))
            self.assertEqual(receipt.read_bytes(), receipt_bytes)
            newer = source.read_bytes() + b"# separate engineer edit\n"
            source.write_bytes(newer)
            with self.assertRaisesRegex(ValueError, "newer edits"):
                config.rollback(receipt)
            self.assertEqual(source.read_bytes(), newer)

    def test_parameter_readback_alone_never_claims_reloaded(self):
        candidate, _, expected = config.prepare(SOURCE, .8)
        old = [{"pid": 2428, "start_ticks": 100}]
        new = [{"pid": 9999, "start_ticks": 200}]
        receipt = {"after_sha256": config.sha256(candidate), "expected_parameters": expected,
                   "processes_before": old}
        report = config.verification(receipt, candidate, old, expected)
        self.assertTrue(report["ros_parameter_store_matches"])
        self.assertFalse(report["runtime_reload_verified"])
        report = config.verification(receipt, candidate, new, expected)
        self.assertTrue(report["runtime_reload_verified"])
        self.assertFalse(report["module_behavior_verified"])
        self.assertFalse(report["physical_arrival_verified"])
        for processes in ([], new + new):
            self.assertFalse(config.verification(receipt, candidate, processes, expected)["runtime_reload_verified"])
        self.assertFalse(config.verification(receipt, SOURCE, new, expected)["runtime_reload_verified"])
        wrong = dict(expected, **{"data_source.enable_head_buffer_stop_": True})
        self.assertFalse(config.verification(receipt, candidate, new, wrong)["runtime_reload_verified"])

    def test_process_snapshot_requires_matching_vendor_executable_and_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for pid, executable, path in (("123", "audio_track_main", "/a.yaml"),
                                          ("124", "audio_log_main", "/a.yaml"),
                                          ("125", "audio_track_main", "/b.yaml")):
                process = root / pid
                process.mkdir()
                (process / "cmdline").write_bytes(f"/vendor/{executable}\0--ros-args\0--params-file\0{path}\0".encode())
                (process / "stat").write_text(f"{pid} (audio_track_main) S " + "0 " * 18 + "456 0")
            self.assertEqual(config.process_snapshot(Path("/a.yaml"), root),
                             [{"pid": 123, "start_ticks": 456,
                               "argv": ["/vendor/audio_track_main", "--ros-args", "--params-file", "/a.yaml"]}])


if __name__ == "__main__":
    unittest.main()
