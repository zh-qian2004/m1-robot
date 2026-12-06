"""Loopback transport for the exact PCM window used in sound localization."""

from __future__ import annotations

import asyncio
import math
import struct
from dataclasses import dataclass


SAMPLE_RATE = 16000
WINDOW_MS = 512
WINDOW_SAMPLES = SAMPLE_RATE * WINDOW_MS // 1000
PCM_BYTES = WINDOW_SAMPLES * 2
LOOPBACK = "127.0.0.1"
_HEADER = struct.Struct("!4sdd")
_MAGIC = b"MAW1"


def window_id(end_mono: float) -> str:
    return f"array:{end_mono:.9f}"


@dataclass(frozen=True)
class SharedAudioWindow:
    end_mono: float
    azimuth_deg: float
    pcm: bytes

    @property
    def window_id(self) -> str:
        return window_id(self.end_mono)

    def packet(self) -> bytes:
        return _HEADER.pack(_MAGIC, self.end_mono, self.azimuth_deg) + self.pcm

    @classmethod
    def decode(cls, packet: bytes) -> SharedAudioWindow | None:
        if len(packet) != _HEADER.size + PCM_BYTES:
            return None
        magic, end, angle = _HEADER.unpack_from(packet)
        if magic != _MAGIC or not math.isfinite(end) or end <= 0 or not -180 <= angle <= 180:
            return None
        return cls(end, angle, packet[_HEADER.size:])


class SharedWindowReceiver(asyncio.DatagramProtocol):
    def __init__(self, receive):
        self.receive = receive

    def datagram_received(self, data, _addr):
        window = SharedAudioWindow.decode(data)
        if window is not None:
            self.receive(window)
