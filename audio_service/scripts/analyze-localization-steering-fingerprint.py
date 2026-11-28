"""Evaluate empirical cross-spectrum steering fingerprints without activating them."""
from __future__ import annotations

import argparse
import json
import math
import wave
from pathlib import Path

import numpy as np


RATE = 16000
NFFT = 1024
HOP = 512
CHANNELS = [0, 2, 3]
MAPPING = ["rear", "left_shoulder", "right_shoulder"]
PAIRS = [(0, 1), (0, 2), (1, 2)]
PAIR_NAMES = ["rear-left", "rear-right", "left-right"]
LOW_HZ, HIGH_HZ = 500, 3800


def read_wav(path):
    with wave.open(str(path), "rb") as source:
        fmt = (source.getframerate(), source.getnchannels(), source.getsampwidth(), source.getcomptype())
        if fmt != (RATE, 6, 2, "NONE"):
            raise ValueError(f"expected six-channel 16 kHz PCM16 WAV, found {fmt}: {path}")
        raw = source.readframes(source.getnframes())
    values = np.frombuffer(raw, dtype="<i2")
    if len(values) % 6:
        raise ValueError(f"unaligned six-channel WAV: {path}")
    return values.reshape(-1, 6).astype(float)[:, CHANNELS] / 32768.0


def spectra(samples):
    if len(samples) < NFFT:
        raise ValueError("analysis segment is shorter than one window")
    window = np.hanning(NFFT)
    frames = np.stack([samples[start:start + NFFT]
                       for start in range(0, len(samples) - NFFT + 1, HOP)])
    frames -= frames.mean(axis=1, keepdims=True)
    transforms = np.fft.rfft(frames * window[None, :, None], axis=1)
    power = np.mean(np.abs(transforms) ** 2, axis=0)
    cross = np.stack([np.mean(transforms[:, :, first] * transforms[:, :, second].conj(), axis=0)
                      for first, second in PAIRS])
    return power, cross


def feature(samples, quiet_power, frequency_mask):
    power, cross = spectra(samples)
    selected_power = power[frequency_mask]
    result = []
    for pair, (first, second) in enumerate(PAIRS):
        selected_cross = cross[pair, frequency_mask]
        coherence = np.clip(np.abs(selected_cross) ** 2 /
                            np.maximum(selected_power[:, first] * selected_power[:, second], 1e-30), 0, 1)
        unit = selected_cross / np.maximum(np.abs(selected_cross), 1e-30)
        gain = np.minimum(10 * np.log10(np.maximum(
            selected_power[:, first] / np.maximum(quiet_power[frequency_mask, first], 1e-30), 1e-30)),
            10 * np.log10(np.maximum(
                selected_power[:, second] / np.maximum(quiet_power[frequency_mask, second], 1e-30), 1e-30)))
        reliability = np.clip((coherence - 0.1) / 0.7, 0, 1) * np.clip(gain / 12, 0, 1)
        ratio_db = 10 * np.log10(np.maximum(selected_power[:, first] /
                                             np.maximum(selected_power[:, second], 1e-30), 1e-30))
        result.append({"unit": unit, "reliability": reliability, "ratio_db": ratio_db,
                       "coherence": coherence, "gain_db": gain})
    return result


def compare(observation, template):
    weighted_score = 0.0
    total_weight = 0.0
    pair_details = {}
    for name, observed, expected in zip(PAIR_NAMES, observation, template):
        weight = np.sqrt(observed["reliability"] * expected["reliability"])
        support = float(np.sum(weight))
        if support <= 1e-9:
            pair_details[name] = {"score": None, "support": 0.0}
            continue
        phase = float(np.sum(weight * np.real(observed["unit"] * expected["unit"].conj())) / support)
        ratio_error = float(np.sum(weight * np.abs(observed["ratio_db"] - expected["ratio_db"])) / support)
        level = math.exp(-ratio_error / 6.0)
        score = 0.85 * (phase + 1.0) / 2.0 + 0.15 * level
        weighted_score += support * score
        total_weight += support
        pair_details[name] = {"score": round(score, 6), "phase_similarity": round(phase, 6),
                              "level_ratio_error_db": round(ratio_error, 4),
                              "support": round(support, 4)}
    return ((weighted_score / total_weight) if total_weight else float("-inf")), pair_details


