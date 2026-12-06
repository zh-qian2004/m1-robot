"""Native CPU keyword spotting worker; JSON lines over private stdio."""
import base64
import hashlib
import json
import pathlib
import sys
import time
import os
import threading
import numpy as np
import sherpa_onnx
from wake_asr import LocalWakeFallback

EMIT_LOCK = threading.Lock()


def emit(value):
    with EMIT_LOCK:
        print(json.dumps(value, ensure_ascii=False), flush=True)


def create_spotter(directory, keywords, threshold):
    directory = pathlib.Path(directory)
    vocabulary = {line.rsplit(' ', 1)[0] for line in (directory / 'tokens.txt').read_text().splitlines()}
    missing = {token for line in keywords.splitlines() for token in line.split()
               if not token.startswith(('@', ':', '#')) and token not in vocabulary}
    if missing:
        raise ValueError('Unknown wake-word tokens: ' + ', '.join(sorted(missing)))
    keyword_file = directory / ('m1-' + hashlib.sha256(keywords.encode()).hexdigest()[:12] + '.keywords.txt')
    keyword_file.write_text(keywords, encoding='utf-8')
    return sherpa_onnx.KeywordSpotter(
        tokens=str(directory / 'tokens.txt'),
        encoder=str(directory / 'encoder-epoch-13-avg-2-chunk-8-left-64.int8.onnx'),
        decoder=str(directory / 'decoder-epoch-13-avg-2-chunk-8-left-64.onnx'),
        joiner=str(directory / 'joiner-epoch-13-avg-2-chunk-8-left-64.int8.onnx'),
        keywords_file=str(keyword_file), num_threads=1,
        keywords_threshold=float(threshold), provider='cpu',
    )


def main():
    directory = pathlib.Path(sys.argv[1])
    keywords = base64.b64decode(sys.argv[2]).decode('utf-8')
    kws = create_spotter(directory, keywords, sys.argv[3])
    stream = kws.create_stream()
    generation = 0
    fallback_directory = os.environ.get('M1_WAKE_ASR_MODEL_DIR', '')
    fallback = LocalWakeFallback(fallback_directory, emit) if fallback_directory else None
    emit({'type': 'ready'})
    for line in sys.stdin:
        event = json.loads(line)
        if event['type'] == 'reset':
            stream = kws.create_stream()
            generation = event['generation']
            if fallback is not None:
                fallback.reset(generation)
            emit({'type': 'reset.done', 'generation': generation})
        elif event['type'] == 'audio':
            started = time.perf_counter()
            pcm = base64.b64decode(event['audio'])
            samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768
            if fallback is not None:
                fallback.accept(samples, generation)
            stream.accept_waveform(event.get('sampleRate', 16000), samples)
            while kws.is_ready(stream):
                kws.decode_stream(stream)
                keyword = kws.get_result(stream)
                if keyword:
                    emit({'type': 'detected', 'source': 'kws', 'generation': generation, 'keyword': keyword})
                    kws.reset_stream(stream)
            emit({'type': 'processed', 'processing_ms': (time.perf_counter() - started) * 1000,
                  'audio_ms': len(samples) * 1000 / event.get('sampleRate', 16000)})
    if fallback is not None:
        fallback.stop()


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        emit({'type': 'error', 'message': str(exc)})
        sys.exit(1)
