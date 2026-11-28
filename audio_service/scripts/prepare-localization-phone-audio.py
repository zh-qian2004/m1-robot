#!/usr/bin/env python3
"""Export finite phone playback WAVs; never plays or records any sound."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import tempfile
import wave

import numpy as np


HERE = Path(__file__).resolve().parent


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path,
                        default=HERE.parents[1] / "artifacts" / "phone-localization-signals")
    parser.add_argument("--channel", choices=("left", "right"), default="right")
    parser.add_argument("--duration", type=int, choices=range(30, 121), default=90,
                        metavar="30..120", help="有限正式信号时长；默认 90 秒，不循环")
    args = parser.parse_args(argv)
    geometry = load("m1_phone_export_geometry", "calibrate-localization-geometry.py")
    playback = load("m1_phone_export_playback", "localization_playback.py")
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    probe = output / f"{args.channel}-probe-6s.wav"
    noise = output / f"{args.channel}-noise-{args.duration}s.wav"
    manifest = output / f"{args.channel}-signals.json"
    if any(path.exists() for path in (probe, noise, manifest)):
        parser.error("目标文件已存在，未覆盖；如需新信号请指定新的 --output-dir")
    sample_rate = 16000
    with tempfile.TemporaryDirectory(prefix="m1-phone-export-") as tmp:
        directory = Path(tmp)
        t = np.arange(6 * sample_rate) / sample_rate
        phase = t % 1.0
        envelope = np.minimum(np.clip(phase / .02, 0, 1), np.clip((.65 - phase) / .02, 0, 1))
        tone = (.18 * np.sin(2 * np.pi * 850 * t) * envelope * 32767).round().astype("<i2")
        mono_probe = directory / "probe.wav"
        with wave.open(str(mono_probe), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            wav.writeframes(tone.tobytes())
        mono_noise = geometry.generate_calibration_signal(directory / "noise.wav", args.duration,
                                                          sample_rate=sample_rate, seed=20261126)
        playback.prepare_signal(mono_probe, probe, args.channel)
        playback.prepare_signal(mono_noise, noise, args.channel)
    metadata = {
        "schema": "m1-phone-playback-files/v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "purpose": "Phone audibility check and independently labelled robot localization sampling",
        "generator": str(Path(__file__).resolve()),
        "recorded_audio": False,
        "stop": "Pause on phone; files are finite and must not be looped",
        "probe": {**playback.signal_metadata(probe, args.channel), "tone_hz": 850},
        "sampling": {**playback.signal_metadata(noise, args.channel), "band_hz": [400, 3800],
                     "seed": 20261126, "playback_control": "phone_manual"},
        "limitations": ["Digital channel silence does not prove a single physical speaker.",
                        "Phone volume, orientation and placement require operator confirmation.",
                        "A file hash does not verify that the phone kept playing during capture."],
    }
    with manifest.open("x", encoding="utf-8") as handle:
        json.dump(metadata, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(json.dumps({"probe": str(probe), "sampling": str(noise), "metadata": str(manifest)},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
