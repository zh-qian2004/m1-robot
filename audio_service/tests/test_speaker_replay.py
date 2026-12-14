"""Offline runner boundary tests; no hardware, network or real recordings."""
import importlib.util
import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/test_speaker_learning.py'
spec = importlib.util.spec_from_file_location('speaker_replay', SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class Provider:
    name = 'fake'

    def load(self):
        return {'provider': self.name, 'dimension': 3}

    def embed(self, pcm, sample_rate=16000):
        return [1.0, 0.0, 0.0]


def wav_file(path, value=2000, channels=1):
    with wave.open(str(path), 'wb') as wav:
        wav.setparams((channels, 2, 16000, 0, 'NONE', 'not compressed'))
        wav.writeframes(value.to_bytes(2, 'little', signed=True) * 48000 * channels)


def dataset(tmp_path, clips):
    path = tmp_path / 'dataset.json'
    path.write_text(json.dumps({'clips': clips}), encoding='utf-8')
    return path


def test_duplicate_audio_cannot_leak_into_evaluation(tmp_path):
    wav_file(tmp_path / 'a.wav')
    wav_file(tmp_path / 'b.wav')
    path = dataset(tmp_path, [{'path': 'a.wav'}, {'path': 'b.wav', 'phase': 'evaluate'}])
    with pytest.raises(ValueError, match='Repeated audio'):
        runner.load_dataset(path)


def test_wrong_wav_format_is_not_silently_reinterpreted(tmp_path):
    wav_file(tmp_path / 'a.wav', channels=2)
    with pytest.raises(ValueError, match='mono PCM16'):
        runner.load_dataset(dataset(tmp_path, [{'path': 'a.wav'}]))


@pytest.mark.asyncio
async def test_real_pipeline_registers_then_evaluates_without_touching_seed(tmp_path):
    root = Path(__file__).resolve().parents[1]
    seed = tmp_path / 'production.json'
    seed.write_text('{"items": []}', encoding='utf-8')
    original_seed = seed.read_bytes()
    cfg = json.loads((root / 'config/speaker.json').read_text(encoding='utf-8'))
    cfg['registry_path'] = str(seed)
    config = tmp_path / 'config.json'
    config.write_text(json.dumps(cfg), encoding='utf-8')
    clips = []
    learn_count = cfg['learning']['min_samples']
    for i in range(learn_count + 1):
        wav_file(tmp_path / f'{i}.wav', value=2000 + i)
        clips.append({'path': f'{i}.wav', 'label': 'A', 'phase': 'learn' if i < learn_count else 'evaluate'})
    args = SimpleNamespace(service_root=str(root), config=str(config),
        manifest=str(dataset(tmp_path, clips)), output=str(tmp_path / 'run'),
        seed_registry=str(seed), realtime=False)
    report = await runner.replay(args, provider=Provider())
    assert seed.read_bytes() == original_seed
    assert len(report['registrations']) == 1
    assert report['metrics']['correct_known'] == 1
    assert report['evaluation_registry_unchanged']
    assert report['final_profiles'][0]['voiced_ms'] >= 10000
    assert report['duplicate_identities'] == {}
    assert report['service_status']['input']['gap_count'] == 0


def test_missing_registration_is_not_reported_as_successful_unknown_rejection():
    clips = [{'index': 0, 'phase': 'learn', 'label': 'A'},
             {'index': 1, 'phase': 'evaluate', 'label': 'A'}]
    events = [{'clip_index': 1, 'phase': 'evaluate', 'label': 'A',
               'event': {'type': 'speaker.identity', 'speaker_turn_id': 't', 'status': 'no_profiles'}}]
    result = runner.summarise(events, clips, {})
    assert result['metrics']['missed_known'] == 1
    assert result['learn_labels_without_identity'] == ['A']


def test_mixed_identity_and_false_accept_are_visible():
    events = []
    for i, label in enumerate(['A', 'B']):
        events.append({'clip_index': i, 'phase': 'learn', 'label': label,
            'event': {'type': 'speaker.identity', 'speaker_turn_id': f't{i}', 'status': 'unknown'}})
    events.append({'phase': 'learn', 'label': 'B', 'event': {'type': 'speaker.auto_registered',
        'speaker_id': 'guest-mixed', 'evidence': ['t0', 't1']}})
    events.append({'clip_index': 2, 'phase': 'evaluate', 'label': '__negative__',
        'event': {'type': 'speaker.identity', 'speaker_turn_id': 't2',
                  'status': 'verified', 'speaker_id': 'guest-mixed'}})
    result = runner.summarise(events, [], {})
    assert result['registrations'][0]['mixed_labels']
    assert result['metrics']['false_accept'] == 1
    assert not result['label_bindings']
