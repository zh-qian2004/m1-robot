"""Synthetic array tests: timing/geometry/empirical calibration and invalid data."""
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from localization.dsp import Localizer, PAIRS


FS = 16000
POSITIONS = np.array([[0, -0.035, 0], [0, 0.035, 0], [0, 0, 0.045]])


def direction(azimuth, elevation):
    az, el = np.radians(azimuth), np.radians(elevation)
    return np.array([np.cos(el)*np.cos(az), np.cos(el)*np.sin(az), np.sin(el)])


def delays_for(azimuth, elevation, positions=POSITIONS, offsets=None):
    arrivals = -positions @ direction(azimuth, elevation) * FS / 343
    if offsets is not None:
        arrivals += np.asarray(offsets)
    return arrivals


def pair_delays(arrivals):
    return [float(arrivals[i]-arrivals[j]) for i, j in PAIRS]


def coherent_pcm(arrivals, count=1024, seed=11):
    """Band-limited common source with exact fractional frequency-domain delays."""
    rng = np.random.default_rng(seed)
    length = count*8
    spectrum = np.fft.rfft(rng.standard_normal(length))
    frequencies = np.fft.rfftfreq(length)
    spectrum[(frequencies < 350/FS) | (frequencies > 3200/FS)] = 0
    channels = [np.fft.irfft(spectrum * np.exp(-2j*np.pi*frequencies*delay), n=length)
                for delay in arrivals]
    values = np.column_stack(channels)[count*3:count*4]
    values *= 0.12 / np.sqrt(np.mean(values**2))
    return values


def geometry_config(**overrides):
    return {"sample_rate": FS, "microphones_m": POSITIONS.tolist(), "calibrated": True,
            "geometry_version": "test-face-array-v1", "min_stable_frames": 3,
            **overrides}


def settle(localizer, pcm, frames=4):
    result = None
    for _ in range(frames):
        result = localizer.process(pcm)
    return result


