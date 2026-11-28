"""Versioned, non-pickle ambient PSD/cross-spectrum references for localization."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import wave

import numpy as np

SCHEMA = "m1-localization-noise-profile/v1"
WINDOW = "hann_symmetric"
PREPROCESSING_VERSION = "demean-hann-rfft-v1"
PAIRS = ((0, 1), (0, 2), (1, 2))
ARRAY_KEYS = ("power_spectrum", "cross_spectrum")


def _identifier(profile):
    metadata = {key: value for key, value in profile.items() if key not in (*ARRAY_KEYS, "profile_id")}
    digest = hashlib.sha256(json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
    for array in (profile["power_spectrum"], profile["cross_spectrum"].real, profile["cross_spectrum"].imag):
        digest.update(np.ascontiguousarray(array, dtype="<f8").tobytes())
    return "np-" + digest.hexdigest()[:24]


def validate_profile(profile, *, sample_rate=None, frame_samples=None, channel_indices=None):
    """Validate contents and stream identity; return a defensive array copy."""
    if not isinstance(profile, dict) or profile.get("schema") != SCHEMA:
        raise ValueError("unsupported localization noise profile schema")
    if (profile.get("sample_rate") != 16000 or profile.get("frame_samples") != 1024
            or profile.get("nfft") != 2048 or profile.get("window") != WINDOW
            or profile.get("preprocessing_version") != PREPROCESSING_VERSION):
        raise ValueError("noise profile preprocessing metadata does not match the supported stream")
    indices = profile.get("channel_indices")
    if (not isinstance(indices, list) or len(indices) != 3
            or any(type(index) is not int or not 0 <= index < 6 for index in indices)
            or len(set(indices)) != 3):
        raise ValueError("noise profile needs three distinct six-channel indices")
    for key, expected in (("sample_rate", sample_rate), ("frame_samples", frame_samples),
                          ("channel_indices", None if channel_indices is None else list(channel_indices))):
        if expected is not None and profile.get(key) != expected:
            raise ValueError(f"noise profile {key} does not match the capture stream")
    source_hash = profile.get("source_sha256")
    if (not isinstance(source_hash, str) or len(source_hash) != 64
            or any(char not in "0123456789abcdef" for char in source_hash)):
        raise ValueError("noise profile source hash is invalid")
    if (type(profile.get("training_frames")) is not int or profile["training_frames"] < 3
            or type(profile.get("source_sample_frames")) is not int
            or profile["source_sample_frames"] < profile["training_frames"] * 1024):
        raise ValueError("noise profile training window metadata is invalid")
    floor = profile.get("noise_floor_dbfs")
    if not isinstance(floor, (float, int)) or not np.isfinite(floor) or not -120 <= floor <= 0:
        raise ValueError("noise profile scalar noise floor is invalid")
    try:
        power = np.asarray(profile["power_spectrum"], dtype=float)
        cross = np.asarray(profile["cross_spectrum"], dtype=complex)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("noise profile spectrum arrays are invalid") from error
    if (power.shape != (1025, 3) or cross.shape != (3, 1025)
            or not np.all(np.isfinite(power)) or np.any(power < 0)
            or not np.all(np.isfinite(cross))):
        raise ValueError("noise profile spectrum shape/values are invalid")
    for pair, (first, second) in enumerate(PAIRS):
        bound = np.sqrt(power[:, first]*power[:, second])
        if np.any(np.abs(cross[pair]) > bound * (1+1e-7) + 1e-12):
            raise ValueError("noise profile cross spectrum violates covariance bounds")
    normalized = {**profile, "power_spectrum": power.copy(), "cross_spectrum": cross.copy()}
    if normalized.get("profile_id") != _identifier(normalized):
        raise ValueError("noise profile identifier/content checksum mismatch")
    return normalized


def build_profile_from_wav(path, channel_indices=(0, 2, 3), frame_samples=1024, max_frames=None):
    """Build from an explicitly labelled quiet six-channel PCM16 recording.

    No automatic test of whether a user was silent is claimed. ``max_frames``
    allows a disjoint quiet holdout in replay tests.
    """
    path = Path(path)
    if frame_samples != 1024 or len(channel_indices) != 3 or len(set(channel_indices)) != 3:
        raise ValueError("profile requires 1024-sample windows and three distinct channels")
    if any(type(index) is not int or not 0 <= index < 6 for index in channel_indices):
        raise ValueError("profile channel indices must be between zero and five")
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("noise reference WAV exceeds 32 MiB")
    source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    with wave.open(str(path), "rb") as source:
        if (source.getnchannels(), source.getframerate(), source.getsampwidth(), source.getcomptype()) != (6, 16000, 2, "NONE"):
            raise ValueError("noise reference must be six-channel 16000 Hz PCM16 WAV")
        source_samples = source.getnframes()
        raw = source.readframes(source_samples)
    if len(raw) != source_samples * 12:
        raise ValueError("noise reference PCM is truncated")
    values = np.frombuffer(raw, dtype="<i2").reshape(-1, 6)[:, list(channel_indices)].astype(float) / 32768
    count = len(values) // frame_samples
    if max_frames is not None:
        if type(max_frames) is not int or max_frames < 3:
            raise ValueError("max_frames must be an integer of at least three")
        count = min(count, max_frames)
    if count < 3:
        raise ValueError("noise reference needs at least three complete windows")
    window = np.hanning(frame_samples)
    nfft = 2048
    power_sum = np.zeros((1025, 3))
    cross_sum = np.zeros((3, 1025), complex)
    frequencies = np.fft.rfftfreq(nfft, 1/16000)
    band = (frequencies >= 250) & (frequencies <= 4000)
    levels = []
    for offset in range(0, count*frame_samples, frame_samples):
        frame = values[offset:offset+frame_samples]
        spectrum = np.fft.rfft((frame-frame.mean(axis=0))*window[:, None], n=nfft, axis=0)
        power = np.abs(spectrum)**2
        power_sum += power
        for pair, (first, second) in enumerate(PAIRS):
            cross_sum[pair] += spectrum[:, first] * np.conj(spectrum[:, second])
        band_powers = (power[band]*2).sum(axis=0) / (nfft*np.sum(window**2))
        levels.append(10*np.log10(max(float(np.median(band_powers)), 1e-12)))
    profile = {"schema": SCHEMA, "sample_rate": 16000, "frame_samples": frame_samples, "nfft": nfft,
               "channel_indices": list(channel_indices), "window": WINDOW,
               "preprocessing_version": PREPROCESSING_VERSION, "source_sha256": source_hash,
               "source_sample_frames": source_samples, "training_frames": count,
               "noise_floor_dbfs": float(np.median(levels)),
               "power_spectrum": power_sum/count, "cross_spectrum": cross_sum/count}
    profile["profile_id"] = _identifier(profile)
    return validate_profile(profile)


def save_profile(profile, path):
    profile = validate_profile(profile)
    path = Path(path)
    metadata = {key: value for key, value in profile.items() if key not in ARRAY_KEYS}
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".npz":
        with path.open("wb") as target:
            np.savez_compressed(target, metadata_json=np.array(json.dumps(metadata, sort_keys=True, allow_nan=False)),
                                power_spectrum=profile["power_spectrum"],
                                cross_real=profile["cross_spectrum"].real, cross_imag=profile["cross_spectrum"].imag)
    elif path.suffix.lower() == ".json":
        value = {**metadata, "power_spectrum": profile["power_spectrum"].tolist(),
                 "cross_real": profile["cross_spectrum"].real.tolist(), "cross_imag": profile["cross_spectrum"].imag.tolist()}
        path.write_text(json.dumps(value, sort_keys=True, allow_nan=False), encoding="utf-8")
    else:
        raise ValueError("noise profile output must be .npz or .json")


def load_profile(path):
    path = Path(path)
    if path.stat().st_size > 2*1024*1024:
        raise ValueError("noise profile exceeds 2 MiB")
    try:
        if path.suffix.lower() == ".npz":
            with np.load(path, allow_pickle=False) as data:
                metadata = json.loads(str(data["metadata_json"].item()))
                profile = {**metadata, "power_spectrum": data["power_spectrum"],
                           "cross_spectrum": data["cross_real"] + 1j*data["cross_imag"]}
        elif path.suffix.lower() == ".json":
            profile = json.loads(path.read_text(encoding="utf-8"))
            profile["cross_spectrum"] = np.asarray(profile.pop("cross_real")) + 1j*np.asarray(profile.pop("cross_imag"))
        else:
            raise ValueError("noise profile input must be .npz or .json")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"invalid noise profile file: {error}") from error
    return validate_profile(profile)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quiet_wav", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--channel-indices", default="0,2,3")
    parser.add_argument("--max-frames", type=int)
    args = parser.parse_args()
    try:
        indices = [int(item) for item in args.channel_indices.split(",")]
        profile = build_profile_from_wav(args.quiet_wav, indices, max_frames=args.max_frames)
        save_profile(profile, args.output)
    except (OSError, ValueError, wave.Error) as error:
        parser.exit(2, f"profile build failed: {error}\n")
    print(json.dumps({key: value for key, value in profile.items() if key not in ARRAY_KEYS}, indent=2))


if __name__ == "__main__":
    main()
