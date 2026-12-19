"""Bounded head-only search using the manufacturer's high-level head control.

This module never commands the base and never creates vendor Action feedback.
The caller must release its own HeadOnly goal before handing over head control.
"""
from __future__ import annotations

import copy
import math
import time

from head_tracking import HeadSearchCancelled, TERMINAL, finite


def visible_people(frame):
    return [track for track in frame.get("tracks") or [] if isinstance(track, dict)
            and track.get("label") == "person" and track.get("track_state") == "confirmed"
            and track.get("missed_frames", 0) == 0]


def closest_to_image_center(people):
    if len(people) == 1:
        return people[0]
    ranked = []
    for person in people:
        box = person.get("bbox_normalized")
        if not isinstance(box, dict):
            continue
        x1, y1, x2, y2 = (box.get(key) for key in ("x1", "y1", "x2", "y2"))
        if all(finite(v) for v in (x1, y1, x2, y2)) and 0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1:
            distance = ((x1 + x2) / 2 - .5) ** 2 + ((y1 + y2) / 2 - .5) ** 2
            ranked.append((distance, str(person["track_id"]), person))
    return min(ranked, key=lambda entry: entry[:2])[2] if ranked else None


class BoundedHeadSweep:
    """Try each front-facing head pose once; require post-settle visual evidence.

    ``move`` accepts keyword yaw/pitch/timeout/cancelled and submits only a
    manufacturer high-level head-motion request. It must check cancellation atomically
    with submission. ``vision`` returns the unmodified vision-service payload;
    both capture time (when present) and receipt time must follow head settling.
    ``guard`` rejects lost ownership, shutdown, Stop and unavailable telemetry.
    All callbacks must respect their supplied deadline or be nonblocking reads.
    """
    def __init__(self, move, observe, vision, guard, clock, sleep, *, pitch=0., feedback_pitch=None,
                 feedback_pitch_tolerance_deg=.5, settle_seconds=.25, pose_seconds=3., restore_seconds=1.5):
        self.move, self.observe, self.vision, self.guard = move, observe, vision, guard
        self.clock, self.sleep = clock, sleep
        self.pitch = float(pitch)
        if not finite(self.pitch) or not -33 <= self.pitch <= 38:
            raise ValueError("head search pitch must be within [-33, 38]")
        if feedback_pitch is not None and not finite(feedback_pitch):
            raise ValueError("expected head feedback pitch must be finite")
        self.feedback_pitch = feedback_pitch
        if not finite(feedback_pitch_tolerance_deg) or not 0 < feedback_pitch_tolerance_deg <= 2:
            raise ValueError("head feedback pitch tolerance must be within (0, 2] degrees")
        self.feedback_pitch_tolerance_deg = feedback_pitch_tolerance_deg
        self.settle_seconds = settle_seconds
        self.pose_seconds = pose_seconds
        self.restore_seconds = restore_seconds

    def _wait(self, deadline):
        self.guard()
        self.sleep(min(.05, max(0., deadline-self.clock())))

    def _pitch_matches(self, actual):
        return self.feedback_pitch is None or (finite(actual)
            and abs(actual-self.feedback_pitch) <= self.feedback_pitch_tolerance_deg)

    def _pose_matches(self, settled):
        observed = self.observe()
        age = (observed.get("ages") or {}).get("head")
        return (finite(observed.get("head_yaw")) and finite(observed.get("head_pitch"))
                and finite(age) and 0 <= age <= .5 and self._pitch_matches(observed["head_pitch"])
                and abs(observed["head_yaw"]-settled["head_yaw_deg"]) <= 1
                and abs(observed["head_pitch"]-settled["head_pitch_deg"]) <= 1)

    def _settled(self, yaw, deadline, sent_mono):
        stable_since = None
        previous = None
        while self.clock() < deadline:
            self.guard()
            pose = self.observe()
            now = self.clock()
            age = (pose.get("ages") or {}).get("head")
            actual = (pose.get("head_yaw"), pose.get("head_pitch"))
            good = (finite(age) and 0 <= age <= .5 and now-age > sent_mono
                    and all(finite(x) for x in actual)
                    and abs(actual[0]-yaw) <= 3 and self._pitch_matches(actual[1]))
            # The firmware's command and feedback pitch use different frames.
            # A configured feedback target must be reached before the stability
            # window begins; an unchanged pre-command pitch is not completion.
            if good and (previous is None or max(abs(a-b) for a,b in zip(actual,previous)) <= 1.):
                if stable_since is None:
                    stable_since = now
                    previous = actual
                if now-stable_since >= self.settle_seconds:
                    return {"head_yaw_deg":actual[0], "head_pitch_deg":actual[1],
                            "head_settled_mono":now}
            else:
                stable_since = None
                previous = None
            self._wait(deadline)
        return None

    def _visual_observation(self, settled, after_frame, now):
        """Return a person or an explicitly empty fresh frame; unknown is neither."""
        payload = self.vision()
        if not isinstance(payload, dict) or payload.get("available") is not True or payload.get("stale") is True:
            return None, None
        frame = payload.get("result") or {}
        if not isinstance(frame, dict):
            return None, None
        stamp, sequence = frame.get("received_monotonic"), frame.get("source_frame_sequence")
        if (not finite(stamp) or not settled["head_settled_mono"] < stamp <= now+.001
                or now-stamp > .8 or sequence is None or sequence == after_frame):
            return None, None
        captured = frame.get("source_capture_mono")
        if captured is not None and (not finite(captured)
                or not settled["head_settled_mono"] < captured <= stamp+.001):
            return None, None
        # Missing tracks, stale/unknown state, or even an unconfirmed person
        # must never be treated as an empty view to accelerate the scan.
        if (payload.get("stale") is False and not payload.get("error")
                and frame.get("tracks") == []):
            return None, {key:frame.get(key) for key in (
                "source_frame_sequence", "received_monotonic", "source_capture_mono", "tracking_epoch")}
        if not isinstance(frame.get("tracks"), list):
            return None, None
        # The tracker intentionally retains lost/tentative history in the
        # frame.  Those entries are not additional visible people and must
        # not hide one current confirmed caller during the bounded sweep.
        track = self._pick_person(visible_people(frame), frame.get("tracking_epoch"))
        if track is None or track.get("track_id") is None:
            return None, None
        return {**settled, "track_id":track["track_id"], "tracking_epoch":track.get("tracking_epoch"),
                "source_frame_sequence":sequence, "received_monotonic":stamp,
                "source_capture_mono":captured,
                "timestamp_kind":"post_settle_capture_and_receipt" if captured is not None
                                  else "post_settle_receipt_single_person_development"}, None

    def _pick_person(self, tracks, epoch):
        return tracks[0] if len(tracks) == 1 else None

    def run(self, deadline, cancelled, *, initial_yaw=None):
        result = {"attempted":True, "person_observed":False, "poses":[], "visual_evidence":None,
                  "reason":"person_not_observed", "restoration":{"attempted":False},
                  "action":"vendor_high_level_head_motion", "expected_feedback_pitch_deg":self.feedback_pitch,
                  "feedback_pitch_tolerance_deg":self.feedback_pitch_tolerance_deg}
        self.result = result
        self.guard()
        yaw = self.observe().get("head_yaw")
        # Keep a finite deterministic list. With a 92-degree horizontal view,
        # +/-38 covers the outer front sectors without rotating the base.
        # Sweep from the nearer edge through the center to the far edge. This
        # avoids a 76-degree jump between outer poses under the same deadline.
        poses = (38., 0., -38.) if finite(yaw) and yaw > 0 else (-38., 0., 38.)
        if initial_yaw is not None:
            if not finite(initial_yaw):
                raise ValueError("initial head-search yaw must be finite")
            # A vendor visual hit can be retained at its current yaw while we
            # correct pitch, but it still requires a new post-settle person.
            first = max(-38.,min(38.,float(initial_yaw)))
            poses = (first,)+tuple(pose for i,pose in enumerate(poses) if i > 0 or abs(pose-first)>.1)
        result["planned_yaws_deg"] = list(poses)
        scan_deadline = deadline-self.restore_seconds
        moved = False
        try:
            for yaw in poses:
                self.guard()
                if self.clock()+self.settle_seconds+.2 >= scan_deadline:
                    result["reason"] = "sweep_budget_exhausted"
                    break
                pose_deadline = min(scan_deadline, self.clock()+self.pose_seconds)
                prior = self.vision()
                previous_frame = ((prior or {}).get("result") or {}).get("source_frame_sequence")
                self.guard()
                self.move(yaw=yaw, pitch=self.pitch, timeout=max(.01,pose_deadline-self.clock()),
                          cancelled=cancelled)
                moved = True
                attempt = {"yaw_command_deg":yaw, "pitch_command_deg":self.pitch,
                           "sent_mono":self.clock(), "reason":"head_not_settled"}
                result["poses"].append(attempt)
                settled = self._settled(yaw, pose_deadline, attempt["sent_mono"])
                if settled is None:
                    continue
                attempt.update(settled, reason="person_not_observed")
                empty_frames = []

                def resettle():
                    nonlocal settled, empty_frames
                    # A small servo transient is not a new position request.
                    # Discard all pre-transient evidence and reuse only the
                    # original pose budget, with no extra command or retry time.
                    empty_frames = []
                    attempt["resettle_count"] = attempt.get("resettle_count", 0)+1
                    attempt["last_resettle_reason"] = "head_changed_after_settle"
                    settled = self._settled(yaw, pose_deadline, self.clock())
                    if settled is None:
                        attempt["reason"] = "head_not_restabilized"
                        return False
                    attempt.update(settled, reason="person_not_observed")
                    return True

                while self.clock() < pose_deadline:
                    self.guard()
                    if not self._pose_matches(settled):
                        if resettle():
                            continue
                        break
                    person, empty = self._visual_observation(settled, previous_frame, self.clock())
                    if person:
                        self.guard()
                        if not self._pose_matches(settled):
                            if resettle():
                                continue
                            break
                        attempt["reason"] = "unique_person_observed"
                        result.update(person_observed=True, visual_evidence=person,
                                      reason="unique_person_observed")
                        return result
                    if empty is None:
                        empty_frames = []
                    elif not empty_frames:
                        empty_frames.append(empty)
                    else:
                        previous = empty_frames[-1]
                        if empty["source_frame_sequence"] != previous["source_frame_sequence"]:
                            if (empty["received_monotonic"] > previous["received_monotonic"]
                                    and empty["tracking_epoch"] == previous["tracking_epoch"]
                                    and (empty["source_capture_mono"] is None and previous["source_capture_mono"] is None
                                         or finite(empty["source_capture_mono"]) and finite(previous["source_capture_mono"])
                                         and empty["source_capture_mono"] > previous["source_capture_mono"])):
                                empty_frames.append(empty)
                            else:
                                empty_frames = [empty]
                    if len(empty_frames) >= 2:
                        self.guard()
                        if not self._pose_matches(settled):
                            if resettle():
                                continue
                            break
                        attempt.update(reason="fresh_empty_frames", empty_frames=empty_frames,
                                       completed_mono=self.clock())
                        break
                    self._wait(pose_deadline)
            return result
        finally:
            result["unvisited_yaws_deg"] = list(poses[len(result["poses"]):])
            # Stop/ownership loss must never be followed by a new reset command.
            # Recovery is part of the same finite budget, not an extra action.
            if moved and not result["person_observed"] and self.clock() < deadline:
                self.guard()
                result["restoration"] = {"attempted":True, "confirmed":False}
                try:
                    self.move(yaw=0., pitch=self.pitch, timeout=max(.01,min(5.,deadline-self.clock())), cancelled=cancelled)
                    restored = self._settled(0., deadline, self.clock())
                    result["restoration"].update(confirmed=restored is not None,
                                                 head_observation=restored)
                except HeadSearchCancelled:
                    raise
                except Exception as exc:
                    result["restoration"]["error"] = str(exc)


