"""Full-plan ownership, late responses and semantic feedback, without ROS."""
import sys
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from interaction_ros import VendorInteractionSessionTransport


def completed(value):
    future = Future()
    future.set_result(value)
    return future


def result(status=4, value=1):
    return NS(status=status, result=NS(result=value, message="test"))


class Handle:
    def __init__(self, accepted=True, terminal=None, cancel_completes=True):
        self.accepted = accepted
        self.goal_id = NS(uuid=list(range(16)))
        self.terminal = Future() if terminal is None else completed(terminal)
        self.cancel_completes = cancel_completes
        self.cancel_calls = 0

    def get_result_async(self):
        return self.terminal

    def cancel_goal_async(self):
        self.cancel_calls += 1
        if self.cancel_completes and not self.terminal.done():
            self.terminal.set_result(result(status=5))
        return completed(NS(goals_canceling=[self.goal_id]))


class Action:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def wait_for_server(self, **kwargs):
        return True

    def send_goal_async(self, goal, **kwargs):
        self.calls.append((goal.command, goal.task, kwargs))
        response = self.responses.pop(0)
        return response if isinstance(response, Future) else completed(response)


class Preparation:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def wait_for_service(self, **kwargs):
        return True

    def call_async(self, request):
        self.calls.append(request.data)
        response = self.responses.pop(0)
        return response if isinstance(response, Future) else completed(response)


class PlanningPreparation:
    def __init__(self, owner, *, publish_cloud=True, responses=()):
        self.owner = owner
        self.publish_cloud = publish_cloud
        self.responses = list(responses)
        self.calls = []

    def wait_for_service(self, **kwargs):
        return True

    def call_async(self, request):
        self.calls.append(request.type)
        if request.type == self.owner.PLANNING_TASK_FOLLOW and self.publish_cloud:
            self.owner._on_planning_cloud(None)
        response = (self.responses.pop(0) if self.responses else
                    NS(result=101, message="Accept succeeded."))
        return response if isinstance(response, Future) else completed(response)


class ReorderedDoneFuture:
    """Model rclpy waking a later waiter callback before the state callback."""
    def __init__(self, value):
        self.value = value
        self.callbacks = []

    def add_done_callback(self, callback):
        self.callbacks.append(callback)
        if len(self.callbacks) > 1:
            callback(self)

    def result(self):
        return self.value


def transport(*responses):
    value = VendorInteractionSessionTransport()
    value._action = Action(responses)
    value._action_type = NS(Goal=lambda: NS(command=None, task=None))
    value._uuid_type = lambda **kwargs: NS(**kwargs)
    value._initialized.set()
    return value


def feedback(value, code):
    value._on_feedback(value._generation, NS(feedback=NS(feedback=code, status_message="test")))


