"""Unit checks for empirical cross-spectrum steering fingerprints."""
import importlib.util
from pathlib import Path
import unittest

import numpy as np


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze-localization-steering-fingerprint.py"
SPEC = importlib.util.spec_from_file_location("steering_fingerprint", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def pair(phase, reliability=1.0, ratio=0.0):
    values = np.asarray(phase, dtype=float)
    return {"unit": np.exp(1j * values),
            "reliability": np.full(len(values), reliability),
            "ratio_db": np.full(len(values), ratio)}


class SteeringFingerprintTest(unittest.TestCase):
    def test_identical_phase_and_level_fingerprint_scores_highest(self):
        observed = [pair([0.1, 0.3, -0.2]) for _ in range(3)]
        same, _ = MODULE.compare(observed, observed)
        different, _ = MODULE.compare(observed, [pair([2.1, 2.3, 1.8], ratio=8) for _ in range(3)])
        self.assertAlmostEqual(same, 1.0)
        self.assertGreater(same, different + 0.5)

    def test_no_supported_frequency_cannot_win_and_angles_wrap(self):
        unsupported = [pair([0.0, 0.0], reliability=0.0) for _ in range(3)]
        score, details = MODULE.compare(unsupported, unsupported)
        self.assertEqual(score, float("-inf"))
        self.assertTrue(all(value["score"] is None for value in details.values()))
        self.assertEqual(MODULE.circular_error(-180, 150), 30)
        self.assertEqual(MODULE.circular_error(-170, 170), 20)


if __name__ == "__main__":
    unittest.main()
