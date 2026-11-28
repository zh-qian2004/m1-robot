"""Analyze a user-recorded M1 broadband steering dataset without changing the robot."""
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
BANDS = [(400, 800), (800, 1200), (1200, 1800),
         (1800, 2500), (2500, 3200), (3200, 3800)]


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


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


def welch(samples):
    if len(samples) < NFFT:
        raise ValueError("recording is shorter than one analysis window")
    window = np.hanning(NFFT)
    frames = np.stack([samples[start:start + NFFT]
                       for start in range(0, len(samples) - NFFT + 1, HOP)])
    frames -= frames.mean(axis=1, keepdims=True)
    transforms = np.fft.rfft(frames * window[None, :, None], axis=1)
    powers = np.mean(np.abs(transforms) ** 2, axis=0)
    crosses = np.stack([np.mean(transforms[:, :, first] * transforms[:, :, second].conj(), axis=0)
                        for first, second in PAIRS])
    levels = 10 * np.log10(np.maximum(np.mean(samples ** 2, axis=0), 1e-12))
    return powers, crosses, len(frames), levels


def phase_fit(frequencies, cross, coherence):
    if len(frequencies) < 12 or np.ptp(frequencies) < 120:
        return {"status": "insufficient_frequency_support", "qualified_bins": int(len(frequencies))}
    delays = np.arange(-32, 32 + 1 / 64, 1 / 64)
    unit = cross / np.maximum(np.abs(cross), 1e-30)
    weights = coherence / max(float(np.sum(coherence)), 1e-30)
    compensation = np.exp(2j * np.pi * frequencies[:, None] * delays[None, :] / RATE)
    sums = np.sum(weights[:, None] * unit[:, None] * compensation, axis=0)
    best = int(np.argmax(np.abs(sums)))
    intercept = float(np.angle(sums[best]))
    residual = np.angle(unit * compensation[:, best] * np.exp(-1j * intercept))
    residual_degrees = np.abs(np.degrees(residual))
    return {
        "status": "fit",
        "qualified_bins": int(len(frequencies)),
        "frequency_span_hz": round(float(np.ptp(frequencies)), 3),
        "delay_samples": round(float(delays[best]), 6),
        "phase_intercept_deg": round(float(np.degrees(intercept)), 4),
        "phase_residual_rms_deg": round(float(np.degrees(np.sqrt(np.sum(weights * residual ** 2)))), 4),
        "phase_residual_p90_abs_deg": round(float(np.percentile(residual_degrees, 90)), 4),
        "circular_resultant": round(float(abs(sums[best])), 6),
        "at_search_boundary": best in (0, len(delays) - 1),
        "coherence_median_of_fit_bins": round(float(np.median(coherence)), 6),
    }


def circular_max_gap(angles):
    if not angles:
        return None
    values = np.sort(np.mod(np.asarray(angles, dtype=float), 360.0))
    return round(float(np.max(np.diff(np.r_[values, values[0] + 360.0]))), 4)


def _resolve_recording(session, value):
    path = Path(value)
    return path if path.is_absolute() else session / path


