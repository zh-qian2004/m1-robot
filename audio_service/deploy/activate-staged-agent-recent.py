"""Activate only the reviewed derived release if its base is still current."""
import json
import subprocess
from pathlib import Path

base = Path('/userdata/developer/audio-agent')
plan = json.loads((base / 'run/sound-recent-release.json').read_text())
current = (base / 'run/active-release').read_text().strip()
if current == plan['release']:
    print(json.dumps({'already_active': current}), flush=True)
elif current != plan['derived_from']:
    raise RuntimeError('Another release became active; rebuild from it before activating')
else:
    subprocess.run(['bash', str(base / 'scripts/activate-release.sh'), plan['release']],
                   check=True, timeout=160)
    if (base / 'run/active-release').read_text().strip() != plan['release']:
        raise RuntimeError('Active release changed during activation; inspect before retrying')
subprocess.run(['bash', str(base / 'scripts/edge-service.sh'), 'status'], check=True, timeout=20)