def circular_error(predicted, expected):
    return abs((float(predicted) - float(expected) + 180) % 360 - 180)


def _resolve(session, value):
    path = Path(value)
    return path if path.is_absolute() else session / path


def _template(samples, indices, quiet_power, frequency_mask, block_frames):
    joined = np.concatenate([samples[index * block_frames:(index + 1) * block_frames]
                             for index in indices])
    return feature(joined, quiet_power, frequency_mask)


def serialize_template(value):
    result = []
    for name, pair in zip(PAIR_NAMES, value):
        result.append({"pair": name,
                       "phase_real": np.round(pair["unit"].real, 7).tolist(),
                       "phase_imag": np.round(pair["unit"].imag, 7).tolist(),
                       "reliability": np.round(pair["reliability"], 7).tolist(),
                       "level_ratio_db": np.round(pair["ratio_db"], 5).tolist()})
    return result


def analyze_session(session, *, block_seconds=1.0, discard_leading_seconds=1.0):
    session = Path(session).resolve()
    dataset_path = session / "steering-dataset.json"
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    if (dataset.get("schema") != "m1-localization-steering-dataset/v1"
            or dataset.get("channel_indices") != CHANNELS
            or dataset.get("channel_mapping") != MAPPING):
        raise ValueError("incompatible steering dataset")
    recordings = dataset.get("recordings") or []
    if len(recordings) < 8:
        raise ValueError("at least eight accepted directions are required")
    angles = [float(item["azimuth_deg"]) for item in recordings]
    if len(set(angles)) != len(angles):
        raise ValueError("direction angles must be unique")

    silence = read_wav(_resolve(session, dataset.get("silence_wav", "")))
    quiet_power, _ = spectra(silence)
    frequencies = np.fft.rfftfreq(NFFT, 1 / RATE)
    frequency_mask = (frequencies >= LOW_HZ) & (frequencies <= HIGH_HZ)
    selected_frequencies = frequencies[frequency_mask]
    block_frames = int(round(block_seconds * RATE))
    if block_frames < NFFT:
        raise ValueError("block duration is too short")
    discard_frames = int(round(discard_leading_seconds * RATE))
    samples = {float(item["azimuth_deg"]): read_wav(_resolve(session, item["wav_path"]))[discard_frames:]
               for item in recordings}
    block_count = min(len(value) // block_frames for value in samples.values())
    if block_count < 6:
        raise ValueError("recordings need at least six complete evaluation blocks")
    split = block_count // 2
    folds = [(list(range(0, split)), list(range(split, block_count)), "first_to_second"),
             (list(range(split, block_count)), list(range(0, split)), "second_to_first")]
    predictions = []
    for train_indices, test_indices, fold_name in folds:
        templates = {angle: _template(value, train_indices, quiet_power, frequency_mask, block_frames)
                     for angle, value in samples.items()}
        for expected, value in samples.items():
            for block in test_indices:
                observed = feature(value[block * block_frames:(block + 1) * block_frames],
                                   quiet_power, frequency_mask)
                scored = []
                for candidate, template in templates.items():
                    score, details = compare(observed, template)
                    scored.append((score, candidate, details))
                scored.sort(reverse=True, key=lambda item: item[0])
                best, second = scored[:2]
                predictions.append({"fold": fold_name, "block": block,
                                    "expected_deg": expected, "predicted_deg": best[1],
                                    "error_deg": circular_error(best[1], expected),
                                    "score": round(best[0], 6),
                                    "margin": round(best[0] - second[0], 6),
                                    "runner_up_deg": second[1], "pair_details": best[2]})

    errors = np.asarray([item["error_deg"] for item in predictions])
    margins = np.asarray([item["margin"] for item in predictions])
    per_direction = {}
    for angle in sorted(samples):
        subset = [item for item in predictions if item["expected_deg"] == angle]
        values = np.asarray([item["error_deg"] for item in subset])
        per_direction[str(angle)] = {
            "samples": len(subset), "exact_rate": round(float(np.mean(values == 0)), 4),
            "within_30_deg_rate": round(float(np.mean(values <= 30)), 4),
            "median_error_deg": round(float(np.median(values)), 4),
            "maximum_error_deg": round(float(np.max(values)), 4),
            "median_margin": round(float(np.median([item["margin"] for item in subset])), 6),
        }
    summary = {
        "evaluation_scope": "time-block holdout within each recorded direction; not independent angular accuracy",
        "predictions": len(predictions),
        "exact_rate": round(float(np.mean(errors == 0)), 4),
        "within_30_deg_rate": round(float(np.mean(errors <= 30)), 4),
        "within_60_deg_rate": round(float(np.mean(errors <= 60)), 4),
        "median_error_deg": round(float(np.median(errors)), 4),
        "p90_error_deg": round(float(np.percentile(errors, 90)), 4),
        "maximum_error_deg": round(float(np.max(errors)), 4),
        "median_margin": round(float(np.median(margins)), 6),
        "p10_margin": round(float(np.percentile(margins, 10)), 6),
        "per_direction": per_direction,
    }
    internally_stable = bool(summary["exact_rate"] >= 0.75
                             and summary["within_30_deg_rate"] >= 0.9
                             and summary["p90_error_deg"] <= 30
                             and summary["median_margin"] >= 0.02
                             and all(item["within_30_deg_rate"] >= 0.75
                                     for item in per_direction.values()))
    full_templates = {angle: feature(value, quiet_power, frequency_mask)
                      for angle, value in samples.items()}
    model = {
        "schema": "m1-localization-steering-fingerprint/v1",
        "mode": "empirical_cross_spectrum",
        "sample_rate": RATE, "channel_indices": CHANNELS, "channel_mapping": MAPPING,
        "nfft": NFFT, "frequency_hz": np.round(selected_frequencies, 4).tolist(),
        "angles_deg": sorted(samples),
        "templates": [{"azimuth_deg": angle, "pairs": serialize_template(full_templates[angle])}
                      for angle in sorted(samples)],
        "development_evidence": summary,
        "activation_allowed": False,
        "limitations": [
            "The templates and time-block holdout come from the same recordings.",
            "No independent positions, distances, speech sources, or room conditions have been evaluated.",
            "Output resolution is initially limited to the recorded 30-degree directions.",
        ],
    }
    return {"schema": "m1-localization-steering-fingerprint-analysis/v1",
            "dataset": str(dataset_path), "block_seconds": block_seconds,
            "discarded_leading_seconds_per_recording": discard_leading_seconds,
            "block_count_per_direction": block_count, "frequency_range_hz": [LOW_HZ, HIGH_HZ],
            "summary": summary, "internally_stable_for_candidate_model": internally_stable,
            "predictions": predictions}, model


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线评估 M1 实测跨频谱方向指纹。")
    parser.add_argument("session", type=Path)
    parser.add_argument("--block-seconds", type=float, default=1.0)
    parser.add_argument("--discard-leading-seconds", type=float, default=1.0,
                        help="排除外部扬声器启动和声场建立的开头时长")
    args = parser.parse_args(argv)
    if not math.isfinite(args.block_seconds) or not 0.5 <= args.block_seconds <= 2:
        parser.error("block-seconds 必须在 0.5 到 2 秒之间")
    if (not math.isfinite(args.discard_leading_seconds)
            or not 0 <= args.discard_leading_seconds <= 2):
        parser.error("discard-leading-seconds 必须在 0 到 2 秒之间")
    analysis, model = analyze_session(args.session, block_seconds=args.block_seconds,
                                      discard_leading_seconds=args.discard_leading_seconds)
    analysis_path = args.session / "steering-fingerprint-analysis.json"
    model_path = args.session / "steering-fingerprint-model.candidate.json"
    analysis_path.write_text(json.dumps(analysis, ensure_ascii=False, indent=2,
                                        allow_nan=False) + "\n", encoding="utf-8")
    model_path.write_text(json.dumps(model, ensure_ascii=False, separators=(",", ":"),
                                     allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({"analysis": str(analysis_path.resolve()), "candidate_model": str(model_path.resolve()),
                      "internally_stable": analysis["internally_stable_for_candidate_model"],
                      "summary": analysis["summary"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
