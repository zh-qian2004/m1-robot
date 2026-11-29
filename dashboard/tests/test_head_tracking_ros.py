"""Exercise ownership and asynchronous action semantics without ROS installed."""
import sys
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from head_tracking_ros import HeadTrackingRosTransport


def completed(value):
    future = Future()
    future.set_result(value)
    return future


def result(value=1, status=4, message="ok"):
    return NS(status=status, result=NS(result=value, message=message))


class Goal:
    def __init__(self, *, accepted=True, terminal=None, cancel_completes=True):
        self.accepted = accepted
        self.goal_id = NS(uuid=list(range(16)))
        self.result_future = Future() if terminal is None else completed(terminal)
        self.cancel_calls = 0
        self.cancel_completes = cancel_completes

    def get_result_async(self):
        return self.result_future

    def cancel_goal_async(self):
        self.cancel_calls += 1
        if self.cancel_completes and not self.result_future.done():
            self.result_future.set_result(result(status=5))
        return completed(NS(goals_canceling=[self.goal_id]))


class Action:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def wait_for_server(self, **kwargs):
        return True

    def send_goal_async(self, goal, **kwargs):
        self.calls.append(goal.command)
        response = self.responses.pop(0)
        return response if isinstance(response, Future) else completed(response)


def transport(*responses, submission_lock=None):
    value = HeadTrackingRosTransport(submission_lock=submission_lock)
    value._action = Action(*responses)
    value._action_type = NS(Goal=lambda: NS(command=None, task=None))
    value._uuid_type = lambda **kw: NS(**kw)
    value._pause_type = NS(Request=lambda: NS(data=None))
    value._pause_client = NS(
        wait_for_service=lambda **kw: True,
        call_async=lambda request: completed(NS(success=True, message="ok")),
    )
    value._initialized.set()
    return value


