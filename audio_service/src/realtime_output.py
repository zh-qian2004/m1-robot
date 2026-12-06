"""Realtime PCM WebSocket playback service."""
from __future__ import annotations

import asyncio
import audioop
import logging
import struct
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from typing import Any, Dict, Optional

from anyio import CancelScope
from fastapi import WebSocket, WebSocketDisconnect

from playback_arbiter import PRIORITY_REALTIME, PlaybackArbiter, PlaybackLease
from state import ServiceError, redact_secret

LOG = logging.getLogger(__name__)


class Pcm24kMonoTo48kStereo:
    """Incremental C-backed 2x resampler, invariant to WebSocket chunking.

    ``audioop`` is part of the robot's pinned Python 3.10 runtime and performs
    both resampling and channel duplication in C.  The previous per-sample
    Python loop could monopolise the FastAPI event loop while realtime output
    was arriving, starving ``/ws/audio/input`` and dropping the microphone
    frames needed for barge-in.
    """

    def __init__(self):
        self._byte_residual = b""
        self._rate_state = None
        self._last_sample: Optional[int] = None
        self.input_bytes = 0
        self.output_bytes = 0

    @property
    def buffered_input_bytes(self) -> int:
        return len(self._byte_residual) + (2 if self._last_sample is not None else 0)

    def feed(self, payload: bytes) -> bytes:
        self.input_bytes += len(payload)
        data = self._byte_residual + bytes(payload)
        aligned = len(data) & ~1
        self._byte_residual = data[aligned:]
        if not aligned:
            return b""
        pcm = data[:aligned]
        self._last_sample = struct.unpack_from("<h", pcm, aligned - 2)[0]
        resampled, self._rate_state = audioop.ratecv(
            pcm, 2, 1, 24_000, 48_000, self._rate_state
        )
        result = audioop.tostereo(resampled, 2, 1, 1)
        self.output_bytes += len(result)
        return result

    def finish(self) -> bytes:
        if self._byte_residual:
            raise ServiceError(
                "pcm_frame_incomplete",
                "PCM 流以不完整的 16-bit sample 结束",
                400,
                {"residual_bytes": len(self._byte_residual)},
            )
        if self._last_sample is None:
            return b""
        # ratecv already emitted the final source sample once. Duplicate that
        # frame once more to preserve the historical exact 2x output length.
        result = struct.pack("<hh", self._last_sample, self._last_sample)
        self._last_sample = None
        self._rate_state = None
        self.output_bytes += len(result)
        return result


