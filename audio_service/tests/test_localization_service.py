"""No hardware: freshness, ownership-safe extraction, and transactional calibration."""
import copy
import json
import sys
import tempfile
import threading
import time
import unittest
import wave
from unittest.mock import patch
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from localization.capture import AlsaSharedCapture
from localization.service import LocalizationError, LocalizationService
try:
    from test_localization_fingerprint import model as fingerprint_model
except ModuleNotFoundError:
    from audio_service.tests.test_localization_fingerprint import model as fingerprint_model


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value


class FakeCapture:
    def __init__(self, config):
        self.online = True
        self.config = config

    def snapshot(self):
        return {"online": self.online, "last_error": None if self.online else "missing PCM"}

    def start(self, callback):
        self.callback = callback

    def stop(self):
        pass


class FakeLocalizer:
    def __init__(self, config):
        self.config = config
        self.processing_version = (f"noise-profile-srp-v1:chunks={config.get('spectral_smoothing_frames', 5)}:interp={config.get('interpolation', 16)}"
                                   if config.get("noise_profile") is not None else "legacy-srp-v1")
        self.resets = 0
        self.calls = 0
        self.result = {"valid": True, "azimuth_deg": 30.0, "elevation_deg": 5.0,
                       "quality_score": 0.9, "speech_active": True, "clip_ratio": 0.0,
                       "tdoa_consistency_samples": 0.1, "pair_coherence": [0.9, 0.9, 0.9],
                       "pair_peak_ratios": [1.5, 1.5, 1.5],
                       "pairs_tdoa_samples": [1.0, 2.0, 1.0]}

    def process(self, samples):
        self.calls += 1
        return copy.deepcopy(self.result)

    def reset(self):
        self.resets += 1


class LocalizationServiceTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.clock = Clock()
        self.playback = False
        self.config = {"capture": {"channel_indices": [0, 2, 3]},
                       "calibration": {"min_valid_frames": 3,
                           "quality": {"min_nonoverlap_windows": 1, "min_time_bins": 1, "min_span_seconds": 0}}}
        self.service = self.make_service()
        self.service.refresh_playback()
        self.samples = np.zeros((1024, 3), dtype=np.int16)

    def make_service(self):
        return LocalizationService(self.config, self.directory.name,
                                   capture_factory=FakeCapture,
                                   localizer_factory=FakeLocalizer,
                                   playback_reader=lambda: self.playback, clock=self.clock)

    def calibrate_configured_geometry(self):
        self.service.config["algorithm"] = {"calibrated": True, "microphones_m": [[0, 0, 0]]*3}

    def test_capture_extracts_nonconsecutive_channels_and_rejects_hardware_pcm(self):
        original = np.arange(48, dtype="<i2").reshape(8, 6)
        np.testing.assert_array_equal(AlsaSharedCapture.extract(original.tobytes()), original[:, [0, 2, 3]])
        with self.assertRaisesRegex(ValueError, "m1_shared_capture"):
            AlsaSharedCapture({"device": "hw:1,0"})
        with self.assertRaisesRegex(ValueError, "aligned"):
            AlsaSharedCapture.extract(b"\x00\x00")

    def test_uncalibrated_factory_cannot_leak_an_angle(self):
        self.service.process(self.samples)
        result = self.service.snapshot()
        self.assertFalse(result["valid"])
        self.assertIsNone(result["azimuth_deg"])
        self.assertEqual(result["reason"], "uncalibrated")
        self.assertIsNone(result["last_valid"])

    def test_silence_does_not_refresh_last_valid_age_and_stale_is_invalid(self):
        self.calibrate_configured_geometry()
        self.service.process(self.samples)
        self.clock.value += 0.2
        self.service.localizer.result.update(valid=False, reason="silence", speech_active=False)
        self.service.process(self.samples)
        result = self.service.snapshot()
        self.assertEqual(result["reason"], "silence")
        self.assertEqual(result["age_ms"], 200)
        self.assertEqual(result["observation_age_ms"], 0)
        self.assertEqual(result["last_valid"]["azimuth_deg"], 30)
        self.clock.value += 0.6
        result = self.service.snapshot()
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "stale")
        self.assertEqual(result["age_ms"], 800)

    def test_backlogged_frame_is_not_made_fresh_by_processing_time(self):
        self.calibrate_configured_geometry()
        self.service.process(self.samples, {"captured_mono": self.clock.value - 1})
        self.assertEqual(self.service.snapshot()["reason"], "stale")

    def test_playback_freezes_localization_and_resumes_after_tail(self):
        self.calibrate_configured_geometry()
        self.service.process(self.samples)
        self.clock.value += .001
        self.playback = True
        self.service.refresh_playback()
        result = self.service.process(self.samples)
        self.assertEqual(result["reason"], "playback")
        self.assertIsNone(self.service.snapshot()["azimuth_deg"])
        self.playback = False
        self.clock.value += 0.2
        self.service.refresh_playback()
        self.assertEqual(self.service.snapshot()["reason"], "playback_tail")
        self.clock.value += 0.7
        self.service.refresh_playback()
        self.service.process(self.samples)
        self.assertTrue(self.service.snapshot()["valid"])

    def test_raw_recording_suspends_dsp_and_resumes_afterwards(self):
        self.calibrate_configured_geometry()
        self.service.recorder.is_active = lambda: True
        result = self.service.process(self.samples)
        self.assertEqual(result["reason"], "raw_recording")
        self.assertFalse(result["dsp_processed"])
        self.assertEqual(self.service.localizer.calls, 0)
        self.assertEqual(self.service.metrics["raw_recording_skipped_chunks"], 1)

        self.service.recorder.is_active = lambda: False
        self.clock.value += 0.064
        self.service.process(self.samples)
        self.assertEqual(self.service.localizer.calls, 1)
        self.assertTrue(self.service.snapshot()["valid"])

    def test_service_preserves_localizer_coordinate_frame(self):
        self.calibrate_configured_geometry()
        self.service.localizer.result["frame"] = "base_link"
        result = self.service.process(self.samples)
        self.assertEqual(result["frame"], "base_link")
        self.assertEqual(self.service.snapshot()["frame"], "base_link")

    def test_lost_playback_or_capture_status_cannot_return_valid_angle(self):
        self.calibrate_configured_geometry()
        self.service.process(self.samples)
        self.service.playback_reader = lambda: (_ for _ in ()).throw(RuntimeError("offline"))
        self.service.refresh_playback()
        self.assertEqual(self.service.snapshot()["reason"], "playback_status_unavailable")
        self.service.playback_reader = lambda: False
        self.service.refresh_playback()
        self.service.capture.online = False
        self.assertEqual(self.service.snapshot()["reason"], "capture_unavailable")

    def collect(self, label, angle, delays):
        self.service.refresh_playback()
        self.service.start_calibration(label, angle, 1)
        self.service.localizer.result.update(pairs_tdoa_samples=delays)
        if self.service.calibration_localizer:
            self.service.calibration_localizer.result.update(self.service.localizer.result)
        for _ in range(5):
            self.clock.value += 0.1
            self.service.process(self.samples)
        self.clock.value += 0.6
        return self.service.calibration_status()

    def test_calibration_commits_only_complete_distinct_templates_and_survives_restart(self):
        self.collect("left", 45, [-2, -1, 1])
        self.collect("front", 0, [0, 0, 0])
        with self.assertRaisesRegex(LocalizationError, "三个"):
            self.service.commit_calibration()
        status = self.collect("right", -45, [2, 1, -1])
        self.assertTrue(status["can_commit"])
        self.assertFalse(status["calibrated"])
        committed = self.service.commit_calibration()
        self.assertTrue(committed["calibration"]["calibrated"])
        saved = json.loads(self.service.calibration_path.read_text())
        self.assertEqual(saved["scope"], "front_calibration_height")
        self.assertEqual(len(saved["templates"]), 3)
        restarted = self.make_service()
        self.assertTrue(restarted.calibration_status()["calibrated"])
        self.assertEqual(len(restarted.localizer.config["calibration_templates"]), 3)

    def test_geometry_v2_commit_is_atomic_loadable_and_keeps_empirical_rollback_compatible(self):
        model = {
            "schema": "m1-localization-calibration/v2", "mode": "geometry_2d",
            "sample_rate": 16000, "channel_indices": [0, 2, 3],
            "coordinate_frame": "base_link",
            "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
            "microphones_m": [[0, 0, 0], [0.055, 0.045, 0], [0.06, -0.04, 0]],
            "channel_delay_samples": [0, 0.65, -0.35], "pair_weights": [1.1, 0.9, 1.0],
            "estimate_elevation": False, "azimuth_range_deg": [-180, 180],
            "azimuth_step_deg": 2, "geometry_version": "test-geometry-v2",
            "fit": {"directions_used": 12, "accuracy_verified": False},
        }
        committed = self.service.commit_geometry(model)
        self.assertTrue(committed["calibration"]["calibrated"])
        self.assertEqual(committed["calibration"]["scope"], "horizontal_360")
        saved = json.loads(self.service.calibration_path.read_text())
        self.assertEqual(saved["schema"], "m1-localization-calibration/v2")
        self.assertEqual(saved["mode"], "geometry_2d")
        self.assertTrue(self.service.localizer.config["calibrated"])
        self.assertEqual(self.service.localizer.config["microphones_m"], model["microphones_m"])
        self.assertEqual(self.service.localizer.config["calibration_templates"], [])
        restarted = self.make_service()
        self.assertTrue(restarted.calibration_status()["calibrated"])
        self.assertEqual(restarted.calibration_status()["scope"], "horizontal_360")
        self.assertEqual(restarted.active_model["geometry_version"], "test-geometry-v2")

    def test_geometry_v2_rejects_wrong_channel_sides(self):
        model = {
            "mode": "geometry_2d", "sample_rate": 16000, "channel_indices": [0, 2, 3],
            "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
            "microphones_m": [[0, 0, 0], [0.06, -0.04, 0], [0.055, 0.045, 0]],
            "channel_delay_samples": [0, 0, 0], "pair_weights": [1, 1, 1],
            "estimate_elevation": False, "azimuth_range_deg": [-180, 180],
            "azimuth_step_deg": 2, "geometry_version": "bad-sides",
            "fit": {"directions_used": 12},
        }
        with self.assertRaises(LocalizationError) as error:
            self.service.commit_geometry(model)
        self.assertEqual(error.exception.code, "invalid_geometry")

    def test_fingerprint_v3_commit_is_atomic_and_survives_restart(self):
        proposed = fingerprint_model(active=False)
        committed = self.service.commit_fingerprint(proposed)
        calibration = committed["calibration"]
        self.assertTrue(calibration["calibrated"])
        self.assertEqual(calibration["scope"], "horizontal_360")
        self.assertEqual(calibration["active_model"]["mode"], "empirical_cross_spectrum")
        self.assertNotIn("templates", calibration["active_model"])
        saved = json.loads(self.service.calibration_path.read_text())
        model_path = Path(self.directory.name) / saved["fingerprint_file"]
        self.assertTrue(model_path.is_file())
        self.assertTrue(json.loads(model_path.read_text())["activation_allowed"])
        self.assertIn("steering_fingerprint_model", self.service.localizer.config)

        restarted = self.make_service()
        self.assertTrue(restarted.calibration_status()["calibrated"])
        self.assertEqual(restarted.active_model["fingerprint_sha256"], saved["fingerprint_sha256"])
        self.assertEqual(restarted.localizer.config["steering_fingerprint_model"]["angles_deg"],
                         proposed["angles_deg"])

    def test_single_partial_draft_survives_restart_and_commit_clears_only_draft(self):
        self.collect("front", 0, [0, 0, 0])
        saved = json.loads(self.service.draft_path.read_text())
        self.assertEqual(saved["schema"], "m1-localization-calibration-draft/v1")
        self.assertEqual([item["label"] for item in saved["templates"]], ["front"])
        self.service = self.make_service()
        status = self.service.calibration_status()
        self.assertFalse(status["calibrated"])
        self.assertFalse(status["can_commit"])
        self.assertTrue(status["draft_storage"]["persisted"])
        self.assertEqual(status["draft_templates"][0]["delays_samples"], [0, 0, 0])
        self.collect("left", 45, [-2, -1, 1])
        self.collect("right", -45, [2, 1, -1])
        self.service.commit_calibration()
        self.assertEqual(json.loads(self.service.draft_path.read_text())["templates"], [])
        restarted = self.make_service()
        self.assertTrue(restarted.calibration_status()["calibrated"])
        self.assertEqual(restarted.calibration_status()["draft_templates"], [])
        self.assertEqual(len(restarted.active_model["templates"]), 3)

    def test_draft_reset_persists_across_restart_without_modifying_active_model(self):
        for label, angle, delays in [("front", 0, [0, 0, 0]), ("left", 45, [-2, -1, 1]),
                                     ("right", -45, [2, 1, -1])]:
            self.collect(label, angle, delays)
        self.service.commit_calibration()
        active = self.service.calibration_path.read_bytes()
        self.collect("left", 45, [-2, -1, 1])
        self.service.reset_calibration()
        self.assertEqual(self.service.calibration_path.read_bytes(), active)
        self.assertEqual(self.make_service().draft, {})

    def test_failed_atomic_draft_write_preserves_previous_file_and_reports_failure(self):
        self.collect("front", 0, [0, 0, 0])
        previous = self.service.draft_path.read_bytes()
        with patch("localization.service.os.fsync", side_effect=OSError("simulated storage failure")):
            with self.assertLogs("audio_service.localization", level="WARNING"):
                capture = self.collect("left", 45, [-2, -1, 1])["last_capture"]
            self.assertEqual(capture["status"], "completed")
            self.assertFalse(capture["draft_storage"]["persisted"])
            with self.assertLogs("audio_service.localization", level="WARNING"):
                with self.assertRaises(LocalizationError) as error:
                    self.service.reset_calibration()
            self.assertEqual(error.exception.code, "draft_storage_unavailable")
        self.assertEqual(self.service.draft_path.read_bytes(), previous)
        self.assertEqual(set(self.service.draft), {"front", "left"})
        self.assertEqual(set(self.make_service().draft), {"front"})

    def test_oversized_or_mismatched_draft_is_ignored_without_touching_active(self):
        for label, angle, delays in [("front", 0, [0, 0, 0]), ("left", 45, [-2, -1, 1]),
                                     ("right", -45, [2, 1, -1])]:
            self.collect(label, angle, delays)
        self.service.commit_calibration()
        active = self.service.calibration_path.read_bytes()
        self.collect("front", 0, [0, 0, 0])
        saved = json.loads(self.service.draft_path.read_text())
        saved["channel_indices"] = [0, 1, 2]
        self.service.draft_path.write_text(json.dumps(saved))
        with self.assertLogs("audio_service.localization", level="WARNING"):
            restarted = self.make_service()
        self.assertEqual(restarted.draft, {})
        self.assertIn("microphone stream", restarted.draft_storage_error)
        self.assertTrue(restarted.calibration_status()["calibrated"])
        self.service.draft_path.write_text(" " * 65537)
        with self.assertLogs("audio_service.localization", level="WARNING"):
            restarted = self.make_service()
        self.assertEqual(restarted.draft, {})
        self.assertIn("64 KiB", restarted.draft_storage_error)
        self.assertEqual(restarted.calibration_path.read_bytes(), active)

    def test_failed_or_reset_draft_does_not_destroy_active_model(self):
        for label, angle, delays in [("left", 45, [-2, -1, 1]), ("front", 0, [0, 0, 0]),
                                     ("right", -45, [2, 1, -1])]:
            self.collect(label, angle, delays)
        self.service.commit_calibration()
        previous = self.service.calibration_path.read_bytes()
        self.service.reset_calibration()
        self.assertTrue(self.service.calibration_status()["calibrated"])
        self.service.localizer.result.update(speech_active=False)
        status = self.collect("front", 0, [0, 0, 0])
        self.assertEqual(status["last_capture"]["reason"], "insufficient_speech")
        self.assertEqual(self.service.calibration_path.read_bytes(), previous)
        self.assertTrue(status["calibrated"])

    def test_identical_delays_at_different_angles_cannot_be_committed(self):
        for label, angle in [("left", 45), ("front", 0), ("right", -45)]:
            self.collect(label, angle, [1, 2, 1])
        with self.assertRaises(LocalizationError) as error:
            self.service.commit_calibration()
        self.assertEqual(error.exception.code, "indistinguishable_templates")
        self.assertFalse(self.service.calibration_path.exists())

    def test_templates_inside_calibration_jitter_are_not_distinguishable(self):
        templates = [{"label": label, "azimuth_deg": angle,
                      "delays_samples": [sign, sign/2, -sign/2],
                      "tdoa_mad_samples": [0.25]*3}
                     for sign, angle, label in [(-1, -45, "right"), (0, 0, "front"), (1, 45, "left")]]
        with self.assertRaises(LocalizationError) as error:
            self.service._validate_templates(templates)
        self.assertEqual(error.exception.code, "indistinguishable_templates")

    def test_calibration_rejects_silence_clipping_and_ambiguous_pair_peaks(self):
        self.service.start_calibration("front", 0, 1)
        original = copy.deepcopy(self.service.localizer.result)
        for change in [{"speech_active": False}, {"clip_ratio": 0.1},
                       {"tdoa_consistency_samples": 0.9}, {"pair_coherence": []},
                       {"pair_peak_ratios": [1.01, 1.5, 1.5]}]:
            self.service.localizer.result = {**original, **change}
            self.clock.value += 0.1
            self.service.process(self.samples)
        self.assertEqual(self.service.collecting["accepted_frames"], 0)
        self.assertEqual(self.service.collecting["rejected_frames"], 5)

    def test_recalibration_uses_unrestricted_raw_localizer_and_keeps_active_model(self):
        for label, angle, delays in [("left", 45, [-2, -1, 1]), ("front", 0, [0, 0, 0]),
                                     ("right", -45, [2, 1, -1])]:
            self.collect(label, angle, delays)
        self.service.commit_calibration()
        active = self.service.localizer
        previous = self.service.calibration_path.read_bytes()
        self.service.refresh_playback()
        self.service.start_calibration("left", 45, 1)
        raw = self.service.calibration_localizer
        self.assertIsNot(raw, active)
        self.assertFalse(raw.config["calibrated"])
        self.assertIsNone(raw.config["microphones_m"])
        self.assertEqual(raw.config["calibration_templates"], [])
        raw.result["pairs_tdoa_samples"] = [8, 4, -4]
        for _ in range(5):
            self.clock.value += 0.1
            self.service.process(self.samples)
        self.clock.value += 0.6
        result = self.service.calibration_status()["last_capture"]
        self.assertEqual(result["template"]["delays_samples"], [8, 4, -4])
        self.assertIs(self.service.localizer, active)
        self.assertEqual(self.service.calibration_path.read_bytes(), previous)

    def test_recalibration_prioritizes_raw_dsp_and_survives_worker_queue_gaps(self):
        for label, angle, delays in (("left", -45, [-2, -1, 1]),
                                     ("front", 0, [0, 0, 0]),
                                     ("right", 45, [2, 1, -1])):
            self.collect(label, angle, delays)
        self.service.commit_calibration()
        active = self.service.localizer
        self.service.refresh_playback()
        self.service.start_calibration("replacement", 20, 2)
        raw = self.service.calibration_localizer
        raw.result.update(pairs_tdoa_samples=[1.5, 2.5, 1.0])

        active_calls = active.calls
        for sequence in (100, 102, 104, 106, 108):
            self.clock.value += .1
            result = self.service.process(self.samples, {"sequence": sequence})
            self.assertEqual(result["reason"], "calibrating")

        self.assertEqual(active.calls, active_calls)
        self.assertEqual(raw.calls, 5)
        self.assertEqual(raw.resets, 0)
        self.assertEqual(self.service.metrics["sequence_gaps"], 4)
        self.assertEqual(self.service.calibration_status()["accepted_frames"], 5)

    def test_calibration_rejects_unrelated_noise_and_out_of_window_audio(self):
        self.service.start_calibration("front", 0, 1)
        self.service.process(self.samples, {"captured_mono": self.clock.value - 1})
        self.clock.value += 0.1
        self.service.localizer.result["pair_coherence"] = [0.1]*3
        self.service.process(self.samples)
        self.clock.value += 1
        result = self.service.calibration_status()["last_capture"]
        self.assertEqual(result["accepted_frames"], 0)
        self.assertEqual(result["rejected_frames"], 2)
        self.assertEqual(result["reason"], "insufficient_speech")

    def test_calibration_preserves_each_rejection_cause_and_playback_is_not_missing_dsp(self):
        self.service.start_calibration("front", 0, 20)
        original = copy.deepcopy(self.service.localizer.result)
        # An old opening frame is eligible for diagnostics before the first
        # newer frame; replaying it after newer captures is now rejected.
        self.service.process(self.samples, {"captured_mono": 99.0})
        changes = [{"speech_active": False}, {"pair_coherence": [0.1]*3},
                   {"pair_peak_ratios": [1.01]*3}, {"tdoa_consistency_samples": 0.9},
                   {"clip_ratio": 0.1}, {"pairs_tdoa_samples": None}, {"pair_coherence": []}]
        for change in changes:
            self.service.localizer.result = {**original, **change}
            self.clock.value += 0.1
            self.service.process(self.samples)
        self.service.localizer.result = original
        self.clock.value += .001
        self.playback = True
        self.service.refresh_playback()
        self.service.process(self.samples)
        self.clock.value = 121
        capture = self.service.calibration_status()["last_capture"]
        self.assertEqual(capture["reason"], "insufficient_speech")
        self.assertEqual(capture["accepted_frames"], 0)
        self.assertEqual(capture["rejected_frames"], 9)
        self.assertEqual(capture["rejection_counts"], {
            "playback": 1, "speech": 1, "stale": 1, "coherence": 2,
            "peak": 1, "consistency": 1, "clip": 1, "missing": 2, "warmup": 0})
        self.assertEqual(capture["missing_diagnostics_counts"],
                         {"pairs_tdoa_samples": 1, "pair_coherence": 1})
        self.assertEqual(capture["playback_rejection_counts"], {"playback": 1})

    def test_calibration_diagnostic_summary_ignores_nonfinite_data_and_contains_no_audio(self):
        self.service.start_calibration("front", 0, 1)
        result = self.service.localizer.result
        result.update(channel_levels_db=[-60, -50, -40], speech_band_level_db=-55, snr_db=7)
        self.clock.value += 0.1
        self.service.process(self.samples)
        result.update(channel_levels_db=[-40, -30, -20], speech_band_level_db=-35, snr_db=11)
        self.clock.value += 0.1
        self.service.process(self.samples)
        result.update(channel_levels_db=[float("nan"), -30, -20], snr_db=float("inf"))
        self.clock.value += 0.1
        self.service.process(self.samples)
        self.clock.value += 1
        capture = self.service.calibration_status()["last_capture"]
        summary = capture["diagnostics_summary"]
        self.assertEqual(summary["channel_levels_db"], {"frames": 2, "mean": [-50, -40, -30],
                         "min": [-60, -50, -40], "max": [-40, -30, -20], "last": [-40, -30, -20]})
        self.assertEqual(summary["snr_db"]["frames"], 2)
        self.assertEqual(summary["snr_db"]["mean"], 9)
        self.assertEqual(summary["pair_coherence"]["frames"], 3)
        self.assertNotIn("samples", capture)
        self.assertNotIn("pairs_tdoa_samples", summary)
        json.dumps(capture, allow_nan=False)

    def test_calibration_journal_explains_opening_boundary_frames_and_survives_restart(self):
        self.service.start_calibration("front", 0, 1)
        self.clock.value = 100.2
        self.service.localizer.result["reason"] = "low_snr"
        self.service.localizer.result.update(noise_floor_dbfs=-48,
            activity_gates={"absolute_level": True, "snr": False, "spectral": True},
            effective_thresholds={"min_level_dbfs": -55, "min_snr_db": 6},
            noise_updated=False, noise_update_reason="freeze_coherent_weak_speech")
        ends = [99.872, 99.936, 100.0, 100.032, 100.096]
        for index, captured in enumerate(ends):
            self.service.process(self.samples, {"captured_mono": captured, "sequence": index,
                                 "reader_lag_frames": 32,
                                 "timestamp_kind": "read_completed_minus_alsa_available_estimate"})
        self.clock.value = 101.1
        capture = self.service.calibration_status()["last_capture"]
        self.assertEqual(capture["rejection_counts"]["stale"], 4)
        self.assertTrue(capture["diagnostic_log"]["written"])
        raw = self.service.calibration_log_path.read_bytes()
        record = json.loads(raw)
        self.assertEqual(record["capture"]["id"], capture["id"])
        self.assertEqual(record["capture"]["reason"], "insufficient_speech")
        self.assertEqual(len(record["frames"]), 5)
        self.assertTrue(all("stale" in frame["rejections"] for frame in record["frames"][:4]))
        self.assertTrue(all(frame["captured_start_offset_ms"] < 0 for frame in record["frames"][:4]))
        self.assertEqual(record["frames"][-1]["captured_start_offset_ms"], 32)
        self.assertNotIn("stale", record["frames"][-1]["rejections"])
        self.assertEqual(record["frames"][0]["dsp_reason"], "low_snr")
        self.assertEqual(self.service.snapshot()["dsp_reason"], "low_snr")
        self.assertEqual(self.service.snapshot()["reason"], "stale")
        diagnostics = record["frames"][0]["diagnostics"]
        self.assertEqual(diagnostics["noise_floor_dbfs"], -48)
        self.assertFalse(diagnostics["activity_gates"]["snr"])
        self.assertEqual(diagnostics["effective_thresholds"]["min_snr_db"], 6)
        self.assertFalse(diagnostics["noise_updated"])
        self.assertEqual(diagnostics["noise_update_reason"], "freeze_coherent_weak_speech")
        self.assertEqual(record["frames"][0]["reader_lag_frames"], 32)
        self.assertNotIn("_frame_diagnostics", capture)
        self.assertNotIn("samples", record["capture"])
        self.assertNotIn("pcm", json.dumps(record).lower())
        self.make_service()
        self.assertEqual(self.service.calibration_log_path.read_bytes(), raw)

    def test_calibration_journal_rotation_and_frame_caps_bound_storage(self):
        self.config["calibration"]["diagnostics"] = {"max_bytes": 16384, "backup_count": 2, "max_frames": 16}
        self.service = self.make_service()
        for index in range(8):
            self.collect(f"front-{index}", 0, [0, 0, 0])
        paths = list(self.service.calibration_log_path.parent.glob("localization-calibration.jsonl*"))
        self.assertEqual(len(paths), 3)
        for path in paths:
            self.assertLessEqual(path.stat().st_size, 16384)
            for line in path.read_text().splitlines():
                self.assertEqual(json.loads(line)["schema"], "m1-localization-calibration-diagnostics/v1")
        self.service.refresh_playback()
        self.service.start_calibration("bounded", 0, 20)
        for _ in range(40):
            self.clock.value += 0.02
            self.service.process(self.samples)
        self.clock.value += 21
        capture = self.service.calibration_status()["last_capture"]
        record = json.loads(self.service.calibration_log_path.read_text().splitlines()[-1])
        self.assertLessEqual(len(record["frames"]), 16)
        self.assertEqual(len(record["frames"]) + record["frames_omitted"], 40)
        self.assertEqual(record["frames"][0]["index"], 1)
        self.assertEqual(record["frames"][-1]["index"], 40)
        self.assertGreaterEqual(capture["diagnostic_log"]["frames_omitted"], 24)

    def test_calibration_journal_failure_preserves_successful_capture(self):
        (Path(self.directory.name) / "logs").write_text("not a directory")
        with self.assertLogs("audio_service.localization", level="WARNING"):
            capture = self.collect("front", 0, [0, 0, 0])["last_capture"]
        self.assertEqual(capture["status"], "completed")
        self.assertFalse(capture["diagnostic_log"]["written"])
        self.assertIsNotNone(self.service.calibration_status()["diagnostic_log"]["last_error"])
        self.assertIn("front", self.service.draft)

    def test_stopped_and_reset_collections_are_journaled_once(self):
        self.service.start_calibration("front", 0, 1)
        self.clock.value += 0.1
        self.service.process(self.samples)
        self.service.reset_calibration()
        self.service.start_calibration("left", 45, 1)
        self.service.stop()
        self.service.stop()
        records = [json.loads(line) for line in self.service.calibration_log_path.read_text().splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual([record["capture"]["reason"] for record in records],
                         ["calibration_reset", "service_stopped"])

    def test_overflow_and_sequence_gap_reset_localizer(self):
        self.service.process(self.samples, {"sequence": 1})
        self.clock.value += .001
        self.service.process(self.samples, {"sequence": 3})
        self.assertEqual(self.service.localizer.resets, 1)
        for index in range(5):
            self.service.offer(self.samples, {"sequence": index})
        self.assertEqual(self.service.frames.qsize(), 3)
        self.assertEqual(self.service.metrics["queue_dropped_chunks"], 2)

    def enable_profile(self, seed=5, chunks=5):
        from localization.noise_profile import build_profile_from_wav, save_profile
        root = Path(self.directory.name)
        (root / "data").mkdir(exist_ok=True)
        quiet = root / "data" / "quiet.wav"
        samples = np.random.default_rng(seed).normal(0, 10, (4096, 6)).astype("<i2")
        with wave.open(str(quiet), "wb") as target:
            target.setnchannels(6)
            target.setsampwidth(2)
            target.setframerate(16000)
            target.writeframes(samples.tobytes())
        profile = build_profile_from_wav(quiet)
        save_profile(profile, root / "data" / "noise-profile.npz")
        self.config["algorithm"] = {"noise_profile_path": "data/noise-profile.npz",
                                    "spectral_smoothing_frames": chunks}
        return profile

    def test_profile_service_uses_real_loader_and_real_dsp_reports_full_window(self):
        profile = self.enable_profile()
        service = LocalizationService(self.config, self.directory.name, capture_factory=FakeCapture,
                                      playback_reader=lambda: False, clock=self.clock)
        service.refresh_playback()
        for index in range(5):
            self.clock.value += .064
            service.process(self.samples, {"sequence": index, "captured_mono": self.clock.value})
            value = service.snapshot()
            self.assertEqual(value["warmup"], index < 4)
        self.assertEqual(value["noise_profile_id"], profile["profile_id"])
        self.assertEqual(value["processing_version"], "noise-profile-srp-v1:chunks=5:interp=16")
        self.assertEqual(value["analysis_window_frames"], 5120)
        self.assertEqual(value["analysis_window_ms"], 320)
        self.assertEqual(value["window_centre_age_ms"], 160)
        self.assertFalse(value["valid"])
        self.assertIsNone(value["azimuth_deg"])

    def test_profile_window_gate_excludes_warmup_and_entire_pre_start_span(self):
        self.enable_profile()
        self.service = self.make_service()
        self.service.refresh_playback()
        self.service.localizer.result.update(analysis_window_frames=5120, analysis_window_ms=320,
                                             analysis_window_chunks=5, warmup=True)
        self.service.start_calibration("front", 0, 1)
        self.clock.value = 100.128
        self.service.process(self.samples)
        self.service.localizer.result["warmup"] = False
        self.clock.value = 100.25
        self.service.process(self.samples)
        self.assertEqual(self.service.collecting["accepted_frames"], 0)
        self.clock.value = 100.384
        self.service.process(self.samples)
        self.assertEqual(self.service.collecting["accepted_frames"], 1)
        result = self.service.snapshot()
        self.assertEqual(result["observation_reference"], "window_end")
        self.assertEqual(result["window_end_age_ms"], 0)
        self.assertEqual(result["window_centre_age_ms"], 160)
        self.assertEqual(result["window_start_age_ms"], 320)
        self.assertAlmostEqual(result["analysis_window"]["start_mono"], 100.064)
        self.assertEqual(self.service.collecting["rejection_counts"]["warmup"], 1)
        self.assertEqual(self.service.collecting["rejection_counts"]["stale"], 2)

    def test_profile_binding_refuses_legacy_models_and_backs_up_before_replacement(self):
        for label, angle, delays in [("front", 0, [0, 0, 0]), ("left", 45, [-2, -1, 1]),
                                     ("right", -45, [2, 1, -1])]:
            self.collect(label, angle, delays)
        self.service.commit_calibration()
        old_active = self.service.calibration_path.read_bytes()
        self.collect("front", 0, [0, 0, 0])
        old_draft = self.service.draft_path.read_bytes()
        profile = self.enable_profile()
        with self.assertLogs("audio_service.localization", level="WARNING"):
            self.service = self.make_service()
        self.assertIsNone(self.service.active_model)
        self.assertEqual(self.service.draft, {})
        self.assertIn("noise_profile_id", self.service.model_errors["active"])
        self.assertEqual(self.service.calibration_path.read_bytes(), old_active)
        self.assertEqual(self.service.draft_path.read_bytes(), old_draft)
        self.service.reset_calibration()
        for label, angle, delays in [("front", 0, [0, 0, 0]), ("left", 45, [-2, -1, 1]),
                                     ("right", -45, [2, 1, -1])]:
            self.collect(label, angle, delays)
        self.service.commit_calibration()
        active = json.loads(self.service.calibration_path.read_text())
        self.assertEqual(active["noise_profile_id"], profile["profile_id"])
        self.assertEqual(active["processing_version"], "noise-profile-srp-v1:chunks=5:interp=16")
        backups = [path.read_bytes() for path in (Path(self.directory.name) / "data" / "calibration-backups").iterdir()]
        self.assertIn(old_active, backups)
        self.assertIn(old_draft, backups)

    def test_profile_partial_draft_reloads_only_for_same_profile_and_processing_version(self):
        self.enable_profile()
        self.service = self.make_service()
        self.collect("front", 0, [0, 0, 0])
        self.assertEqual(set(self.make_service().draft), {"front"})
        self.config["algorithm"]["spectral_smoothing_frames"] = 3
        with self.assertLogs("audio_service.localization", level="WARNING"):
            different_version = self.make_service()
        self.assertEqual(different_version.draft, {})
        self.assertIn("processing_version", different_version.model_errors["draft"])
        self.enable_profile(seed=7)
        with self.assertLogs("audio_service.localization", level="WARNING"):
            different_profile = self.make_service()
        self.assertEqual(different_profile.draft, {})
        self.assertIn("noise_profile_id", different_profile.model_errors["draft"])

    def test_bad_profile_is_degraded_without_failing_capture_or_changing_saved_models(self):
        self.collect("front", 0, [0, 0, 0])
        original = self.service.draft_path.read_bytes()
        self.config["algorithm"] = {"noise_profile_path": "data/missing-profile.npz"}
        with self.assertLogs("audio_service.localization", level="WARNING"):
            service = self.make_service()
        service.refresh_playback()
        service.process(self.samples)
        result = service.snapshot()
        self.assertTrue(result["online"])
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["reason"], "noise_profile_unavailable")
        self.assertIsNotNone(result["configuration_error"])
        self.assertFalse(result["valid"])
        self.assertIsNone(result["azimuth_deg"])
        with self.assertRaises(LocalizationError) as error:
            service.start_calibration("left", 45)
        self.assertEqual(error.exception.code, "noise_profile_unavailable")
        self.assertEqual(service.draft_path.read_bytes(), original)
        self.config["algorithm"]["noise_profile_path"] = "../outside.npz"
        with self.assertLogs("audio_service.localization", level="WARNING"):
            service = self.make_service()
        self.assertIn("data directory", service.profile_error)

    def test_new_calibration_keeps_only_joint_inliers_and_persists_quality(self):
        self.service.refresh_playback()
        self.service.start_calibration("front", 0, 3)
        for index in range(15):
            self.clock.value += .1
            self.service.localizer.result["pairs_tdoa_samples"] = [1, 2, 1] if index < 14 else [11, 12, 1]
            self.service.process(self.samples, {"sequence": index})
        self.clock.value += 2
        result = self.service.calibration_status()["last_capture"]
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["accepted_frames"], 15)
        self.assertEqual(result["template"]["accepted_frames"], 14)
        self.assertEqual(result["template"]["delays_samples"], [1, 2, 1])
        self.assertEqual(result["template"]["sample_quality"]["outlier_samples"], 1)
        self.assertEqual(self.make_service().draft["front"]["sample_quality"]["inlier_samples"], 14)

    def test_new_calibration_rejects_excess_outliers_without_replacing_old_draft(self):
        self.collect("front", 0, [1, 2, 1])
        previous = copy.deepcopy(self.service.draft["front"])
        self.service.refresh_playback()
        self.service.start_calibration("front", 0, 3)
        for index in range(15):
            self.clock.value += .1
            self.service.localizer.result["pairs_tdoa_samples"] = [2, 3, 1] if index < 12 else [12, 13, 1]
            self.service.process(self.samples)
        self.clock.value += 2
        result = self.service.calibration_status()["last_capture"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "insufficient_calibration_support")
        self.assertIn("too_many_outliers", result["sample_quality"]["reasons"])
        self.assertEqual(self.service.draft["front"], previous)

    def test_recent_bearing_is_separate_from_live_and_not_refreshed_by_quiet(self):
        self.calibrate_configured_geometry()
        self.service.localizer.result.update(label="left", source="srp_phat_empirical")
        self.service.process(self.samples)
        self.clock.value += .2
        self.service.localizer.result.update(valid=False, speech_active=False, reason="silence")
        self.service.process(self.samples)
        result = self.service.snapshot()
        self.assertFalse(result["valid"])
        self.assertIsNone(result["azimuth_deg"])
        self.assertTrue(result["recent_observation"]["available"])
        self.assertFalse(result["recent_observation"]["is_current"])
        self.assertEqual(result["recent_observation"]["age_ms"], 200)
        self.clock.value += 3
        self.assertFalse(self.service.snapshot()["recent_observation"]["available"])

    def test_recent_bearing_is_revoked_on_conflicting_candidate_gap_and_stop(self):
        self.calibrate_configured_geometry()
        self.service.localizer.result.update(label="left", source="srp_phat_empirical")
        self.service.process(self.samples, {"sequence": 1})
        self.clock.value += .1
        self.service.localizer.result.update(valid=False, candidate_accepted=True, candidate_label="right")
        self.service.process(self.samples, {"sequence": 2})
        recent = self.service.snapshot()["recent_observation"]
        self.assertFalse(recent["available"])
        self.assertEqual(recent["reason"], "direction_change_pending")
        self.clock.value += .1
        self.service.localizer.result.update(valid=True, candidate_accepted=False, label="left")
        self.service.process(self.samples, {"sequence": 3})
        self.clock.value += .1
        self.service.localizer.result["valid"] = False
        self.service.process(self.samples, {"sequence": 5})
        self.assertFalse(self.service.snapshot()["recent_observation"]["available"])
        self.assertEqual(self.service.snapshot()["recent_observation"]["reason"], "capture_discontinuity")
        self.clock.value += .1
        self.service.localizer.result["valid"] = True
        self.service.process(self.samples, {"sequence": 6})
        self.service.stop()
        self.assertFalse(self.service.snapshot()["recent_observation"]["available"])

    def test_backlogged_valid_frame_does_not_create_a_new_recent_bearing(self):
        self.calibrate_configured_geometry()
        self.service.process(self.samples, {"captured_mono": self.clock.value - 1})
        self.assertFalse(self.service.snapshot()["recent_observation"]["available"])

    def test_recent_bearing_is_unavailable_offline_or_with_model_errors(self):
        self.calibrate_configured_geometry()
        self.service.process(self.samples)
        self.service.capture.online = False
        value = self.service.snapshot()["recent_observation"]
        self.assertFalse(value["available"])
        self.assertEqual(value["reason"], "capture_unavailable")
        self.service.capture.online = True
        self.service.model_errors["draft"] = "processing_version mismatch"
        value = self.service.snapshot()["recent_observation"]
        self.assertFalse(value["available"])
        self.assertEqual(value["reason"], "model_error")

    def test_commit_clears_recent_bearing_and_legacy_quality_remains_limited(self):
        self.calibrate_configured_geometry()
        for label, angle, delays in [("front", 0, [0, 0, 0]), ("left", 45, [-2, -1, 1]),
                                     ("right", -45, [2, 1, -1])]:
            self.collect(label, angle, delays)
        # Calibration intentionally gives the raw-delay DSP exclusive use of
        # capture frames; one normal frame after collection restores a recent
        # active-model observation before the model swap below.
        self.clock.value += .1
        self.service.process(self.samples)
        self.assertTrue(self.service.snapshot()["recent_observation"]["available"])
        self.service.commit_calibration()
        self.assertFalse(self.service.snapshot()["recent_observation"]["available"])
        saved = json.loads(self.service.calibration_path.read_text())
        for item in saved["templates"]:
            item.pop("sample_quality", None)
        self.service.calibration_path.write_text(json.dumps(saved))
        restarted = self.make_service()
        self.assertTrue(restarted.calibration_status()["calibrated"])
        self.assertEqual(restarted.calibration_status()["active_quality"]["quality"], "limited")

    def test_old_duplicate_nan_and_future_captures_cannot_replace_a_newer_direction(self):
        self.calibrate_configured_geometry()
        self.service.localizer.result.update(label="left", candidate_label="left", candidate_accepted=True)
        self.service.process(self.samples, {"captured_mono": 100.0})
        self.clock.value = 100.1
        self.service.localizer.result.update(label="right", candidate_label="right", azimuth_deg=-45)
        for captured in (99.9, 100.0, float("nan"), float("inf"), 200.0):
            rejected = self.service.process(self.samples, {"captured_mono": captured})
            self.assertFalse(rejected["valid"])
            result = self.service.snapshot()
            self.assertEqual(result["label"], "left")
            self.assertEqual(result["last_valid"]["label"], "left")
            self.assertEqual(result["recent_observation"]["label"], "left")
            self.assertEqual(result["observation_age_ms"], 100)
        self.assertEqual(self.service.metrics["out_of_order_chunks"], 2)
        self.assertEqual(self.service.metrics["invalid_timestamp_chunks"], 3)
        self.assertEqual(self.service.metrics["processed_chunks"], 1)

    def test_stale_newer_capture_never_refreshes_last_valid_or_recent(self):
        self.calibrate_configured_geometry()
        self.service.localizer.result.update(label="left", candidate_accepted=True)
        self.service.process(self.samples, {"captured_mono": 100})
        self.clock.value = 101.1
        self.service.refresh_playback()
        self.service.localizer.result.update(label="right", candidate_label="right", azimuth_deg=-45)
        result = self.service.process(self.samples, {"captured_mono": 100.1})
        self.assertFalse(result["valid"])
        self.assertFalse(result["candidate_accepted"])
        self.assertEqual(result["reason"], "stale")
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot["last_valid"]["label"], "left")
        self.assertEqual(snapshot["recent_observation"]["label"], "left")
        self.assertEqual(snapshot["recent_observation"]["age_ms"], 1100)
        self.assertEqual(self.service.metrics["stale_chunks"], 1)

    def test_worker_exception_revokes_recent_and_all_fresh_candidate_flags(self):
        self.calibrate_configured_geometry()
        self.service.localizer.result.update(label="left", candidate_accepted=True, candidate_label="left")
        self.service.process(self.samples, {"sequence": 1})
        self.clock.value += .1
        def broken(_samples):
            raise RuntimeError("synthetic DSP failure")
        self.service.localizer.process = broken
        thread = threading.Thread(target=self.service._worker_loop)
        try:
            with self.assertLogs("audio_service.localization", level="ERROR"):
                thread.start()
                self.service.offer(self.samples, {"captured_mono": self.clock.value, "sequence": 2})
                deadline = time.monotonic() + 2
                while not self.service.metrics["processing_errors"] and time.monotonic() < deadline:
                    time.sleep(.005)
            result = self.service.snapshot()
            self.assertEqual(result["reason"], "processing_error")
            self.assertEqual(result["status"], "degraded")
            self.assertFalse(result["valid"])
            self.assertFalse(result["candidate_accepted"])
            self.assertIsNone(result["candidate_label"])
            self.assertFalse(result["dsp_processed"])
            self.assertFalse(result["recent_observation"]["available"])
            self.assertEqual(self.service.localizer.resets, 1)
            self.assertEqual(result["last_valid"]["label"], "left")
        finally:
            self.service.stop_event.set()
            thread.join(timeout=2)

    def test_runtime_policy_is_stable_when_playback_skips_dsp(self):
        self.service.localizer.temporal_policy = "fresh_consecutive_v1"
        self.service.localizer.temporal_confirmation_frames = 2
        self.service.process(self.samples)
        normal = self.service.snapshot()["runtime_policy"]
        self.clock.value += .1
        self.playback = True
        self.service.refresh_playback()
        self.service.process(self.samples)
        blocked = self.service.snapshot()
        self.assertEqual(blocked["runtime_policy"], normal)
        self.assertEqual(normal, {"temporal_policy": "fresh_consecutive_v1", "temporal_confirmation_frames": 2,
                                 "recent_observation_max_age_ms": 3000, "stale_after_ms": 500})
        self.assertFalse(blocked["dsp_processed"])

    def test_offline_current_cannot_revive_until_new_capture_resets_confirmation(self):
        self.calibrate_configured_geometry()
        localizer = self.service.localizer
        localizer.result.update(label="left", candidate_label="left", candidate_accepted=True)
        self.service.process(self.samples)
        self.clock.value += .1
        self.service.capture.online = False
        offline = self.service.snapshot()
        self.assertFalse(offline["valid"])
        self.assertIsNone(offline["label"])
        self.service.capture.online = True
        restored = self.service.snapshot()
        self.assertFalse(restored["valid"])
        self.assertFalse(restored["candidate_accepted"])
        self.assertIsNone(restored["label"])
        self.assertEqual(restored["last_valid"]["label"], "left")
        def reset_to_warmup():
            localizer.resets += 1
            localizer.result.update(valid=False, warmup=True, candidate_accepted=False)
        localizer.reset = reset_to_warmup
        self.clock.value += .1
        warmup = self.service.process(self.samples)
        self.assertEqual(localizer.resets, 1)
        self.assertFalse(warmup["valid"])
        self.clock.value += .1
        localizer.result.update(valid=True, warmup=False, label="right", candidate_label="right")
        current = self.service.process(self.samples)
        self.assertTrue(current["valid"])
        self.assertEqual(current["label"], "right")

    def test_stale_current_clears_label_but_fresh_pending_candidate_stays_explicit(self):
        self.calibrate_configured_geometry()
        self.service.localizer.result.update(label="left", candidate_label="left", candidate_accepted=True)
        self.service.process(self.samples)
        self.clock.value += .6
        stale = self.service.snapshot()
        self.assertFalse(stale["valid"])
        self.assertIsNone(stale["label"])
        self.assertFalse(stale["candidate_accepted"])
        self.service.localizer.result.update(valid=False, label="right", candidate_label="right", candidate_accepted=True,
                                             reason="temporal_confirmation")
        pending = self.service.process(self.samples)
        self.assertFalse(pending["valid"])
        self.assertIsNone(pending["label"])
        self.assertTrue(pending["candidate_accepted"])
        self.assertEqual(pending["candidate_label"], "right")

    def test_offline_during_dsp_cannot_republish_inflight_current(self):
        self.calibrate_configured_geometry()
        result = copy.deepcopy(self.service.localizer.result)
        def offline_while_processing(_samples):
            self.service.capture.online = False
            self.service.snapshot()
            self.service.capture.online = True
            return {**result, "label": "left", "candidate_accepted": True, "candidate_label": "left"}
        self.service.localizer.process = offline_while_processing
        value = self.service.process(self.samples)
        self.assertFalse(value["valid"])
        self.assertIsNone(value["label"])
        self.assertIsNone(self.service.last_valid)
        self.assertFalse(self.service.snapshot()["valid"])


if __name__ == "__main__":
    unittest.main()
