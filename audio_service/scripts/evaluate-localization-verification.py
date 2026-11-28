#!/usr/bin/env python3
"""Replay an independent verification dataset through the production Localizer."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
import wave

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from localization.dsp import Localizer  # noqa: E402
from localization.fingerprint import FingerprintModel  # noqa: E402
from localization.noise_profile import load_profile  # noqa: E402

_spec = importlib.util.spec_from_file_location("m1_evaluation_sampling_plan", Path(__file__).with_name("localization_sampling_plan.py"))
PLAN = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(PLAN)


def canonical_sha256(value):
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def angular_error(first, second):
    return abs((float(first) - float(second) + 180) % 360 - 180)


def read_wav(path):
    with wave.open(str(path), "rb") as source:
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (16000, 6, 2):
            raise ValueError(f"incompatible verification WAV: {path}")
        values = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2").reshape(-1, 6)
    return values[:, [0, 2, 3]]


def validate_dataset(session, dataset, model):
    if dataset.get("schema") != "m1-localization-independent-verification/v1":
        raise ValueError("unsupported verification dataset schema")
    if dataset.get("completed") is not True:
        raise ValueError("verification dataset is incomplete")
    if dataset.get("dataset_role") != "verification_only" or dataset.get("training_allowed") is not False:
        raise ValueError("dataset is not isolated from training")
    if (dataset.get("sample_rate"), dataset.get("channels"), dataset.get("channel_indices")) != (16000, 6, [0, 2, 3]):
        raise ValueError("verification dataset audio format is incompatible")
    frozen = dataset.get("fixed_version") or {}
    identity = frozen.get("identity") or {}
    if canonical_sha256(model) != identity.get("model_sha256"):
        raise ValueError("model does not match the version frozen during collection")
    recordings = dataset.get("recordings")
    if not isinstance(recordings, list) or not recordings:
        raise ValueError("verification dataset has no recordings")
    positives = negatives = 0
    for index, item in enumerate(recordings):
        if not isinstance(item, dict) or item.get("included") is not True:
            raise ValueError(f"recording {index} is not explicitly included")
        name = Path(str(item.get("wav_path", ""))).name
        if not name or name != item.get("wav_path"):
            raise ValueError(f"recording {index} has an unsafe WAV path")
        path = Path(session) / name
        if not path.is_file() or file_sha256(path) != item.get("sha256"):
            raise ValueError(f"recording {index} is missing or its hash changed")
        if item.get("kind") == "positive":
            if not all(isinstance(item.get(key), (int, float)) and math.isfinite(float(item[key]))
                       for key in ("expected_azimuth_deg", "distance_m", "source_height_m")):
                raise ValueError(f"recording {index} lacks finite positive ground truth")
            positives += 1
        elif item.get("kind") == "negative" and isinstance(item.get("condition"), str):
            negatives += 1
        else:
            raise ValueError(f"recording {index} has an invalid kind")
    if not positives or not negatives:
        raise ValueError("verification requires both positive and negative recordings")
    if dataset.get("sampling_plan") is not None:
        plan = PLAN.normalize_plan(dataset["sampling_plan"])
        if plan["playback"].get("require_effective_single_source") and dataset.get("single_source_confirmed") is not True:
            raise ValueError("sampling plan lacks physical single-source confirmation")
        planned = {(point["id"], repeat) for point in plan["points"] for repeat in range(1, plan["repeats"] + 1)}
        observed, phases = set(), set()
        for item in recordings:
            if item["kind"] == "negative":
                phase = item.get("negative_phase")
                if phase not in {"ambient_pre", "ambient_post"} or phase in phases:
                    raise ValueError("sampling plan negative phases are missing, duplicate or invalid")
                phases.add(phase)
                continue
            key = (item.get("point_id"), item.get("repeat"))
            if key not in planned or key in observed:
                raise ValueError("sampling plan has duplicate or unexpected trial labels")
            point = next(p for p in plan["points"] if p["id"] == key[0])
            for field, expected in (("source_x_m", point["x_m"]), ("source_y_m", point["y_m"]),
                                    ("distance_m", point["distance_m"]),
                                    ("expected_azimuth_deg", point["expected_azimuth_deg"]),
                                    ("source_height_m", plan["source_height_m"]),
                                    ("microphone_height_m", plan["mic_height_m"])):
                if item.get(field) != expected:
                    raise ValueError(f"sampling plan geometry changed: {field}")
            observed.add(key)
        if observed != planned or phases != {"ambient_pre", "ambient_post"}:
            raise ValueError("sampling plan is incomplete despite completed flag")
    return recordings


def load_replay_model(model, model_path, fingerprint_path=None):
    """Resolve v3 exactly as the service does: hash file bytes, then check summary."""
    if model.get("schema") != "m1-localization-calibration/v3":
        if fingerprint_path is not None:
            raise ValueError("--fingerprint requires a v3 calibration reference")
        replay_model = dict(model)
        # Preserve the earlier offline evaluation of standalone candidate files.
        if model.get("schema") == "m1-localization-steering-fingerprint/v1":
            replay_model["activation_allowed"] = True
        return replay_model
    if (model.get("mode") != "empirical_cross_spectrum"
            or model.get("fingerprint_file") != "data/localization-steering-fingerprint.json"):
        raise ValueError("invalid v3 steering fingerprint reference")
    # Runtime calibration and fingerprint files are siblings in data/. Downloaded
    # frozen bundles keep that relationship; all other locations are explicit.
    path = (Path(fingerprint_path) if fingerprint_path is not None else
            Path(model_path).parent / "localization-steering-fingerprint.json")
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("steering fingerprint file is missing or oversized; provide --fingerprint")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != model.get("fingerprint_sha256"):
        raise ValueError("steering fingerprint file hash mismatch")
    replay_model = json.loads(raw)
    parsed = FingerprintModel(replay_model)
    if (parsed.angles.tolist() != model.get("angles_deg")
            or not math.isclose(parsed.resolution_deg, float(model.get("resolution_deg", -1)))):
        raise ValueError("steering fingerprint reference summary mismatch")
    return replay_model


def localizer_config(model, profile, identity=None, *, strict_identity=False):
    config = {"sample_rate": 16000, "frame_samples": 1024, "channel_indices": [0, 2, 3],
            "noise_profile": profile, "spectral_smoothing_frames": 5,
            "fingerprint_smoothing_frames": 12, "fingerprint_weak_min_level_dbfs": -70,
            "fingerprint_stability_angle_deg": 20, "min_level_dbfs": -62, "min_snr_db": 6,
            "temporal_confirmation_frames": 2,
            "calibrated": True, "geometry_version": "empirical-cross-spectrum-v1"}
    if model.get("schema") == "m1-localization-steering-fingerprint/v1":
        config.update(steering_fingerprint_model=model, estimate_elevation=False)
    elif model.get("mode") == "geometry_2d":
        for key in ("microphones_m", "channel_delay_samples", "pair_weights", "geometry_version"):
            config[key] = model[key]
        config.update(estimate_elevation=False, azimuth_range_deg=model.get("azimuth_range_deg", [-180, 180]),
                      azimuth_step_deg=model.get("azimuth_step_deg", 2))
    elif model.get("templates") and model.get("mode") != "empirical_cross_spectrum":
        config.update(calibration_templates=model["templates"],
                      geometry_version=model.get("geometry_version", "empirical-front-v1"))
    else:
        raise ValueError("unsupported or unresolved calibration model for offline replay")

    identity = identity or {}
    processing = identity.get("processing_version")
    if processing is not None or strict_identity:
        match = re.fullmatch(r"noise-profile-srp-v1:chunks=(\d+):interp=(\d+)", processing or "")
        if not match:
            raise ValueError("unsupported or missing frozen processing_version")
        chunks, interpolation = map(int, match.groups())
        if not 1 <= chunks <= 8 or not 4 <= interpolation <= 32:
            raise ValueError("frozen processing_version parameters are out of range")
        config.update(spectral_smoothing_frames=chunks, interpolation=interpolation)
    estimator = identity.get("estimator_version")
    if estimator is not None or strict_identity:
        match = re.fullmatch(r"cross-spectrum-fingerprint-v2:chunks=(\d+):step=1:interp=(\d+)", estimator or "")
        if not match or "steering_fingerprint_model" not in config:
            raise ValueError("unsupported or missing frozen estimator_version")
        chunks, interpolation = map(int, match.groups())
        if not 1 <= chunks <= 20 or interpolation != config.get("interpolation", 16):
            raise ValueError("frozen estimator_version disagrees with processing parameters")
        config["fingerprint_smoothing_frames"] = chunks
    policy = identity.get("runtime_policy")
    if policy is not None or strict_identity:
        if not isinstance(policy, dict) or policy.get("temporal_policy") != "fresh_consecutive_v1":
            raise ValueError("unsupported or missing frozen runtime temporal policy")
        frames = policy.get("temporal_confirmation_frames")
        if type(frames) is not int or not 2 <= frames <= 10:
            raise ValueError("invalid frozen temporal_confirmation_frames")
        config["temporal_confirmation_frames"] = frames
    return config


def validate_replay_version(localizer, identity):
    for field in ("processing_version", "estimator_version"):
        expected = identity.get(field)
        if expected is not None and getattr(localizer, field, None) != expected:
            raise ValueError(f"offline {field} does not match the frozen runtime")
    policy = identity.get("runtime_policy") or {}
    for field in ("temporal_policy", "temporal_confirmation_frames"):
        expected = policy.get(field)
        if expected is not None and getattr(localizer, field, None) != expected:
            raise ValueError(f"offline {field} does not match the frozen runtime")


def aggregate_trials(trials):
    positives = [item for item in trials if item["kind"] == "positive"]
    negatives = [item for item in trials if item["kind"] == "negative"]
    errors = [error for item in positives for error in item["errors_deg"]]
    widths = [(error, width) for item in positives for error, width in item["error_width_pairs"]]
    positive_frames = sum(item["total_frames"] for item in positives)
    valid_frames = sum(item["valid_frames"] for item in positives)
    negative_frames = sum(item["total_frames"] for item in negatives)
    negative_outputs = sum(item["valid_frames"] for item in negatives)
    successful = sum(item["trial_within_30_deg"] for item in positives)

    groups = {"by_distance_m": defaultdict(list), "by_angle_deg": defaultdict(list),
              "by_negative_condition": defaultdict(list)}
    for item in positives:
        groups["by_distance_m"][f'{item["distance_m"]:g}'].append(item)
        groups["by_angle_deg"][f'{item["expected_azimuth_deg"]:g}'].append(item)
    for item in negatives:
        groups["by_negative_condition"][item["condition"]].append(item)

    def positive_group(items):
        group_errors = [error for item in items for error in item["errors_deg"]]
        return {"trials": len(items), "valid_frames": sum(item["valid_frames"] for item in items),
                "trial_within_30_deg_rate": sum(item["trial_within_30_deg"] for item in items) / len(items),
                "mean_abs_error_deg": float(np.mean(group_errors)) if group_errors else None,
                "p95_abs_error_deg": float(np.percentile(group_errors, 95)) if group_errors else None}

    return {
        "positive_trials": len(positives), "negative_trials": len(negatives),
        "positive_frames": positive_frames, "valid_positive_frames": valid_frames,
        "valid_output_rate": valid_frames / positive_frames if positive_frames else None,
        "trial_within_30_deg_rate": successful / len(positives) if positives else None,
        "within_15_deg_rate": sum(error <= 15 for error in errors) / len(errors) if errors else None,
        "within_30_deg_rate": sum(error <= 30 for error in errors) / len(errors) if errors else None,
        "mean_abs_error_deg": float(np.mean(errors)) if errors else None,
        "p95_abs_error_deg": float(np.percentile(errors, 95)) if errors else None,
        "score_peak_width_coverage": sum(error <= width for error, width in widths) / len(widths) if widths else None,
        "score_peak_width_samples": len(widths),
        "negative_frames": negative_frames, "negative_output_frames": negative_outputs,
        "negative_false_output_rate": negative_outputs / negative_frames if negative_frames else None,
        "by_distance_m": {key: positive_group(value) for key, value in sorted(groups["by_distance_m"].items())},
        "by_angle_deg": {key: positive_group(value) for key, value in sorted(groups["by_angle_deg"].items())},
        "by_negative_condition": {key: {"trials": len(value),
            "frames": sum(item["total_frames"] for item in value),
            "false_output_frames": sum(item["valid_frames"] for item in value)}
            for key, value in sorted(groups["by_negative_condition"].items())},
    }


def evaluate(session, model_path, profile_path, fingerprint_path=None):
    session = Path(session).resolve()
    dataset = json.loads((session / "verification-dataset.json").read_text(encoding="utf-8"))
    model = json.loads(Path(model_path).read_text(encoding="utf-8"))
    recordings = validate_dataset(session, dataset, model)
    identity = (dataset.get("fixed_version") or {}).get("identity") or {}
    is_reference = model.get("schema") == "m1-localization-calibration/v3"
    if is_reference:
        for field in ("fingerprint_sha256", "noise_profile_id", "processing_version"):
            if not identity.get(field) or identity[field] != model.get(field):
                raise ValueError(f"v3 {field} does not match the version frozen during collection")
    replay_model = load_replay_model(model, model_path, fingerprint_path)
    profile = load_profile(profile_path)
    expected_profile = identity.get("noise_profile_id")
    if expected_profile and profile.get("profile_id") != expected_profile:
        raise ValueError("noise profile does not match the version frozen during collection")
    config = localizer_config(replay_model, profile, identity, strict_identity=is_reference)
    trials = []
    for item in recordings:
        samples = read_wav(session / item["wav_path"])
        localizer = Localizer(config)
        validate_replay_version(localizer, identity)
        outputs, reasons = [], Counter()
        for offset in range(0, len(samples) - 1023, 1024):
            result = localizer.process(samples[offset:offset + 1024])
            reasons[result.get("reason") or "valid"] += 1
            if result.get("valid") is True:
                outputs.append(result)
        trial = {"wav_path": item["wav_path"], "kind": item["kind"],
                 "total_frames": sum(reasons.values()), "valid_frames": len(outputs),
                 "reasons": dict(reasons)}
        if item["kind"] == "positive":
            expected = float(item["expected_azimuth_deg"])
            errors = [angular_error(value["azimuth_deg"], expected) for value in outputs]
            pairs = [(error, float(value["score_peak_width_deg"])) for error, value in zip(errors, outputs)
                     if isinstance(value.get("score_peak_width_deg"), (int, float))]
            trial.update(expected_azimuth_deg=expected, distance_m=float(item["distance_m"]),
                         source_height_m=float(item["source_height_m"]), errors_deg=errors,
                         error_width_pairs=pairs, median_abs_error_deg=float(np.median(errors)) if errors else None,
                         trial_within_30_deg=bool(errors and float(np.median(errors)) <= 30))
            for key in ("point_id", "source_x_m", "source_y_m", "microphone_height_m",
                        "microphone_height_estimated", "slant_distance_m", "expected_elevation_deg"):
                if key in item:
                    trial[key] = item[key]
        else:
            trial.update(condition=item["condition"])
        trials.append(trial)
    metrics = aggregate_trials(trials)
    return {"schema": "m1-localization-independent-verification-result/v1",
            "dataset_role": "verification_only", "training_allowed": False,
            "fixed_version": dataset["fixed_version"], "metrics": metrics, "trials": trials,
            "evaluation_scope": dataset.get("evaluation_scope", "recorded_conditions_only"),
            "ground_truth_origin": dataset.get("ground_truth_origin"),
            "base_link_translation_verified": dataset.get("base_link_translation_verified", False),
            "sampling_plan": dataset.get("sampling_plan"),
            "room_label": dataset.get("room_label"),
            "source_description": dataset.get("source_description"),
            "source_position_reference": dataset.get("source_position_reference"),
            "source_extent_measured": dataset.get("source_extent_measured"),
            "playback_channel": dataset.get("playback_channel", "mono"),
            "playback_mode": dataset.get("playback_mode", "local"),
            "playback_monitoring": dataset.get("playback_monitoring", "local_process"),
            "project_acceptance_completed": False,
            "accuracy_claim_allowed": bool(metrics["positive_trials"] and metrics["negative_trials"]),
            "limitations": ["Overlapping DSP windows are correlated; trial counts are the independent unit.",
                            "Ground-truth placement and room labels are operator-provided.",
                            "Results apply only to the recorded coordinates, distances, heights, source and room. A short-range grid does not establish far-field or full-circle accuracy.",
                            "Offline replay scores direct DSP outputs; live network age, stale-result handling and recent-observation holding are not simulated.",
                            "score_peak_width_coverage evaluates a heuristic width, not a confidence interval."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线评估独立声源定位验收集。")
    parser.add_argument("session", type=Path)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--fingerprint", type=Path,
                        help="v3 指纹侧文件；默认与 --model 同目录的 localization-steering-fingerprint.json")
    parser.add_argument("--profile", type=Path, default=ROOT / "data" / "localization-noise-profile.npz")
    args = parser.parse_args(argv)
    result = evaluate(args.session, args.model, args.profile, args.fingerprint)
    output = args.session / "verification-result.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output), **result["metrics"]}, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
