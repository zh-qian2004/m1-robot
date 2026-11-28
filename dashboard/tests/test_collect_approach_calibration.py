import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/collect-approach-calibration.py'
SPEC = importlib.util.spec_from_file_location('approach_evidence_cli', SCRIPT)
CLI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLI)


class Clock:
    def __init__(self): self.value = 100.
    def __call__(self): return self.value
    def sleep(self, seconds): self.value += seconds


class Client:
    def __init__(self): self.calls = []; self.interrupt = False
    def get(self, path):
        self.calls.append(('GET', path))
        if self.interrupt and path.endswith('/sample'): raise KeyboardInterrupt()
        return {'server_mono':200.,'sensors': {}, 'sound': {}, 'vision': {'available': True}}
    def post(self, path, payload):
        self.calls.append(('POST', path, payload))
        assert path == '/api/approach/calibration/preparation'
        return {'preparation_id': 'owned-preparation'}
    def image(self, path):
        path.write_bytes(b'\xff\xd8\xff\xd9')
        return {'frame_age_seconds': '0.1'}


class ApproachCollectionTest(unittest.TestCase):
    def wizard(self, directory, client, choices=()):
        clock, pending = Clock(), iter(choices)
        def prompt(message):
            if '输入实测前向、左向位置' in message:
                return message.split('例如 ', 1)[1].split('）', 1)[0]
            if message.startswith('输入 a 接受有限证据'):
                return 'a'
            return next(pending, '')
        return CLI.EvidenceCollector(client, Path(directory)/'session', seconds=3, prompt=prompt,
                                     output=lambda _:None, clock=clock, sleep=clock.sleep)

    def test_quit_before_consent_has_no_side_effect_or_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Client(); wizard = self.wizard(directory, client, ['q'])
            with self.assertRaises(CLI.HELPERS.UserQuit): wizard.run()
            self.assertEqual(client.calls, [])
            self.assertFalse(wizard.completed)

    def test_complete_run_only_enables_perception_and_keeps_holdout_roles(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Client(); wizard = self.wizard(directory, client)
            wizard.run()
            manifest = json.loads((wizard.path/'manifest.json').read_text(encoding='utf-8'))
            self.assertTrue(manifest['completed'])
            self.assertFalse(manifest['pcm_recorded'])
            self.assertEqual(manifest['collection_scope'],'diagnostic_evidence_not_completed_calibration')
            self.assertEqual(len(manifest['snapshots']),2)
            self.assertEqual(manifest['base_actions_sent'], 0)
            self.assertEqual(len(manifest['attempts']), 8)
            self.assertEqual(sum(x['dataset_role']=='verification_only' for x in manifest['attempts']), 3)
            posts = [x for x in client.calls if x[0]=='POST']
            self.assertEqual([x[2]['enabled'] for x in posts], [True, False])
            self.assertEqual(posts[-1][2]['preparation_id'], 'owned-preparation')
            self.assertTrue(all(x['included'] for x in manifest['attempts']))
            sample=json.loads((wizard.path/(manifest['attempts'][0]['capture_phase']+'.jsonl')).read_text(encoding='utf-8').splitlines()[0])
            self.assertIn('client_robot_clock_evidence',sample)
            self.assertEqual(manifest['attempts'][0]['robot_server_mono_range'],[200.,200.])

    def test_static_phone_plan_has_only_six_static_development_and_holdout_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Client()
            clock = Clock()

            def prompt(message):
                if '输入实测前向、左向位置' in message:
                    return message.split('例如 ', 1)[1].split('）', 1)[0]
                if message.startswith('输入 a 接受有限证据'):
                    return 'a'
                return ''

            wizard = CLI.EvidenceCollector(
                client, Path(directory) / 'session', seconds=3,
                stages=CLI.STATIC_SIX_PHONE_STAGES,
                plan_name='static-six-phone',
                playback_instruction='手机播放固定测试语音',
                prompt=prompt, output=lambda _: None, clock=clock, sleep=clock.sleep,
            )
            wizard.run()
            manifest = json.loads((wizard.path / 'manifest.json').read_text(encoding='utf-8'))

            self.assertEqual(manifest['plan_name'], 'static-six-phone')
            self.assertEqual(len(manifest['attempts']), 6)
            self.assertEqual(sum(x['dataset_role'] == 'calibration' for x in manifest['attempts']), 3)
            self.assertEqual(sum(x['dataset_role'] == 'verification_only' for x in manifest['attempts']), 3)
            self.assertNotIn('background', {x['phase'] for x in manifest['attempts']})
            self.assertNotIn('visible_motion', {x['phase'] for x in manifest['attempts']})

    def test_lidar_plan_has_two_segments_and_does_not_request_audio_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Client(); clock = Clock(); output = []
            def prompt(message):
                if '输入实测前向、左向位置' in message:
                    return message.split('例如 ', 1)[1].split('）', 1)[0]
                if message.startswith('输入 a 接受有限证据'):
                    return 'a'
                return ''
            wizard = CLI.EvidenceCollector(
                client, Path(directory) / 'session', seconds=3,
                stages=CLI.LIDAR_TWO_PERSON_STAGES, plan_name='lidar-two-person',
                prompt=prompt, output=output.append, clock=clock, sleep=clock.sleep,
            )
            wizard.run()
            manifest = json.loads((wizard.path / 'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['plan_name'], 'lidar-two-person')
            self.assertEqual([item['dataset_role'] for item in manifest['attempts']],
                             ['calibration', 'verification_only'])
            self.assertTrue(all(not item['quality']['sound_observations'] for item in manifest['attempts']))
            self.assertFalse(any('声源方向观测' in warning
                                 for item in manifest['attempts'] for warning in item['quality']['warnings']))
            self.assertTrue(any('不讲话、不播放音频' in line for line in output))

    def test_retry_preserves_files_and_excludes_superseded_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            # Consent, first prepare, first review retry, second prepare/confirm.
            client = Client(); wizard = self.wizard(directory, client, ['', '', 'r'])
            wizard.run()
            attempts = [x for x in wizard.attempts if x['phase']=='background']
            self.assertEqual([x['status'] for x in attempts], ['withdrawn', 'confirmed'])
            self.assertTrue(all((wizard.path/(x['capture_phase']+'.jsonl')).exists() for x in attempts))
            self.assertFalse(attempts[0]['included'])

    def test_back_revokes_previous_stage_without_losing_its_records(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Client(); wizard = self.wizard(directory, client, ['', '', '', 'b'])
            wizard.run()
            attempts = [x for x in wizard.attempts if x['phase']=='background']
            self.assertEqual([x['status'] for x in attempts], ['withdrawn', 'confirmed'])
            self.assertTrue(all((wizard.path/(x['capture_phase']+'.jsonl')).exists() for x in attempts))

    def test_interrupt_releases_owned_preparation_and_never_calls_motion(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Client(); client.interrupt = True
            wizard = self.wizard(directory, client)
            with self.assertRaises(KeyboardInterrupt): wizard.run()
            self.assertEqual(wizard.attempts[0]['status'], 'interrupted')
            self.assertFalse(wizard.attempts[0]['included'])
            posts=[call for call in client.calls if call[0]=='POST']
            self.assertEqual(posts[-1][2], {'enabled': False, 'preparation_id': 'owned-preparation'})

    def test_shared_tunnel_has_explicit_validated_target_port(self):
        self.assertEqual(CLI.HELPERS.SshTunnel('robot', 'root', remote_port=8080).remote_port, 8080)
        for value in (0, 65536, True, '8080'):
            with self.assertRaises(CLI.HELPERS.CalibrationError): CLI.HELPERS.SshTunnel('robot', 'root', remote_port=value)

    def test_ssh_host_rejects_shell_slashes_and_accepts_plain_address(self):
        self.assertEqual(CLI.ssh_host('192.168.137.169'), '192.168.137.169')
        for value in ('192.168.137.169\\', '192.168.137.169/', ' root@robot', 'robot name'):
            with self.assertRaises(CLI.argparse.ArgumentTypeError):
                CLI.ssh_host(value)

    def test_dashboard_client_uses_longer_timeout_and_specific_error_name(self):
        client = CLI.Client('http://127.0.0.1:1')
        self.assertEqual(client.timeout, 15)
        with self.assertRaisesRegex(CLI.HELPERS.CalibrationError, 'Dashboard 联合标定服务'):
            client.get('/api/approach/preflight')

    def test_direction_labels_reject_front_point_that_is_actually_left(self):
        self.assertIsNotNone(CLI.EvidenceCollector.ground_truth_issue('front_holdout', 63.4))
        self.assertIsNone(CLI.EvidenceCollector.ground_truth_issue('front_holdout', 0.0))
        self.assertIsNone(CLI.EvidenceCollector.ground_truth_issue('left_near', 45.0))
        self.assertIsNone(CLI.EvidenceCollector.ground_truth_issue('right_near', -45.0))

    def test_slow_single_snapshot_is_marked_unusable(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Client()
            wizard = self.wizard(directory, client)
            item = {'samples': 1, 'sample_rtt_ms': [4000.0], 'robot_server_mono_range': [100.0, 101.0]}
            quality = wizard.assess_capture(CLI.STAGES[1], item, [client.get('/sample')])
            self.assertFalse(quality['usable'])
            self.assertGreaterEqual(len(quality['fatal_reasons']), 2)

    def test_context_image_time_does_not_consume_sensor_window(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = Clock()

            class SlowClient(Client):
                def get(inner, path):
                    if path.endswith('/sample'):
                        clock.sleep(1.4)
                    return super().get(path)

                def image(inner, path):
                    clock.sleep(.9)
                    return super().image(path)

            client = SlowClient()
            wizard = CLI.EvidenceCollector(
                client, Path(directory) / 'session', seconds=6,
                prompt=lambda _message: '', output=lambda _message: None,
                clock=clock, sleep=clock.sleep,
            )
            item = wizard.capture(CLI.STAGES[0], None)

            self.assertEqual(item['samples'], 5)
            self.assertTrue(item['quality']['usable'])
            self.assertEqual(item['images'][0]['capture_position'], 'before_sensor_window')
            self.assertIsNone(item['images'][0]['sample_index'])

    def test_recent_sound_observation_recovers_between_poll_measurement_without_duplication(self):
        samples = [
            {'server_mono': 100.5, 'sound': {'valid': False, 'recent_observation': {
                'available': True, 'age_ms': 200, 'observed_at': 1000.0, 'azimuth_deg': 0.0}}},
            {'server_mono': 101.0, 'sound': {'valid': False, 'recent_observation': {
                'available': True, 'age_ms': 700, 'observed_at': 1000.0, 'azimuth_deg': 0.0}}},
            {'server_mono': 102.0, 'sound': {'valid': False, 'recent_observation': {
                'available': True, 'age_ms': 100, 'observed_at': 1001.6, 'azimuth_deg': 45.0}}},
        ]

        observations = CLI.EvidenceCollector._sound_observations(samples, [100.0, 103.0])

        self.assertEqual(len(observations), 2)
        self.assertEqual([item['azimuth_deg'] for item in observations], [0.0, 45.0])

    def test_manifest_write_failure_still_releases_owned_perception(self):
        with tempfile.TemporaryDirectory() as directory:
            client=Client();wizard=self.wizard(directory,client)
            original=wizard.save
            def failing_save():
                if wizard.preparation_id:raise OSError('disk write failed')
                return original()
            wizard.save=failing_save
            with self.assertRaises(OSError):wizard.run()
            posts=[call for call in client.calls if call[0]=='POST']
            self.assertEqual(posts[-1][2],{'enabled':False,'preparation_id':'owned-preparation'})


if __name__ == '__main__': unittest.main()
