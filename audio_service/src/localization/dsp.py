"""Three-channel GCC/SRP-PHAT using NumPy, with explicit calibration gating.

Coordinates use +x forward, +y left, +z up. Pair order is (0,1), (0,2),
(1,2), and a positive delay means the first microphone received sound later.
Input floats are normalized PCM in [-1, 1]; integer input is signed PCM16.

The activity gate is an energy/noise estimate, not a speech classifier.
``quality_score`` describes signal/peak/stability evidence, not probability.
"""
from __future__ import annotations

import math

import numpy as np


PAIRS = ((0, 1), (0, 2), (1, 2))


def empirical_templates_separable(templates, minimum_distance=0.5):
    """Require distinct frame-level delays, including measured calibration jitter.

    A fraction of an interpolation bin is not useful separation. Three pooled
    robust standard deviations additionally prevent noisy medians from looking
    like reliable, distinct directions.
    """
    delays = [np.asarray(item["delays_samples"], dtype=float) for item in templates]
    spreads = [np.asarray(item.get("tdoa_mad_samples", [0, 0, 0]), dtype=float)
               for item in templates]
    if any(value.shape != (3,) or not np.all(np.isfinite(value)) or np.any(value < 0)
           for value in spreads):
        return False
    for index, first in enumerate(delays):
        for other in range(index + 1, len(delays)):
            uncertainty = 3.0 * 1.4826 * np.linalg.norm(np.hypot(spreads[index], spreads[other]))
            if np.linalg.norm(first - delays[other]) < max(minimum_distance, uncertainty):
                return False
    return True


def _unit_direction(azimuth, elevation):
    azimuth, elevation = np.radians(azimuth), np.radians(elevation)
    return np.array([np.cos(elevation) * np.cos(azimuth),
                     np.cos(elevation) * np.sin(azimuth), np.sin(elevation)])


def _db(power):
    return 10.0 * math.log10(max(float(power), 1e-12))


def _float_pcm(samples):
    original = np.asarray(samples)
    if original.ndim != 2 or original.shape[1] != 3 or original.shape[0] < 32:
        raise ValueError("localization input must have shape (N, 3), N >= 32")
    if original.shape[0] > 16384:
        raise ValueError("localization windows must not exceed 16384 samples")
    if original.dtype.kind not in "if":
        raise ValueError("localization input must be signed PCM16 or normalized float")
    if not np.all(np.isfinite(original)):
        raise ValueError("localization input contains NaN or infinity")
    values = original.astype(np.float64)
    if original.dtype.kind == "i":
        values /= 32768.0
    elif np.max(np.abs(values), initial=0.0) > 1.001:
        raise ValueError("floating point localization PCM must be normalized to [-1, 1]")
    return values


