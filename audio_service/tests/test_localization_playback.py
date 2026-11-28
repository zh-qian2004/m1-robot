"""Offline WAV routing tests: no recording, playback, or network operations."""
import hashlib
import importlib.util
from pathlib import Path
import struct
import wave

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "localization_playback.py"
SPEC = importlib.util.spec_from_file_location("localization_playback_test_module", SCRIPT)
PLAYBACK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PLAYBACK)


def write_wav(path, samples, channels=1, width=2, rate=16000):
    with wave.open(str(path), "wb") as output:
        output.setnchannels(channels)
        output.setsampwidth(width)
        output.setframerate(rate)
        output.writeframes(struct.pack("<" + "h" * len(samples), *samples))
    return path


@pytest.mark.parametrize("channel,active", [("left", 0), ("right", 1)])
def test_routing_preserves_samples_and_mutes_other_side_across_chunks(tmp_path, channel, active):
    samples = [32767, -32768, 0, 1234, -2034] * 4000
    source = write_wav(tmp_path / "mono.wav", samples)
    original = source.read_bytes()
    destination = tmp_path / "routed.wav"
    assert PLAYBACK.prepare_signal(source, destination, channel) == destination.resolve()
    with wave.open(str(destination), "rb") as result:
        assert result.getnchannels() == 2
        assert result.getnframes() == len(samples)
        data = result.readframes(result.getnframes())
    decoded = struct.unpack("<" + "h" * (len(data) // 2), data)
    assert list(decoded[active::2]) == samples
    assert all(value == 0 for value in decoded[1 - active::2])
    assert source.read_bytes() == original
    assert PLAYBACK.validate_playback_file(destination, channel, 1) == destination.resolve()


def test_mono_copy_and_metadata_preserve_provenance(tmp_path):
    source = write_wav(tmp_path / "mono.wav", [25, -50] * 8000)
    destination = PLAYBACK.prepare_signal(source, tmp_path / "copy.wav", "mono")
    assert destination.read_bytes() == source.read_bytes()
    value = PLAYBACK.signal_metadata(destination, "mono")
    assert value["sha256"] == hashlib.sha256(destination.read_bytes()).hexdigest()
    assert value["sample_rate"] == 16000
    assert value["channels"] == 1
    assert value["duration_seconds"] == 1
    assert value["physical_single_source_verified"] is False


@pytest.mark.parametrize("channels,width,rate", [(2, 2, 16000), (1, 1, 16000), (1, 2, 1000)])
def test_source_header_rejected_before_output_is_created(tmp_path, channels, width, rate):
    source = write_wav(tmp_path / "bad.wav", [1, 2] * 100, channels, width, rate)
    output = tmp_path / "out.wav"
    with pytest.raises(ValueError):
        PLAYBACK.prepare_signal(source, output, "left")
    assert not output.exists()


def test_existing_destination_and_source_are_never_overwritten(tmp_path):
    source = write_wav(tmp_path / "mono.wav", [100] * 16000)
    original = source.read_bytes()
    with pytest.raises(ValueError, match="覆盖"):
        PLAYBACK.prepare_signal(source, source, "left")
    output = tmp_path / "existing.wav"
    output.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        PLAYBACK.prepare_signal(source, output, "left")
    assert source.read_bytes() == original
    assert output.read_bytes() == b"keep"


def test_incomplete_source_cleans_only_own_output(tmp_path):
    source = write_wav(tmp_path / "mono.wav", [100] * 16000)
    source.write_bytes(source.read_bytes()[:-100])
    output = tmp_path / "out.wav"
    with pytest.raises(ValueError, match="截断"):
        PLAYBACK.prepare_signal(source, output, "right")
    assert not output.exists()
    assert source.exists()


def test_validation_checks_duration_actual_length_and_selected_channel(tmp_path):
    source = write_wav(tmp_path / "mono.wav", [100] * 16000)
    output = PLAYBACK.prepare_signal(source, tmp_path / "left.wav", "left")
    with pytest.raises(ValueError, match="至少"):
        PLAYBACK.validate_playback_file(output, "left", 2)
    with pytest.raises(ValueError, match="数字静音"):
        PLAYBACK.validate_playback_file(output, "right")
    with pytest.raises(ValueError, match="声道"):
        PLAYBACK.validate_playback_file(output, "mono")
    output.write_bytes(output.read_bytes()[:-4])
    with pytest.raises(ValueError, match="截断"):
        PLAYBACK.validate_playback_file(output, "left")


def test_invalid_missing_and_empty_files_are_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        PLAYBACK.validate_playback_file(tmp_path / "missing.wav", "left")
    invalid = tmp_path / "invalid.wav"
    invalid.write_bytes(b"invalid wave")
    with pytest.raises(ValueError, match="无效"):
        PLAYBACK.validate_playback_file(invalid, "left")
    with pytest.raises(ValueError, match="无效"):
        PLAYBACK.prepare_signal(invalid, tmp_path / "out.wav", "left")
    assert not (tmp_path / "out.wav").exists()
    empty = write_wav(tmp_path / "empty.wav", [])
    with pytest.raises(ValueError, match="为空"):
        PLAYBACK.validate_playback_file(empty, "mono")


@pytest.mark.parametrize("minimum", [-1, float("nan"), float("inf"), True, "1"])
def test_invalid_duration_is_rejected(tmp_path, minimum):
    with pytest.raises(ValueError, match="最低播放时长"):
        PLAYBACK.validate_playback_file(tmp_path / "none.wav", "mono", minimum)


def test_invalid_channel_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="播放声道"):
        PLAYBACK.prepare_signal(tmp_path / "none.wav", tmp_path / "out.wav", "stereo")
