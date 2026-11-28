#!/usr/bin/env python3
"""Analyze a two-stage quiet person/LiDAR session against a bearing component.

Cross-sensor association and operator ground-truth consistency are reported as
separate gates.  A sign/placement conflict can therefore never be hidden by a
stable visual/LiDAR match.  This script is offline and never contacts the robot.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path
import statistics
import sys


ROOT = Path(__file__).resolve().parents[2]
AUDIT_PATH = ROOT / "dashboard/scripts/audit-live-horizontal-association.py"
SPEC = importlib.util.spec_from_file_location("live_horizontal_audit", AUDIT_PATH)
AUDIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIT)

SCHEMA = "m1-joint-approach-evidence/v1"
RESULT_SCHEMA = "m1-lidar-person-session-analysis/v1"
PHASES = ("front_near", "left_holdout")


class AnalysisError(ValueError):
    pass


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"),
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (OSError, json.JSONDecodeError, ValueError) as error:
        raise AnalysisError(f"cannot read {path}: {error}") from error


def _angle_error(first, second):
    return abs((first - second + 180) % 360 - 180)


def _percentile(values, value):
    values = sorted(values)
    if not values:
        return None
    index = (len(values) - 1) * value / 100
    lower, upper = math.floor(index), math.ceil(index)
    return values[lower] if lower == upper else values[lower] + (values[upper] - values[lower]) * (index - lower)


def _attempts(manifest):
    result = {}
    for phase in PHASES:
        selected = [item for item in manifest.get("attempts", []) if isinstance(item, dict)
                    and item.get("phase") == phase and item.get("included") is True
                    and item.get("status") == "confirmed"]
        if len(selected) != 1:
            raise AnalysisError(f"{phase}: expected one confirmed included attempt")
        result[phase] = selected[0]
    return result


def analyze(session_path, profile_path):
    session = Path(session_path).resolve()
    manifest = _read(session / "manifest.json")
    profile = _read(profile_path)
    if manifest.get("schema") != SCHEMA or manifest.get("completed") is not True:
        raise AnalysisError("session is incomplete or has an unsupported schema")
    if manifest.get("plan_name") != "lidar-two-person":
        raise AnalysisError("session is not a lidar-two-person plan")
    if (manifest.get("base_actions_sent") != 0 or manifest.get("head_actions_sent") != 0
            or manifest.get("pcm_recorded") is not False):
        raise AnalysisError("session action/PCM safety contract failed")
    if (profile.get("schema") != "m1-horizontal-bearing-profile/v1"
            or profile.get("component_verified") is not True):
        raise AnalysisError("horizontal bearing component is not verified")
    model = profile.get("model") or {}
    mount = profile.get("lidar_mount_observation") or {}
    attempts = _attempts(manifest)
    phases = []
    for phase in PHASES:
        attempt = attempts[phase]
        path = session / f"{attempt['capture_phase']}.jsonl"
        try:
            samples = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, json.JSONDecodeError) as error:
            raise AnalysisError(f"cannot read {path}: {error}") from error
        records = []
        for index, sample in enumerate(samples):
            people, vision_error = AUDIT._people(sample, model)
            scan = ((sample.get("sensors") or {}).get("scan") or {})
            clusters = AUDIT._clusters(scan, people[0]["bearing_interval_deg"], mount, gap=0.2,
                bearing_sign=model.get("robot_bearing_sign", 1)) if len(people) == 1 else []
            selected = clusters[0] if len(clusters) == 1 else None
            records.append({
                "sample_index": index, "vision_error": vision_error,
                "person_count": len(people),
                "person_bearing_deg": people[0]["bearing_deg"] if len(people) == 1 else None,
                "person_bearing_interval_deg": people[0]["bearing_interval_deg"] if len(people) == 1 else None,
                "scan_sequence": scan.get("sequence"), "scan_age_ms": scan.get("age_ms"),
                "clusters": clusters, "unambiguous": selected is not None,
                "selected_distance_m": selected["distance_median"] if selected else None,
                "selected_bearing_deg": selected["bearing_median_deg"] if selected else None,
                "cross_sensor_bearing_error_deg": (_angle_error(people[0]["bearing_deg"], selected["bearing_median_deg"])
                                                    if len(people) == 1 and selected else None),
            })
        usable = [item for item in records if item["unambiguous"]]
        if not records or not usable:
            raise AnalysisError(f"{phase}: no unambiguous person/LiDAR records")
        distances = [item["selected_distance_m"] for item in usable]
        alignments = [item["cross_sensor_bearing_error_deg"] for item in usable]
        person_bearings = [item["person_bearing_deg"] for item in usable]
        lidar_bearings = [item["selected_bearing_deg"] for item in usable]
        truth = attempt.get("ground_truth") or {}
        truth_bearing, truth_distance = truth.get("bearing_deg"), truth.get("distance_m")
        person_median, lidar_median = statistics.median(person_bearings), statistics.median(lidar_bearings)
        distance_median = statistics.median(distances)
        phase_result = {
            "phase": phase, "dataset_role": attempt.get("dataset_role"),
            "samples": len(records), "unambiguous_samples": len(usable),
            "unambiguous_rate": len(usable) / len(records),
            "person_bearing_median_deg": person_median,
            "lidar_bearing_median_deg": lidar_median,
            "cross_sensor_bearing_error_median_deg": statistics.median(alignments),
            "cross_sensor_bearing_error_max_deg": max(alignments),
            "lidar_distance_median_m": distance_median,
            "lidar_distance_mad_m": statistics.median(abs(value - distance_median) for value in distances),
            "ground_truth_bearing_deg": truth_bearing,
            "ground_truth_distance_m": truth_distance,
            "person_vs_ground_truth_bearing_error_deg": (_angle_error(person_median, truth_bearing)
                                                           if _finite(truth_bearing) else None),
            "lidar_vs_ground_truth_bearing_error_deg": (_angle_error(lidar_median, truth_bearing)
                                                          if _finite(truth_bearing) else None),
            "lidar_surface_vs_ground_truth_distance_error_m": (abs(distance_median - truth_distance)
                                                                 if _finite(truth_distance) else None),
            "records": records,
        }
        phase_result["cross_sensor_gate_passed"] = (
            phase_result["unambiguous_rate"] >= 0.75
            and phase_result["cross_sensor_bearing_error_max_deg"] <= 5
            and phase_result["lidar_distance_mad_m"] <= 0.05
        )
        phase_result["ground_truth_consistency_passed"] = (
            phase_result["person_vs_ground_truth_bearing_error_deg"] is not None
            and phase_result["person_vs_ground_truth_bearing_error_deg"] <= 15
            and phase_result["lidar_vs_ground_truth_bearing_error_deg"] <= 15
            and phase_result["lidar_surface_vs_ground_truth_distance_error_m"] <= 0.35
        )
        phases.append(phase_result)
    cross_sensor_passed = all(item["cross_sensor_gate_passed"] for item in phases)
    ground_truth_passed = all(item["ground_truth_consistency_passed"] for item in phases)
    blocking = []
    if not cross_sensor_passed:
        blocking.append("cross_sensor_person_lidar_association_failed")
    if not ground_truth_passed:
        blocking.append("operator_ground_truth_bearing_or_distance_conflict")
    return {
        "schema": RESULT_SCHEMA,
        "session_id": session.name,
        "profile_id": profile.get("profile_id"),
        "read_only_offline_analysis": True,
        "cross_sensor_association_passed": cross_sensor_passed,
        "operator_ground_truth_consistency_passed": ground_truth_passed,
        "range_component_verified": cross_sensor_passed and ground_truth_passed,
        "deployable_as_complete_approach_profile": False,
        "deployable": False,
        "blocking_reasons": blocking,
        "fixed_gates": {"minimum_unambiguous_rate": 0.75,
                        "maximum_cross_sensor_bearing_error_deg": 5,
                        "maximum_distance_mad_m": 0.05,
                        "maximum_ground_truth_bearing_error_deg": 15,
                        "maximum_surface_distance_error_m": 0.35,
                        "cluster_range_gap_m": 0.2, "minimum_cluster_points": 3},
        "phases": phases,
        "limitations": [
            "Static evidence does not validate moving-person timing or dynamic head motion.",
            "LiDAR measures a body surface, while the operator position label may describe another reference point.",
            "A ground-truth sign conflict must be resolved before aligning sound and visual bearings.",
        ],
    }


def _report(result):
    rows = ["# Two-stage person/LiDAR analysis", "",
        f"- Session: `{result['session_id']}`",
        f"- Cross-sensor association passed: `{str(result['cross_sensor_association_passed']).lower()}`",
        f"- Operator ground-truth consistency passed: `{str(result['operator_ground_truth_consistency_passed']).lower()}`",
        f"- Range component verified: `{str(result['range_component_verified']).lower()}`",
        "- Complete approach profile deployable: `false`", "",
        "| Phase | Unambiguous | Person bearing | LiDAR bearing | Alignment max | LiDAR range | Truth bearing | Truth range |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for item in result["phases"]:
        rows.append(f"| {item['phase']} | {item['unambiguous_samples']}/{item['samples']} | "
                    f"{item['person_bearing_median_deg']:.2f}° | {item['lidar_bearing_median_deg']:.2f}° | "
                    f"{item['cross_sensor_bearing_error_max_deg']:.2f}° | {item['lidar_distance_median_m']:.3f} m | "
                    f"{item['ground_truth_bearing_deg']:.2f}° | {item['ground_truth_distance_m']:.3f} m |")
    rows.extend(["", "## Blocking reasons", ""])
    rows.extend([f"- `{item}`" for item in result["blocking_reasons"]] or ["- None"])
    if result["blocking_reasons"]:
        rows.extend(["", "The visual and LiDAR observations may agree with each other while disagreeing with an external left/right label. Such a conflict remains fail-closed.", ""])
    else:
        rows.extend(["", "The saved operator side annotation resolves the coordinate sign; this verifies only the static range-association component, not a complete motion profile.", ""])
    return "\n".join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = analyze(args.session, args.profile)
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "analysis.json").write_text(json.dumps(result, ensure_ascii=False, indent=2,
            sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
        (args.output / "report.md").write_text(_report(result), encoding="utf-8")
    except (AnalysisError, OSError, ValueError) as error:
        print(f"analysis failed: {error}", file=sys.stderr)
        return 2
    print(f"analysis written to {args.output.resolve()}")
    print(f"cross_sensor_association_passed={str(result['cross_sensor_association_passed']).lower()}")
    print(f"operator_ground_truth_consistency_passed={str(result['operator_ground_truth_consistency_passed']).lower()}")
    print(f"deployable={str(result['deployable']).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
