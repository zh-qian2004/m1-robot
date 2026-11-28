#!/usr/bin/env python3
"""Read-only experimental replay of frozen PCM through two localization methods.

This is deliberately separate from acceptance evaluation: partial sessions are
allowed only explicitly, no labels are used for fitting, and no model is deployed.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import importlib.util
import json
import math
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from localization.dsp import Localizer
from localization.noise_profile import load_profile

_spec = importlib.util.spec_from_file_location(
    "m1_method_comparison_evaluator", Path(__file__).with_name("evaluate-localization-verification.py"))
EVALUATE = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(EVALUATE)

_selection_spec = importlib.util.spec_from_file_location(
    "m1_method_comparison_selection",Path(__file__).with_name("localization_analysis_selection.py"))
SELECTION = importlib.util.module_from_spec(_selection_spec)
_selection_spec.loader.exec_module(SELECTION)


def _load_json(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _finite_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _recordings(session, dataset, allow_partial, dataset_role="verification_only"):
    roles = {"verification_only":("m1-localization-independent-verification/v1",False),
             "development":("m1-localization-development/v1",True)}
    if dataset_role not in roles:
        raise ValueError("unsupported dataset role")
    schema, training_allowed = roles[dataset_role]
    if dataset.get("schema") != schema:
        raise ValueError("unsupported dataset schema for the explicitly selected role")
    if dataset.get("completed") is not True and not allow_partial:
        raise ValueError("incomplete session requires explicit --allow-partial; this is diagnostic only")
    if dataset.get("dataset_role") != dataset_role or dataset.get("training_allowed") is not training_allowed:
        raise ValueError("comparison requires an isolated dataset with the selected role")
    if (dataset.get("sample_rate"), dataset.get("channels"), dataset.get("channel_indices")) != (16000, 6, [0, 2, 3]):
        raise ValueError("incompatible verification audio metadata")
    if not isinstance(dataset.get("recordings"), list):
        raise ValueError("verification dataset recordings must be a list")
    included, seen = [], set()
    for item in dataset["recordings"]:
        if not isinstance(item, dict):
            raise ValueError("invalid recording entry")
        if item.get("included") is not True:
            continue
        name = item.get("wav_path")
        if (not isinstance(name, str) or not name or name in {".", ".."}
                or PurePosixPath(name).name != name or PureWindowsPath(name).name != name
                or PureWindowsPath(name).drive or ":" in name):
            raise ValueError("recording has an unsafe WAV path")
        if name.casefold() in seen:
            raise ValueError("duplicate included WAV path")
        seen.add(name.casefold())
        path = session / name
        if path.resolve().parent != session:
            raise ValueError("recording WAV escapes the session")
        if not path.is_file() or EVALUATE.file_sha256(path) != item.get("sha256"):
            raise ValueError(f"WAV missing or hash mismatch: {name}")
        if item.get("kind") == "positive":
            if not all(_finite_number(item.get(k)) for k in
                       ("expected_azimuth_deg", "distance_m", "source_height_m")):
                raise ValueError(f"positive recording lacks finite ground truth: {name}")
            if not -180 <= item["expected_azimuth_deg"] <= 180 or item["distance_m"] <= 0:
                raise ValueError(f"positive recording ground truth is out of range: {name}")
        elif item.get("kind") != "negative" or not isinstance(item.get("condition"), str):
            raise ValueError(f"invalid recording kind/condition: {name}")
        samples = EVALUATE.read_wav(path)
        if len(samples) < 1024:
            raise ValueError(f"recording has no complete DSP chunk: {name}")
        if item.get("frames") is not None and item["frames"] != len(samples):
            raise ValueError(f"recording frame count mismatch: {name}")
        included.append((item, samples))
    if not included:
        raise ValueError("session contains no explicitly included recordings")
    return included


def _bundle(session, dataset, bundle_dir=None):
    # A resumed/new collection may reference an already archived bundle. Its
    # contents must still match THIS session's identity, never just its path.
    directory = Path(bundle_dir).resolve() if bundle_dir is not None else session / "frozen-runtime"
    paths = {name: directory / name for name in (
        "localization-calibration.json", "localization-steering-fingerprint.json",
        "localization-noise-profile.npz")}
    model = _load_json(paths["localization-calibration.json"])
    identity = (dataset.get("fixed_version") or {}).get("identity") or {}
    if model.get("schema") != "m1-localization-calibration/v3":
        raise ValueError("comparison currently requires a frozen v3 fingerprint baseline")
    if EVALUATE.canonical_sha256(model) != identity.get("model_sha256"):
        raise ValueError("frozen baseline model hash mismatch")
    fixed_hash = identity.get("fixed_sha256")
    if fixed_hash and EVALUATE.canonical_sha256({k: v for k, v in identity.items()
                                               if k != "fixed_sha256"}) != fixed_hash:
        raise ValueError("frozen identity checksum mismatch")
    for field in ("fingerprint_sha256", "noise_profile_id", "processing_version"):
        if not identity.get(field) or model.get(field) != identity[field]:
            raise ValueError(f"frozen v3 {field} mismatch")
    replay = EVALUATE.load_replay_model(model, paths["localization-calibration.json"])
    profile = load_profile(paths["localization-noise-profile.npz"])
    if profile["profile_id"] != identity["noise_profile_id"]:
        raise ValueError("frozen noise profile identity mismatch")
    config = EVALUATE.localizer_config(replay, profile, identity, strict_identity=True)
    hashes = {name: EVALUATE.file_sha256(path) for name, path in paths.items()}
    return config, identity, paths, hashes


def _rate(numerator, denominator):
    return numerator / denominator if denominator else None


def summarize_trials(trials):
    positives = [v for v in trials if v["kind"] == "positive"]
    negatives = [v for v in trials if v["kind"] == "negative"]
    errors = [error for v in positives for error in v["errors_deg"]]
    positive_chunks = sum(v["chunks"] for v in positives)
    positive_valid = sum(v["valid_chunks"] for v in positives)
    negative_chunks = sum(v["chunks"] for v in negatives)
    negative_valid = sum(v["valid_chunks"] for v in negatives)
    no_output = sum(v["valid_chunks"] == 0 for v in positives)
    return {
        "positive_trials": len(positives), "negative_trials": len(negatives),
        "positive_no_output_trials": no_output,
        "positive_trials_with_output_rate": _rate(len(positives)-no_output, len(positives)),
        "positive_chunks": positive_chunks, "positive_valid_chunks": positive_valid,
        "positive_valid_output_rate": _rate(positive_valid, positive_chunks),
        "positive_no_output_chunks": positive_chunks-positive_valid,
        "positive_within_30_deg_all_chunks_rate": _rate(sum(e <= 30 for e in errors), positive_chunks),
        "positive_within_30_deg_given_output_rate": _rate(sum(e <= 30 for e in errors), len(errors)),
        "mean_abs_error_deg_given_output": float(np.mean(errors)) if errors else None,
        "p95_abs_error_deg_given_output": float(np.percentile(errors, 95)) if errors else None,
        "negative_chunks": negative_chunks, "negative_false_output_chunks": negative_valid,
        "negative_false_output_rate": _rate(negative_valid, negative_chunks),
        "negative_trials_with_false_output": sum(v["valid_chunks"] > 0 for v in negatives),
    }


def _replay(config, recordings, identity=None):
    trials, effective = [], None
    for item, samples in recordings:
        localizer = Localizer(config)
        if identity is not None:
            EVALUATE.validate_replay_version(localizer, identity)
        reasons, errors, valid, first_output = Counter(), [], 0, None
        angles, signed_errors, output_times = [], [], []
        warmup = 0
        for offset in range(0, len(samples)-1023, 1024):
            result = localizer.process(samples[offset:offset+1024])
            reasons[result.get("reason") or "valid"] += 1
            warmup += int(result.get("warmup") is True)
            if effective is None:
                effective = {
                    "thresholds": result.get("effective_thresholds"),
                    "processing_version": result.get("processing_version"),
                    "estimator_version": result.get("estimator_version"),
                    "temporal_policy": result.get("temporal_policy"),
                    "temporal_confirmation_frames": result.get("temporal_confirmation_frames"),
                    "spectral_smoothing_frames": result.get("spectral_smoothing_frames"),
                }
            if result.get("valid") is True:
                if not _finite_number(result.get("azimuth_deg")):
                    raise ValueError("localizer returned valid without a finite azimuth")
                valid += 1
                angles.append(float(result["azimuth_deg"]))
                output_times.append((offset+1024)/16000)
                if first_output is None:
                    first_output = (offset+1024)/16000
                if item["kind"] == "positive":
                    errors.append(EVALUATE.angular_error(result["azimuth_deg"], item["expected_azimuth_deg"]))
                    signed_errors.append((float(result["azimuth_deg"])-item["expected_azimuth_deg"]+180) % 360-180)
        trial = {"wav_path": item["wav_path"], "wav_sha256": item["sha256"],
                 "kind": item["kind"], "duration_seconds": len(samples)/16000,
                 "chunks": sum(reasons.values()), "valid_chunks": valid,
                 "no_output_chunks": sum(reasons.values())-valid, "warmup_chunks": warmup,
                 "discarded_tail_samples": len(samples) % 1024,
                 "valid_output_rate": _rate(valid, sum(reasons.values())),
                 "first_valid_output_seconds_from_clip_start": first_output,
                 "valid_azimuths_deg": angles, "valid_output_times_seconds": output_times,
                 "reasons": dict(reasons)}
        if item["kind"] == "positive":
            trial.update(errors_deg=errors,
                         signed_errors_deg=signed_errors,
                         median_signed_error_deg_given_output=float(np.median(signed_errors)) if signed_errors else None,
                         median_abs_error_deg_given_output=float(np.median(errors)) if errors else None,
                         p95_abs_error_deg_given_output=float(np.percentile(errors, 95)) if errors else None)
            for key in ("point_id", "repeat", "expected_azimuth_deg", "distance_m", "source_height_m",
                        "microphone_height_m", "source_x_m", "source_y_m", "expected_elevation_deg"):
                if key in item:
                    trial[key] = item[key]
        else:
            trial.update(condition=item["condition"], false_output_chunks=valid)
        trials.append(trial)
    # Profile arrays remain in their hashed frozen file; steering model parameters
    # and every other requested config value are ordinary JSON and are retained.
    serialized = {k: v for k, v in config.items() if k != "noise_profile"}
    serialized["noise_profile_reference"] = {"profile_id": config["noise_profile"]["profile_id"],
                                            "frozen_file": "localization-noise-profile.npz"}
    return {"status": "diagnostic_complete", "requested_config": serialized,
            "effective_runtime": effective, "metrics": summarize_trials(trials), "trials": trials}


def compare(session, geometry_path=None, *, allow_partial=False, bundle_dir=None, dataset_role="verification_only",
            srp_weak_signal=False, fingerprint_fusion=False):
    """Compare without mutating the session or using its labels for fitting."""
    session = Path(session).resolve()
    if type(srp_weak_signal) is not bool:
        raise ValueError("srp_weak_signal must be boolean")
    if srp_weak_signal and geometry_path is None:
        raise ValueError("SRP weak-signal candidate requires explicit geometry")
    if type(fingerprint_fusion) is not bool:
        raise ValueError("fingerprint_fusion must be boolean")
    if fingerprint_fusion and geometry_path is None:
        raise ValueError("fingerprint fusion requires explicit low-band geometry")
    if dataset_role not in ("verification_only","development"):
        raise ValueError("unsupported dataset role")
    dataset_path = session / ("development-dataset.json" if dataset_role == "development" else "verification-dataset.json")
    dataset_hash = EVALUATE.file_sha256(dataset_path)
    dataset = _load_json(dataset_path)
    recordings = _recordings(session, dataset, allow_partial, dataset_role)
    selection = SELECTION.load_selection(session,dataset_path,dataset)
    source_recording_counts = {kind:sum(item["kind"]==kind for item,_ in recordings)
                               for kind in ("positive","negative")}
    recordings = SELECTION.select(recordings,selection)
    config, identity, bundle_paths, bundle_hashes = _bundle(session, dataset, bundle_dir)
    baseline = _replay(config, recordings, identity)
    geometry_hash = None
    if geometry_path is None:
        challenger = {"status": "blocked_missing_measured_geometry",
                      "reason": "Supply a sourced microphone geometry; no robot coordinates are guessed.",
                      "metrics": None, "trials": []}
    else:
        geometry_path = Path(geometry_path).resolve()
        geometry_hash = EVALUATE.file_sha256(geometry_path)
        geometry = _load_json(geometry_path)
        candidate_config = {k: v for k, v in config.items() if k not in
                            {"steering_fingerprint_model", "calibration_templates", "microphones_m",
                             "channel_delay_samples", "pair_weights", "geometry_version"}}
        # Match evidence duration: otherwise a different warmup/smoothing window
        # would confound the spatial-method comparison. Do not tune on labels.
        candidate_config.update(srp_phat_model=geometry, calibrated=True, estimate_elevation=False,
                                spectral_smoothing_frames=config["fingerprint_smoothing_frames"],
                                srp_min_score=0.35, srp_min_margin=0.05)
        if srp_weak_signal:
            candidate_config["srp_weak_signal_enabled"] = True
        if fingerprint_fusion:
            candidate_config["srp_fingerprint_fusion_model"] = config["steering_fingerprint_model"]
        challenger = _replay(candidate_config, recordings)
    # A collection process might still be appending a partial session. Report a
    # stable snapshot only; never silently join changed metadata with old PCM.
    if EVALUATE.file_sha256(dataset_path) != dataset_hash:
        raise ValueError("session changed during replay; retry after collection has stopped")
    for item, _ in recordings:
        if EVALUATE.file_sha256(session / item["wav_path"]) != item["sha256"]:
            raise ValueError("WAV changed during replay")
    for name, path in bundle_paths.items():
        if EVALUATE.file_sha256(path) != bundle_hashes[name]:
            raise ValueError("frozen bundle changed during replay")
    if geometry_path is not None and EVALUATE.file_sha256(geometry_path) != geometry_hash:
        raise ValueError("geometry changed during replay")
    if selection["path"] is not None and EVALUATE.file_sha256(selection["path"]) != selection["sha256"]:
        raise ValueError("analysis exclusions changed during replay")
    implementation = [Path(__file__), Path(EVALUATE.__file__), Path(SELECTION.__file__),
                      ROOT / "src/localization/dsp.py", ROOT / "src/localization/fingerprint.py",
                      ROOT / "src/localization/noise_profile.py", ROOT / "src/localization/srp_phat.py",
                      ROOT / "src/localization/fusion.py"]
    return {
        "schema": "m1-localization-method-comparison/v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "purpose": "Offline diagnostic comparison, not acceptance or model training",
        "session": str(session), "source_dataset_sha256": dataset_hash,
        "source_dataset_role": dataset_role,
        "analysis_selection":selection,
        "source_recording_counts_before_exclusions":source_recording_counts,
        "source_dataset_completed": dataset.get("completed") is True,
        "partial_session_explicitly_allowed": bool(allow_partial),
        "accuracy_claim_allowed": False, "project_acceptance_completed": False,
        "new_audio_recorded": False, "robot_contacted": False, "model_deployed": False,
        "source_session_modified": False, "training_performed": False,
        "frozen_identity": identity, "frozen_file_sha256": bundle_hashes,
        "frozen_bundle_directory": str(bundle_paths["localization-calibration.json"].parent),
        "geometry_path": str(geometry_path) if geometry_path is not None else None,
        "geometry_file_sha256": geometry_hash,
        "srp_weak_signal_candidate_enabled": srp_weak_signal,
        "fingerprint_fusion_candidate_enabled": fingerprint_fusion,
        "implementation_sha256": {str(path.relative_to(ROOT)): EVALUATE.file_sha256(path)
                                   for path in implementation if path.is_file()},
        "recording_counts": {"positive_trials": sum(i["kind"] == "positive" for i, _ in recordings),
                             "negative_trials": sum(i["kind"] == "negative" for i, _ in recordings)},
        "source_position_reference": dataset.get("source_position_reference"),
        "source_extent_measured": dataset.get("source_extent_measured"),
        "baseline": baseline, "challenger": challenger,
        "limitations": [
            "This is an experimental report, including when the source session is complete.",
            "Overlapping spectral windows are correlated; chunks are not independent trials.",
            "Errors conditional on valid output exclude refusals; all-chunk rates retain those failures.",
            "Signal gates not frozen in the original identity use evaluator defaults, recorded here.",
            "Both methods use the baseline's frozen averaging length; their score/support gates differ.",
            "Each clip starts a fresh localizer; first-output time includes warmup, not live system latency.",
            "No live playback suppression, network staleness or queue drops are simulated.",
            "Phone center, source extent, room and operator labels are not independently measured here.",
            "A supplied geometry and a successful replay do not prove that geometry matches the robot.",
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读比较冻结录音上的指纹与几何 SRP 定位；不作验收声明。")
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--geometry", type=Path)
    parser.add_argument("--bundle-dir", type=Path,
                        help="显式指定已归档的冻结三文件目录，仍逐项验证当前会话的模型/指纹/profile/版本身份")
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--srp-weak-signal", action="store_true",
                        help="显式启用实验性几何弱信号分支；仅回放，不激活机器人配置")
    parser.add_argument("--fingerprint-fusion", action="store_true",
                        help="固定低频几何与归档指纹等权融合；需要显式 400–2100 Hz geometry")
    parser.add_argument("--dataset-role",choices=("verification_only","development"),default="verification_only",
                        help="显式选择开发数据索引；开发回放永远不能替代独立验收")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    output = args.output.resolve()
    if output == args.session.resolve() or args.session.resolve() in output.parents:
        parser.error("--output must be outside the source session")
    if output.exists():
        parser.error("--output already exists; choose a new report path")
    try:
        result = compare(args.session, args.geometry, allow_partial=args.allow_partial,
                         bundle_dir=args.bundle_dir,dataset_role=args.dataset_role,
                         srp_weak_signal=args.srp_weak_signal, fingerprint_fusion=args.fingerprint_fusion)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as destination:
            json.dump(result, destination, ensure_ascii=False, indent=2, allow_nan=False)
            destination.write("\n")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps({"output": str(output), "baseline": result["baseline"]["status"],
                      "challenger": result["challenger"]["status"],
                      "recording_counts": result["recording_counts"],
                      "accuracy_claim_allowed": False}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
