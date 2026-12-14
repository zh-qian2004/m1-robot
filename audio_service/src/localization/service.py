"""Process raw microphone frames, serve freshness-aware DOA and manage calibration."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import socket
import os
import queue
import threading
import time
import urllib.request
import uuid
from pathlib import Path

import numpy as np

from localization.capture import AlsaSharedCapture
from localization.recording import RawRecorder, RecordingError
from localization.profile_config import load_configured_profile
from localization.calibration_quality import evaluate_calibration, template_quality, assess_model_quality, SCHEMA as QUALITY_SCHEMA
from localization.recent_observation import RecentObservation
from localization.vendor_doa import VendorDoa, recent_observation as vendor_recent_observation
from shared_audio_window import LOOPBACK, SAMPLE_RATE, WINDOW_MS, WINDOW_SAMPLES, SharedAudioWindow, window_id

LOG = logging.getLogger("audio_service.localization")


class _ProfileUnavailable:
    def reset(self):
        pass

    def process(self, _samples):
        return {"valid": False, "reason": "noise_profile_unavailable", "warmup": True,
                "speech_active": False, "quality_score": 0.0}


class LocalizationError(ValueError):
    def __init__(self, code, message, status_code=409):
        super().__init__(message)
        self.code, self.status_code = code, status_code


class LocalizationService:
    def __init__(self, config, root, *, capture_factory=AlsaSharedCapture,
                 localizer_factory=None, playback_reader=None, clock=time.monotonic):
        self.config = config or {}
        self.root = Path(root)
        self.clock = clock
        self.recent = RecentObservation(self.config.get("recent_observation_max_age_ms", 3000), clock=clock)
        self.capture = capture_factory(self.config.get("capture", {}))
        self.recorder = RawRecorder(root, clock=clock)
        shared = self.config.get("shared_speaker_window", {})
        self._shared_window_port = int(shared["port"]) if shared.get("enabled") is True else None
        self._shared_window_channel = int(shared.get("channel", 0))
        self._shared_window_hop_ms = int(shared.get("hop_ms", WINDOW_MS))
        if not 1 <= self._shared_window_hop_ms <= WINDOW_MS:
            raise ValueError(
                f"shared_speaker_window.hop_ms must be within 1..{WINDOW_MS}"
            )
        self._shared_window_socket = None
        self._last_shared_window_mono = float("-inf")
        vendor_config = self.config.get("vendor_doa", {})
        self.vendor_doa = None
        self.vendor_doa_status = {}
        if vendor_config.get("enabled") is True:
            self.vendor_doa = VendorDoa(self.config.get("capture", {}),
                                        vendor_config.get("min_level_dbfs", -62))
        if localizer_factory is None:
            from localization.dsp import Localizer
            localizer_factory = Localizer
        self.localizer_factory = localizer_factory
        self.profile_requested = self.config.get("algorithm", {}).get("noise_profile_path") not in (None, "")
        self.noise_profile = None
        self.noise_profile_id = None
        self.profile_error = None
        self.model_errors = {}
        try:
            self.noise_profile, self.noise_profile_id = load_configured_profile(self.config, self.root)
        except Exception as error:
            self.profile_error = str(error)
            LOG.warning("Localization noise profile unavailable: %s", error)
        self.lock = threading.RLock()
        self.processing_lock = threading.RLock()
        self.stop_event = threading.Event()
        self.frames = queue.Queue(maxsize=max(1, int(self.config.get("queue_capacity", 3))))
        self.threads = []
        self.stale_seconds = max(0.1, float(self.config.get("stale_after_ms", 500)) / 1000)
        self.playback_config = self.config.get("playback", {})
        self.playback_reader = playback_reader or self._read_playback
        self.playback_known = False
        self.playback_active = False
        self.playback_until = float("-inf")
        self.playback_observed_at = None
        self.playback_error = None
        self.latest = {"valid": False, "reason": "no_data", "azimuth_deg": None,
                       "elevation_deg": None, "quality_score": 0.0, "frame": "mic_array"}
        self.latest_mono = None
        self.last_valid = None
        self.last_valid_mono = None
        self.processing_error = None
        self.metrics = {"processed_chunks": 0, "queue_dropped_chunks": 0,
                        "processing_errors": 0, "playback_skipped_chunks": 0,
                        "raw_recording_skipped_chunks": 0,
                        "sequence_gaps": 0, "out_of_order_chunks": 0,
                        "invalid_timestamp_chunks": 0, "stale_chunks": 0}
        if self._shared_window_port is not None:
            self.metrics.update(shared_windows_sent=0, shared_window_send_errors=0)
        self._last_sequence = None
        self._capture_watermark = None
        self._capture_reset_pending = False
        self.draft = {}
        self.collecting = None
        self.calibration_localizer = None
        self.last_capture = None
        self.active_model = None
        self.calibration_error = None
        self.fingerprint_model = None
        diagnostics = self.config.get("calibration", {}).get("diagnostics", {})
        self.calibration_log_path = self.root / "logs" / "localization-calibration.jsonl"
        self.calibration_log_max_bytes = max(16384, int(diagnostics.get("max_bytes", 2 * 1024 * 1024)))
        self.calibration_log_backups = min(5, max(0, int(diagnostics.get("backup_count", 2))))
        self.calibration_log_max_frames = min(2048, max(16, int(diagnostics.get("max_frames", 512))))
        self.calibration_log_error = None
        self.calibration_path = self.root / "data" / "localization-calibration.json"
        self.draft_path = self.root / "data" / "localization-calibration-draft.json"
        self.draft_storage_error = None
        self.draft_persisted = False
        self.processing_version = None
        bootstrap = None
        if self.profile_requested and not self.profile_error:
            try:
                bootstrap = self.localizer_factory(self._dsp_config(None))
                self.processing_version = getattr(bootstrap, "processing_version", None)
                if not isinstance(self.processing_version, str) or not self.processing_version:
                    raise ValueError("noise-profile localizer does not expose processing_version")
            except Exception as error:
                self.profile_error = str(error)
                LOG.warning("Localization noise profile incompatible: %s", error)
        self._load_calibration()
        self._load_draft()
        if self.profile_error:
            self.localizer = _ProfileUnavailable()
        else:
            try:
                self.localizer = (bootstrap if bootstrap is not None and self.active_model is None
                                  else self.localizer_factory(self._dsp_config(self.active_model)))
            except Exception as error:
                if not self.profile_requested:
                    raise
                self.profile_error = str(error)
                self.localizer = _ProfileUnavailable()
                LOG.warning("Localization noise profile incompatible: %s", error)

    def _dsp_config(self, model):
        result = copy.deepcopy(self.config.get("algorithm", {}))
        result.setdefault("sample_rate", 16000)
        capture = self.config.get("capture", {})
        result.setdefault("frame_samples", capture.get("chunk_frames", 1024))
        result.setdefault("channel_indices", capture.get("channel_indices", [0, 2, 3]))
        if self.profile_requested:
            result.update(calibrated=False, calibration_templates=[])
            if self.noise_profile is not None:
                result["noise_profile"] = self.noise_profile
        if model:
            if model.get("mode") == "empirical_cross_spectrum":
                result.update(calibrated=True, calibration_templates=[], microphones_m=None,
                              steering_fingerprint_model=copy.deepcopy(self.fingerprint_model),
                              estimate_elevation=False,
                              geometry_version=model.get("geometry_version", "empirical-cross-spectrum-v1"))
                if self._shared_window_port is not None:
                    chunks, remainder = divmod(WINDOW_SAMPLES, result["frame_samples"])
                    if remainder or result["sample_rate"] != SAMPLE_RATE:
                        raise ValueError("shared speaker window must contain whole 16 kHz capture chunks")
                    result["fingerprint_smoothing_frames"] = chunks
                    result["shared_speaker_column"] = result["channel_indices"].index(self._shared_window_channel)
            elif model.get("mode") == "geometry_2d":
                result.update(calibrated=True, calibration_templates=[],
                              microphones_m=copy.deepcopy(model["microphones_m"]),
                              channel_delay_samples=copy.deepcopy(model["channel_delay_samples"]),
                              pair_weights=copy.deepcopy(model["pair_weights"]),
                              estimate_elevation=False,
                              azimuth_range_deg=copy.deepcopy(model.get("azimuth_range_deg", [-180, 180])),
                              azimuth_step_deg=float(model.get("azimuth_step_deg", 2)),
                              geometry_version=model["geometry_version"])
            else:
                result.update(calibration_templates=copy.deepcopy(model["templates"]), calibrated=True,
                              geometry_version=model.get("geometry_version", "empirical-front-v1"))
        return result

    def _calibrated(self):
        if self.profile_requested:
            return bool(self.active_model and not self.profile_error)
        algorithm = self.config.get("algorithm", {})
        return bool(self.active_model or (algorithm.get("calibrated") is True
                    and algorithm.get("microphones_m")))

    def _load_calibration(self):
        if not self.calibration_path.exists():
            return
        try:
            value = json.loads(self.calibration_path.read_text(encoding="utf-8"))
            self._validate_profile_binding(value)
            capture = self.config.get("capture", {})
            if (value.get("schema") not in ("m1-localization-calibration/v1",
                                              "m1-localization-calibration/v2",
                                              "m1-localization-calibration/v3")
                    or value.get("sample_rate") != 16000
                    or value.get("channel_indices") != capture.get("channel_indices", [0, 2, 3])):
                raise ValueError("saved calibration does not match the raw stream")
            if value.get("schema") == "m1-localization-calibration/v3":
                self.fingerprint_model = self._load_fingerprint_reference(value)
            elif value.get("schema") == "m1-localization-calibration/v2":
                self._validate_geometry_model(value)
            else:
                self._validate_templates(value.get("templates", []))
            self.active_model = value
        except (OSError, ValueError, TypeError) as error:
            self.calibration_error = str(error)
            self.model_errors["active"] = str(error)
            LOG.warning("Calibration not loaded: %s", error)

    def _load_fingerprint_reference(self, reference):
        if (not isinstance(reference, dict) or reference.get("mode") != "empirical_cross_spectrum"
                or reference.get("fingerprint_file") != "data/localization-steering-fingerprint.json"):
            raise ValueError("invalid steering fingerprint calibration reference")
        path = self.root / reference["fingerprint_file"]
        if not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError("steering fingerprint model is missing or oversized")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != reference.get("fingerprint_sha256"):
            raise ValueError("steering fingerprint model hash mismatch")
        model = json.loads(raw)
        from localization.fingerprint import FingerprintModel
        parsed = FingerprintModel(model)
        if (parsed.angles.tolist() != reference.get("angles_deg")
                or not math.isclose(parsed.resolution_deg, float(reference.get("resolution_deg", -1)))):
            raise ValueError("steering fingerprint summary mismatch")
        return model

    def _validate_profile_binding(self, value):
        if not isinstance(value, dict):
            raise ValueError("calibration must be an object")
        expected = self.noise_profile_id
        actual = value.get("noise_profile_id")
        if expected != actual or (self.profile_requested and expected is None):
            raise ValueError(f"calibration noise_profile_id mismatch: expected {expected!r}, found {actual!r}")
        if self.profile_requested and value.get("processing_version") != self.processing_version:
            raise ValueError(f"calibration processing_version mismatch: expected {self.processing_version!r}, found {value.get('processing_version')!r}")

    def _bind_profile(self, value):
        if self.noise_profile_id is not None:
            value["noise_profile_id"] = self.noise_profile_id
            value["processing_version"] = self.processing_version
        return value

    def _backup_before_profile_change(self, path):
        if not path.exists():
            return
        raw = path.read_bytes()
        try:
            previous = json.loads(raw)
            if (previous.get("noise_profile_id") == self.noise_profile_id
                    and (not self.profile_requested or previous.get("processing_version") == self.processing_version)):
                return
        except (ValueError, AttributeError):
            pass
        directory = self.root / "data" / "calibration-backups"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        target = directory / (path.name + "." + hashlib.sha256(raw).hexdigest()[:16] + ".bak")
        if not target.exists():
            with target.open("xb") as handle:
                handle.write(raw)
            target.chmod(0o600)

    @staticmethod
    def _normalize_draft_templates(templates):
        if not isinstance(templates, list) or len(templates) > 32:
            raise ValueError("draft must contain at most 32 templates")
        result = {}
        for template in templates:
            if not isinstance(template, dict):
                raise ValueError("draft template must be an object")
            label, angle = template.get("label"), template.get("azimuth_deg")
            if not isinstance(label, str) or not label.strip() or len(label) > 80 or label in result:
                raise ValueError("draft template label is invalid or duplicated")
            if not isinstance(angle, (int, float)) or not math.isfinite(angle) or not -180 <= angle <= 180:
                raise ValueError("draft template azimuth is invalid")
            delays = LocalizationService._raw_delays({"pairs_tdoa_samples": template.get("delays_samples")})
            mad = LocalizationService._raw_delays({"pairs_tdoa_samples": template.get("tdoa_mad_samples", [0, 0, 0])})
            frames = template.get("accepted_frames")
            if (delays is None or mad is None or np.any(mad < 0)
                    or not isinstance(frames, int) or isinstance(frames, bool) or frames < 1):
                raise ValueError("draft template delay, dispersion or accepted frame count is invalid")
            result[label] = {"label": label, "azimuth_deg": float(angle), "elevation_deg": None,
                             "delays_samples": delays.tolist(), "tdoa_mad_samples": mad.tolist(),
                             "accepted_frames": frames}
            quality = template.get("sample_quality")
            if isinstance(quality, dict) and quality.get("schema") == QUALITY_SCHEMA:
                result[label]["sample_quality"] = copy.deepcopy(quality)
        return result

    def _load_draft(self):
        if not self.draft_path.exists():
            return
        try:
            if self.draft_path.stat().st_size > 65536:
                raise ValueError("draft file exceeds 64 KiB")
            value = json.loads(self.draft_path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                self._validate_profile_binding(value)
            if (not isinstance(value, dict) or value.get("schema") != "m1-localization-calibration-draft/v1"
                    or value.get("sample_rate") != 16000 or value.get("scope") != "front_calibration_height"
                    or value.get("channel_indices") != self.config.get("capture", {}).get("channel_indices", [0, 2, 3])):
                raise ValueError("draft does not match this microphone stream")
            self.draft = self._normalize_draft_templates(value.get("templates"))
            self.draft_persisted = True
        except (OSError, ValueError, TypeError) as error:
            self.draft_storage_error = str(error)
            self.model_errors["draft"] = str(error)
            LOG.warning("Calibration draft not loaded: %s", error)

    def _persist_draft(self, replacement=None):
        draft = self.draft if replacement is None else replacement
        try:
            if self.profile_requested and self.noise_profile_id is None:
                raise ValueError("cannot persist calibration without a valid noise profile")
            templates = list(self._normalize_draft_templates(list(draft.values())).values())
            value = {"schema": "m1-localization-calibration-draft/v1", "sample_rate": 16000,
                     "channel_indices": list(self.config.get("capture", {}).get("channel_indices", [0, 2, 3])),
                     "scope": "front_calibration_height", "updated_at": time.time(), "templates": templates}
            self._bind_profile(value)
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
            if len(encoded) > 65536:
                raise ValueError("draft file exceeds 64 KiB")
            self.draft_path.parent.mkdir(parents=True, exist_ok=True)
            self._backup_before_profile_change(self.draft_path)
            temporary = self.draft_path.with_suffix(".tmp")
            with temporary.open("wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.draft_path)
            self.draft_storage_error = None
            self.draft_persisted = True
            self.model_errors.pop("draft", None)
            return True
        except (OSError, ValueError, TypeError) as error:
            self.draft_storage_error = str(error)
            self.draft_persisted = False
            LOG.warning("Calibration draft write failed: %s", error)
            return False

    def start(self):
        if self.threads:
            return
        self.stop_event.clear()
        if self._shared_window_port is not None:
            self._shared_window_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._shared_window_socket.setblocking(False)
            self._last_shared_window_mono = float("-inf")
        if hasattr(self.capture, "set_raw_observer"):
            self.capture.set_raw_observer(self.recorder.feed)
        for target, name in ((self._worker_loop, "localization-worker"),
                             (self._playback_loop, "localization-playback")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            self.threads.append(thread)
            thread.start()
        self.capture.start(self.offer)

    def stop(self):
        self.stop_event.set()
        self.recorder.stop()
        if hasattr(self.capture, "set_raw_observer"):
            self.capture.set_raw_observer(None)
        self.capture.stop()
        for thread in self.threads:
            thread.join(timeout=3)
        self.threads = []
        self.recent.invalidate("service_stopped")
        with self.processing_lock:
            if self._shared_window_socket is not None:
                self._shared_window_socket.close()
                self._shared_window_socket = None
            if self.vendor_doa:
                self.vendor_doa.reset()
                self.vendor_doa_status = {}
        with self.lock:
            if self.collecting:
                self.last_capture = self._capture_public(self.collecting)
                self.last_capture.update(status="failed", reason="service_stopped")
                self._persist_calibration_capture(self.collecting, self.last_capture)
                self.collecting = None

    def start_recording(self, label, duration_seconds):
        if not self.capture.snapshot().get("online"):
            raise RecordingError("capture_unavailable", "同步六通道输入尚未在线", 503)
        if not hasattr(self.capture, "set_raw_observer"):
            raise RecordingError("recording_unavailable", "当前采集器不支持原始诊断录制", 503)
        return self.recorder.start(label, duration_seconds)

    def offer(self, samples, metadata=None):
        item = (np.asarray(samples).copy(), dict(metadata or {}))
        try:
            self.frames.put_nowait(item)
        except queue.Full:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                pass
            item[1]["discontinuity"] = True
            with self.lock:
                self.metrics["queue_dropped_chunks"] += 1
            try:
                self.frames.put_nowait(item)
            except queue.Full:
                with self.lock:
                    self.metrics["queue_dropped_chunks"] += 1

    def _read_playback(self):
        url = self.playback_config.get("url", "http://127.0.0.1:8091/api/audio/playback")
        with urllib.request.urlopen(url, timeout=0.6) as response:
            payload = json.load(response)
        arbiter = payload.get("playback") or payload.get("output", {}).get("arbiter")
        if not isinstance(arbiter, dict) or not isinstance(arbiter.get("idle"), bool):
            raise RuntimeError("audio playback arbiter state unavailable")
        return not arbiter["idle"]

    def refresh_playback(self):
        try:
            active = bool(self.playback_reader())
            now = self.clock()
            with self.lock:
                self.playback_known = True
                self.playback_active = active
                self.playback_observed_at = now
                self.playback_error = None
                if active:
                    self.playback_until = now + float(self.playback_config.get("tail_seconds", 0.8))
        except Exception as error:
            with self.lock:
                self.playback_known = False
                self.playback_error = str(error)

    def _playback_loop(self):
        while not self.stop_event.is_set():
            self.refresh_playback()
            self.stop_event.wait(max(0.05, float(self.playback_config.get("poll_seconds", 0.3))))

    def _playback_reason(self):
        now = self.clock()
        if (not self.playback_known or self.playback_observed_at is None
                or now - self.playback_observed_at > 2):
            return "playback_status_unavailable"
        if self.playback_active:
            return "playback"
        if now < self.playback_until:
            return "playback_tail"
        return None

    def _offer_shared_window(self, result, captured):
        if (self._shared_window_socket is None
                or not (result.get("estimator_version") or "").startswith("cross-spectrum-fingerprint-v2:")
                or result.get("analysis_window_frames") != WINDOW_SAMPLES):
            return
        result["analysis_window"]["window_id"] = window_id(captured)
        if result.get("valid") is True:
            result["analysis_window"]["azimuth_deg"] = result["candidate_azimuth_deg"]
        if (result.get("valid") is not True or result.get("speech_active") is not True
                or self.model_errors
                or captured - self._last_shared_window_mono < self._shared_window_hop_ms / 1000):
            return
        pcm = self.localizer.shared_window_pcm(WINDOW_SAMPLES)
        if pcm is None:
            return
        packet = SharedAudioWindow(captured, result["analysis_window"]["azimuth_deg"], pcm)
        try:
            self._shared_window_socket.sendto(packet.packet(), (LOOPBACK, self._shared_window_port))
        except OSError:
            self.metrics["shared_window_send_errors"] += 1
            return
        self._last_shared_window_mono = captured
        self.metrics["shared_windows_sent"] += 1

    def process(self, samples, metadata=None):
        """Process one complete synchronized chunk; also usable with test captures."""
        metadata = metadata or {}
        with self.processing_lock:
            now = self.clock()
            raw_timestamp = metadata.get("captured_mono", now)
            try:
                captured = float(raw_timestamp)
                timestamp_valid = not isinstance(raw_timestamp, bool) and math.isfinite(captured) and captured <= now
            except (TypeError, ValueError, OverflowError):
                timestamp_valid = False
            rejected = None
            with self.lock:
                if not timestamp_valid:
                    self.metrics["invalid_timestamp_chunks"] += 1
                    rejected = "invalid_capture_timestamp"
                elif self._capture_watermark is not None and captured <= self._capture_watermark:
                    self.metrics["out_of_order_chunks"] += 1
                    rejected = "out_of_order_capture"
                else:
                    self._capture_watermark = captured
            if rejected:
                return {"valid": False, "reason": rejected, "azimuth_deg": None, "elevation_deg": None,
                        "candidate_accepted": False, "candidate_label": None, "dsp_processed": False}
            with self.lock:
                reset_capture_epoch = self._capture_reset_pending
                self._capture_reset_pending = False
            if reset_capture_epoch:
                self.recent.invalidate("capture_discontinuity")
                self.localizer.reset()
                if self.calibration_localizer is not None:
                    self.calibration_localizer.reset()
            sequence = metadata.get("sequence")
            gap = (sequence is not None and self._last_sequence is not None
                   and sequence != self._last_sequence + 1)
            if metadata.get("discontinuity") or gap:
                self.recent.invalidate("capture_discontinuity")
                self.localizer.reset()
                if gap:
                    with self.lock:
                        self.metrics["sequence_gaps"] += 1
            self._last_sequence = sequence
            with self.lock:
                blocked = self._playback_reason()
                calibration_pass = (self.calibration_localizer
                                    if self.collecting and self.calibration_localizer is not None else None)
            raw_recording = self.recorder.is_active()
            if self.vendor_doa:
                try:
                    if reset_capture_epoch or gap or metadata.get("discontinuity") or blocked or raw_recording or calibration_pass:
                        self.vendor_doa.reset()
                        self.vendor_doa_status = {}
                    if not (blocked or raw_recording or calibration_pass) and now - captured <= self.stale_seconds:
                        self.vendor_doa_status = self.vendor_doa.process(samples, captured)
                except (RuntimeError, ValueError) as error:
                    self.vendor_doa.reset()
                    self.vendor_doa_status = {"error": str(error)}
            calibration_result = None
            if blocked:
                result = {"valid": False, "reason": blocked, "azimuth_deg": None,
                          "elevation_deg": None, "quality_score": 0.0, "frame": "mic_array"}
                self.localizer.reset()
                with self.lock:
                    self.metrics["playback_skipped_chunks"] += 1
            elif raw_recording:
                # A bounded six-channel diagnostic recording is loss-intolerant.
                # Avoid competing with ALSA's 128 ms read deadline for CPU while
                # the recorder is active; live localization resumes afterwards.
                result = {"valid": False, "reason": "raw_recording", "azimuth_deg": None,
                          "elevation_deg": None, "quality_score": 0.0, "frame": "mic_array"}
                self.localizer.reset()
                with self.lock:
                    self.metrics["raw_recording_skipped_chunks"] += 1
            elif calibration_pass is not None:
                # The broad raw-delay pass is the only useful estimate during
                # recalibration. Running it alongside the active model costs
                # more than one 64 ms input period on the robot and makes the
                # worker queue drop alternate chunks.
                calibration_result = dict(calibration_pass.process(samples))
                result = dict(calibration_result)
                result.update(valid=False, reason="calibrating", azimuth_deg=None,
                              elevation_deg=None, label=None, candidate_accepted=False,
                              candidate_label=None)
            else:
                result = dict(self.localizer.process(samples))
            result.setdefault("source", "srp_phat")
            result.setdefault("frame", "mic_array")
            result["dsp_processed"] = not bool(blocked or raw_recording)
            result["dsp_reason"] = (None if blocked or raw_recording else
                                    (calibration_result or result).get("reason"))
            span_ms = result.get("analysis_window_ms", len(samples) / 16)
            if not isinstance(span_ms, (int, float)) or not math.isfinite(span_ms) or not 0 < span_ms <= 10000:
                raise ValueError("DSP returned an invalid analysis window duration")
            span_frames = result.get("analysis_window_frames", int(round(span_ms * 16)))
            result.update(analysis_window_ms=float(span_ms), analysis_window_frames=span_frames,
                          observation_reference="window_end")
            result["analysis_window"] = {"start_mono": captured - span_ms / 1000,
                "end_mono": captured, "centre_mono": captured - span_ms / 2000,
                "span_ms": float(span_ms), "frames": span_frames,
                "timestamp_kind": metadata.get("timestamp_kind", "capture_end_estimate")}
            if self.profile_requested:
                result["noise_profile_id"] = self.noise_profile_id
                result["processing_version"] = self.processing_version
            # Keep the DSP gate reason for calibration diagnostics before the
            # public uncalibrated state replaces it with "uncalibrated".
            if calibration_result is None:
                calibration_result = dict(result)
            with self.lock:
                stale = self.clock() - captured > self.stale_seconds
                if stale:
                    self.metrics["stale_chunks"] += 1
                if not self._calibrated():
                    result.update(valid=False, azimuth_deg=None, elevation_deg=None)
                    if not blocked:
                        result["reason"] = "noise_profile_unavailable" if self.profile_error else "uncalibrated"
                    result.update(candidate_accepted=False, candidate_label=None)
                if stale:
                    result.update(valid=False, reason="stale", candidate_accepted=False,
                                  candidate_label=None, dsp_processed=False)
                if self._capture_reset_pending:
                    # An offline snapshot may have invalidated this capture
                    # epoch while DSP ran outside the state lock.
                    result.update(valid=False, reason="capture_unavailable", candidate_accepted=False,
                                  candidate_label=None, dsp_processed=False)
                if result.get("valid") is not True:
                    result.update(azimuth_deg=None, elevation_deg=None, label=None)
                self._offer_shared_window(result, captured)
                self.latest = result
                self.latest_mono = captured
                self.processing_error = None
                self.metrics["processed_chunks"] += 1
                if self.profile_error:
                    self.recent.invalidate("profile_error")
                elif self.model_errors:
                    self.recent.invalidate("model_error")
                elif 0 <= self.clock() - captured <= self.stale_seconds:
                    self.recent.update(result, captured)
                if result.get("valid") is True:
                    self.last_valid = copy.deepcopy(result)
                    self.last_valid["updated_at"] = time.time()
                    self.last_valid_mono = captured
                self._finish_calibration_if_due()
                if (self.collecting and self.calibration_localizer and not blocked
                        and calibration_pass is None):
                    calibration_result = self.calibration_localizer.process(samples)
                self._add_calibration_sample(calibration_result, blocked, captured,
                                             float(calibration_result.get("analysis_window_ms", span_ms)) / 1000, metadata)
        return result

    def _worker_loop(self):
        while not self.stop_event.is_set():
            try:
                samples, metadata = self.frames.get(timeout=0.1)
                self.process(samples, metadata)
            except queue.Empty:
                with self.lock:
                    self._finish_calibration_if_due()
            except Exception as error:
                LOG.exception("Localization frame failed")
                with self.processing_lock:
                    for localizer in (self.localizer, self.calibration_localizer):
                        if localizer is not None:
                            try:
                                localizer.reset()
                            except Exception:
                                LOG.warning("Could not reset localization history", exc_info=True)
                    with self.lock:
                        self.processing_error = str(error)
                        self.metrics["processing_errors"] += 1
                        self.recent.invalidate("processing_error")
                        self.latest.update(valid=False, reason="processing_error", azimuth_deg=None,
                                           elevation_deg=None, label=None, candidate_accepted=False,
                                           candidate_label=None, dsp_processed=False)

    @staticmethod
    def _raw_delays(result):
        value = result.get("pairs_tdoa_samples")
        if isinstance(value, dict):
            value = [value.get(key) for key in ("01", "02", "12")]
        try:
            values = np.asarray(value, dtype=float)
            return values if values.shape == (3,) and np.all(np.isfinite(values)) else None
        except (TypeError, ValueError):
            return None

    def _add_calibration_sample(self, result, blocked, captured, frame_seconds, metadata=None):
        collection = self.collecting
        if not collection:
            return
        values = self._raw_delays(result)
        speech = result.get("speech_active", result.get("speech_activity_estimate", False)) is True
        clip = result.get("clip_ratio", result.get("clipping_ratio", 0))
        consistency = result.get("tdoa_consistency_samples", float("inf"))
        coherence = result.get("pair_coherence", [])
        coherent = (isinstance(coherence, (list, tuple)) and len(coherence) == 3
                    and all(isinstance(value, (int, float)) and math.isfinite(value)
                            and value >= 0.38 for value in coherence))
        ratios = result.get("pair_peak_ratios", result.get("pair_peak_ratio", []))
        unambiguous = (isinstance(ratios, (list, tuple)) and len(ratios) == 3
                       and all(isinstance(value, (int, float)) and math.isfinite(value)
                               and value >= 1.08 for value in ratios))
        within_window = (captured - frame_seconds >= collection["started_mono"]
                         and captured <= collection["deadline"])
        clip_ok = (isinstance(clip, (int, float)) and math.isfinite(clip) and 0 <= clip <= 0.01)
        consistency_ok = (isinstance(consistency, (int, float)) and math.isfinite(consistency)
                          and 0 <= consistency <= 0.8)
        accepted = (not blocked and speech and values is not None
                    and coherent and unambiguous and within_window
                    and clip_ok and consistency_ok and not result.get("warmup", False))
        # Count every failed gate, so a noisy frame can explain multiple causes.
        # Playback deliberately skips DSP: its absent fields are not microphone
        # failures and must not inflate speech/coherence/missing counts.
        failures = []
        if blocked:
            failures.append("playback")
            playback_counts = collection["playback_rejection_counts"]
            playback_counts[str(blocked)] = playback_counts.get(str(blocked), 0) + 1
        else:
            if result.get("warmup", False):
                failures.append("warmup")
            for reason, passed in (("speech", speech), ("stale", within_window),
                                   ("coherence", coherent), ("peak", unambiguous),
                                   ("consistency", consistency_ok), ("clip", clip_ok)):
                if not passed:
                    failures.append(reason)
            missing = []
            if values is None:
                missing.append("pairs_tdoa_samples")
            if "speech_active" not in result and "speech_activity_estimate" not in result:
                missing.append("speech_active")
            for name, value in (("pair_coherence", coherence), ("pair_peak_ratios", ratios)):
                if not (isinstance(value, (list, tuple)) and len(value) == 3
                        and all(isinstance(item, (int, float)) and math.isfinite(item) for item in value)):
                    missing.append(name)
            for name, value in (("clip_ratio", clip), ("tdoa_consistency_samples", consistency)):
                if not isinstance(value, (int, float)) or not math.isfinite(value):
                    missing.append(name)
            if missing:
                failures.append("missing")
                counts = collection["missing_diagnostics_counts"]
                for name in missing:
                    counts[name] = counts.get(name, 0) + 1
            self._summarize_calibration_diagnostics(collection, result)
        if accepted:
            collection["samples"].append(values.tolist())
            source = metadata or {}
            input_frames = int(self.config.get("capture", {}).get("chunk_frames", 1024))
            chunks = result.get("analysis_window_chunks", max(1, int(round(frame_seconds * 16000 / input_frames))))
            collection["_sample_supports"].append({"sequence": source.get("sequence"),
                "window_chunks": chunks,
                "start_ms": (captured - frame_seconds - collection["started_mono"]) * 1000,
                "end_ms": (captured - collection["started_mono"]) * 1000})
            collection["accepted_frames"] += 1
        else:
            collection["rejected_frames"] += 1
            for reason in failures:
                collection["rejection_counts"][reason] += 1
        self._trace_calibration_frame(collection, result, metadata or {}, captured,
                                      frame_seconds, accepted, failures, within_window, blocked)

    @staticmethod
    def _diagnostic_number(value):
        """Only finite scalar/three-value diagnostics may enter the journal."""
        if isinstance(value, (list, tuple)):
            if len(value) != 3:
                return None
            return [LocalizationService._diagnostic_number(item) for item in value]
        if isinstance(value, (int, float, np.integer, np.floating)) and math.isfinite(value):
            return float(value)
        return None

    def _trace_calibration_frame(self, collection, result, metadata, captured,
                                 frame_seconds, accepted, failures, within_window, blocked):
        diagnostics = {}
        for name in ("channel_levels_db", "speech_band_level_db", "level_db", "snr_db",
                     "spectral_effective_bins", "pair_coherence", "pair_peak_ratios",
                     "pairs_tdoa_samples", "tdoa_consistency_samples", "clip_ratio", "noise_floor_dbfs"):
            value = result.get(name)
            if name == "pair_peak_ratios" and value is None:
                value = result.get("pair_peak_ratio")
            diagnostics[name] = self._diagnostic_number(value)
        diagnostics["noise_updated"] = result.get("noise_updated") if isinstance(result.get("noise_updated"), bool) else None
        diagnostics["noise_update_reason"] = (str(result["noise_update_reason"])[:100]
                                               if result.get("noise_update_reason") is not None else None)
        for name in ("activity_gates", "effective_thresholds"):
            values = result.get(name)
            diagnostics[name] = {}
            if isinstance(values, dict):
                for key, value in list(values.items())[:32]:
                    if isinstance(value, bool):
                        diagnostics[name][str(key)[:80]] = value
                    elif isinstance(value, (int, float, np.integer, np.floating)) and math.isfinite(value):
                        diagnostics[name][str(key)[:80]] = float(value)
        frame = {"index": collection["accepted_frames"] + collection["rejected_frames"],
                 "captured_end_offset_ms": round((captured - collection["started_mono"]) * 1000, 3),
                 "captured_start_offset_ms": round((captured - frame_seconds - collection["started_mono"]) * 1000, 3),
                 "processed_offset_ms": round((self.clock() - collection["started_mono"]) * 1000, 3),
                 "age_ms": round((self.clock() - captured) * 1000, 3),
                 "frame_duration_ms": round(frame_seconds * 1000, 3),
                 "within_window": bool(within_window), "accepted": bool(accepted),
                 "rejections": list(failures), "playback_reason": blocked,
                 "dsp_reason": str(result.get("dsp_reason", result.get("reason")))[:100]
                               if result.get("dsp_reason", result.get("reason")) else None,
                 "dsp_processed": not bool(blocked),
                 "warmup": bool(result.get("warmup", False)),
                 "noise_profile_id": result.get("noise_profile_id", self.noise_profile_id),
                 "analysis_window_frames": result.get("analysis_window_frames", int(round(frame_seconds * 16000))),
                 "speech_active": result.get("speech_active", result.get("speech_activity_estimate", False)) is True,
                 "sequence": self._diagnostic_number(metadata.get("sequence")),
                 "reader_lag_frames": self._diagnostic_number(metadata.get("reader_lag_frames")),
                 "timestamp_kind": str(metadata.get("timestamp_kind", "unspecified"))[:100],
                 "discontinuity": bool(metadata.get("discontinuity", False)),
                 "diagnostics": diagnostics}
        frames = collection["_frame_diagnostics"]
        if len(frames) >= self.calibration_log_max_frames:
            # Retain both the opening boundary and latest frames if an abnormal
            # producer exceeds the configured cap.
            del frames[self.calibration_log_max_frames // 2]
            collection["_frame_diagnostics_omitted"] += 1
        frames.append(frame)

    def _persist_calibration_capture(self, collection, result):
        """One bounded JSONL record per completed/stopped/cancelled collection."""
        frames = copy.deepcopy(collection["_frame_diagnostics"])
        omitted = collection["_frame_diagnostics_omitted"]
        record = {"schema": "m1-localization-calibration-diagnostics/v1",
                  "event": "calibration_capture_finished", "recorded_at": time.time(),
                  "pid": os.getpid(), "capture": copy.deepcopy(result),
                  "capture_state": self.capture.snapshot(), "metrics_end": dict(self.metrics),
                  "gates": {"coherence_min": 0.38, "pair_peak_ratio_min": 1.08,
                            "consistency_max_samples": 0.8, "clip_ratio_max": 0.01,
                            "speech_active_required": True,
                            "window": "full_chunk_inside_start_and_deadline",
                            "min_valid_frames": max(3, int(self.config.get("calibration", {}).get("min_valid_frames", 10))),
                            "max_tdoa_mad_samples": float(self.config.get("calibration", {}).get("max_tdoa_mad_samples", 0.7))}}
        try:
            while True:
                record.update(frames=frames, frames_omitted=omitted)
                encoded = (json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
                if len(encoded) <= self.calibration_log_max_bytes:
                    break
                if not frames:
                    raise ValueError("calibration summary exceeds diagnostic journal limit")
                keep = len(frames) // 4
                retained = frames[:keep] + frames[-keep:] if keep else []
                omitted += len(frames) - len(retained)
                frames = retained
            path = self.calibration_log_path
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size + len(encoded) > self.calibration_log_max_bytes:
                for number in range(self.calibration_log_backups, 0, -1):
                    source = path if number == 1 else Path(str(path) + f".{number - 1}")
                    target = Path(str(path) + f".{number}")
                    if source.exists():
                        source.replace(target)
                if not self.calibration_log_backups:
                    path.unlink()
            with path.open("ab") as handle:
                handle.write(encoded)
            self.calibration_log_error = None
            result["diagnostic_log"] = {"path": str(path), "written": True,
                                        "frames": len(frames), "frames_omitted": omitted}
        except (OSError, ValueError, TypeError) as error:
            self.calibration_log_error = str(error)
            result["diagnostic_log"] = {"path": str(self.calibration_log_path), "written": False,
                                        "error": str(error)}
            LOG.warning("Calibration diagnostic journal write failed: %s", error)

    @staticmethod
    def _summarize_calibration_diagnostics(collection, result):
        """Constant-size numeric summaries; never retain PCM or raw frame lists."""
        summary = collection["diagnostics_summary"]
        for name, size in (("channel_levels_db", 3), ("speech_band_level_db", None),
                           ("snr_db", None), ("noise_floor_dbfs", None),
                           ("pair_coherence", 3), ("pair_peak_ratios", 3)):
            raw = result.get(name)
            if name == "pair_peak_ratios" and raw is None:
                raw = result.get("pair_peak_ratio")
            try:
                value = np.asarray(raw, dtype=float)
                if value.shape != (() if size is None else (size,)) or not np.all(np.isfinite(value)):
                    continue
            except (TypeError, ValueError):
                continue
            previous = summary.get(name)
            count = previous["frames"] + 1 if previous else 1
            mean = (np.asarray(previous["mean"]) + (value - np.asarray(previous["mean"])) / count
                    if previous else value)
            minimum = np.minimum(previous["min"], value) if previous else value
            maximum = np.maximum(previous["max"], value) if previous else value
            summary[name] = {"frames": count, "mean": mean.tolist(), "min": minimum.tolist(),
                             "max": maximum.tolist(), "last": value.tolist()}

    def start_calibration(self, label, azimuth_deg, duration_seconds=4):
        label = str(label or "").strip()
        if not label or len(label) > 80:
            raise LocalizationError("invalid_label", "标定位置名称不能为空且最多 80 字符", 422)
        if (not isinstance(azimuth_deg, (int, float)) or not math.isfinite(azimuth_deg)
                or not -180 <= azimuth_deg <= 180):
            raise LocalizationError("invalid_azimuth", "标定角度需在 -180 到 180 度", 422)
        azimuth_deg = (float(azimuth_deg) + 180.0) % 360.0 - 180.0
        if not isinstance(duration_seconds, (int, float)) or not 1 <= duration_seconds <= 20:
            raise LocalizationError("invalid_duration", "采样时长需在 1 到 20 秒", 422)
        with self.lock:
            if self.profile_error:
                raise LocalizationError("noise_profile_unavailable", self.profile_error, 503)
            if self.collecting:
                raise LocalizationError("calibration_busy", "正在采集另一个方向")
            if label not in self.draft and len(self.draft) >= 32:
                raise LocalizationError("draft_limit_reached", "草稿已达到 32 个方向，请重置草稿或更新现有方向")
            if not self.capture.snapshot().get("online"):
                raise LocalizationError("capture_unavailable", "同步三麦输入尚未在线")
            blocked = self._playback_reason()
            if blocked:
                raise LocalizationError(blocked, "请等待机器人播放结束、状态恢复后再采样")
            now = self.clock()
            # A previous empirical model narrows its lag search. Recalibration
            # needs the original broad raw-delay search, independently of it.
            self.calibration_localizer = None
            if self._calibrated():
                raw_config = self._dsp_config(None)
                raw_config.update(calibrated=False, microphones_m=None, calibration_templates=[])
                self.calibration_localizer = self.localizer_factory(raw_config)
            self.collecting = {"id": uuid.uuid4().hex, "label": label,
                               "azimuth_deg": float(azimuth_deg), "duration_seconds": float(duration_seconds),
                               "started_at": time.time(), "started_mono": now,
                               "deadline": now + duration_seconds, "samples": [],
                               "accepted_frames": 0, "rejected_frames": 0,
                               "rejection_counts": {name: 0 for name in (
                                   "playback", "speech", "stale", "coherence", "peak",
                                   "consistency", "clip", "missing", "warmup")},
                               "playback_rejection_counts": {}, "missing_diagnostics_counts": {},
                               "diagnostics_summary": {},
                               "noise_profile_id": self.noise_profile_id,
                               "processing_version": self.processing_version,
                               "_frame_diagnostics": [], "_frame_diagnostics_omitted": 0,
                               "_sample_supports": [],
                               "capture_at_start": self.capture.snapshot(), "metrics_start": dict(self.metrics),
                               "rejection_counting": "all_failed_gates_per_frame",
                               "stale_gate": "outside_calibration_capture_window"}
            self.calibration_error = None
        return self.calibration_status()

    def _capture_public(self, collection):
        value = {key: copy.deepcopy(item) for key, item in collection.items()
                 if key not in ("samples", "started_mono", "deadline") and not key.startswith("_")}
        value.update(diagnostic_frames=len(collection["_frame_diagnostics"]),
                     diagnostic_frames_omitted=collection["_frame_diagnostics_omitted"])
        elapsed = max(0, self.clock() - collection["started_mono"])
        value.update(elapsed_seconds=round(min(collection["duration_seconds"], elapsed), 2),
                     remaining_seconds=round(max(0, collection["duration_seconds"] - elapsed), 2),
                     progress=min(1.0, elapsed / collection["duration_seconds"]))
        return value

    def _finish_calibration_if_due(self):
        collection = self.collecting
        if not collection or self.clock() < collection["deadline"]:
            return
        result = self._capture_public(collection)
        calibration = self.config.get("calibration", {})
        minimum = max(3, int(calibration.get("min_valid_frames", 10)))
        quality_config = copy.deepcopy(calibration.get("quality", {}))
        quality_config.setdefault("min_inliers", minimum)
        quality = evaluate_calibration(collection["samples"], collection["_sample_supports"], quality_config)
        quality.update(capture_total_frames=collection["accepted_frames"] + collection["rejected_frames"],
                       gate_accepted_frames=collection["accepted_frames"],
                       gate_rejected_frames=collection["rejected_frames"])
        result["sample_quality"] = quality
        if collection["accepted_frames"] < minimum:
            result.update(status="failed", reason="insufficient_speech")
        elif not quality["accepted"]:
            result.update(status="failed", reason="ambiguous_clusters" if "ambiguous_clusters" in quality["reasons"] else "insufficient_calibration_support")
        else:
            median = np.asarray(quality["median_delays_samples"])
            mad = np.asarray(quality["tdoa_mad_samples"])
            if float(np.max(mad)) > float(calibration.get("max_tdoa_mad_samples", 0.7)):
                quality.update(accepted=False, quality="limited")
                quality["reasons"].append("unstable_direction")
                result.update(status="failed", reason="unstable_direction", tdoa_mad_samples=mad.tolist())
            else:
                template = {"label": collection["label"], "azimuth_deg": collection["azimuth_deg"],
                            "elevation_deg": None, "delays_samples": median.tolist(),
                            "accepted_frames": quality["inlier_samples"], "tdoa_mad_samples": mad.tolist(),
                            "sample_quality": template_quality(quality)}
                self.draft[collection["label"]] = template
                persisted = self._persist_draft()
                result.update(status="completed", reason=None, template=copy.deepcopy(template))
                result["draft_storage"] = {"persisted": persisted, "path": str(self.draft_path),
                                           "last_error": self.draft_storage_error}
        self._persist_calibration_capture(collection, result)
        self.last_capture = result
        self.calibration_error = result.get("reason")
        self.collecting = None
        self.calibration_localizer = None

    @staticmethod
    def _validate_templates(templates):
        if not isinstance(templates, list) or len(templates) < 3:
            raise LocalizationError("insufficient_templates", "至少需要前方、左侧、右侧三个有效标定方向")
        angles = []
        for item in templates:
            if not isinstance(item, dict):
                raise LocalizationError("invalid_template", "标定模板格式无效")
            angle = item.get("azimuth_deg")
            if not isinstance(angle, (int, float)) or not math.isfinite(angle) or not -90 <= angle <= 90:
                raise LocalizationError("invalid_template", "标定模板方向无效")
            values = LocalizationService._raw_delays({"pairs_tdoa_samples": item.get("delays_samples")})
            if values is None:
                raise LocalizationError("invalid_template", "标定模板时差无效")
            angles.append(float(angle))
        from localization.dsp import empirical_templates_separable
        if not empirical_templates_separable(templates):
            raise LocalizationError("indistinguishable_templates", "不同标定位置的时差过于相似，请检查位置并重新采样")
        angles = sorted(angles)
        if (min(np.diff(angles)) < 10 or min(angles) > -10 or max(angles) < 10
                or not any(abs(angle) <= 15 for angle in angles)):
            raise LocalizationError("insufficient_coverage", "请分别采集相隔至少 10 度的左、正前、右方向")

    def _validate_geometry_model(self, model):
        if not isinstance(model, dict) or model.get("mode") != "geometry_2d":
            raise LocalizationError("invalid_geometry", "二维几何标定模型格式无效", 422)
        capture_indices = self.config.get("capture", {}).get("channel_indices", [0, 2, 3])
        if model.get("sample_rate") != 16000 or model.get("channel_indices") != capture_indices:
            raise LocalizationError("geometry_stream_mismatch", "几何标定与当前麦克风流不匹配", 422)
        if model.get("channel_mapping") != ["rear", "left_shoulder", "right_shoulder"]:
            raise LocalizationError("geometry_stream_mismatch", "几何标定通道必须为 [背部、左肩、右肩]", 422)
        try:
            positions = np.asarray(model.get("microphones_m"), dtype=float)
            delays = np.asarray(model.get("channel_delay_samples"), dtype=float)
            weights = np.asarray(model.get("pair_weights"), dtype=float)
        except (TypeError, ValueError) as error:
            raise LocalizationError("invalid_geometry", "几何标定数值无效", 422) from error
        if (positions.shape != (3, 3) or not np.all(np.isfinite(positions))
                or np.linalg.matrix_rank(positions[1:, :2]-positions[0, :2], tol=1e-5) < 2):
            raise LocalizationError("invalid_geometry", "麦克风二维坐标缺失或退化", 422)
        if positions[1, 1] <= positions[0, 1]+0.005 or positions[2, 1] >= positions[0, 1]-0.005:
            raise LocalizationError("invalid_geometry", "坐标必须遵循 [背部、左肩、右肩] 通道顺序", 422)
        if delays.shape != (3,) or not np.all(np.isfinite(delays)) or np.max(np.abs(delays)) > 32:
            raise LocalizationError("invalid_geometry", "固定通道延迟无效", 422)
        if (weights.shape != (3,) or not np.all(np.isfinite(weights))
                or np.any(weights <= 0) or np.max(weights) > 4):
            raise LocalizationError("invalid_geometry", "麦克风对权重无效", 422)
        angle_range = model.get("azimuth_range_deg")
        step = model.get("azimuth_step_deg")
        if (angle_range != [-180, 180] or not isinstance(step, (int, float))
                or not math.isfinite(step) or not 0.5 <= step <= 15
                or model.get("estimate_elevation") is not False
                or not isinstance(model.get("geometry_version"), str)
                or not model.get("geometry_version")):
            raise LocalizationError("invalid_geometry", "几何模型必须声明二维 360 度搜索范围", 422)
        fit = model.get("fit")
        if (not isinstance(fit, dict) or not isinstance(fit.get("directions_used"), int)
                or fit["directions_used"] < 8):
            raise LocalizationError("insufficient_geometry_support", "几何模型至少需要八个方向的标定支持", 422)

    def commit_calibration(self):
        with self.processing_lock, self.lock:
            if self.profile_error:
                raise LocalizationError("noise_profile_unavailable", self.profile_error, 503)
            if self.collecting:
                raise LocalizationError("calibration_busy", "请等待当前方向采样结束")
            templates = sorted(copy.deepcopy(list(self.draft.values())), key=lambda item: item["azimuth_deg"])
            self._validate_templates(templates)
            model = {"schema": "m1-localization-calibration/v1", "sample_rate": 16000,
                     "channel_indices": list(self.config.get("capture", {}).get("channel_indices", [0, 2, 3])),
                     "scope": "front_calibration_height", "geometry_version": "empirical-front-v1",
                     "calibrated_at": time.time(), "templates": templates}
            self._bind_profile(model)
            replacement = self.localizer_factory(self._dsp_config(model))
            self.calibration_path.parent.mkdir(parents=True, exist_ok=True)
            self._backup_before_profile_change(self.calibration_path)
            temporary = self.calibration_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(model, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.calibration_path)
            self.active_model = model
            self.localizer = replacement
            self.latest.update(valid=False, reason="waiting_for_calibrated_observation",
                               azimuth_deg=None, elevation_deg=None)
            self.last_valid = None
            self.last_valid_mono = None
            self.recent.invalidate("model_changed")
            self.calibration_error = None
            self.model_errors.pop("active", None)
            if self._persist_draft({}):
                self.draft = {}
        return self.snapshot()

    def commit_geometry(self, proposed):
        """Atomically activate a fitted horizontal geometry without touching capture."""
        with self.processing_lock, self.lock:
            if self.profile_error:
                raise LocalizationError("noise_profile_unavailable", self.profile_error, 503)
            if self.collecting:
                raise LocalizationError("calibration_busy", "请等待当前方向采样结束")
            if not isinstance(proposed, dict):
                raise LocalizationError("invalid_geometry", "二维几何标定模型格式无效", 422)
            allowed = ("microphones_m", "channel_delay_samples", "pair_weights",
                       "azimuth_step_deg", "geometry_version", "fit", "channel_mapping")
            model = {key: copy.deepcopy(proposed[key]) for key in allowed if key in proposed}
            model["schema"] = "m1-localization-calibration/v2"
            model["mode"] = "geometry_2d"
            model["sample_rate"] = 16000
            model["channel_indices"] = list(
                self.config.get("capture", {}).get("channel_indices", [0, 2, 3]))
            model["coordinate_frame"] = "base_link"
            model["estimate_elevation"] = False
            model["azimuth_range_deg"] = [-180, 180]
            model["calibrated_at"] = time.time()
            self._validate_geometry_model(model)
            self._bind_profile(model)
            replacement = self.localizer_factory(self._dsp_config(model))
            self.calibration_path.parent.mkdir(parents=True, exist_ok=True)
            self._backup_before_profile_change(self.calibration_path)
            temporary = self.calibration_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(model, ensure_ascii=False, allow_nan=False, indent=2),
                                 encoding="utf-8")
            temporary.replace(self.calibration_path)
            self.active_model = model
            self.localizer = replacement
            self.latest.update(valid=False, reason="waiting_for_calibrated_observation",
                               azimuth_deg=None, elevation_deg=None)
            self.last_valid = None
            self.last_valid_mono = None
            self.recent.invalidate("model_changed")
            self.calibration_error = None
            self.model_errors.pop("active", None)
            if self._persist_draft({}):
                self.draft = {}
        return self.snapshot()

    def commit_fingerprint(self, proposed):
        """Atomically activate a validated full-circle cross-spectrum model."""
        with self.processing_lock, self.lock:
            if self.profile_error:
                raise LocalizationError("noise_profile_unavailable", self.profile_error, 503)
            if self.collecting:
                raise LocalizationError("calibration_busy", "请等待当前方向采样结束")
            try:
                model = copy.deepcopy(proposed)
                model["activation_allowed"] = True
                model["activated_at"] = time.time()
                from localization.fingerprint import FingerprintModel
                parsed = FingerprintModel(model)
            except (TypeError, ValueError) as error:
                raise LocalizationError("invalid_fingerprint", str(error), 422) from error
            model_raw = (json.dumps(model, ensure_ascii=False, separators=(",", ":"),
                                    allow_nan=False) + "\n").encode("utf-8")
            if len(model_raw) > 1024 * 1024:
                raise LocalizationError("fingerprint_too_large", "声源方向指纹模型超过 1 MiB", 422)
            fingerprint_path = self.root / "data" / "localization-steering-fingerprint.json"
            reference = {
                "schema": "m1-localization-calibration/v3",
                "mode": "empirical_cross_spectrum",
                "sample_rate": 16000,
                "channel_indices": list(self.config.get("capture", {}).get("channel_indices", [0, 2, 3])),
                "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
                "coordinate_frame": "base_link", "scope": "horizontal_360",
                "geometry_version": "empirical-cross-spectrum-v1",
                "fingerprint_file": "data/localization-steering-fingerprint.json",
                "fingerprint_sha256": hashlib.sha256(model_raw).hexdigest(),
                "angles_deg": parsed.angles.tolist(), "resolution_deg": parsed.resolution_deg,
                "development_evidence": copy.deepcopy(model.get("development_evidence")),
                "accuracy_verified": False, "calibrated_at": time.time(),
            }
            self._bind_profile(reference)
            previous_fingerprint = self.fingerprint_model
            self.fingerprint_model = model
            try:
                replacement = self.localizer_factory(self._dsp_config(reference))
            except Exception:
                self.fingerprint_model = previous_fingerprint
                raise
            self.calibration_path.parent.mkdir(parents=True, exist_ok=True)
            backup = self.root / "data" / "calibration-backups"
            backup.mkdir(mode=0o700, parents=True, exist_ok=True)
            for path in (self.calibration_path, fingerprint_path):
                if path.is_file():
                    raw = path.read_bytes()
                    target = backup / (path.name + "." + hashlib.sha256(raw).hexdigest()[:16] + ".bak")
                    if not target.exists():
                        target.write_bytes(raw)
                        target.chmod(0o600)
            fingerprint_tmp = fingerprint_path.with_suffix(".tmp")
            fingerprint_tmp.write_bytes(model_raw)
            fingerprint_tmp.chmod(0o600)
            fingerprint_tmp.replace(fingerprint_path)
            reference_tmp = self.calibration_path.with_suffix(".tmp")
            reference_tmp.write_text(json.dumps(reference, ensure_ascii=False, allow_nan=False, indent=2),
                                     encoding="utf-8")
            reference_tmp.replace(self.calibration_path)
            self.active_model, self.localizer = reference, replacement
            self.latest.update(valid=False, reason="waiting_for_calibrated_observation",
                               azimuth_deg=None, elevation_deg=None)
            self.last_valid = None
            self.last_valid_mono = None
            self.recent.invalidate("model_changed")
            self.calibration_error = None
            self.model_errors.pop("active", None)
        return self.snapshot()

    def reset_calibration(self):
        with self.lock:
            if self.collecting:
                result = self._capture_public(self.collecting)
                result.update(status="cancelled", reason="calibration_reset")
                self._persist_calibration_capture(self.collecting, result)
            self.collecting = None
            self.calibration_localizer = None
            if not self._persist_draft({}):
                raise LocalizationError("draft_storage_unavailable", "清空标定草稿落盘失败，请检查存储后重试", 503)
            self.draft = {}
            self.last_capture = None
            self.calibration_error = None
        return self.calibration_status()

    def calibration_status(self):
        with self.lock:
            self._finish_calibration_if_due()
            current = self._capture_public(self.collecting) if self.collecting else {}
            drafts = copy.deepcopy(list(self.draft.values()))
            try:
                self._validate_templates(drafts)
                can_commit = not self.collecting
            except (ValueError, TypeError):
                can_commit = False
            horizontal_active = (self.active_model or {}).get("mode") in ("geometry_2d", "empirical_cross_spectrum")
            return {"calibrated": self._calibrated(),
                    "scope": "horizontal_360" if horizontal_active else "front_calibration_height",
                    "active_quality": assess_model_quality(self.active_model),
                    "noise_profile_id": self.noise_profile_id,
                    "processing_version": self.processing_version,
                    "model_errors": dict(self.model_errors),
                    "draft_storage": {"path": str(self.draft_path), "persisted": self.draft_persisted,
                                      "max_templates": 32, "max_bytes": 65536,
                                      "last_error": self.draft_storage_error},
                    "diagnostic_log": {"path": str(self.calibration_log_path),
                                       "max_bytes": self.calibration_log_max_bytes,
                                       "backup_count": self.calibration_log_backups,
                                       "last_error": self.calibration_log_error},
                    "collecting": self.collecting is not None,
                    "status": "collecting" if self.collecting else (self.last_capture or {}).get("status", "idle"),
                    "active_model": copy.deepcopy(self.active_model),
                    "templates": copy.deepcopy((self.active_model or {}).get("templates", [])),
                    "draft_templates": drafts, "last_capture": copy.deepcopy(self.last_capture),
                    "last_error": self.calibration_error, "can_commit": can_commit, **current}

    def snapshot(self):
        now = self.clock()
        capture = self.capture.snapshot()
        with self.lock:
            if not capture.get("online"):
                self._capture_reset_pending = True
                self.latest.update(valid=False, reason="capture_unavailable", label=None,
                                   azimuth_deg=None, elevation_deg=None, candidate_accepted=False,
                                   candidate_label=None, dsp_processed=False)
            result = copy.deepcopy(self.latest)
            observation_age = None if self.latest_mono is None else max(0, now - self.latest_mono)
            valid_age = None if self.last_valid_mono is None else max(0, now - self.last_valid_mono)
            blocked = self._playback_reason()
            if blocked:
                result.update(valid=False, reason=blocked, candidate_accepted=False,
                              candidate_label=None, dsp_processed=False)
            elif not capture.get("online"):
                result.update(valid=False, reason="capture_unavailable", candidate_accepted=False,
                              candidate_label=None, dsp_processed=False)
            elif observation_age is None or observation_age > self.stale_seconds:
                result.update(valid=False, reason="stale" if observation_age is not None else "no_data",
                              candidate_accepted=False, candidate_label=None, dsp_processed=False)
            elif not self._calibrated():
                result.update(valid=False, reason="noise_profile_unavailable" if self.profile_error else "uncalibrated")
                if self.profile_error:
                    result.update(candidate_accepted=False, candidate_label=None, dsp_processed=False)
            if result.get("valid") is not True:
                result.update(azimuth_deg=None, elevation_deg=None, label=None)
            result.update(online=bool(capture.get("online")), pid=os.getpid(),
                          runtime_policy={
                              "temporal_policy": getattr(self.localizer, "temporal_policy", "unavailable" if self.profile_error else "legacy_consecutive_v1"),
                              "temporal_confirmation_frames": getattr(self.localizer, "temporal_confirmation_frames",
                                  self.config.get("algorithm", {}).get("temporal_confirmation_frames", self.config.get("algorithm", {}).get("min_stable_frames", 3))),
                              "recent_observation_max_age_ms": self.recent.max_age_ms,
                              "stale_after_ms": self.stale_seconds * 1000},
                          status="degraded" if self.profile_error or self.model_errors or self.processing_error or not capture.get("online") else "ok",
                          configuration_error=self.profile_error,
                          calibrated=self._calibrated(),
                          age_ms=round(valid_age * 1000, 1) if valid_age is not None else None,
                          observation_age_ms=round(observation_age * 1000, 1) if observation_age is not None else None,
                          last_valid=copy.deepcopy(self.last_valid), capture=capture,
                          calibration=self.calibration_status(), metrics=dict(self.metrics),
                          queue_depth=self.frames.qsize(), last_error=self.processing_error or capture.get("last_error"),
                          playback={"known": self.playback_known, "active": self.playback_active,
                                    "reason": blocked, "last_error": self.playback_error})
            result.setdefault("frame", "mic_array")
            result["recent_observation"] = self.recent.snapshot(capture_online=bool(capture.get("online")),
                calibrated=self._calibrated() and not self.profile_error and not self.model_errors, profile_id=self.noise_profile_id,
                processing_version=self.processing_version)
            if self.vendor_doa:
                vendor = self.vendor_doa_status
                paused = blocked or vendor.get("error")
                if not capture.get("online") or self._capture_reset_pending:
                    paused = "capture_unavailable"
                result["vendor_doa"] = {**vendor, "recent_observation": vendor_recent_observation(vendor, paused)}
            if self.profile_error or self.model_errors:
                result["recent_observation"]["reason"] = "profile_error" if self.profile_error else "model_error"
            span = float(result.get("analysis_window_ms", self.config.get("capture", {}).get("chunk_frames", 1024) / 16))
            result.update(observation_reference="window_end", analysis_window_ms=span,
                          window_end_age_ms=result["observation_age_ms"],
                          window_centre_age_ms=round(observation_age * 1000 + span / 2, 1) if observation_age is not None else None,
                          window_start_age_ms=round(observation_age * 1000 + span, 1) if observation_age is not None else None)
            return result
