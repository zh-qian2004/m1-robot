"""Continuous bearing from the stock M1 DOA library on the A6/2640 robot."""
from __future__ import annotations

import ctypes
import hashlib
import math
import time
from pathlib import Path

import numpy as np


SOURCE = "vendor_continuous_doa"
SAMPLE_RATE = 16000
FRAME_SAMPLES = 480
MAX_AGE_MS = 400
LIBRARY = Path("/app/joyin/lib/libduerwen_wakeup_DOA.so")
LIBRARY_SHA256 = "d4175734955a14490fdd0ba76163db3b9e746b8d3da831a716a54703609144de"


def head_bearing(raw_angle):
    """Apply the native DOA wrapper and A6 wake/head angle conventions.

    Stock library wrapper: 0x29c38–0x29e9c. Business task adds 60 degrees
    before setting audio_angle. The native head action uses the positive
    signed bearing for hardware A6 and above. HeadCommand owns yaw limits.
    """
    angle = (raw_angle + 30) % 360
    if 335 <= angle <= 339:
        angle = 345
    elif 340 <= angle <= 344:
        angle += 10
    elif 25 <= angle <= 44:
        angle = 45
    elif 74 <= angle <= 79:
        angle = 75
    elif 95 <= angle <= 99:
        angle = 105
    elif 155 <= angle <= 164:
        angle = 165
    elif 285 <= angle <= 289:
        angle = 285
    if 5 <= angle <= 24 or 110 <= angle <= 179:
        angle += 10
    elif 195 <= angle <= 204:
        angle = 195
    elif 205 <= angle <= 209:
        angle += 10
    return (angle + 60 + 180) % 360 - 180


class VendorDoa:
    def __init__(self, capture_config, min_level_dbfs):
        if list(capture_config.get("channel_indices", [0, 2, 3])) != [0, 2, 3]:
            raise ValueError("vendor DOA requires capture channels [0, 2, 3]")
        if Path("/private/hw/hw_ver").read_text().strip() != "A6/2640":
            raise ValueError("vendor DOA head angle mapping is verified for A6/2640 only")
        if hashlib.sha256(LIBRARY.read_bytes()).hexdigest() != LIBRARY_SHA256:
            raise ValueError("unexpected vendor DOA library version")
        library = ctypes.CDLL(str(LIBRARY))
        samples = ctypes.POINTER(ctypes.c_int16)
        self.init = library.huwen_customs_doa_init
        self.init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        self.init.restype = ctypes.c_int
        self.write = library.huwen_customs_doa_write
        self.write.argtypes = [ctypes.c_void_p, samples, samples, samples, ctypes.c_int, ctypes.c_int]
        self.write.restype = ctypes.c_int
        self.free = library.huwen_customs_doa_unit
        self.free.argtypes = [ctypes.c_void_p]
        self.free.restype = None
        self.min_power = 32768 ** 2 * 10 ** (float(min_level_dbfs) / 10)
        self.handle = ctypes.c_void_p()
        self.frames = 0
        self.output_frames = 0
        self.reset()

    def reset(self):
        if self.handle:
            self.free(self.handle)
            self.handle = ctypes.c_void_p()
        self.pending = np.empty((0, 3), dtype=np.int16)
        self.previous = None
        self.stable_frames = 0
        self.latest = None

    def process(self, samples, captured_mono):
        if not self.handle:
            code = self.init(ctypes.byref(self.handle))
            if code or not self.handle:
                raise RuntimeError(f"vendor DOA initialization failed ({code})")
        joined = np.concatenate((self.pending, samples))
        count = len(joined) // FRAME_SAMPLES
        self.pending = joined[count * FRAME_SAMPLES:].copy()
        for index in range(count):
            end = (index + 1) * FRAME_SAMPLES
            # The native wrapper swaps mic2 and mic3 before calling the inner function.
            block = np.ascontiguousarray(joined[end - FRAME_SAMPLES:end, [0, 2, 1]].T, dtype=np.int16)
            power = float(np.mean(np.square(block, dtype=np.float64)))
            active = power >= self.min_power
            pointers = [channel.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)) for channel in block]
            raw = self.write(self.handle, *pointers, 0, int(active))
            self.frames += 1
            if not 0 <= raw < 360 or not active:
                self.previous = None
                self.stable_frames = 0
                continue
            self.output_frames += 1
            bearing = head_bearing(raw)
            if self.previous is None or abs((bearing - self.previous + 180) % 360 - 180) > 15:
                self.stable_frames = 0
                self.latest = None
            self.previous = bearing
            self.stable_frames += 1
            if self.stable_frames >= 3:
                at = captured_mono - (len(joined) - end) / SAMPLE_RATE
                self.latest = {"observation_id": f"vendor-doa:{at:.9f}", "captured_mono": at,
                               "azimuth_deg": bearing, "raw_angle_deg": raw, "source": SOURCE}
        # A single assignment in the service hands a complete snapshot to HTTP readers.
        return {"frames": self.frames, "output_frames": self.output_frames, "latest": self.latest,
                "processed_mono": captured_mono, "error": None}


def recent_observation(result, paused):
    latest = (result or {}).get("latest")
    if paused or not latest:
        return {"available": False, "source": SOURCE, "reason": paused or "waiting_for_sound"}
    age = (time.monotonic() - latest["captured_mono"]) * 1000
    if not math.isfinite(age) or not 0 <= age <= MAX_AGE_MS:
        return {"available": False, "source": SOURCE, "reason": "stale"}
    return {**latest, "available": True, "age_ms": round(age, 1), "max_age_ms": MAX_AGE_MS}
