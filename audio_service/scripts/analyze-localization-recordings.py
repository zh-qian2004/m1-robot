#!/usr/bin/env python3
"""Read-only diagnostics for labelled six-channel localization WAV recordings.

This compares channel hypotheses; it never changes a mapping, calibrates a
localizer, or contacts hardware. Levels/SNR are measurements and the energy
activity estimate is not a speech recognizer. Raw waveforms are not exported.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import sys
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from localization.dsp import Localizer


PHASES = ("silence", "front", "left")
HYPOTHESES = {"channels_0_2_3": [0, 2, 3], "channels_1_2_3": [1, 2, 3]}
BANDS = {"250_1000_hz": (250, 1000), "1000_2000_hz": (1000, 2000),
         "2000_4000_hz": (2000, 4000), "250_4000_hz": (250, 4000)}
SAMPLE_RATE = 16000


def db(power):
    return 10 * np.log10(np.maximum(power, 1e-12))


def read_recording(path):
    """Require the recorder's exact PCM format and bound memory use."""
    path = Path(path)
    with wave.open(str(path), "rb") as source:
        if (source.getnchannels(), source.getframerate(), source.getsampwidth(), source.getcomptype()) != (6, 16000, 2, "NONE"):
            raise ValueError(f"{path.name}: expected six-channel 16000 Hz signed PCM16 WAV")
        count = source.getnframes()
        if count < 1024 or count > SAMPLE_RATE * 120:
            raise ValueError(f"{path.name}: expected between 1024 samples and 120 seconds")
        raw = source.readframes(count)
        if len(raw) != count * 12:
            raise ValueError(f"{path.name}: truncated PCM data")
    return np.frombuffer(raw, dtype="<i2").reshape(-1, 6)


def find_recordings(directory):
    found = {}
    for path in sorted(Path(directory).rglob("*.wav")):
        stem = path.stem.lower()
        phase = next((name for name in PHASES if stem == name or stem.startswith(name + "-")
                      or path.parent.name.lower() == name), None)
        if phase is None and path.with_suffix(".json").exists():
            try:
                label = json.loads(path.with_suffix(".json").read_text(encoding="utf-8")).get("label")
                phase = label if label in PHASES else None
            except (OSError, ValueError, AttributeError):
                pass
        if phase is not None:
            if phase in found:
                raise ValueError(f"multiple {phase} WAV files found; select a single diagnostic session")
            found[phase] = path
    missing = [name for name in PHASES if name not in found]
    if missing:
        raise ValueError("missing labelled WAV recordings: " + ", ".join(missing))
    return found


def distribution(values):
    values = np.asarray(values, dtype=float)
    if not len(values):
        return {"count": 0}
    median = np.median(values, axis=0)
    return {"count": len(values), "median": np.round(median, 4).tolist(),
            "mad": np.round(np.median(np.abs(values - median), axis=0), 4).tolist(),
            "p10": np.round(np.percentile(values, 10, axis=0), 4).tolist(),
            "p90": np.round(np.percentile(values, 90, axis=0), 4).tolist()}


def channel_measurements(pcm, frame_samples):
    values = pcm.astype(float) / 32768
    centered = values - values.mean(axis=0)
    powers = np.mean(centered**2, axis=0)
    count = len(values) // frame_samples
    frames = values[:count*frame_samples].reshape(count, frame_samples, 6)
    frames = frames - frames.mean(axis=1, keepdims=True)
    window = np.hanning(frame_samples)
    nfft = 1 << (2*frame_samples-1).bit_length()
    frequencies = np.fft.rfftfreq(nfft, 1/SAMPLE_RATE)
    spectrum = np.fft.rfft(frames * window[None, :, None], n=nfft, axis=1)
    weighted_power = np.abs(spectrum)**2
    weighted_power[:, 1:-1] *= 2
    frame_band_powers = {}
    for name, (low, high) in BANDS.items():
        mask = (frequencies >= low) & (frequencies < high)
        if high == 4000:
            mask |= frequencies == high
        frame_band_powers[name] = weighted_power[:, mask].sum(axis=1) / (nfft*np.sum(window**2))
    return {"sample_frames": len(values), "duration_seconds": round(len(values)/SAMPLE_RATE, 4),
            "analysis_frames": count, "ignored_tail_samples": len(values) % frame_samples,
            "rms_dbfs": np.round(db(powers), 3).tolist(),
            "rms_pcm_counts": np.round(np.sqrt(powers)*32768, 3).tolist(),
            "peak_pcm_counts": np.max(np.abs(pcm.astype(np.int32)), axis=0).tolist(),
            "dc_pcm_counts": np.round(pcm.mean(axis=0), 3).tolist(),
            "clip_ratio": np.round(np.mean(np.abs(values) >= 32700/32768, axis=0), 6).tolist(),
            "inactive_channels": np.flatnonzero(np.sqrt(powers)*32768 < 0.5).tolist(),
            "band_levels_dbfs": {name: np.round(db(power.mean(axis=0)), 3).tolist()
                                  for name, power in frame_band_powers.items()}}, frame_band_powers


