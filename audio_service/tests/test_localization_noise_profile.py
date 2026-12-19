"""Opt-in ambient spectra: format safety, continuity, gating, and optional replay."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from localization.dsp import Localizer
from localization.noise_profile import build_profile_from_wav, load_profile, save_profile
from m1_localization_test_fixtures import coherent_pcm, delays_for, pair_delays


def write_wav(path, samples):
    with wave.open(str(path), "wb") as target:
        target.setnchannels(6)
        target.setsampwidth(2)
        target.setframerate(16000)
        target.writeframes(np.asarray(samples, dtype="<i2").tobytes())


def read_wav(path):
    with wave.open(str(path), "rb") as source:
        if (source.getnchannels(), source.getframerate(), source.getsampwidth()) != (6, 16000, 2):
            raise ValueError("replay requires 6ch 16k PCM16")
        return np.frombuffer(source.readframes(source.getnframes()), dtype="<i2").reshape(-1, 6)


def templates():
    return [{"label": label, "azimuth_deg": angle, "delays_samples": pair_delays(delays_for(angle, 20))}
            for angle, label in [(-45, "right"), (0, "front"), (45, "left")]]


class NoiseProfileTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.quiet = np.rint(np.random.default_rng(41).normal(0, 3, (24*1024, 6))).astype(np.int16)
        self.quiet_path = self.root / "silence.wav"
        write_wav(self.quiet_path, self.quiet)
        self.profile = build_profile_from_wav(self.quiet_path, max_frames=12)

    def test_json_and_nonpickle_npz_round_trip_with_stream_bound_identity(self):
        for suffix in [".json", ".npz"]:
            path = self.root / ("profile"+suffix)
            save_profile(self.profile, path)
            loaded = load_profile(path)
            self.assertEqual(loaded["profile_id"], self.profile["profile_id"])
            self.assertEqual(loaded["training_frames"], 12)
            np.testing.assert_array_equal(loaded["power_spectrum"], self.profile["power_spectrum"])
            np.testing.assert_array_equal(loaded["cross_spectrum"], self.profile["cross_spectrum"])
        path = self.root / "object.npz"
        np.savez(path, metadata_json=np.array({"unsafe": True}, dtype=object))
        with self.assertRaises(ValueError):
            load_profile(path)

    def test_profile_errors_fail_closed_and_do_not_fall_back_silently(self):
        for key, value in [("sample_rate", 48000), ("frame_samples", 512), ("nfft", 1024),
                           ("window", "rectangular"), ("preprocessing_version", "unknown"),
                           ("profile_id", "wrong"), ("source_sha256", "bad")]:
            profile = copy.deepcopy(self.profile)
            profile[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                Localizer({"noise_profile": profile})
        profile = copy.deepcopy(self.profile)
        profile["power_spectrum"][30, 0] += 1
        with self.assertRaisesRegex(ValueError, "checksum"):
            Localizer({"noise_profile": profile})
        different_channels = build_profile_from_wav(self.quiet_path, channel_indices=[1, 2, 3])
        with self.assertRaisesRegex(ValueError, "channel_indices"):
            Localizer({"noise_profile": different_channels})
        with self.assertRaises(ValueError):
            Localizer({"noise_profile": self.profile, "low_hz": 300})

    def test_window_warmup_gap_reset_and_frame_metadata_are_exact(self):
        localizer = Localizer({"noise_profile": self.profile})
        pcm = np.rint(coherent_pcm(delays_for(0, 20))*32768).astype(np.int16)
        for index in range(1, 7):
            result = localizer.process(pcm)
            chunks = min(index, 5)
            self.assertEqual(result["analysis_window_frames"], chunks*1024)
            self.assertEqual(result["analysis_window_chunks"], chunks)
            self.assertEqual(result["analysis_window_ms"], chunks*64)
            self.assertEqual(result["warmup"], index < 5)
            self.assertEqual(result["noise_profile_id"], self.profile["profile_id"])
            if index < 5:
                self.assertFalse(result["speech_active"])
                self.assertEqual(result["reason"], "warming_up")
        previous_noise = result["noise_floor_dbfs"]
        localizer.reset()
        result = localizer.process(pcm)
        self.assertTrue(result["warmup"])
        self.assertEqual(result["analysis_window_ms"], 64)
        self.assertEqual(result["noise_floor_dbfs"], previous_noise)
        self.assertEqual(result["processing_version"], "noise-profile-srp-v1:chunks=5:interp=16")
        with self.assertRaisesRegex(ValueError, "frame length"):
            localizer.process(np.zeros((512, 3), dtype=np.int16))

    def test_fixed_quiet_profile_rejects_heldout_noise_and_independent_loud_noise(self):
        localizer = Localizer({"noise_profile": self.profile, "min_level_dbfs": -62,
                               "calibration_templates": templates(), "calibrated": True})
        for offset in range(12*1024, len(self.quiet), 1024):
            result = localizer.process(self.quiet[offset:offset+1024, [0, 2, 3]])
            self.assertFalse(result["valid"], result)
            self.assertFalse(result["noise_updated"])
        rng = np.random.default_rng(51)
        for _ in range(12):
            result = localizer.process(rng.normal(0, .05, (1024, 3)))
            self.assertFalse(result["valid"], result)
        self.assertEqual(result["noise_floor_dbfs"], round(self.profile["noise_floor_dbfs"], 2))

    def test_three_templates_can_be_valid_and_two_remain_diagnostic_only(self):
        for count in [2, 3]:
            selected = templates()[-count:]
            localizer = Localizer({"noise_profile": self.profile,
                                   "calibration_templates": selected, "calibrated": True})
            pcm = np.rint(coherent_pcm(delays_for(0, 20))*32768).astype(np.int16)
            for _ in range(9):
                result = localizer.process(pcm)
            self.assertEqual(result["candidate_label"], "front")
            self.assertGreater(min(result["candidate_pair_coherence"]), .9)
            if count == 3:
                self.assertTrue(result["valid"], result)
                self.assertTrue(result["candidate_accepted"])
                self.assertEqual(result["azimuth_deg"], 0)
                self.assertIsNone(result["elevation_deg"])
            else:
                self.assertFalse(result["valid"])
                self.assertFalse(result["candidate_accepted"])
                self.assertEqual(result["reason"], "insufficient_calibration")
                self.assertIsNone(result["azimuth_deg"])
                self.assertIsNone(result["elevation_deg"])

    def test_clipped_chunk_remains_invalid_until_it_leaves_the_average(self):
        localizer = Localizer({"noise_profile": self.profile,
                               "calibration_templates": templates(), "calibrated": True})
        pcm = coherent_pcm(delays_for(0, 20))
        for _ in range(8):
            result = localizer.process(pcm)
        self.assertTrue(result["valid"])
        localizer.process(np.sign(pcm)*.999)
        for _ in range(4):
            result = localizer.process(pcm)
            self.assertFalse(result["valid"])
            self.assertEqual(result["reason"], "clipped")
        result = localizer.process(pcm)
        self.assertEqual(result["clip_ratio"], 0)

    def test_none_profile_preserves_legacy_defaults_and_arbitrary_window_sizes(self):
        legacy = Localizer({"noise_profile": None, "spectral_smoothing_frames": 5})
        self.assertEqual(legacy.min_level_dbfs, -55)
        result = legacy.process(np.zeros((512, 3)))
        self.assertIsNone(result["noise_profile_id"])
        self.assertFalse(result["warmup"])
        self.assertEqual(result["analysis_window_frames"], 512)
        self.assertEqual(result["analysis_window_chunks"], 1)

    def test_profile_needs_two_fresh_good_candidates_and_every_rejection_clears(self):
        localizer = Localizer({"noise_profile": self.profile, "spectral_smoothing_frames": 1,
                               "calibration_templates": templates(), "calibrated": True})
        pcm = coherent_pcm(delays_for(0, 20))

        def first_confirmation():
            result = localizer.process(pcm)
            self.assertTrue(result["candidate_accepted"])
            self.assertFalse(result["valid"])
            self.assertEqual(result["stable_frames"], 1)
            self.assertEqual(result["confirmation_remaining_frames"], 1)
            self.assertIsNone(result["azimuth_deg"])
            return result

        result = first_confirmation()
        self.assertEqual(result["temporal_policy"], "fresh_consecutive_v1")
        self.assertEqual(result["temporal_confirmation_frames"], 2)
        self.assertTrue(localizer.process(pcm)["valid"])
        rng = np.random.default_rng(71)
        for bad in [np.zeros((1024, 3)), np.sign(pcm)*.999, rng.normal(0, .05, (1024, 3))]:
            rejected = localizer.process(bad)
            self.assertFalse(rejected["valid"], rejected)
            self.assertFalse(rejected["candidate_accepted"])
            self.assertIsNone(rejected["azimuth_deg"])
            self.assertEqual(rejected["confirmation_remaining_frames"], 2)
            first_confirmation()
            self.assertTrue(localizer.process(pcm)["valid"])
        # Force the ambiguity gate itself to reject, then verify no earlier
        # confirmation survives. No production threshold is changed.
        previous = localizer.min_peak_ratio
        localizer.min_peak_ratio = 1001
        ambiguous = localizer.process(pcm)
        self.assertEqual(ambiguous["reason"], "ambiguous")
        self.assertFalse(ambiguous["candidate_accepted"])
        localizer.min_peak_ratio = previous
        first_confirmation()
        localizer.reset()  # The same reset is used after a capture sequence gap.
        first_confirmation()
        self.assertTrue(localizer.process(pcm)["valid"])

    def test_conflicting_fresh_candidates_cannot_inherit_old_confirmation(self):
        localizer = Localizer({"noise_profile": self.profile, "spectral_smoothing_frames": 1,
                               "calibration_templates": templates(), "calibrated": True})
        signals = [coherent_pcm(delays_for(angle, 20)) for angle in [0, 45]]
        for index in range(10):
            result = localizer.process(signals[index % 2])
            self.assertTrue(result["candidate_accepted"])
            self.assertFalse(result["valid"])
            self.assertEqual(result["stable_frames"], 1)
        self.assertTrue(localizer.process(signals[1])["valid"])
        changed = localizer.process(signals[0])
        self.assertTrue(changed["candidate_accepted"])
        self.assertFalse(changed["valid"])
        self.assertIsNone(changed["azimuth_deg"])

    def test_temporal_confirmation_is_configurable_without_changing_spectral_version(self):
        config = {"noise_profile": self.profile, "spectral_smoothing_frames": 1,
                  "calibration_templates": templates(), "calibrated": True}
        default = Localizer(config)
        conservative = Localizer({**config, "temporal_confirmation_frames": 3})
        self.assertEqual(default.processing_version, conservative.processing_version)
        pcm = coherent_pcm(delays_for(0, 20))
        self.assertFalse(conservative.process(pcm)["valid"])
        self.assertFalse(conservative.process(pcm)["valid"])
        self.assertTrue(conservative.process(pcm)["valid"])
        legacy = Localizer()
        self.assertEqual(legacy.temporal_confirmation_frames, 3)
        for invalid in [0, 1, 2.5, True, 11]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Localizer({**config, "temporal_confirmation_frames": invalid})


@unittest.skipUnless(os.environ.get("M1_LOCALIZATION_REPLAY_SESSION"), "optional local PCM replay fixture")
class ActualPcmProfileReplayTest(unittest.TestCase):
    def test_disjoint_quiet_training_two_position_templates_and_heldout_candidates(self):
        directory = Path(os.environ["M1_LOCALIZATION_REPLAY_SESSION"])
        profile = build_profile_from_wav(directory/"silence.wav", max_frames=23)
        config = {"noise_profile": profile, "spectral_smoothing_frames": 5,
                  "min_level_dbfs": -62, "frame_samples": 1024, "channel_indices": [0, 2, 3]}
        recordings = {phase: read_wav(directory/(phase+".wav")) for phase in ("silence", "front", "left")}
        partial = []
        training = {}
        for phase, angle in [("front", 0), ("left", 45)]:
            localizer = Localizer(config)
            delays = []
            for offset in range(0, 64*1024, 1024):
                result = localizer.process(recordings[phase][offset:offset+1024, [0, 2, 3]])
                if (not result["warmup"] and result["speech_active"]
                        and min(result["pair_coherence"]) >= .38
                        and np.mean(result["pair_coherence"]) >= .43
                        and result["tdoa_consistency_samples"] <= .8
                        and min(result["pair_peak_ratios"]) >= 1.08):
                    delays.append(result["pairs_tdoa_samples"])
            self.assertGreaterEqual(len(delays), 10)
            values = np.asarray(delays)
            median = np.median(values, axis=0)
            template = {"label": phase, "azimuth_deg": angle, "elevation_deg": None,
                        "delays_samples": median.tolist(), "tdoa_mad_samples": np.median(abs(values-median), axis=0).tolist(),
                        "accepted_frames": len(values)}
            partial.append(template)
            training[phase] = {"raw_windows": [0, 64], "accepted": len(values), "template": template}
        heldout = {}
        for floor in [-55, -60, -62, -65]:
            phase_results = {}
            for phase in ("silence", "front", "left"):
                localizer = Localizer({**config, "min_level_dbfs": floor, "calibrated": True,
                                       "calibration_templates": partial})
                start = 23*1024 if phase == "silence" else 64*1024
                count = accepted = correct = incorrect = 0
                for offset in range(start, len(recordings[phase])-1024+1, 1024):
                    result = localizer.process(recordings[phase][offset:offset+1024, [0, 2, 3]])
                    self.assertFalse(result["valid"])
                    self.assertIsNone(result["azimuth_deg"])
                    self.assertIsNone(result["elevation_deg"])
                    if result["warmup"]:
                        continue
                    count += 1
                    if result["reason"] == "insufficient_calibration":
                        accepted += 1
                        correct += result.get("candidate_label") == phase
                        incorrect += result.get("candidate_label") != phase
                self.assertEqual(incorrect, 0, (phase, floor, phase_results))
                phase_results[phase] = {"windows": count, "candidate_accepted": accepted,
                                        "correct_candidate_label": correct, "wrong_candidate_label": incorrect}
            heldout[str(floor)] = phase_results
        report = {"schema": "m1-localization-profile-replay/v1", "candidate_only": True,
                  "calibrated": False, "all_angles_null": True, "noise_profile_id": profile["profile_id"],
                  "processing_version": Localizer(config).processing_version,
                  "quiet_training_raw_windows": [0, 23], "quiet_holdout_start_raw_window": 23,
                  "voice_training_raw_windows": [0, 64], "voice_holdout_start_raw_window": 64,
                  "training": training, "heldout": heldout,
                  "limitations": "One recording, two known positions at one height. Overlapping test windows are not independent trials. No third template or valid angles were manufactured."}
        output = os.environ.get("M1_LOCALIZATION_REPLAY_REPORT")
        if output:
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            Path(output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("PROFILE_REPLAY", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
