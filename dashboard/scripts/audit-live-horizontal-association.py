#!/usr/bin/env python3
"""Read-only live audit of a saved horizontal-bearing component and fresh LiDAR.

The endpoint used is the joint calibration snapshot.  The script does not start
recording and does not call any head/base action.  Candidate LiDAR clusters are
diagnostic only and never become a verified range association automatically.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import sys
import threading
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dashboard/src"))
from approach_perception import ApproachPerception


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"),
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))


def _get(url, timeout):
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _bearing(model, u):
    sign = model.get("robot_bearing_sign", 1)
    if sign not in (-1, 1):
        raise ValueError("invalid robot bearing sign")
    return sign * math.degrees(math.atan(model["tan_slope_per_pixel"] * u + model["tan_intercept"]))


def _people(snapshot, model):
    result = ((snapshot.get("vision") or {}).get("result") or {})
    if (result.get("source_width") != model.get("source_width")
            or result.get("source_height") != model.get("source_height")):
        return [], "detector_source_dimensions_changed"
    values = []
    for track in result.get("tracks") or []:
        if (track.get("label") != "person" or track.get("track_state") != "confirmed"
                or track.get("missed_frames", 0) != 0):
            continue
        box = track.get("bbox") or {}
        if not all(_finite(box.get(key)) for key in ("x1", "x2", "y1", "y2")):
            continue
        left, right = _bearing(model, box["x1"]), _bearing(model, box["x2"])
        values.append({
            "track_id": track.get("track_id", track.get("id")),
            "bearing_deg": _bearing(model, (box["x1"] + box["x2"]) / 2),
            "bearing_interval_deg": [min(left, right), max(left, right)],
            "bbox": {key: box[key] for key in ("x1", "y1", "x2", "y2")},
        })
    return values, None


def _clusters(scan, interval, mount, gap=0.25, bearing_sign=1):
    ranges = scan.get("ranges") or []
    required = (scan.get("angle_min"), scan.get("angle_increment"),
                scan.get("range_min"), scan.get("range_max"))
    if not ranges or not all(_finite(value) for value in required):
        return []
    amin, increment, rmin, rmax = required
    yaw = math.radians(mount["yaw_deg"])
    tx, ty = mount["translation"][:2]
    selected = []
    for index, distance in enumerate(ranges):
        if not _finite(distance) or not rmin < distance < rmax:
            continue
        angle = amin + index * increment + yaw
        x, y = tx + distance * math.cos(angle), ty + distance * math.sin(angle)
        bearing = bearing_sign * math.degrees(math.atan2(y, x))
        if interval[0] <= bearing <= interval[1]:
            selected.append((index, math.hypot(x, y), bearing))
    groups = []
    for item in selected:
        if (not groups or item[0] != groups[-1][-1][0] + 1
                or abs(item[1] - groups[-1][-1][1]) > gap):
            groups.append([])
        groups[-1].append(item)
    return [{"points": len(group),
             "distance_median": statistics.median(item[1] for item in group),
             "bearing_median_deg": statistics.median(item[2] for item in group),
             "scan_index_range": [group[0][0], group[-1][0]]}
            for group in groups if len(group) >= 3]


def audit(base_url, profile, count=12, interval_seconds=0.25, timeout_seconds=8):
    model = profile.get("model") or {}
    if (profile.get("schema") != "m1-horizontal-bearing-profile/v1"
            or profile.get("component_verified") is not True or model.get("verified") is not True):
        raise ValueError("horizontal bearing component is not verified")
    mount = profile.get("lidar_mount_observation") or {}
    snapshots, errors = [], []
    for index in range(count):
        try:
            value = _get(base_url.rstrip("/") + "/api/approach/calibration/sample", timeout_seconds)
            people, people_error = _people(value, model)
            scan = ((value.get("sensors") or {}).get("scan") or {})
            for person in people:
                person["lidar_candidate_clusters"] = (_clusters(scan, person["bearing_interval_deg"], mount,
                    bearing_sign=model.get("robot_bearing_sign", 1))
                    if mount.get("observed_consistent") is True else [])
            head = ((value.get("sensors") or {}).get("head") or {})
            snapshots.append({
                "server_mono": value.get("server_mono"),
                "vision_sequence": ((value.get("vision") or {}).get("result") or {}).get("source_frame_sequence"),
                "vision_age_seconds": (value.get("vision") or {}).get("age_seconds"),
                "vision_error": people_error,
                "people": people,
                "scan_sequence": scan.get("sequence"), "scan_age_ms": scan.get("age_ms"),
                "scan_valid_count": scan.get("valid_count"),
                "head_yaw_deg": head.get("yaw_deg"), "head_pitch_deg": head.get("pitch_deg"),
            })
        except Exception as error:  # network/JSON failures are evidence, not retries hidden from the report
            errors.append({"sample": index, "error": str(error)})
        if index + 1 < count:
            time.sleep(interval_seconds)
    scan_sequences = [item["scan_sequence"] for item in snapshots if isinstance(item["scan_sequence"], int)]
    scan_ages = [item["scan_age_ms"] for item in snapshots if _finite(item["scan_age_ms"])]
    persons = [person for item in snapshots for person in item["people"]]
    reference = profile.get("head_reference") or {}
    yaw = [item["head_yaw_deg"] for item in snapshots if _finite(item["head_yaw_deg"])]
    pitch = [item["head_pitch_deg"] for item in snapshots if _finite(item["head_pitch_deg"])]
    head_in_scope = bool(yaw and pitch and abs(statistics.median(yaw)-reference.get("yaw_deg_median", 999)) <= 2
                         and abs(statistics.median(pitch)-reference.get("pitch_deg_median", 999)) <= 0.5)
    scan_fresh = bool(scan_sequences and len(set(scan_sequences)) >= 2 and scan_ages and max(scan_ages) <= 1500)
    association_observed = any(person["lidar_candidate_clusters"] for person in persons)
    return {
        "schema": "m1-live-horizontal-association-audit/v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "read_only": True, "recording_started": False, "head_actions_sent": 0, "base_actions_sent": 0,
        "profile_id": profile["profile_id"], "samples_requested": count,
        "samples_received": len(snapshots), "errors": errors,
        "checks": {"head_pose_in_component_scope": head_in_scope,
                   "fresh_advancing_lidar": scan_fresh,
                   "visible_person_observed": bool(persons),
                   "candidate_lidar_cluster_observed": association_observed,
                   "range_association_verified": False},
        "decision": ("candidate_cluster_observed_but_range_association_still_requires_known-position_validation"
                     if association_observed else "no_visible_person_for_live_association" if not persons
                     else "visible_person_without_unambiguous_candidate_cluster"),
        "snapshots": snapshots,
    }


def _api(base_url, path, payload=None, timeout=3):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(base_url.rstrip("/")+path, data=data,
        headers={"Accept":"application/json", "Content-Type":"application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _idle(preflight, head, preparation_id=None):
    """Inspect ownership and physical state; never cancel somebody else's work."""
    robot = (preflight.get("motion") or {}).get("robot") or {}
    if (robot.get("is_on_car") != 1 or robot.get("is_on_charger") != 0
            or robot.get("is_charging") not in (False, 0)
            or any(robot.get(k) != 0 for k in ("left_wheel_speed", "right_wheel_speed"))):
        raise ValueError("robot_must_be_mounted_off_charger_and_stopped")
    if (preflight.get("controller", {}).get("active") is not False
            or head.get("enabled") is not False):
        raise ValueError("another_controller_is_active_or_unknown")
    for value in (preflight.get("native_session") or {}, head.get("vendor") or {}):
        if (value.get("ready") is not True or any(value.get(k) for k in
                ("active", "owns_session", "pending_start", "full_tracking_active", "cleanup_pending"))):
            raise ValueError("another_head_or_fullplan_owner_is_active_or_unknown")
    native = preflight["native_session"]
    preparation = native.get("preparation") or {}
    if preparation.get("pending") or (native.get("preparation_owned") and
            native.get("preparation_id") != preparation_id):
        raise ValueError("another_preparation_owner_is_active")
    return {k:robot.get(k) for k in ("is_on_car", "is_on_charger", "is_charging",
                                    "left_wheel_speed", "right_wheel_speed")}