class Localizer:
    """Stateful passive observer; it never controls audio or robot motion.

    Supported calibration modes:
      * ``microphones_m``: measured 3x3 positions and optional channel delays;
      * ``calibration_templates``: >=3 labelled empirical delay vectors, useful
        for coarse azimuth at the calibration height without measured geometry.
    Neither mode produces valid angles until ``calibrated`` is explicitly true.
    """

    def __init__(self, config=None):
        self.config = dict(config or {})
        c = self.config
        self.sample_rate = int(c.get("sample_rate", 16000))
        self.sound_speed = float(c.get("sound_speed_m_s", 343.0))
        if self.sample_rate <= 0 or self.sound_speed <= 0:
            raise ValueError("sample_rate and sound_speed_m_s must be positive")
        self.calibrated = c.get("calibrated") is True
        self.geometry_version = str(c.get("geometry_version", "unconfigured"))
        self.interpolation = max(4, min(32, int(c.get("interpolation", 16))))
        self.low_hz = max(0.0, float(c.get("low_hz", 250)))
        self.high_hz = min(self.sample_rate * 0.49, float(c.get("high_hz", 4000)))
        if self.high_hz <= self.low_hz:
            raise ValueError("high_hz must be greater than low_hz")
        self.min_level_dbfs = float(c.get("min_level_dbfs", -55))
        self.min_snr_db = float(c.get("min_snr_db", 6))
        self.min_coherence = float(c.get("min_pair_coherence", 0.38))
        self.min_peak_ratio = float(c.get("min_peak_ratio", 1.035))
        self.min_spectral_bins = float(c.get("min_spectral_effective_bins", 6))
        self.max_clip_ratio = float(c.get("max_clip_ratio", 0.01))
        self.max_consistency = float(c.get("max_tdoa_consistency_samples", 0.8))
        self.min_stable_frames = max(1, int(c.get("min_stable_frames", 3)))
        self.stability_angle_deg = float(c.get("stability_angle_deg", 18))
        self.smoothing_alpha = min(1.0, max(0.01, float(c.get("smoothing_alpha", 0.45))))
        self._initial_noise = float(c.get("initial_noise_floor_dbfs", -65))
        self._pair_bias = np.zeros(3)
        delays = np.asarray(c.get("channel_delay_samples", [0, 0, 0]), dtype=float)
        if delays.shape != (3,) or not np.all(np.isfinite(delays)):
            raise ValueError("channel_delay_samples must contain three finite values")
        self._pair_bias = np.array([delays[i] - delays[j] for i, j in PAIRS])
        self._pair_weights = np.asarray(c.get("pair_weights", [1, 1, 1]), dtype=float)
        if (self._pair_weights.shape != (3,) or not np.all(np.isfinite(self._pair_weights))
                or np.any(self._pair_weights <= 0)):
            raise ValueError("pair_weights must contain three finite positive values")
        self._pair_weights /= float(np.mean(self._pair_weights))
        self._estimate_elevation = c.get("estimate_elevation", True) is not False
        self._geometry_error = None
        self._templates = []
        self._positions = None
        self._candidate_angles = np.empty((0, 2))
        self._candidate_vectors = np.empty((0, 3))
        self._candidate_delays = np.empty((0, 3))
        self._labels = []
        self._resolution_deg = None
        self._mode = "unconfigured"
        self._window_cache = None
        self._noise_profile = None
        self._spectral_history = []
        self._spectral_power_sum = None
        self._spectral_cross_sum = None
        self._averaged_cross = None
        self._averaged_power = None
        self._averaged_energies = None
        self._profile_channel_levels = None
        self._profile_clip_ratio = 0.
        self._fingerprint = None
        self._srp = None
        self._fusion_enabled = c.get("srp_fingerprint_fusion_model") is not None
        self.srp_min_score = float(c.get("srp_min_score", 0.35))
        self.srp_min_margin = float(c.get("srp_min_margin", 0.05))
        if (not math.isfinite(self.srp_min_score) or not 0 <= self.srp_min_score <= 1
                or not math.isfinite(self.srp_min_margin) or not 0 < self.srp_min_margin <= 2):
            raise ValueError("SRP score and margin thresholds are invalid")
        self.srp_weak_signal_enabled = c.get("srp_weak_signal_enabled", False)
        if type(self.srp_weak_signal_enabled) is not bool:
            raise ValueError("srp_weak_signal_enabled must be a boolean")
        # Opt-in experimental policy. These are deliberately fixed bounds,
        # not a second set of user-tunable score thresholds. SRP's raw cosine
        # score is in [-1,1], unlike the fingerprint score in [0,1]; the .62
        # floor is a conservative SRP requirement, not an equivalent probability.
        self.srp_weak_min_level_dbfs = -70.0
        self.srp_weak_min_snr_db = 2.5
        self.srp_weak_min_score = max(self.srp_min_score, 0.62)
        self.srp_weak_min_margin = max(self.srp_min_margin, 0.06)
        if self.srp_weak_signal_enabled and (
                not math.isfinite(self.min_level_dbfs)
                or self.min_level_dbfs <= self.srp_weak_min_level_dbfs
                or not math.isfinite(self.min_snr_db)
                or self.min_snr_db <= self.srp_weak_min_snr_db):
            raise ValueError("SRP weak bounds must be below the regular finite level/SNR thresholds")
        self.fingerprint_min_score = float(c.get("fingerprint_min_score", 0.55))
        self.fingerprint_min_margin = float(c.get("fingerprint_min_margin", 0.04))
        self.fingerprint_weak_signal_enabled = c.get("fingerprint_weak_signal_enabled", True)
        if type(self.fingerprint_weak_signal_enabled) is not bool:
            raise ValueError("fingerprint_weak_signal_enabled must be a boolean")
        self.fingerprint_weak_min_level_dbfs = float(c.get("fingerprint_weak_min_level_dbfs", -70))
        self.fingerprint_weak_min_snr_db = float(c.get("fingerprint_weak_min_snr_db", 2.5))
        self.fingerprint_weak_min_score = float(c.get("fingerprint_weak_min_score", 0.62))
        self.fingerprint_weak_min_margin = float(c.get("fingerprint_weak_min_margin", 0.06))
        if not self.fingerprint_weak_min_level_dbfs < self.min_level_dbfs:
            raise ValueError("fingerprint weak-signal floor must be below min_level_dbfs")
        if not 0 <= self.fingerprint_weak_min_snr_db < self.min_snr_db:
            raise ValueError("fingerprint weak-signal SNR must be below min_snr_db")
        fingerprint_signal_only = (c.get("fingerprint_signal_only") is True
                                   and c.get("noise_profile") is not None
                                   and c.get("steering_fingerprint_model") is not None)
        if fingerprint_signal_only:
            self.fingerprint_min_score = self.fingerprint_weak_min_score = 0.0
            self.fingerprint_min_margin = self.fingerprint_weak_min_margin = 0.0
        self.spectral_smoothing_frames = 1
        if c.get("noise_profile") is not None:
            from localization.noise_profile import validate_profile
            self._noise_profile = validate_profile(c["noise_profile"], sample_rate=self.sample_rate,
                frame_samples=int(c.get("frame_samples", 1024)),
                channel_indices=c.get("channel_indices", [0, 2, 3]))
            if self.low_hz != 250 or self.high_hz != 4000:
                raise ValueError("noise profile requires the validated 250-4000 Hz analysis band")
            smoothing_key = ("fingerprint_smoothing_frames"
                             if c.get("steering_fingerprint_model") is not None
                             else "spectral_smoothing_frames")
            self.spectral_smoothing_frames = int(c.get(smoothing_key,
                c.get("spectral_smoothing_frames", 5)))
            maximum = 20 if smoothing_key == "fingerprint_smoothing_frames" or c.get("srp_phat_model") is not None else 8
            if not 1 <= self.spectral_smoothing_frames <= maximum:
                raise ValueError(f"{smoothing_key} must be between one and {maximum}")
            self._initial_noise = self._noise_profile["noise_floor_dbfs"]
            self._noise_power_smoothed = self._smooth_spectrum(self._noise_profile["power_spectrum"])
        self.processing_version = (f"noise-profile-srp-v1:chunks={c.get('spectral_smoothing_frames', 5)}"
                                   f":interp={self.interpolation}"
                                   if self._noise_profile is not None else "legacy-srp-v1")
        self.fingerprint_runtime_step_deg = float(c.get("fingerprint_runtime_step_deg", 1.0))
        self.estimator_version = (f"cross-spectrum-fingerprint-v2:chunks={self.spectral_smoothing_frames}"
                                  f":step={self.fingerprint_runtime_step_deg:g}:interp={self.interpolation}"
                                  if c.get("steering_fingerprint_model") is not None
                                  else self.processing_version)
        self.temporal_confirmation_frames = self.min_stable_frames
        if self._noise_profile is not None:
            requested = c.get("temporal_confirmation_frames", c.get("min_stable_frames", 2))
            if type(requested) is not int or not 2 <= requested <= 10:
                raise ValueError("profile temporal_confirmation_frames must be an integer between two and ten")
            self.temporal_confirmation_frames = requested
        self.temporal_policy = "fresh_consecutive_v1" if self._noise_profile is not None else "legacy_consecutive_v1"
        if fingerprint_signal_only:
            self.temporal_confirmation_frames = 1
            self.temporal_policy = "fingerprint_signal_only_v1"
        self._configure_candidates()
        if self.srp_weak_signal_enabled and self._srp is None:
            raise ValueError("SRP weak-signal policy requires a geometry SRP model and noise profile")
        if self._srp is not None:
            version = "v2" if self._srp.consistency_mode != "off" else "v1"
            self.estimator_version = (f"geometry-srp-phat-{version}:chunks={self.spectral_smoothing_frames}"
                                      f":model={self._srp.model_sha256}"
                                      f":score={self.srp_min_score:g}:margin={self.srp_min_margin:g}")
            if self._fusion_enabled:
                self.estimator_version = (f"geometry-fingerprint-fusion-v1:chunks={self.spectral_smoothing_frames}"
                                          f":model={self._srp.model_sha256}"
                                          f":score={self.srp_min_score:g}:margin={self.srp_min_margin:g}")
            if self._srp.consistency_mode != "off":
                self.estimator_version += f":separation={float(c.get('peak_separation_deg', 25)):g}"
            if self.srp_weak_signal_enabled:
                self.estimator_version += (f":weak=bounded-v1:level={self.srp_weak_min_level_dbfs:g}"
                                           f":snr={self.srp_weak_min_snr_db:g}"
                                           f":score={self.srp_weak_min_score:g}"
                                           f":margin={self.srp_weak_min_margin:g}")
        self.reset(hard=True)

    def reset(self, *, hard=False):
        """Forget direction history after a PCM gap without forgetting the room.

        The ambient estimate does not depend on phase continuity. Replacing it
        on every dropped chunk can turn unchanged input into a different SNR.
        Construction or an explicit ``hard=True`` resets that estimate too.
        """
        if hard:
            self._noise_floor = self._initial_noise
        self._clear_tracking()
        self._spectral_history = []
        self._spectral_power_sum = None
        self._spectral_cross_sum = None
        self._averaged_cross = None
        self._averaged_power = None
        self._averaged_energies = None
        self._profile_channel_levels = None
        self._profile_clip_ratio = 0.

    def _clear_tracking(self):
        self._stable_frames = 0
        self._last_candidate_vector = None
        self._last_template = None
        self._smooth_vector = None

    def _configure_candidates(self):
        srp = self.config.get("srp_phat_model")
        if self._fusion_enabled and srp is None:
            raise ValueError("fingerprint fusion requires an explicit low-band SRP geometry")
        if srp is not None:
            if self.config.get("steering_fingerprint_model") is not None or self.config.get("calibration_templates"):
                raise ValueError("select exactly one SRP or empirical steering model")
            if self._noise_profile is None or self.spectral_smoothing_frames < 2:
                raise ValueError("geometry SRP requires a noise profile and at least two averaged frames")
            from localization.srp_phat import SrpPhatModel
            if self._fusion_enabled:
                from localization.fusion import GeometryFingerprintFusionModel
                self._srp = GeometryFingerprintFusionModel(srp, self.config["srp_fingerprint_fusion_model"])
            else:
                self._srp = SrpPhatModel(srp)
            self._mode = "geometry_srp"
            self._estimate_elevation = False  # Elevation is a nuisance search, never a claimed 3D observation.
            angles = self._srp.search_angles
            self._candidate_angles = np.column_stack((angles, np.zeros(len(angles))))
            self._candidate_vectors = np.array([_unit_direction(angle, 0) for angle in angles])
            self._labels = [f"{angle:+g}deg" for angle in angles]
            self._resolution_deg = self._srp.output_resolution_deg
            self.geometry_version = self._srp.geometry_version
            positions = np.asarray(srp["microphones_m"], dtype=float)
            offsets = np.asarray(srp["channel_delay_samples"], dtype=float)
            self._pair_limits = np.array([np.linalg.norm(positions[j]-positions[i]) *
                self.sample_rate / float(srp.get("sound_speed_m_s", 343)) + abs(offsets[i]-offsets[j])
                for i, j in PAIRS])
            return
        fingerprint = self.config.get("steering_fingerprint_model")
        if fingerprint is not None:
            from localization.fingerprint import FingerprintModel
            self._fingerprint = FingerprintModel(
                fingerprint, runtime_resolution_deg=self.fingerprint_runtime_step_deg)
            self._mode = "fingerprint"
            angles = self._fingerprint.search_angles
            self._candidate_angles = np.column_stack((angles, np.zeros(len(angles))))
            self._candidate_vectors = np.array([_unit_direction(angle, 0) for angle in angles])
            self._labels = [f"{angle:+g}deg" for angle in angles]
            self._resolution_deg = self._fingerprint.output_resolution_deg
            self._sector_resolution_deg = self._fingerprint.resolution_deg
            self._fingerprint_anchor_indices = np.asarray([
                int(np.argmin(np.abs((angles-anchor+180) % 360-180)))
                for anchor in self._fingerprint.angles], dtype=int)
            self._pair_limits = np.full(3, float(self.config.get("max_lag_samples", 32)))
            return
        templates = self.config.get("calibration_templates") or []
        if templates:
            self._mode = "empirical"
            for index, value in enumerate(templates):
                delay = np.asarray(value.get("delays_samples"), dtype=float)
                angle = float(value["azimuth_deg"])
                if delay.shape != (3,) or not np.all(np.isfinite(delay)) or not math.isfinite(angle):
                    raise ValueError("each calibration template needs an angle and three finite delays")
                if not -90 <= angle <= 90:
                    raise ValueError("empirical azimuth templates must be in the front half-space")
                self._templates.append({"azimuth_deg": angle, "delays": delay,
                                        "label": str(value.get("label", index))})
            self._templates.sort(key=lambda value: value["azimuth_deg"])
            angles = np.array([value["azimuth_deg"] for value in self._templates])
            self._candidate_angles = np.column_stack((angles, np.zeros(len(angles))))
            self._candidate_vectors = np.array([_unit_direction(angle, 0) for angle in angles])
            self._candidate_delays = np.array([value["delays"] for value in self._templates])
            self._labels = [value["label"] for value in self._templates]
            if len(angles) < 3 or len(np.unique(angles)) != len(angles):
                self._geometry_error = "insufficient_calibration"
            elif not empirical_templates_separable(templates,
                    float(self.config.get("min_template_separation_samples", 0.5))):
                self._geometry_error = "indistinguishable_calibration_templates"
            if len(angles) >= 2:
                self._resolution_deg = float(np.max(np.diff(angles)))
            self._pair_limits = np.max(np.abs(self._candidate_delays), axis=0) + 2.0
            return
        positions = self.config.get("microphones_m")
        if positions is None:
            self._pair_limits = np.full(3, float(self.config.get("max_lag_samples", 32)))
            return
        self._mode = "geometry"
        self._positions = np.asarray(positions, dtype=float)
        if self._positions.shape != (3, 3) or not np.all(np.isfinite(self._positions)):
            raise ValueError("microphones_m must be a finite 3x3 coordinate matrix in metres")
        baselines = np.array([self._positions[j] - self._positions[i] for i, j in PAIRS])
        if np.linalg.matrix_rank(baselines, tol=1e-6) < 2:
            self._geometry_error = "degenerate_geometry"
        self._pair_limits = np.linalg.norm(baselines, axis=1) * self.sample_rate / self.sound_speed + np.abs(self._pair_bias)
        azimuth_step = max(0.5, float(self.config.get("azimuth_step_deg", 3)))
        elevation_step = max(0.5, float(self.config.get("elevation_step_deg", 5)))
        azimuth_range = self.config.get("azimuth_range_deg",
                                        [-90, 90] if self._estimate_elevation else [-180, 180])
        elevation_range = self.config.get("elevation_range_deg", [-60, 80])
        if (not isinstance(azimuth_range, (list, tuple)) or len(azimuth_range) != 2
                or not all(isinstance(value, (int, float)) and math.isfinite(value)
                           for value in azimuth_range)):
            raise ValueError("azimuth_range_deg must contain two finite values")
        if self._estimate_elevation:
            if not (-90 <= azimuth_range[0] < azimuth_range[1] <= 90
                    and -89 <= elevation_range[0] < elevation_range[1] <= 89):
                raise ValueError("3D search ranges must cover only the calibrated front half-space")
            azimuths = np.arange(azimuth_range[0], azimuth_range[1] + azimuth_step * 0.1,
                                 azimuth_step)
            elevations = np.arange(elevation_range[0], elevation_range[1] + elevation_step * 0.1,
                                   elevation_step)
        else:
            if not (-180 <= azimuth_range[0] < azimuth_range[1] <= 180
                    and azimuth_range[1] - azimuth_range[0] <= 360):
                raise ValueError("2D azimuth range must be inside [-180, 180] and span at most 360 degrees")
            # The full circle is half-open so -180 and +180 are not duplicate candidates.
            azimuths = np.arange(azimuth_range[0], azimuth_range[1], azimuth_step)
            elevations = np.array([0.0])
        self._candidate_angles = np.array([(az, el) for az in azimuths for el in elevations])
        self._candidate_vectors = np.array([_unit_direction(az, el) for az, el in self._candidate_angles])
        self._candidate_delays = self._candidate_vectors @ baselines.T * self.sample_rate / self.sound_speed + self._pair_bias
        self._labels = [None] * len(self._candidate_angles)
        self._resolution_deg = azimuth_step

    def _window_parameters(self, count):
        """Cache fixed window/lag arrays; retain at most one window size."""
        if self._window_cache is not None and self._window_cache["count"] == count:
            return self._window_cache
        nfft = 1 << (2 * count - 1).bit_length()
        window = np.hanning(count)
        frequencies = np.fft.rfftfreq(nfft, 1.0 / self.sample_rate)
        mask = (frequencies >= self.low_hz) & (frequencies <= self.high_hz)
        bins = np.flatnonzero(mask)
        radians = 2 * np.pi * bins / nfft
        weights = np.where(bins == 0, 1.0, 2.0)
        pairs = []
        for limit in self._pair_limits:
            max_shift = min(int(math.ceil(limit * self.interpolation)),
                            nfft*self.interpolation//2-1)
            shifts = np.arange(-max_shift, max_shift+1)
            pairs.append((shifts / float(self.interpolation), shifts % (nfft*self.interpolation)))
        self._window_cache = {"count": count, "nfft": nfft, "window": window[:, None],
                              "window_power": max(float(np.sum(window**2)), 1e-15),
                              "mask": mask, "radians": radians, "weights": weights,
                              "phase_step": np.exp(1j*radians/self.interpolation), "pairs": pairs}
        if self._srp is not None:
            # SRP needs only a few physical lags for its raw GCC diagnostics.
            # Evaluate those exact inverse-DFT samples instead of computing a
            # 32768-sample curve. Keep complex128 precision and the same lags;
            # this is not interpolation or a change to the direction scorer.
            # Limit this additional cache to 4 MiB; large arrays keep the FFT.
            lengths = {len(lag) for lag, _ in pairs}
            if sum(lengths) * len(bins) * 16 <= 4 * 1024 * 1024:
                kernels = {}
                for lag, _ in pairs:
                    if len(lag) not in kernels:
                        kernels[len(lag)] = np.exp(1j * lag[:, None] * radians) * (weights/nfft)
                self._window_cache["local_phat_kernels"] = [kernels[len(lag)] for lag, _ in pairs]
        return self._window_cache

    @staticmethod
    def _smooth_spectrum(power):
        kernel = np.array([1., 2., 3., 2., 1.]) / 9
        return np.column_stack([np.convolve(power[:, channel], kernel, mode="same") for channel in range(3)])

    def _coherence_at_delays(self, cross_spectra, energies, delays, parameters):
        values = []
        mask = parameters["mask"]
        for pair, (first, second) in enumerate(PAIRS):
            scaled = float(delays[pair])*self.interpolation
            lower = math.floor(scaled)
            fraction = scaled-lower
            phase = np.exp(1j*parameters["radians"]*(lower/self.interpolation))
            cross = cross_spectra[pair, mask]*parameters["weights"]*phase
            a = float(np.sum(cross).real)/parameters["nfft"]
            b = float(np.sum(cross*parameters["phase_step"]).real)/parameters["nfft"]
            values.append(float(np.clip((a+fraction*(b-a))/max(math.sqrt(energies[first]*energies[second]), 1e-15), 0, 1)))
        return values

    def _profile_curves(self, values, voice_samples=None):
        if len(values) != self._noise_profile["frame_samples"]:
            raise ValueError("noise profile PCM frame length does not match its preprocessing metadata")
        parameters = self._window_parameters(len(values))
        nfft, mask = parameters["nfft"], parameters["mask"]
        spectrum = np.fft.rfft((values-values.mean(axis=0))*parameters["window"], n=nfft, axis=0)
        power = np.abs(spectrum)**2
        cross = np.array([spectrum[:, first]*np.conj(spectrum[:, second]) for first, second in PAIRS])
        if self._spectral_power_sum is None:
            self._spectral_power_sum = np.zeros_like(power)
            self._spectral_cross_sum = np.zeros_like(cross)
        if len(self._spectral_history) == self.spectral_smoothing_frames:
            old_power, old_cross, _, _ = self._spectral_history.pop(0)
            self._spectral_power_sum -= old_power
            self._spectral_cross_sum -= old_cross
        self._spectral_history.append(
            (power, cross, float(np.mean(np.abs(values) >= 32700/32768)), voice_samples)
        )
        self._spectral_power_sum += power
        self._spectral_cross_sum += cross
        count = len(self._spectral_history)
        # A PCM gap clears this history; a new quiet profile is never inferred
        # from speech or playback. Scalar and spectral ambient references agree.
        averaged_power = np.maximum(self._spectral_power_sum/count, 0)
        averaged_cross = self._spectral_cross_sum/count
        full_weights = np.full(len(averaged_power), 2.)
        full_weights[[0, -1]] = 1.
        full_powers = np.sum(averaged_power*full_weights[:, None], axis=0)/(nfft*parameters["window_power"])
        self._profile_channel_levels = [_db(power) for power in full_powers]
        # A clipped chunk remains part of the spectral average until it ages
        # out, so a clean latest chunk must not clear its quality failure.
        self._profile_clip_ratio = max(item[2] for item in self._spectral_history)
        reliability = np.clip(1-self._noise_power_smoothed/np.maximum(self._smooth_spectrum(averaged_power), 1e-20), 0, 1)
        energies = np.sum(averaged_power[mask]*parameters["weights"][:, None], axis=0)/nfft
        band_powers = energies/parameters["window_power"]
        spectral_power = np.mean(averaged_power[mask], axis=1)
        effective_bins = float(spectral_power.sum()**2/max(float(np.sum(spectral_power**2)), 1e-30))
        self._averaged_cross = averaged_cross.copy()
        self._averaged_power = averaged_power.copy()
        self._averaged_energies = energies
        if self._mode == "fingerprint":
            # Fingerprint scoring consumes the averaged cross spectra directly.
            # The oversampled GCC curves below are legacy diagnostics only and
            # cost three 32768-point inverse FFTs per 64 ms input frame. Keep
            # them in calibration/geometry modes, but do not spend the robot's
            # real-time budget on unused diagnostics in fingerprint mode.
            zeros = [0.0, 0.0, 0.0]
            return [], [], zeros, zeros, zeros, band_powers, effective_bins, False
        curves, lags, delays, ratios = [], [], [], []
        for pair, (first, second) in enumerate(PAIRS):
            speech_cross = averaged_cross[pair]-self._noise_profile["cross_spectrum"][pair]
            magnitude = np.abs(speech_cross)
            use = mask & (magnitude > max(1e-15, float(magnitude.max())*1e-8))
            phat = np.zeros_like(speech_cross)
            phat[use] = speech_cross[use]/magnitude[use]
            phat *= np.sqrt(reliability[:, first]*reliability[:, second])
            lag, indices = parameters["pairs"][pair]
            if "local_phat_kernels" in parameters:
                curve = (parameters["local_phat_kernels"][pair] @ phat[mask]).real
            else:
                interpolated = np.fft.irfft(phat, n=nfft*self.interpolation)*self.interpolation
                curve = interpolated[indices]
            peak = int(np.argmax(curve))
            delay = float(lag[peak])
            if 0 < peak < len(curve)-1:
                a, b, c = curve[peak-1:peak+2]
                denominator = a-2*b+c
                if abs(denominator) > 1e-12:
                    delay += float(np.clip(.5*(a-c)/denominator, -.5, .5))/self.interpolation
            second = curve[np.abs(lag-delay)>1]
            secondary = float(second.max()) if len(second) else 0.
            ratios.append(min(1000., float(max(0, curve[peak])/max(secondary, 1e-9))))
            curves.append(curve)
            lags.append(lag)
            delays.append(delay)
        coherences = self._coherence_at_delays(averaged_cross, energies, delays, parameters)
        return curves, lags, delays, coherences, ratios, band_powers, effective_bins, True

    def _curves(self, values):
        parameters = self._window_parameters(len(values))
        nfft, mask = parameters["nfft"], parameters["mask"]
        windowed = (values - np.mean(values, axis=0)) * parameters["window"]
        spectrum = np.fft.rfft(windowed, n=nfft, axis=0)
        spectrum[~mask] = 0
        band_spectrum = spectrum[mask]
        squared_magnitude = np.abs(band_spectrum)**2
        # Parseval avoids three inverse FFTs just to sum filtered PCM energy.
        energies = np.sum(squared_magnitude * parameters["weights"][:, None], axis=0) / nfft
        band_powers = energies / parameters["window_power"]
        spectral_power = np.mean(squared_magnitude, axis=1)
        # Pure tones/hum can be perfectly coherent while providing ambiguous
        # periodic delays. This is a bandwidth gate, not a speech classifier.
        effective_bins = float(np.sum(spectral_power)**2 /
                               max(float(np.sum(spectral_power**2)), 1e-30))
        curves, lags, raw_delays, coherences, ratios = [], [], [], [], []
        for pair_index, (i, j) in enumerate(PAIRS):
            cross = spectrum[:, i] * np.conj(spectrum[:, j])
            magnitude = np.abs(cross)
            phat = np.zeros_like(cross)
            use = mask & (magnitude > max(1e-15, float(np.max(magnitude)) * 1e-8))
            phat[use] = cross[use] / magnitude[use]
            interpolated = np.fft.irfft(phat, n=nfft*self.interpolation) * self.interpolation
            lag, indices = parameters["pairs"][pair_index]
            curve = interpolated[indices]
            peak_index = int(np.argmax(curve))
            delay = float(lag[peak_index])
            # Refine once more around the oversampled correlation maximum.
            if 0 < peak_index < len(curve)-1:
                a, b, c = curve[peak_index-1:peak_index+2]
                denominator = a - 2*b + c
                if abs(denominator) > 1e-12:
                    delay += float(np.clip(0.5*(a-c)/denominator, -0.5, 0.5)) / self.interpolation
            # Coherence only consumes two neighbouring samples of the otherwise
            # 32768-point unweighted inverse FFT. Evaluate precisely those two
            # Fourier sums, then use the same linear interpolation as before.
            scaled_delay = delay * self.interpolation
            lower = math.floor(scaled_delay)
            fraction = scaled_delay - lower
            phase = np.exp(1j * parameters["radians"] * (lower/self.interpolation))
            weighted_cross = cross[mask] * parameters["weights"] * phase
            first = float(np.sum(weighted_cross).real) / nfft
            second = float(np.sum(weighted_cross * parameters["phase_step"]).real) / nfft
            unweighted = first + fraction * (second-first)
            coherence = float(np.clip(unweighted / max(math.sqrt(energies[i]*energies[j]), 1e-15), 0, 1))
            second = curve[np.abs(lag-delay) > 1.0]
            secondary = float(np.max(second)) if len(second) else 0.0
            ratio = float(max(0, curve[peak_index]) / max(secondary, 1e-9))
            curves.append(curve)
            lags.append(lag)
            raw_delays.append(delay)
            coherences.append(coherence)
            ratios.append(min(ratio, 1000.0))
        return curves, lags, raw_delays, coherences, ratios, band_powers, effective_bins

    def _score_uncertainty(self, scores, best, secondary):
        """Return a circular half-prominence width, not a calibrated confidence interval."""
        peak = float(scores[best])
        drop = max(0.01, (peak - float(secondary)) * 0.5)
        threshold = peak - drop
        spans = []
        for direction in (-1, 1):
            span = 0
            for offset in range(1, len(scores) // 2 + 1):
                if float(scores[(best + direction * offset) % len(scores)]) < threshold:
                    break
                span = offset
            spans.append(span)
        width = (spans[0] + spans[1] + 2) * self._resolution_deg / 2.0
        return float(np.clip(width, self._resolution_deg, 90.0))

    def shared_window_pcm(self, expected_samples):
        chunks = [item[3] for item in self._spectral_history]
        if (not chunks or any(chunk is None for chunk in chunks)
                or sum(len(chunk) for chunk in chunks) != expected_samples):
            return None
        return np.concatenate(chunks).astype("<i2", copy=False).tobytes()

    def process(self, samples):
        values = _float_pcm(samples)
        powers = np.mean((values - np.mean(values, axis=0))**2, axis=0)
        levels = [_db(power) for power in powers]
        level = float(np.median(levels))
        clip_ratio = float(np.mean(np.abs(values) >= 32700.0 / 32768))
        if self._noise_profile is not None:
            column = self.config.get("shared_speaker_column")
            pcm = np.asarray(samples) if column is not None else None
            voice_samples = pcm[:, column] if pcm is not None and pcm.dtype == np.int16 else None
            (curves, lags, raw_delays, coherences, pair_ratios, band_powers,
             spectral_bins, raw_spatial_diagnostics) = self._profile_curves(values, voice_samples)
        else:
            curves, lags, raw_delays, coherences, pair_ratios, band_powers, spectral_bins = self._curves(values)
            raw_spatial_diagnostics = True
        window_chunks = len(self._spectral_history) if self._noise_profile is not None else 1
        warmup = window_chunks < self.spectral_smoothing_frames
        if self._noise_profile is not None:
            levels = self._profile_channel_levels
            level = float(np.median(levels))
            clip_ratio = self._profile_clip_ratio
        band_level = _db(np.median(band_powers))
        snr = band_level - self._noise_floor
        fingerprint_mode = self._noise_profile is not None and self._mode == "fingerprint"
        srp_mode = self._srp is not None
        activity_gates = {"absolute_level": bool(band_level >= self.min_level_dbfs),
                          "snr": bool(snr >= self.min_snr_db),
                          "spectral": bool(spectral_bins >= self.min_spectral_bins)}
        weak_signal_candidate = bool(fingerprint_mode and self.fingerprint_weak_signal_enabled and not warmup
            and band_level < self.min_level_dbfs
            and band_level >= self.fingerprint_weak_min_level_dbfs
            and snr >= self.fingerprint_weak_min_snr_db and activity_gates["spectral"])
        srp_weak_candidate = bool(srp_mode and self.srp_weak_signal_enabled and not warmup
            and band_level < self.min_level_dbfs
            and band_level >= self.srp_weak_min_level_dbfs
            and snr >= self.srp_weak_min_snr_db and activity_gates["spectral"])
        weak_signal_candidate = weak_signal_candidate or srp_weak_candidate
        if fingerprint_mode:
            activity_gates["adaptive_weak_signal"] = weak_signal_candidate
        elif srp_mode and self.srp_weak_signal_enabled:
            activity_gates["adaptive_weak_signal"] = srp_weak_candidate
        activity = (all(activity_gates[name] for name in ("absolute_level", "snr", "spectral"))
                    or weak_signal_candidate) and not warmup
        consistency = abs(raw_delays[1] - raw_delays[0] - raw_delays[2])
        spatially_coherent = (min(coherences) >= self.min_coherence
                              and float(np.mean(coherences)) >= self.min_coherence + 0.05)
        result = {
            "valid": False, "reason": None, "azimuth_deg": None, "elevation_deg": None,
            "quality_score": 0.0, "quality_is_probability": False,
            "frame": "mic_array" if self._mode == "empirical" or self._estimate_elevation else "base_link",
            "geometry_version": self.geometry_version,
            "calibrated": self.calibrated and self._mode != "unconfigured" and not self._geometry_error,
            "source": ("cross_spectrum_fingerprint" if self._mode == "fingerprint" else
                       ("srp_phat_empirical" if self._mode == "empirical" else
                       ("srp_phat" if self._estimate_elevation else "srp_phat_geometry_2d"))),
            "calibrated_scope": ("horizontal_360" if self._mode == "fingerprint" else
                                 ("front_calibration_height" if self._mode == "empirical" else
                                 ("front_half_space" if self._estimate_elevation else "horizontal_360"))),
            "resolution_deg": self._resolution_deg,
            "sector_resolution_deg": (self._sector_resolution_deg if fingerprint_mode else None),
            "continuous_estimate": bool(fingerprint_mode),
            "sector_deg": None,
            # This is a score-surface width, not a calibrated confidence
            # interval.  Keep the old field for wire compatibility while new
            # consumers use the accurately named field and explicit flag.
            "score_peak_width_deg": None, "angular_uncertainty_deg": None,
            "uncertainty_calibrated": False,
            "uncertainty_kind": "score_half_prominence_width" if fingerprint_mode else None,
            "label": None,
            "pairs": [[i, j] for i, j in PAIRS],
            "pairs_tdoa_samples": [round(value, 4) for value in raw_delays],
            "raw_tdoa_samples": [round(value, 4) for value in raw_delays],
            "pair_coherence": [round(value, 4) for value in coherences],
            "pair_peak_ratio": [round(value, 4) for value in pair_ratios],
            "pair_peak_ratios": [round(value, 4) for value in pair_ratios],
            "raw_spatial_diagnostics_available": raw_spatial_diagnostics,
            "tdoa_consistency_samples": round(consistency, 4),
            "channel_levels_db": [round(value, 2) for value in levels],
            "level_db": round(level, 2), "snr_db": round(snr, 2),
            # These diagnostics refer to the estimate used for this frame,
            # before any ambient update below, so the SNR is reproducible.
            "noise_floor_dbfs": round(self._noise_floor, 2),
            "noise_updated": False, "noise_update_reason": "fixed_noise_profile" if self._noise_profile is not None else "no_background_evidence",
            "noise_profile_id": self._noise_profile["profile_id"] if self._noise_profile is not None else None,
            "processing_version": self.processing_version,
            "estimator_version": self.estimator_version,
            "temporal_policy": self.temporal_policy,
            "temporal_confirmation_frames": self.temporal_confirmation_frames,
            "confirmation_remaining_frames": self.temporal_confirmation_frames,
            "candidate_accepted": False,
            "analysis_window_frames": len(values)*window_chunks,
            "analysis_window_chunks": window_chunks,
            "analysis_window_ms": round(len(values)*window_chunks*1000/self.sample_rate, 3),
            "spectral_smoothing_frames": self.spectral_smoothing_frames, "warmup": warmup,
            "activity_gates": activity_gates,
            "effective_thresholds": {
                "absolute_level_dbfs": self.min_level_dbfs,
                "min_snr_db": self.min_snr_db,
                "snr_level_dbfs": round(self._noise_floor + self.min_snr_db, 2),
                "activity_level_dbfs": round(max(self.min_level_dbfs,
                                                  self._noise_floor + self.min_snr_db), 2),
                "min_spectral_effective_bins": self.min_spectral_bins,
                "min_pair_coherence": self.min_coherence,
                "min_mean_pair_coherence": self.min_coherence + 0.05,
                "max_clip_ratio": self.max_clip_ratio,
                "max_tdoa_consistency_samples": self.max_consistency,
                "min_spatial_peak_ratio": self.min_peak_ratio,
                "pair_weights": np.round(self._pair_weights, 6).tolist(),
                "fingerprint_min_score": self.fingerprint_min_score,
                "fingerprint_min_margin": self.fingerprint_min_margin,
                "fingerprint_weak_signal_enabled": self.fingerprint_weak_signal_enabled,
                "fingerprint_weak_min_level_dbfs": self.fingerprint_weak_min_level_dbfs,
                "fingerprint_weak_min_snr_db": self.fingerprint_weak_min_snr_db,
                "fingerprint_weak_min_score": self.fingerprint_weak_min_score,
                "fingerprint_weak_min_margin": self.fingerprint_weak_min_margin,
            },
            "speech_band_level_db": round(band_level, 2),
            "spectral_effective_bins": round(spectral_bins, 2),
            "voiced_power": float(np.median(band_powers)), "clip_ratio": round(clip_ratio, 5),
            "speech_active": bool(activity), "speech_activity_estimate": bool(activity),
            "speech_activity_method": "energy_noise_floor",
            "peak_ratio": round(min(pair_ratios), 4), "spatial_peak_ratio": None,
            "stable_frames": 0,
        }
        result["raw_pair_coherence"] = list(result["pair_coherence"])
        result["raw_tdoa_consistency_samples"] = result["tdoa_consistency_samples"]
        if srp_mode:
            result.update(source="geometry_srp_phat", frame="base_link", experimental=True,
                          calibrated_scope="azimuth_with_elevation_search",
                          continuous_estimate=False, uncertainty_calibrated=False,
                          uncertainty_kind="score_half_prominence_width",
                          elevation_is_observation=False, geometry_model_sha256=self._srp.model_sha256)
            result["srp_frequency_consistency"] = self._srp.consistency_mode
            if self._fusion_enabled:
                result.update(source="geometry_fingerprint_fusion",
                              fusion_model_sha256=self._srp.model_sha256,
                              geometry_model_sha256=self._srp.geometry_model_sha256,
                              fingerprint_model_sha256=self._srp.fingerprint_model_sha256,
                              fusion_policy="equal_low_geometry_fingerprint_v1",
                              score_semantics="equal_weight_geometry_cosine_and_rescaled_fingerprint")
            result["effective_thresholds"].update(srp_min_score=self.srp_min_score,
                                                  srp_min_margin=self.srp_min_margin)
            if self.srp_weak_signal_enabled:
                result.update(srp_weak_signal_policy="bounded_v1", weak_signal_mode=srp_weak_candidate)
                result["effective_thresholds"].update(
                    srp_weak_min_level_dbfs=self.srp_weak_min_level_dbfs,
                    srp_weak_min_snr_db=self.srp_weak_min_snr_db,
                    srp_weak_min_score=self.srp_weak_min_score,
                    srp_weak_min_margin=self.srp_weak_min_margin)

        def invalid(reason):
            self._clear_tracking()
            result["reason"] = reason
            result["candidate_accepted"] = False
            result["confirmation_remaining_frames"] = self.temporal_confirmation_frames
            return result

        def update_noise(rate, reason):
            if self._noise_profile is not None:
                return
            self._noise_floor = (1-rate)*self._noise_floor + rate*max(band_level, -100)
            result["noise_updated"] = True
            result["noise_update_reason"] = reason

        if warmup:
            return invalid("warming_up")
        if band_level < self.min_level_dbfs:
            # An absolute rejection floor is not evidence of ambient noise.
            # Preserve a weak broadband, coherent, high-SNR source while still
            # rejecting its activity at the unchanged absolute threshold.
            if weak_signal_candidate:
                result["noise_update_reason"] = ("protected_srp_weak_signal" if srp_weak_candidate
                                                 else "protected_fingerprint_weak_signal")
            elif not activity_gates["snr"]:
                update_noise(0.05, "below_absolute_low_snr")
            elif not activity_gates["spectral"]:
                update_noise(0.05, "below_absolute_narrowband")
            elif not spatially_coherent:
                update_noise(0.05, "below_absolute_incoherent")
            elif consistency > self.max_consistency:
                update_noise(0.05, "below_absolute_inconsistent_delays")
            else:
                if self._noise_profile is None:
                    result["noise_update_reason"] = "protected_weak_coherent_signal"
            if not weak_signal_candidate:
                return invalid("silence")
        if clip_ratio > self.max_clip_ratio:
            return invalid("clipped")
        available_floor = (self.fingerprint_weak_min_level_dbfs - 6
                           if fingerprint_mode else self.min_level_dbfs - 12)
        available_channels = sum(level >= available_floor for level in levels)
        result["available_channel_count"] = available_channels
        if ((fingerprint_mode and available_channels < 2)
                or (not fingerprint_mode and min(levels) < self.min_level_dbfs - 12)):
            return invalid("channel_unavailable")
        if spectral_bins < self.min_spectral_bins:
            return invalid("narrowband")
        if not activity:
            return invalid("low_snr")
        direct_candidates = (fingerprint_mode or srp_mode or
            (self._noise_profile is not None and self._mode != "unconfigured" and len(self._candidate_delays) > 0))
        if not spatially_coherent and not direct_candidates:
            update_noise(0.005, "incoherent_background")
            return invalid("incoherent")
        if consistency > self.max_consistency and not direct_candidates:
            return invalid("inconsistent_delays")
        if not result["calibrated"] and not direct_candidates:
            return invalid(self._geometry_error or "uncalibrated")
        if srp_mode:
            scores, srp_details = self._srp.score(
                self._averaged_power, self._averaged_cross, self._noise_profile["power_spectrum"],
                nfft=self._window_parameters(len(values))["nfft"], sample_rate=self.sample_rate,
                peak_separation_deg=float(self.config.get("peak_separation_deg", 25)),
                details_for_best_only=True)
            if not np.any(np.isfinite(scores)):
                return invalid("srp_insufficient_support")
        elif fingerprint_mode:
            scores, fingerprint_details = self._fingerprint.score(
                self._averaged_power, self._averaged_cross, self._noise_profile["power_spectrum"],
                nfft=self._window_parameters(len(values))["nfft"], sample_rate=self.sample_rate,
                continuous=True)
        else:
            scores = np.zeros(len(self._candidate_delays))
            for pair in range(3):
                scores += self._pair_weights[pair] * np.interp(
                    self._candidate_delays[:, pair], lags[pair], curves[pair], left=0.0, right=0.0)
        best = int(np.argmax(scores))
        peak = float(scores[best])
        vector = self._candidate_vectors[best]
        if self._mode == "empirical":
            competitors = np.arange(len(scores)) != best
        else:
            angular_distance = np.degrees(np.arccos(np.clip(self._candidate_vectors @ vector, -1, 1)))
            competitors = angular_distance >= float(self.config.get("peak_separation_deg", 25))
        secondary = max(0.0, float(np.max(scores[competitors]))) if np.any(competitors) else 0.0
        peak_ratio = min(1000.0, max(0.0, peak) / max(secondary, 1e-9))
        result["peak_ratio"] = round(peak_ratio, 4)
        result["spatial_peak_ratio"] = result["peak_ratio"]
        if fingerprint_mode:
            margin = peak - secondary
            sector = self._fingerprint.sector_for(self._candidate_angles[best, 0])
            anchor_scores = scores[self._fingerprint_anchor_indices]
            result.update(candidate_label=f"{self._candidate_angles[best, 0]:+g}deg",
                          candidate_azimuth_deg=float(self._candidate_angles[best, 0]),
                          candidate_sector_deg=sector,
                          candidate_scores=np.round(anchor_scores, 8).tolist(),
                          candidate_labels=[f"{angle:+g}deg" for angle in self._fingerprint.angles],
                          fingerprint_score=round(peak, 6),
                          fingerprint_margin=round(margin, 6),
                          fingerprint_support=round(float(fingerprint_details[best]["support"]), 4),
                          fingerprint_pair_scores=[round(float(value), 6) if value is not None else None
                                                   for value in fingerprint_details[best]["pair_scores"]])
            result["weak_signal_mode"] = weak_signal_candidate
            score_peak_width = round(self._score_uncertainty(scores, best, secondary), 1)
            result["score_peak_width_deg"] = score_peak_width
            result["angular_uncertainty_deg"] = score_peak_width
            required_score = (self.fingerprint_weak_min_score if weak_signal_candidate
                              else self.fingerprint_min_score)
            required_margin = (self.fingerprint_weak_min_margin if weak_signal_candidate
                               else self.fingerprint_min_margin)
            result.update(required_fingerprint_score=required_score,
                          required_fingerprint_margin=required_margin)
            if not math.isfinite(peak) or peak < required_score:
                return invalid("fingerprint_low_score")
            if margin < required_margin:
                return invalid("fingerprint_ambiguous")
        elif srp_mode:
            detail = srp_details[best]
            margin = peak-secondary
            width = round(self._score_uncertainty(scores, best, secondary), 1)
            result.update(candidate_label=self._labels[best],
                          candidate_azimuth_deg=float(self._candidate_angles[best, 0]),
                          candidate_scores=[float(v) if math.isfinite(v) else None for v in scores],
                          candidate_labels=list(self._labels),
                          candidate_pairs_tdoa_samples=detail["candidate_delays_samples"],
                          nuisance_elevation_deg=detail["candidate_elevation_deg"],
                          srp_score=round(peak, 6), srp_margin=round(margin, 6),
                          srp_support=round(float(detail["support"]), 4),
                          srp_effective_pair_count=detail["effective_pair_count"],
                          srp_pair_scores=detail["pair_scores"],
                          score_peak_width_deg=width, angular_uncertainty_deg=width)
            if self._fusion_enabled:
                result.update(fusion_score=round(peak, 6), fusion_margin=round(margin, 6),
                              fusion_geometry_score=detail["fusion_geometry_score"],
                              fusion_fingerprint_score=detail["fusion_fingerprint_score"])
            if self._srp.consistency_mode != "off":
                result["srp_subband_evidence"] = detail["subband_evidence"]
            required_score = self.srp_weak_min_score if srp_weak_candidate else self.srp_min_score
            required_margin = self.srp_weak_min_margin if srp_weak_candidate else self.srp_min_margin
            if self.srp_weak_signal_enabled:
                result.update(required_srp_score=required_score, required_srp_margin=required_margin)
            if peak < required_score:
                return invalid("srp_low_score")
            if margin < required_margin:
                return invalid("srp_ambiguous")
            if self._srp.consistency_mode != "off":
                evidence = detail["subband_evidence"]
                if any(not band["supported"] for band in evidence):
                    return invalid("srp_band_support")
                if any(band["near_score"] < self.srp_min_score for band in evidence):
                    return invalid("srp_band_low_score")
                if any(band["conflict_margin"] > self.srp_min_margin for band in evidence):
                    return invalid("srp_band_conflict")
        elif direct_candidates:
            candidate_delays = self._candidate_delays[best]
            candidate_coherence = self._coherence_at_delays(self._averaged_cross, self._averaged_energies,
                                                           candidate_delays, self._window_parameters(len(values)))
            candidate_consistency = abs(candidate_delays[1]-candidate_delays[0]-candidate_delays[2])
            result.update(candidate_label=self._labels[best],
                          candidate_pairs_tdoa_samples=np.round(candidate_delays, 4).tolist(),
                          candidate_pair_coherence=np.round(candidate_coherence, 4).tolist(),
                          candidate_tdoa_consistency_samples=round(float(candidate_consistency), 4),
                          candidate_peak_ratio=result["peak_ratio"],
                          candidate_scores=np.round(scores, 8).tolist(),
                          candidate_labels=list(self._labels))
            if min(candidate_coherence) < self.min_coherence or float(np.mean(candidate_coherence)) < self.min_coherence+.05:
                return invalid("incoherent_at_candidate")
            if candidate_consistency > self.max_consistency:
                return invalid("inconsistent_candidate_delays")
            coherences = candidate_coherence
        if not (fingerprint_mode or srp_mode) and (peak <= 0 or peak_ratio < self.min_peak_ratio):
            return invalid("ambiguous")
        if not result["calibrated"]:
            return invalid(self._geometry_error or "uncalibrated")
        # This is a fresh observation passing every signal and calibration
        # gate, not a previously held location. Rejected frames above always
        # clear all temporal evidence and never return an angle.
        result["candidate_accepted"] = True
        if self._last_candidate_vector is not None:
            difference = math.degrees(math.acos(float(np.clip(vector @ self._last_candidate_vector, -1, 1))))
            if self._mode == "empirical":
                same = best == self._last_template
            elif self._mode == "fingerprint":
                same = difference <= float(self.config.get("fingerprint_stability_angle_deg", 20))
            else:
                same = difference <= self.stability_angle_deg
            if not same and self._noise_profile is not None:
                self._clear_tracking()
            self._stable_frames = self._stable_frames + 1 if same else 1
        else:
            self._stable_frames = 1
        if self._noise_profile is not None:
            self._stable_frames = min(self._stable_frames, self.temporal_confirmation_frames)
        self._last_candidate_vector = vector
        self._last_template = best
        result["stable_frames"] = self._stable_frames
        result["confirmation_remaining_frames"] = max(0, self.temporal_confirmation_frames-self._stable_frames)
        stability = min(1.0, self._stable_frames / self.temporal_confirmation_frames)
        prominence = min(1.0, max(0.0, (peak_ratio-1.0)/0.25))
        result["quality_score"] = round((peak * min(1.0, max(0.0, peak-secondary) / 0.2) * stability
                                         if fingerprint_mode or srp_mode else
                                         float(np.mean(coherences)) * (0.5 + 0.5*prominence) * stability), 4)
        if self._stable_frames < self.temporal_confirmation_frames:
            result["reason"] = "unstable"
            return result
        if self._mode == "empirical":
            azimuth = float(self._candidate_angles[best, 0])
            elevation = None
            result["label"] = self._labels[best]
        else:
            if self._smooth_vector is None:
                self._smooth_vector = vector.copy()
            else:
                alpha = self.smoothing_alpha
                self._smooth_vector = (1-alpha)*self._smooth_vector + alpha*vector
                self._smooth_vector /= np.linalg.norm(self._smooth_vector)
            x, y, z = self._smooth_vector
            azimuth = math.degrees(math.atan2(y, x))
            elevation = (math.degrees(math.atan2(z, math.hypot(x, y)))
                         if self._estimate_elevation else None)
            if self._mode == "fingerprint":
                sector = self._fingerprint.sector_for(azimuth)
                result.update(sector_deg=sector, label=f"{sector:+g}deg")
        result.update(valid=True, reason=None, azimuth_deg=round(azimuth, 2),
                      elevation_deg=round(elevation, 2) if elevation is not None else None)
        return result
