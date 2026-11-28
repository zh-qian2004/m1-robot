#!/usr/bin/env python3
"""Collect a bounded raw-array/processed-mono timing diagnostic.

Run this on the robot (or against forwarded loopback ports).  The collector
starts the existing six-channel localization recorder, subscribes to the
processed 20 ms Audio Gateway stream, and saves both WAV files plus timing
metadata.  It never sends head/base commands and does not change calibration.
"""
from __future__ import annotations

import argparse
from array import array
import asyncio
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
import urllib.error
import urllib.request
import wave

import websockets


def _test_signal(sample_rate=24000):
    """Return an aperiodic, moderate-level chirp pattern with silence guards."""
    samples = array("h")
    total = int(4.0 * sample_rate)
    bursts = (
        (.55, .17, 500, 2100),
        (1.02, .31, 850, 2850),
        (1.72, .11, 600, 1700),
        (2.13, .43, 400, 3100),
        (3.18, .23, 1250, 2600),
    )
    for index in range(total):
        seconds = index / sample_rate
        value = 0
        for start, duration, low, high in bursts:
            if start <= seconds < start + duration:
                local = seconds - start
                frequency = low + (high - low) * local / duration
                # A short fade prevents clicks from becoming the dominant
                # alignment feature while retaining an unambiguous envelope.
                edge = min(local, duration - local, .025) / .025
                value = int(5500 * max(0., edge)
                            * math.sin(2 * math.pi * frequency * local))
                break
        samples.append(value)
    return samples.tobytes()


async def _play_test_signal(base_url):
    events = []
    await asyncio.sleep(.75)
    async with websockets.connect(base_url.rstrip("/") + "/ws/audio/output",
                                  max_size=None, open_timeout=5, close_timeout=2) as socket:
        await socket.send(json.dumps({
            "type": "audio_start", "stream_id": "pipeline-timing-test",
            "response_id": "pipeline-timing-test", "encoding": "pcm_24000_16_1",
            "sample_rate": 24000, "channels": 1, "sample_width": 2,
        }))
        ready = json.loads(await asyncio.wait_for(socket.recv(), timeout=5))
        if ready.get("type") != "output_ready":
            raise RuntimeError(f"test output not ready: {ready}")
        events.append(ready)
        pcm = _test_signal()
        # Pace near realtime.  A burst upload intentionally stress-tests the
        # output path but can starve the input WebSocket and invalidate a timing
        # capture by dropping processed frames.
        chunk_bytes = 9600  # 200 ms at 24 kHz, mono, s16le
        for offset in range(0, len(pcm), chunk_bytes):
            await socket.send(pcm[offset:offset + chunk_bytes])
            await asyncio.sleep(.18)
        await socket.send(json.dumps({"type": "audio_end"}))
        while True:
            event = json.loads(await asyncio.wait_for(socket.recv(), timeout=15))
            events.append(event)
            if event.get("type") == "output_error":
                raise RuntimeError(f"test output failed: {event}")
            if event.get("type") == "playback_ended":
                return events