class CurrentViewObserver(BoundedHeadSweep):
    """Nonblocking visual probe: no head command, no artificial vendor feedback.

    Callers can poll while waiting for quiet playback or a vendor Action. A
    candidate needs post-start fresh pose samples, a stable calibrated head,
    and a newer frame. Current view can select by image center and later
    probes can keep that exact track while other people remain visible.
    """
    def __init__(self, observe, vision, clock, *, after_mono, feedback_pitch,
                 feedback_pitch_tolerance_deg=.5, prefer_center=False, selected_identity=None):
        self.prefer_center = prefer_center
        self.selected_identity = selected_identity
        self.frame_epoch = None
        self.last_check = {"reason":"not_polled"}
        self.frame_metadata = {}
        def view():
            payload = vision()
            frame = (payload or {}).get("result") or {}
            self.frame_epoch = frame.get("tracking_epoch")
            tracks = frame.get("tracks")
            self.frame_metadata = {key:frame.get(key) for key in (
                "source_frame_sequence", "received_monotonic", "source_capture_mono", "tracking_epoch")}
            self.frame_metadata.update(available=(payload or {}).get("available"),
                stale=(payload or {}).get("stale"),
                people=[{key:track.get(key) for key in ("track_id","tracking_epoch","track_state","missed_frames")}
                        for track in tracks if isinstance(track,dict) and track.get("label")=="person"]
                       if isinstance(tracks,list) else None)
            return payload
        super().__init__(None, observe, view, lambda:None, clock, lambda _:None,
                         feedback_pitch=feedback_pitch,
                         feedback_pitch_tolerance_deg=feedback_pitch_tolerance_deg)
        self.after_mono = after_mono
        self.stable_since = None
        self.reference = None
        self.settled = None
        frame = (view() or {}).get("result") or {}
        self.prior_frame = frame.get("source_frame_sequence")

    def diagnostics(self):
        return {**self.last_check, "frame":self.frame_metadata}

    def _pick_person(self, tracks, epoch):
        if self.selected_identity is not None:
            track_id, expected_epoch = self.selected_identity
            matching = [t for t in tracks if t.get("track_id") == track_id
                        and t.get("tracking_epoch") == expected_epoch and epoch == expected_epoch]
            return matching[0] if len(matching) == 1 else None
        if self.prefer_center:
            candidates = [t for t in tracks if t.get("track_id") is not None and t.get("tracking_epoch") == epoch]
            person = closest_to_image_center(candidates)
            if person is not None and len(candidates) > 1:
                self.selected_identity = (person["track_id"], epoch)
            return person
        return super()._pick_person(tracks, epoch)

    def poll(self):
        pose, now = self.observe(), self.clock()
        age = (pose.get("ages") or {}).get("head")
        actual = (pose.get("head_yaw"), pose.get("head_pitch"))
        self.last_check = {"checked_mono":now, "head_age_seconds":age,
                           "head_yaw_deg":actual[0], "head_pitch_deg":actual[1]}
        good = (finite(age) and 0 <= age <= .5
                and now-age > self.after_mono and all(finite(x) for x in actual)
                and -45 <= actual[0] <= 45 and self._pitch_matches(actual[1]))
        if not good:
            self.stable_since = self.reference = self.settled = None
            self.last_check["reason"] = ("head_feedback_not_fresh" if not finite(age) or not 0 <= age <= .5
                or now-age <= self.after_mono else "head_pitch_not_calibrated"
                if not self._pitch_matches(actual[1]) else "head_pose_not_eligible")
            return None
        if self.reference is None or max(abs(a-b) for a,b in zip(actual,self.reference)) > 1:
            self.stable_since, self.reference, self.settled = now, actual, None
        if self.settled is None:
            if now-self.stable_since < self.settle_seconds:
                self.last_check["reason"] = "head_not_settled"
                return None
            self.settled = {"head_yaw_deg":actual[0], "head_pitch_deg":actual[1],
                            "head_settled_mono":now}
        person, _ = self._visual_observation(self.settled, self.prior_frame, now)
        if (not person or not person.get("tracking_epoch") or person["tracking_epoch"] != self.frame_epoch
                or not self._pose_matches(self.settled)):
            self.last_check.update(reason="visual_frame_not_eligible", **self.settled)
            return None
        self.last_check.update(reason="unique_person_observed", **self.settled)
        if self.selected_identity is not None:
            self.last_check.update(reason="selected_person_observed", person_selection="image_center")
            person["person_selection"] = "image_center"
        return person


