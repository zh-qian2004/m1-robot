"""Synthetic coverage for broadband steering-dataset analysis."""
import importlib.util
import json
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze-localization-steering.py"
SPEC = importlib.util.spec_from_file_location("steering_analysis", SCRIPT)
ANALYZER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ANALYZER)


def write_wav(path, selected):
    raw = np.zeros((len(selected), 6), dtype="<i2")
    raw[:, [0, 2, 3]] = np.rint(np.clip(selected, -1, 1) * 32767).astype("<i2")
    raw[:, 1] = raw[:, 0]
    with wave.open(str(path), "wb") as output:
        output.setnchannels(6)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(raw.tobytes())


class SteeringAnalysisTest(unittest.TestCase):
    def test_synchronized_broadband_source_produces_pairwise_frequency_support(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            rng = np.random.default_rng(42)
            count = 48000
            quiet = rng.normal(0, 0.0005, (count, 3))
            write_wav(root / "silence.wav", quiet)
            spectrum = np.fft.rfft(rng.normal(size=count))
            frequencies = np.fft.rfftfreq(count, 1 / 16000)
            spectrum[(frequencies < 400) | (frequencies > 3800)] = 0
            source = np.fft.irfft(spectrum, n=count)
            source *= 0.08 / np.sqrt(np.mean(source ** 2))
            selected = np.column_stack((np.roll(source, 2), source, np.roll(source, -1)))
            selected += rng.normal(0, 0.0005, selected.shape)
            write_wav(root / "geometry_p000.wav", selected)
            dataset = {
                "schema": "m1-localization-steering-dataset/v1",
                "channel_indices": [0, 2, 3],
                "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
                "silence_wav": "silence.wav",
                "recordings": [{"label": "geometry_p000", "azimuth_deg": 0,
                                "wav_path": "geometry_p000.wav"}],
            }
            (root / "steering-dataset.json").write_text(json.dumps(dataset), encoding="utf-8")

            result = ANALYZER.analyze_session(root)

            self.assertEqual(result["channel_mapping"], dataset["channel_mapping"])
            self.assertEqual(result["directions"][0]["usable_pair_count"], 3)
            for pair in result["directions"][0]["pairs"].values():
                self.assertTrue(pair["usable_at_direction"])
                self.assertTrue(any(band["usable"] for band in pair["bands"].values()))
            self.assertFalse(result["ready_for_model_development"])

    def test_wrong_mapping_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / "steering-dataset.json").write_text(json.dumps({
                "schema": "m1-localization-steering-dataset/v1",
                "channel_indices": [0, 2, 3],
                "channel_mapping": ["rear", "right_shoulder", "left_shoulder"],
                "recordings": [{}], "silence_wav": "silence.wav",
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "channel mapping"):
                ANALYZER.analyze_session(root)


if __name__ == "__main__":
    unittest.main()
