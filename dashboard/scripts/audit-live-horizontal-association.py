#!/usr/bin/env python3
"""Read-only live audit of a saved horizontal-bearing component and fresh LiDAR.

Production mode consumes cached perception metadata, preserving its timestamps.
Legacy component mode uses the joint calibration snapshot. Neither mode starts
recording or calls head/base actions; diagnostic geometry never grants a lock.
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


def _idle(preflight, head, preparation_id=None, *, allow_charging_metadata_only=False):
    """Inspect ownership and physical state; never cancel somebody else's work."""
    robot = (preflight.get("motion") or {}).get("robot") or {}
    charging = (robot.get("is_on_charger") != 0 or robot.get("is_charging") not in (False, 0))
    if (robot.get("is_on_car") != 1 or charging and not allow_charging_metadata_only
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


# Half a second is enough because each record carries bounded 1 s scan and
# 1.5 s head callback histories. A larger JSON window delays evaluation until
# otherwise fresh evidence has expired on the robot clock.
OBSERVATIONS_PATH = "/api/approach/diagnostics/observations?seconds=0.5&latest_only=true&sample=true"


def _cached_observations(provider, value, previous_server_mono=None):
    """Validate the server clock/profile without freshening cached source data."""
    if not isinstance(value, dict) or value.get("schema") != "m1-perception-observations/v1":
        raise ValueError("cached_observations_schema_invalid")
    if (value.get("profile_id") != provider.profile.get("profile_id") or
            value.get("profile_fingerprint") != provider.profile_fingerprint):
        raise ValueError("runtime_profile_does_not_match_local_profile")
    stamp = value.get("server_mono")
    if not _finite(stamp) or previous_server_mono is not None and stamp <= previous_server_mono:
        raise ValueError("robot_sample_clock_invalid_or_restarted")
    rows = value.get("records")
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("cached_observations_records_invalid")
    records, previous = [], None
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("cached_observations_record_invalid")
        collected = row.get("collected_mono")
        if (not _finite(collected) or collected > stamp or collected < stamp-2.001 or
                previous is not None and collected <= previous):
            raise ValueError("cached_observations_record_clock_invalid")
        previous = collected
        if any(not isinstance(row.get(name), dict) for name in ("vision", "sensors", "native", "errors")):
            raise ValueError("cached_observations_metadata_invalid")
        records.append({"collected_mono":collected,
            **{name:provider._metadata_only(name,row[name]) for name in ("vision","sensors","native")},
            "errors":{key:error for key,error in row["errors"].items() if isinstance(error,str)}})
    return stamp, records


def _append_unique_records(saved, records):
    """Overlapping windows may repeat a frame, but cannot change its history."""
    known = {row["collected_mono"]:row for row in saved}
    for row in records:
        stamp = row["collected_mono"]
        if stamp in known:
            if row != known[stamp]:
                raise ValueError("cached_observations_record_changed")
            continue
        if saved:
            if stamp <= saved[-1]["collected_mono"]:
                raise ValueError("cached_observations_history_reordered")
            before = saved[-1]["vision"].get("result") or {}
            after = row["vision"].get("result") or {}
            if before.get("tracking_epoch") == after.get("tracking_epoch"):
                for key in ("source_frame_sequence", "received_monotonic", "source_capture_mono"):
                    old, new = before.get(key), after.get(key)
                    if _finite(old) and _finite(new) and new < old:
                        raise ValueError("cached_observations_frame_clock_restarted")
        saved.append(row)
        known[stamp] = row


def geometry_observation(provider, records, identity=None, *, now=None):
    """Reuse production geometry without inventing a sound or caller context.

    Production fusion intentionally computes candidates before refusing a new
    caller lock. Only those candidates are inspected; no lock is manufactured.
    Evaluation uses the snapshot's current robot clock, never the PC clock or
    the time of a potentially stale cached record.
    """
    if not records:
        return {"geometry_available":False,"reason":"no_post_preparation_records"}, identity
    if not _finite(now) or now < records[-1]["collected_mono"]:
        raise ValueError("geometry_evaluation_clock_invalid")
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
    # A newer pose sample may cover an earlier frame's receipt uncertainty.
    # Use only records already captured by this evaluation time.
    for record in reversed(records):
        frame = (record.get("vision") or {}).get("result") or {}
        tracks = [p for p in frame.get("tracks", []) if p.get("label") == "person"]
        if (frame.get("tracking_epoch") != identity["tracking_epoch"] or len(tracks) != 1
                or tracks[0].get("track_id") != identity["track_id"]):
            continue
        fused = provider._resolve_record(record, records, sound=None, now=now,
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
                     request=None, clock=time.monotonic, sleep=time.sleep,
                     allow_charging_metadata_only=False):
    """Bounded metadata-only diagnostic; the only writes own a polar producer."""
    audit_started = clock()
    report = {"schema":"m1-person-geometry-diagnostic/v1", "scope":"person_geometry_only", "metadata_only":True,
        "created_at":datetime.now(timezone.utc).isoformat(), "executed":execute,
        "caller_binding_verified":False, "motion_ready":False, "movement_requested":False,
        "identity_verified":False, "target_lock_verified":False,
        "head_actions_sent":0, "base_actions_sent":0, "audio_recorded":False, "images_recorded":False,
        "sample_seconds":max(.5,min(15.,float(seconds))), "samples":[], "observations":[], "snapshots":[],
        "observation_source":"cached_production_perception",
        "preparation_attempted":False, "cleanup_confirmed":True, "passed":False,
        "sampling_elapsed_seconds":None, "elapsed_seconds":0.,
        "charging_metadata_only_exception":bool(allow_charging_metadata_only),
        "note":"Checks person geometry and polar agreement only; no utterance, sound direction or caller lock is created."}
    if not execute:
        return report
    request = request or (lambda path,payload=None,timeout=3:_api(base_url,path,payload,timeout))
    provider = ApproachPerception(None,None,None,None,config={**config,"profile":profile})
    report.update(profile_id=profile.get("profile_id"), profile_fingerprint=provider.profile_fingerprint)
    token = None
    sampling_started = None
    identity = None
    try:
        before, head = request("/api/approach/preflight"), request("/api/audio/head-tracking")
        report["robot_before"] = _idle(before,head,
            allow_charging_metadata_only=allow_charging_metadata_only)
        if before.get("perception",{}).get("profile_id") != profile.get("profile_id"):
            raise ValueError("runtime_profile_id_does_not_match_local_profile")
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
        # Anchor on the robot clock after enable completes. Earlier records
        # may contain another producer's polar, so they are never evaluated.
        anchor, _ = _cached_observations(provider,request(OBSERVATIONS_PATH,timeout=3.))
        report["post_preparation_anchor_mono"] = anchor
        previous_server_mono = anchor
        sampling_started = clock()
        deadline = sampling_started+report["sample_seconds"]
        while clock() < deadline:
            # The audit is metadata-only: it never commands the head or base,
            # and preparation ownership is checked before this loop. Repeating
            # the comprehensive preflight here takes seconds on the robot and
            # makes otherwise fresh sensor evidence expire. The final guard
            # below still rejects any state/owner change before a pass.
            stamp, records = _cached_observations(provider,request(OBSERVATIONS_PATH,timeout=3.),previous_server_mono)
            previous_server_mono = stamp
            recent = [r for r in records if r["collected_mono"] > anchor]
            _append_unique_records(report["samples"],recent)
            report["snapshots"].append({"server_mono":stamp,"records_received":len(records),
                "post_preparation_records":len(recent)})
            # ``latest_only`` keeps each HTTP payload small.  Preserve the
            # bounded post-preparation records locally so a later head/scan
            # callback can close the timing window of an earlier vision frame,
            # exactly as the production perception history does.
            observation, identity = geometry_observation(
                provider, report["samples"], identity, now=stamp)
            report["observations"].append({"evaluated_robot_mono":stamp,**observation})
            if observation.get("reason") == "observed_person_changed":
                raise ValueError("observed_person_changed")
            sleep(max(0.,min(.05,deadline-clock())))
    except Exception as error:
        report["error"] = str(error)
    finally:
        if sampling_started is not None:
            report["sampling_elapsed_seconds"] = round(clock()-sampling_started, 3)
        if token:
            try:
                released = request("/api/approach/calibration/preparation",{"enabled":False,"preparation_id":token})
                report["cleanup_confirmed"] = (released.get("preparation_id") != token or
                    not released.get("preparation_owned") and not (released.get("preparation") or {}).get("pending"))
            except Exception as error:
                report["cleanup_error"] = str(error)
        try:
            after, head = request("/api/approach/preflight"), request("/api/audio/head-tracking")
            report["robot_after"] = _idle(after,head,
                allow_charging_metadata_only=allow_charging_metadata_only)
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
    parser.add_argument("--allow-charging-metadata-only", action="store_true",
        help="Permit polar metadata diagnostics while charging; no head or base action is sent")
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
                _load(args.config)["person_approach"], execute=args.execute, seconds=args.seconds,
                allow_charging_metadata_only=args.allow_charging_metadata_only)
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
