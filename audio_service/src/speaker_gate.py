"""Per-stream audio gate for the selected speaker.

The speaker recognizer and ``/ws/audio/input`` consume the same sequenced
20 ms frames.  Dialogue admission is decided only from the 512 ms localized
speaker windows.  End-of-turn identity results remain available to enrollment
and diagnostics, but never hold or release dialogue audio.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional


class TargetSpeakerStreamGate:
    """Hold and selectively release frames for one configured speaker."""

    def __init__(
        self,
        target_provider: Callable[[], Optional[str]],
        *,
        frame_ms: int = 20,
        pre_roll_ms: int = 300,
        max_audio_ms: int = 12_000,
        candidate_timeout_ms: int = 800,
        on_outcome: Callable[[str], None] = lambda _outcome: None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.target_provider = target_provider
        self.frame_ms = max(1, int(frame_ms))
        self.candidate_timeout_s = max(
            self.frame_ms, int(candidate_timeout_ms)
        ) / 1000
        self.on_outcome = on_outcome
        self.clock = clock
        self.recent: Deque[Any] = deque(
            maxlen=max(4, int(pre_roll_ms) // self.frame_ms + 10)
        )
        self.max_held_frames = max(
            self.recent.maxlen,
            (int(max_audio_ms) + int(pre_roll_ms) + 2_000) // self.frame_ms,
        )
        self.target_id: Optional[str] = None
        self.turn: Optional[Dict[str, Any]] = None
        self.pending_candidate: Optional[Dict[str, Any]] = None
        self._sync_target()

    @property
    def enabled(self) -> bool:
        self._sync_target()
        return self.target_id is not None

    def accept_frame(self, frame: Any) -> List[Any]:
        """Return frames that may be sent to the dialogue audio stream."""
        self._sync_target()
        if self.target_id is None:
            return [frame]

        if self.turn is None:
            self.recent.append(frame)
            return [_SilentFrame(frame)]

        sequence = getattr(frame, "sequence", None)
        if isinstance(sequence, int) and sequence < self.turn["start_sequence"]:
            return []
        last_confirmed_at = self.turn.get("last_confirmed_at")
        if (self.turn["forwarding"] and last_confirmed_at is not None
                and self.clock() - last_confirmed_at > self.candidate_timeout_s):
            self._close_forwarding("localized_confirmation_timeout")
        if self.turn["forwarding"]:
            return [frame]
        held = self.turn["held"]
        if not held or getattr(held[-1], "sequence", None) != sequence:
            held.append(frame)
        if len(held) > self.max_held_frames:
            self.on_outcome("buffer_overflow")
            self._reset_turn()
        return [_SilentFrame(frame)]

    def observe(self, event: Dict[str, Any]) -> List[Any]:
        """Apply a speaker event and return newly released buffered frames."""
        self._sync_target()
        if self.target_id is None or not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "speaker.turn.started":
            return self._start_turn(event)
        if kind == "speaker.identity.localized_candidate" and self.turn is None:
            if (event.get("status") == "candidate"
                    and event.get("speaker_id") == self.target_id):
                self.pending_candidate = dict(event)
            return []
        if self.turn is None:
            return []

        if kind == "speaker.identity.localized_candidate":
            return self._localized_candidate(event)
        if kind == "speaker.turn.ended" and event.get("speaker_turn_id") == self.turn["id"]:
            if self.turn["forwarding"]:
                self._reset_turn()
            elif self.turn["approved"]:
                self.turn["ended"] = True
                return self._release_approved_turn()
            else:
                self.on_outcome("localized_window_rejected")
                self._reset_turn()
            return []
        # In particular, speaker.identity.provisional and the end-of-turn
        # speaker.identity result are intentionally ignored.  They may still
        # feed learning and diagnostics, but cannot affect live dialogue.
        return []

    def _sync_target(self) -> None:
        value = self.target_provider()
        target = str(value).strip() if value is not None else ""
        target = target or None
        if target == self.target_id:
            return
        self.target_id = target
        self.recent.clear()
        self.pending_candidate = None
        self._reset_turn()

    def _start_turn(self, event: Dict[str, Any]) -> List[Any]:
        turn_id = str(event.get("speaker_turn_id") or "").strip()
        start_sequence = event.get("audio_start_sequence")
        if not turn_id or not isinstance(start_sequence, int):
            return []
        if self.turn is not None:
            self.on_outcome("superseded_rejected")
        held = [frame for frame in self.recent
                if getattr(frame, "sequence", -1) >= start_sequence]
        self.recent.clear()
        self.turn = {
            "id": turn_id,
            "start_sequence": start_sequence,
            "start_captured_mono": event.get("audio_start_captured_mono"),
            "held": held,
            "forwarding": False,
            "approved": False,
            "ended": False,
            "last_candidate_end": None,
            "last_confirmed_at": None,
        }
        pending = self.pending_candidate
        self.pending_candidate = None
        return self._localized_candidate(pending) if pending is not None else []

    def _localized_candidate(self, event: Dict[str, Any]) -> List[Any]:
        event_end = _finite(event.get("audio_end_captured_mono"))
        turn_start = _finite(self.turn.get("start_captured_mono"))
        if event_end is not None and turn_start is not None and event_end < turn_start:
            return []

        last_candidate_end = self.turn.get("last_candidate_end")
        if (event_end is not None and last_candidate_end is not None
                and event_end <= last_candidate_end):
            return []
        if event_end is not None:
            self.turn["last_candidate_end"] = event_end

        matches = (
            event.get("status") == "candidate"
            and event.get("speaker_id") == self.target_id
        )
        if not matches:
            if self.turn["forwarding"]:
                self._close_forwarding("localized_window_revoked")
            return []

        self.turn["last_confirmed_at"] = self.clock()
        if self.turn["forwarding"]:
            return []

        # A turn can contain adjacent speakers when the local VAD sees no long
        # enough pause.  Admit only audio covered by the target's successful
        # 512 ms identity window; never replay earlier unknown-speaker audio.
        event_start = _finite(event.get("audio_start_captured_mono"))
        if event_start is not None:
            floor_ns = int(event_start * 1_000_000_000)
            ceiling_ns = (
                int(event_end * 1_000_000_000)
                if event_end is not None else None
            )
            filtered = [
                frame for frame in self.turn["held"]
                if getattr(frame, "captured_at_ns", floor_ns) >= floor_ns
                and (ceiling_ns is None
                     or getattr(frame, "captured_at_ns", ceiling_ns) <= ceiling_ns)
            ]
            self.turn["held"] = filtered
        self.turn["approved"] = True
        return self._allow("target_allowed_localized")

    def _close_forwarding(self, outcome: str) -> None:
        if self.turn is None:
            return
        self.turn["forwarding"] = False
        self.turn["approved"] = False
        self.turn["last_confirmed_at"] = None
        self.turn["held"].clear()
        self.on_outcome(outcome)

    def _allow(self, outcome: str) -> List[Any]:
        if self.turn["forwarding"]:
            return []
        return self._release_approved_turn(outcome)

    def _release_approved_turn(
        self, outcome: Optional[str] = "target_allowed_localized"
    ) -> List[Any]:
        if self.turn is None or not self.turn["approved"]:
            return []
        self.turn["forwarding"] = True
        released = list(self.turn["held"])
        self.turn["held"].clear()
        if outcome is not None:
            self.on_outcome(outcome)
        if self.turn["ended"]:
            self._reset_turn()
        return released

    def _reset_turn(self) -> None:
        self.turn = None


class _SilentFrame:
    """Audio-frame proxy that preserves timing while replacing PCM with zeroes."""

    __slots__ = ("_source", "pcm")

    def __init__(self, source: Any):
        self._source = source
        self.pcm = b"\x00" * len(source.pcm)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)


def _finite(value: Any) -> Optional[float]:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    return parsed
