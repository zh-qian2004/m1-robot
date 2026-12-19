"""ROS transport for the vendor's HeadOnly sound-tracking session.

The executor owns a separate rclpy Context. HTTP/manager threads wait for futures
using Events; they never spin the Dashboard's existing ROS collector.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import Future

from head_tracking import HeadSearchCancelled

LOG = logging.getLogger("dashboard.head_tracking.ros")


class HeadTrackingRosTransport:
    ACTION_NAME = "/start_to_control_head"
    PAUSE_NAME = "/audio_track/pause_head_control"

    def __init__(self, node_name="dashboard_head_tracking", *, submission_lock=None):
        self.node_name = node_name
        self._lock = threading.RLock()
        # rclpy versions on the robot register sequence numbers *after* sending.
        # Receiving a fast response concurrently can otherwise orphan a future.
        self._ros_lock = threading.RLock()
        self._commands = threading.Lock()
        self._submission_lock = submission_lock or threading.RLock()
        self._initialized = threading.Event()
        self._shutdown = threading.Event()
        self._thread = None
        self._action = None
        self._pause_client = None
        self._cancel_client = None
        self._action_type = None
        self._pause_type = None
        self._uuid_type = None
        self._cancel_type = None
        self._start_handle = None
        self._start_goal_uuid = None
        self._start_result_future = None
        self._start_response = threading.Event()
        self._stopped = threading.Event()
        self._stopped.set()
        self._generation = 0
        self._pending_start = False
        self._abandoned_start = False
        self._status = {
            "ready": False, "active": False, "paused": False,
            "owns_session": False, "stop_confirmed": True,
            "feedback": None, "feedback_at": None, "status_message": None,
            "start_result": None, "result_status": None, "goal_id": None,
            "full_tracking_active": False, "full_tracking_observed": False,
            "full_tracking_observed_at": None, "last_error": None,
        }

    def start(self):
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._run, name="head-tracking-ros", daemon=True)
            self._thread.start()

    def snapshot(self):
        with self._lock:
            result = dict(self._status)
            result["pending_start"] = self._pending_start
        if result["feedback_at"] is not None:
            result["feedback_age_ms"] = round(
                max(0.0, time.time() - result["feedback_at"]) * 1000, 1)
        else:
            result["feedback_age_ms"] = None
        return result

    def reset_error(self):
        """Allow an explicit new attempt only after the old session is settled."""
        with self._lock:
            if self._pending_start or self._status["owns_session"]:
                raise RuntimeError("Stop the owned head tracking session before clearing its error")
            self._status["last_error"] = None
        return self.snapshot()

    def _error(self, message):
        with self._lock:
            self._status["last_error"] = str(message)
        return RuntimeError(str(message))

    def _wait_initialized(self, timeout):
        if self._shutdown.is_set():
            raise self._error("Head tracking ROS transport is closed")
        if not self._initialized.wait(max(0.0, timeout)):
            raise self._error("Head tracking ROS transport did not initialize")
        with self._lock:
            if self._action is None:
                raise self._error(self._status["last_error"] or "Head tracking ROS unavailable")

    @staticmethod
    def _wait_future(future, timeout, label):
        done = threading.Event()
        future.add_done_callback(lambda _future: done.set())
        if not done.wait(max(0.0, timeout)):
            raise RuntimeError(f"{label} timed out")
        try:
            return future.result()
        except Exception as exc:
            raise RuntimeError(f"{label} failed: {exc}") from exc

    @staticmethod
    def _remaining(deadline):
        return max(0.0, deadline - time.monotonic())

    def _new_goal(self, command):
        goal = self._action_type.Goal()
        goal.command = command
        goal.task = 0
        return goal

    def _new_uuid(self):
        return self._uuid_type(uuid=list(uuid.uuid4().bytes))

    def start_tracking(self, timeout=5, *, cancelled=None):
        deadline = time.monotonic() + timeout
        cancelled = cancelled or (lambda: False)

        def check_submission():
            # Cancellation before publication is not a vendor failure and must
            # not latch last_error or create a pending goal for Stop to clean up.
            if self._shutdown.is_set() or cancelled():
                raise HeadSearchCancelled("Head tracking start cancelled before publication")
            if self._remaining(deadline) <= 0:
                raise RuntimeError("Head tracking start timed out before publication")

        def acquire(lock):
            while True:
                check_submission()
                if lock.acquire(timeout=min(.05,self._remaining(deadline))):
                    return

        acquire(self._commands)
        try:
            check_submission()
            while not self._initialized.wait(min(.05,self._remaining(deadline))):
                check_submission()
            self._wait_initialized(0)
            check_submission()
            with self._lock:
                if self._status["full_tracking_active"]:
                    raise self._error("Vendor Full tracking owns head control")
                if self._pending_start:
                    raise self._error("Previous head tracking start is still pending")
                if self._status["owns_session"]:
                    return self.snapshot()
            ready = self._action.wait_for_server(timeout_sec=self._remaining(deadline))
            check_submission()
            if not ready:
                raise self._error("Vendor head tracking action is unavailable")
            # Acquire the registration lock before the Stop gate. Only the
            # final cancellation check and actual send share that gate; server
            # discovery, response callbacks and acceptance waiting do not.
            acquire(self._ros_lock)
            try:
                acquire(self._submission_lock)
                try:
                    check_submission()
                    with self._lock:
                        if self._status["full_tracking_active"]:
                            raise self._error("Vendor Full tracking owns head control")
                        self._generation += 1
                        generation = self._generation
                        self._pending_start = True
                        self._abandoned_start = False
                        self._start_response.clear()
                        self._stopped.clear()
                        goal_uuid = self._new_uuid()
                        self._start_goal_uuid = goal_uuid
                        self._status.update(
                            last_error=None, stop_confirmed=False, feedback=None,
                            feedback_at=None, start_result=None, result_status=None,
                            goal_id=bytes(goal_uuid.uuid).hex(),
                        )
                    try:
                        future = self._action.send_goal_async(
                            self._new_goal(1), goal_uuid=goal_uuid,
                            feedback_callback=lambda item: self._on_feedback(generation, item),
                        )
                    except Exception as exc:
                        with self._lock:
                            self._pending_start = False
                            self._status["stop_confirmed"] = True
                        raise self._error(f"Head tracking start could not be sent: {exc}") from exc
                finally:
                    self._submission_lock.release()
                future.add_done_callback(lambda item: self._on_start_response(generation, item))
            finally:
                self._ros_lock.release()
            try:
                handle = self._wait_future(
                    future, self._remaining(deadline), "Head tracking start acceptance")
                if not handle.accepted:
                    raise RuntimeError("Vendor rejected head tracking start")
                # rclpy can wake the synchronous waiter before running the
                # earlier state callback. Settle the accepted handle in this
                # path too, otherwise callers can observe accepted=false and
                # cancel a Full goal that the vendor has already accepted.
                self._on_start_response(generation, future)
            except Exception as exc:
                with self._lock:
                    self._abandoned_start = True
                    handle = self._start_handle
                # The response callback cancels a late acceptance as well.
                if handle is not None and handle.accepted:
                    self._cancel_async(handle)
                raise self._error(exc) from exc
            return self.snapshot()
        finally:
            self._commands.release()

    def _on_start_response(self, generation, future):
        try:
            handle = future.result()
            with self._lock:
                if generation != self._generation:
                    abandoned = True
                elif self._start_handle is handle and self._status["owns_session"]:
                    # Both the rclpy done callback and the synchronous start
                    # path may settle the same response. Register result and
                    # cancellation handling exactly once.
                    return
                else:
                    self._pending_start = False
                    self._start_response.set()
                    abandoned = self._abandoned_start or self._shutdown.is_set()
                    if not handle.accepted:
                        self._status.update(
                            active=False, owns_session=False, stop_confirmed=True,
                            last_error="Vendor rejected head tracking start")
                        return
                    self._start_handle = handle
                    raw_id = getattr(getattr(handle, "goal_id", None), "uuid", [])
                    self._status.update(
                        active=True, owns_session=True, stop_confirmed=False,
                        goal_id=bytes(raw_id).hex() or None,
                    )
            if handle.accepted:
                with self._ros_lock:
                    result_future = handle.get_result_async()
                with self._lock:
                    if generation == self._generation:
                        self._start_result_future = result_future
                result_future.add_done_callback(
                    lambda item: self._on_start_result(generation, item))
                if abandoned:
                    self._cancel_async(handle)
        except Exception as exc:
            with self._lock:
                if generation == self._generation:
                    self._pending_start = False
                    self._start_response.set()
            self._error(f"Head tracking start response failed: {exc}")

    def _on_feedback(self, generation, message):
        feedback = message.feedback
        with self._lock:
            if generation != self._generation:
                return
            if not self._pending_start and not self._status["owns_session"]:
                return
            code = int(feedback.feedback)
            self._status.update(
                feedback=code, feedback_at=time.time(),
                status_message=str(feedback.status_message),
            )

    def _on_start_result(self, generation, future):
        try:
            response = future.result()
            result = response.result
            with self._lock:
                if generation != self._generation:
                    return
                self._status.update(
                    start_result=int(result.result), result_status=int(response.status),
                    status_message=str(result.message),
                )
                if int(response.status) == 5:  # STATUS_CANCELED, not just cancel accepted.
                    self._confirmed_stop()
                elif int(result.result) != 1 or int(response.status) == 6:
                    self._status.update(active=False, paused=False)
                    self._status["last_error"] = str(result.message) or "Head tracking failed"
                # A successful start result is an acknowledgement. The vendor
                # session may outlive the goal, so it remains owned until Stop.
        except Exception as exc:
            self._error(f"Head tracking result failed: {exc}")

    def _cancel_async(self, handle):
        try:
            with self._ros_lock:
                handle.cancel_goal_async()
        except Exception as exc:
            self._error(f"Head tracking cancellation failed: {exc}")

    def _confirmed_stop(self):
        with self._lock:
            self._status.update(
                active=False, paused=False, owns_session=False, stop_confirmed=True,
            )
            self._start_handle = None
            self._pending_start = False
            self._abandoned_start = True
            self._start_response.set()
            self._stopped.set()

    def stop_tracking(self, timeout=5):
        deadline = time.monotonic() + timeout
        with self._commands:
            self._wait_initialized(self._remaining(deadline))
            with self._lock:
                pending = self._pending_start
                if pending:
                    self._abandoned_start = True
                if not self._status["owns_session"] and not pending:
                    return self.snapshot()
                if self._status["full_tracking_active"]:
                    raise self._error("Vendor Full tracking owns head control; HeadOnly stop refused")
                handle = self._start_handle
                generation = self._generation
            # Reserve part of the deadline for cancellation if the normal stop
            # does not return a successful terminal result.
            stop_deadline = time.monotonic() + self._remaining(deadline) * 0.65
            error = None
            try:
                completion = Future()
                with self._ros_lock:
                    future = self._action.send_goal_async(self._new_goal(0))
                    future.add_done_callback(
                        lambda item: self._on_stop_response(generation, item, completion))
                stop_handle = self._wait_future(
                    future, self._remaining(stop_deadline), "Head tracking stop acceptance")
                if not stop_handle.accepted:
                    raise RuntimeError("Vendor rejected head tracking stop")
                response = self._wait_future(
                    completion, self._remaining(stop_deadline), "Head tracking stop result")
                if int(response.status) != 4 or int(response.result.result) != 1:
                    raise RuntimeError(str(response.result.message) or "Vendor head stop failed")
                self._confirmed_stop()
                return self.snapshot()
            except Exception as exc:
                error = exc
            if handle is not None:
                try:
                    # Only this transport's exact start goal is ever cancelled.
                    with self._ros_lock:
                        cancel_future = handle.cancel_goal_async()
                    self._wait_future(cancel_future, self._remaining(deadline),
                                      "Head tracking cancellation")
                    result_future = self._start_result_future
                    if result_future is not None:
                        response = self._wait_future(
                            result_future, self._remaining(deadline), "Head tracking cancelled result")
                        if int(response.status) == 5:
                            self._confirmed_stop()
                            return self.snapshot()
                except Exception as exc:
                    error = exc
            elif pending and self._start_goal_uuid is not None:
                try:
                    self._cancel_pending_uuid(deadline)
                    if self._stopped.wait(self._remaining(deadline)):
                        return self.snapshot()
                except Exception as exc:
                    error = exc
            if self.snapshot()["stop_confirmed"]:
                return self.snapshot()
            raise self._error(f"Head tracking stop was not confirmed: {error}")

    def _cancel_pending_uuid(self, deadline):
        """Cancel only our saved start UUID when an acceptance future was lost."""
        if self._cancel_client is None:
            raise RuntimeError("Scoped head cancellation service is unavailable")
        request = self._cancel_type.Request()
        request.goal_info.goal_id = self._start_goal_uuid
        # Zero timestamp plus a nonzero UUID selects precisely this goal.
        request.goal_info.stamp.sec = 0
        request.goal_info.stamp.nanosec = 0
        with self._ros_lock:
            future = self._cancel_client.call_async(request)
        response = self._wait_future(
            future, self._remaining(deadline), "Scoped head tracking cancellation")
        wanted = bytes(self._start_goal_uuid.uuid)
        if not any(bytes(item.goal_id.uuid) == wanted for item in response.goals_canceling):
            raise RuntimeError("Vendor did not accept cancellation of the pending head goal")

    def _on_stop_response(self, generation, future, completion):
        """Observe late Stop acceptances even after the synchronous wait timed out."""
        try:
            handle = future.result()
            if not handle.accepted:
                raise RuntimeError("Vendor rejected head tracking stop")
            with self._ros_lock:
                result_future = handle.get_result_async()
            result_future.add_done_callback(
                lambda item: self._complete_stop_result(generation, item, completion))
        except Exception as exc:
            if not completion.done():
                completion.set_exception(exc)

    def _complete_stop_result(self, generation, future, completion):
        self._on_stop_result(generation, future)
        try:
            response = future.result()
            if not completion.done():
                completion.set_result(response)
        except Exception as exc:
            if not completion.done():
                completion.set_exception(exc)

    def _on_stop_result(self, generation, future):
        try:
            response = future.result()
            with self._lock:
                if (generation == self._generation and int(response.status) == 4
                        and int(response.result.result) == 1):
                    self._confirmed_stop()
        except Exception as exc:
            with self._lock:
                if generation == self._generation:
                    self._error(f"Head tracking stop result failed: {exc}")

    def pause(self, paused, timeout=3):
        deadline = time.monotonic() + timeout
        with self._commands:
            self._wait_initialized(self._remaining(deadline))
            with self._lock:
                if not self._status["owns_session"] or not self._status["active"]:
                    raise self._error("No owned HeadOnly tracking session is active")
                if self._status["full_tracking_active"]:
                    raise self._error("Vendor Full tracking owns head control; pause refused")
            if not self._pause_client.wait_for_service(timeout_sec=self._remaining(deadline)):
                raise self._error("Vendor head pause service is unavailable")
            request = self._pause_type.Request()
            request.data = bool(paused)
            try:
                with self._ros_lock:
                    future = self._pause_client.call_async(request)
                response = self._wait_future(
                    future, self._remaining(deadline),
                    "Head tracking pause" if paused else "Head tracking resume")
                if not response.success:
                    raise RuntimeError(str(response.message) or "Vendor head pause/resume rejected")
                with self._lock:
                    self._status.update(paused=bool(paused), last_error=None,
                                        status_message=str(response.message))
                return self.snapshot()
            except Exception as exc:
                raise self._error(exc) from exc

    def _on_full_status(self, message):
        active = any(int(item.status) in (1, 2, 3) for item in message.status_list)
        with self._lock:
            self._status.update(
                full_tracking_active=active, full_tracking_observed=True,
                full_tracking_observed_at=time.time(),
            )

    def _on_head_status(self, message):
        with self._lock:
            if self._start_goal_uuid is None:
                return
            wanted = bytes(self._start_goal_uuid.uuid)
            matches = [item for item in message.status_list
                       if bytes(item.goal_info.goal_id.uuid) == wanted]
            if not matches:
                return
            observed = int(matches[-1].status)
            self._status["observed_goal_status"] = observed
            if observed == 5:
                self._confirmed_stop()

    def _observe_ready(self, action_ready, pause_ready):
        """Latch lost control endpoints while we still own physical activity."""
        with self._lock:
            ready = bool(action_ready and pause_ready)
            self._status["ready"] = ready
            if self._status["owns_session"] and not ready and not self._status["last_error"]:
                missing = "action" if not action_ready else "pause service"
                self._status["last_error"] = f"Vendor head tracking {missing} became unavailable"

    def _run(self):
        context = node = executor = None
        try:
            import rclpy
            from action_msgs.msg import GoalStatusArray
            from action_msgs.srv import CancelGoal
            from audio_track_msgs.action import StartAudioTrack
            from rclpy.action import ActionClient
            from rclpy.context import Context
            from rclpy.executors import SingleThreadedExecutor
            from rclpy.node import Node
            from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
            from rclpy.signals import SignalHandlerOptions
            from std_srvs.srv import SetBool
            from unique_identifier_msgs.msg import UUID

            context = Context()
            rclpy.init(args=[], context=context, signal_handler_options=SignalHandlerOptions.NO)
            node = Node(self.node_name, context=context)
            executor = SingleThreadedExecutor(context=context)
            executor.add_node(node)
            action = ActionClient(node, StartAudioTrack, self.ACTION_NAME)
            pause_client = node.create_client(SetBool, self.PAUSE_NAME)
            cancel_client = node.create_client(CancelGoal, self.ACTION_NAME + "/_action/cancel_goal")
            status_qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE,
                                    durability=DurabilityPolicy.TRANSIENT_LOCAL)
            subscription = node.create_subscription(
                GoalStatusArray, "/start_to_audio_track/_action/status",
                self._on_full_status, status_qos)
            head_subscription = node.create_subscription(
                GoalStatusArray, self.ACTION_NAME + "/_action/status",
                self._on_head_status, status_qos)
            with self._lock:
                self._action = action
                self._pause_client = pause_client
                self._cancel_client = cancel_client
                self._action_type = StartAudioTrack
                self._pause_type = SetBool
                self._uuid_type = UUID
                self._cancel_type = CancelGoal
            self._initialized.set()
            while not self._shutdown.is_set() and context.ok():
                with self._ros_lock:
                    executor.spin_once(timeout_sec=0.05)
                    self._observe_ready(action.server_is_ready(), pause_client.service_is_ready())
                # Give command threads a chance to acquire the registration lock.
                self._shutdown.wait(0.001)
            _ = subscription, head_subscription
        except Exception as exc:
            LOG.exception("Head tracking ROS transport failed")
            self._error(f"{type(exc).__name__}: {exc}")
        finally:
            self._initialized.set()
            with self._lock:
                self._status["ready"] = False
                self._action = None
                self._pause_client = None
                self._cancel_client = None
            if executor is not None:
                executor.shutdown(timeout_sec=2)
            if node is not None:
                node.destroy_node()
            if context is not None:
                try:
                    context.try_shutdown()
                except Exception:
                    LOG.debug("Head tracking Context shutdown failed", exc_info=True)

    def close(self):
        if self._shutdown.is_set():
            return self.snapshot()
        status = self.snapshot()
        if status["owns_session"] or status["pending_start"]:
            try:
                self.stop_tracking(timeout=5)
            except RuntimeError:
                LOG.error("Head tracking shutdown could not confirm stop", exc_info=True)
                try:
                    self.pause(True, timeout=2)
                except RuntimeError:
                    LOG.error("Head tracking shutdown could not freeze pose", exc_info=True)
        self._shutdown.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=4)
        return self.snapshot()
