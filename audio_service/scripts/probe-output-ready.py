#!/usr/bin/env python3
"""Measure the prepared realtime output handshake without publishing audio."""

import asyncio
import json
import time
import uuid

import websockets


async def probe(index: int, prepared_wait: float) -> None:
    async with websockets.connect("ws://127.0.0.1:8091/ws/audio/output") as ws:
        await ws.send(json.dumps({"type": "output_prepare", "reason": "timing_probe"}))
        prepared = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        if prepared.get("type") != "output_prepared":
            raise RuntimeError(prepared)
        await asyncio.sleep(prepared_wait)
        stream_id = f"timing_probe_{uuid.uuid4().hex}"
        start_at = time.perf_counter()
        await ws.send(json.dumps({
            "type": "audio_start", "stream_id": stream_id,
            "response_id": stream_id, "encoding": "pcm_24000_16_1",
            "sample_rate": 24000, "channels": 1, "sample_width": 2,
        }))
        ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        ready_ms = (time.perf_counter() - start_at) * 1000
        if ready.get("type") != "output_ready":
            raise RuntimeError(ready)
        await ws.send(json.dumps({
            "type": "audio_cancel", "stream_id": stream_id,
            "response_id": stream_id, "reason": "timing_probe_complete",
        }))
        print(f"probe={index} prepared_wait_s={prepared_wait} start_to_ready_ms={ready_ms:.1f}", flush=True)


async def main() -> None:
    for index, wait in enumerate((10.0, 1.0, 1.0), start=1):
        await probe(index, wait)


if __name__ == "__main__":
    asyncio.run(main())
