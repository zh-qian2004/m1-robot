"""API orchestration tests; ASGI lifespan and all real transports remain stopped."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
try:
    import main
    AVAILABLE, REASON = True, ''
except ImportError as error:
    AVAILABLE, REASON = False, str(error)


@unittest.skipUnless(AVAILABLE, REASON)
class ApproachApiTest(unittest.TestCase):
    def setUp(self):
        self.approach = mock.Mock()
        self.approach.snapshot.return_value = {'state': 'idle', 'active': False}
        self.approach.cancel.return_value = {'state': 'cancelled', 'active': False,
                                            'physical_stop_confirmed': True, 'native_stop_confirmed': True}
        self.ros = mock.Mock()
        self.ros.sensor_snapshot.return_value = {'business': {'is_on_car': 0, 'is_on_charger': 1, 'is_charging': 1}}
        self.native = mock.Mock()
        self.native.snapshot.return_value = {'owns_session': False, 'pending_start': False,
                                             'acceptance_outstanding': False, 'cleanup_pending': False}
        self.native.prepare_perception.return_value = {'preparation_id': 'prep-1', 'perception_prepared': True}
        self.native.stop_preparation.return_value = {'perception_prepared': False}
        self.motion = mock.Mock(commands={})
        self.motion.status.return_value = {'command': None, 'emergency': {'active': False}}
        self.motion.stop.return_value = {'accepted': True, 'completion_confirmed': False}
        self.motion.emergency_stop.return_value = {'accepted': True, 'completion_confirmed': False}
        self.head = mock.Mock()
        self.head.search_once.return_value = {
            'completed': True, 'person_observed': True, 'feedback': 5,
            'stop_confirmed': True,
            'started_mono': 10.0, 'completed_mono': 11.0,
            'head_after': {'yaw': 25.0, 'pitch': 0.0},
        }
        self.perception = mock.Mock()
        self.perception.resolve_call.return_value = {
            'schema': 'm1-call-event/v1', 'call_event_id': 'call-test',
            'status': 'needs_target', 'movement_requested': False, 'movement_started': False,
            'reason': 'target_unavailable', 'blocking_reasons': ['target_unavailable'],
            'association': {'available': False, 'reason': 'target_unavailable'},
        }
        self.perception.resolve_sound_direction.return_value = {
            'schema': 'm1-call-direction/v1', 'call_event_id': 'call-test',
            'available': True, 'azimuth_deg': 35.0, 'sector': 'left',
            'movement_requested': False, 'movement_started': False,
            'head_command_requested': False,
        }
        self.perception.prelock_call.return_value = {
            'schema': 'm1-caller-prelock/v1', 'call_event_id': 'call-test',
            'status': 'locked', 'target_lock_verified': True,
            'native_target_lock_verified': False, 'motion_ready': False,
            'movement_requested': False, 'movement_started': False,
        }
        self.perception.profile = {}
        for key, value in {'APPROACH': self.approach, 'APPROACH_ROS': self.ros, 'APPROACH_SESSION': self.native,
                           'APPROACH_PERCEPTION': self.perception,
                           'MOTION': self.motion, 'HEAD_TRACKING': self.head}.items():
            patch = mock.patch.object(main, key, value)
            patch.start(); self.addCleanup(patch.stop)
        self.addCleanup(setattr, main, 'BASE_CONTROL_EPOCH', main.BASE_CONTROL_EPOCH)
        self.addCleanup(setattr, main, 'BASE_STOP_INFLIGHT', main.BASE_STOP_INFLIGHT)
        main.BASE_STOP_INFLIGHT = 0
        self.request = SimpleNamespace(headers={}, client=SimpleNamespace(host='test-operator'))
        self.payload = main.ApproachRequest(utterance={'turn_id': 'turn-1'}, client_request_id='req-1')

    def test_unready_start_returns_structured_not_executed_result(self):
        self.approach.start.return_value = {'accepted': False, 'started': False, 'state': 'blocked', 'reason': 'not_on_vehicle'}
        response = asyncio.run(main.approach_start(self.payload, self.request))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(json.loads(response.body)['error']['code'], 'not_on_vehicle')
        self.head.yield_head.assert_not_called()

    def test_fixed_goal_without_navigation_returns_before_head_search(self):
        self.payload.fixed_goal = True
        self.ros.status.return_value = {'ready': False, 'blocking_reasons': ['map_pose_unavailable']}

        response = asyncio.run(main.approach_start(self.payload, self.request))

        self.assertEqual(response.status_code, 409)
        body = json.loads(response.body)
        self.assertEqual(body['reason'], 'fixed_goal_navigation_unavailable')
        self.assertEqual(body['blocking_reasons'], ['map_pose_unavailable'])
        self.head.search_once.assert_not_called()
        self.approach.start.assert_not_called()

    def test_distance_range_matches_native_stop_hold_capability(self):
        self.assertIsNone(self.payload.stop_distance_m)
        for distance in (.29, 2.1):
            with self.subTest(distance=distance), self.assertRaises(ValueError):
                main.ApproachRequest(utterance={'turn_id': 'turn-1'}, stop_distance_m=distance)
        for distance in (.3, .8, 1., 1.2, 2.):
            self.assertEqual(main.ApproachRequest(utterance={'turn_id': 'turn-1'},
                stop_distance_m=distance).stop_distance_m, distance)
        self.approach.start.assert_not_called()

    def test_target_context_is_passed_without_substituting_latest_person(self):
        self.approach.start.return_value = {'accepted': True, 'state': 'acquiring', 'completion_confirmed': False}
        response = asyncio.run(main.approach_start(self.payload, self.request))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.approach.start.call_args.args[0], {'turn_id': 'turn-1'})
        self.assertIsNone(self.approach.start.call_args.args[1])

    def test_ready_start_runs_bounded_vendor_head_search_before_fullplan(self):
        self.ros.sensor_snapshot.return_value = {
            'business': {'is_on_car': 1, 'is_on_charger': 0, 'is_charging': 0}}
        self.approach.start.return_value = {
            'accepted': True, 'state': 'acquiring', 'completion_confirmed': False}

        response = asyncio.run(main.approach_start(self.payload, self.request))

        self.assertEqual(response.status_code, 202)
        self.head.search_once.assert_called_once_with(timeout=18, vendor_timeout=6, cancelled=mock.ANY)
        self.approach.start.assert_called_once()
        self.assertEqual(
            self.approach.start.call_args.kwargs['vendor_head_search'],
            self.head.search_once.return_value)

    def test_current_view_goes_straight_to_fullplan_acquisition(self):
        self.ros.sensor_snapshot.return_value = {
            'business': {'is_on_car': 1, 'is_on_charger': 0, 'is_charging': 0}}
        self.approach.start.return_value = {'accepted': True, 'state': 'acquiring'}
        self.payload.utterance['selection_mode'] = 'current_view'

        response = asyncio.run(main.approach_start(self.payload, self.request))

        self.assertEqual(response.status_code, 202)
        self.head.search_once.assert_not_called()
        self.approach.start.assert_called_once()
        self.assertIsNone(self.approach.start.call_args.kwargs['vendor_head_search'])

    def test_stop_epoch_changed_during_head_search_prevents_fullplan_start(self):
        self.ros.sensor_snapshot.return_value = {
            'business': {'is_on_car': 1, 'is_on_charger': 0, 'is_charging': 0}}
        self.head.search_once.side_effect = lambda **_kwargs: setattr(
            main, 'BASE_CONTROL_EPOCH', main.BASE_CONTROL_EPOCH + 1)

        response = asyncio.run(main.approach_start(self.payload, self.request))

        self.assertEqual(response.status_code, 409)
        body = json.loads(response.body)
        self.assertEqual(body['error']['code'], 'cancelled_before_start')
        self.approach.start.assert_not_called()

    def test_call_bound_route_audit_resolves_exact_utterance_without_motion(self):
        payload = main.ApproachRouteAuditRequest(utterance={'turn_id': 'turn-1'})
        value = asyncio.run(main.approach_route_audit_for_call(payload))
        self.assertEqual(value['call_event_id'], 'call-test')
        self.assertEqual(value['call_resolution']['status'], 'needs_target')
        self.assertFalse(value['dry_run_ready'])
        self.assertFalse(value['movement_requested'])
        self.assertFalse(value['movement_started'])
        self.assertFalse(value['movement_authorized'])
        self.perception.resolve_call.assert_called_once_with({'turn_id': 'turn-1'})
        self.motion.command.assert_not_called()
        self.approach.start.assert_not_called()

    def test_call_bound_route_audit_rejects_while_approach_active(self):
        self.approach.snapshot.return_value = {'state': 'approaching', 'active': True}
        payload = main.ApproachRouteAuditRequest(utterance={'turn_id': 'turn-1'})
        response = asyncio.run(main.approach_route_audit_for_call(payload))
        self.assertEqual(response.status_code, 409)
        body = json.loads(response.body)
        self.assertEqual(body['blocking_reasons'], ['approach_busy'])
        self.perception.resolve_call.assert_not_called()

    def test_pending_old_acceptance_blocks_manual_motion(self):
        self.native.snapshot.return_value['acceptance_outstanding'] = True
        with self.assertRaises(main.MotionControlError):
            main._manual_motion(main.MotionCommandRequest(command_id='move_forward'), 'test')
        self.motion.command.assert_not_called()

    def test_external_session_outliving_its_action_blocks_manual_motion(self):
        self.ros.sensor_snapshot.return_value['business']['in_audio_track'] = 1
        with self.assertRaises(main.MotionControlError):
            main._manual_motion(main.MotionCommandRequest(command_id='move_forward'), 'test')
        self.motion.command.assert_not_called()

    def test_physical_stop_without_native_release_blocks_override(self):
        self.approach.snapshot.return_value = {'state': 'approaching', 'active': True}
        self.approach.cancel.return_value['native_stop_confirmed'] = False
        with self.assertRaises(main.MotionControlError):
            main._manual_motion(main.MotionCommandRequest(command_id='move_forward'), 'test')
        self.motion.command.assert_not_called()

    def test_stop_invalidates_queued_start_and_blocks_new_start_while_io_is_pending(self):
        entered, release = threading.Event(), threading.Event()
        def stopping(*_args):
            entered.set()
            if not release.wait(2): raise AssertionError('test did not release stop')
            return {'accepted': True}
        self.motion.stop.side_effect = stopping
        original_epoch = main._base_epoch()
        async def scenario():
            task = asyncio.create_task(main.motion_stop(self.request, main.MotionSimpleRequest()))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                with self.assertRaises(main.ApproachError):
                    main._start_approach(self.payload, 'test', main._base_epoch())
                self.approach.start.assert_not_called()
            finally:
                release.set()
                await task
        asyncio.run(scenario())
        self.assertEqual(main.BASE_STOP_INFLIGHT, 0)
        with self.assertRaises(main.ApproachError): main._start_approach(self.payload, 'test', original_epoch)

    def test_stop_arriving_during_head_yield_cancels_start_before_full(self):
        self.ros.sensor_snapshot.return_value = {'business': {'is_on_car': 1, 'is_on_charger': 0, 'is_charging': 0}}
        def newer_stop(_seconds): main.BASE_CONTROL_EPOCH += 1
        self.head.yield_head.side_effect = newer_stop
        with self.assertRaises(main.ApproachError): main._start_approach(self.payload, 'test', main._base_epoch())
        self.approach.start.assert_not_called()

    def test_stop_routes_cancel_full_and_send_motion_stop(self):
        for emergency in (False, True):
            asyncio.run(main._base_stop(self.request, main.MotionSimpleRequest(reason='user stop'), emergency))
        self.assertEqual(self.approach.cancel.call_count, 2)
        self.motion.stop.assert_called_once()
        self.motion.emergency_stop.assert_called_once()

    def test_sensor_stop_query_only_observes_feedback(self):
        self.ros.fresh_stopped.return_value = {'confirmed': False, 'reason': 'feedback_unavailable'}
        result = asyncio.run(main.approach_sensors(10, 12.5))
        self.assertFalse(result['fresh_stop']['confirmed'])
        self.ros.sensor_snapshot.assert_called_once_with(include_histories=False)
        self.ros.collect_camera_source_header.assert_not_called()
        self.ros.fresh_stopped.assert_called_once_with(10, since_mono=12.5)
        self.motion.stop.assert_not_called()

    def test_sensor_histories_require_explicit_opt_in(self):
        asyncio.run(main.approach_sensors(include_histories=True))
        self.ros.sensor_snapshot.assert_called_once_with(include_histories=True)
        self.ros.collect_camera_source_header.assert_not_called()

    def test_camera_header_diagnostic_requires_explicit_opt_in(self):
        self.ros.collect_camera_source_header.return_value = False
        result = asyncio.run(main.approach_sensors(include_camera_headers=True))
        self.ros.collect_camera_source_header.assert_called_once_with()
        self.ros.sensor_snapshot.assert_called_once_with(include_histories=False)
        self.assertIs(result['camera_source_header_fresh'], False)

    def test_resolve_call_is_read_only_and_bypasses_motion_preflight(self):
        payload = main.ApproachResolveRequest(utterance={'session_id': 'session-a', 'turn_id': 'turn-a'})
        result = asyncio.run(main.approach_resolve(payload))
        self.assertEqual(result['call_event_id'], 'call-test')
        self.perception.resolve_call.assert_called_once_with(payload.utterance)
        self.approach.start.assert_not_called()
        self.ros.sensor_snapshot.assert_not_called()
        self.head.yield_head.assert_not_called()
        self.motion.command.assert_not_called()

    def test_resolve_call_refuses_while_approach_is_active(self):
        self.approach.snapshot.return_value = {'state': 'approaching', 'active': True}
        payload = main.ApproachResolveRequest(utterance={'session_id': 'session-a', 'turn_id': 'turn-a'})
        response = asyncio.run(main.approach_resolve(payload))
        self.assertEqual(response.status_code, 409)
        body = json.loads(response.body)
        self.assertEqual(body['reason'], 'approach_busy')
        self.assertFalse(body['movement_started'])
        self.perception.resolve_call.assert_not_called()

    def test_direction_resolution_is_read_only(self):
        payload = main.ApproachResolveRequest(utterance={'session_id': 'session-a', 'turn_id': 'turn-a'})
        result = asyncio.run(main.approach_direction(payload))
        self.assertTrue(result['available'])
        self.assertEqual(result['azimuth_deg'], 35.0)
        self.perception.resolve_sound_direction.assert_called_once_with(payload.utterance)
        self.approach.start.assert_not_called()
        self.head.yield_head.assert_not_called()
        self.motion.command.assert_not_called()

    def test_prelock_only_prepares_vendor_target_and_never_starts_full_or_base(self):
        payload = main.ApproachResolveRequest(utterance={'session_id': 'session-a', 'turn_id': 'turn-a'})
        with mock.patch.object(main.asyncio, 'sleep', new=mock.AsyncMock()):
            result = asyncio.run(main.approach_prelock(payload))
        self.assertEqual(result['status'], 'locked')
        self.assertFalse(result['motion_ready'])
        self.head.search_once.assert_called_once_with(timeout=18, vendor_timeout=6, cancelled=mock.ANY)
        self.assertTrue(result['vendor_head_search']['person_observed'])
        self.native.prepare_perception.assert_called_once_with(timeout=2)
        self.native.stop_preparation.assert_called_once_with(preparation_id='prep-1', timeout=2)
        self.perception.prelock_call.assert_called_once_with(
            payload.utterance, vendor_head_search=self.head.search_once.return_value)
        self.approach.start.assert_not_called()
        self.motion.command.assert_not_called()

    def test_prelock_head_search_failure_is_fail_closed_and_does_not_warm_perception(self):
        self.head.search_once.side_effect = RuntimeError('head action unavailable')
        payload = main.ApproachResolveRequest(utterance={'session_id': 'session-a', 'turn_id': 'turn-a'})

        response = asyncio.run(main.approach_prelock(payload))

        self.assertEqual(response.status_code, 409)
        body = json.loads(response.body)
        self.assertEqual(body['reason'], 'vendor_head_search_failed')
        self.assertFalse(body['movement_started'])
        self.native.prepare_perception.assert_not_called()
        self.perception.prelock_call.assert_not_called()

    def test_calibration_sample_collects_camera_headers(self):
        self.ros.collect_camera_source_header.return_value = True
        self.ros.sensor_snapshot.return_value = {'camera_source_header': {'sequence': 5}}
        with mock.patch.object(main, 'VISION') as vision, mock.patch.object(main, 'SOUND_LOCALIZATION'), \
             mock.patch.object(main, '_speech_capture_timing', return_value={}):
            vision.latest_tracks.return_value = (200, {'result': {}})
            vision._call.return_value = (200, {})
            result = asyncio.run(main.approach_calibration_sample())

        self.ros.collect_camera_source_header.assert_called_once_with()
        self.ros.sensor_snapshot.assert_called_once_with(include_transforms=False, include_histories=False)
        self.assertIs(result['camera_source_header_fresh'], True)
        self.assertEqual(result['sensors']['camera_source_header']['sequence'], 5)

    def test_calibration_sample_compaction_removes_histories_but_keeps_current_evidence(self):
        sensors = {
            'scan': {'ranges': [1.0, 2.0], 'sequence': 4},
            'camera': {'width': 640},
            'vehicle_history': [{'sequence': index} for index in range(100)],
            'camera_source_headers': [{'sequence': index} for index in range(100)],
        }
        sound = {
            'valid': True, 'azimuth_deg': 45.0,
            'analysis_window': {'start_mono': 1.0, 'end_mono': 1.3},
            'pairs_tdoa_samples': [1.0, 2.0, 1.0],
            'recent_observation': {'available': True, 'azimuth_deg': 45.0, 'observed_at': 10.0},
            'calibration': {'active_model': {'templates': list(range(1000))}},
            'last_valid': {'large': list(range(1000))},
            'metrics': {'processed_chunks': 100000},
        }

        compact_sensors = main._compact_approach_calibration_sensors(sensors)
        compact_sound = main._compact_approach_calibration_sound(sound)

        self.assertEqual(compact_sensors['scan']['ranges'], [1.0, 2.0])
        self.assertNotIn('vehicle_history', compact_sensors)
        self.assertNotIn('camera_source_headers', compact_sensors)
        self.assertEqual(compact_sound['analysis_window']['end_mono'], 1.3)
        self.assertEqual(compact_sound['pairs_tdoa_samples'], [1.0, 2.0, 1.0])
        self.assertEqual(compact_sound['recent_observation']['azimuth_deg'], 45.0)
        self.assertNotIn('calibration', compact_sound)
        self.assertNotIn('last_valid', compact_sound)
        self.assertNotIn('metrics', compact_sound)


if __name__ == '__main__': unittest.main()