class HeadMonitor:
    """Read current head feedback independently of slower joint snapshots."""
    def __init__(self, request):
        self.request, self.samples, self.errors = request, [], []
        self.done, self.lock = threading.Event(), threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        while not self.done.is_set():
            try:
                value = self.request("/api/approach/sensors", timeout=.7)
                head = (value.get("sensors") or {}).get("head") or {}
                item = {k:head.get(k) for k in ("yaw_deg","pitch_deg","sequence","received_mono")}
                with self.lock:
                    if len(self.samples) < 1000:
                        self.samples.append(item)
            except Exception as error:
                with self.lock:
                    if len(self.errors) < 30:
                        self.errors.append(str(error))
            self.done.wait(.04)

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.samples)

    def stop(self):
        self.done.set()
        self.thread.join(timeout=1.)


def geometry_observation(provider, records, identity=None, head_samples=()):
    """Reuse production geometry without inventing a sound or caller context.

    Production fusion intentionally computes candidates before refusing a new
    caller lock. Only those candidates are inspected; no lock is manufactured.
    The last captured robot time is the evaluation clock, never the PC clock.
    """
    now = records[-1]["collected_mono"]
    latest = records[-1].get("vision", {}).get("result", {})
    people = [p for p in latest.get("tracks", []) if p.get("label") == "person"]
    if (len(people) != 1 or people[0].get("track_state") != "confirmed"
            or people[0].get("missed_frames", 0) != 0):
        return {"geometry_available":False, "reason":"unique_confirmed_person_required"}, identity
    seen = {"track_id":people[0].get("track_id"), "tracking_epoch":latest.get("tracking_epoch")}
    if seen["track_id"] is None or not seen["tracking_epoch"] or people[0].get("tracking_epoch") != seen["tracking_epoch"]:
        return {"geometry_available":False, "reason":"person_identity_unavailable"}, identity
    if identity is not None and identity != seen:
        return {"geometry_available":False, "reason":"observed_person_changed"}, identity
    identity = seen
    result = {"geometry_available":False, "reason":"geometry_unavailable", "observed_identity":identity}
    failures = []
    fusion_records = records + [{"collected_mono":h["received_mono"],"sensors":{"head":h}}
        for h in head_samples if _finite(h.get("received_mono")) and h["received_mono"] <= now+.001]
    fusion_records.sort(key=lambda r:r["collected_mono"])
    # A newer pose sample may cover an earlier frame's receipt uncertainty.
    # Use only records already captured by this evaluation time.
    for record in reversed(records):
        frame = (record.get("vision") or {}).get("result") or {}
        tracks = [p for p in frame.get("tracks", []) if p.get("label") == "person"]
        if (frame.get("tracking_epoch") != identity["tracking_epoch"] or len(tracks) != 1
                or tracks[0].get("track_id") != identity["track_id"]):
            continue
        fused = provider._resolve_record(record, fusion_records, sound=None, now=now,
            development=True, association_mode="post_vendor_head_aim")
        result["expected_call_gate"] = "current_utterance_sound_unavailable"
        if fused.get("reason") != "current_utterance_sound_unavailable":
            failures.append(fused.get("reason") or "geometry_unavailable")
            continue
        candidates = fused.get("candidates") or []
        if len(candidates) != 1 or not candidates[0].get("range_available"):
            failures.append((candidates[0].get("reason") if len(candidates)==1 else "ambiguous_geometry") or "range_unavailable")
            continue
        candidate = candidates[0]
        vision, scan, _, transforms = provider._inputs(record, records, development=True)
        point = candidate["point"]
        target = {"track_id":identity["track_id"], "tracking_epoch":identity["tracking_epoch"],
            "position_base_m":{"x":point[0], "y":point[1]}, "distance_m":candidate["distance_m"],
            "bearing_deg":math.degrees(math.atan2(point[1], point[0])), "frame":transforms["base_frame"],
            "observation_mono":min(vision["result"]["source_capture_mono"], scan["stamp_mono"]),
            "uncertainty_m":candidate["uncertainty_m"]}
        if point[0] <= 0:
            return {**result,"reason":"person_outside_front_hemisphere"}, identity
        matches, evidence = provider._native_match(record, target, vision, transforms, now, development=True)
        # Preserve the runtime check against the newest native observation too;
        # an older matching polar must not hide a subsequent mismatch or loss.
        latest_matches, latest_evidence = provider._native_match(records[-1], target, vision, transforms, now, development=True)
        result.update(geometry_available=True, reason=None if matches and latest_matches else
            (latest_evidence.get("reason") if not latest_matches else evidence.get("reason")),
            candidate=target, head_pose=fused.get("head_pose_evidence"),
            geometric_native_match=bool(matches and latest_matches), native_evidence=evidence,
            latest_native_evidence=latest_evidence)
        return result, identity
    result["reason"] = failures[0] if failures else "geometry_unavailable"
    result["blocking_reasons"] = sorted(set(failures))
    return result, identity


