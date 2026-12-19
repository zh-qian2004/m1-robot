import asyncio
import socket
import time

import numpy as np
import pytest

from localization.dsp import Localizer
from localization.service import LocalizationService
from m1_audio_test_fixtures import (
    FakeLocalizationCapture as FakeCapture,
    FakeSpeakerProvider as FakeProvider,
    LocalizationClock as Clock,
    speaker_config as config,
    speaker_frame as frame,
)
from m1_localization_test_fixtures import fusion_fingerprint as fingerprint, fusion_signal as signal
from shared_audio_window import LOOPBACK, WINDOW_SAMPLES, SharedAudioWindow, SharedWindowReceiver
from speaker_identity import SpeakerIdentityService


@pytest.mark.asyncio
async def test_localization_and_speaker_get_the_exact_same_window(tmp_path, quiet_profile, monkeypatch):
    calls = []
    provider = FakeProvider()
    original_embed = provider.embed

    def record(pcm, rate):
        calls.append(pcm)
        return original_embed(pcm, rate)

    monkeypatch.setattr(provider, "embed", record)
    speaker = SpeakerIdentityService({**config(tmp_path), "early_identification_enabled": True}, provider=provider)
    assert await speaker.start()
    speaker.shared_window_enabled = True
    speaker.profiles["target"] = {"speaker_id": "target", "embedding": [1., 0., 0.]}
    events = speaker.subscribe()
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: SharedWindowReceiver(speaker.submit_shared_window), local_addr=(LOOPBACK, 0))
    port = transport.get_extra_info("sockname")[1]
    clock = Clock()
    clock.value = time.monotonic() - .448
    loc = LocalizationService({
        "capture": {"chunk_frames": 1024, "channel_indices": [0, 2, 3]},
        "algorithm": {"fingerprint_signal_only": True},
        "shared_speaker_window": {"enabled": True, "port": port, "channel": 2},
    }, tmp_path, capture_factory=FakeCapture, playback_reader=lambda: False, clock=clock)
    loc.profile_requested, loc.noise_profile = True, quiet_profile
    loc.active_model = {"mode": "empirical_cross_spectrum"}
    loc.fingerprint_model = fingerprint()
    loc.localizer = Localizer(loc._dsp_config(loc.active_model))
    loc.refresh_playback()
    loc._shared_window_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        samples = signal(0)
        expected = []
        for index in range(8):
            pcm = (samples * (30000 - index * 100)).astype(np.int16)
            expected.append(pcm[:, 1].astype("<i2").tobytes())
            result = loc.process(pcm, {"sequence": index + 1, "captured_mono": clock.value})
            clock.value += .064
            if index < 7:
                assert "window_id" not in result["analysis_window"]
                assert loc.metrics["shared_windows_sent"] == 0

        observed = await asyncio.wait_for(events.get(), timeout=1)
        assert observed["type"] == "speaker.identity.localized_candidate"
        assert observed["speaker_id"] == "target"
        assert loc.metrics["shared_windows_sent"] == 1
        assert result["analysis_window_frames"] == WINDOW_SAMPLES
        assert observed["window_id"] == result["analysis_window"]["window_id"]
        assert observed["audio_start_captured_mono"] == result["analysis_window"]["start_mono"]
        assert observed["audio_end_captured_mono"] == result["analysis_window"]["end_mono"]
        assert observed["audio_ms"] == 512
        assert observed["azimuth_deg"] == result["analysis_window"]["azimuth_deg"] == result["candidate_azimuth_deg"]
        assert calls == [b"".join(expected)]

        loc.process(pcm, {"sequence": 9, "captured_mono": clock.value})
        assert loc.metrics["shared_windows_sent"] == 1
        clock.value += .064
        discontinuous = loc.process(pcm, {"sequence": 11, "captured_mono": clock.value})
        assert discontinuous["reason"] == "warming_up"
        assert loc.localizer.shared_window_pcm(WINDOW_SAMPLES) is None

        # ROS input still emits turn events. The shared path is the only early inference.
        for sequence in range(1, 60):
            await speaker.accept(frame(sequence))
        assert (await events.get())["type"] == "speaker.turn.started"
        assert events.empty() and len(calls) == 1
    finally:
        loc._shared_window_socket.close()
        transport.close()
        await speaker.stop()


def test_datagram_requires_the_exact_pcm_length_and_a_valid_header():
    packet = SharedAudioWindow(10., 30., bytes(WINDOW_SAMPLES * 2)).packet()
    assert SharedAudioWindow.decode(packet).window_id == "array:10.000000000"
    assert SharedAudioWindow.decode(packet[:-2]) is None
    assert SharedAudioWindow.decode(b"bad!" + packet[4:]) is None
