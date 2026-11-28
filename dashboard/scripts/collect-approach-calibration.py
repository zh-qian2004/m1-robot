#!/usr/bin/env python3
"""User-operated joint evidence collection. Never starts a base/head action."""
import argparse
import contextlib
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import statistics
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('localization_cli_helpers', ROOT / 'audio_service/scripts/calibrate-localization.py')
HELPERS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(HELPERS)

STAGES = (
    ('background', 'calibration_negative', '空场背景', None),
    ('front_near', 'calibration', '正前方静止目标', (1.5, 0.0)),
    ('left_near', 'calibration', '机器人左前方静止目标', (1.1, 1.1)),
    ('right_near', 'calibration', '机器人右前方静止目标', (1.1, -1.1)),
    ('visible_motion', 'timing_calibration', '视野内缓慢左右移动，再停住', None),
    ('front_holdout', 'verification_only', '正前方留出验证目标', (2.0, 0.0)),
    ('left_holdout', 'verification_only', '机器人左前方留出验证目标', (1.6, 1.1)),
    ('right_holdout', 'verification_only', '机器人右前方留出验证目标', (1.6, -1.1)),
)

STATIC_SIX_PHONE_STAGES = (
    ('front_near', 'calibration', '正前方开发目标', (1.0, 0.0)),
    ('left_near', 'calibration', '机器人左前方开发目标', (1.0, 0.5)),
    ('right_near', 'calibration', '机器人右前方开发目标', (1.0, -0.5)),
    ('front_holdout', 'verification_only', '正前方独立留出目标', (2.0, 0.0)),
    ('left_holdout', 'verification_only', '机器人左前方独立留出目标', (1.5, 0.5)),
    ('right_holdout', 'verification_only', '机器人右前方独立留出目标', (1.5, -0.5)),
)

LIDAR_TWO_PERSON_STAGES = (
    ('front_near', 'calibration', '正前方 LiDAR 人员开发验证', (1.0, 0.0)),
    ('left_holdout', 'verification_only', '左前方 LiDAR 人员独立留出验证', (1.5, 0.5)),
)

PLANS = {
    'full': STAGES,
    'static-six-phone': STATIC_SIX_PHONE_STAGES,
    'lidar-two-person': LIDAR_TWO_PERSON_STAGES,
}


def ssh_host(value):
    value = str(value)
    if (not value or value != value.strip() or any(character in value for character in "/\\@")
            or any(character.isspace() for character in value)):
        raise argparse.ArgumentTypeError(
            "SSH 主机地址格式无效；请输入纯 IP 或主机名，不要在末尾添加斜杠。"
        )
    return value


