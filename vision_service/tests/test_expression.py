import sys
import time
import unittest
from pathlib import Path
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
        def decide(*_):raise RuntimeError('test offline')
        self.s._decide=decide
        self.s.start()
        try:
            self.s.update(dict(self.p, analysis=dict(response_id='r', assistant_text='hello')))
            deadline=time.monotonic()+1
            while self.s.failure is None and time.monotonic()<deadline:time.sleep(.01)
            self.assertEqual(self.s.failure,'test offline')
            self.assertTrue(self.s.controller.thread.is_alive())
        finally:self.s.stop()