def pair_relations(pcm):
    """Find exact copy/opposite samples and delay-aligned polarity clues.

    The normalized correlation is ordinary band-limited correlation, separate
    from PHAT. Negative correlation alone is a clue, not proof of wiring.
    Bound this global diagnostic to the first eight seconds of each recording.
    """
    pcm = pcm[:SAMPLE_RATE*8]
    values = pcm.astype(float) / 32768
    values -= values.mean(axis=0)
    rms_counts = np.sqrt(np.mean(values**2, axis=0)) * 32768
    values *= np.hanning(len(values))[:, None]
    nfft = 1 << (2*len(values)-1).bit_length()
    spectrum = np.fft.rfft(values, n=nfft, axis=0)
    frequencies = np.fft.rfftfreq(nfft, 1/SAMPLE_RATE)
    spectrum[(frequencies < 250) | (frequencies > 4000)] = 0
    weights = np.full(len(spectrum), 2.0)
    weights[[0, -1]] = 1
    energies = (np.abs(spectrum)**2 * weights[:, None]).sum(axis=0) / nfft
    lags = np.arange(-32, 33)
    result = []
    for first in range(6):
        for second in range(first+1, 6):
            informative = bool(min(rms_counts[first], rms_counts[second]) >= 0.5)
            correlation = np.fft.irfft(spectrum[:, first]*np.conj(spectrum[:, second]), n=nfft)
            correlation = correlation[lags % nfft] / max(math.sqrt(energies[first]*energies[second]), 1e-15)
            best = int(np.argmax(np.abs(correlation)))
            signed = float(np.clip(correlation[best], -1, 1))
            equal = float(np.mean(pcm[:, first] == pcm[:, second]))
            opposite = float(np.mean(pcm[:, first].astype(np.int32) == -pcm[:, second].astype(np.int32)))
            result.append({"channels": [first, second], "informative": informative,
                           "equal_sample_fraction": round(equal, 6),
                           "opposite_sample_fraction": round(opposite, 6),
                           "exact_duplicate_clue": informative and equal >= 0.9999,
                           "polarity_inversion_clue": informative and signed <= -0.8,
                           "strongest_signed_correlation": round(signed, 4),
                           "strongest_correlation_lag_samples": int(lags[best])})
    return result