class _PlaybackBuffer:
    """Byte-bounded handoff from the WebSocket receiver to the PCM worker."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.condition = threading.Condition()
        self.stopped = threading.Event()
        self.space = asyncio.Event()
        self.waiting_for_space = False
        self.chunks: deque[bytes] = deque()
        self.ended = False

    def finish(self) -> None:
        with self.condition:
            self.ended = True
            self.condition.notify()

    def cancel(self) -> None:
        self.stopped.set()
        with self.condition:
            self.condition.notify_all()
        self.space.set()


class RealtimeOutputService:
    VERSION = "1.4.0"

    def __init__(
        self,
        config: Dict[str, Any],
        publisher: Any,
        arbiter: PlaybackArbiter,
        echo_reference: Optional[Any] = None,
    ):
        self.config = config or {}
        output = self.config.get("output", {})
        queue = self.config.get("queue", {})
        self.publisher = publisher
        self.arbiter = arbiter
        self.echo_reference = echo_reference
        self.idle_timeout = max(0.1, float(output.get("idle_timeout_seconds", 5.0)))
        self.max_stream_seconds = max(0.1, float(output.get("max_stream_seconds", 300.0)))
        self.buffer_limit_bytes = max(7680, int(output.get("buffer_limit_bytes", 384000)))
        self.chunk_ms = max(5.0, float(output.get("chunk_ms", 20.0)))
        self.chunk_bytes = int(48000 * self.chunk_ms / 1000.0) * 4
        self.lead_chunks = max(0, int(output.get("publish_lead_chunks", 2)))
        requested_startup_chunks = max(
            1, int(output.get("startup_buffer_chunks", self.lead_chunks + 1)),
        )
        # The receiver applies the byte limit before enqueueing.  Waiting for
        # more startup chunks than the buffer can hold deadlocks the receiver
        # and player under a deliberately small backpressure budget.
        buffer_chunk_capacity = max(1, self.buffer_limit_bytes // max(self.chunk_bytes, 1))
        self.startup_buffer_chunks = min(requested_startup_chunks, buffer_chunk_capacity)
        self.start_timeout = max(0.1, float(output.get("start_timeout_seconds", 5.0)))
        self.prepare_timeout = max(
            self.start_timeout,
            float(output.get("prepare_timeout_seconds", 60.0)),
        )
        self.drain_seconds = max(0.0, float(output.get("playback_drain_seconds", queue.get("playback_drain_seconds", 0.4))))
        self._active: Optional[Dict[str, Any]] = None
        self._active_lock = asyncio.Lock()
        self._stopping = False
        self._publish_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="realtime-pcm-publisher",
        )
        self._recent: deque = deque(maxlen=max(5, int(output.get("recent_events", 20))))
        self.counters = {
            "started": 0,
            "completed": 0,
            "cancelled": 0,
            "failed": 0,
            "received_packets": 0,
            "received_bytes": 0,
            "converted_bytes": 0,
            "published_packets": 0,
            "published_bytes": 0,
            "backpressure_waits": 0,
            "publish_calls": 0,
            "publish_call_ms_total": 0.0,
            "publish_call_ms_max": 0.0,
            "schedule_late_events": 0,
            "schedule_late_ms_max": 0.0,
        }
        for name in ("publish_worker_wait", "ros_publish", "echo_reference"):
            self.counters[f"{name}_ms_total"] = 0.0
            self.counters[f"{name}_ms_max"] = 0.0

    async def stop(self) -> None:
        self._stopping = True
        active = self._active
        if active is not None:
            active["cancel"].set()
            active["buffer"].cancel()
        await asyncio.to_thread(self._publish_executor.shutdown, wait=True, cancel_futures=True)
        if self.echo_reference is not None:
            self.echo_reference.close()

    async def cancel(
        self,
        *,
        stream_id: Optional[str] = None,
        response_id: Optional[str] = None,
        reason: str = "external_cancel",
    ) -> Dict[str, Any]:
        """Cancel the active stream without waiting behind buffered PCM frames."""
        requested_stream = str(stream_id or "").strip()
        requested_response = str(response_id or "").strip()
        cancel_reason = str(reason or "external_cancel").strip()[:128] or "external_cancel"
        async with self._active_lock:
            active = self._active
            if active is None:
                return {"ok": True, "accepted": False, "reason": "no_active_stream"}
            if requested_stream and requested_stream != active["stream_id"]:
                return {"ok": True, "accepted": False, "reason": "stream_mismatch"}
            if requested_response and requested_response != active["response_id"]:
                return {"ok": True, "accepted": False, "reason": "response_mismatch"}
            active["cancel_reason"] = cancel_reason
            active["cancel"].set()
            active["buffer"].cancel()
        LOG.info(
            "实时输出收到独立取消 stream=%s response=%s reason=%s",
            active["stream_id"], active["response_id"], cancel_reason,
        )
        return {
            "ok": True,
            "accepted": True,
            "stream_id": active["stream_id"],
            "response_id": active["response_id"],
            "reason": cancel_reason,
        }

    async def handle(self, websocket: WebSocket) -> None:
        await websocket.accept()
        lease: Optional[PlaybackLease] = None
        active: Optional[Dict[str, Any]] = None
        try:
            start_message = await asyncio.wait_for(websocket.receive(), timeout=self.start_timeout)
            if self._is_prepare(start_message):
                await websocket.send_json({
                    "type": "output_prepared",
                    "prepare_timeout_seconds": self.prepare_timeout,
                })
                start_message = await asyncio.wait_for(
                    websocket.receive(), timeout=self.prepare_timeout,
                )
            start_received_at_ms = round(time.time() * 1000)
            metadata = self._parse_start(start_message)
            LOG.info(
                "output_start_received stream=%s response=%s received_at_ms=%d",
                metadata["stream_id"], metadata["response_id"], start_received_at_ms,
            )
            async with self._active_lock:
                if self._active is not None:
                    raise ServiceError(
                        "output_busy",
                        "已有实时音频流正在播放",
                        409,
                        {"stream_id": self._active["stream_id"]},
                    )
                cancel = asyncio.Event()
                active = self._new_active(metadata, cancel)
                self._active = active

            lease = await self.arbiter.acquire(
                "realtime",
                metadata["stream_id"],
                self.arbiter.priority("realtime"),
                {"stream_id": metadata["stream_id"], "response_id": metadata.get("response_id")},
                cancel=cancel,
                wait=False,
            )
            active["phase"] = "ready"
            active["lease"] = lease
            lease.metadata["phase"] = "ready"
            self._remember("ready", active)
            await self._send_event(websocket, "output_ready", active)
            LOG.info("实时输出已就绪 stream=%s response=%s", active["stream_id"], active["response_id"])
            await self._run_stream(websocket, active, lease)
        except WebSocketDisconnect:
            if active is not None:
                await self._cancel_active(active, "websocket_disconnected", send=None)
        except asyncio.TimeoutError:
            await self._safe_error(websocket, ServiceError("audio_start_timeout", "等待 audio_start 超时", 408))
        except ServiceError as exc:
            if active is not None:
                active["error"] = exc.as_dict()["error"]
                active["phase"] = "error"
                self.counters["failed"] += 1
                self._remember("error", active)
            await self._safe_error(websocket, exc, active)
        except Exception as exc:  # pragma: no cover - defensive network boundary
            LOG.exception("实时输出异常")
            error = ServiceError("output_internal_error", redact_secret(exc), 500)
            if active is not None:
                active["error"] = error.as_dict()["error"]
                active["phase"] = "error"
                self.counters["failed"] += 1
                self._remember("error", active)
            await self._safe_error(websocket, error, active)
        finally:
            if active is not None:
                active["cancel"].set()
            with CancelScope(shield=True):
                await self.arbiter.release(lease, "stream_released")
                async with self._active_lock:
                    if self._active is active:
                        self._active = None

    async def _run_stream(self, websocket: WebSocket, active: Dict[str, Any], lease: PlaybackLease) -> None:
        buffer: _PlaybackBuffer = active["buffer"]
        receiver = asyncio.create_task(self._receive_loop(websocket, active, buffer), name=f"output-rx-{active['stream_id']}")
        player = asyncio.create_task(self._play_loop(websocket, active, buffer, lease), name=f"output-play-{active['stream_id']}")
        preempt = asyncio.create_task(lease.cancel_event.wait(), name=f"output-preempt-{active['stream_id']}")
        tasks = (receiver, player, preempt)
        reason = None
        disconnected = False
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if preempt not in done and receiver in done:
                try:
                    outcome, reason = receiver.result()
                except WebSocketDisconnect:
                    outcome, reason = "disconnected", "websocket_disconnected"
                disconnected = outcome == "disconnected"
                if outcome == "ended":
                    done, _ = await asyncio.wait((player, preempt), return_when=asyncio.FIRST_COMPLETED)
            if player in done and preempt not in done:
                player.result()
            if lease.cancel_event.is_set():
                reason = reason or lease.cancel_reason or "preempted"
            elif active["cancel"].is_set():
                reason = reason or active.get("cancel_reason") or "cancelled"
        finally:
            active["cancel"].set()
            buffer.cancel()
            for task in tasks:
                if not task.done():
                    task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)

        if reason:
            await self._cancel_active(active, reason, send=None if disconnected else websocket)

    async def _receive_loop(self, websocket: WebSocket, active: Dict[str, Any], buffer: _PlaybackBuffer):
        converter = Pcm24kMonoTo48kStereo()
        pending = bytearray()
        started = time.monotonic()
        while True:
            if active["cancel"].is_set():
                return ("cancelled", active.get("cancel_reason") or "cancelled")
            if time.monotonic() - started > self.max_stream_seconds:
                raise ServiceError(
                    "stream_duration_exceeded",
                    "实时音频流超过最大时长",
                    400,
                    {"max_stream_seconds": self.max_stream_seconds},
                )
            try:
                message = await asyncio.wait_for(websocket.receive(), timeout=self.idle_timeout)
            except asyncio.TimeoutError:
                raise ServiceError(
                    "stream_idle_timeout",
                    "实时音频流空闲超时",
                    408,
                    {"idle_timeout_seconds": self.idle_timeout},
                ) from None
            kind = message.get("type")
            if kind == "websocket.disconnect":
                return ("disconnected", "websocket_disconnected")
            if message.get("bytes") is not None:
                payload = message["bytes"]
                active["received_packets"] += 1
                active["received_bytes"] += len(payload)
                self.counters["received_packets"] += 1
                self.counters["received_bytes"] += len(payload)
                # Keep the shared FastAPI loop responsive for microphone input
                # and cancellation even if a provider sends a very large PCM
                # delta. Calls remain sequential, so converter state is safe.
                converted = await asyncio.to_thread(converter.feed, payload)
                active["converted_bytes"] += len(converted)
                self.counters["converted_bytes"] += len(converted)
                pending.extend(converted)
                while len(pending) >= self.chunk_bytes:
                    chunk = bytes(pending[: self.chunk_bytes])
                    del pending[: self.chunk_bytes]
                    await self._queue_chunk(buffer, active, chunk)
                active["converter_buffered_bytes"] = converter.buffered_input_bytes
                active["pending_conversion_bytes"] = len(pending)
                continue
            if message.get("text") is None:
                raise ServiceError("invalid_output_event", "WebSocket 消息类型不受支持", 400)
            event = self._parse_json(message["text"])
            event_type = event.get("type")
            if event_type == "audio_end":
                converted = await asyncio.to_thread(converter.finish)
                active["converted_bytes"] += len(converted)
                self.counters["converted_bytes"] += len(converted)
                pending.extend(converted)
                if pending:
                    await self._queue_chunk(buffer, active, bytes(pending))
                    pending.clear()
                active["converter_buffered_bytes"] = 0
                active["pending_conversion_bytes"] = 0
                buffer.finish()
                return ("ended", None)
            if event_type == "audio_cancel":
                return ("cancelled", str(event.get("reason") or "audio_cancel"))
            raise ServiceError(
                "invalid_output_event",
                "音频流中只允许二进制 PCM、audio_end 或 audio_cancel",
                400,
                {"type": event_type},
            )

    async def _queue_chunk(self, buffer: _PlaybackBuffer, active: Dict[str, Any], chunk: bytes) -> None:
        if len(chunk) > self.buffer_limit_bytes:
            raise ServiceError(
                "output_chunk_too_large",
                "单个实时音频分片超过缓冲区上限",
                400,
                {"buffer_limit_bytes": self.buffer_limit_bytes, "chunk_bytes": len(chunk)},
            )

        waited = False
        while True:
            with buffer.condition:
                if buffer.stopped.is_set():
                    return
                projected = active["buffered_bytes"] + len(chunk)
                if projected <= self.buffer_limit_bytes:
                    active["buffered_bytes"] = projected
                    active["buffer_peak_bytes"] = max(active["buffer_peak_bytes"], projected)
                    buffer.chunks.append(chunk)
                    buffer.condition.notify()
                    return
                if not waited:
                    waited = True
                    active["backpressure_waits"] += 1
                    self.counters["backpressure_waits"] += 1
                buffer.space.clear()
                buffer.waiting_for_space = True
            await buffer.space.wait()

    async def _play_loop(
        self, websocket: WebSocket, active: Dict[str, Any], buffer: _PlaybackBuffer, lease: PlaybackLease,
    ) -> None:
        started = buffer.loop.create_future()
        worker = buffer.loop.run_in_executor(
            self._publish_executor, self._publish_stream, active, buffer, started, time.monotonic(),
        )
        completed = False
        try:
            done, _ = await asyncio.wait((started, worker), return_when=asyncio.FIRST_COMPLETED)
            if started in done:
                payload = started.result()
                active["phase"] = "playing"
                lease.metadata["phase"] = "playing"
                active["playback_started_at"] = payload["ts"]
                self.counters["started"] += 1
                self._remember("started", active)
                await websocket.send_json(payload)
            await asyncio.shield(worker)
            if buffer.stopped.is_set() or lease.cancel_event.is_set():
                return
            active["phase"] = "draining"
            active["drain_seconds"] = self.drain_seconds
            lease.metadata["phase"] = "draining"
            completed = await self._sleep_cancelable(
                self.drain_seconds, active["cancel"], lease.cancel_event,
            )
        finally:
            buffer.cancel()
            # A cancelled asyncio task cannot stop a running ROS publish. Keep the
            # speaker lease until the worker is out of that call.
            with CancelScope(shield=True):
                await asyncio.gather(asyncio.shield(worker), return_exceptions=True)
            if active["reference_active"]:
                self.echo_reference.end(active["stream_id"])

        if completed:
            active["phase"] = "ended"
            active["playback_ended_at"] = time.time()
            self.counters["completed"] += 1
            self._remember("ended", active)
            await self._send_event(websocket, "playback_ended", active)
            LOG.info(
                "实时输出完成 stream=%s recv=%d converted=%d published=%d packets=%d",
                active["stream_id"], active["received_bytes"], active["converted_bytes"],
                active["published_bytes"], active["published_packets"],
            )

    def _publish_stream(
        self, active: Dict[str, Any], buffer: _PlaybackBuffer, started: asyncio.Future, queued_at: float,
    ) -> None:
        self._record_timing(active, "publish_worker_wait", (time.monotonic() - queued_at) * 1000)
        with buffer.condition:
            buffer.condition.wait_for(
                lambda: buffer.stopped.is_set() or buffer.ended
                or len(buffer.chunks) >= self.startup_buffer_chunks,
            )
            if buffer.stopped.is_set():
                return
            startup_count = min(len(buffer.chunks), self.startup_buffer_chunks)
            startup_bytes = sum(map(len, islice(buffer.chunks, startup_count)))
        active["startup_buffered_chunks"] = startup_count
        active["startup_buffered_ms"] = round(startup_bytes / (48000 * 4) * 1000.0, 1)

        cadence = self.chunk_ms / 1000.0
        media_start = None
        reference_start_ns = None
        while True:
            with buffer.condition:
                buffer.condition.wait_for(lambda: buffer.stopped.is_set() or buffer.chunks or buffer.ended)
                if buffer.stopped.is_set() or not buffer.chunks:
                    return
                chunk = buffer.chunks.popleft()
                active["buffered_bytes"] -= len(chunk)
                if buffer.waiting_for_space:
                    buffer.waiting_for_space = False
                    buffer.loop.call_soon_threadsafe(buffer.space.set)

            index = active["published_packets"]
            now = time.monotonic()
            if media_start is None:
                media_start = now
            target = media_start + max(0, index - self.lead_chunks) * cadence
            if buffer.stopped.wait(max(0.0, target - now)):
                return

            publishing_at = time.monotonic()
            lateness = max(0.0, publishing_at - target)
            late_ms = lateness * 1000
            for stats in (active, self.counters):
                stats["schedule_late_ms_max"] = max(stats["schedule_late_ms_max"], late_ms)
                if index > self.lead_chunks and lateness > cadence * 0.5:
                    stats["schedule_late_events"] += 1
            if lateness >= cadence:
                # Resume at real-time speed after a gap, instead of sending a burst
                # to catch up with deadlines that have already passed.
                media_start += lateness
                if reference_start_ns is not None:
                    reference_start_ns += int(lateness * 1_000_000_000)
            if reference_start_ns is None:
                reference_start_ns = time.monotonic_ns()
                if self.echo_reference is not None:
                    self.echo_reference.begin(active["stream_id"])
                    active["reference_active"] = True
            reference_timestamp_ns = reference_start_ns + int(
                active["published_audio_seconds"] * 1_000_000_000
            )
            ros_started = time.monotonic()
            self.publisher.publish_chunk(chunk)
            echo_started = time.monotonic()
            if self.echo_reference is not None and not buffer.stopped.is_set():
                self.echo_reference.publish_48k_stereo(chunk, reference_timestamp_ns)
            finished = time.monotonic()
            self._record_timing(active, "ros_publish", (echo_started - ros_started) * 1000)
            self._record_timing(active, "echo_reference", (finished - echo_started) * 1000)
            self._record_timing(active, "publish_call", (finished - publishing_at) * 1000)
            for stats in (active, self.counters):
                stats["publish_calls"] += 1
                stats["published_packets"] += 1
                stats["published_bytes"] += len(chunk)
            active["published_audio_seconds"] += len(chunk) / (48000 * 4)
            if index == 0:
                payload = self._event_payload("playback_started", active)
                payload["phase"] = "playing"
                buffer.loop.call_soon_threadsafe(started.set_result, payload)

    def _record_timing(self, active: Dict[str, Any], name: str, elapsed_ms: float) -> None:
        for stats in (active, self.counters):
            stats[f"{name}_ms_total"] += elapsed_ms
            stats[f"{name}_ms_max"] = max(stats[f"{name}_ms_max"], elapsed_ms)

    async def _cancel_active(self, active: Dict[str, Any], reason: str, send: Optional[WebSocket]) -> None:
        if active["phase"] in ("cancelled", "ended"):
            return
        active["cancel"].set()
        active["phase"] = "cancelled"
        active["cancel_reason"] = reason
        active["cancelled_at"] = time.time()
        active["buffered_bytes"] = 0
        self.counters["cancelled"] += 1
        self._remember("cancelled", active)
        if send is not None:
            await self._send_event(send, "playback_cancelled", active, {"reason": reason})
        LOG.info("实时输出取消 stream=%s reason=%s", active["stream_id"], reason)

    def status(self) -> Dict[str, Any]:
        active = self._public_active(self._active) if self._active is not None else None
        payload = {
            "active": active,
            "stream_id": active.get("stream_id") if active else None,
            "response_id": active.get("response_id") if active else None,
            "phase": active.get("phase") if active else "idle",
            "format": {
                "input_encoding": "pcm_24000_16_1",
                "output_encoding": "pcm_48000_16_2",
                "output_topic": getattr(self.publisher, "speaker_topic", "/audio/speaker_pcm"),
                "chunk_ms": self.chunk_ms,
                "chunk_bytes": self.chunk_bytes,
                "publish_lead_chunks": self.lead_chunks,
                "startup_buffer_chunks": self.startup_buffer_chunks,
            },
            "limits": {
                "idle_timeout_seconds": self.idle_timeout,
                "max_stream_seconds": self.max_stream_seconds,
                "buffer_limit_bytes": self.buffer_limit_bytes,
                "start_timeout_seconds": self.start_timeout,
                "prepare_timeout_seconds": self.prepare_timeout,
            },
            "stats": dict(self.counters),
            "recent_events": list(self._recent),
            "arbiter": self.arbiter.snapshot(),
            "ros": self.publisher.status(),
        }
        if self.echo_reference is not None:
            payload["echo_reference"] = self.echo_reference.status()
        return payload

    def _parse_start(self, message: Dict[str, Any]) -> Dict[str, Any]:
        if message.get("type") == "websocket.disconnect":
            raise WebSocketDisconnect()
        if message.get("text") is None or message.get("bytes") is not None:
            raise ServiceError("audio_start_required", "首条消息必须是 audio_start JSON", 400)
        payload = self._parse_json(message["text"])
        if payload.get("type") != "audio_start":
            raise ServiceError("audio_start_required", "首条消息必须是 audio_start", 400)
        stream_id = str(payload.get("stream_id") or "").strip()
        if not stream_id or len(stream_id) > 128:
            raise ServiceError("invalid_stream_id", "stream_id 不能为空且不能超过 128 字符", 400)
        expected = {
            "encoding": "pcm_24000_16_1",
            "sample_rate": 24000,
            "channels": 1,
            "sample_width": 2,
        }
        mismatches = {key: {"expected": value, "actual": payload.get(key)} for key, value in expected.items() if payload.get(key) != value}
        if mismatches:
            raise ServiceError("unsupported_audio_format", "实时输出只支持 pcm_24000_16_1", 400, mismatches)
        response_id = str(payload.get("response_id") or "").strip()
        if not response_id or len(response_id) > 256:
            raise ServiceError("invalid_response_id", "response_id 不能为空且不能超过 256 字符", 400)
        return {**expected, "stream_id": stream_id, "response_id": response_id}

    def _is_prepare(self, message: Dict[str, Any]) -> bool:
        if message.get("type") == "websocket.disconnect":
            raise WebSocketDisconnect()
        if message.get("text") is None or message.get("bytes") is not None:
            return False
        return self._parse_json(message["text"]).get("type") == "output_prepare"

    @staticmethod
    def _parse_json(text: str) -> Dict[str, Any]:
        import json
        try:
            value = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            raise ServiceError("invalid_output_event", "WebSocket 文本消息必须是 JSON object", 400) from None
        if not isinstance(value, dict):
            raise ServiceError("invalid_output_event", "WebSocket JSON 必须是 object", 400)
        return value

    def _new_active(self, metadata: Dict[str, Any], cancel: asyncio.Event) -> Dict[str, Any]:
        return {
            **metadata,
            "phase": "acquiring",
            "created_at": time.time(),
            "cancel": cancel,
            "lease": None,
            "received_packets": 0,
            "received_bytes": 0,
            "converted_bytes": 0,
            "published_packets": 0,
            "published_bytes": 0,
            "published_audio_seconds": 0.0,
            "buffered_bytes": 0,
            "buffer_peak_bytes": 0,
            "backpressure_waits": 0,
            "startup_buffered_chunks": 0,
            "startup_buffered_ms": 0.0,
            "publish_calls": 0,
            "publish_call_ms_total": 0.0,
            "publish_call_ms_max": 0.0,
            "schedule_late_events": 0,
            "schedule_late_ms_max": 0.0,
            "buffer": _PlaybackBuffer(),
            "reference_active": False,
            **{f"{stage}_ms_{stat}": 0.0
               for stage in ("publish_worker_wait", "ros_publish", "echo_reference")
               for stat in ("total", "max")},
            "converter_buffered_bytes": 0,
            "pending_conversion_bytes": 0,
            "drain_seconds": 0.0,
            "error": None,
            "cancel_reason": None,
        }

    async def _send_event(self, websocket: WebSocket, event_type: str, active: Dict[str, Any], extra: Optional[Dict[str, Any]] = None) -> None:
        payload = self._event_payload(event_type, active)
        if extra:
            payload.update(extra)
        await websocket.send_json(payload)

    @staticmethod
    def _event_payload(event_type: str, active: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "type": event_type,
            "stream_id": active.get("stream_id"),
            "response_id": active.get("response_id"),
            "phase": active.get("phase"),
            "received_bytes": active.get("received_bytes", 0),
            "converted_bytes": active.get("converted_bytes", 0),
            "published_bytes": active.get("published_bytes", 0),
            "published_packets": active.get("published_packets", 0),
            "buffered_bytes": active.get("buffered_bytes", 0),
            "ts": round(time.time(), 3),
        }

    async def _safe_error(self, websocket: WebSocket, exc: ServiceError, active: Optional[Dict[str, Any]] = None) -> None:
        try:
            payload = exc.as_dict()["error"]
            await websocket.send_json({
                "type": "output_error",
                "stream_id": active.get("stream_id") if active else None,
                "response_id": active.get("response_id") if active else None,
                "error": payload,
                "ts": round(time.time(), 3),
            })
        except (RuntimeError, WebSocketDisconnect):
            pass

    @staticmethod
    async def _sleep_cancelable(seconds: float, *events: asyncio.Event) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if any(event.is_set() for event in events):
                return False
            await asyncio.sleep(min(0.01, deadline - time.monotonic()))
        return not any(event.is_set() for event in events)

    def _remember(self, event: str, active: Dict[str, Any]) -> None:
        self._recent.appendleft({
            "event": event,
            "at": round(time.time(), 3),
            "stream_id": active.get("stream_id"),
            "response_id": active.get("response_id"),
            "phase": active.get("phase"),
            "received_bytes": active.get("received_bytes", 0),
            "converted_bytes": active.get("converted_bytes", 0),
            "published_bytes": active.get("published_bytes", 0),
            "published_packets": active.get("published_packets", 0),
            "reason": active.get("cancel_reason"),
            "error": active.get("error"),
            "timing": {
                "publish_calls": active.get("publish_calls", 0),
                "publish_call_ms_mean": round(
                    active.get("publish_call_ms_total", 0.0) / max(1, active.get("publish_calls", 0)), 3,
                ),
                **{key: round(value, 3) for key, value in active.items()
                   if key.endswith(("_ms_max", "_ms_total")) and isinstance(value, (int, float))},
                "schedule_late_events": active.get("schedule_late_events", 0),
            },
        })

    @staticmethod
    def _public_active(active: Dict[str, Any]) -> Dict[str, Any]:
        hidden = {"cancel", "lease", "buffer", "reference_active"}
        result = {key: value for key, value in active.items() if key not in hidden}
        for key, value in list(result.items()):
            if isinstance(value, float):
                result[key] = round(value, 3)
        return result
