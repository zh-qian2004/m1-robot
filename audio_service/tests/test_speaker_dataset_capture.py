"""Capture/manifest safety tests using synthetic PCM and fake network streams."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import wave

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/collect_speaker_dataset.py'
spec = importlib.util.spec_from_file_location('speaker_dataset_capture', SCRIPT)
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)


def header(**changes):
    return {"type": "audio_start", "online": True, "encoding": "pcm_16000_16_1",
            "sample_rate": 16000, "channels": 1, "sample_width": 2,
            "frame_ms": 20, "frame_bytes": 640, "delivery": "continuous", "pre_roll_ms": 0,
            **changes}


def stats(sent, sequence, dropped=0):
    return json.dumps({"type": "audio_stats", "sent_frames": sent,
                       "last_sequence": sequence, "dropped_frames": dropped})


class Stream:
    def __init__(self, packets):
        self.packets = iter(packets)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def recv(self):
        try:
            return next(self.packets)
        except StopIteration:
            raise RuntimeError('disconnected')


def fake_connection(packets):
    return lambda *args, **kwargs: Stream(packets)


def no_playback(url):
    return {"available": True, "enabled": True, "state": "idle", "playback_frames": 0}


@pytest.mark.asyncio
async def test_exact_sample_duration_with_trailing_continuity_check():
    a, b, c, d = [bytes([i]) * 640 for i in range(1, 5)]
    packets = [json.dumps(header()), a, b, stats(2, 102), c, d, stats(4, 104)]
    pcm, metadata = await collector.capture(.06, connector=fake_connection(packets), status_reader=no_playback)
    assert pcm == a + b + c
    assert metadata['duration_ms'] == 60
    assert metadata['received_frames'] == 4
    assert metadata['continuity_stats_verified']
    assert not metadata['playback_observed']


@pytest.mark.asyncio
@pytest.mark.parametrize('packets', [
    [json.dumps(header(online=False))],
    [json.dumps(header(channels=2))],
    [json.dumps(header()), b'x' * 640, stats(1, 1, dropped=1)],
    [json.dumps(header()), b'x' * 640, stats(1, 1), b'y' * 640, stats(2, 3)],
    [json.dumps(header()), b'x' * 638],
    [json.dumps(header()), b'x' * 640, json.dumps({'type': 'audio_gap'})],
])
async def test_bad_streams_are_not_accepted(packets):
    with pytest.raises(collector.CaptureError):
        await collector.capture(.04, connector=fake_connection(packets), status_reader=no_playback)


@pytest.mark.asyncio
async def test_disconnect_does_not_return_partial_audio():
    with pytest.raises(RuntimeError, match='disconnected'):
        await collector.capture(.04, connector=fake_connection([json.dumps(header()), b'x' * 640]),
                                status_reader=no_playback)


def test_manifest_sorts_learning_before_evaluation_and_rejects_duplicate_pcm(tmp_path):
    root = tmp_path / 'session'
    manifest = collector.open_dataset(root)
    meta = {'started_at': 1}
    collector.save_clip(root, manifest, b'\x01\x00' * 320, meta,
                        label='A', phase='evaluate', note='heldout')
    collector.save_clip(root, manifest, b'\x02\x00' * 320, {'started_at': 2},
                        label='A', phase='learn', note='independent')
    assert [c['phase'] for c in manifest['clips']] == ['learn', 'evaluate']
    with wave.open(str(root / manifest['clips'][0]['path']), 'rb') as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
    with pytest.raises(ValueError, match='重复'):
        collector.save_clip(root, manifest, b'\x01\x00' * 320, meta,
                            label='B', phase='learn', note='')
    resumed = collector.open_dataset(root)
    assert len(resumed['clips']) == 2
    assert collector.summary(resumed)[0]['audio_seconds'] == .02


def test_foreign_directory_and_escaped_sample_path_cannot_be_resumed(tmp_path):
    root = tmp_path / 'foreign'
    root.mkdir()
    (root / 'other.txt').write_text('existing')
    with pytest.raises(ValueError, match='拒绝覆盖'):
        collector.open_dataset(root)
    root = tmp_path / 'session'
    manifest = collector.open_dataset(root)
    manifest['clips'] = [{'path': '../foreign/other.txt'}]
    collector.atomic_json(root / 'dataset.json', manifest)
    with pytest.raises(ValueError, match='非法路径'):
        collector.open_dataset(root)


def test_cancelled_start_confirmation_never_invokes_capture(tmp_path, monkeypatch):
    prompts = iter(['START', 'l', 'A', '', 'y', 'cancel', 'q'])
    monkeypatch.setattr('builtins.input', lambda prompt='': next(prompts))
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)

    async def fail_if_called(*args, **kwargs):
        raise AssertionError('capture must not start without per-clip confirmation')

    monkeypatch.setattr(collector, 'capture', fail_if_called)
    collector.interactive(SimpleNamespace(output=str(tmp_path / 'session'), seconds=8, url='unused'))
    result = json.loads((tmp_path / 'session/dataset.json').read_text(encoding='utf-8'))
    assert result['clips'] == []
    assert not list((tmp_path / 'session/clips').glob('*.wav'))


def test_capture_failure_is_not_added_to_dataset(tmp_path, monkeypatch):
    prompts = iter(['START', 'l', 'A', '', 'y', '', 'q'])
    monkeypatch.setattr('builtins.input', lambda prompt='': next(prompts))
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)

    async def bad_capture(*args, **kwargs):
        raise collector.CaptureError('dropped')

    monkeypatch.setattr(collector, 'capture', bad_capture)
    collector.interactive(SimpleNamespace(output=str(tmp_path / 'session'), seconds=8, url='unused'))
    result = json.loads((tmp_path / 'session/dataset.json').read_text(encoding='utf-8'))
    assert result['clips'] == []
    assert not list((tmp_path / 'session/clips').glob('*.wav'))


def test_playback_between_snapshots_is_visible():
    assert collector.playback_observed({'state': 'idle', 'playback_frames': 10},
                                       {'state': 'idle', 'playback_frames': 11})
    assert collector.playback_observed({'state': 'near_end'}, {'state': 'idle'})
    assert not collector.playback_observed({'available': False}, {'available': False})
