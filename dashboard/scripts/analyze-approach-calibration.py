#!/usr/bin/env python3
"""Offline, deterministic analysis for user-collected approach evidence.

This tool never contacts the robot and never promotes evidence to verified.
It consumes the manifest, JSONL metadata and context-image hashes produced by
``collect-approach-calibration.py``.  Calibration and holdout roles remain
strictly separated in every output.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys


SCHEMA = "m1-joint-approach-evidence/v1"
RESULT_SCHEMA = "m1-approach-calibration-analysis/v1"
DRAFT_SCHEMA = "m1-approach-perception-profile/v1"
EXPECTED_PHASES = (
    "background", "front_near", "left_near", "right_near", "visible_motion",
    "front_holdout", "left_holdout", "right_holdout",
)
ROLE_BY_PHASE = {
    "background": "calibration_negative",
    "front_near": "calibration", "left_near": "calibration", "right_near": "calibration",
    "visible_motion": "timing_calibration",
    "front_holdout": "verification_only", "left_holdout": "verification_only",
    "right_holdout": "verification_only",
}
CALIBRATION_ROLES = {"calibration", "calibration_negative", "timing_calibration"}
VERIFICATION_ROLES = {"verification_only", "holdout"}


class AnalysisError(ValueError):
    pass


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def strict_json(text, source):
    try:
        return json.loads(text, parse_constant=lambda value: (_ for _ in ()).throw(
            AnalysisError(f"{source}: non-finite JSON value {value}")))
    except json.JSONDecodeError as error:
        raise AnalysisError(f"{source}: invalid JSON: {error}") from error


def read_json(path):
    try:
        return strict_json(path.read_text(encoding="utf-8"), path.name)
    except OSError as error:
        raise AnalysisError(f"cannot read {path}: {error}") from error


def sha256(path):
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as error:
        raise AnalysisError(f"cannot hash {path}: {error}") from error
    return digest.hexdigest()


def percentile(values, percentile_value):
    values = sorted(float(value) for value in values if finite(value))
    if not values:
        return None
    position = (len(values) - 1) * percentile_value / 100
    lower, upper = math.floor(position), math.ceil(position)
    if lower == upper:
        return values[lower]
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def metrics(values):
    values = [float(value) for value in values if finite(value)]
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), 6) if values else None,
        "p50": round(percentile(values, 50), 6) if values else None,
        "p90": round(percentile(values, 90), 6) if values else None,
        "p95": round(percentile(values, 95), 6) if values else None,
        "max": round(max(values), 6) if values else None,
    }


def angle_error(measured, expected):
    if not finite(measured) or not finite(expected):
        return None
    return abs((float(measured) - float(expected) + 180) % 360 - 180)


def confirmed_tracks(sample):
    result = ((sample.get("vision") or {}).get("result") or {})
    tracks = result.get("tracks")
    if not isinstance(tracks, list):
        return []
    return [track for track in tracks if isinstance(track, dict) and track.get("label") == "person"
            and track.get("track_state") == "confirmed" and track.get("missed_frames", 0) == 0]


def sound_observation(sample):
    sound = sample.get("sound") or {}
    if sound.get("valid") is True and finite(sound.get("azimuth_deg")):
        return sound, "current"
    recent = sound.get("recent_observation")
    if isinstance(recent, dict) and recent.get("available") is True and finite(recent.get("azimuth_deg")):
        return recent, "recent"
    return None, "unavailable"


def sample_detail(session_id, attempt, index, sample):
    phase = attempt["phase"]
    truth = attempt.get("ground_truth") or {}
    tracks = confirmed_tracks(sample)
    sound, sound_state = sound_observation(sample)
    native = sample.get("native_target") or {}
    rejection = []
    if not tracks:
        rejection.append("no_confirmed_person")
    elif len(tracks) > 1:
        rejection.append("multiple_confirmed_people")
    if sound is None:
        rejection.append("sound_unavailable")
    if phase not in ("background", "visible_motion") and not truth:
        rejection.append("ground_truth_missing")
    if any(image.get("detector_frame_binding_verified") is not True for image in attempt.get("images", [])):
        rejection.append("image_mapping_unverified")

    sound_angle = sound.get("azimuth_deg") if sound else None
    native_distance = native.get("distance_m") if native.get("valid") is True else None
    window = (sound or {}).get("analysis_window") or {}
    sound_centre = window.get("centre_mono")
    if not finite(sound_centre) and finite(window.get("start_mono")) and finite(window.get("end_mono")):
        sound_centre = (window["start_mono"] + window["end_mono"]) / 2
    vision_frame = ((sample.get("vision") or {}).get("result") or {})
    vision_capture = vision_frame.get("source_capture_mono")
    timing_delta = (abs(sound_centre - vision_capture) * 1000
                    if finite(sound_centre) and finite(vision_capture) else None)
    rtt = None
    if finite(sample.get("local_request_mono")) and finite(sample.get("local_received_mono")):
        rtt = max(0, sample["local_received_mono"] - sample["local_request_mono"]) * 1000
    vision_age = (sample.get("vision") or {}).get("age_seconds")
    return {
        "session_id": session_id, "phase": phase, "capture_phase": attempt.get("capture_phase"),
        "attempt": attempt.get("attempt"), "dataset_role": attempt["dataset_role"],
        "sample_index": index, "server_mono": sample.get("server_mono"),
        "confirmed_person_count": len(tracks),
        "candidate_track_ids": [track.get("track_id", track.get("id")) for track in tracks],
        "candidate_ambiguous": len(tracks) != 1,
        "sound_state": sound_state, "sound_azimuth_deg": sound_angle,
        "ground_truth_bearing_deg": truth.get("bearing_deg"),
        "direction_error_deg": angle_error(sound_angle, truth.get("bearing_deg")),
        "native_target_valid": native.get("valid") is True,
        "native_distance_m": native_distance,
        "ground_truth_distance_m": truth.get("distance_m"),
        "distance_error_m": (abs(native_distance - truth["distance_m"])
                             if finite(native_distance) and finite(truth.get("distance_m")) else None),
        "vision_age_ms": round(vision_age * 1000, 3) if finite(vision_age) else None,
        "sound_age_ms": (sound or {}).get("age_ms", (sample.get("sound") or {}).get("observation_age_ms")),
        "native_age_ms": native.get("age_ms"),
        "sound_vision_time_delta_ms": round(timing_delta, 3) if finite(timing_delta) else None,
        "sample_rtt_ms": round(rtt, 3) if finite(rtt) else None,
        "rejection_reasons": sorted(set(rejection)),
    }


def read_samples(session, attempt):
    path = session / f"{attempt.get('capture_phase')}.jsonl"
    if not path.is_file():
        raise AnalysisError(f"missing JSONL for included attempt: {path.name}")
    samples = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        value = strict_json(line, f"{path.name}:{line_number}")
        if not isinstance(value, dict):
            raise AnalysisError(f"{path.name}:{line_number}: sample must be an object")
        if value.get("pcm_recorded") is not False:
            raise AnalysisError(f"{path.name}:{line_number}: pcm_recorded must be false")
        samples.append(value)
    if not samples:
        raise AnalysisError(f"included attempt has no samples: {path.name}")
    if isinstance(attempt.get("samples"), int) and attempt["samples"] != len(samples):
        raise AnalysisError(f"sample count mismatch for {path.name}: manifest={attempt['samples']} actual={len(samples)}")
    return path, samples


def validate_image_hashes(session, attempt):
    hashes = []
    for image in attempt.get("images") or []:
        if not isinstance(image, dict) or not image.get("path"):
            raise AnalysisError(f"{attempt.get('capture_phase')}: invalid image metadata")
        path = session / image["path"]
        if not path.is_file():
            raise AnalysisError(f"missing context image: {image['path']}")
        actual = sha256(path)
        expected = image.get("sha256")
        if not isinstance(expected, str) or actual != expected.lower():
            raise AnalysisError(f"context image hash mismatch: {image['path']}")
        hashes.append({"path": image["path"], "sha256": actual,
                       "detector_frame_binding_verified": image.get("detector_frame_binding_verified") is True})
    return hashes


def analyze_session(session_path):
    session = Path(session_path).resolve()
    manifest_path = session / "manifest.json"
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise AnalysisError("unsupported or missing session schema")
    if manifest.get("completed") is not True:
        raise AnalysisError("session is incomplete; analysis cannot produce a calibration draft")
    if manifest.get("base_actions_sent") != 0 or manifest.get("head_actions_sent") != 0:
        raise AnalysisError("collection session unexpectedly sent robot actions")
    if manifest.get("pcm_recorded") is not False:
        raise AnalysisError("collection session must not contain PCM")
    attempts = manifest.get("attempts")
    if not isinstance(attempts, list):
        raise AnalysisError("manifest attempts must be an array")

    included = []
    exclusions = []
    for attempt in attempts:
        if not isinstance(attempt, dict):
            raise AnalysisError("attempt must be an object")
        phase, role = attempt.get("phase"), attempt.get("dataset_role")
        if phase not in ROLE_BY_PHASE or role != ROLE_BY_PHASE[phase]:
            raise AnalysisError(f"phase/role mismatch: {phase!r}/{role!r}")
        reasons = []
        if attempt.get("status") != "confirmed":
            reasons.append("not_confirmed")
        if attempt.get("included") is not True:
            reasons.append("not_included")
        fatal = ((attempt.get("quality") or {}).get("fatal_reasons") or [])
        if fatal:
            reasons.append("fatal_quality_gate")
        if phase not in ("background", "visible_motion") and not isinstance(attempt.get("ground_truth"), dict):
            reasons.append("ground_truth_missing")
        if reasons:
            exclusions.append({"capture_phase": attempt.get("capture_phase"), "phase": phase,
                               "dataset_role": role, "reasons": reasons, "fatal_reasons": fatal})
        else:
            included.append(attempt)

    phases = {attempt["phase"] for attempt in included}
    missing = [phase for phase in EXPECTED_PHASES if phase not in phases]
    if missing:
        raise AnalysisError("included confirmed stages are incomplete: " + ", ".join(missing))
    if not any(attempt["dataset_role"] in VERIFICATION_ROLES for attempt in included):
        raise AnalysisError("verification/holdout set is empty")

    manifest_hash = sha256(manifest_path)
    details, files, image_hashes = [], [], []
    for attempt in included:
        image_hashes.extend(validate_image_hashes(session, attempt))
        path, samples = read_samples(session, attempt)
        files.append({"path": path.name, "sha256": sha256(path), "samples": len(samples),
                      "dataset_role": attempt["dataset_role"]})
        details.extend(sample_detail(session.name, attempt, index, sample) for index, sample in enumerate(samples))

    calibration = [detail for detail in details if detail["dataset_role"] in CALIBRATION_ROLES]
    verification = [detail for detail in details if detail["dataset_role"] in VERIFICATION_ROLES]
    direction_errors = [detail["direction_error_deg"] for detail in verification]
    distance_errors = [detail["distance_error_m"] for detail in verification]
    negative = [detail for detail in calibration if detail["dataset_role"] == "calibration_negative"]
    negative_false_associations = sum(detail["confirmed_person_count"] > 0
                                      or detail["sound_state"] != "unavailable"
                                      or detail["native_target_valid"] for detail in negative)
    blocking = []
    if any("image_mapping_unverified" in detail["rejection_reasons"] for detail in details):
        blocking.append("image_mapping_unverified")
    if not direction_errors:
        blocking.append("holdout_direction_evidence_unavailable")
    if not distance_errors:
        blocking.append("holdout_distance_evidence_unavailable")
    if any(detail["sound_state"] == "unavailable" for detail in verification):
        blocking.append("holdout_sound_observations_incomplete")
    if any(detail["confirmed_person_count"] != 1 for detail in verification):
        blocking.append("holdout_person_candidates_incomplete_or_ambiguous")

    result = {
        "schema": RESULT_SCHEMA,
        "session_id": session.name,
        "source": {"manifest": "manifest.json", "manifest_sha256": manifest_hash,
                   "schema": SCHEMA, "completed": True, "pcm_recorded": False},
        "included_attempts": [{"capture_phase": item.get("capture_phase"), "phase": item["phase"],
                               "dataset_role": item["dataset_role"], "samples": item.get("samples")}
                              for item in included],
        "excluded_attempts": exclusions,
        "evidence_files": sorted(files, key=lambda item: item["path"]),
        "context_images": sorted(image_hashes, key=lambda item: item["path"]),
        "counts": {"calibration_samples": len(calibration), "verification_samples": len(verification),
                   "excluded_attempts": len(exclusions), "failed_verification_samples":
                       sum(bool(detail["rejection_reasons"]) for detail in verification),
                   "negative_samples": len(negative),
                   "negative_false_associations": negative_false_associations},
        "metrics": {
            "verification_direction_error_deg": metrics(direction_errors),
            "verification_distance_error_m": metrics(distance_errors),
            "sample_rtt_ms": metrics([detail["sample_rtt_ms"] for detail in details]),
            "sound_vision_time_delta_ms": metrics([detail["sound_vision_time_delta_ms"] for detail in details]),
        },
        "sample_details": details,
        "blocking_reasons": sorted(set(blocking)),
        "deployable": False,
        "limitations": [
            "This is offline diagnostic evidence, not a verified calibration profile.",
            "Context JPEGs are not detector/model-input frame-bound unless explicitly marked.",
            "No verified field is inferred from averages or from the same data used for rule development.",
        ],
    }
    evidence_id = "approach-session:" + manifest_hash[:24]
    draft = {
        "schema": DRAFT_SCHEMA,
        "profile_id": f"draft-{session.name.lower()}",
        "draft_only": True,
        "deployable": False,
        "source_evidence": {"evidence_id": evidence_id, "session_id": session.name,
                            "manifest_sha256": manifest_hash, "method": RESULT_SCHEMA,
                            "sample_range": result["counts"], "limitations": result["limitations"]},
        "camera": {"calibrated": False, "image_mapping": {"verified": False,
                    "evidence_id": None, "reason": "independent_frame_mapping_required"}},
        "transforms": {"verified": False, "calibration_id": None,
                       "reason": "independent_extrinsics_required"},
        "timing": {name: {"verified": False, "evidence_id": None,
                           "reason": "independent_physical_timing_required"}
                   for name in ("vision", "lidar", "sound", "utterance")},
        "range_association_profile": {"verified": False, "evidence_id": None,
                                      "reason": "independent_range_association_required"},
        "native_target_mapping": {"verified": False, "evidence_id": None,
                                  "reason": "independent_native_mapping_required"},
        "analysis_summary": {"counts": result["counts"], "metrics": result["metrics"],
                             "blocking_reasons": result["blocking_reasons"]},
    }
    return result, draft


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"


def markdown_report(result):
    counts, metrics_value = result["counts"], result["metrics"]
    rows = [
        "# 靠近交互者联合证据离线分析", "",
        f"- 会话：`{result['session_id']}`",
        f"- Manifest SHA256：`{result['source']['manifest_sha256']}`",
        f"- 校准样本：{counts['calibration_samples']}",
        f"- 留出样本：{counts['verification_samples']}",
        f"- 留出失败样本：{counts['failed_verification_samples']}",
        f"- 负样本误关联：{counts['negative_false_associations']} / {counts['negative_samples']}",
        "", "## 指标", "",
        "| 指标 | 样本数 | Mean | P50 | P90 | P95 | Max |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for label, key in (("方向绝对误差（度）", "verification_direction_error_deg"),
                       ("距离绝对误差（米）", "verification_distance_error_m"),
                       ("采样 RTT（ms）", "sample_rtt_ms"),
                       ("声源/视觉时间差（ms）", "sound_vision_time_delta_ms")):
        item = metrics_value[key]
        rows.append("| " + label + " | " + " | ".join(str(item[name]) for name in
                    ("count", "mean", "p50", "p90", "p95", "max")) + " |")
    rows.extend(("", "## 阻断项", ""))
    rows.extend([f"- `{reason}`" for reason in result["blocking_reasons"]] or ["- 无（仍不可自动设为 verified）"])
    rows.extend(("", "## 结论", "",
                 "本报告只整理诊断证据。生成的草稿不可部署，所有专项 verified 字段保持 false。", ""))
    return "\n".join(rows)


def write_outputs(session, output):
    result, draft = analyze_session(session)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "analysis-result.json").write_text(canonical_json(result), encoding="utf-8")
    (output / "approach-calibration.draft.json").write_text(canonical_json(draft), encoding="utf-8")
    (output / "report.md").write_text(markdown_report(result), encoding="utf-8")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    output = args.output or args.session / "analysis"
    try:
        result = write_outputs(args.session, output)
    except AnalysisError as error:
        print(f"analysis failed: {error}", file=sys.stderr)
        return 2
    print(f"analysis written to {output.resolve()}")
    print("deployable=false; verified fields were not promoted")
    print(f"calibration_samples={result['counts']['calibration_samples']} "
          f"verification_samples={result['counts']['verification_samples']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