class LocalizationDspTest(unittest.TestCase):
    def test_horizontal_geometry_estimates_full_circle_and_uses_base_frame(self):
        positions = np.array([[-0.04, 0, 0], [0.02, -0.04, 0], [0.02, 0.04, 0]])
        config = geometry_config(microphones_m=positions.tolist(), estimate_elevation=False,
                                 azimuth_range_deg=[-180, 180], azimuth_step_deg=2,
                                 geometry_version="test-horizontal-360-v1")
        for azimuth in [-179, -135, -90, -30, 0, 45, 90, 135, 179]:
            with self.subTest(azimuth=azimuth):
                pcm = coherent_pcm(delays_for(azimuth, 0, positions=positions), seed=31)
                result = settle(Localizer(config), pcm)
                self.assertTrue(result["valid"], result)
                error = abs((result["azimuth_deg"]-azimuth+180) % 360-180)
                self.assertLess(error, 4)
                self.assertIsNone(result["elevation_deg"])
                self.assertEqual(result["frame"], "base_link")
                self.assertEqual(result["source"], "srp_phat_geometry_2d")
                self.assertEqual(result["calibrated_scope"], "horizontal_360")

    def test_horizontal_geometry_validates_pair_weights(self):
        positions = [[-0.04, 0, 0], [0.02, -0.04, 0], [0.02, 0.04, 0]]
        with self.assertRaisesRegex(ValueError, "pair_weights"):
            Localizer(geometry_config(microphones_m=positions, estimate_elevation=False,
                                      pair_weights=[1, 0, 1]))

    def test_optimized_energy_and_coherence_match_full_inverse_fft_reference(self):
        # Retain an independent full-IFFT reference for the reduced-work path.
        # No change in confidence thresholds is needed to gain the speedup.
        localizer = Localizer()
        for count in [512, 1024, 512]:
            pcm = coherent_pcm([0, 2.5, -1.75], count=count)
            _, lags, delays, coherences, _, band_powers, _ = localizer._curves(pcm)
            nfft = 1 << (2*count-1).bit_length()
            window = np.hanning(count)
            spectrum = np.fft.rfft((pcm-np.mean(pcm, axis=0))*window[:, None], n=nfft, axis=0)
            frequencies = np.fft.rfftfreq(nfft, 1/FS)
            spectrum[(frequencies < 250) | (frequencies > 4000)] = 0
            energies = np.sum(np.fft.irfft(spectrum, n=nfft, axis=0)**2, axis=0)
            np.testing.assert_allclose(band_powers, energies/np.sum(window**2), rtol=1e-12, atol=1e-14)
            for pair, (first, second) in enumerate(PAIRS):
                curve = np.fft.irfft(spectrum[:, first]*np.conj(spectrum[:, second]),
                                     n=nfft*localizer.interpolation)*localizer.interpolation
                indices = np.rint(lags[pair]*localizer.interpolation).astype(int) % len(curve)
                reference = np.interp(delays[pair], lags[pair], curve[indices])
                reference /= np.sqrt(energies[first]*energies[second])
                self.assertAlmostEqual(coherences[pair], np.clip(reference, 0, 1), places=12)

    def test_fractional_tdoa_sign_and_pair_consistency(self):
        arrivals = np.array([0, 2.5, -1.75])
        result = Localizer().process(coherent_pcm(arrivals))
        np.testing.assert_allclose(result["raw_tdoa_samples"], pair_delays(arrivals), atol=0.12)
        self.assertLess(result["tdoa_consistency_samples"], 0.15)
        self.assertEqual(result["reason"], "uncalibrated")
        self.assertFalse(result["valid"])
        self.assertIsNone(result["azimuth_deg"])
        self.assertGreater(result["peak_ratio"], 1)
        self.assertIsNone(result["spatial_peak_ratio"])

    def test_known_geometry_estimates_left_and_right_with_elevation(self):
        for azimuth, elevation in [(-42, 35), (33, 20), (0, 50)]:
            with self.subTest(azimuth=azimuth, elevation=elevation):
                result = settle(Localizer(geometry_config()), coherent_pcm(delays_for(azimuth, elevation)))
                self.assertTrue(result["valid"], result)
                self.assertLess(abs(result["azimuth_deg"]-azimuth), 4)
                self.assertLess(abs(result["elevation_deg"]-elevation), 6)
                self.assertEqual(result["frame"], "mic_array")

    def test_integer_pcm_matches_normalized_input(self):
        pcm = coherent_pcm(delays_for(27, 30))
        result = settle(Localizer(geometry_config()), np.rint(pcm*32768).astype(np.int16))
        self.assertTrue(result["valid"], result)
        self.assertLess(abs(result["azimuth_deg"]-27), 4)

    def test_fixed_channel_delays_are_part_of_the_geometry_model(self):
        offsets = [0, 0.7, -0.4]
        result = settle(Localizer(geometry_config(channel_delay_samples=offsets)),
                        coherent_pcm(delays_for(-30, 25, offsets=offsets)))
        self.assertTrue(result["valid"], result)
        self.assertLess(abs(result["azimuth_deg"]+30), 4)
        self.assertLess(abs(result["elevation_deg"]-25), 6)

    def test_stability_gate_and_silence_do_not_reuse_a_valid_angle(self):
        localizer = Localizer(geometry_config())
        pcm = coherent_pcm(delays_for(30, 20))
        first = localizer.process(pcm)
        self.assertFalse(first["valid"])
        self.assertEqual(first["reason"], "unstable")
        self.assertTrue(settle(localizer, pcm)["valid"])
        silent = localizer.process(np.zeros((1024, 3), dtype=np.int16))
        self.assertFalse(silent["valid"])
        self.assertIsNone(silent["azimuth_deg"])
        self.assertEqual(silent["reason"], "silence")
        self.assertFalse(silent["speech_activity_estimate"])

    def test_reset_preserves_learned_noise_but_rebuilds_direction_history(self):
        localizer = Localizer(geometry_config())
        quiet = np.random.default_rng(32).normal(0, 10**(-78/20), (1024, 3))
        for _ in range(100):
            localizer.process(quiet)
        pcm = coherent_pcm(delays_for(30, 20))
        before = settle(localizer, pcm)
        self.assertTrue(before["valid"], before)
        self.assertLess(before["noise_floor_dbfs"], -75)
        localizer.reset()
        after = localizer.process(pcm)
        self.assertEqual(after["noise_floor_dbfs"], before["noise_floor_dbfs"])
        self.assertEqual(after["snr_db"], before["snr_db"])
        self.assertEqual(after["activity_gates"], before["activity_gates"])
        self.assertEqual(after["stable_frames"], 1)
        self.assertFalse(after["valid"])
        self.assertTrue(settle(localizer, pcm)["valid"])
        localizer.reset(hard=True)
        hard = localizer.process(pcm)
        self.assertEqual(hard["noise_floor_dbfs"], -65)
        self.assertEqual(hard["stable_frames"], 1)

    def test_service_queue_gap_keeps_noise_and_requires_new_stable_frames(self):
        from localization.service import LocalizationService

        class NoHardwareCapture:
            def __init__(self, config):
                pass

            def snapshot(self):
                return {"online": True}

        with tempfile.TemporaryDirectory() as root:
            capture_clock = [100.0]
            service = LocalizationService({"algorithm": geometry_config()}, root,
                                          capture_factory=NoHardwareCapture,
                                          playback_reader=lambda: False, clock=lambda: capture_clock[0])
            service.refresh_playback()

            def process_chunk(samples, sequence):
                capture_clock[0] = 100.0 + sequence*0.064
                service.refresh_playback()
                return service.process(samples, {"sequence": sequence, "captured_mono": capture_clock[0]})

            quiet = np.random.default_rng(32).normal(0, 10**(-78/20), (1024, 3))
            for sequence in range(1, 101):
                process_chunk(quiet, sequence)
            pcm = coherent_pcm(delays_for(30, 20))
            for sequence in range(101, 105):
                before = process_chunk(pcm, sequence)
            self.assertTrue(before["valid"], before)
            after = process_chunk(pcm, 106)
            self.assertEqual(service.metrics["sequence_gaps"], 1)
            self.assertEqual(after["noise_floor_dbfs"], before["noise_floor_dbfs"])
            self.assertEqual(after["snr_db"], before["snr_db"])
            self.assertFalse(after["valid"])
            self.assertEqual(after["stable_frames"], 1)
            self.assertFalse(process_chunk(pcm, 107)["valid"])
            self.assertTrue(process_chunk(pcm, 108)["valid"])

    def test_activity_diagnostics_explain_absolute_floor_without_changing_it(self):
        pcm = coherent_pcm([0, 2.5, -1.75])
        pcm *= 10**(-58/20) / np.sqrt(np.median(np.mean(pcm**2, axis=0)))
        result = Localizer().process(pcm)
        self.assertEqual(result["activity_gates"], {"absolute_level": False, "snr": True, "spectral": True})
        self.assertEqual(result["noise_floor_dbfs"], -65)
        self.assertEqual(result["effective_thresholds"]["absolute_level_dbfs"], -55)
        self.assertEqual(result["effective_thresholds"]["min_snr_db"], 6)
        self.assertEqual(result["effective_thresholds"]["snr_level_dbfs"], -59)
        self.assertEqual(result["effective_thresholds"]["activity_level_dbfs"], -55)
        self.assertAlmostEqual(result["speech_band_level_db"]-result["noise_floor_dbfs"],
                               result["snr_db"], places=2)

    def test_weak_high_snr_coherent_source_does_not_raise_noise_floor(self):
        pcm = coherent_pcm([0, 2.5, -1.75])
        pcm *= 10**(-58/20) / np.sqrt(np.median(np.mean(pcm**2, axis=0)))
        localizer = Localizer()
        for _ in range(32):
            result = localizer.process(pcm)
            self.assertFalse(result["valid"])
            self.assertFalse(result["speech_active"])
            self.assertEqual(result["activity_gates"], {"absolute_level": False, "snr": True, "spectral": True})
            self.assertEqual(result["reason"], "silence")
            self.assertEqual(result["noise_floor_dbfs"], -65)
            self.assertFalse(result["noise_updated"])
            self.assertEqual(result["noise_update_reason"], "protected_weak_coherent_signal")
        self.assertEqual(localizer._noise_floor, -65)

    def test_silence_and_low_snr_coherent_input_can_still_update_noise(self):
        localizer = Localizer()
        for _ in range(32):
            result = localizer.process(np.zeros((1024, 3)))
            self.assertTrue(result["noise_updated"])
            self.assertEqual(result["noise_update_reason"], "below_absolute_low_snr")
        self.assertLess(localizer._noise_floor, -90)
        # Coherence alone must not freeze a source without a SNR margin.
        localizer = Localizer({"initial_noise_floor_dbfs": -60})
        pcm = coherent_pcm([0, 2.5, -1.75])
        pcm *= 10**(-58/20) / np.sqrt(np.median(np.mean(pcm**2, axis=0)))
        for _ in range(32):
            result = localizer.process(pcm)
            self.assertGreater(min(result["pair_coherence"]), 0.9)
            self.assertFalse(result["activity_gates"]["snr"])
            self.assertTrue(result["noise_updated"])
        self.assertGreater(localizer._noise_floor, -59)

    def test_unrelated_weak_broadband_background_adapts_despite_initial_snr(self):
        pcm = np.column_stack([coherent_pcm([0, 0, 0], seed=seed)[:, 0]
                               for seed in [11, 17, 23]])
        pcm *= 10**(-58/20) / np.sqrt(np.median(np.mean(pcm**2, axis=0)))
        localizer = Localizer()
        first = localizer.process(pcm)
        self.assertTrue(first["activity_gates"]["snr"], first)
        self.assertTrue(first["activity_gates"]["spectral"])
        self.assertEqual(first["noise_update_reason"], "below_absolute_incoherent")
        for _ in range(31):
            result = localizer.process(pcm)
            self.assertTrue(result["noise_updated"])
            self.assertFalse(result["valid"])
        self.assertGreater(localizer._noise_floor, -60)

    def test_weak_narrowband_source_is_not_protected_as_broadband_signal(self):
        time = np.arange(1024) / FS
        pcm = np.column_stack([np.sin(2*np.pi*800*(time-delay/FS)) for delay in [0, 1.2, -0.7]])
        pcm *= 10**(-58/20) / np.sqrt(np.median(np.mean(pcm**2, axis=0)))
        result = Localizer().process(pcm)
        self.assertTrue(result["activity_gates"]["snr"])
        self.assertFalse(result["activity_gates"]["spectral"])
        self.assertFalse(result["speech_active"])
        self.assertTrue(result["noise_updated"])
        self.assertEqual(result["noise_update_reason"], "below_absolute_narrowband")

    def test_unrelated_loud_noise_does_not_get_a_valid_direction(self):
        localizer = Localizer(geometry_config())
        rng = np.random.default_rng(29)
        for _ in range(15):
            result = localizer.process(rng.normal(0, 0.12, (1024, 3)))
            self.assertFalse(result["valid"], result)
            self.assertIn(result["reason"], ("incoherent", "inconsistent_delays"))

    def test_coherent_hum_and_single_tone_are_not_activity_for_calibration(self):
        time = np.arange(1024) / FS
        for frequency in [80, 800]:
            pcm = np.column_stack([0.15*np.sin(2*np.pi*frequency*(time-delay/FS))
                                   for delay in [0, 1.2, -0.7]])
            result = settle(Localizer(geometry_config()), pcm)
            self.assertFalse(result["valid"], result)
            self.assertFalse(result["speech_activity_estimate"], result)
            self.assertIn(result["reason"], ("silence", "narrowband"))

    def test_clipped_input_is_rejected(self):
        pcm = np.sign(coherent_pcm(delays_for(20, 15))) * 0.999
        result = settle(Localizer(geometry_config()), pcm)
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "clipped")

    def test_unmeasured_geometry_cannot_be_enabled_by_boolean_alone(self):
        result = settle(Localizer({"calibrated": True}), coherent_pcm([0, 0, 0]))
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "uncalibrated")

    def test_collinear_geometry_is_rejected(self):
        positions = [[0, -0.03, 0], [0, 0, 0], [0, 0.03, 0]]
        result = Localizer(geometry_config(microphones_m=positions)).process(coherent_pcm([0, 0, 0]))
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "degenerate_geometry")

    def test_planar_mirror_peak_does_not_claim_unique_three_dimensional_direction(self):
        positions = np.array([[-0.03, 0, 0], [0.03, 0, 0], [0, 0.04, 0]])
        arrivals = delays_for(20, 35, positions=positions)
        result = settle(Localizer(geometry_config(microphones_m=positions.tolist())), coherent_pcm(arrivals))
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "ambiguous")

    def test_empirical_templates_return_only_a_discrete_calibrated_label(self):
        templates = [{"azimuth_deg": az, "elevation_deg": None,
                      "label": label, "delays_samples": pair_delays(delays_for(az, 20))}
                     for az, label in [(-45, "right"), (0, "center"), (45, "left")]]
        config = {"calibration_templates": templates, "calibrated": True,
                  "geometry_version": "empirical-v1"}
        for azimuth, label in [(-45, "right"), (0, "center"), (45, "left")]:
            with self.subTest(azimuth=azimuth):
                result = settle(Localizer(config), coherent_pcm(delays_for(azimuth, 20)))
                self.assertTrue(result["valid"], result)
                self.assertEqual(result["label"], label)
                self.assertEqual(result["azimuth_deg"], azimuth)
                self.assertIsNone(result["elevation_deg"])
                self.assertEqual(result["source"], "srp_phat_empirical")
                self.assertEqual(result["calibrated_scope"], "front_calibration_height")
                self.assertEqual(result["resolution_deg"], 45)

    def test_empirical_calibration_requires_three_distinct_templates(self):
        template = {"azimuth_deg": 0, "delays_samples": [0, 0, 0]}
        for templates in [[template], [template, template],
                          [{**template, "azimuth_deg": az} for az in [-45, 0, 45]]]:
            result = settle(Localizer({"calibration_templates": templates, "calibrated": True}),
                            coherent_pcm([0, 0, 0]))
            self.assertFalse(result["valid"])
            self.assertIn(result["reason"], ("insufficient_calibration", "indistinguishable_calibration_templates"))

    def test_empirical_templates_must_be_separated_beyond_measured_jitter(self):
        for spacing, mad in [(0.1, 0), (1, 0.25)]:
            templates = [{"azimuth_deg": angle,
                          "delays_samples": [sign*spacing, sign*spacing/2, -sign*spacing/2],
                          "tdoa_mad_samples": [mad]*3}
                         for sign, angle in [(-1, -45), (0, 0), (1, 45)]]
            result = settle(Localizer({"calibrated": True, "calibration_templates": templates}),
                            coherent_pcm([0, 0, 0]))
            self.assertFalse(result["valid"], result)
            self.assertEqual(result["reason"], "indistinguishable_calibration_templates")

    def test_empirical_templates_are_still_gated_by_calibration_noise_and_clipping(self):
        templates = [{"azimuth_deg": az, "delays_samples": pair_delays(delays_for(az, 20))}
                     for az in [-45, 0, 45]]
        pcm = coherent_pcm(delays_for(0, 20))
        result = settle(Localizer({"calibration_templates": templates}), pcm)
        self.assertEqual(result["reason"], "uncalibrated")
        noise = np.random.default_rng(97).normal(0, 0.1, (1024, 3))
        result = settle(Localizer({"calibration_templates": templates, "calibrated": True}), noise)
        self.assertFalse(result["valid"])
        result = Localizer({"calibration_templates": templates, "calibrated": True}).process(np.sign(pcm)*0.999)
        self.assertEqual(result["reason"], "clipped")

    def test_nan_and_channel_shape_are_rejected_as_invalid_input(self):
        for samples in [np.zeros((512, 1)), np.zeros((3,)), np.full((512, 3), np.nan)]:
            with self.assertRaises(ValueError):
                Localizer().process(samples)


if __name__ == "__main__":
    unittest.main()
