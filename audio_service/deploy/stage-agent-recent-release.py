"""Derive an isolated, verified Agent release with one sound-summary change."""
import hashlib
import json
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

BASE = Path('/userdata/developer/audio-agent')
NODE = BASE / 'runtime/node/bin/node'


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def main():
    payload = json.loads(Path('/userdata/audio_service/data/agent-recent-payload.json').read_text())
    current = (BASE / 'run/active-release').read_text().strip()
    if not re.fullmatch(r'edge-\d{8}-\d{6}-[0-9a-f]{7}-[0-9a-f]{8}', current):
        raise RuntimeError('Unexpected active release name')
    original = BASE / 'releases' / current
    subprocess.run([str(NODE), str(original / 'verify-release.mjs'), str(original)], check=True)
    target_name = 'examples/m1-robot/robot-tools.mjs'
    text = (original / target_name).read_text()
    start = text.index('function summarizeSoundLocalization(')
    end = text.index('\nexport class M1RobotTools', start)
    existing = text[start:end].strip()
    if digest(existing) == payload['new_function_sha256']:
        print(json.dumps({'already_current': True, 'release': current}), flush=True)
        return
    reviewed = payload.get('reviewed_old_function_sha256', [payload['old_function_sha256']])
    if digest(existing) not in reviewed:
        raise RuntimeError('Active sound-summary function changed; review before applying')
    if digest(payload['function']) != payload['new_function_sha256']:
        raise RuntimeError('Invalid staged sound-summary payload')
    patched = text[:start] + payload['function'] + '\n' + text[end:]
    marker = "tool('m1_locate_sound', '"
    description_start = patched.index(marker) + len(marker)
    description_end = patched.index("', {", description_start)
    description = patched[description_start:description_end]
    if 'observation_state=recent' not in description:
        patched = (patched[:description_end] + payload['description_addition'] + patched[description_end:])
    stage = BASE / 'releases' / ('sound-recent-stage-' + uuid.uuid4().hex)
    shutil.copytree(original, stage, symlinks=True)
    (stage / target_name).write_text(patched, encoding='utf-8')
    subprocess.run([str(NODE), '--check', str(stage / target_name)], check=True)
    manifest = json.loads((stage / 'release-manifest.json').read_text())
    for item in manifest['files']:
        item['sha256'] = hashlib.sha256((stage / item['path']).read_bytes()).hexdigest()
    tree = digest(''.join(f"{item['sha256']} {item['path']}\n" for item in manifest['files']))
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    name = f"edge-{timestamp}-{manifest['sourceCommit'][:7]}-{tree[:8]}"
    manifest.update(release=name, sourceDirty=True, sourceTreeSha256=tree,
                    builtAtUtc=datetime.now(timezone.utc).isoformat(),
                    derivedFrom=current, patch='m1_locate_sound_recent_observation')
    (stage / 'release-manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    subprocess.run([str(NODE), str(stage / 'verify-release.mjs'), str(stage)], check=True)
    target = BASE / 'releases' / name
    if target.exists():
        raise RuntimeError('Derived release already exists; inspect before retrying')
    stage.rename(target)
    plan = {'staged': True, 'release': name, 'derived_from': current, 'tree': tree,
            'function_sha256': payload['new_function_sha256']}
    (BASE / 'run/sound-recent-release.json').write_text(json.dumps(plan), encoding='utf-8')
    print(json.dumps(plan), flush=True)
    if '--activate' in sys.argv:
        if (BASE / 'run/active-release').read_text().strip() != current:
            raise RuntimeError('Another release became active; staged update was left inactive')
        subprocess.run(['bash', str(BASE / 'scripts/activate-release.sh'), name], check=True, timeout=160)
        if (BASE / 'run/active-release').read_text().strip() != name:
            raise RuntimeError('Active release changed during activation; inspect runtime')
        subprocess.run(['bash', str(BASE / 'scripts/edge-service.sh'), 'status'], check=True, timeout=15)


if __name__ == '__main__':
    main()
