"""Sequence-clock evidence for cross-modal association, without microphone IO."""
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from input.capture_timing import CaptureTimingIndex


class CaptureTimingTest(unittest.TestCase):
    def setUp(self):
        self.wall = 1010.0
        self.mono = 10.0

    def index(self, **kwargs):
        return CaptureTimingIndex(wall_clock=lambda: self.wall, mono_clock=lambda: self.mono, **kwargs)

    def add(self, index, sequence, end, discontinuity=False):
        index.add(SimpleNamespace(sequence=sequence, captured_at_ns=round(end * 1e9),
                                  duration_ms=20.0, discontinuity=discontinuity))

    def test_capture_interval_does_not_use_late_event_publication_time(self):
        index = self.index()
        self.add(index, 1, 9.9)
        self.add(index, 2, 9.92)
        self.wall += 20
        self.mono += 20
        value = index.describe(1, 2)
        self.assertTrue(value['audio_timing_available'])
        self.assertAlmostEqual(value['audio_start_captured_mono'], 9.88)
        self.assertAlmostEqual(value['audio_end_time_ms'], 1009920)
        self.assertFalse(value['audio_upstream_latency_verified'])
        self.assertIsNone(value['audio_timing_uncertainty_ms'])
        self.assertEqual(value['audio_timing_source'], 'monotonic_sample_clock_anchored_to_ros_arrival')
        self.assertIn('sample count', value['audio_timing_note'])

    def test_upstream_bound_requires_provenance_and_includes_rechunk_uncertainty(self):
        for evidence, expected in ((None, None), ('calibration-01', 100.0)):
            index = self.index(upstream_latency_bound_ms=80, timing_evidence_id=evidence)
            self.add(index, 1, 9.9)
            value = index.describe(1, 1)
            self.assertEqual(value['audio_timing_uncertainty_ms'], expected)
            self.assertEqual(value['audio_upstream_latency_verified'], evidence is not None)

    def test_missing_frames_do_not_implicitly_interpolate(self):
        index = self.index()
        self.add(index, 1, 9.9)
        self.add(index, 3, 9.94)
        self.assertFalse(index.describe(1, 3)['audio_timing_available'])
        self.assertFalse(index.describe(3, 3)['audio_timing_available'])

    def test_source_discontinuity_and_clock_jump_invalidate_binding(self):
        index = self.index()
        self.add(index, 1, 9.9)
        self.wall += 1
        self.add(index, 2, 9.92)
        self.assertTrue(index.describe(1, 2)['audio_discontinuity'])
        self.add(index, 3, 9.94, discontinuity=True)
        self.assertFalse(index.describe(3, 3)['audio_timing_available'])

    def test_reused_sequence_cannot_resurrect_old_capture_metadata(self):
        index = self.index()
        self.add(index, 1, 9.9)
        self.add(index, 2, 9.92)
        before = index.instance_id
        self.add(index, 1, 10.0)
        self.assertNotEqual(index.instance_id, before)
        self.assertFalse(index.describe(1, 2)['audio_timing_available'])

    def test_expired_metadata_and_malformed_ranges_are_unavailable(self):
        index = self.index(capacity=2)
        for sequence in range(1, 4):
            self.add(index, sequence, 9.8 + sequence * .02)
        self.assertFalse(index.describe(1, 2)['audio_timing_available'])
        for start, end in ((None, 3), (True, 3), (3, 2), (1, 10000)):
            self.assertFalse(index.describe(start, end)['audio_timing_available'])
        self.assertTrue(index.describe(2, 3)['audio_timing_available'])


if __name__ == '__main__':
    unittest.main()
