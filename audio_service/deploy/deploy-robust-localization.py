"""Roll out sound tracking changes without replacing calibration or audio I/O."""
import hashlib
import json
import py_compile
import shutil
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

AUDIO = Path('/userdata/audio_service')
DASHBOARD = Path('/userdata/developer/dashboard')
GROUPS = {
    'audio': (AUDIO, [
        'src/localization/dsp.py', 'src/localization/service.py',
        'src/localization/calibration_quality.py', 'src/localization/recent_observation.py',
        'tests/test_localization_dsp.py', 'tests/test_localization_noise_profile.py', 'tests/test_localization_service.py',
        'tests/test_localization_calibration_quality.py', 'tests/test_recent_observation.py',
        'tests/fixtures/calibration-right-20261114.json',
    ]),
    'dashboard': (DASHBOARD, [
        'src/sound_localization_client.py', 'static/app.js',
        'tests/test_sound_localization_client.py', 'tests/test_sound_localization_ui.cjs',
    ]),
}
BASELINES = {
    ('audio', 'src/localization/dsp.py'): '01742a054569f164515768c82b14885e001aa3e570b785d02e3e554472e47ba8',
    ('audio', 'src/localization/service.py'): 'd23cb106f368c0a3ab166f9c16f7e413206ceca9a8653fcaa182657e4c00602a',
    ('dashboard', 'src/sound_localization_client.py'): '2996819e1ee4f01884841ad47a0a2ba5605327f1f2b8c2e1fc17eeef5a0849c0',
    ('dashboard', 'static/app.js'): 'a45adc05baee38c957e54a06ce5d490f548482514f06962974799bd2a7e2e58d',
}


def get(port, path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f'http://127.0.0.1:{port}{path}', timeout=3) as response:
        return json.load(response)


def run(root, script):
    subprocess.run(['bash', str(root / 'scripts' / script)], check=True, timeout=40)


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    calibration = get(8095, '/api/audio/localization/calibration')
    if calibration['collecting']:
        raise RuntimeError('An interactive calibration is running')
    for path in (AUDIO / 'data/localization-recordings').glob('*.json'):
        if json.loads(path.read_text()).get('status') in ('recording', 'writing'):
            raise RuntimeError('An interactive raw recording is running')
    motion = get(8080, '/api/motion/status')
    command = motion.get('command') or {}
    if command.get('phase') in ('created', 'sending', 'vendor_accepted', 'observing', 'observed_running'):
        raise RuntimeError('Dashboard has an active motion command')
    if get(8080, '/api/audio/head-tracking').get('enabled'):
        raise RuntimeError('Head tracking is active; leave its runtime untouched')
    for (group, name), expected in BASELINES.items():
        root = GROUPS[group][0]
        if file_hash(root / name) != expected:
            raise RuntimeError(f'{group}/{name} changed since inspection; merge before rollout')
    archive = AUDIO / 'data/robust-localization-update.tgz'
    expected_members = {f'{group}/{name}' for group, (_, names) in GROUPS.items() for name in names}
    with tarfile.open(archive) as bundle:
        members = bundle.getmembers()
        if {item.name for item in members} != expected_members or any(not item.isfile() for item in members):
            raise RuntimeError('Unexpected rollout archive members')
    model_path = AUDIO / 'data/localization-calibration.json'
    model_hash = file_hash(model_path)
    backup = AUDIO / 'backups' / time.strftime('before-robust-localization-%Y%m%d-%H%M%S')
    backup.mkdir(parents=True)
    (backup / 'calibration-state.json').write_text(json.dumps(calibration), encoding='utf-8')
    shutil.copy2(model_path, backup / 'active-model.json')
    for group, (root, names) in GROUPS.items():
        for name in names:
            if (root / name).is_file():
                target = backup / group / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / name, target)
    try:
        run(DASHBOARD, 'stop.sh')
        run(AUDIO, 'stop-localization.sh')
        with tarfile.open(archive) as bundle:
            for group, (root, names) in GROUPS.items():
                for name in names:
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.extractfile(f'{group}/{name}') as source, target.open('wb') as output:
                        shutil.copyfileobj(source, output)
                    if target.suffix == '.py':
                        py_compile.compile(str(target), doraise=True)
        run(AUDIO, 'run-localization.sh')
        run(DASHBOARD, 'run.sh')
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            state = get(8095, '/api/audio/localization')
            if state['capture']['online'] and state.get('status') == 'ok':
                break
            time.sleep(.2)
        else:
            raise RuntimeError('Localization did not become healthy')
        policy = state['runtime_policy']
        assert policy['temporal_confirmation_frames'] == 2
        assert 'recent_observation' in state
        assert state['calibration']['active_quality']['quality'] == 'limited'
        assert file_hash(model_path) == model_hash, 'Active model changed during source rollout'
        proxy = get(8080, '/api/audio/source-localization')
        assert 'recent_observation' in proxy and proxy['calibrated']
        audio = get(8091, '/api/health')
        assert audio['input']['online']
        print(json.dumps({'deployed': True, 'backup': str(backup), 'model_unchanged_sha256': model_hash,
                          'runtime_policy': policy, 'localization_pid': state['pid'],
                          'audio_input_online': audio['input']['online'],
                          'active_quality': state['calibration']['active_quality']['quality']}), flush=True)
    except Exception:
        for root, script in ((DASHBOARD, 'stop.sh'), (AUDIO, 'stop-localization.sh')):
            try:
                run(root, script)
            except Exception as error:
                print(f'Recovery stop failed: {error}', flush=True)
        for group, (root, names) in GROUPS.items():
            for name in names:
                if (backup / group / name).is_file():
                    shutil.copy2(backup / group / name, root / name)
        run(AUDIO, 'run-localization.sh')
        run(DASHBOARD, 'run.sh')
        print(json.dumps({'restored_backup': str(backup)}), flush=True)
        raise


if __name__ == '__main__':
    main()
