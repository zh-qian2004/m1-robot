#!/usr/bin/env python3
"""Read-only live audit of a saved horizontal-bearing component and fresh LiDAR.

The endpoint used is the joint calibration snapshot.  The script does not start
recording and does not call any head/base action.  Candidate LiDAR clusters are
diagnostic only and never become a verified range association automatically.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import sys
import time
import urllib.request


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=12)
    parser.add_argument("--interval-seconds", type=float, default=0.25)
    args = parser.parse_args(argv)
    try:
        result = audit(args.base_url, _load(args.profile), max(1, args.count), max(0, args.interval_seconds))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True,
                                          allow_nan=False) + "\n", encoding="utf-8")
    except Exception as error:
        print(f"audit failed: {error}", file=sys.stderr)
        return 2
    print(f"audit written to {args.output.resolve()}")
    print("decision=" + result["decision"])
    print("checks=" + json.dumps(result["checks"], ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
