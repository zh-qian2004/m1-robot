#!/usr/bin/env python3
"""Estimate raw-array to processed-mono delay from a dual timing capture."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import statistics
import sys
import wave

import numpy as np


def _wav(path):
    with wave.open(str(path), "rb") as wav:
        if wav.getsampwidth() != 2 or wav.getframerate() != 16000:
            raise ValueError(f"unsupported WAV format: {path}")
        channels = wav.getnchannels()
        data = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(np.float64)
    if channels not in (1, 6) or data.size % channels:
        raise ValueError(f"unsupported WAV channels: {path}")
    return data.reshape(-1, channels), channels


def _feature(values):
    values = values - np.median(values)
    # A derivative rejects DC/slow drift; short-time energy survives vendor
    # filtering better than waveform phase.  NumPy-only keeps this runnable in
    # the repository's lightweight test environment.
    filtered = np.diff(values, prepend=values[0])
    envelope = np.sqrt(np.convolve(filtered * filtered, np.ones(160) / 160, mode="same"))
    envelope = envelope[::16]
    envelope -= np.mean(envelope)
    scale = np.linalg.norm(envelope)
    return envelope / scale if scale > 1e-12 else envelope


def _correlate(raw, mono, expected_offset_samples, search_seconds=1.5):
    raw_f, mono_f = _feature(raw), _feature(mono)
    factor = 1000  # feature rate after 16:1 decimation
    expected = expected_offset_samples / 16
    radius = int(search_seconds * factor)
    size = len(mono_f) + len(raw_f) - 1
    fft_size = 1 << (size - 1).bit_length()
    full = np.fft.irfft(np.fft.rfft(mono_f, fft_size)
                        * np.fft.rfft(raw_f[::-1], fft_size), fft_size)[:size]
    lags = np.arange(-(len(raw_f) - 1), len(mono_f))
    mask = np.abs(lags - expected) <= radius
    if not np.any(mask):
        raise ValueError("no correlation lags in requested window")
    selected = np.flatnonzero(mask)
    peak_index = selected[int(np.argmax(full[mask]))]
    peak = float(full[peak_index])
    lag = int(lags[peak_index])
    # Robust contrast against ordinary ambient-envelope correlations.
    background = np.abs(full[mask])
    median = float(np.median(background))
    mad = float(np.median(np.abs(background - median)))
    z = (peak - median) / max(1e-12, 1.4826 * mad)
    return {"lag_feature_samples": lag, "lag_ms": lag, "peak": peak, "peak_robust_z": z}


def analyze(directory):
    directory = Path(directory)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema") != "m1-audio-pipeline-timing-collection/v1" or manifest.get("completed") is not True:
        raise ValueError("collection manifest is incomplete or unsupported")
    raw, raw_channels = _wav(directory / "raw-array.wav")
    mono, mono_channels = _wav(directory / "processed-mono.wav")
    if raw_channels != 6 or mono_channels != 1:
        raise ValueError("expected six-channel raw and mono processed WAVs")
    raw_start = (((manifest.get("raw_recording") or {}).get("completed") or {}).get("metadata") or {}).get(
        "first_captured_mono")
    processed = manifest.get("processed_stream") or {}
    mono_receive = processed.get("first_frame_received_mono")
    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in (raw_start, mono_receive)):
        raise ValueError("collection lacks file-start timing anchors")
    stats = processed.get("stats") or []
    start_estimates = []
    for item in stats:
        if (item.get("dropped_frames") == 0
                and isinstance(item.get("lag_ms"), (int, float))
                and isinstance(item.get("sent_frames"), int) and item["sent_frames"] > 0):
            anchor = item.get("server_sent_mono")
            if not isinstance(anchor, (int, float)):
                anchor = item.get("collector_received_mono")
            if not isinstance(anchor, (int, float)):
                continue
            last_capture = anchor - item["lag_ms"] / 1000
            start_estimates.append(last_capture - (item["sent_frames"] - 1) * .020)
    # New collections use the reconstructed Gateway sample clock.  The receipt
    # fallback keeps old diagnostics readable but can never verify timing.
    mono_start_estimate = (statistics.median(start_estimates)
                           if start_estimates else mono_receive - .020)
    expected = round((raw_start - mono_start_estimate) * 16000)
    channels = []
    for index in range(6):
        item = _correlate(raw[:, index], mono[:, 0], expected)
        item["raw_channel"] = index
        channels.append(item)
    strong = [item for item in channels if item["peak_robust_z"] >= 8.]
    consensus = []
    for centre in strong:
        group = [item for item in strong if abs(item["lag_ms"] - centre["lag_ms"]) <= 50]
        if len(group) > len(consensus):
            consensus = group
    best = max(consensus or channels, key=lambda item: item["peak_robust_z"])
    dropped = max([item.get("dropped_frames", 0) for item in stats] or [0])
    continuity_passed = dropped == 0
    start_spread_ms = ((max(start_estimates) - min(start_estimates)) * 1000
                       if len(start_estimates) > 1 else None)
    content_offset = (mono_start_estimate - raw_start) * 1000 + best["lag_ms"]
    result = {
        "schema": "m1-audio-pipeline-timing-analysis/v1",
        "collection": str(directory.resolve()),
        "development_only": True,
        "timing_verified": False,
        "raw_start_captured_mono": raw_start,
        "processed_start_receive_estimate_mono": mono_start_estimate,
        "processed_start_estimation": {
            "method": ("gateway_sample_clock_from_stats" if start_estimates
                       else "first_websocket_receipt_minus_one_frame_fallback"),
            "estimates": len(start_estimates),
            "spread_ms": start_spread_ms,
        },
        "expected_file_alignment_ms": expected / 16,
        "best": best,
        "channels": channels,
        "processed_minus_raw_audio_content_ms": content_offset,
        "quality_gate": {"minimum_peak_robust_z": 8., "minimum_consensus_channels": 3,
                         "consensus_channels": [item["raw_channel"] for item in consensus],
                         "maximum_consensus_spread_ms": 50.,
                         "processed_stream_dropped_frames": dropped,
                         "continuity_passed": continuity_passed,
                         "passed": (best["peak_robust_z"] >= 8. and len(consensus) >= 3
                                    and continuity_passed and len(start_estimates) >= 3
                                    and start_spread_ms is not None and start_spread_ms <= 20.)},
        "limitations": [
            "Gateway sample-clock reconstruction includes local WebSocket scheduling; use a conservative bound.",
            "One ambient recording cannot freeze an upstream latency bound.",
            "Repeated captures with a deliberate external broadband transient are required for verification.",
        ],
    }
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    args = parser.parse_args(argv)
    try:
        result = analyze(args.session)
        (args.session / "analysis.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8")
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"analysis failed: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"timing_verified": False, "quality_gate": result["quality_gate"],
                      "best": result["best"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