def analyze_hypothesis(pcm, indices, frame_samples, silence_noise_dbfs):
    localizer = Localizer()
    values = pcm[:, indices].astype(float) / 32768
    rows = []
    for offset in range(0, len(values)-frame_samples+1, frame_samples):
        frame = values[offset:offset+frame_samples]
        _, _, delays, coherence, peaks, band_powers, spectral = localizer._curves(frame)
        level = float(db(np.median(band_powers)))
        snr = level - silence_noise_dbfs
        closure = abs(delays[1]-delays[0]-delays[2])
        gates = {"absolute_level": level >= localizer.min_level_dbfs,
                 "snr": snr >= localizer.min_snr_db, "spectral": spectral >= localizer.min_spectral_bins,
                 "coherence": min(coherence) >= localizer.min_coherence and np.mean(coherence) >= localizer.min_coherence+0.05,
                 "closure": closure <= localizer.max_consistency, "calibration_peak": min(peaks) >= 1.08,
                 "clip": float(np.mean(np.abs(frame) >= 32700/32768)) <= localizer.max_clip_ratio}
        rows.append({"offset_samples": offset, "tdoa_samples": delays, "coherence": coherence,
                     "pair_peak_ratios": peaks, "closure_samples": closure,
                     "band_level_dbfs": level, "snr_db": snr, "spectral_effective_bins": spectral,
                     "gates": {name: bool(value) for name, value in gates.items()}})
    def subset(name):
        if name == "snr_spectral":
            return [row for row in rows if row["gates"]["snr"] and row["gates"]["spectral"]]
        if name == "all_except_absolute":
            return [row for row in rows if all(value for key, value in row["gates"].items() if key != "absolute_level")]
        return [row for row in rows if all(row["gates"].values())]
    subsets = {}
    for name in ("snr_spectral", "all_except_absolute", "all_signal_gates"):
        selected = subset(name)
        subsets[name] = {"count": len(selected), "tdoa_samples": distribution([row["tdoa_samples"] for row in selected]),
                         "coherence": distribution([row["coherence"] for row in selected]),
                         "closure_samples": distribution([row["closure_samples"] for row in selected])}
    return {"channels": indices, "pairs": [[indices[0], indices[1]], [indices[0], indices[2]], [indices[1], indices[2]]],
            "analysis_frames": len(rows), "silence_reference_dbfs": round(silence_noise_dbfs, 4),
            "gate_fail_counts": {name: sum(not row["gates"][name] for row in rows) for name in rows[0]["gates"]},
            "joint_failure_counts": dict(Counter(",".join(name for name, value in row["gates"].items() if not value) or "PASS" for row in rows)),
            "only_absolute_rejected": sum(not row["gates"]["absolute_level"] and all(value for name, value in row["gates"].items() if name != "absolute_level") for row in rows),
            "tdoa_samples": distribution([row["tdoa_samples"] for row in rows]),
            "coherence": distribution([row["coherence"] for row in rows]),
            "pair_peak_ratios": distribution([row["pair_peak_ratios"] for row in rows]),
            "closure_samples": distribution([row["closure_samples"] for row in rows]),
            "band_level_dbfs": distribution([row["band_level_dbfs"] for row in rows]),
            "snr_db": distribution([row["snr_db"] for row in rows]),
            "spectral_effective_bins": distribution([row["spectral_effective_bins"] for row in rows]),
            "subsets": subsets}, rows


def analyze_session(directory, frame_samples=1024, include_frames=False):
    if frame_samples not in (512, 1024):
        raise ValueError("frame_samples must be 512 or 1024")
    paths = find_recordings(directory)
    recordings = {phase: read_recording(path) for phase, path in paths.items()}
    measured = {phase: channel_measurements(pcm, frame_samples) for phase, pcm in recordings.items()}
    result = {"schema": "m1-localization-offline-diagnostics/v1", "read_only": True,
              "sample_rate": SAMPLE_RATE, "frame_samples": frame_samples,
              "delay_convention": "tau_ij = arrival_i - arrival_j; positive means channel i receives later",
              "mapping_warning": "Channel hypotheses and polarity/copy clues are not proof of wiring. No mapping, thresholds or calibration are changed.",
              "snr_method": "Fixed median frame band level from labelled silence, separately for each channel hypothesis; not the online adaptive SNR.",
              "limitations": ["Phase labels include pauses; energy gates are not speech recognition.",
                              "Microphone/reference roles cannot be established from correlation alone; inactive reference channels can be normal.",
                              "No direction angles or automatic calibration are produced.",
                              "Global polarity/copy correlation is limited to each recording's first eight seconds."],
              "phases": {}}
    quiet_bands = measured["silence"][1]
    for phase in PHASES:
        channels, bands = measured[phase]
        channels["band_snr_vs_silence_db"] = {name: np.round(db(power.mean(axis=0))-db(quiet_bands[name].mean(axis=0)), 3).tolist()
                                                    for name, power in bands.items()}
        item = {"path": str(paths[phase].resolve()), "channels": channels,
                "pair_relations": pair_relations(recordings[phase]), "hypotheses": {}}
        for name, indices in HYPOTHESES.items():
            quiet = float(np.median(db(np.median(quiet_bands["250_4000_hz"][:, indices], axis=1))))
            hypothesis, frames = analyze_hypothesis(recordings[phase], indices, frame_samples, quiet)
            if include_frames:
                hypothesis["frames"] = frames
            item["hypotheses"][name] = hypothesis
        result["phases"][phase] = item
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_directory", type=Path)
    parser.add_argument("--frame-samples", type=int, choices=(512, 1024), default=1024)
    parser.add_argument("--frame-details", action="store_true", help="include every analyzed frame in JSON")
    args = parser.parse_args()
    try:
        result = analyze_session(args.session_directory, args.frame_samples, args.frame_details)
    except (OSError, ValueError, wave.Error) as error:
        parser.exit(2, f"analysis failed: {error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
