"""Replay a steering dataset through the production Localizer without hardware."""
from __future__ import annotations

import argparse
import json
import sys
import wave
from collections import Counter
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from localization.dsp import Localizer
from localization.noise_profile import load_profile


def read(path):
    with wave.open(str(path), "rb") as source:
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (16000, 6, 2):
            raise ValueError("incompatible replay WAV")
        values = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2").reshape(-1, 6)
    return values[:, [0, 2, 3]]


def angular_error(first, second):
    return abs((float(first) - float(second) + 180) % 360 - 180)


def evaluate(session, model_path, profile_path, attenuation_db=0.0):
    session = Path(session).resolve()
    dataset = json.loads((session / "steering-dataset.json").read_text(encoding="utf-8"))
    model = json.loads(Path(model_path).read_text(encoding="utf-8"))
    model["activation_allowed"] = True
    profile = load_profile(profile_path)
    config = {"sample_rate": 16000, "frame_samples": 1024, "channel_indices": [0, 2, 3],
              "noise_profile": profile, "spectral_smoothing_frames": 5,
              "fingerprint_smoothing_frames": 12,
              "fingerprint_weak_min_level_dbfs": -70,
              "fingerprint_stability_angle_deg": 20,
              "min_level_dbfs": -62, "min_snr_db": 6, "temporal_confirmation_frames": 2,
              "steering_fingerprint_model": model, "calibrated": True,
              "geometry_version": "empirical-cross-spectrum-v1"}
    directions = []
    for item in dataset["recordings"]:
        expected = float(item["azimuth_deg"])
        localizer = Localizer(config)
        samples = read(session / Path(item["wav_path"]).name)
        accepted = []
        reasons = Counter()
        for offset in range(0, len(samples) - 1023, 1024):
            chunk = samples[offset:offset + 1024]
            if attenuation_db:
                chunk = chunk.astype(np.float64) / 32768.0 * 10**(-attenuation_db / 20.0)
            result = localizer.process(chunk)
            reasons[result.get("reason") or "valid"] += 1
            if result.get("valid"):
                accepted.append(float(result["azimuth_deg"]))
        exact = sum(value == expected for value in accepted)
        near = sum(angular_error(value, expected) <= 30 for value in accepted)
        errors = [angular_error(value, expected) for value in accepted]
        directions.append({"expected_deg": expected, "valid_frames": len(accepted),
                           "exact_frames": exact, "within_30_deg_frames": near,
                           "exact_rate": exact / len(accepted) if accepted else 0,
                           "mean_abs_error_deg": float(np.mean(errors)) if errors else None,
                           "p95_abs_error_deg": float(np.percentile(errors, 95)) if errors else None,
                           "predictions": dict(Counter(str(value) for value in accepted)),
                           "reasons": dict(reasons)})
    valid = sum(item["valid_frames"] for item in directions)
    exact = sum(item["exact_frames"] for item in directions)
    near = sum(item["within_30_deg_frames"] for item in directions)
    errors = [error for item in directions for error in
              [angular_error(float(value), item["expected_deg"])
               for value, count in item["predictions"].items() for _ in range(count)]]
    return {"schema": "m1-localization-fingerprint-runtime-replay/v1",
            "scope": "same recordings as model development; not independent accuracy",
            "synthetic_attenuation_db": float(attenuation_db),
            "valid_frames": valid, "exact_rate": exact / valid if valid else 0,
            "within_30_deg_rate": near / valid if valid else 0,
            "mean_abs_error_deg": float(np.mean(errors)) if errors else None,
            "p95_abs_error_deg": float(np.percentile(errors, 95)) if errors else None,
            "directions": directions}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("session", type=Path)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--profile", type=Path, default=ROOT / "data" / "localization-noise-profile.npz")
    parser.add_argument("--attenuation-db", type=float, default=0.0)
    args = parser.parse_args(argv)
    model = args.model or args.session / "steering-fingerprint-model.candidate.json"
    result = evaluate(args.session, model, args.profile, args.attenuation_db)
    suffix = "" if not args.attenuation_db else f"-attenuated-{args.attenuation_db:g}db"
    output = args.session / f"steering-fingerprint-runtime-replay{suffix}.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output.resolve()), **{key: result[key]
          for key in ("valid_frames", "exact_rate", "within_30_deg_rate",
                      "mean_abs_error_deg", "p95_abs_error_deg")}}, ensure_ascii=False, indent=2))
    return 0 if result["valid_frames"] and result["within_30_deg_rate"] >= .9 else 2


if __name__ == "__main__":
    raise SystemExit(main())
