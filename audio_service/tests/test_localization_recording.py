"""Raw diagnostics never manufacture continuity or change channel samples."""
import json
import os
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from localization.recording import RawRecorder, RecordingError


class Clock:
    value = 100.0

    def __call__(self):
        return self.value


class RawRecordingTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.clock = Clock()
        self.recorder = RawRecorder(self.directory.name, clock=self.clock,
                                    wall_clock=lambda: 1794643200.0)
        self.addCleanup(self.recorder.stop)
        self.pcm = np.arange(1024 * 6, dtype="<i2").reshape(1024, 6)

    def feed(self, sequence=1, end=100.128, *, discontinuity=False, pcm=None):
        self.clock.value = max(self.clock.value, end)
        self.recorder.feed(self.pcm.tobytes() if pcm is None else pcm,
                           {"sequence": sequence, "captured_mono": end,
                            "timestamp_kind": "read_completed_minus_alsa_available_estimate",
                            "discontinuity": discontinuity})

    def finish(self, identifier, status="completed"):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            value = self.recorder.get(identifier)
            if value["status"] in ("completed", "failed") and self.recorder.active is None:
                self.assertEqual(value["status"], status, value)
                return value
            time.sleep(0.01)
        self.fail("recording writer did not finish")

    def test_precise_wave_keeps_all_six_channels_and_skips_pre_request_chunk(self):
        started = self.recorder.start("front", 1500 / 16000)
        identifier = started["id"]
        self.feed(1, 100.032)  # Begins before the explicit start request.
        self.assertEqual(self.recorder.get(identifier)["recorded_frames"], 0)
        self.feed(2, 100.128)
        self.feed(3, 100.192)
        value = self.finish(identifier)
        self.assertEqual(value["recorded_frames"], 1500)
        self.assertEqual(value["written_frames"], 1500)
        self.assertEqual(value["metadata"]["prefix_chunks_skipped"], 1)
        self.assertAlmostEqual(value["metadata"]["first_captured_mono"], 100.064)
        self.assertAlmostEqual(value["metadata"]["last_captured_mono"], 100.064 + 1500 / 16000)
        with wave.open(str(self.recorder.audio_path(identifier)), "rb") as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()),
                             (6, 2, 16000, 1500))
            self.assertEqual(wav.getcomptype(), "NONE")
            values = np.frombuffer(wav.readframes(1500), dtype="<i2").reshape(-1, 6)
        np.testing.assert_array_equal(values, np.concatenate([self.pcm, self.pcm[:476]]))
        self.assertEqual(self.recorder.audio_path(identifier).stat().st_size, 44 + 1500 * 12)
        saved = json.loads((self.recorder.root / (identifier + ".json")).read_text())
        self.assertEqual(saved["status"], "completed")
        if os.name != "nt":
            self.assertEqual(self.recorder.root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.recorder.audio_path(identifier).stat().st_mode & 0o777, 0o600)

    def test_conflicts_duration_and_identifier_boundaries(self):
        for value in (0, -1, 12.0001, float("nan"), float("inf"), True):
            with self.assertRaises(RecordingError) as error:
                self.recorder.start("test", value)
            self.assertEqual(error.exception.status_code, 422)
        for label in ("", " ", "x" * 81):
            with self.assertRaises(RecordingError):
                self.recorder.start(label, 1)
        identifier = self.recorder.start("test", 1)["id"]
        with self.assertRaises(RecordingError) as error:
            self.recorder.start("other", 1)
        self.assertEqual(error.exception.code, "recording_busy")
        with self.assertRaises(RecordingError) as error:
            self.recorder.audio_path(identifier)
        self.assertEqual(error.exception.status_code, 409)
        for bad in ("../outside", "0" * 32, "", "x" * 32):
            with self.assertRaises(RecordingError) as error:
                self.recorder.get(bad)
            self.assertEqual(error.exception.status_code, 404)

    def test_missing_chunk_fails_instead_of_splicing_noncontiguous_audio(self):
        identifier = self.recorder.start("left", 1)["id"]
        self.feed(5, 100.128)
        self.feed(7, 100.256)
        value = self.finish(identifier, "failed")
        self.assertEqual(value["error"]["code"], "capture_sequence_gap")
        self.assertEqual(value["metadata"]["sequence_gaps"], 1)
        self.assertFalse((self.recorder.root / (identifier + ".wav")).exists())

    def test_input_discontinuity_and_silent_stream_timeout_fail(self):
        identifier = self.recorder.start("left", 1)["id"]
        self.feed(5, 100.128)
        self.feed(6, 100.192, discontinuity=True)
        value = self.finish(identifier, "failed")
        self.assertEqual(value["error"]["code"], "capture_discontinuity")
        identifier = self.recorder.start("silence", 1)["id"]
        self.clock.value += 2
        value = self.finish(identifier, "failed")
        self.assertEqual(value["error"]["code"], "capture_timeout")

    def test_writer_io_failure_is_visible_and_does_not_raise_from_feed(self):
        with patch("localization.recording.wave.open", side_effect=OSError("simulated disk failure")):
            identifier = self.recorder.start("test", 1)["id"]
            self.feed()
            value = self.finish(identifier, "failed")
        self.assertEqual(value["error"]["code"], "recording_write_failed")
        self.assertIn("simulated disk failure", value["error"]["message"])
        with self.assertRaises(RecordingError):
            self.recorder.audio_path(identifier)

    def test_retention_keeps_six_recent_records_and_restart_can_read_wav(self):
        identifiers = []
        for index in range(8):
            identifier = self.recorder.start(str(index), 128 / 16000)["id"]
            identifiers.append(identifier)
            self.feed(index, self.clock.value + .128)
            self.finish(identifier)
        self.assertEqual(len(list(self.recorder.root.glob("*.wav"))), 6)
        self.assertLess(sum(path.stat().st_size for path in self.recorder.root.iterdir()), 14000000)
        with self.assertRaises(RecordingError):
            self.recorder.get(identifiers[0])
        restarted = RawRecorder(self.directory.name)
        self.addCleanup(restarted.stop)
        self.assertEqual(restarted.get(identifiers[-1])["status"], "completed")
        self.assertTrue(restarted.audio_path(identifiers[-1]).exists())

    def test_stop_cancels_active_recording_and_deletes_partial_audio(self):
        identifier = self.recorder.start("test", 1)["id"]
        self.feed()
        self.recorder.stop()
        self.assertEqual(self.recorder.get(identifier)["status"], "failed")
        self.assertEqual(self.recorder.get(identifier)["error"]["code"], "service_stopped")
        self.assertFalse((self.recorder.root / (identifier + ".wav")).exists())


if __name__ == "__main__":
    unittest.main()
