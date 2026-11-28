"""Deploy the validated profile mode and measured partial templates together."""
import json
import py_compile
import shutil
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

ROOT = Path('/userdata/audio_service')
FILES = [
    'src/localization/dsp.py', 'src/localization/noise_profile.py', 'src/localization/profile_config.py',
    'src/localization/service.py', 'src/localization_main.py',
    'tests/test_localization_dsp.py', 'tests/test_localization_noise_profile.py',
    'tests/test_localization_service.py', 'config/localization.json',
    'data/localization-noise-profile.npz', 'data/localization-calibration-draft.json',
]


def get(path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:8095' + path, timeout=3) as response:
        return json.load(response)


def run(script):
    subprocess.run(['bash', str(ROOT / 'scripts' / script)], check=True, timeout=35)


def template_signature(templates):
    return sorted((item['label'], item['azimuth_deg'], tuple(item['delays_samples'])) for item in templates)


def main():
    current = get('/api/audio/localization/calibration')
    if current['collecting']:
        raise RuntimeError('An interactive calibration is running; finish it before updating')
    # Do not interrupt an explicitly requested raw diagnostic recording either.
    for path in (ROOT / 'data/localization-recordings').glob('*.json'):
        if json.loads(path.read_text()).get('status') in ('recording', 'writing'):
            raise RuntimeError('A raw recording is still running; finish it before updating')
    archive = ROOT / 'data/localization-noise-profile-update.tgz'
    with tarfile.open(archive) as bundle:
        members = bundle.getmembers()
        if {item.name for item in members} != set(FILES) or any(not item.isfile() for item in members):
            raise RuntimeError('Unexpected profile update archive members')
        expected_draft = json.load(bundle.extractfile('data/localization-calibration-draft.json'))
    backup = ROOT / 'backups' / time.strftime('before-localization-noise-profile-%Y%m%d-%H%M%S')
    backup.mkdir(parents=True)
    (backup / 'calibration-state.json').write_text(json.dumps(current), encoding='utf-8')
    for name in FILES + ['data/localization-calibration.json']:
        if (ROOT / name).is_file():
            (backup / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, backup / name)
    try:
        run('stop-localization.sh')
        with tarfile.open(archive) as bundle:
            for name in FILES:
                target = ROOT / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(name) as source, target.open('wb') as output:
                    shutil.copyfileobj(source, output)
                if target.suffix == '.py':
                    py_compile.compile(str(target), doraise=True)
                if name.startswith('data/'):
                    target.chmod(0o600)
        run('run-localization.sh')
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            status = get('/api/audio/localization')
            if (status['capture']['online'] and status['metrics']['processed_chunks'] > 0
                    and not status.get('last_error')):
                break
            time.sleep(.2)
        else:
            raise RuntimeError('Profile capture/processing did not become healthy')
        state = get('/api/audio/localization/calibration')
        if template_signature(state['draft_templates']) != template_signature(expected_draft['templates']):
            raise RuntimeError('Measured partial templates did not load exactly')
        if (state.get('noise_profile_id') != expected_draft['noise_profile_id']
                or state.get('processing_version') != expected_draft['processing_version']):
            raise RuntimeError('Profile or processing version did not match the measured templates')
        if state['calibrated'] or state['draft_storage'].get('last_error'):
            raise RuntimeError('Unexpected calibration state; right template is still required')
        print(json.dumps({'deployed': True, 'backup': str(backup), 'pid': status['pid'],
                          'draft_labels': [item['label'] for item in state['draft_templates']],
                          'calibrated': state['calibrated'], 'capture_online': status['capture']['online'],
                          'noise_profile_id': state.get('noise_profile_id'),
                          'processing_version': state.get('processing_version'),
                          'analysis_window_ms': status.get('analysis_window_ms')}), flush=True)
    except Exception:
        run('stop-localization.sh')
        for name in FILES + ['data/localization-calibration.json']:
            if (backup / name).is_file():
                shutil.copy2(backup / name, ROOT / name)
        run('run-localization.sh')
        print(json.dumps({'restored_backup': str(backup)}), flush=True)
        raise


if __name__ == '__main__':
    main()
