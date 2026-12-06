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

from head_search import BoundedHeadSweep, CurrentViewObserver, HeadSearchCancelled, finite, visible_people

LOG = logging.getLogger("dashboard.head_tracking")
TERMINAL = {"completed", "timed_out", "vendor_rejected", "connection_failed",
            "state_mismatch", "cancelled", "failed"}


class HeadTrackingController:
    def __init__(self, transport, observe, localization, *, preference_path=None,
                 playback_url="http://127.0.0.1:8091/api/audio/playback",
                 playback_reader=None, visual_target=None, interval=0.25, release_delay=0.8,
                 head_move=None, search_vision=None, visual_aim=None, search_pitch=0., search_feedback_pitch=None,
                 search_feedback_pitch_tolerance_deg=.5, clock=None, sleep=None):
        self.transport = transport
        self.observe = observe
        self.localization = localization
        self.visual_target = visual_target or (lambda: {})
        self.head_move, self.search_vision = head_move, search_vision
        self.visual_aim = visual_aim
        self.search_pitch = search_pitch
        if search_feedback_pitch is not None and not finite(search_feedback_pitch):
            raise ValueError("expected head feedback pitch must be finite")
        self.search_feedback_pitch = search_feedback_pitch
        if not finite(search_feedback_pitch_tolerance_deg) or not 0 < search_feedback_pitch_tolerance_deg <= 2:
            raise ValueError("head feedback pitch tolerance must be within (0, 2] degrees")
        self.search_feedback_pitch_tolerance_deg = search_feedback_pitch_tolerance_deg
        self.search_clock = clock or (lambda: time.monotonic())
        self.search_sleep = sleep or (lambda seconds: time.sleep(seconds))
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

    def search_once(self, timeout=15, *, vendor_timeout=6, cancelled=None,
                    current_view_only=False):
        """Check the current view, observe during HeadOnly, then sweep if needed.

        Current-view observation overlaps the existing quiet-playback wait.
        During our own HeadOnly goal, a visual candidate can end the vendor
        wait early, but must be re-observed after stopping that exact goal.
        Neither visual path fabricates vendor presence feedback.

        This method owns only a HeadOnly goal that it starts itself.  A session
        already owned by the persistent policy is borrowed and left running.
        It never sends a base command; complete evidence remains available in
        ``last_search`` for diagnostics while callers can project a much
        smaller user-facing result.

        The timeout includes playback quiet time, vendor stop and sweep recovery.
        A borrowed session is observed but never stopped or replaced by a sweep.
        ``current_view_only`` only observes a stable fresh camera frame. It
        never acquires HeadOnly, sweeps, or submits a head correction.
        ``cancelled`` must be a nonblocking ownership/Stop generation check;
        the injected head_move also checks it atomically with command submission.
        """
        timeout = max(1., min(30., float(timeout)))
        vendor_timeout = max(.1, min(timeout, float(vendor_timeout)))
        caller_cancelled = cancelled or (lambda: False)
        cancelled = lambda: self.stopping.is_set() or caller_cancelled()
        clock, sleep = self.search_clock, self.search_sleep
        with self.operations:
            started = clock()
            deadline = started + timeout
            # Always leave room to stop a goal that this call starts itself.
            vendor_deadline = min(started+vendor_timeout, deadline-min(2.,timeout*.25))
            before = self.observe()
            timings = {"quiet_ms":0., "vendor_ms":0., "post_stop_visual_ms":0., "sweep_ms":0.}
            visual_playback_checked = float('-inf')
            visual_probes = {}
            post_stop_correction = None
            visual_centering = None
            current_view_correction = None

            def save_result(result, owned):
                result["timings"] = {**timings, "total_ms":result["elapsed_ms"]}
                result["visual_checks"] = {name:probe.diagnostics() for name,probe in visual_probes.items()}
                result["post_stop_correction"] = post_stop_correction
                result["visual_centering"] = visual_centering
                result["current_view_correction"] = current_view_correction
                with self.lock:
                    self.last_search = copy.deepcopy(result)
                if owned:
                    self.yielded_until = max(self.yielded_until, time.monotonic()+30)
                return result

            def idle(status):
                return (status.get("ready") is True and not status.get("last_error")
                        and status.get("stop_confirmed") is not False and not any(status.get(key) for key in
                            ("active","pending_start","owns_session","full_tracking_active")))

            def visual_probe(after, phase, *, selected_identity=None):
                if not callable(self.search_vision) or self.search_feedback_pitch is None:
                    return None
                probe = CurrentViewObserver(self.observe,self.search_vision,clock,after_mono=after,
                    feedback_pitch=None if current_view_only and phase == "quiet"
                                   else self.search_feedback_pitch,
                    feedback_pitch_tolerance_deg=self.search_feedback_pitch_tolerance_deg,
                    prefer_center=phase == "quiet", selected_identity=selected_identity)
                visual_probes[phase] = probe
                return probe

            def visual_quiet(force=False):
                nonlocal visual_playback_checked
                if force or clock()-visual_playback_checked >= .25:
                    if self.playback_reader():
                        raise RuntimeError("Playback resumed during visual search")
                    visual_playback_checked = clock()
                guard()

            def guard():
                if self.stopping.is_set() or cancelled():
                    raise HeadSearchCancelled("Head search cancelled")
                observation = self.observe()
                blocked = self._blocked(observation)
                if blocked:
                    raise RuntimeError(f"Head search blocked: {blocked}")
                if not current_view_only:
                    command = observation.get("command") or {}
                    if command.get("controls_head") and command.get("phase") not in TERMINAL:
                        raise RuntimeError("Another command owns head control")
                    if self.transport.snapshot().get("full_tracking_active"):
                        raise RuntimeError("Vendor Full tracking owns head control")

            def calibrated_aim(evidence):
                value = self.visual_aim(evidence)
                if not isinstance(value, dict) or value.get("available") is not True:
                    reason = value.get("reason") if isinstance(value, dict) else "invalid_callback_result"
                    raise RuntimeError(f"Visual centering unavailable: {reason}")
                if any(value.get(key) != evidence.get(key) for key in ("track_id", "tracking_epoch")):
                    raise RuntimeError("Visual centering target identity mismatch")
                if (not all(finite(value.get(key)) for key in
                            ("bearing_deg", "target_yaw_deg", "unclamped_yaw_deg", "tolerance_deg"))
                        or not -38 <= value["target_yaw_deg"] <= 38
                        or not 0 < value["tolerance_deg"] <= 8
                        or not finite(value.get("retry_tolerance_deg", value["tolerance_deg"]))
                        or not value["tolerance_deg"] <= value.get(
                            "retry_tolerance_deg", value["tolerance_deg"]) <= 12
                        or not 0 < value.get("direction_consistency_tolerance_deg", value["tolerance_deg"]) <= 15
                        or not value.get("profile_id") or not value.get("profile_fingerprint")
                        or value.get("within_tolerance") != (abs(value["bearing_deg"]) <= value["tolerance_deg"])):
                    raise RuntimeError("Visual centering calibration result invalid")
                return value

            def center_visual(evidence, *, aim=None, after_stop=None):
                """Bounded calibrated head requests, then a fresh frame of the same person.

                The concurrent path computes its aim before native Stop changes
                the pose. Recovery and the first yaw correction share one
                command. One residual correction is allowed from fresh visual
                feedback; it may not introduce a second identity transition.
                """
                nonlocal visual_centering, post_stop_correction
                began = clock()
                # Two corrections were insufficient on the live robot: the
                # calibrated residual decreased substantially after each
                # physical move but remained just outside the former 5-degree gate.
                # Keep the search bounded while allowing one final correction
                # only when fresh same-person evidence is still converging.
                end = min(deadline, began+7.)
                max_corrections = 3
                minimum_residual_improvement_deg = .5
                accepted_within_retry_band = False
                visual_centering = {"attempted":False, "commanded":False, "confirmed":False,
                    "initial_evidence":copy.deepcopy(evidence), "original_bearing_deg":None,
                    "final_bearing_deg":None, "command":None,
                    "max_corrections":max_corrections,
                    "minimum_residual_improvement_deg":minimum_residual_improvement_deg,
                    "residuals":[]}
                try:
                    # Compute the aim from the frame while it is still fresh.
                    # playback_reader is an IPC call and took ~350 ms on the
                    # 2026-11-30 live failure; doing it first pushed an already
                    # accepted frame past visual_aim's 800-ms age bound.
                    aim = aim if aim is not None else calibrated_aim(evidence)
                    visual_quiet(force=True)
                    if not idle(self.transport.snapshot()):
                        raise RuntimeError("HeadOnly ownership changed before visual centering")
                    visual_centering.update(original_bearing_deg=aim["bearing_deg"],
                        target_yaw_deg=aim["target_yaw_deg"], unclamped_yaw_deg=aim["unclamped_yaw_deg"],
                        clamped=aim.get("clamped"), tolerance_deg=aim["tolerance_deg"],
                        retry_tolerance_deg=aim.get("retry_tolerance_deg", aim["tolerance_deg"]),
                        profile_id=aim["profile_id"], profile_fingerprint=aim["profile_fingerprint"])
                    visual_centering["residuals"].append({
                        "phase":"initial", "bearing_deg":aim["bearing_deg"],
                        "absolute_bearing_deg":abs(aim["bearing_deg"]),
                        "target_yaw_deg":aim["target_yaw_deg"],
                        "head_yaw_deg":evidence["head_yaw_deg"],
                    })
                    pose = self.observe()
                    if after_stop is not None:
                        # An ACK precedes the native pitch reset on this firmware.
                        # Observe fresh stable feedback before any correction.
                        stable_since = stable_pose = None
                        while clock() < end:
                            visual_quiet()
                            if not idle(self.transport.snapshot()):
                                raise RuntimeError("HeadOnly ownership changed during visual centering")
                            pose, now = self.observe(), clock()
                            actual = (pose.get("head_yaw"), pose.get("head_pitch"))
                            age = (pose.get("ages") or {}).get("head")
                            if not (finite(age) and 0 <= age <= .5 and now-age > after_stop
                                    and all(finite(value) for value in actual)):
                                stable_since = stable_pose = None
                            elif stable_pose is None or max(abs(a-b) for a,b in zip(actual,stable_pose)) > 1:
                                stable_since, stable_pose = now, actual
                            elif now-stable_since >= .25:
                                break
                            sleep(min(.05, max(0., end-clock())))
                        else:
                            raise RuntimeError("Visual centering head did not settle after stopping")
                    restore = (not finite(pose.get("head_pitch"))
                        or abs(pose["head_pitch"]-self.search_feedback_pitch) > self.search_feedback_pitch_tolerance_deg
                        or not finite(pose.get("head_yaw"))
                        or abs(pose["head_yaw"]-evidence["head_yaw_deg"]) > 1)
                    need_move = not aim["within_tolerance"] or restore
                    if after_stop is not None:
                        post_stop_correction = {"attempted":False, "confirmed":False,
                            "reason":"native_stop_changed_head_pose" if restore else "visual_centering",
                            "target_yaw_deg":aim["target_yaw_deg"], "target_pitch_deg":self.search_pitch,
                            "head_before":{"yaw":pose.get("head_yaw"),"pitch":pose.get("head_pitch")}}
                    if not need_move and after_stop is None:
                        final, final_aim = evidence, aim
                    else:
                        final = None
                        current_evidence, current_aim = evidence, aim
                        commands = []
                        for correction_index in range(max_corrections):
                            if need_move:
                                if not self.head_move:
                                    raise RuntimeError("Visual centering head command unavailable")
                                visual_quiet(force=True)
                                if not idle(self.transport.snapshot()):
                                    raise RuntimeError("HeadOnly ownership changed before visual centering command")
                                if clock()+.5 >= end:
                                    raise RuntimeError("Visual centering budget exhausted")
                                sent_mono = clock()
                                receipt = self.head_move(yaw=current_aim["target_yaw_deg"],
                                    pitch=self.search_pitch, timeout=min(2., end-clock()-.5),
                                    cancelled=cancelled)
                                submitted = bool(isinstance(receipt,dict)
                                    and receipt.get("submitted") is True)
                                commands.append(copy.deepcopy(receipt))
                                visual_centering.update(attempted=True,
                                    sent_mono=visual_centering.get("sent_mono", sent_mono),
                                    commanded=visual_centering.get("commanded", False) or submitted,
                                    command=visual_centering.get("command") or copy.deepcopy(receipt),
                                    commands=commands)
                                if not submitted:
                                    raise RuntimeError("Visual centering head publication unconfirmed")
                                if post_stop_correction is not None and not post_stop_correction["attempted"]:
                                    post_stop_correction.update(attempted=True, sent_mono=sent_mono)
                            phase = ("centering" if correction_index == 0 else
                                     "centering_retry" if correction_index == 1 else
                                     f"centering_retry_{correction_index}")
                            selected_identity = ((evidence["track_id"], evidence["tracking_epoch"])
                                if evidence.get("person_selection") == "image_center" else None)
                            probe = visual_probe(clock(), phase, selected_identity=selected_identity)
                            if probe is None:
                                raise RuntimeError("Visual centering observation unavailable")
                            candidate = None
                            while clock() < end:
                                visual_quiet()
                                if not idle(self.transport.snapshot()):
                                    raise RuntimeError("HeadOnly ownership changed during visual centering")
                                candidate = probe.poll()
                                if candidate:
                                    if candidate.get("tracking_epoch") != evidence.get("tracking_epoch"):
                                        raise RuntimeError("Visual centering target identity changed")
                                    if (need_move and abs(candidate["head_yaw_deg"]
                                            - current_aim["target_yaw_deg"]) > 3):
                                        # Publication is not physical completion.
                                        sleep(min(.05, max(0., end-clock())))
                                        continue
                                    break
                                sleep(min(.05, max(0., end-clock())))
                            if candidate is None:
                                break
                            final_aim = calibrated_aim(candidate)
                            if any(final_aim[key] != aim[key] for key in
                                   ("profile_id","profile_fingerprint")):
                                raise RuntimeError("Visual centering calibration changed")
                            residual_improvement = (abs(current_aim["bearing_deg"])
                                                    - abs(final_aim["bearing_deg"]))
                            visual_centering["residuals"].append({
                                "phase":phase, "bearing_deg":final_aim["bearing_deg"],
                                "absolute_bearing_deg":abs(final_aim["bearing_deg"]),
                                "target_yaw_deg":final_aim["target_yaw_deg"],
                                "head_yaw_deg":candidate["head_yaw_deg"],
                                "improvement_deg":residual_improvement,
                            })
                            direction_error = abs((final_aim["unclamped_yaw_deg"]
                                - aim["unclamped_yaw_deg"] + 180) % 360 - 180)
                            direction_tolerance = aim.get("direction_consistency_tolerance_deg",
                                                          aim["tolerance_deg"])
                            limited = (current_aim.get("clamped") is True
                                and final_aim.get("clamped") is True
                                and final_aim["target_yaw_deg"] == current_aim["target_yaw_deg"]
                                and final_aim["bearing_deg"] * current_aim["bearing_deg"] > 0
                                and direction_error <= direction_tolerance)
                            if candidate.get("track_id") != current_evidence.get("track_id"):
                                # Exactly one controlled transition is allowed.
                                if visual_centering.get("identity_transition") is not None:
                                    raise RuntimeError("Visual centering target identity changed")
                                horizontal_command_deg = abs((current_aim["target_yaw_deg"]
                                    - current_evidence["head_yaw_deg"] + 180) % 360 - 180)
                                if (not need_move or not visual_centering["commanded"]
                                        or horizontal_command_deg <= current_aim["tolerance_deg"]
                                        or direction_error > direction_tolerance):
                                    raise RuntimeError("Visual centering target identity changed")
                                visual_centering["identity_transition"] = {
                                    "confirmed": True,
                                    "basis": "controlled_single_person_direction_consistency",
                                    "tracking_epoch": evidence["tracking_epoch"],
                                    "from_track_id": evidence["track_id"],
                                    "to_track_id": candidate["track_id"],
                                    "direction_error_deg": direction_error,
                                    "horizontal_command_deg": horizontal_command_deg,
                                    "tolerance_deg": direction_tolerance,
                                }
                            if final_aim["within_tolerance"] or limited:
                                final = candidate
                                break
                            retry_tolerance = final_aim.get(
                                "retry_tolerance_deg", final_aim["tolerance_deg"])
                            within_retry_band = abs(final_aim["bearing_deg"]) <= retry_tolerance
                            another_correction_fits = (
                                correction_index < max_corrections-1 and clock()+1.5 < end)
                            if within_retry_band and (
                                    not another_correction_fits
                                    or residual_improvement < minimum_residual_improvement_deg):
                                accepted_within_retry_band = True
                                final = candidate
                                break
                            if residual_improvement < minimum_residual_improvement_deg:
                                raise RuntimeError("Visual centering residual did not converge")
                            if correction_index == max_corrections-1:
                                raise RuntimeError("Visual centering residual exceeds tolerance")
                            current_evidence, current_aim = candidate, final_aim
                            need_move = True
                        if final is None:
                            raise RuntimeError("Visual centering fresh same-person frame unavailable")
                    last_pose = self.observe()
                    last_age = (last_pose.get("ages") or {}).get("head")
                    if (clock() >= deadline or not idle(self.transport.snapshot())
                            or clock()-final["received_monotonic"] > .75
                            or not finite(last_age) or not 0 <= last_age <= .5
                            or not all(finite(last_pose.get(key)) for key in ("head_yaw","head_pitch"))
                            or abs(last_pose["head_yaw"]-final["head_yaw_deg"]) > 1
                            or abs(last_pose["head_pitch"]-final["head_pitch_deg"]) > 1):
                        raise RuntimeError("Visual centering final observation invalid")
                    # Validate the frame while it is fresh.  The playback IPC
                    # is allowed to be slow (1.3 s on the 2026-11-30 robot),
                    # so running it first would age out an already verified
                    # post-motion frame.  After the IPC only the live head pose
                    # and ownership need to remain unchanged.
                    visual_quiet(force=True)
                    settled_pose = self.observe()
                    settled_age = (settled_pose.get("ages") or {}).get("head")
                    if (not idle(self.transport.snapshot())
                            or not finite(settled_age) or not 0 <= settled_age <= .5
                            or not all(finite(settled_pose.get(key)) for key in ("head_yaw","head_pitch"))
                            or abs(settled_pose["head_yaw"]-final["head_yaw_deg"]) > 1
                            or abs(settled_pose["head_pitch"]-final["head_pitch_deg"]) > 1):
                        raise RuntimeError("Visual centering head changed after final observation")
                    visual_centering.update(confirmed=True, final_bearing_deg=final_aim["bearing_deg"],
                        final_unclamped_yaw_deg=final_aim["unclamped_yaw_deg"],
                        accepted_within_retry_band=accepted_within_retry_band,
                        acceptance_tier=("retry_band" if accepted_within_retry_band else
                                         "mechanical_limit" if not final_aim["within_tolerance"] else
                                         "primary"),
                        limited_by_head_range=(not final_aim["within_tolerance"]
                                               and not accepted_within_retry_band),
                        direction_consistency_error_deg=direction_error if need_move else 0.,
                        direction_consistency_tolerance_deg=(aim.get(
                            "direction_consistency_tolerance_deg", aim["tolerance_deg"])),
                        final_evidence=copy.deepcopy(final))
                    if post_stop_correction is not None:
                        post_stop_correction.update(confirmed=True,
                            head_after={"yaw":final["head_yaw_deg"],"pitch":final["head_pitch_deg"]})
                    return final
                except Exception as error:
                    visual_centering["error"] = str(error)
                    raise
                finally:
                    visual_centering["elapsed_ms"] = round((clock()-began)*1000,1)
                    if post_stop_correction is not None:
                        post_stop_correction["elapsed_ms"] = visual_centering["elapsed_ms"]

            guard()

            initial_status = self.transport.snapshot()
            if not current_view_only:
                if initial_status.get("last_error"):
                    raise RuntimeError(str(initial_status["last_error"]))
                if initial_status.get("active") and not initial_status.get("owns_session"):
                    raise RuntimeError("External HeadOnly session owns head control")
            current_probe = visual_probe(started,"quiet") if current_view_only or idle(initial_status) else None
            current_person = None
            current_view_deadline = (min(vendor_deadline,
                started+self.release_delay+current_probe.settle_seconds+.8)
                if current_view_only and current_probe else None)
            current_view_settled_at = None

            def correct_visible_pitch():
                # An already visible caller must not be discarded merely
                # because wake gaze used a different pitch. Retain yaw and
                # confirm a new calibrated frame before any target binding.
                nonlocal current_probe, current_view_correction
                if (current_view_correction is not None or current_probe is None
                        or not self.head_move or not idle(self.transport.snapshot())):
                    return
                pose, now = self.observe(), clock()
                age = (pose.get("ages") or {}).get("head")
                yaw, pitch = pose.get("head_yaw"), pose.get("head_pitch")
                if (not finite(age) or not 0 <= age <= .5 or not finite(yaw)
                        or not -45 <= yaw <= 45 or not finite(pitch)
                        or current_probe._pitch_matches(pitch)):
                    return
                view = self.search_vision() or {}
                frame = view.get("result") or {}
                received = frame.get("received_monotonic")
                if (view.get("available") is not True or view.get("stale") is True
                        or not finite(received) or not 0 <= now-received <= .8
                        or not frame.get("tracking_epoch")
                        or current_probe._pick_person(visible_people(frame), frame["tracking_epoch"]) is None):
                    return
                visual_quiet(force=True)
                yaw = max(-38., min(38., yaw))
                current_view_correction = {"attempted": True, "target_yaw_deg": yaw,
                    "target_pitch_deg": self.search_pitch, "reason": "visible_person_pitch_correction",
                    "sent_mono": clock()}
                self.head_move(yaw=yaw, pitch=self.search_pitch,
                    timeout=max(.01, min(2., vendor_deadline-clock())), cancelled=cancelled)
                current_probe = visual_probe(clock(), "quiet")

            # The Agent commonly speaks a short acknowledgement immediately
            # before calling this endpoint.  Do not let that playback become
            # the sound target; require an idle playback tail first.
            quiet_since = None
            while clock() < vendor_deadline:
                guard()
                try:
                    playback = self.playback_reader()
                except Exception as error:
                    raise RuntimeError(f"Head search playback state unavailable: {error}") from error
                now = clock()
                if playback:
                    quiet_since = None
                if not playback and quiet_since is None:
                    quiet_since = now
                if not playback and not current_view_only:
                    correct_visible_pitch()
                current_person = (current_probe.poll() if current_probe and
                    (current_view_only or idle(self.transport.snapshot())) else None)
                if (current_view_only and current_probe and current_probe.settled is not None
                        and current_view_settled_at is None):
                    current_view_settled_at = current_probe.settled["head_settled_mono"]
                    # The playback quiet timer may already be expiring when the
                    # head first becomes stable. Give the detector one complete
                    # freshness window to publish a post-settle frame.
                    current_view_deadline = min(vendor_deadline, current_view_settled_at+.8)
                correction_pending = (current_view_correction is not None and current_person is None
                    and clock()-current_view_correction["sent_mono"] < 2.)
                current_view_pending = (current_view_only and current_person is None
                    and current_view_deadline is not None and now < current_view_deadline)
                if (quiet_since is not None and now - quiet_since >= self.release_delay
                        and not correction_pending and not current_view_pending):
                    break
                sleep(min(.1, max(0., vendor_deadline - now)))
            if quiet_since is None or clock() - quiet_since < self.release_delay:
                raise RuntimeError("Head search playback did not become idle")
            timings["quiet_ms"] = round((clock()-started)*1000,1)

            guard()
            status = self.transport.snapshot()
            if current_person and (current_view_only or idle(status)):
                visual_quiet(force=True)
                status = self.transport.snapshot()
                # The quiet-state check above may be slower than one detector
                # interval. Prefer a newer same-pose frame when one arrived;
                # otherwise center_visual consumes the validated frame before
                # performing any further IPC.
                refreshed = current_probe.poll()
                if refreshed is not None:
                    current_person = refreshed
            if (current_person and (current_view_only or idle(status)) and current_probe._pose_matches(current_person)
                    and clock()-current_person["received_monotonic"] <= .75):
                current_error = None
                if self.visual_aim is not None and not current_view_only:
                    try:
                        current_person = center_visual(current_person)
                    except Exception as error:
                        current_error = error
                after = self.observe()
                result = save_result({
                    "completed":current_error is None, "person_observed":current_error is None,
                    "reason": "cancelled" if isinstance(current_error,HeadSearchCancelled) else
                              str(current_error) if current_error else "person_observed",
                    "feedback":status.get("feedback"), "vendor_person_observed":False,
                    "vendor_started":False, "pitch_correction_required":False,
                    "expected_feedback_pitch_deg":self.search_feedback_pitch,
                    "feedback_pitch_tolerance_deg":self.search_feedback_pitch_tolerance_deg,
                    "evidence_source":"calibrated_visual_centering" if visual_centering and
                                      visual_centering["commanded"] else "current_view_visual",
                    "visual_evidence":current_person if current_error is None else None,
                    "sweep":None, "borrowed_session":False, "stop_confirmed":True, "stop_error":None,
                    "head_before":{"yaw":before.get("head_yaw"),"pitch":before.get("head_pitch")},
                    "head_after":{"yaw":after.get("head_yaw"),"pitch":after.get("head_pitch")},
                    "started_mono":started, "completed_mono":clock(),
                    "elapsed_ms":round((clock()-started)*1000,1), "observed_at":time.time()},not current_view_only)
                if current_error:
                    raise current_error
                return result
            if current_view_only:
                after = self.observe()
                return save_result({
                    "completed":True, "person_observed":False,
                    "reason":"current_view_person_unavailable", "feedback":None,
                    "vendor_person_observed":False, "vendor_started":False,
                    "pitch_correction_required":False,
                    "expected_feedback_pitch_deg":None,
                    "feedback_pitch_tolerance_deg":None,
                    "evidence_source":"current_view_visual", "visual_evidence":None,
                    "sweep":None, "borrowed_session":False,
                    "stop_confirmed":True, "stop_error":None,
                    "head_before":{"yaw":before.get("head_yaw"),"pitch":before.get("head_pitch")},
                    "head_after":{"yaw":after.get("head_yaw"),"pitch":after.get("head_pitch")},
                    "started_mono":started, "completed_mono":clock(),
                    "elapsed_ms":round((clock()-started)*1000,1), "observed_at":time.time()},False)
            if status.get("full_tracking_active"):
                raise RuntimeError("Vendor Full tracking owns head control")
            if status.get("last_error"):
                raise RuntimeError(str(status["last_error"]))
            if status.get("active") and not status.get("owns_session"):
                raise RuntimeError("External HeadOnly session owns head control")
            owned_here = not (status.get("owns_session") or status.get("pending_start"))
            found = False
            observed_feedback = status.get("feedback")
            stop_error = None
            search_error = None
            goal_id = status.get("goal_id")
            sweep = None
            visual_candidate = visual_evidence = None
            candidate_aim = None
            vendor_started = False
            vendor_started_at = clock()
            concurrent_probe = None
            try:
                if owned_here:
                    guard()
                    self.transport.start_tracking(timeout=max(.01, min(3., vendor_deadline-clock())),
                                                  cancelled=cancelled)
                    vendor_started = True
                    goal_id = self.transport.snapshot().get("goal_id")
                    concurrent_probe = visual_probe(clock(),"concurrent")
                while clock() < vendor_deadline:
                    guard()
                    status = self.transport.snapshot()
                    if goal_id is not None and status.get("goal_id") != goal_id:
                        raise RuntimeError("HeadOnly goal ownership changed during search")
                    observed_feedback = status.get("feedback")
                    if status.get("last_error"):
                        raise RuntimeError(str(status["last_error"]))
                    if (not status.get("active") and not status.get("pending_start")
                            and not status.get("owns_session")):
                        raise RuntimeError("Vendor HeadOnly session ended during search")
                    if (self.visual_aim is None and observed_feedback == 5
                            and (status.get("feedback_age_ms") or 0) <= 1000):
                        found = True
                        break
                    visual_candidate = concurrent_probe.poll() if concurrent_probe else None
                    if visual_candidate:
                        visual_quiet(force=True)
                        if self.visual_aim is not None:
                            # Stop may move the head; calculate from the actual
                            # candidate pose while that pose is still current.
                            candidate_aim = calibrated_aim(visual_candidate)
                        break
                    sleep(min(.1, max(0., vendor_deadline-clock())))
            except Exception as error:
                search_error = error
            finally:
                if owned_here:
                    try:
                        status = self.transport.snapshot()
                        if goal_id is not None and status.get("goal_id") != goal_id:
                            raise RuntimeError("HeadOnly goal ownership changed; foreign goal left untouched")
                        self.transport.stop_tracking(timeout=max(.01,min(2.,deadline-clock())))
                        stopped = self.transport.snapshot()
                        if (stopped.get("active") or stopped.get("owns_session") or stopped.get("pending_start")
                                or stopped.get("stop_confirmed") is False):
                            raise RuntimeError("HeadOnly stop did not release its session")
                    except Exception as error:
                        stop_error = str(error)

            timings["vendor_ms"] = round((clock()-vendor_started_at)*1000,1)
            if visual_candidate and not search_error and not stop_error and self.visual_aim is not None:
                recheck_started = clock()
                try:
                    visual_evidence = center_visual(visual_candidate, aim=candidate_aim,
                                                    after_stop=recheck_started)
                    found = True
                except Exception as error:
                    found, search_error = False, error
                timings["post_stop_visual_ms"] = round((clock()-recheck_started)*1000,1)
            if visual_candidate and not search_error and not stop_error and self.visual_aim is None:
                recheck_started = clock()
                recheck_deadline = min(deadline, recheck_started+1.5)
                stopped_probe = visual_probe(recheck_started,"post_stop")
                post_stop_correction = {"attempted":False, "confirmed":False,
                    "reason":"not_required", "target_yaw_deg":visual_candidate["head_yaw_deg"],
                    "target_pitch_deg":self.search_pitch, "elapsed_ms":0.}
                stable_since = stable_pose = correction_started = None
                try:
                    while clock() < recheck_deadline:
                        visual_quiet()
                        if not idle(self.transport.snapshot()):
                            raise RuntimeError("HeadOnly ownership changed during visual recheck")
                        # Native Stop resets head pitch on this firmware. Wait
                        # for its post-stop pose to settle before correcting it;
                        # never race a still-moving reset or start another goal.
                        pose, now = self.observe(), clock()
                        age = (pose.get("ages") or {}).get("head")
                        actual = (pose.get("head_yaw"),pose.get("head_pitch"))
                        fresh = (finite(age) and 0 <= age <= .5 and now-age > recheck_started
                                 and all(finite(value) for value in actual))
                        if not fresh:
                            stable_since = stable_pose = None
                        elif stable_pose is None or max(abs(a-b) for a,b in zip(actual,stable_pose)) > 1:
                            stable_since, stable_pose = now, actual
                        if (fresh and stable_since is not None and now-stable_since >= .25
                                and not post_stop_correction["attempted"]
                                and (not stopped_probe._pitch_matches(actual[1])
                                     or abs(actual[0]-visual_candidate["head_yaw_deg"]) > 1)):
                            if not self.head_move:
                                raise RuntimeError("Post-stop head correction unavailable")
                            yaw = visual_candidate["head_yaw_deg"]
                            if not -38 <= yaw <= 38:
                                raise RuntimeError("Post-stop head correction yaw outside command limits")
                            # Correct exactly once; a failed same-person recheck
                            # must not turn into a sweep that can select someone else.
                            recheck_deadline = min(deadline,recheck_started+5.)
                            visual_quiet(force=True)
                            if not idle(self.transport.snapshot()):
                                raise RuntimeError("HeadOnly ownership changed before visual correction")
                            if clock()+.5 >= recheck_deadline:
                                raise RuntimeError("Post-stop head correction budget exhausted")
                            correction_started = clock()
                            post_stop_correction.update(attempted=True, reason="native_stop_changed_head_pose",
                                head_before={"yaw":actual[0],"pitch":actual[1]}, sent_mono=correction_started)
                            self.head_move(yaw=yaw,pitch=self.search_pitch,
                                timeout=max(.01,min(2.,recheck_deadline-clock()-.5)),cancelled=cancelled)
                            stopped_probe = visual_probe(clock(),"post_stop")
                        candidate = stopped_probe.poll()
                        if candidate:
                            if any(candidate.get(key) != visual_candidate.get(key) for key in ("track_id","tracking_epoch")):
                                raise RuntimeError("Visual search target changed after stopping")
                            visual_quiet(force=True)
                            if (idle(self.transport.snapshot()) and stopped_probe._pose_matches(candidate)
                                    and clock()-candidate["received_monotonic"] <= .75):
                                visual_evidence, found = candidate, True
                                if post_stop_correction["attempted"]:
                                    post_stop_correction.update(confirmed=True,
                                        head_after={"yaw":candidate["head_yaw_deg"],"pitch":candidate["head_pitch_deg"]})
                                break
                        sleep(min(.05,max(0.,recheck_deadline-clock())))
                    if not visual_evidence:
                        raise RuntimeError("Visual search target unavailable after stopping")
                except Exception as error:
                    found, search_error = False, error
                    post_stop_correction["error"] = str(error)
                if correction_started is not None:
                    post_stop_correction["elapsed_ms"] = round((clock()-correction_started)*1000,1)
                timings["post_stop_visual_ms"] = round((clock()-recheck_started)*1000,1)

            vendor_person_observed = (observed_feedback == 5 if self.visual_aim is not None else
                                      found and visual_evidence is None)
            after_vendor = self.observe()
            actual_pitch = after_vendor.get("head_pitch")
            pitch_correction = (found or self.visual_aim is not None and observed_feedback == 5) and self.search_feedback_pitch is not None and (
                not finite(actual_pitch) or abs(actual_pitch-self.search_feedback_pitch)
                > self.search_feedback_pitch_tolerance_deg)
            if pitch_correction:
                # Feedback 5 describes the old vendor pose, not successful
                # arrival at this project's calibrated camera pitch.
                if visual_evidence is not None:
                    search_error = RuntimeError("Head pose changed after visual recheck")
                    if post_stop_correction is not None:
                        post_stop_correction["confirmed"] = False
                        post_stop_correction["error"] = str(search_error)
                    if visual_centering is not None:
                        visual_centering.update(confirmed=False, error=str(search_error))
                found = False
                visual_evidence = None
            if not search_error and not stop_error and not found and owned_here and self.head_move and self.search_vision:
                last_playback_check = float('-inf')
                sweep_playback_active = False
                def sweep_guard():
                    nonlocal last_playback_check, sweep_playback_active
                    guard()
                    current = self.transport.snapshot()
                    if current.get("active") or current.get("pending_start") or current.get("owns_session"):
                        raise RuntimeError("A HeadOnly session acquired head control during sweep")
                    # Quiet playback remains required throughout the head sweep.
                    if clock()-last_playback_check >= .25:
                        sweep_playback_active = self.playback_reader()
                        # Space requests after completion. A slow HTTP read
                        # must not make every following guard immediately poll
                        # again and consume the remaining pose/search budget.
                        last_playback_check = clock()
                    if sweep_playback_active:
                        raise RuntimeError("Playback resumed during head search")

                sweep_runner = BoundedHeadSweep(self.head_move, self.observe, self.search_vision,
                    sweep_guard, clock, sleep, pitch=self.search_pitch, feedback_pitch=self.search_feedback_pitch,
                    feedback_pitch_tolerance_deg=self.search_feedback_pitch_tolerance_deg)
                try:
                    sweep_started = clock()
                    sweep = sweep_runner.run(deadline, cancelled,
                        initial_yaw=after_vendor.get("head_yaw") if pitch_correction or
                            self.visual_aim is not None and observed_feedback == 5 else None)
                    found = sweep["person_observed"]
                    if found and self.visual_aim is not None:
                        visual_evidence = center_visual(sweep["visual_evidence"])
                except Exception as error:
                    sweep = getattr(sweep_runner, 'result', None)
                    found = False
                    search_error = error
                finally:
                    timings["sweep_ms"] = round((clock()-sweep_started)*1000,1)

            after = self.observe()
            result = {
                "completed": stop_error is None and search_error is None,
                "person_observed": found,
                "reason": ("cancelled" if isinstance(search_error, HeadSearchCancelled) else str(search_error)
                           if search_error else "person_observed" if found else
                           sweep["reason"] if sweep else "head_pitch_correction_required" if pitch_correction
                           else "person_not_observed"),
                "feedback": observed_feedback,
                "vendor_person_observed": vendor_person_observed,
                "pitch_correction_required": pitch_correction,
                "expected_feedback_pitch_deg": self.search_feedback_pitch,
                "feedback_pitch_tolerance_deg": self.search_feedback_pitch_tolerance_deg,
                "evidence_source": "calibrated_visual_centering" if visual_centering and
                                   visual_centering["commanded"] else
                                   "bounded_head_sweep" if sweep and found else
                                   "vendor_concurrent_visual" if visual_evidence and found else
                                   "vendor_headonly",
                "visual_evidence": visual_evidence if found else None,
                "vendor_started": vendor_started,
                "sweep": sweep,
                "borrowed_session": not owned_here,
                "stop_confirmed": owned_here and stop_error is None,
                "stop_error": stop_error,
                "head_before": {"yaw": before.get("head_yaw"), "pitch": before.get("head_pitch")},
                "head_after": {"yaw": after.get("head_yaw"), "pitch": after.get("head_pitch")},
                # Monotonic anchors let the caller require fresh post-aim
                # camera/LiDAR evidence without mixing wall and capture time.
                "started_mono": started,
                "completed_mono": clock(),
                "elapsed_ms": round((clock()-started)*1000, 1),
                "observed_at": time.time(),
            }
            save_result(result,owned_here)
            if stop_error:
                raise RuntimeError(f"Head search stop was not confirmed: {stop_error}")
            if search_error:
                raise search_error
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