class HeadTrackingRosTest(unittest.TestCase):
    def test_cancel_at_publication_gate_creates_no_goal_or_latched_error(self):
        gate = threading.RLock()
        value = transport(Goal(), submission_lock=gate)
        # Simulate Stop winning just as the final submission gate is acquired.
        with self.assertRaisesRegex(RuntimeError,"cancelled before publication"):
            value.start_tracking(cancelled=gate._is_owned)
        state = value.snapshot()
        self.assertEqual(value._action.calls,[])
        self.assertFalse(state["pending_start"])
        self.assertFalse(state["owns_session"])
        self.assertTrue(state["stop_confirmed"])
        self.assertIsNone(state["last_error"])
        self.assertIsNone(state["goal_id"])
        # An intentional new request still works, without a reset-error step.
        self.assertTrue(value.start_tracking()["owns_session"])

    def test_zero_budget_queued_cancel_is_not_a_vendor_failure(self):
        value = transport()
        value._commands.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError,"cancelled before publication"):
                value.start_tracking(timeout=0,cancelled=lambda:True)
        finally:
            value._commands.release()
        self.assertIsNone(value.snapshot()["last_error"])
        self.assertFalse(value.snapshot()["pending_start"])
        self.assertEqual(value._action.calls,[])

    def test_stop_gate_covers_publication_but_not_discovery_or_response(self):
        gate = threading.RLock()
        value = transport(submission_lock=gate)
        checks = []
        class GateGoal(Goal):
            def get_result_async(inner):
                self.assertFalse(gate._is_owned())
                checks.append("response")
                return super().get_result_async()
        class GateAction(Action):
            def wait_for_server(inner,**kwargs):
                self.assertFalse(gate._is_owned())
                checks.append("discovery")
                return True
            def send_goal_async(inner,goal,**kwargs):
                self.assertTrue(gate._is_owned())
                checks.append("publish")
                return super().send_goal_async(goal,**kwargs)
        value._action = GateAction(GateGoal())
        wait = value._wait_future
        def wait_without_gate(future,timeout,label):
            self.assertFalse(gate._is_owned())
            checks.append("wait")
            return wait(future,timeout,label)
        value._wait_future = wait_without_gate
        value.start_tracking()
        self.assertEqual(checks,["discovery","publish","response","wait"])

    def test_successful_start_ack_does_not_claim_session_ended(self):
        first = Goal(terminal=result())
        value = transport(first, Goal(terminal=result()))
        state = value.start_tracking()
        self.assertTrue(state["owns_session"])
        self.assertTrue(state["active"])
        self.assertFalse(state["stop_confirmed"])
        self.assertEqual(state["start_result"], 1)
        stopped = value.stop_tracking()
        self.assertFalse(stopped["active"])
        self.assertTrue(stopped["stop_confirmed"])
        self.assertEqual(value._action.calls, [1, 0])

    def test_normal_stop_fallback_cancels_only_the_owned_goal(self):
        first = Goal()
        value = transport(first, Goal(accepted=False))
        value.start_tracking()
        state = value.stop_tracking(timeout=0.2)
        self.assertEqual(first.cancel_calls, 1)
        self.assertTrue(state["stop_confirmed"])
        self.assertFalse(state["owns_session"])

    def test_cancel_ack_without_terminal_result_does_not_confirm_stop(self):
        first = Goal(cancel_completes=False)
        value = transport(first, Goal(accepted=False))
        value.start_tracking()
        with self.assertRaisesRegex(RuntimeError, "not confirmed"):
            value.stop_tracking(timeout=0.02)
        self.assertFalse(value.snapshot()["stop_confirmed"])
        self.assertTrue(value.snapshot()["owns_session"])

    def test_stop_without_ownership_sends_no_vendor_command(self):
        value = transport()
        state = value.stop_tracking()
        self.assertTrue(state["stop_confirmed"])
        self.assertEqual(value._action.calls, [])

    def test_full_tracking_prevents_start_and_pause(self):
        value = transport(Goal())
        value._on_full_status(NS(status_list=[NS(status=2)]))
        with self.assertRaisesRegex(RuntimeError, "Full tracking"):
            value.start_tracking()
        self.assertEqual(value._action.calls, [])
        value._on_full_status(NS(status_list=[NS(status=4)]))
        value.start_tracking()
        value._on_full_status(NS(status_list=[NS(status=2)]))
        with self.assertRaisesRegex(RuntimeError, "Full tracking"):
            value.pause(True)
        with self.assertRaisesRegex(RuntimeError, "Full tracking"):
            value.stop_tracking()
        self.assertEqual(value._action.calls, [1])

    def test_late_start_acceptance_is_cancelled_after_timeout(self):
        response = Future()
        value = transport(response)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            value.start_tracking(timeout=0.01)
        first = Goal()
        response.set_result(first)
        self.assertEqual(first.cancel_calls, 1)
        self.assertTrue(value.snapshot()["stop_confirmed"])
        self.assertFalse(value.snapshot()["active"])

    def test_pending_start_can_be_stopped_even_when_acceptance_future_never_resolves(self):
        lost_acceptance = Future()
        value = transport(lost_acceptance, Goal(terminal=result()))
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            value.start_tracking(timeout=0.01)
        self.assertTrue(value.snapshot()["pending_start"])
        saved_uuid = value.snapshot()["goal_id"]
        self.assertEqual(len(saved_uuid), 32)
        self.assertTrue(value.stop_tracking(timeout=0.2)["stop_confirmed"])
        self.assertFalse(value.snapshot()["pending_start"])
        self.assertEqual(value._action.calls, [1, 0])

    def test_pending_start_uuid_cancellation_is_scoped_and_needs_terminal_status(self):
        lost_acceptance = Future()
        value = transport(lost_acceptance, Goal(accepted=False))
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            value.start_tracking(timeout=0.01)
        value._cancel_type = NS(Request=lambda: NS(goal_info=NS(
            goal_id=None, stamp=NS(sec=None, nanosec=None))))
        seen = []

        def cancel(request):
            seen.append(request)
            value._on_head_status(NS(status_list=[NS(
                status=5, goal_info=NS(goal_id=value._start_goal_uuid))]))
            return completed(NS(goals_canceling=[NS(goal_id=value._start_goal_uuid)]))

        value._cancel_client = NS(call_async=cancel)
        self.assertTrue(value.stop_tracking(timeout=0.2)["stop_confirmed"])
        self.assertEqual(bytes(seen[0].goal_info.goal_id.uuid).hex(), value.snapshot()["goal_id"])
        self.assertEqual(seen[0].goal_info.stamp.sec, 0)
        self.assertEqual(seen[0].goal_info.stamp.nanosec, 0)

    def test_all_rpc_future_creation_holds_the_executor_registration_lock(self):
        value = transport()
        calls = []

        def guarded(name):
            self.assertTrue(value._ros_lock._is_owned(), name)
            calls.append(name)

        class GuardedGoal(Goal):
            def get_result_async(self):
                guarded("get_result")
                return super().get_result_async()

            def cancel_goal_async(self):
                guarded("cancel_goal")
                return super().cancel_goal_async()

        class GuardedAction(Action):
            def send_goal_async(self, goal, **kwargs):
                guarded("send_goal")
                return super().send_goal_async(goal, **kwargs)

        first = GuardedGoal()
        value._action = GuardedAction(first, Goal(accepted=False))

        def pause(request):
            guarded("pause")
            return completed(NS(success=True, message="ok"))

        value._pause_client.call_async = pause
        value.start_tracking()
        value.pause(True)
        value.stop_tracking(timeout=0.2)
        self.assertEqual(calls, ["send_goal", "get_result", "pause", "send_goal", "cancel_goal"])

    def test_pause_and_resume_follow_successful_service_receipts(self):
        value = transport(Goal())
        value.start_tracking()
        self.assertTrue(value.pause(True)["paused"])
        self.assertFalse(value.pause(False)["paused"])

    def test_error_reset_requires_an_unowned_settled_session(self):
        value = transport(Goal(), Goal(terminal=result()))
        value._error("old failure")
        self.assertIsNone(value.reset_error()["last_error"])
        value.start_tracking()
        value._error("active failure")
        with self.assertRaisesRegex(RuntimeError, "Stop the owned"):
            value.reset_error()
        self.assertEqual(value.snapshot()["last_error"], "active failure")
        value.stop_tracking()
        self.assertIsNone(value.reset_error()["last_error"])

    def test_lost_ros_endpoint_latches_error_until_explicit_reset(self):
        value = transport(Goal())
        value.start_tracking()
        value._observe_ready(False, True)
        self.assertIn("action became unavailable", value.snapshot()["last_error"])
        value._observe_ready(True, True)
        self.assertTrue(value.snapshot()["ready"])
        self.assertIsNotNone(value.snapshot()["last_error"])

    def test_non_success_status_does_not_confirm_stop_even_with_result_one(self):
        first = Goal(cancel_completes=False)
        value = transport(first, Goal(terminal=result(status=6)))
        value.start_tracking()
        with self.assertRaisesRegex(RuntimeError, "not confirmed"):
            value.stop_tracking(timeout=0.02)
        self.assertFalse(value.snapshot()["stop_confirmed"])

    def test_late_stop_acceptance_still_observes_final_stopped_result(self):
        first = Goal(cancel_completes=False)
        stop_acceptance = Future()
        value = transport(first, stop_acceptance)
        value.start_tracking()
        with self.assertRaisesRegex(RuntimeError, "not confirmed"):
            value.stop_tracking(timeout=0.02)
        self.assertFalse(value.snapshot()["stop_confirmed"])
        late_stop = Goal()
        stop_acceptance.set_result(late_stop)
        late_stop.result_future.set_result(result())
        self.assertTrue(value.snapshot()["stop_confirmed"])
        self.assertFalse(value.snapshot()["active"])


if __name__ == "__main__":
    unittest.main()
