import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from localization.recent_observation import RecentObservation


class Clock:
    value = 10.0
    def __call__(self):
        return self.value


def observation(label='left', angle=45):
    return {'valid': True, 'calibrated': True, 'label': label, 'azimuth_deg': angle,
            'elevation_deg': None, 'quality_score': .8, 'source': 'srp_phat_empirical',
            'noise_profile_id': 'np-example', 'processing_version': 'v1',
            'frame': 'mic_array', 'analysis_window_ms': 320,
            'analysis_window': {'start_mono': 9.58, 'end_mono': 9.9,
                                'timestamp_kind': 'capture_end_estimate'},
            'calibrated_scope': 'front_calibration_height'}


class RecentObservationTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.memory = RecentObservation(clock=self.clock, wall_clock=lambda: 1000)

    def test_only_valid_fresh_measurements_are_stored_and_are_never_current(self):
        self.assertTrue(self.memory.update(observation(), 9.9))
        value = self.memory.snapshot(profile_id='np-example', processing_version='v1')
        self.assertTrue(value['available'])
        self.assertFalse(value['is_current'])
        self.assertEqual(value['observation_state'], 'recent')
        self.assertEqual(value['age_ms'], 100)
        self.assertAlmostEqual(value['observed_at'], 999.9)
        self.assertEqual(value['azimuth_deg'], 45)
        self.assertEqual(value['captured_mono'], 9.9)
        self.assertTrue(value['observation_id'].startswith('sound:'))
        self.assertEqual(value['analysis_window']['end_mono'], 9.9)

    def test_observation_id_is_stable_for_repeated_snapshots_and_changes_for_new_measurement(self):
        self.memory.update(observation(), 9.9)
        first = self.memory.snapshot()['observation_id']
        self.assertEqual(first, self.memory.snapshot()['observation_id'])
        self.clock.value = 10.1
        newer = observation()
        newer['analysis_window'] = {'start_mono': 9.78, 'end_mono': 10.1,
                                    'timestamp_kind': 'capture_end_estimate'}
        self.memory.update(newer, 10.1)
        self.assertNotEqual(first, self.memory.snapshot()['observation_id'])

    def test_quiet_frames_and_repeated_reads_never_refresh_the_expiry(self):
        self.memory.update(observation(), 10)
        for i in range(1, 4):
            self.clock.value = 10+i*.9
            self.memory.update({'valid': False, 'reason': 'silence'}, self.clock.value)
            self.assertEqual(self.memory.snapshot()['age_ms'], i*900)
        self.clock.value = 13.001
        value = self.memory.snapshot()
        self.assertFalse(value['available'])
        self.assertEqual(value['reason'], 'expired')
        self.assertIsNone(value['azimuth_deg'])
        self.assertIsNone(value['label'])

    def test_a_qualified_conflicting_candidate_revokes_previous_direction(self):
        self.memory.update(observation(), 10)
        self.clock.value = 10.064
        self.memory.update({'valid': False, 'reason': 'unstable', 'candidate_accepted': True,
                            'candidate_label': 'right'}, 10.064)
        value = self.memory.snapshot()
        self.assertFalse(value['available'])
        self.assertEqual(value['reason'], 'direction_change_pending')
        self.clock.value = 10.128
        self.assertTrue(self.memory.update(observation('right', -45), 10.128))
        self.assertEqual(self.memory.snapshot()['label'], 'right')

    def test_bad_candidates_do_not_override_measurements_or_claim_a_new_one(self):
        self.memory.update(observation(), 10)
        self.clock.value = 10.1
        self.memory.update({'valid': False, 'candidate_accepted': False, 'candidate_label': 'right'}, 10.1)
        self.assertEqual(self.memory.snapshot()['label'], 'left')
        self.assertEqual(self.memory.snapshot()['age_ms'], 100)
        self.assertFalse(self.memory.update(observation('right', -45), 9.0))
        self.assertEqual(self.memory.snapshot()['label'], 'left')

    def test_offline_uncalibrated_or_changed_processing_cannot_expose_old_angles(self):
        for kwargs, reason in [({'capture_online': False}, 'capture_unavailable'),
                               ({'calibrated': False}, 'uncalibrated'),
                               ({'profile_id': 'np-other'}, 'profile_changed'),
                               ({'processing_version': 'v2'}, 'processing_changed')]:
            self.clock.value += .1
            self.memory.update(observation(), self.clock.value)
            value = self.memory.snapshot(**kwargs)
            self.assertFalse(value['available'])
            self.assertEqual(value['reason'], reason)
            self.assertIsNone(value['azimuth_deg'])

    def test_invalidation_keeps_a_watermark_so_old_measurements_cannot_resurrect(self):
        self.memory.update(observation(), 10)
        self.clock.value = 10.1
        self.memory.update({'valid': False, 'candidate_accepted': True, 'candidate_label': 'right'}, 10.1)
        self.clock.value = 10.2
        self.assertFalse(self.memory.update(observation(), 10))
        self.assertFalse(self.memory.snapshot()['available'])
        self.assertTrue(self.memory.update(observation('right', -45), 10.164))
        self.assertEqual(self.memory.snapshot()['label'], 'right')

    def test_offline_recovery_cannot_reveal_an_old_direction_without_a_new_measurement(self):
        self.memory.update(observation(), 10)
        self.clock.value = 10.1
        self.assertFalse(self.memory.snapshot(capture_online=False)['available'])
        self.clock.value = 10.2
        self.assertFalse(self.memory.snapshot(capture_online=True)['available'])
        self.assertFalse(self.memory.update(observation(), 10))
        self.assertFalse(self.memory.snapshot()['available'])
        self.assertTrue(self.memory.update(observation(), 10.164))
        self.assertTrue(self.memory.snapshot()['available'])

    def test_invalid_timestamps_invalid_angles_and_old_measurements_are_not_stored(self):
        for captured, value in [(11, observation()), (6, observation()),
                                (10, dict(observation(), azimuth_deg=None)),
                                (10, dict(observation(), calibrated=False)),
                                (10, dict(observation(), warmup=True))]:
            self.assertFalse(self.memory.update(value, captured))
            self.assertFalse(self.memory.snapshot()['available'])

    def test_explicit_invalidation_and_disable_have_no_measurement_leak(self):
        self.memory.update(observation(), 10)
        self.memory.invalidate('stream_discontinuity')
        self.assertEqual(self.memory.snapshot()['reason'], 'stream_discontinuity')
        disabled = RecentObservation(0, clock=self.clock)
        self.assertFalse(disabled.update(observation(), 9.99))
        self.assertFalse(disabled.snapshot()['available'])
        self.assertEqual(disabled.snapshot()['reason'], 'disabled')


if __name__ == '__main__':
    unittest.main()
