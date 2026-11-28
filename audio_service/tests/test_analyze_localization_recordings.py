"""Offline WAV diagnostics: format, correlation clues, and exact frame counts."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import wave

import numpy as np


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze-localization-recordings.py"
SPEC = importlib.util.spec_from_file_location("analyze_localization_recordings", SCRIPT)
ANALYZER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ANALYZER)


def write_wav(path, pcm, rate=16000):
    with wave.open(str(path), "wb") as target:
        target.setnchannels(pcm.shape[1])
        target.setsampwidth(2)
        target.setframerate(rate)
        target.writeframes(np.asarray(pcm, dtype="<i2").tobytes())


def common_signal(count, seed=4, scale=0.08):
    rng = np.random.default_rng(seed)
    spectrum = np.fft.rfft(rng.normal(size=count))
    frequencies = np.fft.rfftfreq(count, 1/16000)
    spectrum[(frequencies < 350) | (frequencies > 3200)] = 0
    values = np.fft.irfft(spectrum, n=count)
    return np.rint(values * scale/np.sqrt(np.mean(values**2)) * 32768).astype(np.int16)


class OfflineLocalizationAnalysisTest(unittest.TestCase):
    def test_requires_six_channel_16k_pcm16(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.wav"
            good = np.zeros((2048, 6), dtype=np.int16)
            write_wav(path, good)
            np.testing.assert_array_equal(ANALYZER.read_recording(path), good)
            write_wav(path, good, rate=48000)
            with self.assertRaisesRegex(ValueError, "six-channel"):
                ANALYZER.read_recording(path)
            write_wav(path, good[:, :3])
            with self.assertRaisesRegex(ValueError, "six-channel"):
                ANALYZER.read_recording(path)
            write_wav(path, good)
            raw = path.read_bytes()
            path.write_bytes(raw[:-12])
            with self.assertRaisesRegex(ValueError, "truncated"):
                ANALYZER.read_recording(path)

    def test_exact_duplicates_delayed_inverse_polarity_and_inactive_channels(self):
        source = common_signal(8192)
        pcm = np.column_stack((source, source, np.roll(source, 1), -np.roll(source, 3),
                               np.zeros_like(source), np.zeros_like(source)))
        measurements, _ = ANALYZER.channel_measurements(pcm, 1024)
        self.assertEqual(measurements["inactive_channels"], [4, 5])
        relations = {tuple(row["channels"]): row for row in ANALYZER.pair_relations(pcm)}
        self.assertTrue(relations[(0, 1)]["exact_duplicate_clue"])
        self.assertTrue(relations[(0, 3)]["polarity_inversion_clue"])
        self.assertLess(relations[(0, 3)]["strongest_signed_correlation"], -0.99)
        self.assertEqual(relations[(0, 3)]["strongest_correlation_lag_samples"], -3)
        # Two zero reference channels are not evidence of copied microphones.
        self.assertFalse(relations[(4, 5)]["informative"])
        self.assertFalse(relations[(4, 5)]["exact_duplicate_clue"])

    def test_session_counts_tails_and_channel_hypotheses_without_mapping_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            counts = {"silence": 5*1024, "front": 7*1024+19, "left": 9*1024+7}
            for phase, count in counts.items():
                source = common_signal(count, scale=0.0002 if phase == "silence" else 0.08)
                pcm = np.column_stack((source, source, np.roll(source, 1), np.roll(source, 3),
                                       np.zeros_like(source), np.zeros_like(source)))
                write_wav(directory / f"{phase}.wav", pcm)
            before = {path.name: path.read_bytes() for path in directory.iterdir()}
            result = ANALYZER.analyze_session(directory, include_frames=True)
            self.assertTrue(result["read_only"])
            for phase, count in counts.items():
                report = result["phases"][phase]
                self.assertEqual(report["channels"]["analysis_frames"], count//1024)
                self.assertEqual(report["channels"]["ignored_tail_samples"], count % 1024)
                first = report["hypotheses"]["channels_0_2_3"]
                second = report["hypotheses"]["channels_1_2_3"]
                self.assertEqual(first["analysis_frames"], count//1024)
                self.assertEqual(len(first["frames"]), count//1024)
                self.assertEqual(first["tdoa_samples"], second["tdoa_samples"])
            json.dumps(result, allow_nan=False)
            self.assertEqual(before, {path.name: path.read_bytes() for path in directory.iterdir()})

    def test_missing_phase_and_ambiguous_duplicate_recordings_fail_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            with self.assertRaisesRegex(ValueError, "missing labelled"):
                ANALYZER.find_recordings(directory)
            pcm = np.zeros((1024, 6), dtype=np.int16)
            for phase in ("silence", "front", "left"):
                write_wav(directory / f"{phase}.wav", pcm)
            write_wav(directory / "front-another.wav", pcm)
            with self.assertRaisesRegex(ValueError, "multiple front"):
                ANALYZER.find_recordings(directory)


if __name__ == "__main__":
    unittest.main()
