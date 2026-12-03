"""Observed, wheel-only approach FSM. Providers own transport; acknowledgments never prove arrival."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import threading
import time
import uuid
from collections import OrderedDict, deque


TERMINAL = frozenset({"blocked", "arrived", "cancelled", "failed", "stop_unconfirmed"})


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def fresh(value, maximum):
    return finite(value) and 0 <= value <= maximum


class ApproachError(ValueError):
    def __init__(self, code, message, status_code=409):
        super().__init__(message)
        self.code, self.status_code = code, status_code

    def as_dict(self):
        return {"code": self.code, "message": str(self)}


ApproachControlError = ApproachError


class ApproachController:
    def __init__(self, perception, session, ros, motion, config=None, *, clock=time.monotonic, auto_run=True):
        self.perception, self.session, self.ros, self.motion = perception, session, ros, motion
        self.config, self.clock, self.auto_run = config or {}, clock, auto_run
        self.lock, self.action_lock, self.tick_lock = threading.RLock(), threading.RLock(), threading.Lock()
        self.operations, self.requests = OrderedDict(), {}
        self.current_id = None
        self.closed, self.stop_fault = False, False
        self.stop_event, self.worker = threading.Event(), None
        self.stop_threads = set()
        self.interval = max(.05, min(.5, float(self.config.get("poll_seconds", .1))))

    def _sensor_snapshot(self):
        """Read only the current motion-safety inputs.

        The control loop runs at up to 20 Hz and never consumes diagnostic
        histories or TF lookups.  Keeping those out of the motion path avoids
        copying hundreds of camera headers while the robot is moving.
        """
        return self.ros.sensor_snapshot(include_transforms=False, include_histories=False)

    def _development_motion(self):
        value = self.config.get("development_motion") or {}
        return value if value.get("enabled") is True else None

    def _track_perception(self, lock_context):
        lock_context = copy.deepcopy(lock_context)
        if self._development_motion():
            return self.perception.track(lock_context, development=True)
        return self.perception.track(lock_context)

    def arrival_contract(self, stop_distance_m=None):
        """Expose the execution setting separately from the project's acceptance goal.

        Factory StopHold and image-edge rules are separate from the follow point.
        This reports their deployed settings, not a measured physical arrival.
        """
        distance = self.config.get("stop_distance_m", 1.2) if stop_distance_m is None else stop_distance_m
        tolerance = self.config.get("range_tolerance_m", .2)
        contract = copy.deepcopy(self.config.get("arrival_contract") or {})
        target = contract.get("target_distance_m", .8)
        target_tolerance = contract.get("target_tolerance_m", .2)
        actual_range = [round(distance - tolerance, 6), round(distance + tolerance, 6)]
        target_range = [round(target - target_tolerance, 6), round(target + target_tolerance, 6)]
        reasons = []
        if actual_range[0] < target_range[0] or actual_range[1] > target_range[1]:
            reasons.append("configured_arrival_range_outside_target")
        vendor_distance = contract.get("vendor_stop_hold_distance_m")
        if finite(vendor_distance) and not target_range[0] <= vendor_distance <= target_range[1]:
            reasons.append("vendor_stop_hold_outside_target")
        if contract.get("vendor_head_buffer_stop_enabled") is True:
            reasons.append("vendor_head_buffer_may_stop_early")
        return {**contract, "configured_stop_distance_m": distance,
                "configured_range_m": actual_range, "target_distance_m": target,
                "target_range_m": target_range, "target_contract_compatible": not reasons,
                "mismatch_reasons": reasons, "evidence_scope": "configuration_only"}

    def start(self, utterance, stop_distance_m=None, client_request_id=None, reason=None, actor="unknown",
              *, vendor_head_search=None):
        if not isinstance(utterance, dict) or not utterance:
            raise ApproachError("utterance_required", "A captured utterance or explicit target context is required", 422)
        if stop_distance_m is None:
            stop_distance_m = self.config.get("stop_distance_m", 1.2)
        if not finite(stop_distance_m) or not .3 <= stop_distance_m <= 2:
            raise ApproachError("invalid_stop_distance", "Stop distance must be within 0.3 to 2.0 metres", 422)
        request_id = str(client_request_id or uuid.uuid4())
        fingerprint = hashlib.sha256(json.dumps({"utterance": utterance, "distance": stop_distance_m},
            sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()
        with self.lock:
            if request_id in self.requests:
                previous, expected = self.requests[request_id]
                if expected != fingerprint:
                    raise ApproachError("idempotency_conflict", "This request id belongs to different approach parameters")
                return self.snapshot(previous)
            if self.closed:
                raise ApproachError("controller_closed", "Approach controller is closed", 503)
            previous = self.operations.get(self.current_id)
            if previous and previous["state"] not in TERMINAL:
                raise ApproachError("approach_busy", "An approach operation is already active")
            now, identifier = self.clock(), uuid.uuid4().hex
            retry_seconds = max(0., min(15., float(self.config.get("acquisition_retry_seconds", 8.))))
            op = {"operation_id": identifier, "client_request_id": request_id, "state": "acquiring",
                  "accepted": False, "started": False, "completion_confirmed": False,
                  "physical_stop_confirmed": False, "reason": None, "actor": str(actor),
                  "request_reason": str(reason or "approach requested"), "stop_distance_m": float(stop_distance_m),
                  "range_tolerance_m": float(self.config.get("range_tolerance_m", .2)),
                  "arrival_contract": self.arrival_contract(stop_distance_m),
                  "created_mono": now, "updated_mono": now, "utterance": copy.deepcopy(utterance),
                  "target": None, "session_id": None, "distance_travelled_m": 0., "travel_upper_bound_m": 0.,
                  "distance_travelled_scope": "fresh odometry samples observed while approaching",
                  "travel_limit_method": None, "events": [], "errors": [], "_range": deque(maxlen=30),
                  "_lock_context": None, "_target_key": None, "_cancel_requested": False,
                  "_fullplan_probe": False, "_native_target_deadline": None,
                  "_odom_fallback_reported": False,
                  "_session_attempted": False, "_start_inflight": False, "_stop_generation": 0,
                  "_preparation_attempted": False, "_preparation_inflight": False, "_preparation_id": None,
                  "_vendor_head_search": copy.deepcopy(vendor_head_search),
                  "head_search": {key: copy.deepcopy(vendor_head_search[key]) for key in (
                      "completed", "person_observed", "reason", "feedback", "stop_confirmed",
                      "head_after", "started_mono", "completed_mono", "elapsed_ms", "evidence_source", "sweep",
                      "visual_evidence", "vendor_started", "timings", "post_stop_correction", "visual_checks",
                      "current_view_correction")
                      if isinstance(vendor_head_search, dict) and key in vendor_head_search},
                  "_acquire_retry_deadline": now + retry_seconds,
                  "_last_vehicle_sequence": None,
                  "acquire_retries": 0, "last_acquire_retry_reason": None,
                  "preparation_stop_state": "not_requested",
                  "_odom": None, "_desired_terminal": None}
            self.operations[identifier] = op
            self.current_id = identifier
            self.requests[request_id] = (identifier, fingerprint)
            while len(self.operations) > 50:
                old_id, old = self.operations.popitem(last=False)
                self.requests.pop(old["client_request_id"], None)
            if self.stop_fault:
                self._finish(op, "blocked", "previous_stop_unconfirmed")
                return self.snapshot(identifier)
        try:
            sensors = self._sensor_snapshot()
            failure = self._safety(sensors)
            if failure:
                with self.lock:
                    op["blocking_reasons"] = failure
                    self._finish(op, "blocked", failure[0])
                return self.snapshot(identifier)
            if self._external_full_business(sensors):
                with self.lock:
                    op["blocking_reasons"] = ["native_session_busy"]
                    self._finish(op, "blocked", "native_session_busy")
                return self.snapshot(identifier)
            status_method = getattr(self.perception, "status", None)
            perception_status = status_method() if callable(status_method) else {}
            development = self._development_motion()
            if callable(status_method) and perception_status.get("motion_authorized") is not True and not development:
                with self.lock:
                    op["blocking_reasons"] = ["perception_profile_motion_not_authorized"]
                    op["perception_status"] = copy.deepcopy(perception_status)
                    self._finish(op, "blocked", "perception_profile_motion_not_authorized")
                return self.snapshot(identifier)
            missing = perception_status.get("missing_calibration") or []
            if missing and not development:
                with self.lock:
                    op["blocking_reasons"] = copy.deepcopy(missing)
                    op["perception_status"] = copy.deepcopy(perception_status)
                    self._finish(op, "blocked", missing[0])
                return self.snapshot(identifier)
            odom = self._odom(sensors)
            speed = self._travel_speed_bound()
            if odom is None and speed is None:
                with self.lock:
                    self._finish(op, "blocked", "travel_limit_evidence_unavailable")
                return self.snapshot(identifier)
            with self.lock:
                op["_odom"] = odom
                op["_last_vehicle_sequence"] = sensors["vehicle"]["sequence"]
                op["_speed_bound"] = speed
                if speed is not None:
                    op["travel_limit_method"] = ("vendor_config_time_upper_bound"
                                                 if development else "verified_speed_time_upper_bound")
                else:
                    op["travel_limit_method"] = "fresh_odometry"
                op["motion_profile_evidence"] = copy.deepcopy(self.config.get("motion_profile_evidence"))
                op["execution_scope"] = (development or {}).get("scope", "verified")
                op["perception_mode"] = (development or {}).get("perception_mode", "strict")
                op["backend"] = (development or {}).get("backend", "vendor_fullplan")
                op["accepted"] = True
        except Exception as error:
            with self.lock:
                op["errors"].append(str(error))
                self._finish(op, "blocked", "preflight_unavailable")
            return self.snapshot(identifier)
        if self.auto_run:
            self._ensure_worker()
        return self.snapshot(identifier)

    def snapshot(self, operation_id=None):
        with self.lock:
            identifier = operation_id or self.current_id
            if identifier is None:
                return {"state": "idle", "active": False, "started": False, "completion_confirmed": False,
                        "arrival_contract": self.arrival_contract(),
                        "travel_limit_fallback_verified": self._verified_speed() is not None,
                        "travel_limit_fallback_available": self._travel_speed_bound() is not None,
                        "motion_profile_evidence": copy.deepcopy(self.config.get("motion_profile_evidence"))}
            if identifier not in self.operations:
                raise ApproachError("operation_not_found", "Approach operation does not exist", 404)
            result = copy.deepcopy({key: value for key, value in self.operations[identifier].items() if not key.startswith("_")})
            result["active"] = result["state"] not in TERMINAL
            result["outcome"] = result["state"] if not result["active"] else None
            result["elapsed_seconds"] = max(0, self.clock() - result["created_mono"])
            result["target_distance_is_exact"] = False
            result["travel_limit_fallback_verified"] = self._verified_speed() is not None
            result["travel_limit_fallback_available"] = self._travel_speed_bound() is not None
            result.setdefault("motion_profile_evidence", copy.deepcopy(self.config.get("motion_profile_evidence")))
            return result

    def _event(self, op, name, **fields):
        op["updated_mono"] = self.clock()
        op["events"].append({"at_mono": self.clock(), "event": name, **fields})
        op["events"] = op["events"][-40:]

    def _finish(self, op, state, reason):
        op.update(state=state, reason=reason, completion_confirmed=state == "arrived")
        self._event(op, "terminal", state=state, reason=reason)

    def _verified_speed(self):
        speed = self.config.get("verified_max_speed_m_s")
        evidence = self.config.get("motion_profile_evidence")
        # A vendor planner setting is not, by itself, proof of the robot's
        # physical worst-case speed.  The time-based travel fallback is only
        # safe after an independently versioned bound has been verified.
        verified = (isinstance(evidence, dict) and evidence.get("verified") is True
                    and isinstance(evidence.get("evidence_id"), str)
                    and bool(evidence["evidence_id"].strip()))
        return float(speed) if finite(speed) and 0 < speed <= 1 and verified else None

    def _travel_speed_bound(self):
        verified = self._verified_speed()
        if verified is not None:
            return verified
        speed = self.config.get("verified_max_speed_m_s")
        evidence = self.config.get("motion_profile_evidence")
        development_bound = (self._development_motion() is not None and isinstance(evidence, dict)
                             and bool(evidence.get("source")) and evidence.get("profile") == "native-wheel-FullPlan")
        return float(speed) if finite(speed) and 0 < speed <= 1 and development_bound else None

    def _safety(self, sensors):
        reasons = []
        if self.ros.status().get("ros_online") is not True:
            reasons.append("ros_unavailable")
        business, scan, vehicle = (sensors.get(key, {}) for key in ("business", "scan", "vehicle"))
        if not fresh(business.get("received_age_ms"), self.config.get("business_max_age_ms", 3000)):
            reasons.append("business_state_unavailable")
        if business.get("is_on_charger") not in (0, False) or business.get("is_charging") not in (0, False):
            reasons.append("charging_or_charger_state_unverified")
        if business.get("is_on_car") not in (1, True):
            reasons.append("not_on_vehicle")
        if business.get("is_lift") not in (None, 0, False):
            reasons.append("robot_lifted")
        scan_max_age = self.config.get("scan_max_age_ms", self.config.get("sensor_max_age_ms", 700))
        if (scan.get("timestamp_valid") is not True or not fresh(scan.get("age_ms"), scan_max_age)
                or scan.get("valid_count", 0) <= 0):
            reasons.append("scan_unavailable")
        if (not fresh(vehicle.get("received_age_ms"), self.config.get("sensor_max_age_ms", 700))
                or not isinstance(vehicle.get("sequence"), int) or isinstance(vehicle.get("sequence"), bool)
                or not all(finite(vehicle.get(key)) for key in ("left_speed_raw", "right_speed_raw"))):
            reasons.append("vehicle_feedback_unavailable")
        if vehicle.get("left_fault") not in (0, False) or vehicle.get("right_fault") not in (0, False):
            reasons.append("vehicle_fault_unverified")
        return reasons

    def _odom(self, sensors):
        item = sensors.get("odometry") or sensors.get("odom") or {}
        position = item.get("position")
        if (item.get("timestamp_valid") is not True or not fresh(item.get("age_ms"), self.config.get("sensor_max_age_ms", 700))
                or not item.get("frame_id") or not isinstance(item.get("sequence"), int)
                or not isinstance(position, (list, tuple)) or len(position) < 2 or not all(finite(x) for x in position[:2])):
            return None
        return {"position": tuple(position[:2]), "frame_id": item["frame_id"], "sequence": item["sequence"]}

    def _external_full_business(self, sensors):
        # Before our start request, a fresh active business state belongs to an existing Full session.
        # A terminal Action goal does not prove its vendor-owned behaviour has stopped.
        business = sensors.get("business") or {}
        return (fresh(business.get("received_age_ms"), self.config.get("business_max_age_ms", 3000))
                and business.get("in_audio_track") in (1, True))

    def _target(self, op, observation, acquire=False):
        development = self._development_motion() or {}
        if not isinstance(observation, dict) or observation.get("available") is not True:
            if (not acquire and op.get("_fullplan_probe")
                    and finite(op.get("_native_target_deadline"))
                    and self.clock() < op["_native_target_deadline"]):
                return None
            return (observation or {}).get("reason", "target_unavailable") if isinstance(observation, dict) else "target_unavailable"
        if observation.get("target_lock_verified") is not True:
            return "speaker_target_lock_unverified"
        if observation.get("native_target_lock_verified") is not True:
            probe_requested = (observation.get("fullplan_probe_start") is True
                               and isinstance(self._development_motion(), dict)
                               and self._development_motion().get(
                                   "allow_fullplan_target_acquisition_probe") is True)
            probe = False
            if acquire and probe_requested:
                probe = True
                op["_fullplan_probe"] = True
                op["fullplan_probe_start"] = True
            elif (not acquire and op.get("_fullplan_probe")
                  and ((finite(op.get("_native_target_deadline"))
                        and self.clock() < op["_native_target_deadline"])
                       or development.get("allow_visual_lidar_runtime_lock") is True)):
                probe = True
            if probe:
                pass
            else:
                # Preserve the producer's concrete failure so acquisition can
                # distinguish a short startup gap from contradictory geometry.
                native_reason = (observation.get("native_target_evidence") or {}).get("reason")
                if isinstance(native_reason, str) and native_reason:
                    return native_reason
                return "native_target_lock_unverified"
        target = observation.get("target") or {}
        epoch = target.get("epoch", target.get("tracking_epoch"))
        key = (target.get("track_id"), epoch)
        if key[0] is None or not epoch:
            return "target_identity_unavailable"
        reassociated = (not acquire and key != op["_target_key"]
            and observation.get("reassociated") is True
            and development.get("allow_unique_track_reassociation") is True
            and op["_target_key"] is not None and key[1] == op["_target_key"][1]
            and isinstance(op.get("_lock_context"), dict)
            and (observation.get("lock_context") or {}).get("association_evidence_id") ==
                op["_lock_context"].get("association_evidence_id"))
        if not acquire and key != op["_target_key"] and not reassociated:
            return "target_identity_changed"
        if (not fresh(target.get("age_ms"), self.config.get("target_max_age_ms", 700))
                or target.get("range_verified") is not True or not finite(target.get("distance_m"))
                or target["distance_m"] <= 0 or target.get("sequence") is None):
            return "target_range_unavailable"
        if not isinstance(observation.get("lock_context"), dict):
            return "target_lock_context_missing"
        if acquire:
            op["_target_key"], op["_lock_context"] = key, copy.deepcopy(observation["lock_context"])
        else:
            renewed = observation["lock_context"]
            identity_fields = ("association_evidence_id", "epoch", "tracking_epoch") if reassociated else (
                "association_evidence_id", "track_id", "epoch", "tracking_epoch")
            if any(name in op["_lock_context"] and renewed.get(name) != op["_lock_context"][name]
                   for name in identity_fields):
                return "target_lock_context_changed"
            if reassociated:
                previous = op["_target_key"]
                op["_target_key"] = key
                self._event(op, "unique_target_reassociated", previous_track_id=previous[0],
                            track_id=key[0], tracking_epoch=key[1])
            op["_lock_context"] = copy.deepcopy(renewed)
        op["target"] = copy.deepcopy(target)
        op["native_target_evidence"] = copy.deepcopy(observation.get("native_target_evidence"))
        if not op["_range"] or op["_range"][-1][1] != target["sequence"]:
            op["_range"].append((self.clock(), target["sequence"], target["distance_m"]))
        return None

    def _in_range(self, op):
        target = op.get("target") or {}
        return finite(target.get("distance_m")) and abs(target["distance_m"] - op["stop_distance_m"]) <= op["range_tolerance_m"]

    def _range_stable(self, op):
        samples = list(op["_range"])
        if len(samples) < self.config.get("range_min_samples", 3):
            return False
        window = float(self.config.get("range_stable_seconds", .5))
        recent = [sample for sample in samples if samples[-1][0] - sample[0] <= window + self.interval * 2]
        return (len(recent) >= self.config.get("range_min_samples", 3)
                and recent[-1][0] - recent[0][0] >= window
                and max(x[2] for x in recent) - min(x[2] for x in recent) <= self.config.get("range_stable_spread_m", .15)
                and self._in_range(op))

    def _ensure_worker(self):
        with self.lock:
            if self.worker and self.worker.is_alive():
                return
            self.worker = threading.Thread(target=self._loop, daemon=True, name="m1-approach-controller")
            self.worker.start()

    def _loop(self):
        while not self.stop_event.is_set():
            self.tick()
            self.stop_event.wait(self.interval)

    def tick(self):
        if not self.tick_lock.acquire(blocking=False):
            return
        try:
            with self.lock:
                op = self.operations.get(self.current_id)
                if op is None or op["state"] in TERMINAL:
                    return
                state = op["state"]
            if state == "warming":
                if self.clock() >= op["_warm_until"]:
                    with self.lock:
                        if op["state"] == "warming":
                            op["state"] = "acquiring"
                    self._acquire(op)
            elif state == "acquiring":
                self._acquire(op)
            elif state == "approaching":
                self._approaching(op)
            elif state == "stopping":
                self._settle(op)
        except Exception as error:
            with self.lock:
                op = self.operations.get(self.current_id)
                if op and op["state"] not in TERMINAL:
                    op["errors"].append(str(error))
            if op and op["state"] not in TERMINAL:
                self._request_stop(op, "provider_error", "failed")
        finally:
            self.tick_lock.release()

    def _acquire(self, op):
        initial_sensors = self._sensor_snapshot()
        preflight = self._safety(initial_sensors)
        with self.lock:
            op["_last_vehicle_sequence"] = (initial_sensors.get("vehicle") or {}).get("sequence", op["_last_vehicle_sequence"])
        if preflight:
            if self._retry_acquisition(op, preflight):
                return
            self._block(op, preflight[0])
            return
        if self._external_full_business(initial_sensors):
            self._block(op, "native_session_busy")
            return
        native_before = self.session.snapshot()
        if any(native_before.get(key) is True for key in ("active", "pending_start", "acceptance_outstanding", "cleanup_pending", "external_full_active")):
            self._block(op, "native_session_busy")
            return
        if (native_before.get("preparation") or {}).get("pending") is True:
            self._block(op, "perception_preparation_pending")
            return
        if not self._prepare(op):
            return
        development = self._development_motion()
        observation = (self.perception.prelock_call(
                           copy.deepcopy(op["utterance"]),
                           vendor_head_search=copy.deepcopy(op["_vendor_head_search"]))
                       if development else self.perception.acquire(copy.deepcopy(op["utterance"])))
        sensors = self._sensor_snapshot()
        preflight = self._safety(sensors)
        native_before = self.session.snapshot()
        with self.lock:
            if op["state"] != "acquiring":
                return
            diagnostic = observation if isinstance(observation, dict) else {}
            op["call_event_id"] = diagnostic.get("call_event_id", op.get("call_event_id"))
            op["prelock_diagnostics"] = {key: copy.deepcopy(diagnostic[key]) for key in (
                "status", "reason", "blocking_reasons", "direction", "native_target_evidence")
                if key in diagnostic}
            if preflight:
                failure = preflight[0]
            elif self._external_full_business(sensors):
                failure = "native_session_busy"
            elif any(native_before.get(key) is True for key in ("active", "pending_start", "acceptance_outstanding", "cleanup_pending", "external_full_active")):
                failure = "native_session_busy"
            else:
                failure = self._target(op, observation, acquire=True)
            if not failure and op["target"]["distance_m"] < self.config.get("minimum_clearance_m", .65):
                failure = "target_too_close"
        if failure:
            if self._retry_acquisition(op, [failure]):
                return
            self._block(op, failure)
            return
        with self.action_lock:
            with self.lock:
                if op["state"] != "acquiring" or op["_cancel_requested"]:
                    return
                op["state"], op["_session_attempted"] = "starting", True
                op["_start_inflight"] = True
                op["started_mono"] = self.clock()
            error = None
            try:
                result = self.session.start_interaction(timeout=2)
            except Exception as failure:
                result, error = {}, failure
            try:
                status = self.session.snapshot()
            except Exception as failure:
                status, error = {}, error or failure
            with self.lock:
                op["session_id"] = (result or {}).get("session_id") or status.get("session_id")
                accepted = (result or {}).get("start_accepted", status.get("start_accepted")) is True
                op["started"] = accepted
                op["_start_inflight"] = False
                cancelled = op["_cancel_requested"] or op["state"] == "stopping"
                if error:
                    op["errors"].append(str(error))
                if accepted and op["session_id"] and not cancelled and error is None:
                    if op.get("_fullplan_probe"):
                        grace = float((self._development_motion() or {}).get(
                            "target_acquisition_grace_seconds", 2.))
                        op["_native_target_deadline"] = self.clock()+max(.5, min(3., grace))
                        op["native_target_deadline_mono"] = op["_native_target_deadline"]
                    op["state"] = "approaching"
                    self._event(op, "native_session_started", session_id=op["session_id"])
                    return
        self._request_stop(op, "cancelled" if cancelled else "native_start_unconfirmed",
                           "cancelled" if cancelled else "failed", force=cancelled)

    def _retry_acquisition(self, op, reasons):
        """Keep a prepared, stationary operation alive across brief sensor gaps."""
        # Capture sources publish independently.  These reasons describe a
        # transient absence of a synchronized pair, not a contradictory
        # target, so keep the robot stationary and retry within the same
        # bounded acquisition deadline.
        retryable = {"scan_unavailable", "lidar_stale", "vision_stale", "head_pose_stale",
                     "sensor_time_mismatch", "range_history_unavailable",
                     "fresh_post_aim_observation_unavailable", "head_pose_window_uncovered",
                     "fullplan_probe_observation_stale",
                     # The vendor producer is enabled immediately before
                     # prelock and may need several detector frames before a
                     # finite polar target appears. Keep it owned and the base
                     # stationary within the existing bounded deadline.
                     "native_target_unavailable"}
        reasons = [str(reason) for reason in reasons if reason]
        if not reasons or any(reason not in retryable for reason in reasons):
            return False
        with self.lock:
            if op["state"] != "acquiring" or self.clock() >= op["_acquire_retry_deadline"]:
                return False
            op["acquire_retries"] += 1
            op["last_acquire_retry_reason"] = reasons[0]
            self._event(op, "acquire_retry", reason=reasons[0], attempt=op["acquire_retries"])
        return True

    def _prepare(self, op):
        method = getattr(self.session, "prepare_perception", None)
        with self.lock:
            if op["state"] != "acquiring":
                return False
            if op["_preparation_attempted"] or not callable(method):
                return True
        status_method = getattr(self.perception, "status", None)
        profile = status_method() if callable(status_method) else {}
        if profile.get("profile_error") or (profile.get("missing_calibration") and not self._development_motion()):
            return True  # acquire supplies the precise calibration failure without warming unused perception.
        with self.lock:
            if op["state"] != "acquiring":
                return False
            op["_preparation_attempted"], op["_preparation_inflight"] = True, True
        try:
            receipt = method(timeout=2)
            with self.lock:
                op["preparation_receipt"] = receipt
                preparation = receipt.get("preparation") or {}
                owned = receipt.get("preparation_owned", preparation.get("owned")) is True
                if owned:
                    identifier = receipt.get("preparation_id") or preparation.get("id")
                    if not identifier:
                        raise ApproachError("preparation_identity_unavailable", "Owned perception preparation has no token")
                    op["_preparation_id"] = identifier
                    op["preparation_id"] = identifier
                    op["preparation_stop_state"] = "owned"
        finally:
            with self.lock:
                op["_preparation_inflight"] = False
        with self.lock:
            cancelled = op["state"] != "acquiring" or op["_cancel_requested"]
            warmup = max(0, min(2, float(self.config.get("perception_warmup_seconds", .3))))
            if not cancelled and warmup:
                op["state"], op["_warm_until"] = "warming", self.clock() + warmup
                return False
        if cancelled:
            self._request_stop(op, "cancelled during perception preparation", "cancelled", force=True)
            return False
        return True

    def _release_preparation(self, op):
        with self.lock:
            identifier = op["_preparation_id"]
            if identifier is None:
                return
            op["preparation_stop_state"] = "pending"
        try:
            receipt = self.session.stop_preparation(timeout=2, preparation_id=identifier)
            preparation = receipt.get("preparation") or {}
            current = receipt.get("preparation_id") or preparation.get("id")
            owned = receipt.get("preparation_owned", preparation.get("owned")) is True
            released = not owned or current != identifier
            with self.lock:
                op["preparation_stop_receipt"] = receipt
                op["preparation_stop_state"] = "acknowledged" if released else "failed"
                if released:
                    op["_preparation_id"] = None
                elif op["state"] == "stopping":
                    op["_desired_terminal"], op["reason"] = "failed", "preparation_stop_unconfirmed"
        except Exception as error:
            with self.lock:
                op["errors"].append(str(error))
                op["preparation_stop_state"] = "failed"
                if op["state"] == "stopping":
                    op["_desired_terminal"], op["reason"] = "failed", "preparation_stop_failed"

    def _block(self, op, reason):
        self._release_preparation(op)
        with self.lock:
            if op["state"] in ("acquiring", "warming"):
                self._finish(op, "blocked", reason)

    def _approaching(self, op):
        sensors = self._sensor_snapshot()
        with self.lock:
            op["_last_vehicle_sequence"] = (sensors.get("vehicle") or {}).get("sequence", op["_last_vehicle_sequence"])
        failure = self._safety(sensors)
        if failure:
            # Keep the triggering inputs: a terminal reason alone cannot
            # distinguish a lost stream, delayed receipt, or a bad header clock.
            with self.lock:
                op["failure_sensors"] = {name: {key: copy.deepcopy(value)
                    for key, value in (sensors.get(name) or {}).items()
                    if key in {"sequence", "timestamp_valid", "timestamp_source", "header_stamp_seconds",
                               "received_mono", "captured_mono", "age_ms", "received_age_ms",
                               "valid_count", "left_speed_raw", "right_speed_raw", "frame_id"}}
                    for name in ("scan", "vehicle", "odometry")}
                op["failure_sensor_limits"] = {
                    "scan_max_age_ms": self.config.get("scan_max_age_ms", self.config.get("sensor_max_age_ms", 700)),
                    "sensor_max_age_ms": self.config.get("sensor_max_age_ms", 700)}
            self._request_stop(op, failure[0], "failed")
            return
        elapsed = self.clock() - op["started_mono"]
        if elapsed > self.config.get("max_duration_seconds", 20):
            self._request_stop(op, "approach_timeout", "failed")
            return
        odom = self._odom(sensors)
        allow_time_bound = (self._development_motion() or {}).get(
            "allow_time_bound_without_odom") is True and op.get("_speed_bound") is not None
        if (odom is None and (op["_odom"] is not None
                or elapsed > self.config.get("odom_startup_grace_seconds", 2))):
            if not allow_time_bound:
                self._request_stop(op, "odometry_unavailable", "failed")
                return
            with self.lock:
                if not op.get("_odom_fallback_reported"):
                    op["_odom_fallback_reported"] = True
                    op["distance_travelled_scope"] = "vendor configured speed multiplied by elapsed FullPlan time"
                    self._event(op, "odometry_time_bound_fallback")
        with self.lock:
            if odom is not None:
                previous = op["_odom"]
                if previous and odom["frame_id"] != previous["frame_id"]:
                    self._request_stop(op, "odometry_frame_changed", "failed")
                    return
                if previous and odom["sequence"] != previous["sequence"]:
                    distance = math.dist(odom["position"], previous["position"])
                    if distance > self.config.get("max_odom_step_m", 1):
                        self._request_stop(op, "odometry_discontinuity", "failed")
                        return
                    op["distance_travelled_m"] += distance
                op["_odom"] = odom
            speed = op.get("_speed_bound")
            op["travel_upper_bound_m"] = elapsed * speed if speed is not None else op["distance_travelled_m"]
        if max(op["distance_travelled_m"], op["travel_upper_bound_m"]) >= self.config.get("max_distance_m", 2):
            self._request_stop(op, "approach_distance_limit", "failed")
            return
        observation = self._track_perception(op["_lock_context"])
        with self.lock:
            if op["state"] != "approaching":
                return
            target_failure = self._target(op, observation)
        if target_failure:
            self._request_stop(op, target_failure, "failed")
            return
        if op["target"]["distance_m"] < self.config.get("minimum_clearance_m", .65):
            self._request_stop(op, "target_too_close", "failed", emergency=True)
            return
        native = self.session.snapshot()
        if native.get("session_id") != op["session_id"]:
            self._request_stop(op, "native_session_changed", "failed")
            return
        feedback = native.get("feedback_code", native.get("feedback"))
        with self.lock:
            if op["state"] != "approaching":
                return
            op["native_feedback"] = feedback
        if feedback == 12 or native.get("execution_state") == "target_not_found":
            self._request_stop(op, "native_target_not_found", "failed")
        elif feedback == 11 or self._in_range(op):
            self._request_stop(op, "arrival_candidate", "arrived")
        elif native.get("last_error") or native.get("execution_state") == "error":
            self._request_stop(op, "native_session_error", "failed")

    def _request_stop(self, op, reason, desired, emergency=False, force=False):
        with self.lock:
            if op["state"] in TERMINAL:
                return
            if op["state"] == "stopping":
                if desired == "cancelled":
                    op.update(_desired_terminal=desired, reason=reason)
                if not force:
                    return
            op.update(state="stopping", reason=reason, _desired_terminal=desired,
                      stop_requested_mono=self.clock(), stop_baseline_sequence=op["_last_vehicle_sequence"])
            op["_range"].clear()
            self._event(op, "stop_requested", reason=reason)
            op["_stop_generation"] += 1
            generation = op["_stop_generation"]
            op["native_stop_state"] = "pending" if op["_session_attempted"] else "not_started"
            op["motion_stop_state"] = "pending"
        # Independent transports: a slow native Stop action must not delay MOTION_STOP.
        jobs = [("motion", lambda: self.motion.stop(reason=f"approach {op['operation_id']}: {reason}",
                 actor="approach-controller", client_request_id=f"approach-stop-{op['operation_id']}-{generation}"))]
        if op["_session_attempted"]:
            jobs.append(("native", lambda: self.session.stop_interaction(timeout=2)))
        dispatched = []
        for kind, callback in jobs:
            event = threading.Event()
            thread = threading.Thread(target=self._stop_job, args=(op, generation, kind, callback, event),
                                      daemon=True, name=f"m1-approach-{kind}-stop")
            with self.lock:
                self.stop_threads.add(thread)
            thread.start()
            dispatched.append(event)
        for event in dispatched:
            event.wait(.05)  # Dispatch only; never wait for either transport's acknowledgment.
        if emergency:
            self._emergency(op, reason)

    def _stop_job(self, op, generation, kind, callback, dispatched):
        try:
            dispatched.set()
            receipt = callback()
            failed = not isinstance(receipt, dict) or (kind == "motion" and receipt.get("accepted") is not True)
            with self.lock:
                if generation == op["_stop_generation"]:
                    op[f"{kind}_stop_receipt"] = receipt
                    op[f"{kind}_stop_state"] = "failed" if failed else "acknowledged"
                    if failed and op["state"] not in TERMINAL:
                        op["_desired_terminal"], op["reason"] = "failed", f"{kind}_stop_failed"
                else:
                    self._event(op, "superseded_stop_receipt", kind=kind, generation=generation)
        except Exception as error:
            with self.lock:
                op["errors"].append(str(error))
                if generation == op["_stop_generation"]:
                    op[f"{kind}_stop_state"] = "failed"
                    if op["state"] not in TERMINAL:
                        op["_desired_terminal"], op["reason"] = "failed", f"{kind}_stop_failed"
        finally:
            with self.lock:
                self.stop_threads.discard(threading.current_thread())

    def _emergency(self, op, reason):
        with self.lock:
            if op.get("_emergency_requested"):
                return
            op["_emergency_requested"] = True
        try:
            receipt = self.motion.emergency_stop(reason=reason, actor="approach-controller")
            with self.lock:
                op["emergency_receipt"] = receipt
        except Exception as error:
            with self.lock:
                op["errors"].append(str(error))

    def _settle(self, op):
        if op["_desired_terminal"] == "arrived":
            try:
                preflight = self._safety(self._sensor_snapshot())
                observation = self._track_perception(op["_lock_context"])
            except Exception as error:
                preflight, observation = ["provider_error"], None
                with self.lock:
                    op["errors"].append(str(error))
            with self.lock:
                failure = preflight[0] if preflight else self._target(op, observation)
                if failure and op["_desired_terminal"] == "arrived":
                    op["_desired_terminal"], op["reason"] = "failed", failure
        try:
            native = self.session.snapshot()
        except Exception as error:
            native = {}
            with self.lock:
                op["errors"].append(str(error))
        same_session = native.get("session_id") == op.get("session_id")
        session_stopped = not op["_session_attempted"] or (same_session and native.get("stop_confirmed") is True
                           and native.get("active") is not True and native.get("pending_start") is not True
                           and native.get("acceptance_outstanding") is not True and native.get("cleanup_pending") is not True)
        try:
            physical = self.ros.fresh_stopped(op["stop_baseline_sequence"], since_mono=op["stop_requested_mono"])
        except Exception as error:
            physical = {"confirmed": False, "stopped": False, "reason": "feedback_provider_error"}
            with self.lock:
                op["errors"].append(str(error))
        if session_stopped and physical.get("confirmed") is True and physical.get("stopped") is True:
            with self.lock:
                release = op["_preparation_id"] is not None and op["preparation_stop_state"] == "owned" and not op["_preparation_inflight"]
                if release:
                    op["preparation_stop_state"] = "pending"
            if release:
                thread = threading.Thread(target=self._release_preparation, args=(op,), daemon=True,
                                          name="m1-approach-preparation-release")
                thread.start()
        with self.lock:
            op["stop_observation"], op["native_stop_confirmed"] = copy.deepcopy(physical), session_stopped
            physically_stopped = physical.get("confirmed") is True and physical.get("stopped") is True
            op["physical_stop_confirmed"] = physically_stopped
            if session_stopped and physically_stopped:
                op.setdefault("_motion_stopped_mono", self.clock())
            speed = op.get("_speed_bound")
            if speed is not None and "started_mono" in op:
                end = op.get("_motion_stopped_mono", self.clock())
                op["travel_upper_bound_m"] = max(op["travel_upper_bound_m"], max(0, end-op["started_mono"])*speed)
            budget_unconfirmed = (not (session_stopped and physically_stopped)
                                  and op["travel_upper_bound_m"] >= self.config.get("max_distance_m", 2))
            stop_io_finished = (op.get("native_stop_state") in ("acknowledged", "not_started", "failed")
                                and op.get("motion_stop_state") in ("acknowledged", "failed")
                                and op.get("preparation_stop_state") in ("acknowledged", "not_requested", "failed")
                                and not op["_start_inflight"] and not op["_preparation_inflight"])
            if session_stopped and physically_stopped and stop_io_finished:
                desired = op["_desired_terminal"]
                if desired != "arrived" or self._range_stable(op):
                    self._finish(op, desired, None if desired == "arrived" else op["reason"])
                    return
            timed_out = self.clock() - op["stop_requested_mono"] > self.config.get("stop_timeout_seconds", 4)
            if timed_out:
                if session_stopped and physically_stopped and stop_io_finished:
                    self._finish(op, "failed", "arrival_range_unconfirmed")
                else:
                    self.stop_fault = True
                    self._finish(op, "stop_unconfirmed", "physical_stop_unconfirmed")
        if timed_out and self.stop_fault:
            self._emergency(op, "approach physical stop or final range unconfirmed")
        elif budget_unconfirmed:
            self._emergency(op, "approach travel budget exceeded before stop was confirmed")

    def cancel(self, reason="cancel requested", operation_id=None, wait=False):
        with self.lock:
            identifier = operation_id or self.current_id
            if identifier is None:
                return self.snapshot()
            if identifier not in self.operations:
                raise ApproachError("operation_not_found", "Approach operation does not exist", 404)
            op = self.operations[identifier]
            if op["state"] in TERMINAL:
                return self.snapshot(identifier)
            op["_cancel_requested"] = True
        self._request_stop(op, str(reason), "cancelled")
        if wait:
            deadline = time.monotonic() + self.config.get("stop_timeout_seconds", 4) + .5
            while time.monotonic() < deadline and self.snapshot(identifier)["active"]:
                self.tick()
                time.sleep(self.interval)
        return self.snapshot(identifier)

    def close(self):
        with self.lock:
            self.closed = True
        result = self.cancel("approach controller closing", wait=True)
        self.stop_event.set()
        if self.worker and self.worker is not threading.current_thread():
            self.worker.join(timeout=1)
        return result
