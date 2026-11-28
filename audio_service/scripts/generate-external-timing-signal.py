#!/usr/bin/env python3
"""Generate the deterministic external broadband timing probe used in field runs."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
import wave


SAMPLE_RATE = 16000
DURATION_SECONDS = 10.0
BURST_STARTS_SECONDS = (0.8, 1.8, 3.0, 4.4, 5.9, 7.3, 8.7)
BURST_SECONDS = 0.16
RAMP_SECONDS = 0.012
AMPLITUDE = 0.42


def samples():
    total = round(DURATION_SECONDS * SAMPLE_RATE)
    values = [0.0] * total
    burst_frames = round(BURST_SECONDS * SAMPLE_RATE)
    ramp_frames = round(RAMP_SECONDS * SAMPLE_RATE)
    for burst_index, start_seconds in enumerate(BURST_STARTS_SECONDS):
        start = round(start_seconds * SAMPLE_RATE)
        low, high = (650.0, 3400.0) if burst_index % 2 == 0 else (3400.0, 650.0)
        slope = (high - low) / BURST_SECONDS
        for offset in range(burst_frames):
            time_seconds = offset / SAMPLE_RATE
            phase = 2 * math.pi * (low * time_seconds + 0.5 * slope * time_seconds * time_seconds)
            envelope = 1.0
            if offset < ramp_frames:
                envelope = 0.5 - 0.5 * math.cos(math.pi * offset / ramp_frames)
            elif offset >= burst_frames - ramp_frames:
                envelope = 0.5 - 0.5 * math.cos(
                    math.pi * (burst_frames - 1 - offset) / ramp_frames
                )
            # A low-amplitude second tone makes the energy envelope robust to
            # speech-band filtering without creating clipping.
            value = AMPLITUDE * envelope * (
                0.82 * math.sin(phase) + 0.18 * math.sin(2 * math.pi * 997 * time_seconds)
            )
            values[start + offset] = max(-1.0, min(1.0, value))
    return [round(value * 32767) for value in values]


def generate(output):
    output = Path(output).resolve()
    if output.suffix.lower() != ".wav":
        raise ValueError("output must use the .wav extension")
    output.parent.mkdir(parents=True, exist_ok=True)
    pcm = b"".join(struct.pack("<h", value) for value in samples())
    with wave.open(str(output), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(SAMPLE_RATE)
        target.writeframes(pcm)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    manifest = {
        "schema": "m1-external-audio-timing-signal/v1",
        "signal_id": "external-broadband-chirp-v1:" + digest[:16],
        "wav": output.name,
        "sha256": digest,
        "sample_rate_hz": SAMPLE_RATE,
        "channels": 1,
        "sample_format": "S16_LE",
        "duration_seconds": DURATION_SECONDS,
        "burst_start_seconds": list(BURST_STARTS_SECONDS),
        "burst_duration_seconds": BURST_SECONDS,
        "purpose": "external raw-array to processed-speech timing correlation",
        "not_for": ["hearing tests", "sound-localization accuracy acceptance"],
    }
    manifest_path = output.with_suffix(".json")
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return manifest_path, manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        manifest_path, manifest = generate(args.output)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps({"wav": str(args.output.resolve()), "manifest": str(manifest_path),
                      "signal_id": manifest["signal_id"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
