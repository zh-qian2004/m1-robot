"""Low-cost passive head gaze driven by fresh external sound bearings."""
from __future__ import annotations

import copy
import json
import logging
import math
import threading
import time
from pathlib import Path


LOG = logging.getLogger("dashboard.sound_gaze")


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def angular_error(first, second):
    return (float(first) - float(second) + 180.0) % 360.0 - 180.0


class SoundGazeController:
    """Turn only the head toward a confirmed, recent front-hemisphere sound."""

    def __init__(self, localization, observe, head_move, playback_reader, control_status,
                 config=None, *, preference_path=None, clock=time.monotonic):
        config = config or {}
        self.localization = localization
        self.observe = observe
        self.head_move = head_move
        self.playback_reader = playback_reader
        self.control_status = control_status
        self.clock = clock
        self.enabled = config.get("enabled", True) is True
        self.interval = max(.1, float(config.get("poll_interval_seconds", .2)))
        self.max_age_ms = min(1500., max(100., float(config.get("max_observation_age_ms", 700))))
        self.target_speaker_min_score = float(config.get("target_speaker_min_score", .45))
        self.confirm_tolerance_deg = min(30., max(5., float(config.get("confirm_tolerance_deg", 15))))
        self.deadband_deg = min(20., max(3., float(config.get("deadband_deg", 10))))
        # 76 degrees spans the complete documented yaw envelope (-38..38).
        # Production uses one absolute target and lets the vendor controller
        # generate the continuous trajectory.  Smaller values remain useful
        # for bounded diagnostic configurations and tests.
        self.max_step_deg = min(76., max(1., float(config.get("max_step_deg", 76))))
        self.min_command_interval = min(2., max(.08, float(config.get("min_command_interval_seconds", .1))))
        self.target_filter_alpha = min(1., max(.05, float(config.get("target_filter_alpha", .35))))
        self.playback_check_interval = min(2., max(.2, float(
            config.get("playback_check_interval_seconds", .5))))
        self.pitch_deg = float(config.get("pitch_command_deg", 25.))
        if not -33 <= self.pitch_deg <= 38:
            raise ValueError("sound gaze pitch must be within head command limits")
        self.lock = threading.RLock()
        self.operations = threading.RLock()
        self.preference_path = Path(preference_path) if preference_path else None
        self.target_speaker_id = None
        if self.preference_path and self.preference_path.is_file():
            try:
                value = json.loads(self.preference_path.read_text(encoding="utf-8"))["speaker_id"]
                if value is not None and not isinstance(value, str):
                    raise ValueError("invalid sound gaze speaker preference")
                self.target_speaker_id = value or None
            except (OSError, ValueError, KeyError, TypeError):
                LOG.warning("Could not read sound gaze preference", exc_info=True)
        self.last_speaker_window_mono = self.clock()
        self.stop_event = threading.Event()
        self.thread = None
        self.head_yields = {}
        self.next_yield_id = 0
        self.state = "disabled" if not self.enabled else "starting"
        self.reason = "config_disabled" if not self.enabled else "startup"
        self.pending = None
        self.last_observation_id = None
        self.last_command_mono = float("-inf")
        self.last_command = None
        self.tracking_target = None
        self.last_playback_check_mono = float("-inf")
        self.last_playback_active = False
        self.last_error = None
        self.metrics = {"polls": 0, "fresh_observations": 0, "confirmed_observations": 0,
                        "commands": 0, "command_errors": 0, "playback_checks": 0}

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name="sound-gaze-policy", daemon=True)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=self.interval + 2.)
        with self.operations:
            self.thread = None

    def set_target_speaker(self, speaker_id):
        with self.operations, self.lock:
            if self.target_speaker_id == speaker_id:
                return self.snapshot()
            if self.preference_path:
                self.preference_path.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.preference_path.with_suffix(".tmp")
                temporary.write_text(json.dumps({"speaker_id": speaker_id}), encoding="utf-8")
                temporary.replace(self.preference_path)
            self.target_speaker_id = speaker_id
            self.last_speaker_window_mono = self.clock()
            self.pending = self.tracking_target = self.last_observation_id = None
            if self.enabled:
                self._set_state("idle", "waiting_for_target_speaker" if speaker_id else "waiting_for_sound")
            return self.snapshot()

    def observe_speaker(self, event):
        with self.operations:
            if (not self.enabled or self.stop_event.is_set() or self.target_speaker_id is None
                    or event.get("type") != "speaker.identity.localized_candidate"
                    or event.get("status") != "candidate"
                    or event.get("speaker_id") != self.target_speaker_id
                    or event.get("audio_timing_source") != "alsa_shared_capture"):
                return
            confidence = event.get("confidence")
            if not finite(confidence) or confidence < self.target_speaker_min_score:
                return
            captured = event.get("audio_end_captured_mono")
            angle = event.get("azimuth_deg")
            identifier = event.get("window_id")
            if (not finite(captured) or captured <= self.last_speaker_window_mono
                    or not finite(angle) or not isinstance(identifier, str) or not identifier):
                return
            now = self.clock()
            age_ms = (now - captured) * 1000
            if not 0 <= age_ms <= self.max_age_ms:
                return
            self.last_speaker_window_mono = captured
            if abs(angle) > 90.:
                self._set_state("blocked", "sound_behind_not_supported")
                return
            self._tick({"id": identifier, "azimuth_deg": angle, "age_ms": age_ms,
                        "source": "localized_speaker", "speaker_id": self.target_speaker_id,
                        "confidence": confidence, "captured_mono": captured})

    def yield_head(self, seconds):
        if finite(seconds) and seconds > 0:
            with self.operations:
                with self.lock:
                    self.next_yield_id += 1
                    token = self.next_yield_id
                    self.head_yields[token] = self.clock() + float(seconds)
                    self.pending = None
                    self.tracking_target = None
                    self.last_observation_id = None
                    return token
        return None

    def release_head(self, token):
        with self.operations:
            with self.lock:
                self.head_yields.pop(token, None)

    def _yielded(self):
        now = self.clock()
        self.head_yields = {token: deadline for token, deadline in self.head_yields.items()
                            if now < deadline}
        return bool(self.head_yields)

    def _set_state(self, state, reason):
        with self.lock:
            self.state, self.reason = state, reason

    def _fresh_sound(self):
        snapshot = self.localization() or {}
        recent = snapshot.get("recent_observation") or {}
        if (recent.get("available") is not True or not finite(recent.get("age_ms"))
                or recent["age_ms"] > self.max_age_ms
                or not finite(recent.get("azimuth_deg"))):
            return None
        angle = float(recent["azimuth_deg"])
        if abs(angle) > 90.:
            self._set_state("blocked", "sound_behind_not_supported")
            return None
        identifier = recent.get("observation_id")
        if not isinstance(identifier, str) or not identifier:
            return None
        return {"id": identifier, "azimuth_deg": angle, "age_ms": float(recent["age_ms"]),
                "quality_score": recent.get("quality_score"), "source": recent.get("source")}

    def _blocked(self, observation, control):
        with self.lock:
            if self._yielded():
                return "other_head_command"
        if control.get("approach_state") in {"starting", "approaching", "stopping"}:
            return "fullplan_starting_or_active"
        fullplan = control.get("fullplan_owner") or {}
        if any(fullplan.get(key) is True for key in (
                "active", "pending_start", "owns_session", "acceptance_outstanding",
                "cleanup_pending", "external_full_active")):
            return "vendor_head_owner"
        owner = control.get("head_owner") or {}
        if any(owner.get(key) for key in ("full_tracking_active", "active", "owns_session", "pending_start")):
            return "vendor_head_owner"
        if observation.get("emergency"):
            return "emergency_stop"
        if observation.get("fall_state") not in (None, 0):
            return "fall_detected"
        command = observation.get("command") or {}
        if command.get("controls_head") and command.get("phase") not in {
                "completed", "timed_out", "vendor_rejected", "connection_failed",
                "state_mismatch", "cancelled", "failed"}:
            return "motion_controls_head"
        age = (observation.get("ages") or {}).get("head")
        if not finite(age) or not 0 <= age <= .5 or not finite(observation.get("head_yaw")):
            return "head_feedback_unavailable"
        return None

    def _tick(self, speaker_sound=None):
        with self.lock:
            self.metrics["polls"] += 1
        if not self.enabled:
            self._set_state("disabled", "config_disabled")
            return
        if self.target_speaker_id is not None and speaker_sound is None:
            if (self.clock() - self.last_speaker_window_mono) * 1000 > self.max_age_ms:
                with self.lock:
                    self.pending = self.tracking_target = None
                self._set_state("idle", "waiting_for_target_speaker")
            return
        sound = speaker_sound if speaker_sound is not None else self._fresh_sound()
        if sound is None:
            with self.lock:
                self.pending = None
                self.tracking_target = None
            if self.reason != "sound_behind_not_supported":
                self._set_state("idle", "waiting_for_sound")
            return
        observation = self.observe() or {}
        control = self.control_status() or {}
        blocked = self._blocked(observation, control)
        if blocked:
            with self.lock:
                if blocked != "head_feedback_unavailable":
                    self.pending = None
                    self.tracking_target = None
                    self.last_observation_id = None
            self._set_state("blocked", blocked)
            return
        with self.lock:
            is_new = sound["id"] != self.last_observation_id
            if is_new:
                self.last_observation_id = sound["id"]
                self.metrics["fresh_observations"] += 1
                pending = copy.deepcopy(self.pending)
                if (speaker_sound is None and sound.get("source") != "vendor_continuous_doa" and
                        (pending is None or abs(angular_error(
                        sound["azimuth_deg"], pending["azimuth_deg"])) > self.confirm_tolerance_deg)):
                    self.pending = sound
                    self.tracking_target = None
                    self._set_state("confirming", "waiting_for_consistent_direction")
                    return
                self.pending = sound
                self.metrics["confirmed_observations"] += 1
                desired = max(-38., min(38., sound["azimuth_deg"]))
                if self.tracking_target is not None:
                    previous = self.tracking_target["yaw_deg"]
                    desired = previous + self.target_filter_alpha * angular_error(desired, previous)
                    tracking_session = self.tracking_target["session_mono"]
                else:
                    tracking_session = self.clock()
                self.tracking_target = {
                    "yaw_deg": max(-38., min(38., desired)),
                    "updated_mono": self.clock(),
                    "session_mono": tracking_session,
                    "sound": copy.deepcopy(sound),
                }
            tracking_target = copy.deepcopy(self.tracking_target)
        if tracking_target is None:
            return
        with self.lock:
            if self.clock() - self.last_command_mono < self.min_command_interval:
                self._set_state("tracking", "command_rate_limited")
                return
        try:
            now = self.clock()
            with self.lock:
                check_playback = now - self.last_playback_check_mono >= self.playback_check_interval
            if check_playback:
                active = bool(self.playback_reader())
                with self.lock:
                    self.metrics["playback_checks"] += 1
                    self.last_playback_check_mono = self.clock()
                    self.last_playback_active = active
            else:
                with self.lock:
                    active = self.last_playback_active
            if active:
                with self.lock:
                    self.pending = None
                    self.tracking_target = None
                    self.last_observation_id = None
                self._set_state("blocked", "playback")
                return
        except Exception as error:
            with self.lock:
                self.last_error = str(error)
            self._set_state("blocked", "playback_status_unavailable")
            return
        current = float(observation["head_yaw"])
        desired = tracking_target["yaw_deg"]
        error = desired - current
        with self.lock:
            last_command = copy.deepcopy(self.last_command)
        same_session_command = (last_command is not None
            and last_command.get("tracking_session_mono") == tracking_target["session_mono"])
        # The first reliable voice bearing must also raise the head, even when
        # the speaker is already inside the horizontal deadband.
        if abs(error) <= self.deadband_deg and same_session_command:
            self._set_state("aligned", "within_deadband")
            return
        # Head feedback arrives after the command trajectory has started.  If
        # it has not moved yet, repeatedly deriving the next 4-degree step
        # from that old feedback republishes the same tiny target.  Continue
        # from this tracking session's last submitted target while retaining
        # feedback as the source of truth for final alignment.
        anchor = current
        if (last_command is not None
                and last_command.get("tracking_session_mono") == tracking_target["session_mono"]
                and finite(last_command.get("target_yaw_deg"))):
            direction = 1. if error > 0 else -1.
            commanded_progress = direction * (last_command["target_yaw_deg"] - current)
            remaining = abs(error)
            if commanded_progress > 0:
                anchor = current + direction * min(commanded_progress, remaining)
        anchor_error = desired - anchor
        target = anchor + max(-self.max_step_deg, min(self.max_step_deg, anchor_error))
        target = max(-38., min(38., target))
        # A reliable absolute-position command already leaves the head moving
        # continuously.  Do not keep republishing the same endpoint while
        # hardware feedback catches up, which looks and sounds like point-to-
        # point stepping at the policy layer.
        if (same_session_command and finite(last_command.get("target_yaw_deg"))
                and abs(target - last_command["target_yaw_deg"]) < .25):
            self._set_state("tracking", "continuous_command_in_flight")
            return
        try:
            options = {}
            if speaker_sound is not None:
                deadline = speaker_sound["captured_mono"] + self.max_age_ms / 1000
                options["cancelled"] = lambda: self.stop_event.is_set() or self.clock() > deadline
            receipt = self.head_move(yaw=target, pitch=self.pitch_deg, timeout=1.5,
                                     actor="sound_gaze", **options)
            with self.lock:
                self.last_command_mono = self.clock()
                self.last_command = {"target_yaw_deg": target, "target_pitch_deg": self.pitch_deg,
                                     "sound": copy.deepcopy(tracking_target["sound"]),
                                     "filtered_target_yaw_deg": desired,
                                     "tracking_session_mono": tracking_target["session_mono"],
                                     "receipt": copy.deepcopy(receipt)}
                self.last_error = None
                self.metrics["commands"] += 1
            self._set_state("tracking", "head_command_submitted")
        except Exception as error:
            with self.lock:
                self.last_error = str(error)
                self.metrics["command_errors"] += 1
            self._set_state("blocked", "head_command_failed")

    def tick(self):
        with self.operations:
            return self._tick()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as error:
                with self.lock:
                    self.last_error = str(error)
                self._set_state("blocked", "controller_error")
            self.stop_event.wait(self.interval)

    def snapshot(self):
        with self.lock:
            return {"enabled": self.enabled, "state": self.state, "reason": self.reason,
                    "target_speaker_id": self.target_speaker_id,
                    "pending": copy.deepcopy(self.pending),
                    "tracking_target": copy.deepcopy(self.tracking_target),
                    "last_command": copy.deepcopy(self.last_command),
                    "last_error": self.last_error, "metrics": copy.deepcopy(self.metrics),
                    "yielded": self._yielded(),
                    "config": {"poll_interval_seconds": self.interval,
                               "max_observation_age_ms": self.max_age_ms,
                               "target_speaker_min_score": self.target_speaker_min_score,
                               "confirm_tolerance_deg": self.confirm_tolerance_deg,
                               "deadband_deg": self.deadband_deg,
                               "max_step_deg": self.max_step_deg,
                               "min_command_interval_seconds": self.min_command_interval,
                               "target_filter_alpha": self.target_filter_alpha,
                               "playback_check_interval_seconds": self.playback_check_interval,
                               "pitch_command_deg": self.pitch_deg}}
