"""Local speech recognition fallback; bounded RAM only, no audio recording."""
from collections import deque
from pathlib import Path
import re
import threading
import time
import unicodedata
import ctypes
import numpy as np


def matches_wake_phrase(text):
    text = re.sub(r'<\|[^>]*\|>', '', str(text))
    text = unicodedata.normalize('NFKC', text).lower()
    text = ''.join(c for c in text if c.isalnum())
    # Require the complete greeting and robot name; never match M1/你好 alone.
    return bool(re.search(r'你好(?:m(?:1|一|幺|one)|(?:艾姆|爱姆|艾木)(?:1|一|幺))(?![a-z0-9])', text))


class SpeechSegmenter:
    """20 ms energy VAD, with pre-roll, adaptive noise floor and bounded overlap."""
    def __init__(self):
        self.noise_rms = 12.0
        self.reset()

    def reset(self):
        self.residual = np.empty(0, dtype=np.float32)
        self.pre_roll = deque(maxlen=12)
        self.frames = []
        self.voiced = self.silence = self.start_run = 0
        self.active = False

    def accept(self, samples):
        data = np.concatenate((self.residual, samples))
        aligned = len(data) // 320 * 320
        self.residual = data[aligned:].copy()
        candidates = []
        for offset in range(0, aligned, 320):
            frame = data[offset:offset+320].copy()
            rms = float(np.sqrt(np.mean(frame * frame))) * 32768
            threshold = max(60.0, min(500.0, self.noise_rms * 3))
            speech = rms >= threshold
            if not self.active:
                if not speech:
                    self.noise_rms = .98 * self.noise_rms + .02 * min(rms, threshold)
                self.pre_roll.append(frame)
                self.start_run = self.start_run + 1 if speech else 0
                if self.start_run >= 2:
                    self.active = True
                    self.frames = list(self.pre_roll)
                    self.voiced = self.start_run
                    self.silence = 0
                continue
            self.frames.append(frame)
            self.voiced += int(speech)
            self.silence = 0 if speech else self.silence + 1
            if self.silence >= 18 or len(self.frames) >= 160:
                if self.voiced >= 10:
                    candidates.append(np.concatenate(self.frames))
                if self.silence >= 18:
                    tail = self.frames[-12:]
                    self.frames = []; self.active = False
                    self.pre_roll = deque(tail, maxlen=12)
                    self.voiced = self.silence = self.start_run = 0
                else:
                    self.frames = self.frames[-50:]
                    self.voiced = 0; self.silence = 0
        return candidates


class SenseVoiceWakeRecognizer:
    def __init__(self, directory):
        import sherpa_onnx
        directory = Path(directory)
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(directory / 'model.int8.onnx'), tokens=str(directory / 'tokens.txt'),
            language='auto', use_itn=True, num_threads=1, debug=False,
            provider='cpu:' + str(Path(__file__).with_name('wake-asr-onnxruntime.conf')),
        )
        self.trim = getattr(ctypes.CDLL(None), 'malloc_trim', None)

    def recognize(self, samples):
        stream = self.recognizer.create_stream()
        stream.accept_waveform(16000, np.asarray(samples, dtype=np.float32))
        self.recognizer.decode_stream(stream)
        text = stream.result.text
        del stream
        if self.trim is not None:
            self.trim(0)
        return text


class LocalWakeFallback:
    def __init__(self, directory, emit, recognizer_factory=SenseVoiceWakeRecognizer):
        self.emit = emit
        self.directory = directory
        self.recognizer_factory = recognizer_factory
        self.segmenter = SpeechSegmenter()
        self.condition = threading.Condition()
        self.pending = None
        self.generation = 0
        self.closed = False
        self.thread = threading.Thread(target=self._run, name='local-wake-asr', daemon=True)
        self.thread.start()

    def accept(self, samples, generation):
        for candidate in self.segmenter.accept(samples):
            with self.condition:
                # One current inference and at most one recent phrase in RAM.
                self.pending = (candidate, generation, time.monotonic())
                self.condition.notify()

    def reset(self, generation):
        self.segmenter.reset()
        with self.condition:
            self.generation = generation
            self.pending = None

    def stop(self):
        with self.condition:
            self.closed = True; self.pending = None; self.condition.notify()
        self.thread.join(timeout=1)

    def _run(self):
        recognizer = None
        while not self.closed:
            if recognizer is None:
                try:
                    recognizer = self.recognizer_factory(self.directory)
                    self.emit({'type': 'fallback_status', 'ready': True})
                except Exception as exc:
                    self.emit({'type': 'fallback_status', 'ready': False, 'error': str(exc)})
                    with self.condition:
                        self.condition.wait_for(lambda: self.closed, timeout=15)
                    continue
            try:
                with self.condition:
                    self.condition.wait_for(lambda: self.closed or self.pending is not None)
                    if self.closed:
                        return
                    samples, generation, enqueued = self.pending
                    self.pending = None
                started = time.monotonic()
                text = recognizer.recognize(samples)
                matched = matches_wake_phrase(text)
                with self.condition:
                    if self.closed or generation != self.generation:
                        continue
                    # A delayed result must not wake the robot long after speech.
                    fresh = time.monotonic() - enqueued < 5.0
                    self.emit({'type': 'fallback_result', 'matched': matched and fresh,
                               'generation': generation, 'processing_ms': (time.monotonic()-started)*1000,
                               'audio_ms': len(samples)/16, 'stale': not fresh})
                    if matched and fresh:
                        self.emit({'type': 'detected', 'source': 'local_asr',
                                   'generation': generation, 'keyword': '你好M1',
                                   'lookback_ms': len(samples)/16 + (time.monotonic()-enqueued)*1000 + 200})
            except Exception as exc:
                self.emit({'type': 'fallback_status', 'ready': False, 'error': str(exc)})
                recognizer = None
