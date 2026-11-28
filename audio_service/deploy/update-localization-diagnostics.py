"""Deploy the bounded diagnostic update while retaining partial calibration."""
import argparse
import json
import py_compile
import shutil
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

ROOT = Path('/userdata/audio_service')
FILES = ['src/localization/dsp.py', 'src/localization/service.py',
         'tests/test_localization_dsp.py', 'tests/test_localization_service.py']


def get(path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:8095' + path, timeout=2) as response:
        return json.load(response)


def run(script):
    subprocess.run(['bash', str(ROOT / 'scripts' / script)], check=True, timeout=35)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--recording', action='store_true')
    args = parser.parse_args()
    files = list(FILES)
    if args.recording:
        files += ['src/localization/capture.py', 'src/localization/recording.py',
                  'src/localization_main.py', 'tests/test_localization_recording.py']
    current = get('/api/audio/localization/calibration')
    if current['collecting']:
        raise RuntimeError('A user collection is running; finish it before updating')
    archive = ROOT / ('data/localization-recorder-update.tgz' if args.recording
                      else 'data/localization-diagnostic-update.tgz')
    with tarfile.open(archive) as bundle:
        members = bundle.getmembers()
        if {m.name for m in members} != set(files) or any(not m.isfile() for m in members):
            raise RuntimeError('Unexpected update archive members')
    backup = ROOT / 'backups' / time.strftime('before-localization-diagnostics-%Y%m%d-%H%M%S')
    backup.mkdir(parents=True)
    (backup / 'calibration-state.json').write_text(json.dumps(current, allow_nan=False), encoding='utf-8')
    for name in files:
        if (ROOT / name).is_file():
            (backup / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, backup / name)
    draft = ROOT / 'data/localization-calibration-draft.json'
    if draft.exists():
        shutil.copy2(draft, backup / draft.name)
    # The previous worker kept partial templates only in memory. Seed the new
    # worker's separate draft file directly from that authoritative API state.
    value = {'schema': 'm1-localization-calibration-draft/v1', 'sample_rate': 16000,
             'channel_indices': [0, 2, 3], 'scope': 'front_calibration_height',
             'updated_at': time.time(), 'templates': current['draft_templates']}
    temporary = draft.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, allow_nan=False), encoding='utf-8')
    temporary.replace(draft)
    try:
        run('stop-localization.sh')
        with tarfile.open(archive) as bundle:
            for name in files:
                with bundle.extractfile(name) as source, (ROOT / name).open('wb') as target:
                    shutil.copyfileobj(source, target)
                py_compile.compile(str(ROOT / name), doraise=True)
        run('run-localization.sh')
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = get('/api/audio/localization')
            # Playback intentionally skips DSP; a busy speaker therefore has
            # no activity_gates. Validate the capture/processing lifecycle,
            # independently of whether the robot is currently speaking.
            if (status['capture']['online'] and status['metrics']['processed_chunks'] > 0
                    and not status.get('last_error')):
                break
            time.sleep(.2)
        else:
            raise RuntimeError('Updated localization capture/diagnostics did not become ready')
        loaded = get('/api/audio/localization/calibration')
        if (loaded['draft_templates'] != current['draft_templates']
                or loaded['draft_storage']['last_error']):
            raise RuntimeError('Partial calibration was not restored exactly')
        print(json.dumps({'updated': True, 'backup': str(backup),
                          'retained_drafts': [item['label'] for item in loaded['draft_templates']],
                          'pid': status['pid'], 'capture_online': status['capture']['online'],
                          'activity_gates': status.get('activity_gates'),
                          'thresholds': status.get('effective_thresholds'),
                          'playback': status.get('playback')}), flush=True)
    except Exception:
        run('stop-localization.sh')
        for name in files:
            if (backup / name).is_file():
                shutil.copy2(backup / name, ROOT / name)
        run('run-localization.sh')
        print(json.dumps({'restored_source': str(backup), 'partial_drafts_saved': str(draft)}), flush=True)
        raise


if __name__ == '__main__':
    main()
