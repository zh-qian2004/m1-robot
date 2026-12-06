"""音频输入 Gateway 的 HTTP / WebSocket API。"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import deque
from typing import Any, Dict, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

LOG = logging.getLogger(__name__)

WS_STATS_INTERVAL_SECONDS = 1.0
INPUT_TIMING_HISTORY = 8
INPUT_TIMING_COOLDOWN_SECONDS = 10.0
INPUT_LOOP_PROBE_SECONDS = 0.1


def create_audio_router(gateway, config: Optional[Dict[str, Any]] = None, output_service=None) -> APIRouter:
    config = config or {}
    stream_capacity = max(1, int(config.get("stream_capacity", 50)))
    trace_until = float(os.environ.get("AUDIO_INPUT_WS_TRACE_UNTIL", "0"))
    router = APIRouter()

    @router.get("/api/audio/status")
    async def audio_status():
        payload = gateway.status()
        if output_service is not None:
            output = output_service.status()
            payload["output"] = output
            payload["playback"] = output["arbiter"]
            payload["speaker"] = output["ros"]
        return payload

    @router.get("/api/audio/playback")
    async def audio_playback():
        """Return only the shared playback arbiter state for control loops.

        ``/api/audio/status`` also serializes capture, output, ROS and echo
        diagnostics.  On the robot that can take longer than the bounded head
        controller's polling interval even though the arbiter itself is local.
        """
        if output_service is None:
            return {"available": False, "playback": None}
        return {"available": True, "playback": output_service.arbiter.snapshot()}

    @router.get("/api/audio/level")
    async def audio_level():
        return gateway.level_payload()

    @router.get("/api/audio/sessions")
    async def audio_sessions():
        return {
            "items": gateway.sessions.snapshot(),
            "available_types": gateway.sessions.available_types,
        }

    @router.websocket("/ws/audio/input")
    async def audio_input_stream(websocket: WebSocket):
        params = websocket.query_params
        try:
            pre_roll_ms = int(params.get("pre_roll_ms", 0) or 0)
        except ValueError:
            await websocket.close(code=1008, reason="invalid pre_roll_ms")
            return
        if pre_roll_ms < 0 or pre_roll_ms > gateway.pre_roll_max_ms:
            await websocket.close(
                code=1008, reason=f"pre_roll_ms 需在 0..{gateway.pre_roll_max_ms}"
            )
            return
        delivery = str(params.get("delivery", "latest") or "latest").lower()
        if delivery not in ("latest", "continuous"):
            await websocket.close(code=1008, reason="delivery 只支持 latest|continuous")
            return

        policy = "latest" if delivery == "latest" else "drop_oldest"
        capacity = 1 if delivery == "latest" else stream_capacity
        stream_id = uuid.uuid4().hex
        await websocket.accept()

        subscription = gateway.subscribe(
            f"ws-input-{stream_id[:8]}", policy=policy, capacity=capacity
        )
        seeded = 0
        if pre_roll_ms > 0:
            seeded = subscription.seed(gateway.ring.recent(pre_roll_ms))

        sent_frames = 0
        last_sent_sequence = None
        history = deque(maxlen=INPUT_TIMING_HISTORY) if delivery == "continuous" else None
        loop = asyncio.get_running_loop()
        next_probe = loop.time() + INPUT_LOOP_PROBE_SECONDS
        max_loop_delay = max_frame_age_ns = max_send_ns = previous_stats_send_ns = 0
        slowest_send_sequence = slowest_send_ns = None
        last_dropped = 0
        last_report = float("-inf")
        report_job = None
        tick = None

        def sample_loop() -> None:
            nonlocal tick, next_probe, max_loop_delay
            now = loop.time()
            max_loop_delay = max(max_loop_delay, now - next_probe)
            next_probe = now + INPUT_LOOP_PROBE_SECONDS
            tick = loop.call_at(next_probe, sample_loop)

        if history is not None:
            tick = loop.call_at(next_probe, sample_loop)

        async def send_stats() -> None:
            nonlocal max_frame_age_ns, max_send_ns, max_loop_delay, previous_stats_send_ns
            nonlocal slowest_send_sequence, slowest_send_ns, last_dropped, last_report, report_job
            stats = _stream_stats(subscription, sent_frames, last_sent_sequence)
            if history is None:
                await websocket.send_json(stats)
                return
            now = loop.time()
            dropped_delta = stats["dropped_frames"] - last_dropped
            last_dropped = stats["dropped_frames"]
            sample = {
                "at_ms": stats["server_sent_at_ms"],
                "sent": sent_frames,
                "dropped_delta": dropped_delta,
                "depth": stats["queue_depth"],
                "frame_age_ms": round(max_frame_age_ns / 1e6, 1),
                "send_ms": round(max_send_ns / 1e6, 1),
                "slowest_send_sequence": slowest_send_sequence,
                "slowest_send_start_ms": (
                    stats["server_sent_at_ms"] - round((now - slowest_send_ns / 1e9) * 1000)
                    if slowest_send_ns is not None else None
                ),
                "previous_stats_send_ms": round(previous_stats_send_ns / 1e6, 1),
                "loop_delay_ms": round(max(max_loop_delay, now - next_probe) * 1000, 1),
            }
            history.append(sample)
            max_frame_age_ns = max_send_ns = max_loop_delay = 0
            slowest_send_sequence = slowest_send_ns = None
            congested = (
                sample["depth"] >= min(20, capacity) or dropped_delta > 0
                or sample["frame_age_ms"] >= 400 or sample["send_ms"] >= 250
                or sample["previous_stats_send_ms"] >= 250
            )
            if (congested and now - last_report >= INPUT_TIMING_COOLDOWN_SECONDS
                    and (report_job is None or report_job.done())):
                last_report = now
                stats["backlog_id"] = f"{stream_id}:{sample['at_ms']}"
                report_job = loop.run_in_executor(
                    None, LOG.warning, "ws_input_backlog id=%s windows=%s",
                    stats["backlog_id"], tuple(history),
                )
            if stats["ts"] < trace_until:
                LOG.info(
                    "ws_input_timing at_ms=%d peer_port=%s sent=%d dropped=%d depth=%d "
                    "age_ms=%.1f send_ms=%.1f send_at_ms=%d loop_ms=%.1f",
                    stats["server_sent_at_ms"], websocket.client.port if websocket.client else None,
                    sent_frames, stats["dropped_frames"], stats["queue_depth"],
                    sample["frame_age_ms"], sample["send_ms"],
                    sample["slowest_send_start_ms"] or 0, sample["loop_delay_ms"],
                )
            before_stats_send = time.monotonic_ns()
            await websocket.send_json(stats)
            previous_stats_send_ns = time.monotonic_ns() - before_stats_send

        try:
            await websocket.send_json(
                {
                    "type": "audio_start",
                    "stream_id": stream_id,
                    "topic": gateway.topic,
                    "encoding": gateway.encoding,
                    "sample_rate": gateway.sample_rate,
                    "sample_width": gateway.sample_width,
                    "channels": gateway.channels,
                    "frame_ms": gateway.frame_ms,
                    "frame_bytes": gateway.rechunker.frame_bytes,
                    "delivery": delivery,
                    "pre_roll_ms": pre_roll_ms,
                    "pre_roll_frames": seeded,
                    "online": gateway.capture.online(),
                    "ts": round(time.time(), 3),
                }
            )
            stats_at = time.monotonic() + WS_STATS_INTERVAL_SECONDS
            while True:
                timeout = max(0.05, stats_at - time.monotonic())
                try:
                    frame = await asyncio.wait_for(subscription.__anext__(), timeout=timeout)
                except asyncio.TimeoutError:
                    if time.monotonic() >= stats_at:
                        await send_stats()
                        stats_at = time.monotonic() + WS_STATS_INTERVAL_SECONDS
                    continue
                before_send = time.monotonic_ns() if history is not None else None
                await websocket.send_bytes(frame.pcm)
                if before_send is not None:
                    send_ns = time.monotonic_ns() - before_send
                    max_frame_age_ns = max(max_frame_age_ns, before_send - frame.captured_at_ns)
                    if send_ns > max_send_ns:
                        max_send_ns = send_ns
                        slowest_send_ns = before_send
                        slowest_send_sequence = frame.sequence
                sent_frames += 1
                last_sent_sequence = frame.sequence
                if time.monotonic() >= stats_at:
                    await send_stats()
                    stats_at = time.monotonic() + WS_STATS_INTERVAL_SECONDS
        except asyncio.CancelledError:
            raise
        except (WebSocketDisconnect, RuntimeError):
            return
        except Exception:  # pragma: no cover - 网络层异常
            LOG.debug("WebSocket 音频流异常", exc_info=True)
        finally:
            if tick is not None:
                tick.cancel()
            subscription.close()
            LOG.info(
                "WebSocket 音频流关闭 stream=%s delivery=%s sent=%d dropped=%d",
                stream_id,
                delivery,
                sent_frames,
                subscription.metrics["dropped_frames"],
            )

    return router


def _stream_stats(subscription, sent_frames: int, last_sequence: Optional[int]) -> Dict[str, Any]:
    stats = subscription.stats()
    sent_at_mono = time.monotonic()
    sent_at_ms = time.time_ns() // 1_000_000
    return {
        "type": "audio_stats",
        "sent_frames": sent_frames,
        "dropped_frames": stats["dropped_frames"],
        "queue_depth": stats["queue_depth"],
        "last_sequence": last_sequence,
        "lag_ms": stats["lag_ms"],
        "capture_to_robot_send_ms": stats["lag_ms"],
        "server_sent_mono": sent_at_mono,
        "server_sent_at_ms": sent_at_ms,
        "ts": sent_at_ms / 1000.0,
    }
