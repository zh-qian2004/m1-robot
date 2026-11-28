"""Apply the staged API/UI integration with a narrow backup and recovery."""
import json
import os
import py_compile
import shutil
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

AUDIO = Path('/userdata/audio_service')
DASHBOARD = Path('/userdata/developer/dashboard')
GROUPS = [
    (AUDIO, 'audio-facade.tgz', ['src/main.py', 'scripts/run.sh', 'scripts/stop.sh']),
    (DASHBOARD, 'dashboard-localization.tgz', [
        'src/main.py', 'src/sound_localization_client.py', 'static/app.js',
        'static/index.html', 'static/sound-localization.css',
        'tests/test_sound_localization_client.py', 'tests/test_sound_localization_ui.cjs']),
]


def command(root, script):
    subprocess.run(['bash', str(root / 'scripts' / script)], check=True, timeout=65)


def health(port, path='/api/health'):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}{path}', timeout=2) as response:
        return json.load(response)


def main():
    backup = AUDIO / 'backups' / time.strftime('before-localization-ui-%Y%m%d-%H%M%S')
    backup.mkdir(parents=True)
    for index, (root, archive, paths) in enumerate(GROUPS):
        # Validate every staged member before modifying any deployed file.
        with tarfile.open(AUDIO / 'data' / archive, 'r:gz') as bundle:
            members = {member.name: member for member in bundle.getmembers()}
            if set(members) != set(paths) or any(not member.isfile() for member in members.values()):
                raise RuntimeError(f'Unexpected archive contents: {archive}')
        for name in paths:
            source = root / name
            if source.exists():
                target = backup / str(index) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
    try:
        for root, archive, paths in GROUPS:
            with tarfile.open(AUDIO / 'data' / archive, 'r:gz') as bundle:
                for name in paths:
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.extractfile(name) as source, target.open('wb') as output:
                        shutil.copyfileobj(source, output)
                    if target.suffix == '.py':
                        py_compile.compile(str(target), doraise=True)
                    if target.suffix == '.sh':
                        subprocess.run(['bash', '-n', str(target)], check=True)
        command(DASHBOARD, 'stop.sh')
        command(AUDIO, 'stop.sh')
        command(AUDIO, 'run.sh')
        command(DASHBOARD, 'run.sh')
        result = {str(port): health(port) for port in (8091, 8095, 8080)}
        result['localization'] = {
            key: value for key, value in health(8080, '/api/audio/source-localization').items()
            if key in ('online', 'valid', 'reason', 'calibrated', 'source', 'pid')
        }
        print(json.dumps({'deployed': True, 'backup': str(backup), 'health': result}), flush=True)
    except Exception:
        for index, (root, _archive, paths) in enumerate(GROUPS):
            for name in paths:
                source = backup / str(index) / name
                if source.is_file():
                    shutil.copy2(source, root / name)
        for root in (AUDIO, DASHBOARD):
            try:
                command(root, 'stop.sh')
                command(root, 'run.sh')
            except Exception as error:
                print(f'Recovery error for {root}: {error}', flush=True)
        print(json.dumps({'restored_backup': str(backup)}), flush=True)
        raise


if __name__ == '__main__':
    main()
