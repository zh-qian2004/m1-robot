import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('supervisor', Path(__file__).with_name('edge-supervisor.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class HealthTests(unittest.TestCase):
    def test_backend_failure_is_not_healthy(self):
        module.fetch = lambda *_: dict(status='ready', backend=dict(ok=False, status='error'))
        with self.assertRaisesRegex(RuntimeError, 'backend'):
            module.healthy()

    def test_gateway_without_microphone_is_not_healthy(self):
        def fetch(port):
            return dict(status='ready', backend=dict(ok=True, status='ready')) if port == 18889 else dict(input=dict(online=True, consumer_details=[]))
        module.fetch = fetch
        with self.assertRaisesRegex(RuntimeError, 'microphone'):
            module.healthy()

    def test_closed_microphone_is_not_healthy(self):
        module.fetch = lambda port: dict(status='ready', backend=dict(ok=True, status='ready')) if port == 18889 else dict(input=dict(online=True, consumer_details=[dict(name='ws-input-old', closed=True)]))
        with self.assertRaises(RuntimeError):
            module.healthy()

    def test_connected_agent_is_healthy(self):
        module.fetch = lambda port: dict(status='ready', backend=dict(ok=True, status='ready')) if port == 18889 else dict(input=dict(online=True, consumer_details=[dict(name='ws-input-live', closed=False)]))
        module.healthy()

    def test_dead_or_reused_pid_is_not_agent(self):
        with tempfile.TemporaryDirectory() as temp:
            module.BASE = Path(temp)
            (module.BASE / 'run').mkdir()
            for value in ('0', '1', '999999999', 'invalid'):
                (module.BASE / 'run/agent.pid').write_text(value)
                self.assertFalse(module.worker_alive())


class RetryTests(unittest.TestCase):
    def run_loop(self, temp, count, **changes):
        class Event:
            checks = 0
            delays = []
            def is_set(self):
                return self.checks >= count
            def wait(self, seconds):
                self.delays.append(seconds)
                self.checks += 1
        event = Event()
        state = []
        with patch.multiple(module, BASE=Path(temp), STOP=event, **changes), patch.object(module, 'publish', side_effect=lambda *args: state.append(args)), patch.object(module.signal, 'signal'):
            module.main()
        return state, event.delays

    def test_unavailable_dependencies_are_retried(self):
        from unittest.mock import Mock
        control = Mock()
        dependencies = Mock(side_effect=[OSError('network not ready'), None])
        with tempfile.TemporaryDirectory() as temp, patch.object(module.socket, 'create_connection'):
            states, delays = self.run_loop(temp, 2, worker_alive=lambda: False, dependencies=dependencies, control=control, healthy=lambda: None)
        self.assertEqual(dependencies.call_count, 2)
        control.assert_called_once_with('start-worker')
        self.assertIn(('retrying', 'network not ready'), states)
        self.assertIn(('healthy', ''), states)
        self.assertEqual(delays[0], 5)

    def test_manual_stop_does_not_restart_worker(self):
        from unittest.mock import Mock
        control = Mock()
        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp) / 'run'
            run.mkdir()
            (run / 'manual-stop').touch()
            states, _ = self.run_loop(temp, 2, control=control)
        control.assert_not_called()
        self.assertIn(('paused', ''), states)


if __name__ == '__main__':
    unittest.main()
