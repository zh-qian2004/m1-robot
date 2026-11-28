"""Non-recording behavior of the user-started steering collector."""
import importlib.util
import contextlib
import io
import tempfile
import unittest
import json
from pathlib import Path
from types import SimpleNamespace


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "collect-localization-steering.py"
SPEC = importlib.util.spec_from_file_location("steering_collector", SCRIPT)
COLLECTOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COLLECTOR)


class SteeringCollectorTest(unittest.TestCase):
    def test_guard_is_rechecked_after_blocking_completed_response(self):
        signal = {"alive": True}
        class Client:
            def post(self, path, payload):
                return {"id": "r1", "status": "recording", "target_frames": 32000,
                        "format": {"sample_rate": 16000, "channels": 6,
                                   "sample_width_bytes": 2, "sample_format": "s16le"}}
            def get(self, path):
                signal["alive"] = False  # Signal ended while the request was pending.
                return {"id": "r1", "status": "completed", "recorded_frames": 32000}
            def download(self, *args):
                raise AssertionError("late completed recording must not be downloaded or accepted")
        def guard():
            if not signal["alive"]:
                raise COLLECTOR.CLI.CalibrationError("signal ended")
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(COLLECTOR.CLI.CalibrationError, "signal ended"):
                COLLECTOR.record_raw(Client(), SimpleNamespace(record=lambda *a, **k: None),
                                     "trial", 2, Path(root) / "trial.wav", guard)

    def test_dataset_uses_robot_relative_channel_mapping_and_angle_order(self):
        with tempfile.TemporaryDirectory() as root:
            session = SimpleNamespace(path=Path(root))
            accepted = {
                30.0: {"label": "geometry_p030", "azimuth_deg": 30.0, "wav_path": "p30.wav"},
                -30.0: {"label": "geometry_m030", "azimuth_deg": -30.0, "wav_path": "m30.wav"},
            }
            value = COLLECTOR.dataset_document(session, accepted, Path(root) / "silence.wav")
            self.assertEqual(value["channel_mapping"], ["rear", "left_shoulder", "right_shoulder"])
            self.assertEqual([item["azimuth_deg"] for item in value["recordings"]], [-30.0, 30.0])

    def test_back_before_capture_does_not_start_player_or_recording(self):
        class Player:
            def start(self):
                raise AssertionError("player must not start")
            def stop(self):
                raise AssertionError("player must not stop")
        result = COLLECTOR.capture_direction(None, None, 30, 8, 1, Player(), lambda: None,
                                             prompt=lambda _: "b", sleep=lambda _: None)
        self.assertIsNone(result)

    def test_duration_is_bounded(self):
        self.assertEqual(COLLECTOR.parse_args(["--duration", "8"]).duration, 8)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            COLLECTOR.parse_args(["--duration", "1"])

    def test_failed_session_can_resume_at_first_missing_direction(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            (path / "silence.wav").write_bytes(b"silence")
            (path / "steering-noise.wav").write_bytes(b"signal")
            (path / "geometry_p000.wav").write_bytes(b"audio")
            angles = [0.0, 30.0]
            manifest = {"schema": "m1-localization-session/v1", "mode": "steering_dataset",
                        "status": "failed", "exit_code": 1, "error": "xrun", "recordings": [],
                        "config": {"duration_seconds": 8, "angles": angles,
                                   "signal_file": str(path / "steering-noise.wav")}}
            dataset = {"schema": "m1-localization-steering-dataset/v1", "sample_rate": 16000,
                       "channel_indices": [0, 2, 3],
                       "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
                       "silence_wav": "silence.wav",
                       "recordings": [{"azimuth_deg": 0.0, "wav_path": "geometry_p000.wav"}]}
            (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (path / "steering-dataset.json").write_text(json.dumps(dataset), encoding="utf-8")

            session, accepted, silence = COLLECTOR.resume_session(path, 8, angles)
            self.assertEqual(set(accepted), {0.0})
            self.assertEqual(silence, path / "silence.wav")
            self.assertEqual(session.manifest["status"], "running")
            self.assertNotIn("error", session.manifest)
            self.assertEqual(COLLECTOR.existing_attempts(session, angles), {0.0: 1, 30.0: 0})


if __name__ == "__main__":
    unittest.main()
