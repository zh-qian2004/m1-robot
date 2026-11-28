"""Reusable, offline PCM16 channel routing for localization test playback.

The selected channel is a digital route, not proof of a single physical emitter:
OS mono-audio settings, audio enhancements and device wiring may mix channels.
The caller must verify the actual emitting speaker before assigning ground truth.
Nothing in this module opens an audio device or starts playback.
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import wave


CHANNELS = ("mono", "left", "right")
CHUNK_FRAMES = 8192


def _channel(channel: str) -> str:
    if channel not in CHANNELS:
        raise ValueError("播放声道必须是 mono、left 或 right")
    return channel


def _header(source: wave.Wave_read, channels: int) -> None:
    if (source.getnchannels() != channels or source.getsampwidth() != 2
            or source.getcomptype() != "NONE"):
        raise ValueError(f"播放 WAV 必须是 {channels} 声道、未压缩 PCM16")
    if not 8000 <= source.getframerate() <= 192000:
        raise ValueError("播放 WAV 采样率必须在 8000–192000 Hz")
    if source.getnframes() <= 0:
        raise ValueError("播放 WAV 不得为空")


def _pcm_chunks(source: wave.Wave_read):
    frame_bytes = source.getnchannels() * 2
    remaining = source.getnframes()
    while remaining:
        frames = min(CHUNK_FRAMES, remaining)
        data = source.readframes(frames)
        if len(data) != frames * frame_bytes:
            raise ValueError("播放 WAV 的 PCM 数据被截断")
        yield data
        remaining -= frames


def prepare_signal(source_path, destination_path, channel: str) -> Path:
    """Route a mono WAV to a fresh mono/one-sided stereo WAV without gain changes.

    Existing destinations are never replaced. If writing fails, only the new
    destination created by this call is removed. Parent directories must exist.
    """
    channel = _channel(channel)
    source_path = Path(source_path).resolve()
    destination_path = Path(destination_path).resolve()
    if source_path == destination_path:
        raise ValueError("播放输出路径不得覆盖原始信号")
    created = False
    try:
        with wave.open(str(source_path), "rb") as source:
            _header(source, 1)
            with destination_path.open("xb") as output_file:
                created = True
                with wave.open(output_file, "wb") as output:
                    output.setnchannels(1 if channel == "mono" else 2)
                    output.setsampwidth(2)
                    output.setframerate(source.getframerate())
                    for data in _pcm_chunks(source):
                        if channel == "mono":
                            output.writeframesraw(data)
                        else:
                            routed = bytearray(len(data) * 2)
                            offset = 0 if channel == "left" else 2
                            routed[offset::4] = data[0::2]
                            routed[offset + 1::4] = data[1::2]
                            output.writeframesraw(routed)
    except BaseException as error:
        if created:
            destination_path.unlink(missing_ok=True)
        if isinstance(error, (wave.Error, EOFError)):
            raise ValueError(f"原始信号 WAV 无效：{error}") from error
        raise
    return destination_path


def validate_playback_file(path, channel: str, minimum_seconds: float = 0) -> Path:
    """Check layout, real PCM length, duration and exact digital channel silence."""
    channel = _channel(channel)
    if (isinstance(minimum_seconds, bool)
            or not isinstance(minimum_seconds, (int, float))
            or not math.isfinite(minimum_seconds) or minimum_seconds < 0):
        raise ValueError("最低播放时长必须是有限非负数字")
    path = Path(path).resolve()
    try:
        with wave.open(str(path), "rb") as source:
            _header(source, 1 if channel == "mono" else 2)
            if source.getnframes() / source.getframerate() < minimum_seconds:
                raise ValueError(f"播放 WAV 至少需要 {minimum_seconds:g} 秒")
            for data in _pcm_chunks(source):
                if channel != "mono":
                    inactive = 2 if channel == "left" else 0
                    if any(data[inactive::4]) or any(data[inactive + 1::4]):
                        raise ValueError("未选中的播放声道必须为数字静音")
    except (wave.Error, EOFError) as error:
        raise ValueError(f"播放 WAV 无效：{error}") from error
    return path


def signal_metadata(path, channel: str) -> dict:
    """Return validated signal provenance suitable for session manifests."""
    path = validate_playback_file(path, channel)
    digest = hashlib.sha256()
    with path.open("rb") as raw:
        for block in iter(lambda: raw.read(1024 * 1024), b""):
            digest.update(block)
    with wave.open(str(path), "rb") as source:
        return {
            "wav_path": path.name,
            "sha256": digest.hexdigest(),
            "playback_channel": channel,
            "channels": source.getnchannels(),
            "sample_rate": source.getframerate(),
            "sample_width_bytes": source.getsampwidth(),
            "frames": source.getnframes(),
            "duration_seconds": source.getnframes() / source.getframerate(),
            "inactive_channel_digital_silence": channel != "mono",
            "physical_single_source_verified": False,
        }
