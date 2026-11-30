"""Bounded positions through the manufacturer's high-level head converter.

Protocol evidence: vendor API readme section Head Control documents
ControlHeadMotion in 0.1 degrees. The running wbc_ctrl_plugin subscribes to it,
applies limits/calibration and produces ControlHeadControl for the MCU. Its
head_ctrl_callback multiplies angle fields by ten, but scales speed separately.
Vendor HeadReady and AudioLocationHeadControl publish [yaw01, 0, 100, 100].
Thus 100 below is a vendor raw speed, not a claimed degrees-per-second value.

OpenAPI head.control has not been established as a BusinessAppReq instruction
on this firmware. Do not send the cloud JSON to that topic or bypass WBC with
direct MCU angles. Publishing is never evidence that a requested pose arrived.
"""
from __future__ import annotations

import math
import threading
import time
import uuid


TOPIC = "/ControlHeadMotion_topic"


class HeadCommandError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class HeadCommand:
    """Publish one bounded head position, leaving pose confirmation to the owner.

    ``publisher(data)`` may be supplied by the existing ROS collector; it must
    publish only to TOPIC and reject a missing subscriber. Without it a private
    ROS publisher is initialized on the first move. ``submission_lock`` should
    be the controller's stop/epoch lock. The final cancellation check and actual
    publish share that lock, so a queued move cannot overtake an already issued
    stop. No worker is left behind after timeout/cancellation.
    """
    def __init__(self, audit, *, publisher=None, ready=None, submission_lock=None,
                 clock=time.monotonic):
        self.audit, self.clock = audit, clock
        self._publisher, self._ready = publisher, ready
        self._backend = None
        self._commands = threading.Lock()
        self._submission_lock = submission_lock or threading.RLock()
        self._closed = False

    def _check(self, deadline, cancelled):
        if self._closed:
            raise HeadCommandError("head_command_closed", "Head command transport is closed")
        if cancelled():
            raise HeadCommandError("head_command_cancelled", "Head command was cancelled before publication")
        if self.clock() >= deadline:
            raise HeadCommandError("head_command_timeout", "Head command publication deadline expired")

    def _initialize(self):
        if self._publisher is None:
            self._backend = _RosHeadPublisher()
            self._publisher = self._backend.publish
            self._ready = self._backend.ready

    def start(self):
        """Create the publisher during service startup; never send a position.

        DDS discovery may take several seconds on this robot. Starting early
        lets it converge while other services initialize, rather than spending
        the bounded first-move budget discovering the existing WBC subscriber.
        """
        with self._commands:
            if self._closed:
                raise HeadCommandError("head_command_closed", "Head command transport is closed")
            self._initialize()

    def move(self, yaw, pitch, timeout=2., cancelled=None, actor="caller_head_search"):
        cancelled = cancelled or (lambda: False)
        request_id = uuid.uuid4().hex
        record = {"request_id": request_id, "actor": str(actor), "topic": TOPIC,
                  "target_yaw_deg": yaw, "target_pitch_deg": pitch,
                  "completion_confirmed": False, "physical_completion_confirmed": False}
        acquired = False
        try:
            # Limits are the documented OpenAPI envelope, not servo raw limits.
            if not _finite(yaw) or not -38 <= yaw <= 38:
                raise HeadCommandError("invalid_head_yaw", "Head yaw must be within -38 to 38 degrees")
            if not _finite(pitch) or not -33 <= pitch <= 38:
                raise HeadCommandError("invalid_head_pitch", "Head pitch must be within -33 to 38 degrees")
            if not _finite(timeout) or not 0 < timeout <= 5:
                raise HeadCommandError("invalid_head_timeout", "Head publication timeout must be within 0 to 5 seconds")
            deadline = self.clock() + timeout
            data = [int(round(yaw * 10)), int(round(pitch * 10)), 100, 100]
            record.update(data=data, speed_unit="vendor_raw", submitted=False)
            while not acquired:
                self._check(deadline, cancelled)
                acquired = self._commands.acquire(timeout=min(.05, max(0., deadline-self.clock())))
            self._check(deadline, cancelled)
            self._initialize()
            while self._ready is not None and not self._ready():
                self._check(deadline, cancelled)
                if self._backend is not None:
                    self._backend.poll(min(.05, max(0., deadline-self.clock())))
                else:
                    time.sleep(min(.05, max(0., deadline-self.clock())))
            # Do not wait indefinitely behind a concurrent stop operation.
            locked = False
            try:
                while not locked:
                    self._check(deadline, cancelled)
                    locked = self._submission_lock.acquire(timeout=min(.05, max(0., deadline-self.clock())))
                self._check(deadline, cancelled)
                self.audit.write({**record, "event": "head_command_request"})
                self._publisher(data)
                result = {**record, "submitted": True, "accepted": True,
                          "acceptance_scope": "ros_publish_only", "submitted_mono": self.clock()}
                self.audit.write({**result, "event": "head_command_submitted"})
                return result
            finally:
                if locked:
                    self._submission_lock.release()
        except Exception as error:
            self.audit.write({**record, "event": "head_command_rejected", "accepted": False,
                              "reason": getattr(error, "code", "head_command_transport_error"),
                              "error": str(error)})
            raise
        finally:
            if acquired:
                self._commands.release()

    def close(self):
        self._closed = True
        with self._commands:
            if self._backend is not None:
                self._backend.close()
                self._backend = None


class _RosHeadPublisher:
    def __init__(self):
        import rclpy
        from rclpy.context import Context
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy
        from std_msgs.msg import Int16MultiArray

        self.context = Context()
        self.node = self.executor = None
        try:
            rclpy.init(context=self.context)
            self.node = rclpy.create_node("dashboard_head_command_" + uuid.uuid4().hex[:8], context=self.context)
            self.executor = SingleThreadedExecutor(context=self.context)
            self.executor.add_node(self.node)
            self.message_type = Int16MultiArray
            self.publisher = self.node.create_publisher(Int16MultiArray, TOPIC,
                QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                           durability=DurabilityPolicy.VOLATILE))
        except Exception:
            self.close()
            raise

    def ready(self):
        return self.publisher.get_subscription_count() > 0

    def poll(self, timeout):
        self.executor.spin_once(timeout_sec=timeout)

    def publish(self, data):
        if not self.ready():
            raise HeadCommandError("head_converter_unavailable", "Vendor head converter has no subscriber")
        message = self.message_type()
        message.data = data
        self.publisher.publish(message)

    def close(self):
        if self.node is not None:
            if self.executor is not None:
                self.executor.remove_node(self.node)
            self.node.destroy_node()
            self.node = None
        if self.executor is not None:
            self.executor.shutdown(timeout_sec=.2)
            self.executor = None
        self.context.try_shutdown()
