"""Center the vendor-selected person with an independent yaw-only controller."""

import logging
import math
import threading
import time

from head_command import HeadCommandError


LOG = logging.getLogger("dashboard.approach.head_follow")
MAX_SAMPLE_AGE = .30
# Vendor follow normally supplies frames near 10 Hz. Leave room for frame jitter
# while still coalescing bursts of queued messages.
MIN_COMMAND_INTERVAL = .05
IMAGE_CENTER_DEADBAND = .035
YAW_GAIN = 100.0


class ApproachHeadFollow:
    def __init__(self, context, head_sample, head_move, *, pitch_feedback_offset_deg,
                 clock=time.monotonic):
        self.context, self.head_sample, self.head_move = context, head_sample, head_move
        self.pitch_feedback_offset_deg = pitch_feedback_offset_deg
        self.clock = clock
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.thread = None
        self.latest = (0., None)
        self.operation_id = self.track_id = None
        self.last_command_at = -math.inf
        self.last_yaw = self.pitch_command = None
        self.command_count = 0
        self.clipped_boxes = 0
        self.rejected_boxes = 0

    def observe(self, data):
        """Accept the current vendor Float32MultiArray without IO or a queue."""
        received = self.clock()
        target = None
        clipped = False
        if len(data) == 11:
            identifier, x1, y1, x2, y2 = data[:5]
            if (math.isfinite(identifier) and identifier >= 0 and identifier == int(identifier)
                    and all(math.isfinite(value) for value in (x1, y1, x2, y2))):
                # FollowDectector normalizes the tracker rectangle without clipping it.
                left, right = max(0., x1), min(1., x2)
                if left < right and max(0., y1) < min(1., y2):
                    target = (int(identifier), (left + right) * .5)
                    clipped = x1 < 0 or x2 > 1 or y1 < 0 or y2 > 1
        with self.lock:
            if len(data) == 11 and target is None:
                self.rejected_boxes += 1
            if clipped:
                self.clipped_boxes += 1
            self.latest = received, target
            self.wake.set()

    def snapshot(self):
        with self.lock:
            received, target = self.latest
            return {"topic": "/vision/follow_detect_result", "operation_id": self.operation_id,
                    "locked_track_id": self.track_id, "observed_track_id": target[0] if target else None,
                    "observed_center_x": target[1] if target else None,
                    "observed_age_ms": (self.clock()-received)*1000 if received else None,
                    "last_command_yaw_deg": self.last_yaw, "command_count": self.command_count,
                    "clipped_boxes": self.clipped_boxes, "rejected_boxes": self.rejected_boxes}

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.closed.clear()
        self.thread = threading.Thread(target=self._run, name="m1-approach-head-follow", daemon=True)
        self.thread.start()

    def close(self):
        self.closed.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join(timeout=.5)

    def _run(self):
        while not self.closed.is_set():
            self.wake.wait()
            self.wake.clear()
            if self.closed.is_set():
                return
            try:
                self.tick()
            except Exception:
                LOG.exception("Independent approach head tracking failed")

    def tick(self):
        context = self.context()
        if context is None:
            return
        operation_id, created, phase = context
        now = self.clock()
        with self.lock:
            if operation_id != self.operation_id:
                self.operation_id, self.track_id = operation_id, None
                self.last_yaw = self.pitch_command = None
                self.last_command_at = -math.inf
                self.command_count = 0
            received, target = self.latest
            if target is None or received < created or now - received > MAX_SAMPLE_AGE:
                return
            identifier, center = target
            if self.track_id is None:
                self.track_id = identifier
            if (phase != "approaching" or identifier != self.track_id
                    or now - self.last_command_at < MIN_COMMAND_INTERVAL):
                return

        error = .5 - center  # Image-left is positive in the installed yaw convention.
        if abs(error) <= IMAGE_CENTER_DEADBAND:
            return
        pose = self.head_sample()
        if not pose or not 0 <= self.clock()-pose["received_mono"] <= MAX_SAMPLE_AGE:
            return
        yaw, pitch = pose["yaw_deg"], pose["pitch_deg"]
        # The vendor position controller can retarget an angle in flight.
        # Send the current centering goal instead of a series of short stops.
        desired = max(-38., min(38., yaw + error * YAW_GAIN))
        if abs(desired-yaw) < 1 or (self.last_yaw is not None and abs(desired-self.last_yaw) < 1):
            return
        # The installed vendor converter uses inverted hardware pitch feedback.
        pitch_command = self.pitch_command
        if pitch_command is None:
            pitch_command = -pitch - self.pitch_feedback_offset_deg
        if not -33 <= pitch_command <= 38:
            return

        def cancelled():
            if self.closed.is_set() or self.context() != context:
                return True
            with self.lock:
                latest_received, latest = self.latest
            return (latest is None or latest[0] != identifier
                    or abs(.5 - latest[1]) <= IMAGE_CENTER_DEADBAND or (.5 - latest[1]) * error <= 0
                    or self.clock() - received > MAX_SAMPLE_AGE
                    or self.clock() - latest_received > MAX_SAMPLE_AGE)

        try:
            self.head_move(yaw=desired, pitch=pitch_command, timeout=.08, cancelled=cancelled,
                           actor="approach_visual_follow")
        except HeadCommandError as error:
            if error.code not in ("head_command_cancelled", "head_command_timeout"):
                LOG.warning("Approach head command failed: %s", error)
            return
        with self.lock:
            self.last_yaw, self.pitch_command = desired, pitch_command
            self.last_command_at = self.clock()
            self.command_count += 1