def run_head_search(controller, timeout=15, *, vendor_timeout=6, cancelled=None):
    """Check the current view, observe during HeadOnly, then sweep if needed.

    Current-view observation overlaps the existing quiet-playback wait.
    During our own HeadOnly goal, a visual candidate can end the vendor
    wait early, but must be re-observed after stopping that exact goal.
    Neither visual path fabricates vendor presence feedback.

    This method owns only a HeadOnly goal that it starts itcontroller.  A session
    already owned by the persistent policy is borrowed and left running.
    It never sends a base command; complete evidence remains available in
    ``last_search`` for diagnostics while callers can project a much
    smaller user-facing result.

    The timeout includes playback quiet time, vendor stop and sweep recovery.
    A borrowed session is observed but never stopped or replaced by a sweep.
    ``cancelled`` must be a nonblocking ownership/Stop generation check;
    the injected head_move also checks it atomically with command submission.
    """
    timeout = max(1., min(30., float(timeout)))
    vendor_timeout = max(.1, min(timeout, float(vendor_timeout)))
    caller_cancelled = cancelled or (lambda: False)
    cancelled = lambda: controller.stopping.is_set() or caller_cancelled()
    clock, sleep = controller.search_clock, controller.search_sleep
    with controller.operations:
        started = clock()
        deadline = started + timeout
        # Always leave room to stop a goal that this call starts itcontroller.
        vendor_deadline = min(started+vendor_timeout, deadline-min(2.,timeout*.25))
        before = controller.observe()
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
            with controller.lock:
                controller.last_search = copy.deepcopy(result)
            if owned:
                controller.yielded_until = max(controller.yielded_until, time.monotonic()+30)
            return result

        def idle(status):
            return (status.get("ready") is True and not status.get("last_error")
                    and status.get("stop_confirmed") is not False and not any(status.get(key) for key in
                        ("active","pending_start","owns_session","full_tracking_active")))

        def visual_probe(after, phase, *, selected_identity=None):
            if not callable(controller.search_vision) or controller.search_feedback_pitch is None:
                return None
            probe = CurrentViewObserver(controller.observe,controller.search_vision,clock,after_mono=after,
                feedback_pitch=controller.search_feedback_pitch,
                feedback_pitch_tolerance_deg=controller.search_feedback_pitch_tolerance_deg,
                prefer_center=phase == "quiet", selected_identity=selected_identity)
            visual_probes[phase] = probe
            return probe

        def visual_quiet(force=False):
            nonlocal visual_playback_checked
            if force or clock()-visual_playback_checked >= .25:
                if controller.playback_reader():
                    raise RuntimeError("Playback resumed during visual search")
                visual_playback_checked = clock()
            guard()

        def guard():
            if controller.stopping.is_set() or cancelled():
                raise HeadSearchCancelled("Head search cancelled")
            observation = controller.observe()
            blocked = controller._blocked(observation)
            if blocked:
                raise RuntimeError(f"Head search blocked: {blocked}")
            command = observation.get("command") or {}
            if command.get("controls_head") and command.get("phase") not in TERMINAL:
                raise RuntimeError("Another command owns head control")
            if controller.transport.snapshot().get("full_tracking_active"):
                raise RuntimeError("Vendor Full tracking owns head control")

        def calibrated_aim(evidence):
            value = controller.visual_aim(evidence)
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
                if not idle(controller.transport.snapshot()):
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
                pose = controller.observe()
                if after_stop is not None:
                    # An ACK precedes the native pitch reset on this firmware.
                    # Observe fresh stable feedback before any correction.
                    stable_since = stable_pose = None
                    while clock() < end:
                        visual_quiet()
                        if not idle(controller.transport.snapshot()):
                            raise RuntimeError("HeadOnly ownership changed during visual centering")
                        pose, now = controller.observe(), clock()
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
                    or abs(pose["head_pitch"]-controller.search_feedback_pitch) > controller.search_feedback_pitch_tolerance_deg
                    or not finite(pose.get("head_yaw"))
                    or abs(pose["head_yaw"]-evidence["head_yaw_deg"]) > 1)
                need_move = not aim["within_tolerance"] or restore
                if after_stop is not None:
                    post_stop_correction = {"attempted":False, "confirmed":False,
                        "reason":"native_stop_changed_head_pose" if restore else "visual_centering",
                        "target_yaw_deg":aim["target_yaw_deg"], "target_pitch_deg":controller.search_pitch,
                        "head_before":{"yaw":pose.get("head_yaw"),"pitch":pose.get("head_pitch")}}
                if not need_move and after_stop is None:
                    final, final_aim = evidence, aim
                else:
                    final = None
                    current_evidence, current_aim = evidence, aim
                    commands = []
                    for correction_index in range(max_corrections):
                        if need_move:
                            if not controller.head_move:
                                raise RuntimeError("Visual centering head command unavailable")
                            visual_quiet(force=True)
                            if not idle(controller.transport.snapshot()):
                                raise RuntimeError("HeadOnly ownership changed before visual centering command")
                            if clock()+.5 >= end:
                                raise RuntimeError("Visual centering budget exhausted")
                            sent_mono = clock()
                            receipt = controller.head_move(yaw=current_aim["target_yaw_deg"],
                                pitch=controller.search_pitch, timeout=min(2., end-clock()-.5),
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
                            if not idle(controller.transport.snapshot()):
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
                last_pose = controller.observe()
                last_age = (last_pose.get("ages") or {}).get("head")
                if (clock() >= deadline or not idle(controller.transport.snapshot())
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
                settled_pose = controller.observe()
                settled_age = (settled_pose.get("ages") or {}).get("head")
                if (not idle(controller.transport.snapshot())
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

        initial_status = controller.transport.snapshot()
        if initial_status.get("last_error"):
            raise RuntimeError(str(initial_status["last_error"]))
        if initial_status.get("active") and not initial_status.get("owns_session"):
            raise RuntimeError("External HeadOnly session owns head control")
        current_probe = visual_probe(started,"quiet") if idle(initial_status) else None
        current_person = None

        def correct_visible_pitch():
            # An already visible caller must not be discarded merely
            # because wake gaze used a different pitch. Retain yaw and
            # confirm a new calibrated frame before any target binding.
            nonlocal current_probe, current_view_correction
            if (current_view_correction is not None or current_probe is None
                    or not controller.head_move or not idle(controller.transport.snapshot())):
                return
            pose, now = controller.observe(), clock()
            age = (pose.get("ages") or {}).get("head")
            yaw, pitch = pose.get("head_yaw"), pose.get("head_pitch")
            if (not finite(age) or not 0 <= age <= .5 or not finite(yaw)
                    or not -45 <= yaw <= 45 or not finite(pitch)
                    or current_probe._pitch_matches(pitch)):
                return
            view = controller.search_vision() or {}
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
                "target_pitch_deg": controller.search_pitch, "reason": "visible_person_pitch_correction",
                "sent_mono": clock()}
            controller.head_move(yaw=yaw, pitch=controller.search_pitch,
                timeout=max(.01, min(2., vendor_deadline-clock())), cancelled=cancelled)
            current_probe = visual_probe(clock(), "quiet")

        # The Agent commonly speaks a short acknowledgement immediately
        # before calling this endpoint.  Do not let that playback become
        # the sound target; require an idle playback tail first.
        quiet_since = None
        while clock() < vendor_deadline:
            guard()
            try:
                playback = controller.playback_reader()
            except Exception as error:
                raise RuntimeError(f"Head search playback state unavailable: {error}") from error
            now = clock()
            if playback:
                quiet_since = None
            if not playback and quiet_since is None:
                quiet_since = now
            if not playback:
                correct_visible_pitch()
            current_person = (current_probe.poll() if current_probe and
                idle(controller.transport.snapshot()) else None)
            correction_pending = (current_view_correction is not None and current_person is None
                and clock()-current_view_correction["sent_mono"] < 2.)
            if (quiet_since is not None and now - quiet_since >= controller.release_delay
                    and not correction_pending):
                break
            sleep(min(.1, max(0., vendor_deadline - now)))
        if quiet_since is None or clock() - quiet_since < controller.release_delay:
            raise RuntimeError("Head search playback did not become idle")
        timings["quiet_ms"] = round((clock()-started)*1000,1)

        guard()
        status = controller.transport.snapshot()
        if current_person and idle(status):
            visual_quiet(force=True)
            status = controller.transport.snapshot()
            # The quiet-state check above may be slower than one detector
            # interval. Prefer a newer same-pose frame when one arrived;
            # otherwise center_visual consumes the validated frame before
            # performing any further IPC.
            refreshed = current_probe.poll()
            if refreshed is not None:
                current_person = refreshed
        if (current_person and idle(status) and current_probe._pose_matches(current_person)
                and clock()-current_person["received_monotonic"] <= .75):
            current_error = None
            if controller.visual_aim is not None:
                try:
                    current_person = center_visual(current_person)
                except Exception as error:
                    current_error = error
            after = controller.observe()
            result = save_result({
                "completed":current_error is None, "person_observed":current_error is None,
                "reason": "cancelled" if isinstance(current_error,HeadSearchCancelled) else
                          str(current_error) if current_error else "person_observed",
                "feedback":status.get("feedback"), "vendor_person_observed":False,
                "vendor_started":False, "pitch_correction_required":False,
                "expected_feedback_pitch_deg":controller.search_feedback_pitch,
                "feedback_pitch_tolerance_deg":controller.search_feedback_pitch_tolerance_deg,
                "evidence_source":"calibrated_visual_centering" if visual_centering and
                                  visual_centering["commanded"] else "current_view_visual",
                "visual_evidence":current_person if current_error is None else None,
                "sweep":None, "borrowed_session":False, "stop_confirmed":True, "stop_error":None,
                "head_before":{"yaw":before.get("head_yaw"),"pitch":before.get("head_pitch")},
                "head_after":{"yaw":after.get("head_yaw"),"pitch":after.get("head_pitch")},
                "started_mono":started, "completed_mono":clock(),
                "elapsed_ms":round((clock()-started)*1000,1), "observed_at":time.time()}, True)
            if current_error:
                raise current_error
            return result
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
                controller.transport.start_tracking(timeout=max(.01, min(3., vendor_deadline-clock())),
                                              cancelled=cancelled)
                vendor_started = True
                goal_id = controller.transport.snapshot().get("goal_id")
                concurrent_probe = visual_probe(clock(),"concurrent")
            while clock() < vendor_deadline:
                guard()
                status = controller.transport.snapshot()
                if goal_id is not None and status.get("goal_id") != goal_id:
                    raise RuntimeError("HeadOnly goal ownership changed during search")
                observed_feedback = status.get("feedback")
                if status.get("last_error"):
                    raise RuntimeError(str(status["last_error"]))
                if (not status.get("active") and not status.get("pending_start")
                        and not status.get("owns_session")):
                    raise RuntimeError("Vendor HeadOnly session ended during search")
                if (controller.visual_aim is None and observed_feedback == 5
                        and (status.get("feedback_age_ms") or 0) <= 1000):
                    found = True
                    break
                visual_candidate = concurrent_probe.poll() if concurrent_probe else None
                if visual_candidate:
                    visual_quiet(force=True)
                    if controller.visual_aim is not None:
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
                    status = controller.transport.snapshot()
                    if goal_id is not None and status.get("goal_id") != goal_id:
                        raise RuntimeError("HeadOnly goal ownership changed; foreign goal left untouched")
                    controller.transport.stop_tracking(timeout=max(.01,min(2.,deadline-clock())))
                    stopped = controller.transport.snapshot()
                    if (stopped.get("active") or stopped.get("owns_session") or stopped.get("pending_start")
                            or stopped.get("stop_confirmed") is False):
                        raise RuntimeError("HeadOnly stop did not release its session")
                except Exception as error:
                    stop_error = str(error)

        timings["vendor_ms"] = round((clock()-vendor_started_at)*1000,1)
        if visual_candidate and not search_error and not stop_error and controller.visual_aim is not None:
            recheck_started = clock()
            try:
                visual_evidence = center_visual(visual_candidate, aim=candidate_aim,
                                                after_stop=recheck_started)
                found = True
            except Exception as error:
                found, search_error = False, error
            timings["post_stop_visual_ms"] = round((clock()-recheck_started)*1000,1)
        if visual_candidate and not search_error and not stop_error and controller.visual_aim is None:
            recheck_started = clock()
            recheck_deadline = min(deadline, recheck_started+1.5)
            stopped_probe = visual_probe(recheck_started,"post_stop")
            post_stop_correction = {"attempted":False, "confirmed":False,
                "reason":"not_required", "target_yaw_deg":visual_candidate["head_yaw_deg"],
                "target_pitch_deg":controller.search_pitch, "elapsed_ms":0.}
            stable_since = stable_pose = correction_started = None
            try:
                while clock() < recheck_deadline:
                    visual_quiet()
                    if not idle(controller.transport.snapshot()):
                        raise RuntimeError("HeadOnly ownership changed during visual recheck")
                    # Native Stop resets head pitch on this firmware. Wait
                    # for its post-stop pose to settle before correcting it;
                    # never race a still-moving reset or start another goal.
                    pose, now = controller.observe(), clock()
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
                        if not controller.head_move:
                            raise RuntimeError("Post-stop head correction unavailable")
                        yaw = visual_candidate["head_yaw_deg"]
                        if not -38 <= yaw <= 38:
                            raise RuntimeError("Post-stop head correction yaw outside command limits")
                        # Correct exactly once; a failed same-person recheck
                        # must not turn into a sweep that can select someone else.
                        recheck_deadline = min(deadline,recheck_started+5.)
                        visual_quiet(force=True)
                        if not idle(controller.transport.snapshot()):
                            raise RuntimeError("HeadOnly ownership changed before visual correction")
                        if clock()+.5 >= recheck_deadline:
                            raise RuntimeError("Post-stop head correction budget exhausted")
                        correction_started = clock()
                        post_stop_correction.update(attempted=True, reason="native_stop_changed_head_pose",
                            head_before={"yaw":actual[0],"pitch":actual[1]}, sent_mono=correction_started)
                        controller.head_move(yaw=yaw,pitch=controller.search_pitch,
                            timeout=max(.01,min(2.,recheck_deadline-clock()-.5)),cancelled=cancelled)
                        stopped_probe = visual_probe(clock(),"post_stop")
                    candidate = stopped_probe.poll()
                    if candidate:
                        if any(candidate.get(key) != visual_candidate.get(key) for key in ("track_id","tracking_epoch")):
                            raise RuntimeError("Visual search target changed after stopping")
                        visual_quiet(force=True)
                        if (idle(controller.transport.snapshot()) and stopped_probe._pose_matches(candidate)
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

        vendor_person_observed = (observed_feedback == 5 if controller.visual_aim is not None else
                                  found and visual_evidence is None)
        after_vendor = controller.observe()
        actual_pitch = after_vendor.get("head_pitch")
        pitch_correction = (found or controller.visual_aim is not None and observed_feedback == 5) and controller.search_feedback_pitch is not None and (
            not finite(actual_pitch) or abs(actual_pitch-controller.search_feedback_pitch)
            > controller.search_feedback_pitch_tolerance_deg)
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
        if not search_error and not stop_error and not found and owned_here and controller.head_move and controller.search_vision:
            last_playback_check = float('-inf')
            sweep_playback_active = False
            def sweep_guard():
                nonlocal last_playback_check, sweep_playback_active
                guard()
                current = controller.transport.snapshot()
                if current.get("active") or current.get("pending_start") or current.get("owns_session"):
                    raise RuntimeError("A HeadOnly session acquired head control during sweep")
                # Quiet playback remains required throughout the head sweep.
                if clock()-last_playback_check >= .25:
                    sweep_playback_active = controller.playback_reader()
                    # Space requests after completion. A slow HTTP read
                    # must not make every following guard immediately poll
                    # again and consume the remaining pose/search budget.
                    last_playback_check = clock()
                if sweep_playback_active:
                    raise RuntimeError("Playback resumed during head search")

            sweep_runner = BoundedHeadSweep(controller.head_move, controller.observe, controller.search_vision,
                sweep_guard, clock, sleep, pitch=controller.search_pitch, feedback_pitch=controller.search_feedback_pitch,
                feedback_pitch_tolerance_deg=controller.search_feedback_pitch_tolerance_deg)
            try:
                sweep_started = clock()
                sweep = sweep_runner.run(deadline, cancelled,
                    initial_yaw=after_vendor.get("head_yaw") if pitch_correction or
                        controller.visual_aim is not None and observed_feedback == 5 else None)
                found = sweep["person_observed"]
                if found and controller.visual_aim is not None:
                    visual_evidence = center_visual(sweep["visual_evidence"])
            except Exception as error:
                sweep = getattr(sweep_runner, 'result', None)
                found = False
                search_error = error
            finally:
                timings["sweep_ms"] = round((clock()-sweep_started)*1000,1)

        after = controller.observe()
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
            "expected_feedback_pitch_deg": controller.search_feedback_pitch,
            "feedback_pitch_tolerance_deg": controller.search_feedback_pitch_tolerance_deg,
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