class InteractionTest(unittest.TestCase):
    def test_polar_target_reports_latest_message_and_receipt_age(self):
        transport = VendorInteractionSessionTransport()
        self.assertFalse(transport.polar_target()["valid"])
        with patch("interaction_ros.time.monotonic", return_value=10.0):
            transport._on_polar_observed(NS(data='{"angle":12,"distance":1.13,"head_buffer":123}'))
        with patch("interaction_ros.time.monotonic", return_value=10.25):
            self.assertEqual(transport.polar_target(), {"valid": True, "distance_m": 1.13, "azimuth_deg": 12.,
                                                      "received_mono": 10., "age_ms": 250.})
            transport._on_polar_observed(NS(data='{"angle":12,"distance":1.13,"head_buffer":-1}'))
            self.assertTrue(transport.polar_target()["valid"])
            transport._on_polar_observed(NS(data='{"angle":12,"distance":-1,"head_buffer":-1}'))
            self.assertFalse(transport.polar_target()["valid"])
            transport._on_polar_observed(NS(data='{"angle":12,"distance":1.13,"valid":false}'))
            self.assertFalse(transport.polar_target()["valid"])
            transport._on_polar_observed(NS(data='malformed'))
            self.assertFalse(transport.polar_target()["valid"])

    def test_follow_identity_tracks_only_valid_vendor_boxes(self):
        transport = VendorInteractionSessionTransport()
        data = [7., -.03, .1, .5, .6, 0., 0., 0., 0., 0., 0.]
        with patch("interaction_ros.time.monotonic", return_value=10.):
            transport._on_follow_observed(NS(data=data))
            self.assertEqual(transport.follow_identity(), (7, 10.))
        with patch("interaction_ros.time.monotonic", return_value=10.2):
            transport._on_follow_observed(NS(data=[7.]))
            self.assertEqual(transport.follow_identity(), (None, 10.2))

    def test_start_ack_keeps_session_owned_and_does_not_claim_arrival(self):
        value = transport(Handle(terminal=result()))
        state = value.start_interaction()
        self.assertEqual(value._action.calls[0][:2], (1, 1))
        self.assertTrue(state["start_accepted"])
        self.assertEqual(state["execution_state"], "accepted")
        self.assertTrue(state["owns_session"])
        self.assertFalse(state["stop_confirmed"])
        self.assertEqual(state["session_id"], bytes(value._start_goal_uuid.uuid).hex())
        self.assertFalse(state["target_lock_verified"])
        self.assertFalse(state["supports_target_id"])

    def test_start_acceptance_is_settled_when_waiter_wakes_before_state_callback(self):
        handle = Handle()
        future = ReorderedDoneFuture(handle)
        value = transport()
        value._action.send_goal_async = lambda goal, **kwargs: future

        state = value.start_interaction()

        self.assertTrue(state["start_accepted"])
        self.assertTrue(state["owns_session"])
        self.assertEqual(state["execution_state"], "accepted")
        self.assertFalse(state["acceptance_outstanding"])
        # The delayed original callback is idempotent and must not undo the
        # accepted session or register a second ownership transition.
        future.callbacks[0](future)
        settled = value.snapshot()
        self.assertTrue(settled["start_accepted"])
        self.assertTrue(settled["owns_session"])

    def test_feedback_does_not_prove_physical_completion_or_release_ownership(self):
        value = transport(Handle())
        value.start_interaction()
        for code, state in ((10, "finding_face"), (11, "arrival_reported"), (12, "target_not_found")):
            feedback(value, code)
            snapshot = value.snapshot()
            self.assertEqual(snapshot["execution_state"], state)
            self.assertEqual(snapshot["feedback_code"], code)
            self.assertFalse(snapshot["physical_completion_confirmed"])
            self.assertFalse(snapshot["stop_confirmed"])
            self.assertTrue(snapshot["owns_session"])

    def test_own_full_status_never_blocks_stop_and_session_identity_is_retained(self):
        value = transport(Handle(), Handle(terminal=result()))
        initial = value.start_interaction()
        value._on_full_status(NS(status_list=[NS(status=2, goal_info=NS(goal_id=value._start_goal_uuid))]))
        state = value.stop_interaction()
        self.assertTrue(state["stop_confirmed"])
        self.assertEqual(state["execution_state"], "stopped")
        self.assertEqual(state["session_id"], initial["session_id"])
        self.assertEqual([call[:2] for call in value._action.calls], [(1, 1), (0, 1)])

    def test_external_full_session_blocks_start_but_unowned_stop_is_noop(self):
        value = transport()
        value._on_full_status(NS(status_list=[NS(status=2, goal_info=NS(goal_id=NS(uuid=[3] * 16)))]))
        with self.assertRaisesRegex(RuntimeError, "Another vendor"):
            value.start_interaction()
        self.assertTrue(value.stop_interaction()["stop_confirmed"])
        self.assertEqual(value._action.calls, [])

    def test_cancel_ack_is_not_terminal_stop_confirmation(self):
        first = Handle(cancel_completes=False)
        value = transport(first, Handle(accepted=False))
        value.start_interaction()
        with self.assertRaisesRegex(RuntimeError, "not confirmed"):
            value.stop_interaction(timeout=.01)
        self.assertEqual(first.cancel_calls, 1)
        self.assertFalse(value.snapshot()["stop_confirmed"])
        self.assertTrue(value.snapshot()["owns_session"])

    def test_late_start_acceptance_gets_native_stop_and_exact_handle_cancel(self):
        pending = Future()
        value = transport(pending, Handle(terminal=result()))
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            value.start_interaction(timeout=.01)
        first = Handle()
        pending.set_result(first)
        self.assertEqual(first.cancel_calls, 1)
        self.assertEqual([call[:2] for call in value._action.calls], [(1, 1), (0, 1)])
        self.assertTrue(value.snapshot()["stop_confirmed"])
        self.assertFalse(value.snapshot()["cleanup_pending"])

    def test_stop_ack_before_late_start_cannot_allow_successor_start(self):
        pending = Future()
        value = transport(pending, Handle(terminal=result()), Handle(terminal=result()))
        with self.assertRaises(RuntimeError):
            value.start_interaction(timeout=.01)
        self.assertTrue(value.stop_interaction()["stop_confirmed"])
        with self.assertRaisesRegex(RuntimeError, "acceptance is still pending"):
            value.start_interaction()
        first = Handle()
        pending.set_result(first)
        self.assertEqual(first.cancel_calls, 1)
        self.assertEqual([call[0] for call in value._action.calls], [1, 0, 0])

    def test_close_unconfirmed_pending_start_retains_context_for_late_cleanup(self):
        pending = Future()
        value = transport(pending, Handle(accepted=False), Handle(terminal=result()))
        with self.assertRaises(RuntimeError):
            value.start_interaction(timeout=.01)
        # Avoid a two-second fallback wait in this deterministic failure case.
        value._cancel_pending_uuid = lambda deadline: (_ for _ in ()).throw(RuntimeError("unavailable"))
        state = value.close()
        self.assertFalse(state["closed"])
        self.assertFalse(state["stop_confirmed"])
        with self.assertRaisesRegex(RuntimeError, "closing"):
            value.start_interaction()
        pending.set_result(Handle())
        self.assertTrue(value.snapshot()["closed"])
        self.assertTrue(value.snapshot()["stop_confirmed"])

    def test_readiness_does_not_require_headonly_pause_service(self):
        value = transport()
        value._observe_ready(True, False)
        self.assertTrue(value.snapshot()["ready"])

    def test_bad_timeout_never_sends_action(self):
        value = transport()
        for timeout in (0, -1, float("nan"), float("inf"), True, "2"):
            with self.assertRaises(ValueError):
                value.start_interaction(timeout)
        self.assertEqual(value._action.calls, [])

    def test_late_stop_result_can_confirm_owned_session_after_timeout(self):
        pending_stop = Future()
        first = Handle(cancel_completes=False)
        value = transport(first, pending_stop)
        initial = value.start_interaction()
        with self.assertRaises(RuntimeError):
            value.stop_interaction(timeout=.01)
        stop_handle = Handle()
        pending_stop.set_result(stop_handle)
        stop_handle.terminal.set_result(result())
        self.assertEqual(value.snapshot()["session_id"], initial["session_id"])
        self.assertTrue(value.snapshot()["stop_confirmed"])

    def preparation(self, value, *responses):
        value._preparation_client = Preparation(*responses)
        value._preparation_type = NS(Request=lambda: NS(data=None))
        value._planning_client = PlanningPreparation(value)
        value._planning_type = NS(Request=lambda: NS(type=None))

    def test_perception_preparation_calls_only_exact_vision_service_and_no_action(self):
        value = transport()
        self.preparation(value, NS(success=True, message="started"), NS(success=True, message="stopped"))
        self.assertEqual(value.PREPARATION_NAME, "/audio_track/follow_polar_control")
        self.assertTrue(value.prepare_perception()["perception_prepared"])
        value.prepare_perception()  # idempotent, no second enable
        self.assertFalse(value.stop_preparation()["perception_prepared"])
        self.assertEqual(value._preparation_client.calls, [True, False])
        self.assertEqual(value._planning_client.calls, [5, 1])
        self.assertEqual(value._action.calls, [])

    def test_preparation_response_is_settled_when_waiter_wakes_before_state_callback(self):
        value = transport()
        future = ReorderedDoneFuture(NS(success=True, message="started"))
        client = Preparation()
        client.call_async = lambda request: future
        value._preparation_client = client
        value._preparation_type = NS(Request=lambda: NS(data=None))
        value._planning_client = PlanningPreparation(value)
        value._planning_type = NS(Request=lambda: NS(type=None))
        state = value.prepare_perception()
        self.assertTrue(state["perception_prepared"])
        self.assertFalse(state["preparation"]["pending"])
        self.assertEqual(state["preparation"]["last_response"]["message"], "started")
        # The delayed original callback is harmless and cannot reapply state.
        future.callbacks[0](future)
        self.assertTrue(value.snapshot()["perception_prepared"])

    def test_late_preparation_enable_is_disabled_before_successor_full_can_start(self):
        pending = Future()
        value = transport()
        self.preparation(value, pending, NS(success=True, message="stopped"))
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            value.prepare_perception(timeout=.01)
        with self.assertRaisesRegex(RuntimeError, "preparation is still pending"):
            value.start_interaction()
        pending.set_result(NS(success=True, message="started late"))
        self.assertEqual(value._preparation_client.calls, [True, False])
        self.assertEqual(value._planning_client.calls, [5, 1])
        self.assertFalse(value.snapshot()["preparation"]["pending"])
        self.assertFalse(value.snapshot()["perception_prepared"])

    def test_active_full_perception_cannot_be_disabled_via_preparation_api(self):
        value = transport(Handle())
        self.preparation(value)
        value.start_interaction()
        with self.assertRaisesRegex(RuntimeError, "Full session"):
            value.stop_preparation()
        self.assertEqual(value._preparation_client.calls, [])

    def test_close_releases_own_preparation_without_head_pause_or_full_start(self):
        value = transport()
        self.preparation(value, NS(success=True, message="started"), NS(success=True, message="stopped"))
        value.prepare_perception()
        state = value.close()
        self.assertTrue(state["closed"])
        self.assertFalse(state["preparation"]["owned"])
        self.assertEqual(value._planning_client.calls, [5, 1])
        self.assertEqual(value._action.calls, [])

    def test_parallel_command_fails_promptly_instead_of_waiting_past_two_second_budget(self):
        value = transport()
        value._api_commands.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError, "in progress"):
                value.stop_interaction()
        finally:
            value._api_commands.release()

    def test_preparation_local_token_prevents_foreign_release(self):
        value = transport()
        self.preparation(value, NS(success=True, message="started"), NS(success=True, message="stopped"))
        initial = value.prepare_perception()
        token = initial["preparation_id"]
        self.assertEqual(len(token), 32)
        self.assertTrue(initial["preparation_owned"])
        self.assertTrue(value.stop_preparation(preparation_id="other-token")["perception_prepared"])
        self.assertEqual(value._preparation_client.calls, [True])
        self.assertFalse(value.stop_preparation(preparation_id=token)["perception_prepared"])
        value.stop_preparation(preparation_id=token)
        self.assertEqual(value._preparation_client.calls, [True, False])
        self.assertEqual(value._planning_client.calls, [5, 1])

    def test_existing_external_polar_producer_is_borrowed_without_enable_or_disable(self):
        value = transport()
        self.preparation(value)
        value._polar_times.extend([time.monotonic()-.12, time.monotonic()-.02])
        state = value.prepare_perception()
        self.assertTrue(state["perception_prepared"])
        self.assertTrue(state["preparation_owned"])
        self.assertTrue(state["preparation"]["borrowed"])
        self.assertIsNotNone(state["preparation_id"])
        value.stop_preparation(preparation_id=state["preparation_id"])
        value.close()
        self.assertEqual(value._preparation_client.calls, [])
        self.assertEqual(value._planning_client.calls, [5, 1])

    def test_planning_cloud_is_required_but_adds_no_fixed_wait(self):
        value = transport()
        value._preparation_client = Preparation(NS(success=True, message="started"),
                                                 NS(success=True, message="stopped"))
        value._preparation_type = NS(Request=lambda: NS(data=None))
        value._planning_client = PlanningPreparation(value, publish_cloud=False)
        value._planning_type = NS(Request=lambda: NS(type=None))

        state = value.prepare_perception()

        self.assertFalse(state["planning_perception_ready"])
        self.assertFalse(state["perception_prepared"])
        self.assertEqual(value._planning_client.calls, [5])
        value._on_planning_cloud(None)
        self.assertTrue(value.snapshot()["planning_perception_ready"])
        value.stop_preparation(preparation_id=state["preparation_id"])


if __name__ == "__main__":
    unittest.main()