class EvidenceCollector:
    def __init__(self, client, path, seconds=6, *, stages=STAGES, plan_name='full',
                 playback_instruction=None, prompt=input, output=print,
                 clock=time.monotonic, sleep=time.sleep):
        self.client, self.path, self.seconds = client, Path(path), seconds
        self.stages = tuple(stages)
        self.plan_name = plan_name
        self.playback_instruction = playback_instruction
        self.requires_audio = plan_name != 'lidar-two-person'
        self.prompt, self.output, self.clock, self.sleep = prompt, output, clock, sleep
        self.path.mkdir(parents=True, exist_ok=False)
        self.attempts, self.counters = [], {}
        self.preparation_id = None
        self.completed = False
        self.snapshots = []
        self.created_at = datetime.now(timezone.utc).isoformat()

    def save(self):
        manifest = {'schema': 'm1-joint-approach-evidence/v1', 'completed': self.completed,
                    'created_at': self.created_at,
                    'plan_name': self.plan_name,
                    'playback_instruction': self.playback_instruction,
                    'base_actions_sent': 0, 'head_actions_sent': 0, 'pcm_recorded': False,
                    'calibration_profile_generated': False, 'attempts': self.attempts,
                    'collection_scope': 'diagnostic_evidence_not_completed_calibration',
                    'data_governance': {
                        'categories': ['operator_labels', 'sensor_metadata', 'person_tracks', 'context_images'],
                        'purpose': 'joint_approach_calibration_and_verification_evidence',
                        'contains_person_images': True,
                        'contains_raw_pcm': False,
                        'retention_days': 180 if self.completed else 30,
                        'cleanup_policy': 'inventory_then_explicit_quarantine_move',
                        'report_paths': [],
                    },
                    'snapshots': self.snapshots,
                    'note': 'Operator labels, source images and metadata only. Verified flags require subsequent independent analysis.'}
        temp = self.path / 'manifest.tmp'
        temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(self.path / 'manifest.json')

    def snapshot_preflight(self, name):
        before = self.clock()
        value = self.client.get('/api/approach/preflight')
        received = self.clock()
        filename = name+'.json'
        (self.path/filename).write_text(json.dumps({'local_request_mono':before,'local_received_mono':received,
            'purpose':'runtime_and_calibration_provenance_not_validation','preflight':value},
            ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
        self.snapshots.append(filename)
        self.save()

    def choice(self, message, valid):
        while True:
            answer = self.prompt(message).strip().lower()
            if answer == 'q':
                raise HELPERS.UserQuit()
            if answer in valid:
                return answer
            self.output('请输入提示中的选项。')

    @staticmethod
    def ground_truth_issue(stage_name, bearing_deg):
        if stage_name.startswith('front_') and abs(bearing_deg) > 15:
            return '正前方阶段要求方位角在 -15° 到 +15° 之间。'
        if stage_name.startswith('left_') and not 15 <= bearing_deg <= 75:
            return '左前方阶段要求方位角在 +15° 到 +75° 之间。'
        if stage_name.startswith('right_') and not -75 <= bearing_deg <= -15:
            return '右前方阶段要求方位角在 -75° 到 -15° 之间。'
        return None

    def ground_truth(self, stage):
        stage_name, _, title, default = stage
        if default is None:
            return None
        while True:
            text = self.prompt(
                f'{title}：输入实测前向、左向位置（米，逗号分隔，例如 {default[0]},{default[1]}），q 退出：'
            ).strip()
            if text.lower() == 'q':
                raise HELPERS.UserQuit()
            try:
                x, y = [float(value.strip()) for value in text.split(',')]
                if all(math.isfinite(value) for value in (x, y)) and 0 < x <= 5 and abs(y) <= 4:
                    bearing = math.degrees(math.atan2(y, x))
                    issue = self.ground_truth_issue(stage_name, bearing)
                    if issue:
                        self.output(f'位置标签不符合当前阶段：{issue} 当前为 {bearing:.1f}°，请重新输入。')
                        continue
                    return {'x_forward_m': x, 'y_left_m': y, 'measurement_source': 'operator_external_measurement',
                            'distance_m': math.hypot(x, y), 'bearing_deg': bearing}
            except ValueError:
                pass
            self.output('请输入实际测量的两个数值；示例仅为站位建议。')

    @staticmethod
    def _confirmed_people(sample):
        result = ((sample.get('vision') or {}).get('result') or {})
        count = result.get('confirmed_track_count')
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            return count
        tracks = result.get('tracks')
        if isinstance(tracks, list):
            return sum(isinstance(track, dict) and track.get('track_state') == 'confirmed' for track in tracks)
        return None

    @staticmethod
    def _sound_observations(samples, capture_range):
        observations = {}
        capture_start, capture_end = capture_range
        for sample in samples:
            sound = sample.get('sound') or {}
            server_mono = sample.get('server_mono')
            recent = sound.get('recent_observation') or {}
            if recent.get('available') is True:
                age_ms = recent.get('age_ms')
                observed_at = recent.get('observed_at')
                if (isinstance(server_mono, (int, float)) and not isinstance(server_mono, bool)
                        and math.isfinite(server_mono)
                        and isinstance(age_ms, (int, float)) and not isinstance(age_ms, bool)
                        and math.isfinite(age_ms)):
                    observed_mono = server_mono - max(0, age_ms) / 1000
                    if (capture_start is None or capture_end is None
                            or capture_start - .5 <= observed_mono <= capture_end + .5):
                        key = ('recent', round(observed_at, 3)) if (
                            isinstance(observed_at, (int, float)) and not isinstance(observed_at, bool)
                            and math.isfinite(observed_at)
                        ) else ('recent_mono', round(observed_mono, 3))
                        observations[key] = {
                            'azimuth_deg': recent.get('azimuth_deg'),
                            'source': 'recent_observation',
                        }
                        continue
            if sound.get('valid') is True:
                end_mono = (sound.get('analysis_window') or {}).get('end_mono')
                key = ('current', round(end_mono, 3)) if (
                    isinstance(end_mono, (int, float)) and not isinstance(end_mono, bool)
                    and math.isfinite(end_mono)
                ) else ('current_sample', round(server_mono, 3))
                observations[key] = {
                    'azimuth_deg': sound.get('azimuth_deg'),
                    'source': 'current_snapshot',
                }
        return list(observations.values())

    def assess_capture(self, stage, item, samples):
        name = stage[0]
        fatal, warnings = [], []
        minimum_samples = max(4, math.ceil(self.seconds * .75))
        if item['samples'] < minimum_samples:
            fatal.append(f'有效快照仅 {item["samples"]} 帧，至少需要 {minimum_samples} 帧')
        median_rtt = statistics.median(item['sample_rtt_ms']) if item['sample_rtt_ms'] else None
        if median_rtt is None or median_rtt > 1500:
            fatal.append('采样接口中位延迟不可用或超过 1500 ms')

        people = [count for count in map(self._confirmed_people, samples) if count is not None]
        if name == 'background':
            if any(count > 0 for count in people):
                warnings.append('背景阶段检测到了人物，可能污染负样本')
        elif name != 'visible_motion':
            exact_one = sum(count == 1 for count in people)
            if not people or exact_one / len(people) < .6:
                warnings.append('多数快照没有唯一确认人物，目标存在缺失或歧义')

        if name not in ('background', 'visible_motion') and self.requires_audio:
            sound_observations = self._sound_observations(samples, item['robot_server_mono_range'])
            if len(sound_observations) < 2:
                warnings.append(f'独立声源方向观测仅 {len(sound_observations)} 次')

            capture_start, capture_end = item['robot_server_mono_range']
            matching = {}
            if capture_start is not None and capture_end is not None:
                for sample in samples:
                    for event in (sample.get('speech_capture_timing') or {}).get('events', []):
                        if not isinstance(event, dict):
                            continue
                        start = event.get('audio_start_captured_mono')
                        end = event.get('audio_end_captured_mono')
                        if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                                   and math.isfinite(value) for value in (start, end)):
                            continue
                        if end >= capture_start - .5 and start <= capture_end + .5:
                            key = (event.get('speaker_turn_id'), event.get('type'), start, end)
                            matching[key] = event
            if not matching:
                warnings.append('当前阶段未匹配到讲话事件时间窗')
            elif all(event.get('audio_discontinuity') is True for event in matching.values()):
                warnings.append('匹配到的讲话事件全部存在音频不连续')

        item['quality'] = {
            'usable': not fatal,
            'fatal_reasons': fatal,
            'warnings': warnings,
            'minimum_samples': minimum_samples,
            'median_sample_rtt_ms': round(median_rtt, 3) if median_rtt is not None else None,
            'observed_confirmed_people': people,
            'sound_observations': sound_observations if name not in ('background', 'visible_motion') and self.requires_audio else [],
            'assessment_scope': 'collection-time evidence gate; not calibration accuracy verification',
        }
        return item['quality']

    def capture(self, stage, ground_truth):
        name, role, title, _ = stage
        attempt = self.counters.get(name, 0) + 1
        self.counters[name] = attempt
        label = f'{name}__attempt{attempt:02d}'
        item = {'phase': name, 'capture_phase': label, 'attempt': attempt, 'dataset_role': role,
                'ground_truth': ground_truth, 'status': 'recording', 'included': False,
                'samples': 0, 'images': [], 'started_utc': datetime.now(timezone.utc).isoformat()}
        item['sample_rtt_ms'] = []
        item['robot_server_mono_range'] = [None,None]
        self.attempts.append(item)
        self.save()
        for count in (3, 2, 1):
            self.output(f'{count} 秒后开始。')
            self.sleep(1)
        if name not in ('background', 'visible_motion'):
            if self.playback_instruction:
                self.output(f'本阶段开始：保持站位，{self.playback_instruction}，直到显示本阶段结束。')
            elif not self.requires_audio:
                self.output('本阶段开始：保持站位和安静；本计划不要求讲话或播放音频，直到显示本阶段结束。')
            else:
                self.output('本阶段开始：保持站位，连续自然讲话，直到显示本阶段结束。')
        else:
            self.output(f'本阶段开始：{title}，直到显示本阶段结束。')
        # Capture one context frame before the timed sensor window. JPEG transfer
        # takes close to a second on M1 and must not consume the evidence budget.
        filename = f'{label}__image01.jpg'
        try:
            metadata = self.client.image(self.path / filename)
            item['images'].append({
                'path': filename, 'sample_index': None,
                'capture_position': 'before_sensor_window', **metadata,
            })
        except (HELPERS.CalibrationError, OSError) as error:
            item.setdefault('image_errors', []).append(str(error))
        start = self.clock()
        evidence_samples = []
        try:
            with (self.path / f'{label}.jsonl').open('w', encoding='utf-8') as handle:
                while self.clock() - start < self.seconds:
                    before = self.clock()
                    sample = self.client.get('/api/approach/calibration/sample')
                    sample['local_request_mono'], sample['local_received_mono'] = before, self.clock()
                    rtt = max(0.,sample['local_received_mono']-before)*1000
                    item['sample_rtt_ms'].append(round(rtt,3))
                    server = sample.get('server_mono')
                    if isinstance(server,(int,float)) and not isinstance(server,bool) and math.isfinite(server):
                        if item['robot_server_mono_range'][0] is None:item['robot_server_mono_range'][0]=server
                        item['robot_server_mono_range'][1]=server
                        sample['client_robot_clock_evidence'] = {
                            'robot_minus_client_offset_interval_seconds':[server-sample['local_received_mono'],server-before],
                            'scope':'HTTP server clock only; not camera/audio capture-latency calibration'}
                    # Header histories can contain frames before this stage.
                    # Preserve their source times; polling does not relabel them.
                    sensors = sample.get('sensors') or {}
                    sensors.pop('vehicle_history', None)
                    sound = sample.get('sound') or {}
                    sound.pop('last_valid', None)
                    sound.pop('calibration_journal', None)
                    evidence_samples.append(sample)
                    handle.write(json.dumps(sample, ensure_ascii=False, allow_nan=False) + '\n')
                    handle.flush()
                    item['samples'] += 1
                    self.sleep(max(0, .1 - (self.clock()-before)))
            item['status'] = 'recorded'
            self.assess_capture(stage, item, evidence_samples)
        except BaseException:
            item['status'] = 'interrupted'
            raise
        finally:
            item['finished_utc'] = datetime.now(timezone.utc).isoformat()
            self.save()
            self.output(f'本阶段{"结束" if item["status"] == "recorded" else "中止"}，数据已保存：{self.path / (label + ".jsonl")}')
        return item

    def run(self):
        self.output(f'本机会话目录：{self.path.resolve()}')
        if self.plan_name == 'lidar-two-person':
            self.output('用途：只验证已知位置人物的视觉方位能否对应新鲜 LiDAR 距离簇。')
            self.output('共两段静态人物证据，每段不要求讲话、手机或音频播放。')
        else:
            self.output('用途：校验画面坐标、发言时序、声源方向、雷达距离与厂商目标是否一致。')
        self.output('保存相机图片与传感器元数据，不保存原始语音；脚本不驱动头部或小车。')
        self.output('这是诊断证据采集，不能单凭本次数据自动证明光学外参、动态头链或音频物理时延。')
        self.output('每段开始前由你确认；录完可 r 重采、b 返回上一段、q 退出，Ctrl+C 中止。')
        self.output('准备地面标尺；每个静止目标阶段输入实测位置。左右以机器人为准，保持机器人及头部静止。')
        self.output('采样期间可先暂停 Agent 对话，避免自身播报干扰观测。')
        self.save()
        self.choice('按回车开始准备视觉目标感知并检查服务，q 退出：', ('',))
        self.snapshot_preflight('preflight-before-preparation')
        prepared = self.client.post('/api/approach/calibration/preparation', {'enabled': True})
        self.preparation_id = prepared.get('preparation_id', prepared.get('preparation', {}).get('id'))
        index = 0
        try:
            (self.path/'perception-preparation.json').write_text(json.dumps(prepared,ensure_ascii=False,indent=2),encoding='utf-8')
            while index < len(self.stages):
                stage = self.stages[index]
                self.output(f'阶段 {index+1}/{len(self.stages)}：{stage[2]}（约 {self.seconds:g} 秒）')
                if stage[3] is not None and self.playback_instruction:
                    self.output(
                        f'本段操作：将手机中心放在机器人前方约 {stage[3][0]:g} 米、'
                        f'左向约 {stage[3][1]:g} 米、自然说话高度；'
                        f'{self.playback_instruction}。位置以随后输入的实测值为准。'
                    )
                elif stage[3] is not None and not self.requires_audio:
                    self.output(
                        f'本段操作：同一人站到机器人前方约 {stage[3][0]:g} 米、'
                        f'左向约 {stage[3][1]:g} 米并保持静止；不讲话、不播放音频。'
                        '位置以随后输入的实测值为准。'
                    )
                choice = self.choice('准备好后回车；b 撤回上一阶段，q 退出：', ('', 'b'))
                if choice == 'b':
                    if index == 0:
                        self.output('已经是第一阶段。')
                        continue
                    index -= 1
                    self.withdraw(index)
                    continue
                gt = self.ground_truth(stage)
                item = self.capture(stage, gt)
                while True:
                    quality = item.get('quality') or {}
                    fatal = quality.get('fatal_reasons') or []
                    warnings = quality.get('warnings') or []
                    if fatal:
                        self.output('本段不能确认：' + '；'.join(fatal))
                        choice = self.choice('输入 r 重采本段，b 返回上一段，q 退出：', ('r', 'b'))
                    elif warnings:
                        self.output('本段质量提示：' + '；'.join(warnings))
                        review = self.choice('输入 a 接受有限证据并继续，r 重采，b 返回上一段，q 退出：', ('a', 'r', 'b'))
                        choice = '' if review == 'a' else review
                    else:
                        choice = self.choice('回车确认并继续（末段完成），r 重采本段，b 返回上一段，q 退出：', ('', 'r', 'b'))
                    if choice != 'b' or index > 0:
                        break
                    self.output('已经是第一阶段，可以 r 重采本段。')
                if choice == '':
                    item.update(status='confirmed', included=True)
                    index += 1
                else:
                    index = index - 1 if choice == 'b' else index
                    self.withdraw(index)
                self.save()
            self.completed = True
        finally:
            try:
                self.save()
            finally:
                # Disk errors must not bypass this invocation's cleanup.
                if self.preparation_id:
                    self.client.post('/api/approach/calibration/preparation', {'enabled': False, 'preparation_id': self.preparation_id})
            try:
                self.snapshot_preflight('preflight-after-release')
            except (HELPERS.CalibrationError,OSError,ValueError) as error:
                self.output(f'结束时服务快照不可用：{error}')
        self.output(f'联合采样已保存：{self.path.resolve()}。这些是校准证据，尚未自动生成或应用标定。')

    def withdraw(self, start):
        names = {stage[0] for stage in self.stages[start:]}
        for item in self.attempts:
            if item['phase'] in names and item['status'] != 'withdrawn':
                item.update(status='withdrawn', included=False)
        self.save()


class Client(HELPERS.HttpClient):
    def __init__(self, url, timeout=15):
        # The approach endpoints include bounded histories and full LiDAR scans;
        # they are intentionally larger than the localization status endpoint.
        super().__init__(url, timeout=timeout)

    def request(self, method, path, payload=None):
        try:
            return super().request(method, path, payload)
        except HELPERS.CalibrationError as error:
            message = str(error).replace("定位服务", "Dashboard 联合标定服务")
            raise HELPERS.CalibrationError(message) from error

    def image(self, destination):
        started = time.monotonic()
        try:
            with self.opener.open(self.url + '/api/camera/frame', timeout=self.timeout) as response:
                content = response.read(4 * 1024 * 1024 + 1)
                if len(content) > 4 * 1024 * 1024 or not content.startswith(b'\xff\xd8'):
                    raise HELPERS.CalibrationError('相机未返回有效JPEG。')
                Path(destination).write_bytes(content)
                return {'frame_age_seconds': response.headers.get('X-Frame-Age-Seconds'),
                        'request_mono': started, 'received_mono': time.monotonic(),
                        'bytes':len(content),'sha256':hashlib.sha256(content).hexdigest(),
                        'http_date':response.headers.get('Date'),
                        'source_headers':{key:value for key,value in response.headers.items()
                            if key.lower().startswith(('x-frame-','x-source-','x-camera-'))},
                        'detector_frame_binding_verified':False,
                        'time_scope':'JPEG cache receipt age; not a matched detector/model-input frame'}
        except OSError as error:
            raise HELPERS.CalibrationError(f'相机图片读取失败：{error}') from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', type=ssh_host, default='192.168.137.169')
    parser.add_argument('--user', default='root')
    parser.add_argument('--url')
    parser.add_argument('--known-hosts', default=str(ROOT / '.tools/robot_known_hosts'))
    parser.add_argument('--seconds', type=float, default=6)
    parser.add_argument('--plan', choices=tuple(PLANS), default='full',
                        help='采样方案：full 原八阶段；static-six-phone 六段联合证据；'
                             'lidar-two-person 两段无音频人员/LiDAR 证据')
    parser.add_argument('--timeout', type=float, default=15,
                        help='Dashboard HTTP request timeout in seconds (default: 15)')
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'dashboard/data/approach-calibration-sessions')
    args = parser.parse_args(argv)
    if not math.isfinite(args.seconds) or not 3 <= args.seconds <= 15:
        parser.error('--seconds must be between 3 and 15')
    if not math.isfinite(args.timeout) or not 5 <= args.timeout <= 60:
        parser.error('--timeout must be between 5 and 60 seconds')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    try:
        with contextlib.ExitStack() as stack:
            tunnel = None
            url = args.url
            if not url:
                tunnel = stack.enter_context(HELPERS.SshTunnel(args.host, args.user, args.known_hosts, remote_port=8080))
                url = tunnel.url
                deadline = time.monotonic() + 15
                while True:
                    tunnel.check()
                    try:
                        Client(url, timeout=args.timeout).get('/api/approach/preflight')
                        break
                    except HELPERS.CalibrationError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(.2)
            playback_instruction = None
            if args.plan == 'static-six-phone':
                playback_instruction = '手机以固定音量播放同一段测试语音（每段都从同一位置开始播放）'
            EvidenceCollector(
                Client(url, timeout=args.timeout), args.output_dir / stamp, args.seconds,
                stages=PLANS[args.plan], plan_name=args.plan,
                playback_instruction=playback_instruction,
            ).run()
        return 0
    except (HELPERS.UserQuit, EOFError, KeyboardInterrupt):
        print('采样已结束，已保存的数据保留。')
        return 0
    except (HELPERS.CalibrationError, OSError, ValueError) as error:
        print(f'采样未完成：{error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
