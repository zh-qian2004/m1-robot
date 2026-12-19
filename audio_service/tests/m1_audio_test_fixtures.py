"""Shared audio-service test doubles; this module is not a test suite."""
from __future__ import annotations

import time
from pathlib import Path

from input.audio_frame import AudioFormat, make_frame


class FakeSpeakerProvider:
    name = "fake"

    def load(self):
        return {"provider": self.name, "dimension": 3, "load_ms": 1.0}

    def embed(self, pcm, sample_rate=16000):
        assert pcm
        return [1.0, 0.0, 0.0]


def speaker_config(tmp_path: Path):
    return {
        "enabled": True,
        "registry_path": str(tmp_path / "speakers.json"),
        "sample_rate": 16000,
        "frame_ms": 20,
        "energy_threshold_dbfs": -60,
        "start_frames": 1,
        "end_silence_ms": 20,
        "pre_roll_ms": 20,
        "min_audio_ms": 1000,
        "enrollment_sample_ms": 1000,
        "enrollment_min_samples": 2,
        "enrollment_target_ms": 2000,
        "auto_finish_enrollment": False,
    }


def speaker_frame(sequence: int, value: int = 2000):
    pcm = int(value).to_bytes(2, "little", signed=True) * 320
    return make_frame(
        sequence=sequence,
        pcm=pcm,
        fmt=AudioFormat(16000, 1, 2),
        captured_at_ns=time.time_ns(),
    )


class LocalizationClock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value


class FakeLocalizationCapture:
    def __init__(self, config):
        self.online = True
        self.config = config

    def snapshot(self):
        return {"online": self.online, "last_error": None if self.online else "missing PCM"}

    def start(self, callback):
        self.callback = callback

    def stop(self):
        pass
