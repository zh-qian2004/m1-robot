"""Observed person binding over a bounded, non-PCM history.

Polling is read-only. A recent sound direction and an isolated track ID never
stand in for the captured command's sound/visual association. Calibration is
supplied explicitly; this module does not enable detectors or move hardware.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
import threading
import time
from collections import deque

from head_search import closest_to_image_center
from person_fusion import PersonFusion, _bearing_center, _bearing_interval, FusionUnavailable


SCHEMA = "m1-approach-perception-profile/v1"
CALL_EVENT_SCHEMA = "m1-call-event/v1"
CALL_DIRECTION_SCHEMA = "m1-call-direction/v1"
VISUAL_CENTER_TOLERANCE_DEG = 8.0
VISUAL_CENTER_RETRY_TOLERANCE_DEG = 12.0


def call_event_id(utterance):
    """Return a stable audit id for one captured voice turn.

    Only trusted capture identity fields participate.  Wall-clock receipt time
    is deliberately excluded so replaying the same turn produces the same id.
    Invalid/unbound input has no id instead of sharing a synthetic global id.
    """
    if not isinstance(utterance, dict) or not utterance.get("session_id") or not utterance.get("turn_id"):
        return None
    identity = {
        "session_id": str(utterance["session_id"]),
        "turn_id": str(utterance["turn_id"]),
    }
    for key in ("audio_instance_id", "speaker_turn_id"):
        value = utterance.get(key)
        if value is not None:
            identity[key] = str(value)
    for key in ("audio_start_sequence", "audio_end_sequence"):
        value = utterance.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            identity[key] = value
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return "call-" + digest[:24]


def bind_vision_capture_header(vision, sensors):
    """Preserve only an already-proven vendor-to-camera sequence binding.

    The detector's ``frame_seq`` is an ImgSubscription-local callback counter,
    while the camera Header ``seq`` is the shared-memory notify sequence.  A
    numeric equality between them is accidental and must never create capture
    time.  ``vision_service`` can prove sparse exact pairs from the vendor
    ImgSub log; this Dashboard layer only validates and preserves those pairs.
    """
    result = copy.deepcopy(vision)
    frame = _frame(result)
    binding = frame.get("source_capture_binding")
    mapping = binding.get("camera_sequence_mapping") if isinstance(binding, dict) else None
    valid = (isinstance(binding, dict)
             and binding.get("verified_exact_sequence_match") is True
             and binding.get("geometry_mapping_inferred") is False
             and isinstance(mapping, dict)
             and mapping.get("kind") == "vendor_img_sub_log_exact_anchor"
             and _finite(frame.get("source_capture_mono"))
             and frame.get("source_timestamp_kind") ==
                 "vendor_img_sub_log_anchor_camera_header_ros_clock")
    if not valid:
        frame["source_capture_mono"] = None
        frame["source_timestamp_kind"] = "receipt_only_capture_time_unavailable"
        frame["source_time_uncertainty_ms"] = None
        frame["source_capture_binding"] = None
    return result


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _verified(value):
    return isinstance(value, dict) and value.get("verified") is True and bool(value.get("evidence_id"))


def _verified_audio_timing(value, source_key):
    return (_verified(value) and value.get("upstream_latency_verified") is True
            and isinstance(value.get(source_key), str) and bool(value[source_key])
            and _finite(value.get("bias_ms")) and _finite(value.get("time_uncertainty_ms"))
            and value["time_uncertainty_ms"] >= 0)


def _frame(vision):
    return vision.get("result", vision) if isinstance(vision, dict) else {}


def _people(vision):
    return [track for track in _frame(vision).get("tracks", []) if track.get("label") == "person"
            and track.get("track_state") == "confirmed" and track.get("missed_frames") == 0]


def _matching_people(people, identity):
    return [person for person in people if person.get("track_id") == identity["track_id"]
            and person.get("tracking_epoch") == identity["tracking_epoch"]]


def _select(value, keys):
    return {key: copy.deepcopy(value[key]) for key in keys if key in value}


def _invert(matrix):
    result = [[matrix[col][row] for col in range(3)]+[0.] for row in range(3)]
    for row in range(3):
        result[row][3] = -sum(result[row][col]*matrix[col][3] for col in range(3))
    return result+[[0., 0., 0., 1.]]


def _tf_matrix(value):
    if not isinstance(value, dict) or value.get("available") is not True or value.get("exact_requested_time") is not True:
        raise ValueError("runtime_transform_unavailable_at_capture")
    t, q = value.get("translation"), value.get("rotation")
    if (not isinstance(t, (list, tuple)) or len(t) != 3 or not isinstance(q, (list, tuple)) or len(q) != 4
            or not all(_finite(v) for v in list(t)+list(q)) or abs(sum(v*v for v in q)-1) > .001):
        raise ValueError("invalid_runtime_transform")
    x,y,z,w = q
    return [[1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w), t[0]],
            [2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w), t[1]],
            [2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y), t[2]], [0.,0.,0.,1.]]


class ApproachPerception:
    def __init__(self, vision_client, sound_client, ros_transport, native_target_provider,
                 profile_path=None, config=None, *, motion_target_provider=None, clock=time.monotonic):
        self.vision, self.sound, self.ros = vision_client, sound_client, ros_transport
        self.native_target_provider = native_target_provider
        self.motion_target_provider = motion_target_provider or native_target_provider
        self.config, self.clock = dict(config or {}), clock
        self.interval = max(.05, min(.5, float(self.config.get("poll_seconds", .1))))
        self.history_seconds = max(2., min(30., float(self.config.get("history_seconds", 30.))))
        self.max_utterance_seconds = float(self.config.get("max_utterance_seconds", 15.))
        self.min_sound_observations = max(2, int(self.config.get("min_sound_observations", 2)))
        self.lock = threading.RLock()
        self.poll_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.closed = False
        self.history = deque(maxlen=math.ceil(self.history_seconds/self.interval)+10)
        self.profile_path = str(profile_path) if profile_path else None
        self.profile, self.profile_error, self.profile_fingerprint = {}, None, None
        self.last_poll_mono, self.poll_errors = None, {}
        self.last_result = self._unavailable("not_started")
        try:
            if profile_path:
                profile = json.loads(Path(profile_path).read_text(encoding="utf-8"),
                                     parse_constant=lambda value: (_ for _ in ()).throw(ValueError("nonfinite profile")))
            else:
                profile = self.config.get("profile", {})
            if not isinstance(profile, dict):
                raise ValueError("profile must be an object")
            self.profile = copy.deepcopy(profile)
            self.profile_fingerprint = hashlib.sha256(json.dumps(profile, sort_keys=True, allow_nan=False,
                separators=(",", ":")).encode()).hexdigest()
        except (OSError, ValueError, TypeError) as error:
            self.profile_error = str(error)
        fusion_config = dict(self.profile.get("fusion_config") or {})
        if "range_association_profile" in self.profile:
            fusion_config["range_association_profile"] = self.profile["range_association_profile"]
        self.fusion = PersonFusion(fusion_config)

    @staticmethod
    def _unavailable(reason, **extra):
        return {"available": False, "reason": reason, "blocking_reasons": [reason], "target": None,
                "target_lock_verified": False, "native_target_lock_verified": False,
                "native_target_evidence": None, "identity_verified": False, **extra}

    def vendor_target(self, *, since_mono):
        """Read the factory target directly for FullPlan motion supervision."""
        if self.closed:
            return self._unavailable("perception_closed")
        value = self.motion_target_provider()
        distance, age_ms = value.get("distance_m"), value.get("age_ms")
        if value.get("valid") is not True or not _finite(distance) or distance <= 0:
            return self._unavailable("native_target_unavailable")
        now = self.clock()
        if (not _finite(age_ms) or not 0 <= age_ms <= self.config.get("target_max_age_ms", 700)
                or now - age_ms / 1000 < since_mono):
            return self._unavailable("native_target_time_mismatch")
        return {"available": True, "target": {
            "source": "/audio_track/polar_target", "range_scope": "vendor_fullplan_polar_target",
            "distance_m": distance, "age_ms": age_ms, "identity_verified": False,
            "azimuth_deg": value.get("azimuth_deg"), "received_mono": value.get("received_mono"),
        }}

    def fixed_goal_bearing(self, target, head):
        """Project a stationary factory target using the existing polar contract."""
        mapping = self.config.get("development_native_target") or {}
        raw_angle, received = target.get("azimuth_deg"), target.get("received_mono")
        skew = mapping.get("max_time_skew_ms")
        if (mapping.get("enabled") is not True or not mapping.get("evidence_id")
                or mapping.get("angle_unit") not in ("degrees", "radians")
                or mapping.get("angle_sign") not in (-1, 1) or not _finite(mapping.get("angle_offset_deg"))
                or not _finite(raw_angle) or not _finite(received) or not _finite(skew) or skew <= 0):
            raise ValueError("fixed_goal_polar_mapping_unavailable")
        return self._native_base_bearing(raw_angle, mapping, {"sensors": {"head": head}}, received, skew / 1000, {})

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return self.status()
            self.stop_event.clear()
            self.closed = False
            self.thread = threading.Thread(target=self._loop, name="approach-perception-history", daemon=True)
            self.thread.start()
        return self.status()

    def close(self):
        self.closed = True
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=3.)
        with self.lock:
            self.history.clear()
            self.last_result = self._unavailable("perception_closed")
        return self.status()

    def _loop(self):
        while not self.stop_event.is_set():
            started = self.clock()
            self.poll_once()
            # The configured period includes upstream work. Adding a full
            # period after each HTTP read needlessly drops sensor observations.
            self.stop_event.wait(max(0., self.interval-(self.clock()-started)))

    def poll_once(self):
        """Read-only sample of upstream snapshots, also usable without a thread."""
        if self.closed:
            return False
        if not self.poll_lock.acquire(blocking=False):
            return False
        try:
            record = {"collected_mono": self.clock()}
            errors = {}
            calls = {"vision": self.vision.latest_tracks, "sound": self.sound.snapshot,
                     # Histories are only needed by the explicit calibration
                     # sample route.  Copying up to 600 camera headers at the
                     # 10 Hz perception rate can saturate the dashboard CPU
                     # and delay the current sensor data that fusion needs.
                     "sensors": lambda: self.ros.sensor_snapshot(include_histories=False,
                         include_geometry_history=True,
                         include_transforms=(self.profile.get("transforms") or {}).get("use_runtime_tf") is True),
                     "native": self.native_target_provider}
            raw_sensors = None
            for name, call in calls.items():
                try:
                    value = call()
                    if name == "vision" and isinstance(value, tuple):
                        status, value = value
                        if status != 200:
                            raise ValueError("vision HTTP "+str(status))
                    if not isinstance(value, dict):
                        raise ValueError("upstream snapshot must be an object")
                    if name == "sensors":
                        raw_sensors = value
                    record[name] = self._metadata_only(name, value)
                except Exception as error:
                    errors[name] = str(error)
                    record[name] = {}
            if raw_sensors is not None and record.get("vision"):
                record["vision"] = bind_vision_capture_header(record["vision"], raw_sensors)
            record["collected_mono"] = self.clock()
            record["errors"] = errors
            with self.lock:
                if self.closed:
                    return False
                self.history.append(record)
                cutoff = record["collected_mono"]-self.history_seconds
                while self.history and self.history[0]["collected_mono"] < cutoff:
                    self.history.popleft()
                self.last_poll_mono, self.poll_errors = record["collected_mono"], errors
            return not errors
        finally:
            self.poll_lock.release()

    def _metadata_only(self, name, value):
        """Keep known numeric/geometry contracts, never frames or PCM payloads."""
        if name == "vision":
            source = _frame(value)
            frame = _select(source, ("tracking_epoch", "source_frame_sequence", "source_width", "source_height",
                "source_capture_mono", "source_timestamp_kind", "source_time_uncertainty_ms",
                "source_timestamp", "received_monotonic", "received_at", "type", "source", "model"))
            frame["tracks"] = [_select(track, ("label", "track_id", "tracking_epoch", "track_state",
                "missed_frames", "confidence", "bbox_normalized", "bbox")) for track in source.get("tracks", [])
                if isinstance(track, dict)]
            return {**_select(value, ("available", "stale", "error")), "result":frame}
        if name == "sound":
            result = _select(value, ("valid", "calibrated", "azimuth_deg", "elevation_deg", "label", "frame", "source",
                "candidate_accepted", "candidate_label", "warmup", "dsp_processed", "reason", "quality_score",
                "analysis_window", "noise_profile_id", "processing_version", "pid", "observation_id"))
            result["calibration"] = _select(value.get("calibration") or {}, ("calibrated",))
            recent = value.get("recent_observation")
            if isinstance(recent, dict):
                result["recent_observation"] = _select(recent, ("available", "observation_state", "is_current",
                    "observation_id", "captured_mono", "label", "azimuth_deg", "elevation_deg", "frame", "source",
                    "age_ms", "max_age_ms", "reason", "quality_score", "analysis_window", "analysis_window_ms",
                    "noise_profile_id", "processing_version", "estimator_version", "sector_deg",
                    "sector_resolution_deg", "score_peak_width_deg", "angular_uncertainty_deg",
                    "uncertainty_calibrated", "uncertainty_kind", "fingerprint_margin"))
            return result
        if name == "sensors":
            scan_keys = ("frame_id", "ranges", "angle_min", "angle_increment",
                        "range_min", "range_max", "sequence", "captured_mono", "received_mono", "timestamp_valid",
                        "timestamp_source", "header_stamp_seconds", "source_capture_mono", "stamp_mono",
                        "timestamp_kind", "time_uncertainty_ms", "source_timestamp_kind", "source_time_uncertainty_ms")
            head_keys = ("yaw_deg", "pitch_deg", "sequence", "received_mono")
            return {"scan":_select(value.get("scan") or {}, scan_keys),
                    # Current plus two prior scans are sufficient for the
                    # temporal range check. Retaining eight full arrays in
                    # every 10 Hz record caused the perception worker itself
                    # to fall below sensor rate and made fresh evidence stale.
                    "scan_history":[_select(item, scan_keys) for item in (value.get("scan_history") or [])[-2:]
                        if isinstance(item, dict)],
                    "head_history":[_select(item, head_keys) for item in (value.get("head_history") or [])[-16:]
                        if isinstance(item, dict)],
                    "camera":_select(value.get("camera") or {}, ("frame_id", "width", "height", "k", "d", "K", "D", "distortion_model")),
                    "head":_select(value.get("head") or {}, head_keys),
                    "transforms":_select(value.get("transforms") or {}, ("base_from_camera", "base_from_scan"))}
        mapping = self.profile.get("native_target_mapping") or {}
        result = _select(value, ("valid", "age_ms", "source", "frame", "azimuth_deg", "distance_m", "reason"))
        result["raw"] = _select(value.get("raw") or {}, (mapping.get("angle_field", "angle"),
            mapping.get("distance_field", "distance"), "head_buffer", "has_face", "head_pose_valid"))
        return result

    def search_vision(self):
        """Latest cached detector metadata, preserving the producer timestamp."""
        with self.lock:
            return copy.deepcopy(self.history[-1].get("vision", {})) if self.history else {}

    def _profile_problems(self):
        profile = self.profile
        missing = []
        if self.profile_error:
            return ["perception_profile_invalid"]
        if not profile:
            return ["perception_profile_unavailable"]
        if profile.get("schema") != SCHEMA or not profile.get("profile_id"):
            missing.append("perception_profile_schema_unverified")
        camera, transforms = profile.get("camera") or {}, profile.get("transforms") or {}
        if camera.get("calibrated") is not True or not camera.get("calibration_id"):
            missing.append("camera_calibration_unavailable")
        if camera.get("distortion_model") not in ("none", "plumb_bob", "rational_polynomial"):
            missing.append("unsupported_camera_distortion")
        if camera.get("distortion_model") == "rational_polynomial":
            coefficients = camera.get("D", camera.get("d"))
            if not isinstance(coefficients, (list, tuple)) or len(coefficients) != 8 or not all(_finite(value) for value in coefficients):
                missing.append("invalid_camera_distortion")
        empirical = _verified(camera.get("horizontal_bearing_model"))
        if not _verified(camera.get("image_mapping")) and not empirical:
            missing.append("image_mapping_unverified")
        if transforms.get("verified") is not True or not transforms.get("calibration_id"):
            missing.append("extrinsics_unavailable")
        if not transforms.get("T_base_from_mic"):
            missing.append("microphone_transform_unavailable")
        if not _verified(transforms.get("head_reference")):
            missing.append("head_reference_unverified")
        if not _verified((profile.get("fusion_config") or {}).get("range_association_profile", profile.get("range_association_profile"))):
            missing.append("range_association_unverified")
        timing = profile.get("timing") or {}
        # These may be supplied by proven acquisition timestamps in a future
        # upstream version; the current detector only provides receipt times.
        if not _verified(timing.get("vision")) and not _verified(camera.get("timing_calibration")):
            missing.append("vision_capture_timing_unverified")
        if not _verified(timing.get("lidar")):
            missing.append("lidar_capture_timing_unverified")
        if not _verified_audio_timing(timing.get("sound"), "expected_timestamp_kind"):
            missing.append("sound_upstream_latency_unverified")
        if not _verified_audio_timing(timing.get("utterance"), "expected_timing_source"):
            missing.append("utterance_upstream_latency_unverified")
        native = profile.get("native_target_mapping") or {}
        if not _verified(native):
            missing.append("native_target_mapping_unverified")
        if not _verified(native.get("timing")):
            missing.append("native_target_capture_timing_unverified")
        return missing

    def status(self):
        with self.lock:
            count = len(self.history)
            last = self.last_poll_mono
            errors = dict(self.poll_errors)
            first = self.history[0]["collected_mono"] if count else None
        missing = self._profile_problems()
        age = None if last is None else max(0., self.clock()-last)*1000
        if age is None or age > max(700., self.interval*3000):
            missing.append("perception_history_unavailable" if age is None else "perception_poll_stale")
        if self.closed:
            missing.append("perception_closed")
        return {"running": bool(self.thread and self.thread.is_alive()), "ready": not missing, "closed": self.closed,
                "profile_id": self.profile.get("profile_id"), "profile_path": self.profile_path,
                "profile_error": self.profile_error, "blocking_reasons": missing,
                "deployable": self.profile.get("deployable") is True,
                "motion_allowed": self.profile.get("motion_allowed") is True,
                "motion_authorized": (self.profile.get("deployable") is True
                                      and self.profile.get("motion_allowed") is True),
                "missing_calibration": [reason for reason in missing if not reason.startswith("perception_poll")
                                        and reason != "perception_history_unavailable"],
                "history_records": count, "history_seconds": 0. if first is None else max(0., last-first),
                "last_poll_age_ms": age, "upstream_errors": errors, "retains_pcm": False,
                "native_target_preparation": "Observe vendor follow target without body movement; verify its units, axes and target association before Full starts."}

    def snapshot(self):
        with self.lock:
            result = copy.deepcopy(self.last_result)
        target = result.get("target")
        if isinstance(target, dict) and _finite(target.get("observation_mono")):
            target["age_ms"] = max(0., self.clock()-target["observation_mono"])*1000
            if target["age_ms"] > self.fusion.max_age*1000:
                result = self._unavailable("target_stale")
        result["status"] = self.status()
        return result

    def _remember(self, result):
        with self.lock:
            self.last_result = copy.deepcopy(result)
        return result

    def diagnostic_observations(self, recent_seconds=2., latest_only=False):
        """Export bounded production metadata without polling or changing state.

        Capture timestamps, missing values and stale flags are preserved.  The
        normal tracking path's old-snapshot fallback is excluded here so an
        expired cache cannot be mistaken for a new diagnostic observation.
        """
        if not _finite(recent_seconds) or not .5 <= recent_seconds <= 3.:
            raise ValueError("seconds must be finite and between 0.5 and 3")
        with self.lock:
            now = self.clock()
            # Records are immutable after append. Select references while
            # holding the lock, then copy the large bounded LaserScan payloads
            # outside it so diagnostics cannot stall the production poller.
            selected = [record for record in self.history
                        if now-recent_seconds <= record["collected_mono"] <= now][-100:]
            if latest_only and selected:
                selected = selected[-1:]
        records = []
        for record in selected:
            exported = {key: copy.deepcopy(record[key]) for key in (
                "collected_mono", "vision", "native", "errors") if key in record}
            if "sensors" in record:
                sensors = record.get("sensors") or {}
                if latest_only:
                    # A current scan plus two predecessors is sufficient for
                    # temporal consistency, while eight complete LaserScan
                    # arrays make this read-only endpoint expensive enough to
                    # invalidate the evidence it is exporting.  Keep a wider
                    # head window because those records are tiny and may close
                    # the scan uncertainty interval on the next request.
                    exported_sensors = {key: copy.deepcopy(value)
                        for key, value in sensors.items()
                        if key not in ("scan_history", "head_history")}
                    exported_sensors["scan_history"] = copy.deepcopy(
                        (sensors.get("scan_history") or [])[-2:])
                    exported_sensors["head_history"] = copy.deepcopy(
                        (sensors.get("head_history") or [])[-8:])
                    exported["sensors"] = exported_sensors
                else:
                    exported["sensors"] = copy.deepcopy(sensors)
            records.append(exported)
        return {"schema": "m1-perception-observations/v1", "server_mono": now,
                "profile_id": self.profile.get("profile_id"),
                "profile_fingerprint": self.profile_fingerprint,
                "latest_only": bool(latest_only),
                "records": records}

    def _records(self, recent_seconds=None, *, max_records=None):
        with self.lock:
            if recent_seconds is None:
                selected = list(self.history)
            else:
                cutoff = self.clock()-recent_seconds
                selected = []
                for record in reversed(self.history):
                    if record["collected_mono"] < cutoff:
                        break
                    selected.append(record)
                # Preserve one old final snapshot to report its actual stale
                # reason; never copy the full backlog on the tracking path.
                if not selected and self.history:
                    selected = [self.history[-1]]
                else:
                    selected.reverse()
            if max_records is not None:
                selected = selected[-max_records:]
            return copy.deepcopy(selected)

    def _sound_records(self):
        """Copy only the fields needed to bind an utterance to sound.

        Raw LiDAR ranges dominate the perception history size.  Direction
        binding never reads them, so copying the complete 30-second history
        here needlessly stalls the acquisition thread just before motion.
        """
        with self.lock:
            return [{"collected_mono": record["collected_mono"],
                     "sound": copy.deepcopy(record.get("sound") or {})}
                    for record in self.history]

    def _timing(self, name):
        return (self.profile.get("timing") or {}).get(name) or {}

    def _audio_timing_parameters(self, name, actual_source):
        timing = self._timing(name)
        source_key = "expected_timing_source" if name == "utterance" else "expected_timestamp_kind"
        if not _verified_audio_timing(timing, source_key):
            raise ValueError(name+"_upstream_latency_unverified")
        if actual_source != timing[source_key]:
            raise ValueError(name+"_timestamp_source_mismatch")
        return {"source":actual_source, "evidence_id":timing["evidence_id"],
                "bias_ms":float(timing["bias_ms"]), "time_uncertainty_ms":float(timing["time_uncertainty_ms"]),
                "upstream_latency_verified":True}

    def _sound_window(self, payload):
        window = payload.get("analysis_window") or {}
        start, end = window.get("start_mono"), window.get("end_mono")
        timing = self._audio_timing_parameters("sound", window.get("timestamp_kind"))
        if not (_finite(start) and _finite(end) and 0 < end-start <= 1.):
            raise ValueError("sound_analysis_window_invalid")
        return {"start_mono":start-timing["bias_ms"]/1000, "end_mono":end-timing["bias_ms"]/1000,
                "time_uncertainty_ms":timing["time_uncertainty_ms"], "timing":timing}

    def _normal_time(self, item, name, received_key="received_mono", development=False):
        result = copy.deepcopy(item)
        timing = self._timing(name)
        policy = self.config.get("development_perception") or {}
        received = result.get(received_key)
        stamp = next((result.get(key) for key in ("source_capture_mono", "captured_mono", "stamp_mono")
                      if _finite(result.get(key))), None)
        # The development profile must compare one clock estimator with the
        # same estimator.  Vision has only detector receipt time on most
        # frames, while the LiDAR header-to-receipt latency is explicitly
        # unverified.  Mixing those two values creates a stable ~300 ms false
        # skew.  Until both capture latencies are calibrated, use the common
        # robot monotonic receipt clock for both in the bounded single-person
        # development scope.  Strict/product calls never enter this branch.
        use_development_receipt = (development and not _verified(timing)
            and policy.get("allow_receipt_timing") is True
            and _finite(policy.get("time_uncertainty_ms")) and _finite(received))
        if use_development_receipt:
            uncertainty = float(policy["time_uncertainty_ms"])
            stamp = received
            kind = "local_receipt_single_person_development"
        elif _finite(stamp):
            uncertainty = result.get("source_time_uncertainty_ms", result.get("time_uncertainty_ms"))
            kind = result.get("source_timestamp_kind", result.get("timestamp_kind", result.get("timestamp_source")))
            if timing.get("expected_timestamp_kind") is not None and kind != timing["expected_timestamp_kind"]:
                raise ValueError(name+"_timestamp_source_mismatch")
            if not _finite(uncertainty):
                if not _verified(timing) or not _finite(timing.get("time_uncertainty_ms")):
                    policy = self.config.get("development_perception") or {}
                    bound = policy.get("time_uncertainty_ms")
                    if not development or policy.get("allow_receipt_timing") is not True or not _finite(bound):
                        raise ValueError(name+"_capture_uncertainty_unverified")
                    uncertainty = float(bound)
                else:
                    uncertainty = timing["time_uncertainty_ms"]
            bias = timing.get("bias_ms", 0.) if _verified(timing) else 0.
            if (not _finite(bias) or not isinstance(kind, str)
                    or (("receipt" in kind or "unavailable" in kind) and not development)):
                raise ValueError(name+"_capture_time_unavailable")
            stamp -= bias/1000
        else:
            if (_verified(timing) and _finite(timing.get("latency_bound_ms"))
                    and 0 <= timing["latency_bound_ms"] <= self.fusion.max_skew*2000 and _finite(received)):
                uncertainty = timing["latency_bound_ms"]/2
                stamp = received-uncertainty/1000
                kind = "independently_bounded_receipt_interval"
            else:
                bound = policy.get("time_uncertainty_ms")
                if (not development or policy.get("allow_receipt_timing") is not True
                        or not _finite(bound) or not 0 <= bound <= self.fusion.max_skew*1000
                        or not _finite(received)):
                    raise ValueError(name+"_capture_time_unavailable")
                uncertainty = float(bound)
                stamp = received
                kind = "local_receipt_single_person_development"
        if not _finite(uncertainty) or uncertainty < 0:
            raise ValueError(name+"_capture_uncertainty_unverified")
        result.update(source_capture_mono=stamp, source_time_uncertainty_ms=uncertainty,
                      source_timestamp_kind=kind, stamp_mono=stamp, time_uncertainty_ms=uncertainty, timestamp_kind=kind)
        return result

    def _inputs(self, record, records, development=False):
        vision = copy.deepcopy(record.get("vision") or {})
        frame = self._normal_time(_frame(vision), "vision", "received_monotonic", development=development)
        if "result" in vision:
            vision["result"] = frame
        else:
            vision = frame
        sensors = record.get("sensors") or {}
        # HTTP snapshots are collected sequentially.  A detector result and a
        # LiDAR scan from the same poll record therefore need not represent
        # the same instant.  Pair by their capture timestamps across the
        # recent history instead of treating request co-location as temporal
        # synchronization.
        scans, seen = [], set()
        for previous in self._sensor_samples(reversed(records), "scan"):
            key = previous.get("sequence", previous.get("captured_mono"))
            if key in seen:
                continue
            seen.add(key)
            try:
                source_capture = next((previous.get(key) for key in
                    ("source_capture_mono", "captured_mono", "stamp_mono")
                    if _finite(previous.get(key))), None)
                previous = self._normal_time(previous, "lidar", development=development)
                # A LiDAR source timestamp can precede its ROS receipt by a
                # few hundred milliseconds.  The matching scan for a vision
                # frame may therefore first appear in a later poll record.
                # Use that later record only when its *capture* still belongs
                # to the vision record's already elapsed time; never borrow a
                # scan captured in the future.
                # In development mode stamp_mono is deliberately the receipt
                # estimator.  A later receipt is allowed only when the raw
                # source timestamp proves that acquisition had already
                # happened by the target record.
                captured_in_time = (_finite(source_capture)
                    and source_capture <= record["collected_mono"]+.001)
                if previous["stamp_mono"] <= record["collected_mono"]+.001 or (
                        development and captured_in_time):
                    scans.append(previous)
            except ValueError:
                pass
        if scans:
            vision_stamp = frame["stamp_mono"]
            vision_uncertainty = frame["time_uncertainty_ms"] / 1000
            synchronized = [item for item in scans
                if abs(item["stamp_mono"]-vision_stamp)
                   + item["time_uncertainty_ms"]/1000 + vision_uncertainty
                   <= self.fusion.max_skew]
            # The newest synchronized scan gives the previous synchronized
            # sample the largest useful temporal baseline.  If none exists,
            # preserve the newest observed scan so fusion reports the precise
            # sensor_time_mismatch reason.
            scan = max(synchronized or scans, key=lambda item: item["stamp_mono"])
        else:
            scan = self._normal_time(sensors.get("scan") or {}, "lidar", development=development)
        history = sorted((item for item in scans if item["stamp_mono"] < scan["stamp_mono"]),
                         key=lambda item: item["stamp_mono"], reverse=True)[:8]
        scan["history"] = history
        camera = copy.deepcopy(self.profile.get("camera") or {})
        observed = sensors.get("camera") or {}
        policy = (self.profile.get("fusion_config") or {}).get("range_association_profile",
            self.profile.get("range_association_profile") or {})
        if policy.get("mode") != "empirical_horizontal_bearing_lidar_2d":
            for expected, actual in (("K", "k"), ("D", "d"), ("width", "width"), ("height", "height"),
                                     ("frame_id", "frame_id"), ("distortion_model", "distortion_model")):
                known = camera.get(expected, camera.get(actual))
                current = observed.get(actual, observed.get(expected))
                if known is None or current is None or known != current:
                    raise ValueError("runtime_camera_calibration_mismatch")
        transforms = copy.deepcopy(self.profile.get("transforms") or {})
        pitch_tolerance = (self.config.get("development_perception") or {}).get("head_pitch_tolerance_deg")
        observation_age = (self.config.get("development_perception") or {}).get(
            "max_observation_age_seconds")
        range_history_age = (self.config.get("development_perception") or {}).get(
            "range_history_max_age_seconds")
        if development and pitch_tolerance is not None:
            if not _finite(pitch_tolerance) or not .5 <= pitch_tolerance <= 2:
                raise ValueError("invalid_development_head_pitch_tolerance")
            # Small actuator repeatability allowance in the lab profile only;
            # the calibrated reference angle and strict profile stay unchanged.
            transforms["head_reference"]["pitch_tolerance_deg"] = pitch_tolerance
            transforms["development_head_pitch_tolerance_deg"] = pitch_tolerance
        if development and observation_age is not None:
            if (not _finite(observation_age) or
                    not self.fusion.max_age <= observation_age <= 1.0):
                raise ValueError("invalid_development_observation_age")
            transforms["development_observation_max_age_seconds"] = float(observation_age)
        if development and range_history_age is not None:
            if (not _finite(range_history_age) or
                    not self.fusion.max_age <= range_history_age <= 1.0):
                raise ValueError("invalid_development_range_history_max_age")
            transforms["development_range_history_max_age_seconds"] = float(range_history_age)
        if transforms.get("use_runtime_tf") is True:
            tf = sensors.get("transforms") or {}
            camera_tf, scan_tf = tf.get("base_from_camera") or {}, tf.get("base_from_scan") or {}
            for item, source in ((camera_tf, camera["frame_id"]), (scan_tf, scan["frame_id"])):
                if item.get("source_frame") != source or item.get("target_frame") != transforms.get("base_frame"):
                    raise ValueError("runtime_transform_frame_mismatch")
            transforms["T_camera_from_base"] = _invert(_tf_matrix(camera_tf))
            transforms["T_base_from_lidar"] = _tf_matrix(scan_tf)
        return vision, scan, camera, transforms

    @staticmethod
    def _sensor_samples(records, kind):
        """Use original ROS callbacks between HTTP polls, without interpolation."""
        for observation in records:
            sensors = observation.get("sensors") or {}
            yield sensors.get(kind) or {}
            for sample in sensors.get(kind+"_history") or []:
                if isinstance(sample, dict):
                    yield sample

    def _native_base_bearing(self, raw_angle, mapping, record, received, max_skew, evidence):
        angle = ((math.degrees(raw_angle) if mapping["angle_unit"] == "radians" else raw_angle)
                 * mapping["angle_sign"] + mapping["angle_offset_deg"])
        reference = mapping.get("angle_reference", "base")
        evidence.update(raw_angle=raw_angle, angle_reference=reference)
        if reference == "head":
            zero = mapping.get("head_yaw_zero_deg")
            if not _finite(zero):
                raise ValueError("native_target_mapping_invalid")
            # FullPlan uses the last hardware yaw received when it handles
            # the polar message. The vision frame can have a different yaw.
            head = max((sample for sample in self._sensor_samples((record,), "head")
                        if _finite(sample.get("yaw_deg")) and _finite(sample.get("received_mono"))
                        and received-max_skew <= sample["received_mono"] <= received+.001),
                       key=lambda sample: sample["received_mono"], default=None)
            if head is None:
                raise ValueError("head_yaw_frame_unavailable")
            yaw = head["yaw_deg"]-zero
            angle += yaw
            evidence.update(head_yaw_deg=yaw, head_feedback_mono=head["received_mono"])
        elif reference != "base":
            raise ValueError("native_target_mapping_invalid")
        return (angle+180)%360-180

    def _sound_observation(self, payload, utterance_id, corrected_window=None):
        if (payload.get("valid") is not True or payload.get("calibrated", (payload.get("calibration") or {}).get("calibrated")) is not True
                or payload.get("warmup") is True or payload.get("dsp_processed") is False
                or not _finite(payload.get("azimuth_deg"))):
            return None
        try:
            window = corrected_window or self._sound_window(payload)
        except ValueError:
            return None
        start, end = window["start_mono"], window["end_mono"]
        result = copy.deepcopy(payload)
        result.update(utterance_id=utterance_id, calibrated=True, stamp_mono=(start+end)/2,
            timestamp_kind="bounded_robot_monotonic_analysis_window",
            time_uncertainty_ms=(end-start)*500+window["time_uncertainty_ms"],
            analysis_start_mono=start, analysis_end_mono=end, clock_uncertainty_ms=window["time_uncertainty_ms"],
            timing_evidence=window["timing"])
        return result

    def _recent_sound_payload(self, parent):
        """Return a measured recent observation with its original capture window.

        A recent observation is historical evidence, never a fresh poll.  It is
        only usable when the worker supplied the original monotonic analysis
        window and model identity; age alone is not precise enough to bind a
        command utterance.
        """
        recent = parent.get("recent_observation")
        if not isinstance(recent, dict) or recent.get("available") is not True:
            return None
        if recent.get("observation_state") not in (None, "recent") or recent.get("is_current") is True:
            return None
        age, limit = recent.get("age_ms"), recent.get("max_age_ms", 3000)
        if not (_finite(age) and age >= 0 and _finite(limit) and 0 < limit and age <= limit):
            return None
        window = recent.get("analysis_window")
        if not isinstance(window, dict):
            return None
        if any(key in parent and key in recent and parent[key] != recent[key]
               for key in ("noise_profile_id", "processing_version")):
            return None
        payload = copy.deepcopy(recent)
        payload.update(valid=True, calibrated=True, warmup=False, dsp_processed=True,
                       candidate_accepted=True, candidate_label=recent.get("label"),
                       calibration={"calibrated": True}, observation_state="recent")
        payload.setdefault("noise_profile_id", parent.get("noise_profile_id"))
        payload.setdefault("processing_version", parent.get("processing_version"))
        payload.setdefault("pid", parent.get("pid"))
        return payload

    def visual_aim(self, evidence):
        """Compute a yaw-only aim from one exact cached person observation."""
        result = {"available": False, "reason": None, "track_id": None,
                  "tracking_epoch": None, "bearing_deg": None, "target_yaw_deg": None,
                  "unclamped_yaw_deg": None, "clamped": False, "within_tolerance": False,
                  "tolerance_deg": VISUAL_CENTER_TOLERANCE_DEG,
                  "retry_tolerance_deg": VISUAL_CENTER_RETRY_TOLERANCE_DEG,
                  "profile_id": self.profile.get("profile_id"),
                  "profile_fingerprint": self.profile_fingerprint}
        def fail(reason):
            return {**result, "reason": reason}
        if self.closed:
            return fail("perception_closed")
        if not isinstance(evidence, dict):
            return fail("visual_aim_evidence_invalid")
        result.update(track_id=evidence.get("track_id"), tracking_epoch=evidence.get("tracking_epoch"))
        now = self.clock()
        received, settled = evidence.get("received_monotonic"), evidence.get("head_settled_mono")
        captured = evidence.get("source_capture_mono")
        yaw, pitch = evidence.get("head_yaw_deg"), evidence.get("head_pitch_deg")
        if (evidence.get("track_id") is None or not evidence.get("tracking_epoch")
                or evidence.get("source_frame_sequence") is None
                or not all(_finite(value) for value in (received, settled, yaw, pitch))
                or not 0 <= settled < received <= now+.001 or now-received > .8
                or captured is not None and (not _finite(captured) or not settled < captured <= received+.001)):
            return fail("visual_aim_evidence_invalid")
        with self.lock:
            # Copy only metadata needed for this operation, not LiDAR histories.
            latest = self.history[-1] if self.history else {}
            latest_vision = copy.deepcopy(latest.get("vision") or {})
            latest_head = copy.deepcopy((latest.get("sensors") or {}).get("head") or {})
            matched = None
            for row in reversed(self.history):
                frame = _frame(row.get("vision") or {})
                if (frame.get("source_frame_sequence") == evidence["source_frame_sequence"]
                        and frame.get("received_monotonic") == received
                        and frame.get("source_capture_mono") == captured
                        and frame.get("tracking_epoch") == evidence["tracking_epoch"]):
                    matched = (copy.deepcopy(row.get("vision") or {}),
                               copy.deepcopy((row.get("sensors") or {}).get("head") or {}))
                    break
        if matched is None:
            return fail("visual_aim_frame_unavailable")
        vision, head = matched
        people, latest_people = _people(vision), _people(latest_vision)
        if evidence.get("person_selection") == "image_center":
            people = _matching_people(people, evidence)
            latest_people = _matching_people(latest_people, evidence)
        for candidate_vision, candidates in ((vision, people), (latest_vision, latest_people)):
            if (candidate_vision.get("available") is not True or candidate_vision.get("stale") is True
                    or len(candidates) != 1 or candidates[0].get("track_id") != evidence["track_id"]
                    or candidates[0].get("tracking_epoch") != evidence["tracking_epoch"]
                    or _frame(candidate_vision).get("tracking_epoch") != evidence["tracking_epoch"]):
                return fail("visual_aim_target_changed")
        for pose, anchor in ((head, received), (latest_head, now)):
            stamp = pose.get("received_mono")
            if (not all(_finite(pose.get(key)) for key in ("received_mono", "yaw_deg", "pitch_deg"))
                    or stamp > now+.001 or abs(anchor-stamp) > .5
                    or abs(pose["yaw_deg"]-yaw) > 1 or abs(pose["pitch_deg"]-pitch) > 1):
                return fail("visual_aim_head_pose_mismatch")
        transforms = self.profile.get("transforms") or {}
        compensation = transforms.get("head_yaw_compensation") or {}
        sign = compensation.get("yaw_sign")
        if (compensation.get("enabled") is not True
                or compensation.get("scope") != "single_person_development"
                or not _finite(sign) or sign not in (-1, 1)):
            return fail("head_yaw_compensation_unverified")
        try:
            bearing = _bearing_center(people[0], _frame(vision), self.profile.get("camera") or {})
        except (FusionUnavailable, ValueError, KeyError, TypeError) as error:
            return fail(str(error))
        unclamped = yaw + bearing/sign
        target = max(-38., min(38., unclamped))
        native_tolerance = (self.profile.get("native_target_mapping") or {}).get("bearing_tolerance_deg")
        direction_tolerance = (float(native_tolerance) if _finite(native_tolerance)
                               and 5 <= native_tolerance <= 15 else 5.)
        return {**result, "available": True, "bearing_deg": bearing,
                "target_yaw_deg": target, "unclamped_yaw_deg": unclamped,
                "clamped": target != unclamped,
                "within_tolerance": abs(bearing) <= VISUAL_CENTER_TOLERANCE_DEG,
                "direction_consistency_tolerance_deg": direction_tolerance}

    def _vendor_head_direction(self, utterance, search, base):
        """Bind a local visual observation or HeadOnly result to this call.

        The result is passed out-of-band by the Dashboard controller, never
        accepted from the HTTP utterance payload.  It does not replace visual
        and LiDAR association; it supplies the front-hemisphere search
        direction, observed identity, and monotonic post-search anchor.
        """
        if not isinstance(search, dict) or not all(search.get(key) is True for key in (
                "completed", "person_observed", "stop_confirmed")):
            return None
        source = search.get("evidence_source") or "vendor_headonly"
        sweep = source == "bounded_head_sweep"
        centered = source == "calibrated_visual_centering"
        direct_visual = source in ("current_view_visual", "vendor_concurrent_visual", "calibrated_visual_centering")
        visual = sweep or direct_visual
        if source not in ("vendor_headonly", "bounded_head_sweep", "current_view_visual", "vendor_concurrent_visual", "calibrated_visual_centering"):
            return None
        if not visual and search.get("feedback") != 5:
            return None
        started, completed = search.get("started_mono"), search.get("completed_mono")
        after = search.get("head_after") or {}
        yaw = after.get("yaw")
        now = self.clock()
        if (not _finite(started) or not _finite(completed) or not _finite(yaw)
                or not 0 <= started <= completed <= now+.001 or completed-started > 16):
            return None
        compensation = (self.profile.get("transforms") or {}).get("head_yaw_compensation") or {}
        sign = compensation.get("yaw_sign", 1)
        if sign not in (-1, 1):
            return None
        angle = float(yaw)*sign
        identity = None
        person_selection = None
        if visual:
            evidence = ((search.get("sweep") or {}).get("visual_evidence") if sweep
                        else search.get("visual_evidence")) or {}
            if not isinstance(evidence, dict):
                return None
            received, settled = evidence.get("received_monotonic"), evidence.get("head_settled_mono")
            if (not _finite(received) or not _finite(settled)
                    or not started <= settled <= received <= completed
                    or completed-received > .75
                    or evidence.get("track_id") is None or not evidence.get("tracking_epoch")
                    or not _finite(evidence.get("head_yaw_deg"))
                    or abs(evidence["head_yaw_deg"]-yaw) > 3):
                return None
            if direct_visual and evidence.get("person_selection") == "image_center":
                person_selection = "image_center"
            if direct_visual:
                captured = evidence.get("source_capture_mono")
                if (not _finite(after.get("pitch")) or not _finite(evidence.get("head_pitch_deg"))
                        or abs(evidence["head_pitch_deg"]-after["pitch"]) > 1
                        or abs(evidence["head_yaw_deg"]-yaw) > 1
                        or received <= settled
                        or captured is not None and (not _finite(captured) or not settled < captured <= received+.001)):
                    return None
            if centered:
                centering = search.get("visual_centering") or {}
                initial = centering.get("initial_evidence") or {}
                transition = centering.get("identity_transition")
                identity_changed = initial.get("track_id") != evidence.get("track_id")
                transition_valid = (isinstance(transition, dict)
                    and transition.get("confirmed") is True
                    and transition.get("basis") == "controlled_single_person_direction_consistency"
                    and transition.get("tracking_epoch") == evidence.get("tracking_epoch")
                    and transition.get("from_track_id") == initial.get("track_id")
                    and transition.get("to_track_id") == evidence.get("track_id")
                    and _finite(transition.get("direction_error_deg"))
                    and _finite(transition.get("tolerance_deg"))
                    and 0 <= transition["direction_error_deg"] <= transition["tolerance_deg"] <= 5)
                if (centering.get("confirmed") is not True
                        or not isinstance(centering.get("commanded"), bool)
                        or centering.get("profile_id") != self.profile.get("profile_id")
                        or centering.get("profile_fingerprint") != self.profile_fingerprint
                        or centering.get("final_evidence") != evidence
                        or initial.get("tracking_epoch") != evidence.get("tracking_epoch")
                        or identity_changed != transition_valid
                        or transition is not None and not transition_valid):
                    return None
            # Reuse the calibrated camera bearing, including the person offset
            # within the image. A visible person need not be on the head axis.
            with self.lock:
                frames = [(copy.deepcopy(item.get("vision", {})),
                           copy.deepcopy((item.get("sensors") or {}).get("head") or {}) if centered else None)
                          for item in self.history]
            matched = None
            for vision, historical_head in reversed(frames):
                frame = _frame(vision)
                people = _people(vision)
                if person_selection:
                    people = _matching_people(people, evidence)
                if (vision.get("available") is True and vision.get("stale") is not True
                        and frame.get("source_frame_sequence") == evidence.get("source_frame_sequence")
                        and frame.get("received_monotonic") == received
                        and frame.get("tracking_epoch") == evidence["tracking_epoch"]
                        and len(people) == 1 and people[0].get("track_id") == evidence["track_id"]):
                    if direct_visual and (
                            people[0].get("tracking_epoch") != evidence["tracking_epoch"]
                            or frame.get("source_capture_mono") != evidence.get("source_capture_mono")):
                        continue
                    # A completed search is a historical identity anchor. Its
                    # original frame/pose must be genuine, but preparation may
                    # take longer than the live aiming callback's .8s window.
                    # prelock_call separately checks fresh same-person fusion.
                    if centered and (not all(_finite(historical_head.get(key)) for key in
                            ("received_mono", "yaw_deg", "pitch_deg"))
                            or abs(historical_head["received_mono"]-received) > .5
                            or abs(historical_head["yaw_deg"]-evidence["head_yaw_deg"]) > 1
                            or abs(historical_head["pitch_deg"]-evidence["head_pitch_deg"]) > 1):
                        continue
                    matched = (frame, people[0])
                    break
            if matched is None:
                return None
            reference = (self.profile.get("transforms") or {}).get("head_reference") or {}
            if not _finite(reference.get("yaw_deg")):
                return None
            try:
                residual = _bearing_center(matched[1], matched[0], self.profile.get("camera", {}))
                if centered:
                    limited = centering.get("limited_by_head_range") is True
                    recorded = centering.get("final_bearing_deg")
                    tolerance = centering.get("tolerance_deg", 5.)
                    retry_tolerance = centering.get("retry_tolerance_deg", tolerance)
                    retry_band = centering.get("accepted_within_retry_band") is True
                    direction_error = centering.get("direction_consistency_error_deg")
                    direction_tolerance = centering.get("direction_consistency_tolerance_deg")
                    if (not all(_finite(value) for value in (recorded, tolerance, retry_tolerance))
                            or not 0 < tolerance <= 8
                            or not tolerance <= retry_tolerance <= 12
                            or abs(recorded-residual) > .001
                            or limited and (abs(residual) <= tolerance or not centering.get("clamped")
                                or not _finite(direction_error) or not _finite(direction_tolerance)
                                or not 0 <= direction_error <= direction_tolerance <= 15)
                            or retry_band and not tolerance < abs(residual) <= retry_tolerance
                            or not limited and not retry_band and abs(residual) > tolerance):
                        return None
                angle = _bearing_center(matched[1], matched[0], self.profile.get("camera", {}),
                    (yaw-reference["yaw_deg"])*sign)
            except (FusionUnavailable, ValueError, KeyError):
                return None
            identity = {"track_id": evidence["track_id"], "tracking_epoch": evidence["tracking_epoch"]}
        direction_source = (source if direct_visual else "bounded_head_sweep_visual" if sweep
                            else "vendor_head_person_observed")
        if abs(angle) > 90:
            return {**base, "reason": "caller_behind_not_supported",
                    "azimuth_deg": angle, "direction_source": direction_source}
        uid = str(utterance["session_id"])+":"+str(utterance["turn_id"])
        frame = (self.profile.get("transforms") or {}).get("mic_frame", "base_link")
        return {**base,
                "available": True, "reason": None, "azimuth_deg": angle,
                "sector": "left" if angle > 15 else "right" if angle < -15 else "front",
                "frame": frame, "utterance_id": uid, "sound_measurements": 0,
                "direction_source": direction_source,
                "search_target_identity": identity,
                **({"person_selection": person_selection} if person_selection else {}),
                "association_anchor_mono": float(completed),
                "timing_scope": ("local_visual_search_single_person_development" if direct_visual
                                 else "local_vendor_headonly_single_person_development"),
                "vendor_head_aim": {
                    "owner": "current_view_observation" if source == "current_view_visual" else
                             "calibrated_visual_centering" if centered else
                             "bounded_head_sweep" if sweep else "vendor_headonly_action",
                    "action": None if source == "current_view_visual" else
                              "/ControlHeadMotion_topic" if sweep or centered else "/start_to_control_head",
                    "expected_yaw_deg": angle,
                    "commanded_by_repository": (search["visual_centering"]["commanded"] if centered
                                                else source != "current_view_visual"),
                    "person_observed": True,
                    "feedback": search.get("feedback"),
                }}

    def resolve_sound_direction(self, utterance, *, vendor_head_search=None):
        """Bind a current caller-search result or a separately queried acoustic bearing."""
        event_id = call_event_id(utterance)
        base = {
            "schema": CALL_DIRECTION_SCHEMA,
            "call_event_id": event_id,
            "available": False,
            "reason": None,
            "movement_requested": False,
            "movement_started": False,
            "head_command_requested": False,
        }
        if self.closed:
            return {**base, "reason": "perception_closed"}
        if not isinstance(utterance, dict) or event_id is None:
            return {**base, "reason": "captured_utterance_required"}
        if utterance.get("selection_mode") == "current_view":
            # The trusted current command identifies this request. Person
            # identity and freshness come from the controller's own visual
            # observation, independently of speaker audio segmentation.
            if (not isinstance(vendor_head_search, dict) or vendor_head_search.get("evidence_source")
                    not in ("current_view_visual", "vendor_concurrent_visual", "calibrated_visual_centering",
                            "bounded_head_sweep")):
                return {**base, "reason": "current_view_person_unavailable"}
            direction = self._vendor_head_direction(utterance, vendor_head_search, base)
            return direction if direction is not None else {**base, "reason": "vendor_head_direction_unavailable"}
        start, end = utterance.get("start_captured_mono"), utterance.get("end_captured_mono")
        if (not _finite(start) or not _finite(end) or not 0 <= start < end <= self.clock()+.001
                or end-start > self.max_utterance_seconds or self.clock()-end > self.history_seconds
                or utterance.get("discontinuity") is not False):
            return {**base, "reason": "utterance_capture_interval_invalid"}
        if vendor_head_search is not None:
            # The local search inspects the current view first. Carry its
            # verified person identity and bearing into visual/LiDAR prelock.
            direction = self._vendor_head_direction(utterance, vendor_head_search, base)
            if direction is not None:
                return direction
            return {**base, "reason": "vendor_head_direction_unavailable"}
        records = self._sound_records()
        if not records:
            return {**base, "reason": "perception_history_unavailable"}
        development = self.config.get("development_direction_binding") or {}
        development_timing = development.get("allow_unverified_timing") is True
        try:
            utterance_timing = self._audio_timing_parameters("utterance", utterance.get("timing_source"))
        except ValueError as error:
            if not development_timing:
                return {**base, "reason": str(error)}
            uncertainty = development.get("time_uncertainty_ms", 80.0)
            if not _finite(uncertainty) or not 0 <= uncertainty <= 250:
                return {**base, "reason": "development_timing_policy_invalid"}
            utterance_timing = {
                "source": utterance.get("timing_source"), "evidence_id": None,
                "bias_ms": 0.0, "time_uncertainty_ms": float(uncertainty),
                "upstream_latency_verified": False,
                "scope": "single_person_development",
            }
        rechunk = utterance.get("audio_rechunk_uncertainty_ms", 0.0)
        if not _finite(rechunk) or rechunk < 0:
            return {**base, "reason": "utterance_rechunk_uncertainty_unavailable"}
        total_uncertainty = utterance_timing["time_uncertainty_ms"] + rechunk
        start -= utterance_timing["bias_ms"]/1000
        end -= utterance_timing["bias_ms"]/1000
        inner_start, inner_end = start+total_uncertainty/1000, end-total_uncertainty/1000
        if inner_start >= inner_end:
            return {**base, "reason": "utterance_timing_uncertainty_exceeds_interval"}
        uid = str(utterance["session_id"])+":"+str(utterance["turn_id"])
        observations, seen, conflicts, timing_failures = [], set(), set(), []
        for record in records:
            current = record.get("sound") or {}
            payloads = [current]
            recent = self._recent_sound_payload(current)
            if recent is not None:
                payloads.append(recent)
            for payload in payloads:
                try:
                    window = self._sound_window(payload)
                except ValueError as error:
                    raw = payload.get("analysis_window") or {}
                    a, b = raw.get("start_mono"), raw.get("end_mono")
                    if (not development_timing or not _finite(a) or not _finite(b)
                            or not 0 < b-a <= 1):
                        if payload.get("valid") is True:
                            timing_failures.append(str(error))
                        continue
                    window = {
                        "start_mono": a, "end_mono": b,
                        "time_uncertainty_ms": utterance_timing["time_uncertainty_ms"],
                        "timing": {"source": raw.get("timestamp_kind"),
                                   "evidence_id": None, "bias_ms": 0.0,
                                   "time_uncertainty_ms": utterance_timing["time_uncertainty_ms"],
                                   "upstream_latency_verified": False,
                                   "scope": "single_person_development"},
                    }
                a, b = window["start_mono"], window["end_mono"]
                sound_uncertainty = window["time_uncertainty_ms"]/1000
                if (b > record["collected_mono"]+.001
                        or a-sound_uncertainty < inner_start-1e-9
                        or b+sound_uncertainty > inner_end+1e-9):
                    continue
                if payload.get("candidate_accepted") is True and payload.get("candidate_label") is not None:
                    conflicts.add(payload["candidate_label"])
                value = self._sound_observation(payload, uid, corrected_window=window)
                if value is None:
                    continue
                key = payload.get("observation_id") or (
                    value["analysis_end_mono"], value.get("processing_version"),
                    value.get("noise_profile_id"), value.get("azimuth_deg"))
                if key in seen:
                    continue
                seen.add(key)
                observations.append(value)
        if len(observations) < self.min_sound_observations:
            return {**base,
                    "reason": timing_failures[-1] if timing_failures else "utterance_sound_measurements_insufficient",
                    "sound_measurements": len(observations)}
        labels = {item.get("label") for item in observations}
        versions = {(item.get("processing_version"), item.get("noise_profile_id")) for item in observations}
        pids = {item.get("pid") for item in observations if item.get("pid") is not None}
        angles = [float(item["azimuth_deg"]) for item in observations]
        if len(pids) > 1:
            return {**base, "reason": "sound_service_restarted"}
        if (len(labels) != 1 or len(versions) != 1 or conflicts-labels
                or any(abs((angle-angles[0]+180)%360-180) > 15 for angle in angles)):
            return {**base, "reason": "utterance_sound_direction_ambiguous"}
        sine = sum(math.sin(math.radians(value)) for value in angles)
        cosine = sum(math.cos(math.radians(value)) for value in angles)
        angle = math.degrees(math.atan2(sine, cosine))
        angle = (angle+180)%360-180
        if abs(angle) > 90:
            return {**base, "reason": "caller_behind_not_supported",
                    "azimuth_deg": angle, "sound_measurements": len(observations),
                    "frame": observations[0].get("frame")}
        return {**base,
                "available": True, "reason": None, "azimuth_deg": angle,
                "sector": "left" if angle > 15 else "right" if angle < -15 else "front",
                "frame": observations[0].get("frame"), "utterance_id": uid,
                "sound_measurements": len(observations),
                "analysis_interval_mono": [min(item["analysis_start_mono"] for item in observations),
                                           max(item["analysis_end_mono"] for item in observations)],
                "timing_scope": "single_person_development" if development_timing else "verified",
                "vendor_head_aim": {
                    "owner": None,
                    "action": None,
                    "expected_yaw_deg": max(-38.0, min(38.0, angle)),
                    "commanded_by_repository": False,
                }}

    def prelock_call(self, utterance, *, vendor_head_search=None):
        """Associate the caller with fresh visual, head-pose and LiDAR observations."""
        if (isinstance(utterance, dict) and utterance.get("selection_mode") == "current_view"
                and vendor_head_search is None):
            event_id = call_event_id(utterance)
            if self.closed or event_id is None:
                return self._remember(self._unavailable(
                    "perception_closed" if self.closed else "captured_utterance_required"))
            result = self._current_view_lock(direction={
                "call_event_id": event_id,
                "utterance_id": f'{utterance["session_id"]}:{utterance["turn_id"]}',
            })
            result.update(call_event_id=event_id,
                          status="locked" if result["available"] else "not_found")
            return self._remember(result)
        direction = self.resolve_sound_direction(utterance, vendor_head_search=vendor_head_search)
        result = {
            "schema": "m1-caller-prelock/v1",
            "call_event_id": direction.get("call_event_id"),
            "status": "not_found",
            "available": False,
            "movement_requested": False,
            "movement_started": False,
            "direction": direction,
            "target_lock_verified": False,
            "native_target_lock_verified": False,
            "motion_ready": False,
            "reason": direction.get("reason"),
            "association": None,
        }
        if not direction.get("available"):
            self._remember(self._unavailable(result["reason"] or "call_direction_unavailable"))
            return result
        recent_seconds = max(self.fusion.max_age+self.fusion.max_skew,
                             self.fusion.max_lock_age)+2*self.interval
        records = self._records(recent_seconds=recent_seconds)
        interval = direction.get("analysis_interval_mono") or []
        sound_end = direction.get("association_anchor_mono")
        if not _finite(sound_end):
            sound_end = interval[1] if len(interval) == 2 and _finite(interval[1]) else None
        if sound_end is None:
            result["reason"] = "bound_sound_interval_unavailable"
            self._remember(self._unavailable(result["reason"]))
            return result
        sound = {
            "valid": True, "calibrated": True,
            "utterance_id": direction["utterance_id"],
            "azimuth_deg": direction["azimuth_deg"], "frame": direction["frame"],
            "stamp_mono": (sum(interval)/2 if len(interval) == 2 else sound_end),
            "timestamp_kind": "bound_call_analysis_interval",
            "time_uncertainty_ms": (max(0., (interval[1]-interval[0])*500)
                                    if len(interval) == 2 else 0.),
            "association_mode": "post_vendor_head_aim",
        }
        failures = []
        probe_enabled = ((self.config.get("development_motion") or {}).get(
            "allow_fullplan_target_acquisition_probe") is True)
        # Newest successful synchronized observation wins.  Requiring the
        # record to postdate the sound window prevents pre-turn camera frames
        # from being relabelled as a post-aim lock.
        evaluation_time = self.clock()
        identity = direction.get("search_target_identity")
        selected_by_center = direction.get("person_selection") == "image_center"
        if identity and records:
            latest_vision = records[-1].get("vision", {})
            latest_people = _people(latest_vision)
            if selected_by_center:
                latest_people = _matching_people(latest_people, identity)
            if (len(latest_people) != 1 or latest_people[0].get("track_id") != identity["track_id"]
                    or _frame(latest_vision).get("tracking_epoch") != identity["tracking_epoch"]):
                transition = (None if selected_by_center else
                              self._stable_prelock_identity_transition(direction, records, sound_end))
                if transition is None:
                    result["reason"] = "head_search_target_changed"
                    self._remember(self._unavailable(result["reason"]))
                    return result
                identity = transition["to_identity"]
                direction["search_target_identity"] = copy.deepcopy(identity)
                direction["prelock_identity_transition"] = transition
        # A locally selected person needs a range from the current LiDAR scan.
        # The polar-only shortcut remains available for callers without that
        # visual receipt. With a receipt, use the visual/LiDAR probe or fusion.
        if records and records[-1].get("collected_mono", 0) > sound_end:
            if identity is None:
                association = self._fast_vendor_polar_lock(records[-1], direction=direction, now=evaluation_time)
                if association.get("available"):
                    result.update(
                        status="locked", available=True, reason=None, association=association,
                        target_lock_verified=True, native_target_lock_verified=True,
                        motion_ready=True, target=copy.deepcopy(association["target"]),
                        head_pose=None, lock_context=copy.deepcopy(association["lock_context"]),
                        native_target_evidence=copy.deepcopy(association["native_target_evidence"]))
                    self._remember(association)
                    return result
                failures.append(association.get("reason"))
            probe = self._fullplan_probe_lock(
                records[-1], direction=direction, identity=identity,
                now=evaluation_time)
            if probe.get("available"):
                if identity is not None:
                    newest = records[-1]
                    _, comparison = self._native_match(newest, probe["target"], newest.get("vision") or {},
                        self.profile.get("transforms") or {}, evaluation_time, development=True)
                    if comparison["reason"] == "native_target_geometric_mismatch":
                        result.update(reason=comparison["reason"], native_target_evidence=comparison)
                        self._remember(self._unavailable(result["reason"], native_target_evidence=comparison))
                        return result
                    probe["native_target_evidence"]["visual_lidar_comparison"] = comparison
                result.update(
                    status="locked", available=True, reason=None, association=probe,
                    target_lock_verified=True, native_target_lock_verified=False,
                    motion_ready=True, fullplan_probe_start=True,
                    target=copy.deepcopy(probe["target"]), head_pose=None,
                    lock_context=copy.deepcopy(probe["lock_context"]),
                    native_target_evidence=copy.deepcopy(probe["native_target_evidence"]))
                self._remember(probe)
                return result
            failures.append(probe.get("reason"))
            if probe_enabled:
                # A FullPlan acquisition probe may only use the newest
                # jointly observed visual/LiDAR record. If that record is not
                # usable, let the controller retry after the perception
                # poller publishes another one; never fall back to an older
                # target record merely because it still exists in history.
                result["reason"] = probe.get("reason") or next((reason for reason in failures if reason), None)
                result["blocking_reasons"] = sorted({reason for reason in failures if reason})
                self._remember(self._unavailable(
                    result["reason"] or "fresh_post_aim_observation_unavailable",
                    blocking_reasons=result["blocking_reasons"]))
                return result
        # The strict calibrated path may still close timing coverage with a
        # later poll record. The probe-enabled path returned above, so none of
        # these historical records can authorize a FullPlan acquisition probe.
        for record in reversed(records):
            if record.get("collected_mono", 0) <= sound_end:
                continue
            identity = direction.get("search_target_identity")
            if identity:
                people = _people(record.get("vision", {}))
                frame = _frame(record.get("vision", {}))
                matches = [person for person in people
                           if person.get("track_id") == identity["track_id"]
                           and person.get("tracking_epoch") == identity["tracking_epoch"]]
                if (len(matches) != 1
                        or frame.get("tracking_epoch") != identity["tracking_epoch"]):
                    failures.append("head_search_target_changed")
                    continue
            association = self._resolve_record(
                record, records, sound=sound, now=evaluation_time,
                development=True, association_mode="post_vendor_head_aim",
                selected_identity=identity if selected_by_center else None)
            if association.get("available"):
                probe_start = (association.get("native_target_lock_verified") is not True
                    and (association.get("native_target_evidence") or {}).get("reason") ==
                        "native_target_unavailable"
                    and (self.config.get("development_motion") or {}).get(
                        "allow_fullplan_target_acquisition_probe") is True)
                if probe_start:
                    association["fullplan_probe_start"] = True
                    association["lock_context"]["mode"] = "fullplan_target_acquisition_probe"
                    association["target"]["lock_context"]["mode"] = \
                        "fullplan_target_acquisition_probe"
                result.update(
                    status="locked", available=True, reason=None, association=association,
                    target_lock_verified=association.get("target_lock_verified") is True,
                    native_target_lock_verified=association.get("native_target_lock_verified") is True,
                    motion_ready=(association.get("native_target_lock_verified") is True or probe_start),
                    fullplan_probe_start=probe_start,
                    target=copy.deepcopy(association.get("target")),
                    head_pose=copy.deepcopy(association.get("head_pose_evidence")),
                    lock_context=copy.deepcopy(association.get("lock_context")),
                    native_target_evidence=copy.deepcopy(association.get("native_target_evidence")))
                self._remember(association)
                return result
            failures.append(association.get("reason"))
        result["reason"] = failures[0] if failures else "fresh_post_aim_observation_unavailable"
        result["blocking_reasons"] = sorted({reason for reason in failures if reason})
        self._remember(self._unavailable(result["reason"], blocking_reasons=result["blocking_reasons"]))
        return result

    def _fast_vendor_polar_lock(self, record, *, direction=None, identity=None,
                                lock_context=None, now=None):
        """Bind the documented vendor polar target to one visible person.

        This is intentionally available only under the explicit development
        contract. It avoids historical sensor fusion, but never treats vision
        alone as range and never permits an ambiguous person selection.
        """
        mapping = self.config.get("development_native_target") or {}
        evidence = {
            "verified": False,
            "reason": None,
            "mapping_evidence_id": mapping.get("evidence_id"),
            "timing_scope": mapping.get("scope", "single_person_development"),
            "fast_start": True,
        }

        def fail(reason):
            evidence["reason"] = reason
            return self._unavailable(reason, native_target_evidence=evidence)

        if mapping.get("enabled") is not True or not mapping.get("evidence_id"):
            return fail("fast_vendor_polar_contract_unavailable")
        evaluation_time = self.clock() if now is None else now
        vision = record.get("vision") or {}
        frame = _frame(vision)
        people = _people(vision)
        if vision.get("available") is not True or vision.get("stale") is True:
            return fail("fast_vendor_polar_visual_stale")
        epoch = frame.get("tracking_epoch")
        expected_identity = identity or lock_context or {}
        if expected_identity.get("track_id") is not None:
            matches = [candidate for candidate in people
                       if candidate.get("track_id") == expected_identity["track_id"]
                       and candidate.get("tracking_epoch") ==
                           expected_identity.get("tracking_epoch", expected_identity.get("epoch"))]
            if len(matches) != 1:
                return fail("head_search_target_changed" if lock_context is None
                            else "locked_target_lost")
            person = matches[0]
        else:
            if len(people) != 1:
                return fail("native_target_visual_selection_ambiguous")
            person = people[0]
        track_id = person.get("track_id")
        if track_id is None or not epoch or person.get("tracking_epoch") != epoch:
            return fail("fast_vendor_polar_visual_identity_unavailable")
        received = frame.get("received_monotonic")
        age_limit = (self.config.get("development_perception") or {}).get(
            "max_observation_age_seconds", 1.)
        if (not _finite(received) or not _finite(age_limit) or not 0 < age_limit <= 1.
                or evaluation_time-received < -.001 or evaluation_time-received > age_limit):
            return fail("fast_vendor_polar_visual_stale")

        value = record.get("native") or {}
        if value.get("valid") is not True:
            return fail("native_target_unavailable")
        raw = value.get("raw") or {}
        angle = raw.get(mapping.get("angle_field", "angle"))
        distance = raw.get(mapping.get("distance_field", "distance"))
        units = {"m": 1., "cm": .01, "mm": .001}
        if (not _finite(angle) or not _finite(distance)
                or mapping.get("angle_unit") not in ("degrees", "radians")
                or mapping.get("distance_unit") not in units
                or mapping.get("angle_sign") not in (-1, 1)
                or not _finite(mapping.get("angle_offset_deg"))
                or mapping.get("frame") != (self.profile.get("transforms") or {}).get("base_frame")):
            return fail("native_target_mapping_invalid")
        distance *= units[mapping["distance_unit"]]
        latency = mapping.get("latency_bound_ms")
        native_age = value.get("age_ms")
        if not _finite(latency) or latency < 0 or not _finite(native_age) or native_age < 0:
            return fail("native_target_capture_timing_unverified")
        collected = record.get("collected_mono")
        if not _finite(collected) or evaluation_time-collected < -.001:
            return fail("native_target_capture_timing_unverified")
        record_age_ms = max(0., evaluation_time-collected)*1000
        total_age_ms = native_age+latency+record_age_ms
        if total_age_ms > age_limit*1000:
            return fail("native_target_time_mismatch")
        native_observation_mono = collected-native_age/1000
        try:
            angle = self._native_base_bearing(angle, mapping, record, native_observation_mono,
                                              self.fusion.max_skew, evidence)
        except ValueError as error:
            return fail(str(error))
        tolerance = mapping.get("bearing_tolerance_deg")
        distance_tolerance = mapping.get("distance_tolerance_m")
        if (not _finite(tolerance) or not 0 < tolerance <= 30
                or not _finite(distance_tolerance) or not 0 < distance_tolerance <= .5):
            return fail("native_target_validation_tolerances_unverified")
        direction_angle = None if direction is None else direction.get("azimuth_deg")
        angle_error = (None if not _finite(direction_angle)
                       else abs((angle-direction_angle+180)%360-180))
        if direction is not None and (angle_error is None or angle_error > tolerance):
            return fail("native_target_geometric_mismatch")
        if not _finite(distance) or distance <= 0:
            return fail("native_target_range_invalid")

        x = distance*math.cos(math.radians(angle))
        y = distance*math.sin(math.radians(angle))
        call_id = None if direction is None else direction.get("call_event_id")
        if lock_context is None:
            association_material = {
                "call_event_id": call_id,
                "tracking_epoch": epoch,
                "track_id": track_id,
                "mapping_evidence_id": mapping["evidence_id"],
            }
            association_id = hashlib.sha256(json.dumps(association_material,
                sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]
        else:
            association_id = lock_context.get("association_evidence_id")
        observation_mono = min(received, native_observation_mono)
        context = {
            "schema": "m1-vendor-polar-person-lock/v1",
            "mode": "vendor_polar_fast_start",
            "association_evidence_id": association_id,
            "utterance_id": ((None if direction is None else direction.get("utterance_id"))
                             or (lock_context or {}).get("utterance_id")),
            "tracking_epoch": epoch,
            "track_id": track_id,
            "last_observation_mono": observation_mono,
            "last_position_base_m": {"x": x, "y": y},
            "provider_profile_fingerprint": self.profile_fingerprint,
        }
        target = {
            "track_id": track_id,
            "tracking_epoch": epoch,
            "epoch": epoch,
            "position_base_m": {"x": x, "y": y},
            "frame": mapping["frame"],
            "distance_m": distance,
            "bearing_deg": angle,
            "age_ms": max((evaluation_time-received)*1000, total_age_ms),
            "uncertainty_m": distance_tolerance,
            "range_scope": "vendor_fullplan_polar_target",
            "range_verified": True,
            "identity_verified": False,
            "association_scope": "unique_visible_vendor_polar_candidate",
            "sequence": f"{epoch}:{frame.get('source_frame_sequence')}:{round(observation_mono, 3)}",
            "observation_mono": observation_mono,
            "lock_context": copy.deepcopy(context),
        }
        evidence.update(
            verified=True, reason=None, mapped_bearing_deg=angle,
            mapped_distance_m=distance, bearing_error_deg=angle_error,
            distance_error_m=None, captured_interval_mono=[
                native_observation_mono-latency/1000, native_observation_mono],
            track_id=track_id, tracking_epoch=epoch, identity_verified=False,
            scope="unique_visible_vendor_polar_candidate_only")
        return {
            "available": True,
            "reason": None,
            "blocking_reasons": [],
            "target": target,
            "lock_context": context,
            "association_scope": "unique_visible_vendor_polar_candidate",
            "identity_verified": False,
            "target_lock_verified": True,
            "native_target_lock_verified": True,
            "native_target_evidence": evidence,
        }

    def _current_view_lock(self, *, direction=None, lock_context=None):
        with self.lock:
            record = self.history[-1] if self.history else None
        if record is None:
            return self._unavailable("vision_stale")
        vision = record.get("vision") or {}
        frame = _frame(vision)
        capture = frame.get("source_capture_mono")
        frame_time = capture if _finite(capture) else frame.get("received_monotonic")
        heads = [head for head in self._sensor_samples((record,), "head")
                 if _finite(head.get("received_mono")) and _finite(head.get("yaw_deg"))]
        if heads and _finite(frame_time):
            head = min(heads, key=lambda sample: abs(sample["received_mono"]-frame_time))
            record = {**record, "sensors": {**(record.get("sensors") or {}), "head": head}}
        return self._fullplan_probe_lock(record, direction=direction, lock_context=lock_context,
                                         current_view=True)

    def _fullplan_probe_lock(self, record, *, direction=None, identity=None,
                             lock_context=None, now=None, current_view=False):
        """Create a bounded FullPlan-start lock from unique vision + current LiDAR.

        The lock does not claim that the vendor selected the target. It permits
        FullPlan to initialize its own target stack and, in the explicitly
        bounded single-person development mode, can remain the runtime range
        lock while current vision and LiDAR observations keep renewing it.
        """
        motion = self.config.get("development_motion") or {}
        if (motion.get("enabled") is not True
                or motion.get("allow_fullplan_target_acquisition_probe") is not True):
            return self._unavailable("fullplan_target_acquisition_probe_disabled")
        evaluation_time = self.clock() if now is None else now
        vision = record.get("vision") or {}
        frame = _frame(vision)
        if vision.get("available") is not True or vision.get("stale") is True:
            return self._unavailable("vision_stale")
        people = _people(vision)
        if current_view and not people:
            return self._unavailable("locked_target_lost" if lock_context else "current_view_person_unavailable")
        epoch = frame.get("tracking_epoch")
        expected = identity or lock_context or {}
        selected_by_center = ((direction or {}).get("person_selection") == "image_center"
                              or (lock_context or {}).get("person_selection") == "image_center")
        reassociated = False
        if expected.get("track_id") is not None:
            expected_epoch = expected.get("tracking_epoch", expected.get("epoch"))
            matches = [candidate for candidate in people
                       if candidate.get("track_id") == expected["track_id"]
                       and candidate.get("tracking_epoch") == expected_epoch]
            if len(matches) == 1 and epoch == expected_epoch:
                person = matches[0]
            else:
                replacements = [candidate for candidate in people
                                if candidate.get("tracking_epoch") == epoch
                                and candidate.get("track_state") == "confirmed"
                                and candidate.get("missed_frames") == 0]
                allow_reassociation = (lock_context is not None
                    and not (selected_by_center or current_view)
                    and motion.get("allow_unique_track_reassociation") is True
                    and epoch == expected_epoch and len(replacements) == 1)
                if not allow_reassociation:
                    return self._unavailable(
                        "head_search_target_changed" if lock_context is None else "locked_target_lost")
                person = replacements[0]
                reassociated = True
        else:
            person = closest_to_image_center(people) if current_view else people[0] if len(people) == 1 else None
            if person is None:
                return self._unavailable("native_target_visual_selection_ambiguous")
        track_id = person.get("track_id")
        if track_id is None or not epoch or person.get("tracking_epoch") != epoch:
            return self._unavailable("target_identity_unavailable")
        age_limit = (self.config.get("development_perception") or {}).get(
            "max_observation_age_seconds", 1.)
        target_max_age_ms = self.config.get("target_max_age_ms", 700)
        received = frame.get("received_monotonic")
        sensors = record.get("sensors") or {}
        scan, head = sensors.get("scan") or {}, sensors.get("head") or {}
        scan_received, head_received = scan.get("received_mono"), head.get("received_mono")
        if (not _finite(age_limit) or not 0 < age_limit <= 1.
                or not _finite(target_max_age_ms) or not 0 < target_max_age_ms <= 1000):
            return self._unavailable("fullplan_probe_freshness_invalid")
        if not _finite(head_received) or not _finite(head.get("yaw_deg")):
            return self._unavailable("head_yaw_frame_unavailable", person_observed=True)
        # The probe is handed straight to ApproachController, whose target
        # freshness check is authoritative for starting motion. Never create a
        # lock that perception accepts but the controller immediately rejects.
        age_limit = min(age_limit, target_max_age_ms/1000.)
        if (not all(_finite(value) for value in (received, scan_received, head_received))
                or any(evaluation_time-value < -.001 or evaluation_time-value > age_limit
                       for value in (received, scan_received, head_received))):
            return self._unavailable("fullplan_probe_observation_stale", person_observed=True)
        if scan.get("timestamp_valid") is not True:
            return self._unavailable("scan_unavailable", person_observed=True)
        if current_view:
            capture = frame.get("source_capture_mono")
            frame_time = capture if _finite(capture) else received
            if abs(frame_time-head_received) > self.fusion.max_skew:
                return self._unavailable("head_yaw_frame_unavailable", person_observed=True)
            if abs(received-scan_received) > self.fusion.max_skew:
                return self._unavailable("sensor_time_mismatch", person_observed=True)

        transforms = self.profile.get("transforms") or {}
        camera = self.profile.get("camera") or {}
        reference = transforms.get("head_reference") or {}
        compensation = transforms.get("head_yaw_compensation") or {}
        if (compensation.get("enabled") is not True
                or compensation.get("scope") != "single_person_development"
                or compensation.get("yaw_sign") not in (-1, 1)
                or not _finite(reference.get("yaw_deg"))):
            return self._unavailable("head_yaw_calibration_unavailable", person_observed=True)
        yaw_offset = ((head["yaw_deg"]-reference["yaw_deg"])
                      * compensation["yaw_sign"])
        try:
            interval = _bearing_interval(person, frame, camera, yaw_offset)
            visual_bearing = _bearing_center(person, frame, camera, yaw_offset)
            relaxed = motion.get("allow_relaxed_visual_lidar_probe") is True
            if not -90 < visual_bearing < 90:
                return self._unavailable("caller_behind_not_supported", person_observed=True)
            margin = float(motion.get("probe_bearing_margin_deg", 0.))
            if not 0 <= margin <= 20:
                raise FusionUnavailable("invalid_fullplan_probe_bearing_margin")
            front_interval = [max(-90., interval[0]), min(90., interval[1])]
            probe_interval = [max(-90., interval[0]-margin), min(90., interval[1]+margin)]
            policy = (self.profile.get("fusion_config") or {}).get(
                "range_association_profile") or self.profile.get("range_association_profile") or {}
            if (policy.get("verified") is not True
                    or policy.get("camera_calibration_id") != camera.get("calibration_id")
                    or policy.get("transform_calibration_id") != transforms.get("calibration_id")):
                raise FusionUnavailable("range_association_unverified")
            lidar_transform = transforms.get("T_base_from_lidar")
            needs_native_range = False
            try:
                candidate = self.fusion._range_bearing(
                    scan, front_interval if current_view else probe_interval, transforms, lidar_transform, policy,
                    allow_unbounded_surface=relaxed and not current_view, reference_bearing=visual_bearing)
            except FusionUnavailable:
                if not (current_view and relaxed):
                    raise
                candidate = self.fusion._range_bearing(
                    scan, probe_interval, transforms, lidar_transform, policy,
                    allow_unbounded_surface=True, reference_bearing=visual_bearing)
                needs_native_range = True
        except (FusionUnavailable, TypeError, KeyError, ValueError, OverflowError) as error:
            return self._unavailable(str(error), person_observed=True)
        direction_angle = None if direction is None else direction.get("azimuth_deg")
        tolerance = float(motion.get("probe_direction_tolerance_deg", 15.))
        candidate_bearing = math.degrees(math.atan2(
            candidate["point"][1], candidate["point"][0]))
        if (not 0 < tolerance <= 30
                or (identity is None and not current_view and _finite(direction_angle)
                    and abs((candidate_bearing-direction_angle+180)%360-180) > tolerance)):
            return self._unavailable("fullplan_probe_direction_mismatch")
        point = candidate["point"]
        if point[0] <= 0:
            return self._unavailable("caller_behind_not_supported", person_observed=True)
        association_id = ((lock_context or {}).get("association_evidence_id")
                          if lock_context is not None else None)
        if not association_id:
            material = {
                "call_event_id": None if direction is None else direction.get("call_event_id"),
                "tracking_epoch": epoch, "track_id": track_id,
                "range_profile": policy.get("evidence_id"),
            }
            association_id = hashlib.sha256(json.dumps(material, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest()[:24]
        observation_mono = min(received, scan_received, head_received)
        context = {
            "schema": "m1-fullplan-target-acquisition-probe/v1",
            "mode": "fullplan_target_acquisition_probe",
            "association_evidence_id": association_id,
            "utterance_id": ((None if direction is None else direction.get("utterance_id"))
                             or (lock_context or {}).get("utterance_id")),
            "tracking_epoch": epoch, "track_id": track_id,
            "last_observation_mono": observation_mono,
            "last_position_base_m": {"x": point[0], "y": point[1]},
            "provider_profile_fingerprint": self.profile_fingerprint,
            **({"person_selection": "image_center"} if selected_by_center else {}),
        }
        if current_view:
            context["mode"] = "current_view_fullplan"
        target = {
            "track_id": track_id, "tracking_epoch": epoch, "epoch": epoch,
            "position_base_m": {"x": point[0], "y": point[1]},
            "frame": transforms.get("base_frame"),
            "distance_m": candidate["distance_m"], "bearing_deg": candidate_bearing,
            "age_ms": max(evaluation_time-value for value in (
                received, scan_received, head_received))*1000,
            "uncertainty_m": max(.05, candidate.get("spread_m", 0.)),
            "range_scope": "current_visual_lidar_fullplan_probe",
            "range_verified": True, "identity_verified": False,
            "association_scope": "unique_visual_current_lidar_fullplan_probe",
            "sequence": f"{epoch}:{frame.get('source_frame_sequence')}:{scan.get('sequence')}",
            "observation_mono": observation_mono,
            "lock_context": copy.deepcopy(context),
        }
        native_evidence = {
            "verified": False, "reason": "native_target_unavailable",
            "probe_start": True, "identity_verified": False,
            "scope": "fullplan_internal_target_acquisition_probe",
            "visual_bearing_deg": visual_bearing,
            "visual_bearing_interval_deg": interval,
            "probe_bearing_interval_deg": probe_interval,
            "local_lidar_bearing_deg": candidate_bearing,
            "local_lidar_distance_m": candidate["distance_m"],
            "local_lidar_selection": candidate.get("selection", "isolated_foreground"),
            "local_lidar_candidate_count": candidate.get("candidate_count", 1),
            "local_lidar_boundaries": copy.deepcopy(candidate.get("boundaries") or []),
            "track_id": track_id, "tracking_epoch": epoch,
        }
        native_ok = False
        if current_view:
            native_ok, comparison = self._native_match(
                record, target, vision, transforms, evaluation_time, development=True)
            native_evidence["visual_lidar_comparison"] = comparison
            native_evidence.update(verified=native_ok, reason=comparison["reason"])
            if (comparison["reason"] == "native_target_geometric_mismatch"
                    or ((needs_native_range or len(people) != 1) and not native_ok)):
                return self._unavailable(comparison["reason"], native_target_evidence=native_evidence,
                                         person_observed=True)
        return {
            "available": True, "reason": None, "blocking_reasons": [],
            "target": target, "lock_context": context,
            "association_scope": target["association_scope"],
            "identity_verified": False, "target_lock_verified": True,
            "native_target_lock_verified": native_ok,
            "native_target_evidence": native_evidence,
            "fullplan_probe_start": True, "reassociated": reassociated,
        }

    def _stable_prelock_identity_transition(self, direction, records, anchor_mono):
        """Accept detector churn only when one physical, centered target persists.

        A large owned camera turn can cause the short-lived tracker ID selected
        during centering to expire once more while vendor polar preparation is
        starting.  In the single-person development scope this is not a new
        identity when the replacement is the only confirmed person for several
        independent frames, remains in the same tracker epoch and resolves to
        the same calibrated base bearing.  One frame, a new epoch, an off-axis
        replacement or unstable head feedback still fails closed.
        """
        identity = direction.get("search_target_identity") or {}
        if (direction.get("timing_scope") != "local_visual_search_single_person_development"
                or identity.get("track_id") is None or not identity.get("tracking_epoch")
                or not _finite(anchor_mono) or not records):
            return None
        latest_vision = records[-1].get("vision") or {}
        latest_frame = _frame(latest_vision)
        latest_people = _people(latest_vision)
        if (latest_vision.get("available") is not True or latest_vision.get("stale") is True
                or len(latest_people) != 1
                or latest_people[0].get("track_state") != "confirmed"
                or latest_frame.get("tracking_epoch") != identity["tracking_epoch"]
                or latest_people[0].get("tracking_epoch") != identity["tracking_epoch"]
                or latest_people[0].get("track_id") is None
                or latest_people[0].get("track_id") == identity["track_id"]):
            return None
        replacement = latest_people[0]["track_id"]
        run = []
        for record in reversed(records):
            if record.get("collected_mono", 0) <= anchor_mono:
                break
            vision = record.get("vision") or {}
            frame = _frame(vision)
            people = _people(vision)
            if (vision.get("available") is not True or vision.get("stale") is True
                    or len(people) != 1 or people[0].get("track_state") != "confirmed"
                    or frame.get("tracking_epoch") != identity["tracking_epoch"]
                    or people[0].get("tracking_epoch") != identity["tracking_epoch"]
                    or people[0].get("track_id") != replacement):
                break
            head = (record.get("sensors") or {}).get("head") or {}
            if not all(_finite(head.get(key)) for key in ("received_mono", "yaw_deg", "pitch_deg")):
                return None
            run.append((record, frame, people[0], head))
        sequences = {frame.get("source_frame_sequence") for _, frame, _, _ in run}
        receipts = [frame.get("received_monotonic") for _, frame, _, _ in run]
        if (len(run) < 3 or len(sequences) < 3 or not all(_finite(value) for value in receipts)
                or max(receipts)-min(receipts) < .15):
            return None
        yaws = [head["yaw_deg"] for _, _, _, head in run]
        pitches = [head["pitch_deg"] for _, _, _, head in run]
        if max(yaws)-min(yaws) > 1 or max(pitches)-min(pitches) > 1:
            return None
        transforms = self.profile.get("transforms") or {}
        reference = transforms.get("head_reference") or {}
        compensation = transforms.get("head_yaw_compensation") or {}
        sign = compensation.get("yaw_sign")
        expected = direction.get("azimuth_deg")
        if (compensation.get("enabled") is not True
                or compensation.get("scope") != "single_person_development"
                or sign not in (-1, 1) or not _finite(reference.get("yaw_deg"))
                or not _finite(expected)):
            return None
        errors = []
        try:
            for _, frame, person, head in run:
                bearing = _bearing_center(person, frame, self.profile.get("camera") or {},
                    (head["yaw_deg"]-reference["yaw_deg"])*sign)
                errors.append(abs((bearing-expected+180)%360-180))
        except (FusionUnavailable, ValueError, KeyError, TypeError):
            return None
        tolerance = 5.
        if not errors or max(errors) > tolerance:
            return None
        return {
            "confirmed": True,
            "basis": "stable_single_person_post_centering_direction_consistency",
            "from_identity": copy.deepcopy(identity),
            "to_identity": {"track_id": replacement,
                            "tracking_epoch": identity["tracking_epoch"]},
            "frame_count": len(run),
            "span_ms": round((max(receipts)-min(receipts))*1000, 1),
            "max_direction_error_deg": max(errors),
            "tolerance_deg": tolerance,
        }

    def _resolve_record(self, record, records, sound=None, lock_context=None, now=None,
                        development=False, association_mode=None, selected_identity=None):
        try:
            vision, scan, camera, transforms = self._inputs(record, records, development=development)
            evaluation_time = record["collected_mono"] if now is None else now
            # A scan acquired before this vision record can be delivered by a
            # later poll.  Evaluate freshness when all selected evidence was
            # actually available, not before the later receipt existed.
            frame = _frame(vision)
            if selected_identity is not None:
                matches = _matching_people(_people(vision), selected_identity)
                if len(matches) != 1 or frame.get("tracking_epoch") != selected_identity["tracking_epoch"]:
                    return self._unavailable("head_search_target_changed")
                frame = {**frame, "tracks": matches}
                vision = {**vision, "result": frame} if "result" in vision else frame
            availability = [evaluation_time, frame.get("received_monotonic"), scan.get("received_mono")]
            evaluation_time = max(value for value in availability if _finite(value))
            reference = transforms.get("head_reference") or {}
            earliest = min(frame["source_capture_mono"], scan["stamp_mono"])
            for previous in scan["history"]:
                earliest = min(earliest, previous["stamp_mono"])
            if (association_mode != "post_vendor_head_aim" and isinstance(sound, dict)
                    and _finite(sound.get("stamp_mono")) and _finite(sound.get("time_uncertainty_ms"))):
                earliest = min(earliest, sound["stamp_mono"]-sound["time_uncertainty_ms"]/1000)
            padding = reference.get("max_sample_gap_ms", self.fusion.max_skew*1000)
            if not _finite(padding) or padding < 0:
                padding = self.fusion.max_skew*1000
            samples = {}
            for head in self._sensor_samples(records, "head"):
                received = head.get("received_mono")
                if _finite(received) and earliest-padding/1000 <= received <= evaluation_time+.001:
                    # Preserve contradictory duplicate-sequence feedback for
                    # the pure validator instead of silently replacing it.
                    samples[(head.get("sequence"),received,repr(head.get("yaw_deg")),repr(head.get("pitch_deg")))] = head
            transforms["head_pose_samples"] = list(samples.values())
            result = self.fusion.resolve(vision, scan, camera, transforms, sound_context=sound,
                target_track_id=None if lock_context is None else lock_context.get("track_id"),
                lock_context=lock_context, now_mono=evaluation_time,
                association_mode=association_mode)
        except (TypeError, KeyError, ValueError, OverflowError) as error:
            return self._unavailable(str(error))
        if not result.get("available"):
            result.setdefault("blocking_reasons", [result.get("reason", "person_fusion_unavailable")])
            result.update(target_lock_verified=False, native_target_lock_verified=False, native_target_evidence=None)
            return result
        target = result["target"]
        target.update(epoch=target["tracking_epoch"], range_verified=True,
            sequence=str(frame["tracking_epoch"])+":"+str(frame.get("source_frame_sequence"))+":"+str(scan.get("sequence", scan["stamp_mono"])),
            observation_mono=min(frame["source_capture_mono"], scan["stamp_mono"]),
            uncertainty_kind="observed_surface_spread_and_motion_allowance_not_probability")
        result["lock_context"]["provider_profile_fingerprint"] = self.profile_fingerprint
        if "development_head_pitch_tolerance_deg" in transforms:
            result.setdefault("head_pose_evidence", {})["development_pitch_tolerance_deg"] = transforms[
                "development_head_pitch_tolerance_deg"]
        native_ok, evidence = self._native_match(record, target, vision, transforms,
                                                 evaluation_time,
                                                 development=development)
        result.update(target_lock_verified=True, native_target_lock_verified=native_ok,
                      native_target_evidence=evidence, blocking_reasons=[] if native_ok else [evidence["reason"]])
        result["reason"] = None if native_ok else evidence["reason"]
        return result

    def _native_match(self, record, target, vision, transforms, now, development=False):
        mapping = self.profile.get("native_target_mapping") or {}
        timing_scope = "verified"
        if not _verified(mapping) and development:
            candidate = self.config.get("development_native_target") or {}
            if candidate.get("enabled") is True and candidate.get("evidence_id"):
                mapping = candidate
                timing_scope = candidate.get("scope", "single_person_development")
        evidence = {"verified": False, "reason": None, "mapping_evidence_id": mapping.get("evidence_id"),
                    "timing_scope": timing_scope}
        def fail(reason):
            evidence["reason"] = reason
            return False, evidence
        if not _verified(mapping) and timing_scope == "verified":
            return fail("native_target_mapping_unverified")
        value = record.get("native") or {}
        if value.get("valid") is not True:
            return fail("native_target_unavailable")
        target_epoch = target.get("epoch", target.get("tracking_epoch"))
        target_people = [person for person in _people(vision)
                         if person.get("track_id") == target.get("track_id")
                         and person.get("tracking_epoch") == target_epoch]
        if ((not development and len(_people(vision)) != 1)
                or (development and len(target_people) != 1)):
            return fail("native_target_visual_selection_ambiguous")
        raw = value.get("raw") or {}
        angle, distance = raw.get(mapping.get("angle_field", "angle")), raw.get(mapping.get("distance_field", "distance"))
        units = {"m": 1., "cm": .01, "mm": .001}
        if (not _finite(angle) or not _finite(distance) or mapping.get("angle_unit") not in ("degrees", "radians")
                or mapping.get("distance_unit") not in units or mapping.get("angle_sign") not in (-1, 1)
                or not _finite(mapping.get("angle_offset_deg")) or mapping.get("frame") != transforms.get("base_frame")):
            return fail("native_target_mapping_invalid")
        distance *= units[mapping["distance_unit"]]
        timing = mapping.get("timing") or {}
        age = value.get("age_ms")
        latency_bound = (mapping.get("latency_bound_ms") if timing_scope != "verified"
                         else timing.get("latency_bound_ms"))
        timing_ready = (_finite(latency_bound) and latency_bound >= 0 and _finite(age) and age >= 0
                        and (timing_scope != "verified" or _verified(timing)))
        if not timing_ready:
            return fail("native_target_capture_timing_unverified")
        bound = latency_bound/1000
        received = record["collected_mono"]-age/1000
        captured = received-bound/2
        max_skew = float(mapping.get("max_time_skew_ms", 250))/1000
        age_limit = self.fusion.max_age
        development_age = (self.config.get("development_perception") or {}).get(
            "max_observation_age_seconds")
        if development and _finite(development_age) and self.fusion.max_age <= development_age <= 1.0:
            age_limit = float(development_age)
        if now-captured+bound/2 > age_limit or abs(captured-target["observation_mono"])+bound/2 > max_skew:
            return fail("native_target_time_mismatch")
        try:
            angle = self._native_base_bearing(angle, mapping, record, received, max_skew, evidence)
        except ValueError as error:
            return fail(str(error))
        tolerance = mapping.get("bearing_tolerance_deg")
        distance_tolerance = mapping.get("distance_tolerance_m")
        if not (_finite(tolerance) and 0 < tolerance <= 30 and _finite(distance_tolerance) and 0 < distance_tolerance <= .5):
            return fail("native_target_validation_tolerances_unverified")
        angle_error = abs((angle-target["bearing_deg"]+180)%360-180)
        range_error = abs(distance-target["distance_m"])
        evidence.update(mapped_bearing_deg=angle, mapped_distance_m=distance,
            bearing_error_deg=angle_error, distance_error_m=range_error,
            captured_interval_mono=[captured-bound/2,captured+bound/2],
            track_id=target["track_id"], tracking_epoch=target_epoch,
            identity_verified=False, scope="unique_visible_geometric_candidate_only")
        if angle_error > tolerance or range_error > distance_tolerance:
            return fail("native_target_geometric_mismatch")
        evidence.update(verified=True, reason=None)
        return True, evidence

    def acquire(self, utterance):
        if self.closed:
            return self._remember(self._unavailable("perception_closed"))
        records = self._records()
        missing = self._profile_problems()
        # Native mapping absence must not hide the independently usable
        # geometric candidate, but it always prevents native motion approval.
        geometric_missing = [reason for reason in missing if not reason.startswith("native_target_")]
        if geometric_missing:
            return self._remember(self._unavailable(geometric_missing[0], blocking_reasons=missing))
        if not records:
            return self._remember(self._unavailable("perception_history_unavailable"))
        if not isinstance(utterance, dict):
            return self._remember(self._unavailable("captured_utterance_required"))
        start, end = utterance.get("start_captured_mono"), utterance.get("end_captured_mono")
        if (not _finite(start) or not _finite(end) or not 0 <= start < end <= self.clock()+.001
                or end-start > self.max_utterance_seconds or self.clock()-end > self.history_seconds
                or utterance.get("discontinuity") is not False or not utterance.get("turn_id") or not utterance.get("session_id")):
            return self._remember(self._unavailable("utterance_capture_interval_invalid"))
        reported_start, reported_end = start, end
        try:
            utterance_timing = self._audio_timing_parameters("utterance", utterance.get("timing_source"))
        except ValueError as error:
            return self._remember(self._unavailable(str(error)))
        rechunk = utterance.get("audio_rechunk_uncertainty_ms")
        if not _finite(rechunk) or rechunk < 0:
            return self._remember(self._unavailable("utterance_rechunk_uncertainty_unavailable"))
        utterance_uncertainty_ms = utterance_timing["time_uncertainty_ms"]+rechunk
        reported_uncertainty = utterance.get("timing_uncertainty_ms")
        if reported_uncertainty is not None:
            if not _finite(reported_uncertainty) or reported_uncertainty < 0:
                return self._remember(self._unavailable("utterance_timing_uncertainty_invalid"))
            # Upstream's total bound includes rechunking; never use it to
            # reduce the separately calibrated residual + rechunk allowance.
            utterance_uncertainty_ms = max(utterance_uncertainty_ms, reported_uncertainty)
        # ROS/AEC/rechunk timestamps and ALSA raw timestamps are distinct
        # estimators. Correct each with its own source-bound calibration.
        start, end = start-utterance_timing["bias_ms"]/1000, end-utterance_timing["bias_ms"]/1000
        if not 0 <= start < end <= self.clock()+.001:
            return self._remember(self._unavailable("utterance_corrected_interval_invalid"))
        inner_start, inner_end = start+utterance_uncertainty_ms/1000, end-utterance_uncertainty_ms/1000
        if inner_start >= inner_end:
            return self._remember(self._unavailable("utterance_timing_uncertainty_exceeds_interval"))
        uid = str(utterance["session_id"])+":"+str(utterance["turn_id"])
        sounds, seen = [], set()
        conflicting_candidates = set()
        timing_failures = []
        for record in records:
            current = record.get("sound") or {}
            payloads = [current]
            recent = self._recent_sound_payload(current)
            if recent is not None:
                payloads.append(recent)
            for payload in payloads:
                try:
                    window = self._sound_window(payload)
                except ValueError as error:
                    if payload.get("valid") is True and str(error) != "sound_analysis_window_invalid":
                        timing_failures.append(str(error))
                    continue
                a,b = window["start_mono"],window["end_mono"]
                if b > record["collected_mono"]+.001:
                    timing_failures.append("sound_corrected_capture_in_future")
                    continue
                sound_uncertainty = window["time_uncertainty_ms"]/1000
                # The DOA's entire possible window must lie in the command's
                # certain interior. Uncertainty only removes evidence; it never
                # extends the query into an adjacent utterance.
                if a-sound_uncertainty < inner_start-1e-9 or b+sound_uncertainty > inner_end+1e-9:
                    continue
                if payload.get("candidate_accepted") is True and payload.get("candidate_label") is not None:
                    conflicting_candidates.add(payload["candidate_label"])
                value = self._sound_observation(payload, uid, corrected_window=window)
                if value is None:
                    continue
                key = payload.get("observation_id") or (value["analysis_end_mono"],
                    value.get("processing_version"), value.get("noise_profile_id"), value.get("azimuth_deg"))
                if key in seen:
                    continue
                seen.add(key)
                value["observation_id"] = payload.get("observation_id")
                value["observation_state"] = payload.get("observation_state", "current")
                sounds.append((record,value))
        if len(sounds) < self.min_sound_observations:
            return self._remember(self._unavailable(timing_failures[-1] if timing_failures else "utterance_sound_measurements_insufficient",
                utterance_sound_measurements=len(sounds), selection_scope="fully_inside_captured_utterance",
                containment_policy="doa_outer_inside_utterance_inner"))
        labels = {sound.get("label") for _,sound in sounds}
        versions = {(sound.get("processing_version"),sound.get("noise_profile_id")) for _,sound in sounds}
        pids = {sound.get("pid") for _,sound in sounds if sound.get("pid") is not None}
        angles = [sound["azimuth_deg"] for _,sound in sounds]
        if len(pids) > 1:
            return self._remember(self._unavailable("sound_service_restarted"))
        if (len(labels) != 1 or len(versions) != 1 or (conflicting_candidates-labels)
                or any(abs((angle-angles[0]+180)%360-180) > 15 for angle in angles)):
            return self._remember(self._unavailable("utterance_sound_direction_ambiguous"))
        associations, failures = [], []
        for origin, sound in sounds:
            # DSP's 320-ms window is published after its centre. Select the
            # actual historical camera/scan observation at that centre instead
            # of pairing it with whatever happened to be current at polling.
            contexts = []
            for record in records:
                try:
                    frame = self._normal_time(_frame(record.get("vision") or {}), "vision", "received_monotonic")
                    delta = abs(frame["source_capture_mono"]-sound["stamp_mono"])
                    if delta <= self.fusion.max_skew:
                        contexts.append((delta, record))
                except (TypeError, ValueError) as error:
                    failures.append(str(error))
                    continue
            for _, record in sorted(contexts, key=lambda item: item[0]):
                result = self._resolve_record(record, records, sound=sound,
                    now=max(record["collected_mono"], origin["collected_mono"]))
                if result.get("available"):
                    associations.append((record,result))
                    break
                failures.append(result.get("reason"))
        if not associations:
            return self._remember(self._unavailable(failures[-1] if failures else "utterance_visual_association_unavailable",
                association_failures=sorted(set(failures)), utterance_sound_measurements=len(sounds)))
        keys = {(result["target"]["tracking_epoch"], result["target"]["track_id"]) for _,result in associations}
        if len(keys) != 1:
            return self._remember(self._unavailable("utterance_visual_target_changed"))
        selected_record, result = max(associations, key=lambda item: item[0]["collected_mono"])
        lock = result["lock_context"]
        for record in records:
            if record["collected_mono"] <= selected_record["collected_mono"]:
                continue
            result = self._resolve_record(record, records, lock_context=lock)
            if not result.get("available"):
                return self._remember(result)
            lock = result["lock_context"]
        # A healthy past chain cannot make its final observation fresh now.
        result = self._resolve_record(records[-1], records, lock_context=lock, now=self.clock())
        result["utterance_binding"] = {"utterance_id":uid, "start_captured_mono":start, "end_captured_mono":end,
            "sound_measurements":len(sounds), "unique_associations":len(associations),
            "selection_scope":"fully_inside_captured_utterance", "identity_verified":False,
            "reported_interval_mono":[reported_start,reported_end], "certain_interior_mono":[inner_start,inner_end],
            "utterance_timing":{**utterance_timing,"rechunk_uncertainty_ms":rechunk,"total_uncertainty_ms":utterance_uncertainty_ms},
            "sound_timing":sounds[0][1]["timing_evidence"], "sound_label":sounds[0][1].get("label"),
            "sound_observation_states":sorted({sound.get("observation_state", "current") for _,sound in sounds}),
            "selected_sound_interval_mono":[min(sound["analysis_start_mono"] for _,sound in sounds),
                                            max(sound["analysis_end_mono"] for _,sound in sounds)],
            "containment_policy":"doa_outer_inside_utterance_inner"}
        return self._remember(result)

    def resolve_call(self, utterance):
        """Resolve a captured call to a static person candidate without motion.

        This is the inspection/dry-run boundary used before ApproachController:
        it may read retained metadata and update the last diagnostic result, but
        it never opens a native session or sends a head/base command.
        """
        association = self.acquire(utterance)
        resolved = association.get("available") is True and association.get("target_lock_verified") is True
        native_locked = resolved and association.get("native_target_lock_verified") is True
        event_id = call_event_id(utterance)
        utterance_summary = {}
        if isinstance(utterance, dict):
            for key in ("session_id", "turn_id", "speaker_turn_id", "audio_instance_id",
                        "audio_start_sequence", "audio_end_sequence", "start_captured_mono",
                        "end_captured_mono", "timing_source", "discontinuity"):
                if key in utterance:
                    utterance_summary[key] = copy.deepcopy(utterance[key])
        return {
            "schema": CALL_EVENT_SCHEMA,
            "call_event_id": event_id,
            "status": "resolved" if resolved else "needs_target",
            "mode": "static_dry_run",
            "movement_requested": False,
            "movement_started": False,
            "target_lock_verified": resolved,
            "native_target_lock_verified": native_locked,
            "motion_ready": native_locked,
            "reason": None if resolved else association.get("reason", "target_unavailable"),
            "blocking_reasons": copy.deepcopy(association.get("blocking_reasons") or []),
            "utterance": utterance_summary,
            "target": copy.deepcopy(association.get("target")) if resolved else None,
            "lock_context": copy.deepcopy(association.get("lock_context")) if resolved else None,
            "utterance_binding": copy.deepcopy(association.get("utterance_binding")),
            "association": copy.deepcopy(association),
            "observed_mono": self.clock(),
        }

    def track(self, lock_context, development=False):
        if self.closed:
            return self._remember(self._unavailable("perception_closed"))
        if not isinstance(lock_context, dict) or lock_context.get("provider_profile_fingerprint") != self.profile_fingerprint:
            return self._remember(self._unavailable("target_lock_profile_mismatch"))
        if development and lock_context.get("mode") == "current_view_fullplan":
            return self._remember(self._current_view_lock(lock_context=lock_context))
        recent_seconds = max(self.fusion.max_age+self.fusion.max_skew, self.fusion.max_lock_age)+2*self.interval
        records = self._records(recent_seconds=recent_seconds)
        if not records:
            return self._remember(self._unavailable("perception_history_unavailable"))
        now = self.clock()
        if development and lock_context.get("mode") == "vendor_polar_fast_start":
            local = self._fullplan_probe_lock(records[-1], lock_context=lock_context, now=now,
                                             current_view=True)
            if local.get("reason") == "native_target_geometric_mismatch":
                return self._remember(local)
            result = self._fast_vendor_polar_lock(
                records[-1], lock_context=lock_context, now=now)
            return self._remember(result)
        if development and lock_context.get("mode") == "fullplan_target_acquisition_probe":
            if lock_context.get("person_selection") == "image_center":
                newest = records[-1]
                result = self._fullplan_probe_lock(newest, lock_context=lock_context, now=now)
                if result.get("available"):
                    native_ok, comparison = self._native_match(newest, result["target"], newest.get("vision") or {},
                        self.profile.get("transforms") or {}, now, development=True)
                    if comparison["reason"] == "native_target_geometric_mismatch":
                        return self._remember(self._unavailable(comparison["reason"], native_target_evidence=comparison))
                    result["native_target_lock_verified"] = native_ok
                    result["native_target_evidence"]["visual_lidar_comparison"] = comparison
                return self._remember(result)
            native = self._fast_vendor_polar_lock(
                records[-1], lock_context=lock_context, now=now)
            if native.get("available"):
                return self._remember(native)
            result = self._fullplan_probe_lock(
                records[-1], lock_context=lock_context, now=now)
            return self._remember(result)
        result = self._resolve_record(records[-1], records, lock_context=lock_context, now=now,
            development=development,
            association_mode="post_vendor_head_aim" if development else None)
        if development and result.get("reason") == "head_pose_window_uncovered":
            # Receipt-time uncertainty may extend beyond the newest head
            # sample. An older frame can be complete *now*, once later head
            # feedback has arrived. Do not use this to hide target loss in
            # the latest frame, a changed epoch, or contradictory head motion.
            latest = _frame(records[-1].get("vision") or {})
            people = _people(records[-1].get("vision") or {})
            if (latest.get("tracking_epoch") == lock_context.get("tracking_epoch")
                    and len(people) == 1 and people[0].get("track_id") == lock_context.get("track_id")):
                for record in reversed(records[:-1]):
                    candidate = self._resolve_record(record, records, lock_context=lock_context,
                        now=now, development=True, association_mode="post_vendor_head_aim")
                    if candidate.get("available"):
                        # The completed older geometry must still match the
                        # newest factory target; a timing delay is not a lease
                        # to ignore a fresh target_lost or target switch.
                        native_ok, evidence = self._native_match(records[-1], candidate["target"],
                            records[-1].get("vision") or {}, self.profile.get("transforms") or {},
                            now, development=True)
                        candidate.update(native_target_lock_verified=native_ok,
                            native_target_evidence=evidence, reason=None if native_ok else evidence["reason"],
                            blocking_reasons=[] if native_ok else [evidence["reason"]])
                        candidate["deferred_head_coverage"] = True
                        result = candidate
                        break
                    if candidate.get("reason") != "head_pose_window_uncovered":
                        break
        return self._remember(result)
