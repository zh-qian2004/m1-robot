"""Install the pinned official int8 ASR model; no recording or service restart."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import urllib.request
import uuid

MODEL='sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17'
URL='https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/'+MODEL+'.tar.bz2'
ARCHIVE_SHA256='7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e'
FILES={'model.int8.onnx':239233841,'tokens.txt':315894,'LICENSE':71}


def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for part in iter(lambda:f.read(1048576),b''):h.update(part)
    return h.hexdigest()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--archive',type=Path)
    args=p.parse_args();root=args.root.resolve();root.mkdir(parents=True,exist_ok=True)
    target=root/MODEL
    if (target/'model-manifest.json').is_file():
        manifest=json.loads((target/'model-manifest.json').read_text())
        if manifest['archive_sha256']==ARCHIVE_SHA256 and all((target/n).stat().st_size==size for n,size in FILES.items()):
            print('MODEL_READY',target);return
    if target.exists():raise RuntimeError('Incomplete model directory; inspect it before retrying: '+str(target))
    archive=args.archive
    if archive is None:
        archive=root/(MODEL+'.tar.bz2')
        with urllib.request.urlopen(URL,timeout=120) as response,archive.open('wb') as output:
            shutil.copyfileobj(response,output)
        archive.chmod(0o600)
    if digest(archive)!=ARCHIVE_SHA256:raise RuntimeError('ASR archive checksum mismatch')
    stage=root/('.asr-'+uuid.uuid4().hex);stage.mkdir(mode=0o700)
    installed=set()
    with tarfile.open(archive,mode='r|bz2') as tar:
        for member in tar:
            name=member.name.removeprefix(MODEL+'/')
            if name not in FILES:continue
            if not member.isfile() or member.size!=FILES[name]:raise RuntimeError('Invalid model member: '+name)
            with tar.extractfile(member) as source,(stage/name).open('wb') as output:shutil.copyfileobj(source,output)
            (stage/name).chmod(0o600);installed.add(name)
    if installed!=set(FILES):raise RuntimeError('Incomplete ASR model archive')
    (stage/'model-manifest.json').write_text(json.dumps({'source':URL,'archive_sha256':ARCHIVE_SHA256,'files':{n:digest(stage/n) for n in FILES}},indent=2))
    stage.rename(target)
    print('MODEL_READY',target)


if __name__=='__main__':main()
