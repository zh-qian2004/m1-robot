"""Real callback histories preserve evidence skipped by a slower HTTP poll."""
import copy
import unittest

import test_approach_perception as helpers


class SensorHistoryTest(unittest.TestCase):
    def test_slow_poll_keeps_original_scan_and_head_evidence(self):
        provider, source, clock = helpers.ApproachPerceptionTest().build()
        heads, scans = [], []
        for index in range(16):
            source.set_frame(8.5+index/10)
            heads.append(copy.deepcopy(source.sensors["head"]))
            scans.append(copy.deepcopy(source.sensors["scan"]))
            if index in (0, 5, 10, 15):
                source.sensors.update(head_history=heads[-16:], scan_history=scans[-8:])
                provider.poll_once()
        records = provider._records()
        # Capture near 9.90 is present only in the callback history of a later
        # poll. Pair it at its original time, not at poll completion 10.0.
        records[-1]["vision"]["result"]["received_monotonic"] = 9.71
        _, scan, _, _ = provider._inputs(records[-1], records, development=False)
        self.assertAlmostEqual(scan["received_mono"], 9.9)
        self.assertLess(scan["stamp_mono"], records[-1]["collected_mono"])

        # A 500 ms poll interval cannot itself prove continuous head pose;
        # the real 100 ms callbacks can, without changing the 200 ms gate.
        seen = {}
        original = provider.fusion.resolve
        def capture(*args, **kwargs):
            seen["transforms"] = copy.deepcopy(args[3])
            return original(*args, **kwargs)
        provider.fusion.resolve = capture
        provider._resolve_record(records[-1], records, now=10.)
        transforms = seen["transforms"]
        evidence = provider.fusion._head_pose(transforms, 9.4, 9.82, 10.)
        self.assertGreater(evidence["samples"], 4)
        transforms["head_pose_samples"] = [r["sensors"]["head"] for r in records]
        with self.assertRaisesRegex(ValueError, "head_pose_feedback_gap"):
            provider.fusion._head_pose(transforms, 9.4, 9.82, 10.)

    def test_poll_period_counts_work_and_static_profiles_skip_tf(self):
        provider, source, clock = helpers.ApproachPerceptionTest().build()
        source.set_frame(10.)
        provider.profile["transforms"]["use_runtime_tf"] = True
        provider.poll_once()
        self.assertTrue(source.sensor_snapshot_options["include_transforms"])
        class Once:
            stopped = False
            delay = None
            def is_set(self): return self.stopped
            def wait(self, delay): self.delay, self.stopped = delay, True
        stop = provider.stop_event = Once()
        provider.poll_once = lambda: setattr(clock, "value", clock.value+.075)
        provider._loop()
        self.assertAlmostEqual(stop.delay, .025)


if __name__ == "__main__":
    unittest.main()
