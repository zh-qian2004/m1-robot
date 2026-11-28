"""One nonblocking ALSA consumer of the already-shared six-channel PCM."""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
import time
from typing import Callable

import numpy as np


class AlsaSharedCapture:
    """Read all channels together; never fall back to opening the hardware PCM."""

    def __init__(self, config=None, *, library=None):
        config = config or {}
        self.device = str(config.get("device", "m1_shared_capture"))
        if self.device != "m1_shared_capture":
            raise ValueError("localization capture must use m1_shared_capture")
        self.sample_rate = int(config.get("sample_rate", 16000))
        self.channels = int(config.get("channels", 6))
        self.indices = list(config.get("channel_indices", [0, 2, 3]))
        self.chunk_frames = int(config.get("chunk_frames", 1024))
        self.latency_us = int(config.get("latency_us", 128000))
        if (self.sample_rate != 16000 or self.channels != 6 or len(self.indices) != 3
                or len(set(self.indices)) != 3 or any(i not in range(6) for i in self.indices)):
            raise ValueError("capture requires 16 kHz, six interleaved channels and three distinct indices")
        if not 128 <= self.chunk_frames <= 8192:
            raise ValueError("chunk_frames must be between 128 and 8192")
        if not 64000 <= self.latency_us <= 2000000:
            raise ValueError("latency_us must be between 64000 and 2000000")
        self._library = library
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._status = {"online": False, "opened": False, "device": self.device,
                        "sample_rate": self.sample_rate, "channels": self.channels,
                        "channel_indices": self.indices, "chunk_frames": self.chunk_frames,
                        "requested_latency_us": self.latency_us,
                        "pid": os.getpid(), "chunks": 0, "frames": 0, "xruns": 0,
                        "reconnects": 0, "last_error": None, "last_frame_at": None}
        self._last_frame_mono = None
        self._raw_observer = None

    def set_raw_observer(self, observer):
        with self._lock:
            self._raw_observer = observer

    def _load(self):
        if self._library is not None:
            return self._library
        lib = ctypes.CDLL(ctypes.util.find_library("asound") or "libasound.so.2")
        lib.snd_pcm_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
                                    ctypes.c_int, ctypes.c_int]
        lib.snd_pcm_open.restype = ctypes.c_int
        lib.snd_pcm_set_params.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_uint, ctypes.c_uint, ctypes.c_int, ctypes.c_uint]
        lib.snd_pcm_set_params.restype = ctypes.c_int
        lib.snd_pcm_readi.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        lib.snd_pcm_readi.restype = ctypes.c_long
        lib.snd_pcm_recover.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        lib.snd_pcm_recover.restype = ctypes.c_int
        lib.snd_pcm_avail_update.argtypes = [ctypes.c_void_p]
        lib.snd_pcm_avail_update.restype = ctypes.c_long
        lib.snd_pcm_get_params.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
                                         ctypes.POINTER(ctypes.c_ulong)]
        lib.snd_pcm_get_params.restype = ctypes.c_int
        lib.snd_pcm_close.argtypes = [ctypes.c_void_p]
        lib.snd_pcm_close.restype = ctypes.c_int
        lib.snd_strerror.argtypes = [ctypes.c_int]
        lib.snd_strerror.restype = ctypes.c_char_p
        self._library = lib
        return lib

    @staticmethod
    def _checked(lib, code, operation):
        if code < 0:
            message = lib.snd_strerror(int(code))
            raise RuntimeError(f"{operation}: {message.decode(errors='replace')}")

    @staticmethod
    def extract(pcm: bytes, indices=(0, 2, 3)):
        if len(pcm) % 12:
            raise ValueError("six-channel S16 input is not frame aligned")
        return np.frombuffer(pcm, dtype="<i2").reshape(-1, 6)[:, indices].copy()

    def start(self, on_chunk: Callable):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, args=(on_chunk,),
                                        name="localization-alsa", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def snapshot(self):
        with self._lock:
            value = dict(self._status)
            age = None if self._last_frame_mono is None else time.monotonic() - self._last_frame_mono
        value["age_ms"] = round(age * 1000, 1) if age is not None else None
        value["online"] = bool(value["online"] and age is not None and age <= 1)
        return value

    def _loop(self, on_chunk):
        delay = 0.5
        sequence = 0
        while not self._stop.is_set():
            handle = ctypes.c_void_p()
            try:
                lib = self._load()
                self._checked(lib, lib.snd_pcm_open(ctypes.byref(handle), self.device.encode(), 1, 1),
                              "open shared capture")
                # S16_LE=2, RW_INTERLEAVED=3. ALSA negotiates the shared slave's
                # period; this is a client latency request, not a hardware rewrite.
                self._checked(lib, lib.snd_pcm_set_params(handle, 2, 3, 6, 16000, 0, self.latency_us),
                              "configure shared capture")
                buffer_frames, period_frames = ctypes.c_ulong(), ctypes.c_ulong()
                self._checked(lib, lib.snd_pcm_get_params(handle, ctypes.byref(buffer_frames),
                                                        ctypes.byref(period_frames)),
                              "read shared capture parameters")
                with self._lock:
                    self._status.update(opened=True, last_error=None,
                                        buffer_frames=buffer_frames.value,
                                        period_frames=period_frames.value)
                buffer = ctypes.create_string_buffer(self.chunk_frames * 12)
                pending = bytearray()
                discontinuity = True
                while not self._stop.is_set():
                    count = int(lib.snd_pcm_readi(handle, buffer, self.chunk_frames))
                    if count in (0, -11):  # EAGAIN: a nonblocking shared PCM has no new frame yet.
                        self._stop.wait(0.005)
                        continue
                    if count < 0:
                        self._checked(lib, lib.snd_pcm_recover(handle, count, 1), "recover shared capture")
                        pending.clear()
                        discontinuity = True
                        with self._lock:
                            self._status["xruns"] += 1
                        continue
                    pending.extend(buffer.raw[:count * 12])
                    while len(pending) >= self.chunk_frames * 12:
                        pcm = bytes(pending[:self.chunk_frames * 12])
                        del pending[:self.chunk_frames * 12]
                        now = time.monotonic()
                        remaining = int(lib.snd_pcm_avail_update(handle))
                        lag_frames = max(0, remaining) + len(pending) // 12
                        captured = now - lag_frames / self.sample_rate
                        sequence += 1
                        with self._lock:
                            self._last_frame_mono = captured
                            self._status["chunks"] += 1
                            self._status["frames"] += self.chunk_frames
                            self._status.update(online=True, last_error=None, last_frame_at=time.time())
                            self._status["reader_lag_ms"] = round(lag_frames * 1000 / self.sample_rate, 1)
                        metadata = {
                            "sequence": sequence, "captured_mono": captured,
                            "timestamp_kind": "read_completed_minus_alsa_available_estimate",
                            "reader_lag_frames": lag_frames,
                            "discontinuity": discontinuity,
                        }
                        observer = self._raw_observer
                        if observer is not None:
                            # pcm is already the immutable synchronized six-channel
                            # chunk. Inactive recording never makes another copy.
                            try:
                                observer(pcm, metadata)
                            except Exception as error:
                                # Diagnostic recording must not restart the shared
                                # microphone or interrupt the localization path.
                                with self._lock:
                                    self._status["raw_observer_error"] = str(error)
                        on_chunk(self.extract(pcm, self.indices), metadata)
                        discontinuity = False
                    delay = 0.5
            except Exception as error:
                with self._lock:
                    self._status.update(online=False, last_error=str(error))
            finally:
                if handle.value:
                    self._library.snd_pcm_close(handle)
                with self._lock:
                    self._status.update(opened=False, online=False)
            if self._stop.wait(delay):
                break
            with self._lock:
                self._status["reconnects"] += 1
            delay = min(5.0, delay * 2)
