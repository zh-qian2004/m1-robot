import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import wave


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "generate-external-timing-signal.py"
SPEC = importlib.util.spec_from_file_location("generate_external_timing_signal", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class GenerateExternalTimingSignalTest(unittest.TestCase):
    def test_signal_is_deterministic_bounded_pcm_with_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.wav"
            second = Path(directory) / "second.wav"
            first_manifest, first_value = MODULE.generate(first)
            _, second_value = MODULE.generate(second)
            self.assertEqual(first_value["sha256"], second_value["sha256"])
            self.assertEqual(first_value["signal_id"], second_value["signal_id"])
            self.assertEqual(json.loads(first_manifest.read_text(encoding="utf-8")), first_value)
            with wave.open(str(first), "rb") as source:
                self.assertEqual(source.getframerate(), 16000)
                self.assertEqual(source.getnchannels(), 1)
                self.assertEqual(source.getsampwidth(), 2)
                self.assertEqual(source.getnframes(), 160000)

    def test_output_requires_wav_suffix(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "wav"):
                MODULE.generate(Path(directory) / "signal.bin")


if __name__ == "__main__":
    unittest.main()
