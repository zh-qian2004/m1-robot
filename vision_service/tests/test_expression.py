import sys
import time
import unittest
import json
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from expression_service import ExpressionService


class ExpressionTests(unittest.TestCase):
    def setUp(self):
        self.s = ExpressionService(lambda _i: None, {})
        self.p = dict(session_id='s', sequence=1, turn_id='t', state='speaking',
                      emotion='neutral', intensity=0, emotion_remaining_ms=0, lease_ms=6000)

    def test_heartbeat_preserves_decision_and_new_turn_clears(self):
        self.s.update(self.p)
        c = self.s.controller
        c.emotion, c.intensity, c.emotion_until = 'happy', .8, c.clock()+6
        self.s.update(dict(self.p, sequence=2))
        self.assertEqual(c.status()['emotion'], 'happy')
        self.s.update(dict(self.p, sequence=3, turn_id='new'))
        self.assertEqual(c.status()['emotion'], 'neutral')

    def test_analysis_deduplicated_and_latest_only(self):
        p = dict(self.p, analysis=dict(response_id='r', user_text='hello', assistant_text='你好呀！'))
        self.s.update(p)
        first = self.s.pending
        self.s.update(dict(p, sequence=2))
        self.assertIs(first, self.s.pending)
        self.s.update(dict(p, sequence=3, analysis=dict(response_id='next', assistant_text='新的回答。')))
        self.assertEqual(self.s.pending[0][2], 'next')

    def test_late_decision_dropped_after_new_turn(self):
        def decide(*_):
            self.s.update(dict(self.p, sequence=2, turn_id='new'))
            return dict(answers=dict(emotion=dict(choice='happy', confidence=.9), intensity=dict(score=1)))
        self.s._decide = decide
        self.s.start()
        try:
            self.s.update(dict(self.p, analysis=dict(response_id='r', assistant_text='hello')))
            deadline=time.monotonic()+1
            while self.s.latest is None and time.monotonic()<deadline:time.sleep(.01)
            self.assertFalse(self.s.latest['applied'])
        finally:self.s.stop()

    def test_failure_does_not_stop_state_worker(self):
        self.s.latest = {'emotion': 'happy'}
        def decide(*_):raise RuntimeError('test offline')
        self.s._decide=decide
        self.s.start()
        try:
            self.s.update(dict(self.p, analysis=dict(response_id='r', assistant_text='hello')))
            deadline=time.monotonic()+1
            while self.s.failure is None and time.monotonic()<deadline:time.sleep(.01)
            self.assertEqual(self.s.failure,'test offline')
            self.assertIsNone(self.s.latest)
            self.assertTrue(self.s.controller.thread.is_alive())
        finally:self.s.stop()

    def test_openai_chat_completions_adapter(self):
        response_body = json.dumps({
            'choices': [{'message': {'content': json.dumps({
                'emotion': 'warm', 'intensity': .6, 'confidence': .95,
            })}}],
        }).encode()

        class Response:
            status = 200
            def read(self, _limit):
                return response_body

        class Connection:
            def __init__(self, host, port, timeout, context):
                self.host, self.port, self.timeout, self.context = host, port, timeout, context
                self.request_args = None
            def request(self, *args):
                self.request_args = args
            def getresponse(self):
                return Response()

        service = ExpressionService(lambda _i: None, {
            'protocol': 'openai_chat_completions',
            'endpoint': 'https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions',
            'model': 'qwen3.8-flash',
            'timeout_seconds': 2.5,
            'max_age_seconds': 3,
        })
        connection = Connection('', 0, 0, None)
        with mock.patch.object(service, '_key', return_value='test-key'), \
                mock.patch('expression_service.http.client.HTTPSConnection', return_value=connection):
            result = service._decide('谢谢', '不客气，很高兴帮到你。')

        method, path, raw, headers = connection.request_args
        payload = json.loads(raw)
        self.assertEqual(method, 'POST')
        self.assertEqual(path, '/compatible-mode/v1/chat/completions')
        self.assertEqual(headers['Authorization'], 'Bearer test-key')
        self.assertEqual(payload['model'], 'qwen3.8-flash')
        self.assertEqual(payload['response_format'], {'type': 'json_object'})
        self.assertFalse(payload['enable_thinking'])
        self.assertEqual(result['answers']['emotion'], {'choice': 'warm', 'confidence': .95})
        self.assertEqual(result['answers']['intensity']['score'], 1.2)

    def test_openai_chat_completions_rejects_invalid_decision(self):
        with self.assertRaisesRegex(ValueError, 'Invalid decision intensity'):
            self.s._parse_chat_completions({'choices': [{'message': {'content': json.dumps({
                'emotion': 'happy', 'intensity': 2, 'confidence': .9,
            })}}]})
