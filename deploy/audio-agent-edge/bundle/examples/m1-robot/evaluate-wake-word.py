"""Offline evaluation of user-labelled recordings; never opens a microphone."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import time
import wave
import numpy as np
from wake_asr import SenseVoiceWakeRecognizer, SpeechSegmenter, matches_wake_phrase


def evaluate(args):
    manifest_path = Path(args.manifest).resolve()
    dataset = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    if dataset.get('schema') != 'm1-wake-dataset/v1' or not dataset.get('user_initiated'):
        raise ValueError('Expected a user-initiated, labelled wake dataset')
    source = Path(__file__).with_name('native-wake-word.py')
    spec = importlib.util.spec_from_file_location('m1_wake_worker', source)
    worker = importlib.util.module_from_spec(spec); spec.loader.exec_module(worker)
    keywords = args.keywords.read_text() if args.keywords else '\n'.join(
        re.findall(r"'(n ǐ h ǎo [^']+@你好M1)'", Path(__file__).with_name('wake-word.mjs').read_text())) + '\n'
    if not keywords.strip():
        raise ValueError('No wake keywords configured')
    kws = worker.create_spotter(args.model, keywords, args.threshold)
    asr = SenseVoiceWakeRecognizer(args.asr_model) if args.asr_model else None
    rows = []; hashes = set()
    for sample in dataset['samples']:
        if type(sample.get('label')) is not bool:
            raise ValueError('Every sample needs an explicit boolean human label')
        path = (manifest_path.parent / sample['file']).resolve()
        if not path.is_relative_to(manifest_path.parent):
            raise ValueError('Sample outside dataset')
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != sample['sha256'] or digest in hashes:
            raise ValueError('Changed or duplicate sample: ' + sample['file'])
        hashes.add(digest)
        with wave.open(str(path)) as wav:
            if (wav.getframerate(),wav.getnchannels(),wav.getsampwidth(),wav.getcomptype()) != (16000,1,2,'NONE'):
                raise ValueError('Expected PCM16 16kHz mono WAV')
            pcm=wav.readframes(wav.getnframes())
        stream=kws.create_stream(); hits=[]; started=time.perf_counter()
        padded=pcm+bytes(16000)
        for offset in range(0,len(padded),3200):
            stream.accept_waveform(16000,np.frombuffer(padded[offset:offset+3200],dtype='<i2').astype(np.float32)/32768)
            while kws.is_ready(stream):
                kws.decode_stream(stream)
                if kws.get_result(stream):
                    hits.append(offset/32000);kws.reset_stream(stream)
        path_used = 'kws' if hits else None
        if not hits and asr is not None:
            vad = SpeechSegmenter()
            for offset in range(0,len(padded),320):
                samples = np.frombuffer(padded[offset:offset+320],dtype='<i2').astype(np.float32)/32768
                if any(matches_wake_phrase(asr.recognize(segment)) for segment in vad.accept(samples)):
                    hits.append(offset/32000);path_used='local_asr';break
        rows.append(dict(file=sample['file'],expected=sample['label'],detected=bool(hits),hits_seconds=hits,
            source=path_used,duration_seconds=len(pcm)/32000,processing_ms=round((time.perf_counter()-started)*1000,2)))
    tp=sum(x['expected'] and x['detected'] for x in rows)
    fn=sum(x['expected'] and not x['detected'] for x in rows)
    fp=sum(not x['expected'] and x['detected'] for x in rows)
    tn=sum(not x['expected'] and not x['detected'] for x in rows)
    accuracy=(tp+tn)/len(rows) if rows else None
    recall=tp/(tp+fn) if tp+fn else None
    sufficient=tp+fn>=10 and tn+fp>=10 and dataset.get('split')=='validation'
    false_positive_rate=fp/(fp+tn) if fp+tn else None
    passed=bool(sufficient and accuracy>args.target and recall>args.target
                and false_positive_rate<1-args.target)
    return dict(schema='m1-wake-evaluation/v1',split=dataset.get('split'),target=args.target,
        engine='kws+local_asr' if asr is not None else 'kws',
        threshold=args.threshold,keyword_sha256=hashlib.sha256(keywords.encode()).hexdigest(),
        tp=tp,fn=fn,fp=fp,tn=tn,accuracy=accuracy,recall=recall,
        false_positive_rate=false_positive_rate,
        sufficient_for_acceptance=sufficient,passed=passed,
        scope='Only this labelled dataset; this does not certify other speakers or acoustic conditions.',samples=rows)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest',required=True)
    parser.add_argument('--model',required=True)
    parser.add_argument('--asr-model',help='Enable independent local ASR fallback in evaluation')
    parser.add_argument('--keywords',type=Path)
    parser.add_argument('--threshold',type=float,default=.25)
    parser.add_argument('--target',type=float,default=.9)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    if not 0<args.threshold<=1 or not 0<args.target<1:parser.error('Invalid threshold or target')
    report=evaluate(args);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({k:v for k,v in report.items() if k!='samples'},ensure_ascii=False))
    raise SystemExit(0 if report['passed'] else 2)
