"""Serial execution of several already-supported Dashboard motion commands."""

import copy
import threading
import time
import uuid


FINAL_PHASES = {
    "completed", "timed_out", "vendor_rejected", "connection_failed",
    "state_mismatch", "cancelled", "failed",
}


class MotionSequenceController:
    def __init__(self, execute, motion_status, poll_seconds=0.1):
        self._execute = execute
        self._motion_status = motion_status
        self._poll_seconds = poll_seconds
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._sequence = None
        self._thread = None

    def start(self, steps, reason=None, actor="unknown", control_epoch=None,
              client_request_id=None):
        with self._lock:
            if self._sequence and self._sequence.get("state") == "running":
                raise RuntimeError("a motion sequence is already in progress")
            sequence_id = str(uuid.uuid4())
            self._cancel = threading.Event()
            self._sequence = {
                "accepted": True,
                "sequence_id": sequence_id,
                "operation_id": sequence_id,
                "client_request_id": client_request_id,
                "state": "running",
                "phase": "running",
                "completion_confirmed": False,
                "reason": reason,
                "current_step_index": None,
                "started_at": time.time(),
                "completed_at": None,
                "error": None,
                "steps": [
                    {
                        "index": index,
                        "action_id": step["action_id"],
                        "reason": step.get("reason"),
                        "duration_ms": step.get("duration_ms"),
                        "state": "pending",
                        "operation_id": None,
                        "phase": None,
                    }
                    for index, step in enumerate(steps)
                ],
            }
            self._thread = threading.Thread(
                target=self._run,
                args=(copy.deepcopy(steps), actor, control_epoch, sequence_id),
                name=f"motion-sequence-{sequence_id[:8]}",
                daemon=True,
            )
            self._thread.start()
            return self.snapshot()

    def snapshot(self, sequence_id=None):
        with self._lock:
            if not self._sequence:
                return {"available": False, "state": "idle"}
            if sequence_id and self._sequence.get("sequence_id") != sequence_id:
                return {"available": False, "state": "not_found", "sequence_id": sequence_id}
            return copy.deepcopy(self._sequence)

    def active(self):
        with self._lock:
            return bool(self._sequence and self._sequence.get("state") == "running")

    def cancel(self, reason="operator stop"):
        self._cancel.set()
        with self._lock:
            if not self._sequence or self._sequence.get("state") != "running":
                return self.snapshot()
            self._finish_locked("cancelled", {
                "code": "sequence_cancelled", "message": reason,
            })
            return self.snapshot()

    def close(self):
        self.cancel("dashboard shutdown")
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=1.0)

    def _run(self, steps, actor, control_epoch, sequence_id):
        try:
            for index, step in enumerate(steps):
                if self._cancel.is_set():
                    return
                with self._lock:
                    if not self._is_current_locked(sequence_id):
                        return
                    self._sequence["current_step_index"] = index
                    self._sequence["steps"][index]["state"] = "starting"

                result = self._execute(step, actor, control_epoch, sequence_id, index)
                if not result.get("accepted"):
                    self._fail(sequence_id, index, result.get("error") or {
                        "code": "step_rejected", "message": "motion step was rejected",
                    })
                    return
                operation_id = result.get("operation_id") or result.get("request_id")
                with self._lock:
                    if not self._is_current_locked(sequence_id):
                        return
                    item = self._sequence["steps"][index]
                    item.update({"state": "running", "operation_id": operation_id,
                                 "phase": result.get("phase")})

                while not self._cancel.wait(self._poll_seconds):
                    status = self._motion_status()
                    command = status.get("command") or {}
                    if command.get("request_id") != operation_id:
                        self._fail(sequence_id, index, {
                            "code": "step_state_lost",
                            "message": "current motion no longer matches the sequence step",
                        })
                        return
                    phase = command.get("phase")
                    with self._lock:
                        if not self._is_current_locked(sequence_id):
                            return
                        self._sequence["steps"][index]["phase"] = phase
                    if phase not in FINAL_PHASES:
                        continue
                    if phase != "completed":
                        self._fail(sequence_id, index, command.get("error") or {
                            "code": phase or "step_failed",
                            "message": f"motion step ended in {phase or 'an unknown phase'}",
                        })
                        return
                    with self._lock:
                        if not self._is_current_locked(sequence_id):
                            return
                        self._sequence["steps"][index]["state"] = "completed"
                    break
                else:
                    return

            with self._lock:
                if self._is_current_locked(sequence_id):
                    self._finish_locked("completed")
        except Exception as error:
            self._fail(sequence_id, self._current_index(sequence_id), {
                "code": getattr(error, "code", "sequence_failed"),
                "message": str(error),
            })

    def _current_index(self, sequence_id):
        with self._lock:
            if not self._is_current_locked(sequence_id):
                return None
            return self._sequence.get("current_step_index")

    def _fail(self, sequence_id, index, error):
        with self._lock:
            if not self._is_current_locked(sequence_id):
                return
            if index is not None:
                self._sequence["steps"][index]["state"] = "failed"
            self._finish_locked("failed", error)

    def _is_current_locked(self, sequence_id):
        return (self._sequence and self._sequence.get("sequence_id") == sequence_id
                and self._sequence.get("state") == "running")

    def _finish_locked(self, state, error=None):
        self._sequence["state"] = state
        self._sequence["phase"] = state
        self._sequence["completion_confirmed"] = state == "completed"
        self._sequence["completed_at"] = time.time()
        self._sequence["error"] = error

