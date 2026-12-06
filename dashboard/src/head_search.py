"""Bounded head-only search using the manufacturer's high-level head control.

This module never commands the base and never creates vendor Action feedback.
The caller must release its own HeadOnly goal before handing over head control.
"""
from __future__ import annotations

import math


class HeadSearchCancelled(RuntimeError):
    pass


def finite(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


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
