#!/usr/bin/env python3
"""Evaluate automatic speaker registration using previously captured embeddings.

This is an embedding-stage replay, not a WAV/model/VAD or real-time evaluation.
It starts from an empty private registry and never reads the production registry.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from speaker_learning import SpeakerLearning, cosine, normalise  # noqa: E402

SCHEMA = "m1-speaker-embedding-dataset/v1"
UNKNOWN = "__unknown__"
NEGATIVE = "__negative__"


def _number(value, name, *, minimum=None, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric")
    if not math.isfinite(value) or (integer and int(value) != value):
        raise ValueError(f"Invalid {name}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return int(value) if integer else float(value)


def _label(value, name):
    if not isinstance(value, str) or not value.strip() or value == UNKNOWN:
        raise ValueError(f"{name} must be a nonempty label (not {UNKNOWN})")
    return value


def validate_dataset(dataset):
    """Return normalised copies; never modify labels, source data or vectors in place."""
    if not isinstance(dataset, dict) or dataset.get("schema") != SCHEMA:
        raise ValueError(f"Expected dataset schema {SCHEMA}")
    known = dataset.get("known_labels")
    if not isinstance(known, list):
        raise ValueError("known_labels must be a list of unique labels")
    for value in known:
        _label(value, "known_labels")
        if value == NEGATIVE:
            raise ValueError("__negative__ cannot be a known speaker")
    if len(set(known)) != len(known):
        raise ValueError("known_labels must be unique")
    samples = dataset.get("samples")
    if not isinstance(samples, list) or not samples:
        raise ValueError("Dataset must contain samples")
    result, seen, dimension, evaluation_seen, last_learn_time = [], set(), None, False, None
    for index, original in enumerate(samples):
        if not isinstance(original, dict):
            raise ValueError(f"samples[{index}] must be an object")
        sample = copy.deepcopy(original)
        sample_id = sample.get("id")
        if not isinstance(sample_id, str) or not sample_id.strip() or sample_id in seen:
            raise ValueError(f"Missing or duplicate sample id: {sample_id}")
        seen.add(sample_id)
        phase = sample.get("phase")
        if phase not in {"learn", "evaluate"}:
            raise ValueError(f"Invalid phase in {sample_id}")
        if evaluation_seen and phase == "learn":
            raise ValueError("All learn samples must precede evaluate samples")
        evaluation_seen |= phase == "evaluate"
        _label(sample.get("label"), f"{sample_id}.label")
        values = sample.get("embedding")
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError(f"Missing embedding in {sample_id}")
        values = [_number(v, f"{sample_id}.embedding") for v in values]
        if dimension is not None and len(values) != dimension:
            raise ValueError("Embedding dimensions differ")
        dimension = len(values)
        try:
            sample["embedding"] = normalise(values)
        except OverflowError as exc:
            raise ValueError(f"Embedding magnitude is invalid in {sample_id}") from exc
        for field, minimum in (("audio_ms", 1), ("evidence_turns", 1),
                               ("start_sequence", 0), ("end_sequence", 0)):
            sample[field] = _number(sample.get(field), f"{sample_id}.{field}",
                                    minimum=minimum, integer=True)
        if sample["end_sequence"] < sample["start_sequence"]:
            raise ValueError(f"Reversed sequence range in {sample_id}")
        sample["observed_at"] = _number(sample.get("observed_at"),
                                        f"{sample_id}.observed_at", minimum=0)
        if phase == "learn":
            if last_learn_time is not None and sample["observed_at"] < last_learn_time:
                raise ValueError("Learn samples must use chronological observed_at timestamps")
            last_learn_time = sample["observed_at"]
        quality = sample.get("quality")
        if not isinstance(quality, dict):
            raise ValueError(f"Missing quality in {sample_id}")
        quality["snr_db"] = _number(quality.get("snr_db"), f"{sample_id}.quality.snr_db")
        quality["clip_ratio"] = _number(quality.get("clip_ratio"),
                                        f"{sample_id}.quality.clip_ratio", minimum=0)
        if quality["clip_ratio"] > 1:
            raise ValueError("clip_ratio must be <= 1")
        for field in ("playback_frames", "near_end_frames"):
            quality[field] = _number(quality.get(field, 0 if field == "near_end_frames" else None),
                                     f"{sample_id}.quality.{field}", minimum=0, integer=True)
        result.append(sample)
    return result, list(known), dimension


def _filter_reason(sample, config):
    """Apply the recorded-quality gates before identification, as the service does."""
    q = sample["quality"]
    if q["playback_frames"] and not q["near_end_frames"]:
        return "playback_active"
    if q["clip_ratio"] > float(config.get("max_clip_ratio", 0.01)):
        return "clipped"
    if q["snr_db"] < float(config.get("min_snr_db", 8)):
        return "low_snr"
    if sample["audio_ms"] < max(1000, int(config.get("min_audio_ms", 1500))):
        return "too_short"
    return None


def evaluate(dataset, config):
    """Replay an in-memory labelled dataset; return report/events/private profiles.

    Ground-truth labels are only used by reporting, never by matching or learning.
    This function performs no file, microphone, model or network operations.
    """
    samples, known_labels, dimension = validate_dataset(dataset)
    config = copy.deepcopy(config)
    threshold = _number(config.get("threshold", 0.5), "threshold")
    min_margin = _number(config.get("min_margin", 0.04), "min_margin", minimum=0)
    frame_ms = _number(config.get("frame_ms", 20), "frame_ms", minimum=1, integer=True)
    sample_rate = _number(config.get("sample_rate", 16000), "sample_rate", minimum=1, integer=True)
    learning_config = {**config.get("learning", {}), "enabled": True, "auto_register": True}
    learner = SpeakerLearning(learning_config)
    profiles, bindings, events, registrations = {}, {}, [], []
    by_id = {s["id"]: s for s in samples}
    counts = Counter()
    metrics = {key: 0 for key in ("evaluation_samples", "known_samples", "unknown_or_negative_samples",
        "correct_known", "missed_known", "wrong_identity", "correct_reject", "false_accept")}
    matrix = defaultdict(Counter)
    by_label = defaultdict(Counter)
    frozen = None
    for sample in samples:
        phase, label = sample["phase"], sample["label"]
        by_label[label][phase] += 1
        if phase == "evaluate" and frozen is None:
            learner.config["enabled"] = False
            frozen = copy.deepcopy(profiles)
        reason = _filter_reason(sample, config)
        ranked = sorted(((cosine(sample["embedding"], p["embedding"]), p)
                         for p in profiles.values()), key=lambda pair: pair[0], reverse=True)
        score, best = ranked[0] if ranked else (-1.0, {})
        margin = score - (ranked[1][0] if len(ranked) > 1 else -1.0)
        profile_threshold = float(best.get("threshold", threshold))
        verified = not reason and bool(best) and score >= profile_threshold and margin >= min_margin
        if not reason:
            reason = "low_score" if score < profile_threshold else "low_margin" if margin < min_margin else None
        speaker_id = best.get("speaker_id") if verified else None
        predicted = bindings.get(speaker_id, f"__unbound__:{speaker_id}") if verified else UNKNOWN
        identity = {"type": "speaker.identity", "sample_id": sample["id"],
            "phase": phase, "label": label, "speaker_id": speaker_id,
            "predicted_label": predicted, "status": "verified" if verified else "unknown",
            "reason": reason, "confidence": round(score, 6), "margin": round(margin, 6),
            "threshold": profile_threshold, "audio_ms": sample["audio_ms"],
            "quality": sample["quality"], "source": sample.get("source")}
        events.append(identity)
        counts[f"{phase}.{'verified' if verified else reason}"] += 1
        if phase == "learn" and _filter_reason(sample, config) is None:
            learned = learner.observe(profiles, sample["embedding"], best_id=best.get("speaker_id"),
                score=score, margin=margin, verified=verified, audio_ms=sample["audio_ms"],
                evidence_turns=sample["evidence_turns"], quality=sample["quality"],
                start_sequence=sample["start_sequence"], end_sequence=sample["end_sequence"],
                sample_rate=sample_rate, frame_ms=frame_ms, threshold=profile_threshold,
                now=sample["observed_at"], speaker_turn_id=sample["id"])
            if learned:
                event = {**learned, "phase": phase, "sample_id": sample["id"]}
                if learned["type"] == "speaker.auto_registered":
                    evidence_labels = {by_id[s]["label"] for s in learned["evidence"]}
                    clean = len(evidence_labels) == 1 and NEGATIVE not in evidence_labels
                    if clean:
                        bindings[learned["speaker_id"]] = next(iter(evidence_labels))
                    event.update(evidence_labels=sorted(evidence_labels),
                                 contaminated=not clean)
                    registrations.append(event)
                events.append(event)
        if phase == "evaluate":
            metrics["evaluation_samples"] += 1
            matrix[label][predicted] += 1
            if label in known_labels:
                metrics["known_samples"] += 1
                metrics["correct_known" if verified and predicted == label else
                        "wrong_identity" if verified else "missed_known"] += 1
            else:
                metrics["unknown_or_negative_samples"] += 1
                metrics["false_accept" if verified else "correct_reject"] += 1
    frozen_unchanged = profiles == frozen if frozen is not None else None
    if frozen_unchanged is False:
        raise RuntimeError("Private registry changed during frozen evaluation")
    ids_by_label = defaultdict(list)
    for speaker_id, label in bindings.items():
        ids_by_label[label].append(speaker_id)
    public_profiles = [{key: value for key, value in p.items()
        if key not in {"embedding", "anchor_embedding", "learning_samples", "learning_history"}}
        for p in profiles.values()]
    report = {"completed": True, "scope": "Recorded embedding-stage matching and automatic learning only",
        "limitations": ["Does not replay WAV, recompute embeddings or test VAD/audio hardware",
            "Not a latency or full live input-chain acceptance test",
            "Recorded quality and provenance are trusted; artificial noise/playback negatives are not generated",
            "A sample-level result is not a person-level or recording-level accuracy estimate"],
        "dataset_schema": dataset["schema"], "embedding_dimension": dimension,
        "sample_count": len(samples), "sample_counts": {k: dict(v) for k, v in by_label.items()},
        "known_labels": known_labels, "metrics": metrics,
        "registered": len(registrations), "registrations": registrations,
        "label_bindings": bindings, "final_profiles": public_profiles,
        "unregistered_known_labels": sorted(set(known_labels) - set(bindings.values())),
        "known_labels_without_evaluation": sorted(set(known_labels) -
            {s["label"] for s in samples if s["phase"] == "evaluate"}),
        "duplicate_identities": {k: v for k, v in ids_by_label.items() if len(v) > 1},
        "contaminated_registrations": sum(r["contaminated"] for r in registrations),
        "confusion_matrix": {k: dict(v) for k, v in matrix.items()}, "decisions": dict(counts),
        "learning": learner.status(), "matching_config": {"threshold": threshold,
            "min_margin": min_margin, "frame_ms": frame_ms, "sample_rate": sample_rate},
        "evaluation_performed": frozen is not None, "evaluation_registry_unchanged": frozen_unchanged}
    return {"report": report, "events": events, "profiles": profiles}


def _write_json(path, value):
    with Path(path).open("w", encoding="utf-8") as handle:
        os.chmod(path, 0o600)
        json.dump(value, handle, ensure_ascii=False, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--config", default=str(ROOT / "config/speaker.json"))
    parser.add_argument("--output", help="New private result directory; never overwritten")
    args = parser.parse_args()
    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8-sig"))
    config = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
    result = evaluate(dataset, config)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    output = Path(args.output).resolve() if args.output else ROOT / "data/speaker-tests" / ("embedding-" + stamp)
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    _write_json(output / "report.json", result["report"])
    _write_json(output / "speakers.json", {"version": 1, "items": list(result["profiles"].values())})
    event_path = output / "events.jsonl"
    with event_path.open("w", encoding="utf-8") as handle:
        os.chmod(event_path, 0o600)
        for event in result["events"]:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    print(json.dumps({"output": str(output), "registered": result["report"]["registered"],
        "metrics": result["report"]["metrics"],
        "unregistered_known_labels": result["report"]["unregistered_known_labels"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
