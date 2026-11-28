"""Read-only Welch/phase diagnostics; needs only NumPy and six-channel WAVs."""
import argparse
import json
import wave
from pathlib import Path

import numpy as np

RATE = 16000
NFFT = 2048
HOP = 512
BANDS = [(250, 1000), (1000, 2000), (2000, 4000)]
PAIRS = [(0, 2), (0, 3), (2, 3)]


def read_wav(path):
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (RATE, 6, 2, "NONE"):
            raise ValueError("expected six-channel 16 kHz PCM16 WAV")
        return np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").reshape(-1, 6).astype(float) / 32768


def welch(samples):
    window = np.hanning(NFFT)
    frames = np.stack([samples[start:start + NFFT] for start in range(0, len(samples) - NFFT + 1, HOP)])
    frames -= frames.mean(axis=1, keepdims=True)
    transforms = np.fft.rfft(frames * window[None, :, None], axis=1)
    scale = 1 / (RATE * np.sum(window ** 2))
    spectra = np.mean(np.abs(transforms) ** 2, axis=0) * scale
    spectra[1:-1] *= 2
    crosses = {}
    for first, second in PAIRS:
        cross = np.mean(transforms[:, :, first] * transforms[:, :, second].conj(), axis=0) * scale
        cross[1:-1] *= 2
        crosses[(first, second)] = cross
    return spectra, crosses, len(frames)


def db(value):
    return 10 * np.log10(np.maximum(value, 1e-30))


def phase_fit(frequencies, cross, coherence):
    if len(frequencies) < 12 or np.ptp(frequencies) < 120:
        return {"status": "insufficient_coherent_frequency_coverage", "qualified_bins": len(frequencies)}
    delays = np.arange(-64, 64 + 1 / 64, 1 / 64)
    unit = cross / np.maximum(np.abs(cross), 1e-30)
    weights = coherence / coherence.sum()
    # Cross phase is -2*pi*f*(arrival_first-arrival_second). Fit in
    # the complex plane, so low-coherence gaps cannot invent unwrap turns.
    compensation = np.exp(2j * np.pi * frequencies[:, None] * delays[None, :] / RATE)
    sums = np.sum(weights[:, None] * unit[:, None] * compensation, axis=0)
    best = int(np.argmax(np.abs(sums)))
    delay = float(delays[best])
    intercept = float(np.angle(sums[best]))
    residual = np.angle(unit * compensation[:, best] * np.exp(-1j * intercept))
    rms_deg = float(np.degrees(np.sqrt(np.sum(weights * residual ** 2))))
    return {"status": "fit", "qualified_bins": len(frequencies),
            "frequency_span_hz": float(np.ptp(frequencies)),
            "delay_samples": delay, "delay_us": delay / RATE * 1e6,
            "phase_intercept_deg": float(np.degrees(intercept)),
            "phase_residual_rms_deg": rms_deg,
            "phase_residual_p90_abs_deg": float(np.percentile(np.abs(np.degrees(residual)), 90)),
            "circular_resultant": float(abs(sums[best])), "at_search_boundary": best in (0, len(delays)-1),
            "coherence_median_of_fit_bins": float(np.median(coherence))}


def analyze(root):
    hz = np.fft.rfftfreq(NFFT, 1 / RATE)
    quiet, quiet_cross, quiet_frames = welch(read_wav(root / "silence.wav"))
    result = {"session": str(root.resolve()), "method": {"nfft": NFFT, "hop": HOP,
              "window": "Hann", "sample_rate": RATE, "quiet_welch_frames": quiet_frames,
              "phase_bin_gate": "MSC >= 0.5 and both channels speech/quiet PSD >= 6 dB",
              "phase_fit": "weighted circular phase fit with free constant phase; delay +/-64 samples at 1/64 sample",
              "positive_delay": "first channel arrives later than second channel",
              "caution": "Welch coherence averages nonstationary speech; low MSC does not prove a damaged microphone or a distinct processing path"}, "phases": {}}
    for phase in ("front", "left"):
        spectra, crosses, frames = welch(read_wav(root / (phase + ".wav")))
        phase_result = {"welch_frames": frames, "bands": {}}
        for low, high in BANDS:
            band = (hz >= low) & (hz < high)
            channel_increase = db(spectra[band].sum(axis=0) / quiet[band].sum(axis=0))
            band_result = {"bins": int(band.sum()), "channel_power_over_quiet_db": channel_increase.tolist(), "pairs": {}}
            for first, second in PAIRS:
                cross = crosses[(first, second)]
                coherence = np.clip(abs(cross) ** 2 / np.maximum(spectra[:, first] * spectra[:, second], 1e-30), 0, 1)
                quiet_coherence = np.clip(abs(quiet_cross[(first, second)]) ** 2 / np.maximum(quiet[:, first] * quiet[:, second], 1e-30), 0, 1)
                bin_gain = db(spectra / quiet)
                selected = band & (coherence >= .5) & (bin_gain[:, first] >= 6) & (bin_gain[:, second] >= 6)
                reliable = phase_fit(hz[selected], cross[selected], coherence[selected])
                band_result["pairs"][f"{first}-{second}"] = {
                    "msc_p10_p50_p90": np.percentile(coherence[band], [10, 50, 90]).tolist(),
                    "quiet_msc_median": float(np.median(quiet_coherence[band])),
                    "msc_ge_0_5_bins": int(np.count_nonzero(band & (coherence >= .5))),
                    "msc_ge_0_8_bins": int(np.count_nonzero(band & (coherence >= .8))),
                    "qualified_bins": int(selected.sum()),
                    "gain_first_over_second_db": (float(np.median(10*np.log10(spectra[selected, first] / spectra[selected, second])))
                                                   if selected.any() else None),
                    "phase_fit": reliable,
                    "phase_fit_msc_ge_0_8": phase_fit(hz[selected & (coherence >= .8)],
                        cross[selected & (coherence >= .8)], coherence[selected & (coherence >= .8)])}
            phase_result["bands"][f"{low}-{high}"] = band_result
        result["phases"][phase] = phase_result
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("session", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = analyze(args.session)
    encoded = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded + "\n", encoding="utf-8")
        print(str(args.output.resolve()))
    else:
        print(encoded)