def production_audit(base_url, profile, config, *, execute=False, seconds=6,
                     request=None, clock=time.monotonic, sleep=time.sleep, head_monitor_factory=HeadMonitor):
    """Bounded metadata-only diagnostic; the only writes own a polar producer."""
    audit_started = clock()
    report = {"schema":"m1-person-geometry-diagnostic/v1", "scope":"person_geometry_only", "metadata_only":True,
        "created_at":datetime.now(timezone.utc).isoformat(), "executed":execute,
        "caller_binding_verified":False, "motion_ready":False, "movement_requested":False,
        "identity_verified":False, "target_lock_verified":False,
        "head_actions_sent":0, "base_actions_sent":0, "audio_recorded":False, "images_recorded":False,
        "sample_seconds":max(.5,min(15.,float(seconds))), "samples":[], "observations":[],
        "preparation_attempted":False, "cleanup_confirmed":True, "passed":False,
        "sampling_elapsed_seconds":None, "elapsed_seconds":0.,
        "note":"Checks person geometry and polar agreement only; no utterance, sound direction or caller lock is created."}
    if not execute:
        return report
    request = request or (lambda path,payload=None,timeout=3:_api(base_url,path,payload,timeout))
    provider = ApproachPerception(None,None,None,None,config={**config,"profile":profile})
    report.update(profile_id=profile.get("profile_id"), profile_fingerprint=provider.profile_fingerprint)
    token = monitor = None
    sampling_started = None
    identity = None
    try:
        before, head = request("/api/approach/preflight"), request("/api/audio/head-tracking")
        report["robot_before"] = _idle(before,head)
        if before.get("perception",{}).get("profile_id") != profile.get("profile_id"):
            raise ValueError("runtime_profile_id_does_not_match_local_profile")
        monitor = head_monitor_factory(request)
        monitor.start()
        # The server may enable the producer even if its HTTP reply is lost.
        # Without the returned token we cannot claim ownership or clean it up.
        report.update(preparation_attempted=True, cleanup_confirmed=False)
        prepared = request("/api/approach/calibration/preparation",{"enabled":True})
        report["preparation"] = copy.deepcopy(prepared.get("preparation"))
        prep = prepared.get("preparation") or {}
        if prepared.get("preparation_owned"):
            token = prepared.get("preparation_id")
            report["cleanup_confirmed"] = False
            if not token:
                raise ValueError("owned_preparation_token_missing")
        elif (prepared.get("preparation_owned") is False and prep.get("borrowed") is True
                and prep.get("pending") is False):
            report["cleanup_confirmed"] = True  # Explicitly borrowed; no producer to release.
        if prep.get("ready") is not True or prep.get("pending"):
            raise ValueError("polar_preparation_not_ready")
        sampling_started = clock()
        deadline = sampling_started+report["sample_seconds"]
        while clock() < deadline:
            # The deadline limits new requests, not the timeout of an already
            # started request. A final healthy response may arrive just after
            # it; shrinking its timeout to a few ms creates a false failure.
            preflight = request("/api/approach/preflight", timeout=3.)
            if clock() >= deadline:
                break
            head = request("/api/audio/head-tracking", timeout=3.)
            _idle(preflight,head,token)
            if clock() >= deadline:
                break
            sample = request("/api/approach/calibration/sample", timeout=3.)
            stamp = sample.get("server_mono")
            if not _finite(stamp) or (report["samples"] and stamp <= report["samples"][-1]["collected_mono"]):
                raise ValueError("robot_sample_clock_invalid_or_restarted")
            record = {"collected_mono":stamp,
                "vision":provider._metadata_only("vision",sample.get("vision") or {}),
                "sensors":provider._metadata_only("sensors",sample.get("sensors") or {}),
                "native":provider._metadata_only("native",sample.get("native_target") or {})}
            report["samples"].append(record)
            recent = [r for r in report["samples"] if stamp-r["collected_mono"] <= 2]
            observation, identity = geometry_observation(provider,recent,identity,monitor.snapshot())
            report["observations"].append({"evaluated_robot_mono":stamp,**observation})
            if observation.get("reason") == "observed_person_changed":
                raise ValueError("observed_person_changed")
            sleep(max(0.,min(.1,deadline-clock())))
    except Exception as error:
        report["error"] = str(error)
    finally:
        if sampling_started is not None:
            report["sampling_elapsed_seconds"] = round(clock()-sampling_started, 3)
        if monitor:
            monitor.stop()
            report["head_samples"] = monitor.snapshot()
            report["head_sampling_errors"] = monitor.errors
        if token:
            try:
                released = request("/api/approach/calibration/preparation",{"enabled":False,"preparation_id":token})
                report["cleanup_confirmed"] = (released.get("preparation_id") != token or
                    not released.get("preparation_owned") and not (released.get("preparation") or {}).get("pending"))
            except Exception as error:
                report["cleanup_error"] = str(error)
        try:
            after, head = request("/api/approach/preflight"), request("/api/audio/head-tracking")
            report["robot_after"] = _idle(after,head)
        except Exception as error:
            report["final_state_error"] = str(error)
        report["elapsed_seconds"] = round(clock()-audit_started, 3)
    good = [v for v in report["observations"] if v.get("geometry_available") and v.get("geometric_native_match")]
    report["matching_observations"] = len(good)
    report["passed"] = bool(good and report["observations"][-1].get("geometric_native_match")
        and report["cleanup_confirmed"] and not any(report.get(k) for k in ("error","cleanup_error","final_state_error")))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--production-geometry", action="store_true", help="Use production geometry with no caller context; default is plan only")
    parser.add_argument("--execute", action="store_true", help="Collect bounded metadata in production-geometry mode")
    parser.add_argument("--seconds", type=float, default=6)
    parser.add_argument("--config", type=Path, default=ROOT/"dashboard/config/dashboard.json")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=12)
    parser.add_argument("--interval-seconds", type=float, default=0.25)
    args = parser.parse_args(argv)
    try:
        if args.production_geometry:
            profile_path = args.profile or ROOT/"dashboard/data/approach-calibration.json"
            result = production_audit(args.base_url,
                _load(profile_path),
                _load(args.config)["person_approach"], execute=args.execute, seconds=args.seconds)
            result["input_files"] = {name:{"path":str(path.resolve()),"sha256":hashlib.sha256(path.read_bytes()).hexdigest()}
                for name,path in (("profile",profile_path),("config",args.config))}
        else:
            if args.profile is None:
                parser.error("--profile is required for the legacy horizontal component audit")
            result = audit(args.base_url, _load(args.profile), max(1, args.count), max(0, args.interval_seconds))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True,
                                          allow_nan=False) + "\n", encoding="utf-8")
    except Exception as error:
        print(f"audit failed: {error}", file=sys.stderr)
        return 2
    print(f"audit written to {args.output.resolve()}")
    if args.production_geometry:
        print(json.dumps({k:result.get(k) for k in ("executed","passed","matching_observations","sampling_elapsed_seconds",
            "elapsed_seconds","cleanup_confirmed","error","cleanup_error","final_state_error")},ensure_ascii=False))
        return 1 if args.execute and not result["passed"] else 0
    print("decision=" + result["decision"])
    print("checks=" + json.dumps(result["checks"], ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