def analyze_session(session):
    session = Path(session).resolve()
    dataset_path = session / "steering-dataset.json"
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    if dataset.get("schema") != "m1-localization-steering-dataset/v1":
        raise ValueError("unsupported steering dataset schema")
    if dataset.get("channel_indices") != CHANNELS or dataset.get("channel_mapping") != MAPPING:
        raise ValueError("steering dataset channel mapping does not match this analyzer")
    recordings = dataset.get("recordings")
    if not isinstance(recordings, list) or not recordings:
        raise ValueError("steering dataset has no accepted direction recordings")
    silence_path = _resolve_recording(session, dataset.get("silence_wav", ""))
    quiet_power, _, quiet_frames, quiet_levels = welch(read_wav(silence_path))
    frequencies = np.fft.rfftfreq(NFFT, 1 / RATE)
    result = {
        "schema": "m1-localization-steering-analysis/v1",
        "dataset": str(dataset_path),
        "channel_indices": CHANNELS,
        "channel_mapping": MAPPING,
        "method": {
            "sample_rate": RATE, "nfft": NFFT, "hop": HOP, "window": "Hann",
            "bands_hz": [list(band) for band in BANDS],
            "qualified_bin_gate": "MSC >= 0.5 and both channels >= 6 dB over silence",
            "usable_band_gate": "fit, >=12 bins, circular resultant >=0.65, phase residual P90 <=60 deg, not boundary",
            "positive_delay": "first selected microphone arrives later than second",
            "statistical_limit": "Calibration-source coherence is support evidence, not held-out angular accuracy.",
        },
        "silence": {"wav_path": str(silence_path), "welch_frames": quiet_frames,
                    "channel_levels_dbfs": np.round(quiet_levels, 4).tolist()},
        "directions": [],
    }
    support = {name: [] for name in PAIR_NAMES}
    for item in sorted(recordings, key=lambda entry: float(entry["azimuth_deg"])):
        angle = item.get("azimuth_deg")
        if not _finite(angle) or not -180 <= angle <= 180:
            raise ValueError("recording has invalid robot-relative azimuth")
        wav_path = _resolve_recording(session, item.get("wav_path", ""))
        power, crosses, frame_count, levels = welch(read_wav(wav_path))
        direction = {"azimuth_deg": float(angle), "label": item.get("label"),
                     "wav_path": str(wav_path), "welch_frames": frame_count,
                     "channel_levels_dbfs": np.round(levels, 4).tolist(), "pairs": {}}
        gain = 10 * np.log10(np.maximum(power / np.maximum(quiet_power, 1e-30), 1e-30))
        for pair_index, ((first, second), name) in enumerate(zip(PAIRS, PAIR_NAMES)):
            cross = crosses[pair_index]
            coherence = np.clip(np.abs(cross) ** 2 /
                                np.maximum(power[:, first] * power[:, second], 1e-30), 0, 1)
            pair_result = {"microphones": [MAPPING[first], MAPPING[second]], "bands": {}}
            pair_usable = False
            for low, high in BANDS:
                band = (frequencies >= low) & (frequencies < high)
                selected = band & (coherence >= 0.5) & (gain[:, first] >= 6) & (gain[:, second] >= 6)
                fit = phase_fit(frequencies[selected], cross[selected], coherence[selected])
                usable = bool(fit.get("status") == "fit" and fit["qualified_bins"] >= 12
                              and fit["circular_resultant"] >= 0.65
                              and fit["phase_residual_p90_abs_deg"] <= 60
                              and not fit["at_search_boundary"])
                pair_usable = pair_usable or usable
                pair_result["bands"][f"{low}-{high}"] = {
                    "coherence_p10_p50_p90": np.round(np.percentile(coherence[band], [10, 50, 90]), 6).tolist(),
                    "qualified_bins": int(np.count_nonzero(selected)),
                    "signal_over_silence_db_median": [round(float(np.median(gain[band, first])), 4),
                                                        round(float(np.median(gain[band, second])), 4)],
                    "level_first_over_second_db_median": round(float(np.median(
                        10 * np.log10(np.maximum(power[band, first] / np.maximum(power[band, second], 1e-30), 1e-30)))), 4),
                    "phase_fit": fit, "usable": usable,
                }
            pair_result["usable_at_direction"] = pair_usable
            if pair_usable:
                support[name].append(float(angle))
            direction["pairs"][name] = pair_result
        direction["usable_pair_count"] = sum(pair["usable_at_direction"] for pair in direction["pairs"].values())
        result["directions"].append(direction)
    result["coverage"] = {}
    for name, angles in support.items():
        result["coverage"][name] = {"usable_directions": len(angles), "angles_deg": angles,
                                    "maximum_angular_gap_deg": circular_max_gap(angles)}
    result["ready_for_model_development"] = all(
        value["usable_directions"] >= 6 and value["maximum_angular_gap_deg"] is not None
        and value["maximum_angular_gap_deg"] <= 120 for value in result["coverage"].values())
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="分析 M1 三麦外部宽带方向数据集。")
    parser.add_argument("session", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    result = analyze_session(args.session)
    output = args.output or (args.session / "steering-analysis.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(str(output.resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
