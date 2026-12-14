"""Leased LCD expression ownership, separate from the audio and motion paths."""
import logging
import threading
import time


LOG = logging.getLogger("dashboard.expression")
EMOTIONS = {"neutral": 0, "warm": 46, "happy": 39, "excited": 48,
            "confused": 51, "caring": 47, "wink": 29, "love": 47,
            "laugh": 33, "sad": 40, "angry": 41, "surprised": 45, "reject": 38}
STATES = {"idle", "listening", "thinking", "speaking", "sleeping", "offline"}
# Manufacturer fault/fall/OTA/low-power animations retain display ownership
# until the manufacturer publishes an exit or another normal expression.
SYSTEM_EXPRESSIONS = {53, 54, 56, 57, 60, 61, 63, 64}


class ExpressionController:
    def __init__(self, publish, clock=time.monotonic):
        self.publish = publish
        self.clock = clock
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.session_id = None
        self.retired_sessions = []
        self.sequence = -1
        self.turn_id = None
        self.state = "offline"
        self.emotion = "neutral"
        self.intensity = 0.0
        self.emotion_until = 0.0
        self.lease_until = 0.0
        self.vendor_until = 0.0
        self.system_expression = None
        self.observed_index = None
        self.sent_index = None
        self.last_sent_at = 0.0
        self.last_error = None
        self.publish_count = 0
        self.released = True

    def start(self):
        self.thread = threading.Thread(target=self._run, name="lcd-expression", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if hasattr(self, "thread"):
            self.thread.join(timeout=2)

    def update(self, payload):
        state, emotion = payload.get("state"), payload.get("emotion", "neutral")
        intensity = payload.get("intensity", 0)
        remaining = payload.get("emotion_remaining_ms", 0)
        lease = payload.get("lease_ms", 6000)
        sequence = payload.get("sequence")
        session = payload.get("session_id")
        if (state not in STATES or emotion not in EMOTIONS
                or not isinstance(session, str) or not 1 <= len(session) <= 128
                or type(sequence) is not int or sequence < 0
                or type(intensity) not in (int, float) or not 0 <= intensity <= 1
                or type(remaining) not in (int, float) or not 0 <= remaining <= 15000
                or type(lease) is not int or not 500 <= lease <= 6000):
            raise ValueError("Invalid expression state, emotion, sequence, intensity or lease")
        with self.lock:
            if session in self.retired_sessions:
                return {"accepted": False, "reason": "retired_session"}
            if session == self.session_id and sequence <= self.sequence:
                return {"accepted": False, "reason": "stale_sequence"}
            if self.session_id and session != self.session_id:
                self.retired_sessions = (self.retired_sessions + [self.session_id])[-16:]
            now = self.clock()
            self.session_id, self.sequence = session, sequence
            self.turn_id = payload.get("turn_id")
            self.state, self.emotion, self.intensity = state, emotion, intensity
            self.emotion_until = now + remaining / 1000
            self.lease_until = now + lease / 1000
            self.released = False
        return {"accepted": True, "queued": True, "completion_confirmed": False}

    def observe(self, index):
        with self.lock:
            self.observed_index = int(index)
            if index == self.sent_index:
                return
            self.system_expression = index if index in SYSTEM_EXPRESSIONS else None
            self.vendor_until = self.clock() + 2.0

    def _desired(self, now):
        if self.state == "thinking":
            return 43
        if self.state == "sleeping":
            return 2
        if self.state == "listening":
            return 0
        if now < self.emotion_until:
            if self.emotion == "excited" and self.intensity < 0.5:
                return 39
            return EMOTIONS[self.emotion]
        return 0

    def tick(self):
        with self.lock:
            now = self.clock()
            if self.system_expression is not None or now < self.vendor_until:
                return
            active = now < self.lease_until and self.state != "offline"
            if not active:
                if self.released:
                    return
                # Restore only an expression still owned by this controller.
                if self.observed_index != self.sent_index:
                    self.released = True
                    return
                target = 0
            else:
                target = self._desired(now)
            if target == self.sent_index and self.observed_index == target:
                self.released = not active
                return
            if now - self.last_sent_at < 0.25:
                return
            previous = self.sent_index
            self.sent_index = target  # Set before publishing so own echoes are ignored.
            try:
                self.publish(target)
            except Exception as error:
                self.sent_index = previous
                self.last_error = str(error)
                self.last_sent_at = now
                return
            self.last_sent_at = now
            self.last_error = None
            self.publish_count += 1
            self.released = not active

    def status(self):
        with self.lock:
            now = self.clock()
            return {
                "state": self.state if now < self.lease_until else "offline",
                "emotion": self.emotion if now < self.emotion_until else "neutral",
                "intensity": self.intensity if now < self.emotion_until else 0,
                "turn_id": self.turn_id,
                "requested_index": self._desired(now),
                "last_published_index": self.sent_index,
                "observed_index": self.observed_index,
                "completion_confirmed": False,
                "vendor_override": self.system_expression is not None or now < self.vendor_until,
                "system_expression": self.system_expression,
                "publish_count": self.publish_count,
                "last_error": self.last_error,
            }

    def _run(self):
        while not self.stop_event.wait(0.05):
            try:
                self.tick()
            except Exception:
                LOG.exception("Expression worker failed")
