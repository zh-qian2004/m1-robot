"""Visual output: leased LCD controller and bounded asynchronous decisions."""
import collections
import http.client
import json
import logging
import os
import ssl
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

from expression_control import ExpressionController, EMOTIONS

LOG = logging.getLogger('vision_service.expression')
DESCRIPTIONS = {
    'neutral': '平静、中性、事实说明', 'warm': '温和友好、普通问候与感谢',
    'happy': '开心、高兴、积极反馈', 'excited': '强烈兴奋、庆祝、热烈祝贺',
    'confused': '不确定、没听清、需要澄清', 'caring': '关切、安慰、共情与陪伴',
    'wink': '俏皮眨眼', 'love': '喜爱、爱心', 'laugh': '开怀大笑、幽默',
    'sad': '悲伤哭泣的角色表达', 'angry': '生气的角色表达',
    'surprised': '吃惊、惊讶', 'reject': '拒绝、不赞同的角色表达',
}


class ExpressionService:
    def __init__(self, publish, config):
        self.controller = ExpressionController(publish)
        self.config = config
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.pending = None
        self.seen = collections.deque(maxlen=128)
        self.connection = None
        self.latest = None
        self.target_key = None
        self.failure = None

    def start(self):
        self.controller.start()
        self.thread = threading.Thread(target=self._run, name='expression-decision', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.wake.set()
        self.thread.join(timeout=2)
        self.controller.stop()

    def update(self, payload):
        c = self.controller
        with c.lock:
            previous = (c.session_id, c.turn_id, c.emotion, c.intensity, c.emotion_until)
            result = c.update(payload)
            # Connector heartbeats carry state only; retain the visual service's
            # decision instead of replacing it with a neutral placeholder.
            if (result.get('accepted') and previous[:2] == (c.session_id, c.turn_id)
                    and c.state not in ('offline', 'sleeping', 'listening')):
                c.emotion, c.intensity, c.emotion_until = previous[2:]
        analysis = payload.get('analysis')
        if result.get('accepted') and isinstance(analysis, dict):
            text = str(analysis.get('assistant_text', ''))[:600]
            response = str(analysis.get('response_id', ''))[:128]
            key = (payload['session_id'], payload.get('turn_id'), response)
            with self.lock:
                if text.strip() and key not in self.seen:
                    self.seen.append(key)
                    self.target_key = key
                    self.pending = (key, str(analysis.get('user_text', ''))[:600], text, time.monotonic())
                    self.wake.set()
        return result

    def status(self):
        result = self.controller.status()
        with self.lock:
            result.update({'owner': 'vision_service', 'decision': self.latest,
                           'decision_error': self.failure, 'catalog': EMOTIONS})
        return result

    def _key(self):
        path = Path(self.config.get('credential_file', '/userdata/vision_service/config/decision.env'))
        try:
            for line in path.read_text().splitlines():
                key, sep, value = line.partition('=')
                if sep and key.strip() == 'DASHSCOPE_API_KEY':
                    return value.strip().strip('\"\'')
        except OSError:
            pass
        return os.environ.get('DASHSCOPE_API_KEY', '')

    def _decide(self, user, assistant):
        url = urlsplit(self.config['endpoint'])
        if url.scheme != 'https':
            raise ValueError('Decision endpoint must use HTTPS')
        credential = self._key()
        if not credential:
            raise RuntimeError('Decision credential missing')
        if self.connection is None:
            self.connection = http.client.HTTPSConnection(url.hostname, url.port or 443, timeout=1.2,
                context=ssl.create_default_context(cafile=self.config.get("ca_file")))
        payload = {'model': 'decision-model-preview', 'state': {'user_text': user, 'assistant_text': assistant},
                   'questions': {
                       'emotion': {'type': 'choice', 'instructions': '判断机器人回复适合表达的屏幕情绪。用户明确要求某表情时优先满足；普通交流结合语境，不复制用户情绪。sad、angry、reject 仅用于明确的表情请求或角色扮演，证据不足选 neutral。', 'criteria': DESCRIPTIONS},
                       'intensity': {'type': 'score', 'instructions': '机器人情绪表达强度', 'criteria': ['轻微、克制', '中等、明显', '强烈、热烈']}}}
        self.connection.request('POST', url.path, json.dumps(payload, ensure_ascii=False).encode(),
                                {'Authorization': 'Bearer '+credential, 'Content-Type': 'application/json'})
        response = self.connection.getresponse()
        data = response.read(65536)
        if response.status != 200:
            raise RuntimeError('Decision HTTP '+str(response.status))
        return json.loads(data)

    def _run(self):
        while not self.stopped.is_set():
            self.wake.wait(.5)
            self.wake.clear()
            with self.lock:
                job, self.pending = self.pending, None
            if not job:
                continue
            key, user, text, queued = job
            if time.monotonic()-queued > 1.5:
                continue
            started = time.monotonic()
            try:
                result = self._decide(user, text)
                elapsed = (time.monotonic()-started)*1000
                answer = result['answers']['emotion']
                emotion = answer['choice']
                if emotion not in EMOTIONS:
                    raise ValueError('Unknown emotion')
                confidence = float(answer.get('confidence', 0))
                intensity = max(0, min(1, float(result['answers']['intensity']['score'])/2))
                applied = False
                c = self.controller
                with c.lock:
                    if (not self.stopped.is_set() and key == self.target_key and (c.session_id, c.turn_id) == key[:2]
                            and c.state not in ('offline', 'sleeping', 'listening')
                            and c.clock() < c.lease_until and time.monotonic()-queued <= 1.5):
                        c.emotion = emotion if confidence >= .5 else 'neutral'
                        c.intensity = intensity
                        c.emotion_until = c.clock()+6
                        applied = True
                with self.lock:
                    self.latest = {'emotion': emotion, 'intensity': intensity, 'confidence': confidence,
                                   'request_ms': round(elapsed, 1), 'model_ms': result.get('latency_ms'),
                                   'applied': applied, 'turn_id': key[1], 'response_id': key[2]}
                    self.failure = None
                LOG.info('decision emotion=%s request_ms=%.1f applied=%s turn=%s', emotion, elapsed, applied, key[1])
            except Exception as error:
                if self.connection:
                    self.connection.close()
                self.connection = None
                with self.lock:
                    self.failure = str(error)
                LOG.warning('decision failed: %s', error)
