"""Streaming SRP tests use synthetic propagation, not microphone measurements."""
import copy
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from localization.dsp import Localizer
from localization.noise_profile import build_profile_from_wav
from test_localization_dsp import coherent_pcm


POSITIONS = np.array([[-0.06, 0, 0], [0.04, 0.08, 0], [0.04, -0.08, 0]])
OFFSETS = np.array([0, 0.4, -0.25])


def model():
    return {"schema": "m1-localization-srp-geometry/v1", "sample_rate": 16000,
            "channel_indices": [0, 2, 3],
            "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
            "microphones_m": POSITIONS.tolist(), "channel_delay_samples": OFFSETS.tolist(),
            "geometry_source": "synthetic test only; not robot dimensions",
            "geometry_version": "synthetic-stream-test", "azimuth_step_deg": 3,
            "elevation_grid_deg": [0, 10, 20, 30, 40, 50, 60]}


class SrpStreamingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quiet.wav"
            values = np.random.default_rng(491).integers(-6, 7, size=(24*1024, 6), dtype=np.int16)
            with wave.open(str(path), "wb") as target:
                target.setparams((6, 2, 16000, 0, "NONE", "not compressed"))
                target.writeframes(values.astype("<i2").tobytes())
            cls.profile = build_profile_from_wav(path)

    def config(self, **overrides):
        return {"noise_profile": self.profile, "frame_samples": 1024,
                "sample_rate": 16000, "channel_indices": [0, 2, 3],
                "spectral_smoothing_frames": 5, "temporal_confirmation_frames": 2,
                "min_level_dbfs": -62, "min_snr_db": 6,
                "calibrated": True, "srp_phat_model": model(), **overrides}

    def pcm(self, azimuth, elevation=40):
        az, el = np.radians([azimuth, elevation])
        direction = np.array([np.cos(el)*np.cos(az), np.cos(el)*np.sin(az), np.sin(el)])
        # Plane-wave arrival times in samples, including independently specified electronics.
        arrivals = -(POSITIONS @ direction)*16000/343 + OFFSETS
        return coherent_pcm(arrivals)

    def test_requires_profile_averaging_and_unambiguous_model_selection(self):
        with self.assertRaisesRegex(ValueError, "noise profile"):
            Localizer(self.config(noise_profile=None))
        with self.assertRaisesRegex(ValueError, "two averaged"):
            Localizer(self.config(spectral_smoothing_frames=1))
        with self.assertRaisesRegex(ValueError, "exactly one"):
            Localizer(self.config(steering_fingerprint_model={}))

    def test_streaming_directions_height_bias_and_no_claimed_elevation(self):
        for azimuth in [-177, -45, 0, 66, 150]:
            with self.subTest(azimuth=azimuth):
                localizer = Localizer(self.config())
                signal = self.pcm(azimuth)
                outputs = [localizer.process(signal) for _ in range(7)]
                self.assertTrue(all(v["reason"] == "warming_up" for v in outputs[:4]))
                result = outputs[-1]
                self.assertTrue(result["valid"], result)
                self.assertLessEqual(abs((result["azimuth_deg"]-azimuth+180) % 360-180), 3)
                self.assertIsNone(result["elevation_deg"])
                self.assertFalse(result["elevation_is_observation"])
                self.assertFalse(result["uncertainty_calibrated"])
                self.assertEqual(result["source"], "geometry_srp_phat")
                self.assertEqual(result["frame"], "base_link")
                self.assertIn("geometry-srp-phat-v1", result["estimator_version"])

    def test_silence_and_reset_cannot_hold_an_old_direction(self):
        localizer = Localizer(self.config())
        for _ in range(7):
            result = localizer.process(self.pcm(30))
        self.assertTrue(result["valid"])
        for _ in range(7):
            result = localizer.process(np.zeros((1024, 3)))
        self.assertFalse(result["valid"])
        self.assertIsNone(result["azimuth_deg"])
        localizer.reset()
        result = localizer.process(self.pcm(30))
        self.assertEqual(result["reason"], "warming_up")

    def test_matched_twelve_chunk_window_keeps_full_warmup(self):
        localizer = Localizer(self.config(spectral_smoothing_frames=12))
        signal = self.pcm(30)
        for _ in range(11):
            result = localizer.process(signal)
            self.assertEqual(result["reason"], "warming_up")
        self.assertFalse(localizer.process(signal)["valid"])
        result = localizer.process(signal)
        self.assertTrue(result["valid"], result)
        self.assertEqual(result["analysis_window_ms"], 768)
        with self.assertRaises(ValueError):
            Localizer(self.config(spectral_smoothing_frames=21))

    def test_uncalibrated_geometry_never_outputs_valid(self):
        localizer = Localizer(self.config(calibrated=False))
        for _ in range(7):
            result = localizer.process(self.pcm(30))
            self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "uncalibrated")

    def test_changed_threshold_or_geometry_changes_estimator_identity(self):
        first = Localizer(self.config())
        second = Localizer(self.config(srp_min_margin=0.1))
        value = copy.deepcopy(model())
        value["channel_delay_samples"][1] += 0.1
        third = Localizer(self.config(srp_phat_model=value))
        self.assertNotEqual(first.estimator_version, second.estimator_version)
        self.assertNotEqual(first.estimator_version, third.estimator_version)


if __name__ == "__main__":
    unittest.main()
