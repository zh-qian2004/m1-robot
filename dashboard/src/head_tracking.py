"""Local owner of the vendor HeadOnly session and playback-aware pause policy."""
from __future__ import annotations

import copy
import json
import logging
import math
import threading
import time
import urllib.request
from pathlib import Path

LOG = logging.getLogger("dashboard.head_tracking")
TERMINAL = {"completed", "timed_out", "vendor_rejected", "connection_failed",
            "state_mismatch", "cancelled", "failed"}


class HeadTrackingController:
    def __init__(self, transport, observe, localization, *, preference_path=None,
                 playback_url="http://127.0.0.1:8091/api/audio/status",
                 playback_reader=None, visual_target=None, interval=0.25, release_delay=0.8):
        self.transport = transport
        self.observe = observe
        self.localization = localization
        self.visual_target = visual_target or (lambda: {})
        self.preference_path = Path(preference_path) if preference_path else None
        self.playback_url = playback_url
        self.playback_reader = playback_reader or self._read_playback
        self.interval = interval
        self.release_delay = release_delay
        self.lock = threading.RLock()
        self.operations = threading.RLock()
        self.stopping = threading.Event()
        self.thread = None
        self.enabled = False
        self.manual_pause = False
        self.yielded_until = 0.0
        self.last_playback_at = float("-inf")
        self.state = "disabled"
        self.reason = "user_disabled"
        self.last_error = None
        self.playback_active = None
        self.updated_at = time.time()
        self.start_deadline = None
        self.last_search = None
        if self.preference_path and self.preference_path.exists():
            try:
                self.enabled = json.loads(self.preference_path.read_text())["enabled"] is True
            except (OSError, ValueError, KeyError):
                LOG.warning("Could not read head tracking preference", exc_info=True)

    def _save(self):
        if self.preference_path:
            self.preference_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.preference_path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"enabled": self.enabled}), encoding="utf-8")
            temporary.replace(self.preference_path)

    def start(self):
        self.transport.start()
        if self.enabled:
            self.start_deadline = time.monotonic() + 15
        self.thread = threading.Thread(target=self._loop, name="head-tracking-policy", daemon=True)
        self.thread.start()

    def close(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=12)
        # Keep the preference, but explicitly stop this process's physical session.
        with self.operations:
            try:
                status = self.transport.snapshot()
                if status.get("owns_session") or status.get("pending_start"):
                    self.transport.stop_tracking()
            except Exception:
                LOG.exception("Head tracking shutdown stop failed")
            self.transport.close()

    def _set_state(self, state, reason):
        with self.lock:
            if (self.state, self.reason) != (state, reason):
                LOG.info("head tracking state=%s reason=%s", state, reason)
            self.state, self.reason = state, reason
            self.updated_at = time.time()

    def set_enabled(self, enabled):
        with self.operations:
            if enabled and hasattr(self.transport, "reset_error"):
                self.transport.reset_error()
            with self.lock:
                self.enabled = bool(enabled)
                self.last_error = None
                self.manual_pause = False
                self._save()
            if not enabled:
                self._set_state("stopping", "user_disabled")
                try:
                    status = self.transport.snapshot()
                    if status.get("owns_session") or status.get("pending_start"):
                        self.transport.stop_tracking()
                    self._set_state("disabled", "user_disabled")
                except Exception as error:
                    self._fault(error)
                    raise
            else:
                self._set_state("starting", "requested")
                self.start_deadline = time.monotonic() + 15
        return self.snapshot()

    def set_paused(self, paused):
        with self.operations:
            with self.lock:
                self.manual_pause = bool(paused)
            self.tick()
        return self.snapshot()

    def yield_head(self, seconds=15):
        """Synchronously freeze before another Dashboard head command is submitted."""
        with self.operations:
            self.yielded_until = max(self.yielded_until, time.monotonic() + seconds)
            status = self.transport.snapshot()
            if status.get("owns_session") and status.get("active") and not status.get("paused"):
                self.transport.pause(True)
                self._set_state("paused", "other_head_command")

    def search_once(self, timeout=6):
        """Run one bounded vendor HeadOnly search without enabling it persistently.

        This method owns only a HeadOnly goal that it starts itself.  A session
        already owned by the persistent policy is borrowed and left running.
        It never sends a base command; complete evidence remains available in
        ``last_search`` for diagnostics while callers can project a much
        smaller user-facing result.
        """
        timeout = max(1., min(15., float(timeout)))
        with self.operations:
            started = time.monotonic()
            deadline = started + timeout
            before = self.observe()
            blocked = self._blocked(before)
            if blocked:
                raise RuntimeError(f"Head search blocked: {blocked}")

            # The Agent commonly speaks a short acknowledgement immediately
            # before calling this endpoint.  Do not let that playback become
            # the sound target; require an idle playback tail first.
            quiet_since = None
            while time.monotonic() < deadline:
                try:
                    playback = self.playback_reader()
                except Exception as error:
                    raise RuntimeError(f"Head search playback state unavailable: {error}") from error
                now = time.monotonic()
                if playback:
                    quiet_since = None
                elif quiet_since is None:
                    quiet_since = now
                elif now - quiet_since >= self.release_delay:
                    break
                time.sleep(min(.1, max(0., deadline - now)))
            if quiet_since is None or time.monotonic() - quiet_since < self.release_delay:
                raise RuntimeError("Head search playback did not become idle")

            status = self.transport.snapshot()
            if status.get("full_tracking_active"):
                raise RuntimeError("Vendor Full tracking owns head control")
            if status.get("last_error"):
                raise RuntimeError(str(status["last_error"]))
            owned_here = not (status.get("owns_session") or status.get("pending_start"))
            found = False
            observed_feedback = status.get("feedback")
            stop_error = None
            try:
                if owned_here:
                    self.transport.start_tracking(timeout=max(.1, min(3., deadline-time.monotonic())))
                while time.monotonic() < deadline:
                    status = self.transport.snapshot()
                    observed_feedback = status.get("feedback")
                    if observed_feedback == 5:
                        found = True
                        break
                    if status.get("last_error"):
                        raise RuntimeError(str(status["last_error"]))
                    if (not status.get("active") and not status.get("pending_start")
                            and not status.get("owns_session")):
                        raise RuntimeError("Vendor HeadOnly session ended during search")
                    time.sleep(min(.1, max(0., deadline-time.monotonic())))
            finally:
                if owned_here:
                    try:
                        self.transport.stop_tracking(timeout=3)
                    except Exception as error:
                        stop_error = str(error)

            after = self.observe()
            result = {
                "completed": stop_error is None,
                "person_observed": found,
                "reason": "person_observed" if found else "person_not_observed",
                "feedback": observed_feedback,
                "borrowed_session": not owned_here,
                "stop_confirmed": stop_error is None,
                "stop_error": stop_error,
                "head_before": {"yaw": before.get("head_yaw"), "pitch": before.get("head_pitch")},
                "head_after": {"yaw": after.get("head_yaw"), "pitch": after.get("head_pitch")},
                # Monotonic anchors let the caller require fresh post-aim
                # camera/LiDAR evidence without mixing wall and capture time.
                "started_mono": started,
                "completed_mono": time.monotonic(),
                "elapsed_ms": round((time.monotonic()-started)*1000, 1),
                "observed_at": time.time(),
            }
            with self.lock:
                self.last_search = copy.deepcopy(result)
            if stop_error:
                raise RuntimeError(f"Head search stop was not confirmed: {stop_error}")
            return result

    def _fault(self, error):
        LOG.error("Head tracking stopped after error: %s", error)
        with self.lock:
            self.last_error = str(error)
            self.enabled = False
            self._save()
        # A command timeout may still have reached the vendor. Never auto-retry Start.
        try:
            status = self.transport.snapshot()
            if status.get("owns_session") or status.get("pending_start"):
                self.transport.stop_tracking()
        except Exception as stop_error:
            with self.lock:
                self.last_error += f"; stop not confirmed: {stop_error}"
        self._set_state("error", "vendor_error")

    def _read_playback(self):
        with urllib.request.urlopen(self.playback_url, timeout=0.6) as response:
            payload = json.load(response)
        arbiter = payload.get("playback") or payload.get("output", {}).get("arbiter")
        if not isinstance(arbiter, dict) or "idle" not in arbiter:
            raise RuntimeError("playback state unavailable")
        return arbiter.get("idle") is not True

    @staticmethod
    def _blocked(observation):
        if observation.get("emergency"):
            return "emergency_stop"
        if observation.get("fall_state") not in (None, 0):
            return "fall_detected"
        for axis in ("roll", "pitch"):
            value = observation.get("imu", {}).get(axis)
            if isinstance(value, (int, float)) and math.isfinite(value) and abs(value) > 35:
                return "robot_tilted"
        head_age = observation.get("ages", {}).get("head")
        if head_age is None or head_age > 3:
            return "head_feedback_unavailable"
        return None

    def tick(self):
        with self.operations:
            status = self.transport.snapshot()
            with self.lock:
                enabled, manual_pause = self.enabled, self.manual_pause
            if not enabled:
                return
            observation = self.observe()
            blocked = self._blocked(observation)
            if blocked or status.get("full_tracking_active"):
                # Only stop our HeadOnly goal; never stop someone else's Full session.
                if status.get("owns_session"):
                    self.transport.stop_tracking()
                self._set_state("blocked", blocked or "full_tracking_active")
                return
            if status.get("last_error"):
                raise RuntimeError(status["last_error"])
            if not status.get("ready"):
                if self.start_deadline is not None and time.monotonic() > self.start_deadline:
                    raise RuntimeError("vendor head tracking server did not become ready")
                self._set_state("starting", "waiting_for_vendor")
                return
            try:
                playback = self.playback_reader()
                with self.lock:
                    self.playback_active = playback
                if playback:
                    self.last_playback_at = time.monotonic()
                pause_reason = "playback" if playback else None
            except Exception:
                with self.lock:
                    self.playback_active = None
                pause_reason = "playback_status_unavailable"
            if time.monotonic() - self.last_playback_at < self.release_delay:
                pause_reason = pause_reason or "playback_tail"
            if manual_pause:
                pause_reason = "user_paused"
            if time.monotonic() < self.yielded_until:
                pause_reason = "other_head_command"
            command = observation.get("command") or {}
            if command.get("controls_head") and command.get("phase") not in TERMINAL:
                pause_reason = "other_head_command"
            if not status.get("owns_session"):
                if pause_reason:
                    self._set_state("paused", pause_reason)
                    return
                self.transport.start_tracking()
                self.start_deadline = time.monotonic() + 15
                self._set_state("starting", "vendor_accepted")
                return
            if not status.get("active"):
                raise RuntimeError("vendor HeadOnly session ended unexpectedly")
            # This firmware replaces running(2) with presence feedback:
            # 5 while a visual target is present, 6 while no person is present.
            if status.get("feedback") not in (2, 5, 6):
                if self.start_deadline is not None and time.monotonic() > self.start_deadline:
                    raise RuntimeError("vendor did not confirm running")
                self._set_state("starting", "waiting_for_running_feedback")
                return
            desired_pause = bool(pause_reason)
            if bool(status.get("paused")) != desired_pause:
                self.transport.pause(desired_pause)
            self._set_state("paused" if desired_pause else "tracking",
                            pause_reason or ("waiting_for_visual_target"
                                             if status.get("feedback") == 6 else "tracking_visual_target"))

    def _loop(self):
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception as error:
                with self.operations:
                    self._fault(error)
            self.stopping.wait(self.interval)

    def snapshot(self):
        status = self.transport.snapshot()
        observation = self.observe()
        with self.lock:
            return {
                "enabled": self.enabled, "state": self.state, "reason": self.reason,
                "paused": bool(status.get("paused")), "manual_pause": self.manual_pause,
                "playback_active": self.playback_active, "last_error": self.last_error,
                "head": {"yaw": observation.get("head_yaw"),
                         "pitch": observation.get("head_pitch")},
                "localization": self.localization(), "feedback": status.get("feedback"),
                "visual_target": self.visual_target(),
                "target_source": "vendor_visual_person", "sound_tracking_verified": False,
                "vendor": copy.deepcopy(status), "last_search": copy.deepcopy(self.last_search),
                "updated_at": self.updated_at,
            }
