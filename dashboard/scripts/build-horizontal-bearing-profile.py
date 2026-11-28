#!/usr/bin/env python3
"""Build a holdout-checked horizontal person-bearing component from saved evidence.

This tool never contacts the robot and never promotes the result to a complete
approach-perception profile.  It uses only confirmed, included static stages.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys


SESSION_SCHEMA = "m1-joint-approach-evidence/v1"
PROFILE_SCHEMA = "m1-horizontal-bearing-profile/v1"
DEVELOPMENT_PHASES = ("front_near", "left_near", "right_near")
HOLDOUT_PHASES = ("left_holdout", "right_holdout")


class BuildError(ValueError):
    pass


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"),
                          parse_constant=lambda value: (_ for _ in ()).throw(
                              BuildError(f"{path.name}: non-finite JSON value {value}")))
    except (OSError, json.JSONDecodeError) as error:
        raise BuildError(f"cannot read {path}: {error}") from error


def _sha256(path):
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as error:
        raise BuildError(f"cannot hash {path}: {error}") from error
    return digest.hexdigest()


def _attempts(manifest):
    attempts = manifest.get("attempts")
    if not isinstance(attempts, list):
        raise BuildError("manifest attempts must be an array")
    result = {}
    for phase in DEVELOPMENT_PHASES + HOLDOUT_PHASES:
        selected = [item for item in attempts if isinstance(item, dict)
                    and item.get("phase") == phase and item.get("included") is True
                    and item.get("status") == "confirmed"]
        if len(selected) != 1:
            raise BuildError(f"{phase}: expected exactly one confirmed included attempt")
        attempt = selected[0]
        truth = attempt.get("ground_truth") or {}
        if not _finite(truth.get("bearing_deg")):
            raise BuildError(f"{phase}: ground-truth bearing is unavailable")
        result[phase] = attempt
    return result


def _samples(path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise BuildError(f"cannot read {path}: {error}") from error
    values = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line, parse_constant=lambda token: (_ for _ in ()).throw(
                BuildError(f"{path.name}:{number}: non-finite JSON value {token}")))
        except json.JSONDecodeError as error:
            raise BuildError(f"{path.name}:{number}: invalid JSON: {error}") from error
        if not isinstance(value, dict) or value.get("pcm_recorded") is not False:
            raise BuildError(f"{path.name}:{number}: invalid non-PCM evidence record")
        values.append(value)
    if not values:
        raise BuildError(f"{path.name}: no evidence records")
    return values


def _person_box(sample, phase):
    result = ((sample.get("vision") or {}).get("result") or {})
    width, height = result.get("source_width"), result.get("source_height")
    if not (_finite(width) and _finite(height) and width > 0 and height > 0):
        raise BuildError(f"{phase}: detector source dimensions unavailable")
    people = []
    for item in result.get("tracks") or result.get("detections") or []:
        if not isinstance(item, dict) or item.get("label") != "person":
            continue
        if item.get("track_state") not in (None, "confirmed") or item.get("missed_frames", 0) != 0:
            continue
        box = item.get("bbox") or {}
        if not all(_finite(box.get(key)) for key in ("x1", "x2", "y1", "y2")):
            continue
        box_width, box_height = box["x2"]-box["x1"], box["y2"]-box["y1"]
        if box_width <= 0 or box_height <= 0:
            continue
        people.append((box_height, box_width, item, box))
    if not people:
        raise BuildError(f"{phase}: no confirmed person box")
    people.sort(key=lambda value: (value[0], value[1]), reverse=True)
    if len(people) > 1 and people[0][0] < 1.5 * people[1][0]:
        raise BuildError(f"{phase}: largest-person rule is ambiguous")
    item, box = people[0][2], people[0][3]
    return {
        "source_width": int(width),
        "source_height": int(height),
        "u_center_px": (box["x1"] + box["x2"]) / 2,
        "bbox": {key: float(box[key]) for key in ("x1", "y1", "x2", "y2")},
        "track_id": item.get("track_id", item.get("id")),
        "selection": "largest_confirmed_person_height_with_1p5x_margin",
        "candidate_count": len(people),
    }


def _fit(points):
    # tan(theta) is linear in an ideal horizontal pinhole coordinate.  The
    # empirical fit absorbs the detector stream's unknown horizontal source ROI.
    xs = [point["u_center_px"] for point in points]
    ys = [math.tan(math.radians(point["truth_bearing_deg"])) for point in points]
    mean_x, mean_y = statistics.fmean(xs), statistics.fmean(ys)
    denominator = sum((value - mean_x) ** 2 for value in xs)
    if denominator <= 0:
        raise BuildError("development pixels have no horizontal spread")
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denominator
    intercept = mean_y - slope * mean_x
    if not (_finite(slope) and _finite(intercept) and slope > 0):
        raise BuildError("invalid fitted horizontal bearing model")
    return slope, intercept


def _prediction(point, slope, intercept):
    predicted = math.degrees(math.atan(slope * point["u_center_px"] + intercept))
    error = abs((predicted - point["truth_bearing_deg"] + 180) % 360 - 180)
    return {**point, "predicted_bearing_deg": predicted, "absolute_error_deg": error}


def _quaternion_yaw_deg(rotation):
    if not isinstance(rotation, (list, tuple)) or len(rotation) != 4 or not all(_finite(v) for v in rotation):
        raise BuildError("invalid saved LiDAR transform rotation")
    x, y, z, w = rotation
    norm = sum(value * value for value in rotation)
    if abs(norm - 1) > 0.001:
        raise BuildError("saved LiDAR transform quaternion is not normalized")
    return math.degrees(math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)))


def build(session_path, max_holdout_error_deg=5.0, robot_bearing_sign=1, sign_evidence_path=None):
    session = Path(session_path).resolve()
    manifest_path = session / "manifest.json"
    manifest = _read_json(manifest_path)
    if not isinstance(manifest, dict) or manifest.get("schema") != SESSION_SCHEMA:
        raise BuildError("unsupported or missing session schema")
    if manifest.get("completed") is not True:
        raise BuildError("session is incomplete")
    if manifest.get("base_actions_sent") != 0 or manifest.get("head_actions_sent") != 0:
        raise BuildError("source session sent robot actions")
    if manifest.get("pcm_recorded") is not False:
        raise BuildError("source session contains PCM")
    if robot_bearing_sign not in (-1, 1):
        raise BuildError("robot bearing sign must be -1 or 1")
    sign_evidence = None
    if sign_evidence_path is not None:
        sign_path = Path(sign_evidence_path).resolve()
        sign_value = _read_json(sign_path)
        if (not isinstance(sign_value, dict)
                or sign_value.get("schema") != "m1-operator-physical-side-annotation/v1"
                or sign_value.get("physical_position") != "robot_left_front"
                or sign_value.get("coordinate_convention") != "x_forward_y_left"):
            raise BuildError("invalid robot-left sign evidence")
        sign_evidence = {"path": str(sign_path), "sha256": _sha256(sign_path),
                         "schema": sign_value["schema"], "session_id": sign_value.get("session_id"),
                         "phase": sign_value.get("phase")}
    attempts = _attempts(manifest)
    points, evidence_files, head_samples, lidar_mounts = {}, [], [], []
    dimensions = set()
    for phase, attempt in attempts.items():
        path = session / f"{attempt.get('capture_phase')}.jsonl"
        samples = _samples(path)
        observations = []
        for sample in samples:
            observation = _person_box(sample, phase)
            dimensions.add((observation["source_width"], observation["source_height"]))
            observations.append(observation)
            head = (sample.get("sensors") or {}).get("head") or {}
            if _finite(head.get("yaw_deg")) and _finite(head.get("pitch_deg")):
                head_samples.append((float(head["yaw_deg"]), float(head["pitch_deg"])))
            mount = (((sample.get("sensors") or {}).get("transforms") or {}).get("base_from_scan") or {})
            translation, rotation = mount.get("translation"), mount.get("rotation")
            if (mount.get("available") is True and mount.get("target_frame") and mount.get("source_frame")
                    and isinstance(translation, (list, tuple)) and len(translation) == 3
                    and all(_finite(value) for value in translation)):
                lidar_mounts.append({
                    "target_frame": mount["target_frame"], "source_frame": mount["source_frame"],
                    "translation": [float(value) for value in translation],
                    "rotation": [float(value) for value in rotation],
                    "yaw_deg": _quaternion_yaw_deg(rotation),
                })
        points[phase] = {
            "phase": phase,
            "capture_phase": attempt.get("capture_phase"),
            "dataset_role": attempt.get("dataset_role"),
            "truth_bearing_deg": float(attempt["ground_truth"]["bearing_deg"]),
            "u_center_px": statistics.median(item["u_center_px"] for item in observations),
            "observations": observations,
        }
        evidence_files.append({"path": path.name, "sha256": _sha256(path), "samples": len(samples)})
    if len(dimensions) != 1:
        raise BuildError("detector source dimensions changed across evidence")
    width, height = next(iter(dimensions))
    development = [points[phase] for phase in DEVELOPMENT_PHASES]
    holdout = [points[phase] for phase in HOLDOUT_PHASES]
    slope, intercept = _fit(development)
    development_results = [_prediction(point, slope, intercept) for point in development]
    holdout_results = [_prediction(point, slope, intercept) for point in holdout]
    maximum = max(point["absolute_error_deg"] for point in holdout_results)
    passed = maximum <= max_holdout_error_deg
    if not passed:
        raise BuildError(f"holdout maximum error {maximum:.3f} exceeds {max_holdout_error_deg:.3f} degrees")
    yaw_values = [item[0] for item in head_samples]
    pitch_values = [item[1] for item in head_samples]
    manifest_hash = _sha256(manifest_path)
    evidence_id = "horizontal-bearing:" + manifest_hash[:24]
    lidar_mount = None
    if lidar_mounts:
        first = lidar_mounts[0]
        stable = all(item["target_frame"] == first["target_frame"]
                     and item["source_frame"] == first["source_frame"]
                     and max(abs(a - b) for a, b in zip(item["translation"], first["translation"])) < 1e-9
                     and max(abs(a - b) for a, b in zip(item["rotation"], first["rotation"])) < 1e-9
                     for item in lidar_mounts)
        if not stable:
            raise BuildError("saved LiDAR mount transform changed across static evidence")
        lidar_mount = {**first, "observed_consistent": True, "observations": len(lidar_mounts),
            "use_scope": "read_only_candidate_clustering_only", "range_association_verified": False}
    return {
        "schema": PROFILE_SCHEMA,
        "profile_id": "existing-static-" + session.name.lower() + ("-robot-left" if robot_bearing_sign == -1 else ""),
        "component_verified": True,
        "deployable_as_complete_approach_profile": False,
        "scope": "horizontal detector-person bearing at the recorded static head pose",
        "model": {
            "kind": "detector_pixel_tangent_affine",
            "verified": True,
            "evidence_id": evidence_id,
            "source_width": width,
            "source_height": height,
            "tan_slope_per_pixel": slope,
            "tan_intercept": intercept,
            "optical_center_u_px": -intercept / slope,
            "robot_bearing_sign": robot_bearing_sign,
            "robot_bearing_convention": "positive_left",
            "sign_evidence": sign_evidence,
            "bearing_formula": "robot_bearing_sign*degrees(atan(tan_slope_per_pixel*u_px + tan_intercept))",
        },
        "head_reference": {
            "verified_for_component": bool(head_samples),
            "yaw_deg_median": statistics.median(yaw_values) if yaw_values else None,
            "pitch_deg_median": statistics.median(pitch_values) if pitch_values else None,
            "yaw_observed_range_deg": [min(yaw_values), max(yaw_values)] if yaw_values else None,
            "pitch_observed_range_deg": [min(pitch_values), max(pitch_values)] if pitch_values else None,
        },
        "lidar_mount_observation": lidar_mount,
        "verification": {
            "passed": passed,
            "coordinate_scope": "saved_legacy_operator_labels_before_robot_left_sign_confirmation",
            "maximum_allowed_error_deg": max_holdout_error_deg,
            "maximum_holdout_error_deg": maximum,
            "development": development_results,
            "holdout": holdout_results,
        },
        "source_evidence": {
            "session_id": session.name,
            "manifest_sha256": manifest_hash,
            "evidence_id": evidence_id,
            "files": sorted(evidence_files, key=lambda item: item["path"]),
            "development_phases": list(DEVELOPMENT_PHASES),
            "holdout_phases": list(HOLDOUT_PHASES),
            "excluded_conflicting_phase": "front_holdout",
            "excluded_reason": "manifest bearing conflicts with centred primary person box",
        },
        "limitations": [
            "This component does not verify CameraInfo optical axes or a full 2D image affine.",
            "This component does not verify LiDAR-to-person range association.",
            "This component does not verify native vendor target identity, distance or timing.",
            "It must not enable head or base motion by itself.",
        ],
    }


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"


def _report(profile):
    rows = [
        "# Existing static horizontal-bearing component", "",
        f"- Profile: `{profile['profile_id']}`",
        f"- Evidence: `{profile['model']['evidence_id']}`",
        f"- Component verified: `{str(profile['component_verified']).lower()}`",
        "- Complete approach profile deployable: `false`", "",
        "## Holdout", "",
        "| Phase | Truth | Prediction | Absolute error |",
        "| --- | ---: | ---: | ---: |",
    ]
    for point in profile["verification"]["holdout"]:
        rows.append(f"| {point['phase']} | {point['truth_bearing_deg']:.3f}° | "
                    f"{point['predicted_bearing_deg']:.3f}° | {point['absolute_error_deg']:.3f}° |")
    rows.extend(["", "## Decision", "",
        "The horizontal component passed its saved holdout. It remains motion-disabled because range association, full optical geometry and native target mapping are not verified.", ""])
    return "\n".join(rows)


def write_outputs(session, output, max_holdout_error_deg=5.0, robot_bearing_sign=1, sign_evidence_path=None):
    profile = build(session, max_holdout_error_deg=max_holdout_error_deg,
                    robot_bearing_sign=robot_bearing_sign, sign_evidence_path=sign_evidence_path)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "horizontal-bearing-profile.json").write_text(_canonical(profile), encoding="utf-8")
    (output / "report.md").write_text(_report(profile), encoding="utf-8")
    return profile


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-holdout-error-deg", type=float, default=5.0)
    parser.add_argument("--robot-bearing-sign", type=int, choices=(-1, 1), default=1)
    parser.add_argument("--sign-evidence", type=Path)
    args = parser.parse_args(argv)
    try:
        profile = write_outputs(args.session, args.output, args.max_holdout_error_deg,
                                args.robot_bearing_sign, args.sign_evidence)
    except BuildError as error:
        print(f"build failed: {error}", file=sys.stderr)
        return 2
    print(f"horizontal-bearing component written to {args.output.resolve()}")
    print(f"component_verified=true; complete_profile_deployable=false; "
          f"max_holdout_error_deg={profile['verification']['maximum_holdout_error_deg']:.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
