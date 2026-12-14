"""Owned session transport for the vendor's wheel-based Full interaction plan.

StartAudioTrack(task=1) is a session start acknowledgement, not a completed
approach.  Physical stationarity and association with the caller's intended
person must be established by the controller's independent observations.
"""
from __future__ import annotations

import math
import logging
import threading
import time
import uuid
from collections import deque

from head_tracking_ros import HeadTrackingRosTransport
from ros_collector import parse_polar_localization

LOG = logging.getLogger("dashboard.interaction.ros")


class VendorInteractionSessionTransport(HeadTrackingRosTransport):
    ACTION_NAME = "/start_to_audio_track"
    PREPARATION_NAME = "/audio_track/follow_polar_control"
    PLANNING_PERCEPTION_NAME = "/inform_perception"
    PLANNING_CLOUD_TOPIC = "/tof_selected"
    PLANNING_TASK_STANDBY = 1
    PLANNING_TASK_FOLLOW = 5
    PLANNING_CLOUD_FRESH_SECONDS = .5

    def __init__(self, node_name="dashboard_vendor_interaction", *, follow_observer=None):
        super().__init__(node_name=node_name)
        self._session_id = None
        self._start_accepted = False
        self._execution_state = "idle"
        self._stop_requested = False
        self._cleanup_pending = False
        self._close_requested = False
        self._external_full_active = False
        self._acceptance_outstanding = False
        self._api_commands = threading.Lock()
        self._preparation_client = None
        self._preparation_type = None
        self._preparation_requests = {}
        self._preparation_serial = 0
        self._preparation_owned = False
        self._preparation_wanted = False
        self._preparation_response = None
        self._preparation_error = None
        self._preparation_id = None
        self._preparation_borrowed = False
        self._planning_client = None
        self._planning_type = None
        self._planning_serial = 0
        self._planning_task_wanted = self.PLANNING_TASK_STANDBY
        self._planning_task_owned = False
        self._planning_response = None
        self._planning_error = None
        self._planning_cloud_received_mono = None
        self._polar_times = deque(maxlen=3)
        self._polar_target = {}
        self._follow_observer = follow_observer
        self._follow_identity = (None, None)

    @staticmethod
    def _timeout(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("timeout must be a positive number")
        if not math.isfinite(value) or value <= 0:
            raise ValueError("timeout must be a positive finite number")
        return min(float(value), 2.0)

    def _new_goal(self, command):
        goal = super()._new_goal(command)
        goal.task = 1  # native active interaction / find the person's front face
        return goal

    def _new_uuid(self):
        value = super()._new_uuid()
        with self._lock:
            self._session_id = bytes(value.uuid).hex()
            self._start_accepted = False
            self._stop_requested = False
            self._execution_state = "starting"
            self._acceptance_outstanding = True
        return value

    def snapshot(self):
        with self._lock:
            value = super().snapshot()
            now = time.monotonic()
            visual_ready = (self._preparation_owned and self._preparation_wanted) \
                or (self._preparation_borrowed and self._producer_active())
            planning_age = (None if self._planning_cloud_received_mono is None else
                            max(0., now-self._planning_cloud_received_mono))
            planning_ready = (self._planning_task_owned
                              and self._planning_task_wanted == self.PLANNING_TASK_FOLLOW
                              and planning_age is not None
                              and planning_age <= self.PLANNING_CLOUD_FRESH_SECONDS)
            preparation_owned = self._preparation_owned or self._planning_task_owned
            value.update(
                session_id=self._session_id, action_name=self.ACTION_NAME,
                task=1, start_accepted=self._start_accepted,
                execution_state=self._execution_state,
                feedback_code=value.get("feedback"),
                stop_requested=self._stop_requested,
                cleanup_pending=self._cleanup_pending,
                acceptance_outstanding=self._acceptance_outstanding,
                external_full_active=self._external_full_active,
                physical_completion_confirmed=False,
                supports_target_id=False, supports_target_roi=False,
                target_lock_verified=False, target_track_id=None,
                target_source="/audio_track/polar_target",
                closed=self._shutdown.is_set(),
                preparation_id=self._preparation_id,
                preparation_owned=preparation_owned,
                perception_prepared=visual_ready and planning_ready,
                planning_perception_ready=planning_ready,
                preparation={
                    "id": self._preparation_id,
                    "service": self.PREPARATION_NAME,
                    "owned": preparation_owned,
                    "ready": visual_ready and planning_ready,
                    "borrowed": self._preparation_borrowed,
                    "ownership_scope": "local token; vendor SetBool has no atomic cross-client lease",
                    "pending": bool(self._preparation_requests),
                    "last_response": self._preparation_response,
                    "last_error": self._preparation_error,
                },
                planning_perception={
                    "service": self.PLANNING_PERCEPTION_NAME,
                    "cloud_topic": self.PLANNING_CLOUD_TOPIC,
                    "requested_task": self._planning_task_wanted,
                    "owned": self._planning_task_owned,
                    "ready": planning_ready,
                    "cloud_age_ms": None if planning_age is None else planning_age*1000,
                    "last_response": self._planning_response,
                    "last_error": self._planning_error,
                },
            )
        return value

    def start_interaction(self, timeout=2):
        timeout = self._timeout(timeout)
        with self._lock:
            if self._close_requested:
                raise self._error("Vendor interaction transport is closing")
            if self._cleanup_pending:
                raise self._error("Previous interaction cleanup is still pending")
            if self._acceptance_outstanding:
                raise self._error("Previous interaction acceptance is still pending")
            if self._preparation_requests:
                raise self._error("Perception preparation is still pending")
            if self._external_full_active and not self._status["owns_session"]:
                raise self._error("Another vendor Full interaction session is active")
        if not self._api_commands.acquire(blocking=False):
            raise self._error("Another interaction command is in progress")
        try:
            return super().start_tracking(timeout=timeout)
        except Exception:
            with self._lock:
                if not self._pending_start and self._start_handle is None:
                    self._acceptance_outstanding = False
                if self._execution_state not in ("stopped", "target_not_found"):
                    self._execution_state = "error"
            raise
        finally:
            self._api_commands.release()

    def stop_interaction(self, timeout=2):
        timeout = self._timeout(timeout)
        if not self._api_commands.acquire(blocking=False):
            raise self._error("Another interaction command is in progress; retry Stop")
        with self._lock:
            if self._status["owns_session"] or self._pending_start:
                self._stop_requested = True
                self._execution_state = "stopping"
        try:
            return super().stop_tracking(timeout=timeout)
        except Exception:
            with self._lock:
                if not self._status["stop_confirmed"]:
                    self._execution_state = "error"
            raise
        finally:
            self._api_commands.release()

    def _on_start_response(self, generation, future):
        with self._lock:
            if generation == self._generation:
                self._acceptance_outstanding = False
                try:
                    self._start_accepted = bool(future.result().accepted)
                except Exception:
                    pass
        super()._on_start_response(generation, future)
        with self._lock:
            if generation != self._generation:
                return
            handle = self._start_handle
            if handle is not None and handle.accepted:
                self._start_accepted = True
                if not self._stop_requested and not self._abandoned_start:
                    if self._execution_state == "starting":
                        self._execution_state = "accepted"

    def _on_feedback(self, generation, message):
        super()._on_feedback(generation, message)
        with self._lock:
            if generation != self._generation:
                return
            if not self._pending_start and not self._status["owns_session"]:
                return
            if self._stop_requested:
                return
            self._execution_state = {
                10: "finding_face", 11: "arrival_reported", 12: "target_not_found",
            }.get(self._status.get("feedback"), "executing")

    def _on_start_result(self, generation, future):
        super()._on_start_result(generation, future)
        with self._lock:
            if generation != self._generation:
                return
            if self._status["last_error"] and not self._status["stop_confirmed"]:
                self._execution_state = "error"

    def _on_head_status(self, message):
        super()._on_head_status(message)
        with self._lock:
            if self._status.get("observed_goal_status") == 2:
                if self._execution_state in ("starting", "accepted"):
                    self._execution_state = "executing"

    def _on_full_status(self, message):
        # The base class protects HeadOnly from *any* Full goal.  Here that goal
        # may be ours, and must never prevent us from stopping our own session.
        with self._lock:
            wanted = (bytes(self._start_goal_uuid.uuid)
                      if self._start_goal_uuid is not None else None)
            self._external_full_active = any(
                int(item.status) in (1, 2, 3)
                and bytes(item.goal_info.goal_id.uuid) != wanted
                for item in message.status_list
            )
            self._status.update(
                full_tracking_active=False, full_tracking_observed=True,
                full_tracking_observed_at=time.time(),
            )

    def _observe_ready(self, action_ready, pause_ready):
        # Full needs the action endpoint; the unrelated HeadOnly pause service
        # is not a prerequisite and is never used for Full shutdown.
        super()._observe_ready(action_ready, True)

    def _confirmed_stop(self):
        super()._confirmed_stop()
        with self._lock:
            self._execution_state = "stopped"
            # Native Full Stop/Cancel tears down its follow perception stack.
            self._preparation_owned = False
            self._preparation_wanted = False
        self._finish_close_if_settled()

    def prepare_perception(self, timeout=2):
        """Enable only the /vision target producer, without head or wheel control."""
        return self._change_preparation(True, timeout)

    def stop_preparation(self, timeout=2, preparation_id=None):
        return self._change_preparation(False, timeout, preparation_id)

    def _producer_active(self):
        return (len(self._polar_times) >= 2 and time.monotonic()-self._polar_times[-1] < .35
                and self._polar_times[-1]-self._polar_times[-2] >= .03)

    def _on_polar_observed(self, message):
        received = time.monotonic()
        target = parse_polar_localization(message.data)
        raw = target.get("raw")
        # FullPlan consumes usable range and bearing even when the head buffer is unknown.
        valid = (target.get("distance_m") is not None and target.get("azimuth_deg") is not None
                 and raw.get("valid") is not False)
        with self._lock:
            self._polar_times.append(received)
            self._polar_target = {"valid": valid, "distance_m": target.get("distance_m"),
                                  "azimuth_deg": target.get("azimuth_deg"), "received_mono": received}

    def _on_follow_observed(self, message):
        data = message.data
        track_id = None
        if len(data) == 11 and all(math.isfinite(value) for value in data[:5]):
            identifier, x1, y1, x2, y2 = data[:5]
            if (identifier >= 0 and identifier == int(identifier)
                    and max(0., x1) < min(1., x2) and max(0., y1) < min(1., y2)):
                track_id = int(identifier)
        with self._lock:
            self._follow_identity = (track_id, time.monotonic())
        if self._follow_observer is not None:
            self._follow_observer(data)

    def follow_identity(self):
        with self._lock:
            return self._follow_identity

    def polar_target(self):
        with self._lock:
            if not self._polar_times:
                return {"valid": False}
            return {**self._polar_target, "age_ms": (time.monotonic() - self._polar_times[-1]) * 1000}

    def _on_planning_cloud(self, _message):
        with self._lock:
            self._planning_cloud_received_mono = time.monotonic()

    def _send_planning_task(self, task):
        with self._lock:
            self._planning_serial += 1
            serial = self._planning_serial
            previous_owned = self._planning_task_owned
            self._planning_task_wanted = task
            self._planning_error = None
            if task == self.PLANNING_TASK_FOLLOW:
                # Only a cloud received after this request may make FullPlan ready.
                self._planning_cloud_received_mono = None
        request = self._planning_type.Request()
        request.type = task
        try:
            with self._ros_lock:
                future = self._planning_client.call_async(request)
                future.add_done_callback(lambda item: self._on_planning_task(serial, task, item))
            with self._lock:
                # /inform_perception may finish activation after its DDS response
                # deadline.  The fresh /tof_selected frame is the authoritative
                # readiness signal, but a request we sent still belongs to us and
                # must be returned to STANDBY during cleanup.
                self._planning_task_owned = task == self.PLANNING_TASK_FOLLOW
            return future
        except Exception:
            with self._lock:
                self._planning_task_wanted = (self.PLANNING_TASK_FOLLOW if previous_owned
                                               else self.PLANNING_TASK_STANDBY)
                self._planning_task_owned = previous_owned
            raise

    def _on_planning_task(self, serial, task, future):
        try:
            response = future.result()
            result = int(response.result)
            accepted = result != 0
            with self._lock:
                if serial != self._planning_serial:
                    return
                self._planning_response = {
                    "task": task, "result": result, "message": str(response.message),
                }
                if not accepted:
                    self._planning_error = str(response.message) or f"Vendor perception task {task} rejected"
                    if task == self.PLANNING_TASK_FOLLOW:
                        self._planning_task_owned = False
                elif task == self.PLANNING_TASK_STANDBY:
                    self._planning_task_owned = False
        except Exception as exc:
            # The vendor FOLLOW transition can take longer than its middleware
            # response deadline even though activation succeeded.  Keep the
            # request owned; /tof_selected proves whether it actually became ready.
            with self._lock:
                if serial == self._planning_serial:
                    self._planning_error = str(exc)

    def _change_preparation(self, enabled, timeout, preparation_id=None):
        deadline = time.monotonic() + self._timeout(timeout)
        if not self._api_commands.acquire(blocking=False):
            raise self._error("Another interaction command is in progress")
        try:
            self._wait_initialized(self._remaining(deadline))
            change_visual = True
            with self._lock:
                if not enabled and preparation_id is not None and preparation_id != self._preparation_id:
                    return self.snapshot()  # stale/foreign local release never disables a new producer
                if enabled and self._close_requested:
                    raise self._error("Vendor interaction transport is closing")
                if self._status["owns_session"] or self._pending_start or self._external_full_active:
                    raise self._error("Cannot change perception while a Full session is active or pending")
                if enabled and self._preparation_requests:
                    raise self._error("Previous perception request is still pending")
                if enabled and (self._preparation_owned or self._planning_task_owned):
                    return self.snapshot()
                if enabled and self._producer_active():
                    self._preparation_borrowed = True
                    change_visual = False  # borrow the visual producer, but still start planning perception
                if (not enabled and not self._preparation_owned and not self._preparation_requests
                        and not self._planning_task_owned):
                    return self.snapshot()
                if not enabled and not self._preparation_owned and not self._preparation_requests:
                    change_visual = False
                self._preparation_wanted = enabled
                self._preparation_error = None
                if enabled:
                    self._preparation_id = uuid.uuid4().hex
                    if change_visual:
                        self._preparation_borrowed = False
            if (self._planning_client is None
                    or not self._planning_client.wait_for_service(timeout_sec=self._remaining(deadline))):
                raise self._error("Vendor planning perception service is unavailable")
            if change_visual and (self._preparation_client is None
                    or not self._preparation_client.wait_for_service(timeout_sec=self._remaining(deadline))):
                raise self._error("Vendor perception preparation service is unavailable")
            # Dispatch both upstream activations before waiting for either one.
            # Their latency overlaps, and the existing warm-up window observes
            # the first processed cloud without adding a new fixed sleep.
            self._send_planning_task(
                self.PLANNING_TASK_FOLLOW if enabled else self.PLANNING_TASK_STANDBY)
            if not change_visual:
                return self.snapshot()
            serial, future = self._send_preparation(enabled)
            try:
                response = self._wait_future(future, self._remaining(deadline), "Perception preparation")
                # rclpy may wake the synchronous waiter before running an
                # earlier done callback.  Settle our local ownership state in
                # this call as well, so the HTTP response never claims success
                # while still returning pending=true/ready=false.
                self._on_preparation(serial, enabled, future)
                if not response.success:
                    raise RuntimeError(str(response.message) or "Vendor perception request rejected")
            except Exception as exc:
                with self._lock:
                    if enabled:
                        self._preparation_wanted = False
                    self._preparation_error = str(exc)
                if enabled:
                    try:
                        self._send_planning_task(self.PLANNING_TASK_STANDBY)
                    except Exception as cleanup_error:
                        with self._lock:
                            self._planning_error = str(cleanup_error)
                raise self._error(exc) from exc
            return self.snapshot()
        finally:
            self._api_commands.release()

    def _send_preparation(self, enabled):
        with self._lock:
            self._preparation_serial += 1
            serial = self._preparation_serial
            self._preparation_requests[serial] = enabled
        request = self._preparation_type.Request()
        request.data = enabled
        try:
            with self._ros_lock:
                future = self._preparation_client.call_async(request)
                future.add_done_callback(lambda item: self._on_preparation(serial, enabled, item))
            return serial, future
        except Exception:
            with self._lock:
                self._preparation_requests.pop(serial, None)
            raise

    def _on_preparation(self, serial, enabled, future):
        cleanup = False
        try:
            response = future.result()
            with self._lock:
                # Both the rclpy done callback and the synchronous API path
                # may arrive here.  Exactly one owns the state transition.
                if serial not in self._preparation_requests:
                    return
                self._preparation_requests.pop(serial, None)
                self._preparation_response = {"enabled": enabled, "success": bool(response.success), "message": str(response.message)}
                if response.success:
                    self._preparation_owned = enabled
                    cleanup = enabled and (not self._preparation_wanted or self._close_requested)
                else:
                    self._preparation_error = str(response.message) or "Vendor perception request rejected"
            # A timed-out enable can still start the producer later.  Disable
            # it before permitting a successor Full session or closing Context.
            if cleanup:
                self._send_preparation(False)
        except Exception as exc:
            with self._lock:
                self._preparation_requests.pop(serial, None)
                self._preparation_error = str(exc)
        self._finish_close_if_settled()

    def _cancel_async(self, handle):
        """Abandoned starts get a native Stop and exact owned-goal cancellation.

        A successful start result can leave the vendor session running.  Scoped
        cancellation alone therefore does not replace command=0 cleanup.
        """
        with self._lock:
            current = handle is self._start_handle
            generation = self._generation
            if current:
                self._stop_requested = True
                self._cleanup_pending = True
                self._execution_state = "stopping"
        if current:
            try:
                with self._ros_lock:
                    future = self._action.send_goal_async(self._new_goal(0))
                    future.add_done_callback(
                        lambda item: self._on_cleanup_response(generation, item))
            except Exception as exc:
                with self._lock:
                    self._cleanup_pending = False
                self._error(f"Abandoned interaction Stop could not be sent: {exc}")
        # The base method uses this exact handle, never cancel-all or a zero UUID.
        super()._cancel_async(handle)
        self._finish_close_if_settled()

    def _on_cleanup_response(self, generation, future):
        try:
            handle = future.result()
            if not handle.accepted:
                raise RuntimeError("Vendor rejected abandoned interaction Stop")
            with self._ros_lock:
                result_future = handle.get_result_async()
            result_future.add_done_callback(
                lambda item: self._on_cleanup_result(generation, item))
        except Exception as exc:
            with self._lock:
                if generation == self._generation:
                    self._cleanup_pending = False
            self._error(exc)
            self._finish_close_if_settled()

    def _on_cleanup_result(self, generation, future):
        self._on_stop_result(generation, future)
        try:
            response = future.result()
            if int(response.status) != 4 or int(response.result.result) != 1:
                self._error("Abandoned interaction Stop did not succeed")
        except Exception as exc:
            self._error(exc)
        finally:
            with self._lock:
                if generation == self._generation:
                    self._cleanup_pending = False
            self._finish_close_if_settled()

    def _finish_close_if_settled(self):
        with self._lock:
            if (self._close_requested and self._status["stop_confirmed"]
                    and not self._pending_start and not self._cleanup_pending
                    and not self._acceptance_outstanding and not self._preparation_requests
                    and not self._preparation_owned and not self._planning_task_owned):
                self._shutdown.set()

    def close(self):
        with self._lock:
            self._close_requested = True
            unsettled = self._pending_start or self._status["owns_session"]
        if unsettled:
            try:
                self.stop_interaction(timeout=2)
            except RuntimeError:
                # Retain the executor to observe a late acceptance and clean it
                # up. Returning stop_confirmed=false never promises a hard stop.
                pass
        with self._lock:
            preparation = (self._preparation_owned or self._planning_task_owned
                           or bool(self._preparation_requests))
            full_active = self._status["owns_session"] or self._pending_start
        if preparation and not full_active:
            try:
                self.stop_preparation(timeout=2)
            except RuntimeError:
                pass
        self._finish_close_if_settled()
        thread = self._thread
        if self._shutdown.is_set() and thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)
        return self.snapshot()

    def _run(self):
        """Private executor; startup only discovers endpoints and subscribes."""
        context = node = executor = None
        try:
            import rclpy
            from action_msgs.msg import GoalStatusArray
            from action_msgs.srv import CancelGoal
            from audio_track_msgs.action import StartAudioTrack
            from perception_msgs.srv import InformPerception
            from rclpy.action import ActionClient
            from rclpy.context import Context
            from rclpy.executors import SingleThreadedExecutor
            from rclpy.node import Node
            from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
            from rclpy.signals import SignalHandlerOptions
            from std_srvs.srv import SetBool
            from std_msgs.msg import Float32MultiArray, String
            from sensor_msgs.msg import PointCloud2
            from unique_identifier_msgs.msg import UUID
            context = Context()
            rclpy.init(args=[], context=context, signal_handler_options=SignalHandlerOptions.NO)
            node = Node(self.node_name, context=context)
            executor = SingleThreadedExecutor(context=context)
            executor.add_node(node)
            action = ActionClient(node, StartAudioTrack, self.ACTION_NAME)
            preparation = node.create_client(SetBool, self.PREPARATION_NAME)
            planning = node.create_client(InformPerception, self.PLANNING_PERCEPTION_NAME)
            cancel = node.create_client(CancelGoal, self.ACTION_NAME+"/_action/cancel_goal")
            qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE,
                             durability=DurabilityPolicy.TRANSIENT_LOCAL)
            def status(message):
                self._on_full_status(message)
                self._on_head_status(message)
            subscription = node.create_subscription(GoalStatusArray, self.ACTION_NAME+"/_action/status", status, qos)
            polar_subscription = node.create_subscription(String, "/audio_track/polar_target", self._on_polar_observed,
                QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT))
            follow_subscription = node.create_subscription(Float32MultiArray, "/vision/follow_detect_result",
                self._on_follow_observed, QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT))
            planning_cloud_subscription = node.create_subscription(
                PointCloud2, self.PLANNING_CLOUD_TOPIC, self._on_planning_cloud,
                QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT))
            with self._lock:
                self._action, self._action_type = action, StartAudioTrack
                self._preparation_client, self._preparation_type = preparation, SetBool
                self._planning_client, self._planning_type = planning, InformPerception
                self._cancel_client, self._cancel_type, self._uuid_type = cancel, CancelGoal, UUID
            self._initialized.set()
            while not self._shutdown.is_set() and context.ok():
                with self._ros_lock:
                    executor.spin_once(timeout_sec=.025)
                    self._observe_ready(action.server_is_ready(), True)
                self._shutdown.wait(.002)
            _ = subscription, polar_subscription, follow_subscription, planning_cloud_subscription
        except Exception as exc:
            LOG.exception("Vendor interaction ROS transport failed")
            self._error(f"{type(exc).__name__}: {exc}")
        finally:
            self._initialized.set()
            with self._lock:
                self._status["ready"] = False
                self._action = self._preparation_client = self._planning_client = self._cancel_client = None
            if executor is not None:
                executor.shutdown(timeout_sec=2)
            if node is not None:
                node.destroy_node()
            if context is not None:
                context.try_shutdown()