def _utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _http(url, payload=None, timeout=3):
    body = None if payload is None else json.dumps(payload, allow_nan=False).encode("utf-8")
    request = urllib.request.Request(url, data=body,
        headers={"Content-Type": "application/json"}, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise RuntimeError("HTTP response exceeds diagnostic limit")
        return response.status, data, response.headers.get("Content-Type", "")


async def _wait_for_recording(recording_url, deadline):
    """Poll recording state without stalling the audio WebSocket reader."""
    completed_at = None
    latest = None
    while time.monotonic() < deadline:
        _, status_raw, _ = await asyncio.to_thread(_http, recording_url, None, 2)
        latest = json.loads(status_raw)
        if latest.get("status") == "failed":
            raise RuntimeError(f"raw recording failed: {latest.get('error')}")
        now = time.monotonic()
        if latest.get("status") == "completed":
            completed_at = completed_at or now
            if now - completed_at >= .5:
                return latest
        await asyncio.sleep(.1)
    raise RuntimeError("timing collection exceeded deadline")


async def collect(args):
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    metadata = {
        "schema": "m1-audio-pipeline-timing-collection/v1",
        "purpose": "bound relative latency between raw localization capture and processed speech input",
        "started_at_utc": _utc(),
        "duration_seconds": args.duration,
        "retention": "short diagnostic PCM; delete after timing evidence is superseded",
        "motion_commands_sent": 0,
        "head_commands_sent": 0,
        "calibration_mutations": 0,
        "processed_stream": {},
        "raw_recording": {},
        "source": {
            "kind": ("robot_self_playback" if args.emit_test_signal else
                     "external_playback" if args.source_device else "ambient"),
            "device": args.source_device or ("robot_speaker" if args.emit_test_signal else None),
            "placement": args.source_placement,
            "signal_id": args.signal_id or (
                "deterministic_aperiodic_chirp_pattern_v2" if args.emit_test_signal else None),
            "declared_by_operator": bool(args.source_device),
        },
    }
    mono = bytearray()
    received = []
    stats = []
    recording = None
    try:
        async with websockets.connect(
            args.input_ws.rstrip("/") + "/ws/audio/input?delivery=continuous&pre_roll_ms=0",
            max_size=None, open_timeout=5, close_timeout=2,
        ) as socket:
            first = await asyncio.wait_for(socket.recv(), timeout=4)
            if isinstance(first, bytes):
                raise RuntimeError("processed stream omitted audio_start metadata")
            stream = json.loads(first)
            if stream.get("type") != "audio_start" or stream.get("sample_rate") != 16000 \
                    or stream.get("channels") != 1 or stream.get("sample_width") != 2:
                raise RuntimeError(f"unexpected processed stream: {stream}")
            metadata["processed_stream"]["audio_start"] = stream
            recording_url = args.localization_http.rstrip("/") + "/api/audio/localization/recording/start"
            _, raw, _ = await asyncio.to_thread(_http, recording_url,
                {"label": "pipeline_timing_environment", "duration_seconds": args.duration}, 4)
            recording = json.loads(raw)
            identifier = recording.get("id")
            if not isinstance(identifier, str) or len(identifier) != 32:
                raise RuntimeError(f"invalid raw recording response: {recording}")
            metadata["raw_recording"]["start_response"] = recording
            print(json.dumps({
                "ready": True,
                "recording_id": identifier,
                "duration_seconds": args.duration,
                "source": metadata["source"],
                "instruction": "play the declared external signal now" if args.source_device else None,
            }, ensure_ascii=False, allow_nan=False), flush=True)
            playback_task = (asyncio.create_task(_play_test_signal(args.input_ws))
                             if args.emit_test_signal else None)
            deadline = time.monotonic() + args.duration + 6
            status_url = (args.localization_http.rstrip("/")
                          + f"/api/audio/localization/recording/{identifier}")
            recording_task = asyncio.create_task(
                _wait_for_recording(status_url, deadline),
                name=f"pipeline-timing-recording-{identifier[:8]}",
            )
            while not recording_task.done():
                try:
                    message = await asyncio.wait_for(socket.recv(), timeout=.15)
                except asyncio.TimeoutError:
                    message = None
                now = time.monotonic()
                if isinstance(message, bytes):
                    if len(message) != 640:
                        raise RuntimeError(f"unexpected processed frame bytes: {len(message)}")
                    if not received:
                        metadata["processed_stream"]["first_frame_received_mono"] = now
                    received.append(now)
                    mono.extend(message)
                elif isinstance(message, str):
                    event = json.loads(message)
                    if event.get("type") == "audio_stats":
                        # Collector and server run on the same robot monotonic
                        # clock.  Retaining local receipt allows analysis to
                        # reconstruct the first Gateway frame from
                        # last_sequence/sent_frames/lag_ms without trusting
                        # wall-clock conversion.
                        event["collector_received_mono"] = now
                        stats.append(event)
            recording = await recording_task
            metadata["processed_stream"].update(
                frames=len(received), bytes=len(mono), frame_bytes=640,
                last_frame_received_mono=received[-1] if received else None,
                receive_span_seconds=(received[-1] - received[0] if len(received) > 1 else 0),
                stats=stats,
            )
            metadata["raw_recording"]["completed"] = recording
            if playback_task is not None:
                metadata["test_signal"] = {
                    "kind": "deterministic_aperiodic_chirp_pattern_v2",
                    "speaker_output": await playback_task,
                }
            audio_url = (args.localization_http.rstrip("/")
                         + f"/api/audio/localization/recording/{identifier}/audio")
            _, wav_bytes, content_type = await asyncio.to_thread(_http, audio_url, None, 8)
            if "audio" not in content_type and not wav_bytes.startswith(b"RIFF"):
                raise RuntimeError("raw recording download was not WAV audio")
            (output / "raw-array.wav").write_bytes(wav_bytes)
            with wave.open(str(output / "processed-mono.wav"), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(bytes(mono))
            metadata["completed_at_utc"] = _utc()
            metadata["completed"] = True
    except Exception as error:
        metadata.update(completed=False, error={"type": type(error).__name__, "message": str(error)})
        raise
    finally:
        (output / "manifest.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    return metadata


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-ws", default="ws://127.0.0.1:8091")
    parser.add_argument("--localization-http", default="http://127.0.0.1:8095")
    parser.add_argument("--duration", type=float, default=8.)
    parser.add_argument("--emit-test-signal", action="store_true",
                        help="play a deterministic chirp train through the robot speaker")
    parser.add_argument("--source-device",
                        help="operator-declared external playback device, for example phone")
    parser.add_argument("--source-placement",
                        help="operator-declared source placement recorded verbatim in the manifest")
    parser.add_argument("--signal-id",
                        help="stable identifier or filename of the externally played signal")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if not 2 <= args.duration <= 12:
        parser.error("--duration must be between 2 and 12 seconds")
    external = (args.source_device, args.source_placement, args.signal_id)
    if args.emit_test_signal and any(external):
        parser.error("--emit-test-signal cannot be combined with external source metadata")
    if any(external) and not all(external):
        parser.error("--source-device, --source-placement and --signal-id must be supplied together")
    try:
        result = asyncio.run(collect(args))
    except (OSError, RuntimeError, ValueError, urllib.error.URLError, asyncio.TimeoutError) as error:
        print(f"collection failed: {error}")
        return 2
    print(json.dumps({"completed": result["completed"], "output": str(args.output.resolve()),
                      "processed_frames": result["processed_stream"]["frames"],
                      "raw_recording_id": result["raw_recording"]["completed"]["id"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
