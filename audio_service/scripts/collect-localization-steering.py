"""User-started interactive six-channel broadband steering dataset collector."""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import importlib.util
import json
import math
from pathlib import Path
import sys
import time
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GEOMETRY = _load("m1_geometry_capture_helpers", Path(__file__).with_name("calibrate-localization-geometry.py"))
ANALYZER = _load("m1_steering_analyzer", Path(__file__).with_name("analyze-localization-steering.py"))
CLI = GEOMETRY.CLI


class RecordingFailure(CLI.CalibrationError):
    def __init__(self, state):
        error = state.get("error") or {}
        self.code = error.get("code") if isinstance(error, dict) else None
        self.state = state
        message = error.get("message") if isinstance(error, dict) else error
        super().__init__(f"六通道录制失败：{self.code or 'unknown'}：{message or state.get('reason') or '未知原因'}")


def dataset_document(session, accepted, silence_path):
    return {
        "schema": "m1-localization-steering-dataset/v1",
        "coordinate_frame": "base_link",
        "sample_rate": 16000,
        "channel_indices": [0, 2, 3],
        "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
        "signal": {"kind": "external_band_limited_noise", "band_hz": [400, 3800]},
        "silence_wav": Path(silence_path).name,
        "recordings": [accepted[angle] for angle in sorted(accepted)],
        "limitations": [
            "Training data only; it is not an independent angular-accuracy evaluation.",
            "Recording is started only after explicit confirmation in this user-run script.",
        ],
    }


def write_dataset(session, accepted, silence_path):
    path = session.path / "steering-dataset.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(dataset_document(session, accepted, silence_path),
                                    ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path


def resume_session(path, duration, angles):
    session_path = Path(path).expanduser().resolve()
    manifest_path = session_path / "manifest.json"
    dataset_path = session_path / "steering-dataset.json"
    if not session_path.is_dir() or not manifest_path.is_file() or not dataset_path.is_file():
        raise CLI.CalibrationError("续采目录缺少 manifest.json 或 steering-dataset.json。")
    if manifest_path.stat().st_size > 2 * 1024 * 1024 or dataset_path.stat().st_size > 2 * 1024 * 1024:
        raise CLI.CalibrationError("续采索引文件异常过大。")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    config = manifest.get("config") or {}
    if (manifest.get("schema") != "m1-localization-session/v1"
            or manifest.get("mode") != "steering_dataset"
            or dataset.get("schema") != "m1-localization-steering-dataset/v1"):
        raise CLI.CalibrationError("续采目录不是兼容的声学导向数据集。")
    configured_angles = [float(value) for value in config.get("angles") or []]
    if configured_angles != [float(value) for value in angles]:
        raise CLI.CalibrationError("续采角度必须与原会话一致。")
    if not math.isclose(float(config.get("duration_seconds", -1)), float(duration)):
        raise CLI.CalibrationError("续采录音时长必须与原会话一致。")
    if (dataset.get("sample_rate") != 16000 or dataset.get("channel_indices") != [0, 2, 3]
            or dataset.get("channel_mapping") != ["rear", "left_shoulder", "right_shoulder"]):
        raise CLI.CalibrationError("续采数据集的采样格式或通道映射不兼容。")

    silence = session_path / Path(str(dataset.get("silence_wav", ""))).name
    if not silence.is_file():
        raise CLI.CalibrationError("续采目录缺少环境噪声录音。")
    accepted = {}
    for item in dataset.get("recordings") or []:
        angle = float(item.get("azimuth_deg"))
        wav_name = Path(str(item.get("wav_path", ""))).name
        if angle not in configured_angles or not wav_name or not (session_path / wav_name).is_file():
            raise CLI.CalibrationError("续采数据集包含无效或缺失的方向录音。")
        accepted[angle] = item

    session = object.__new__(CLI.SessionLog)
    session.utc_now = lambda: datetime.now(timezone.utc)
    session.path, session.current_label, session.manifest = session_path, None, manifest
    previous_status = manifest.get("status")
    for key in ("exit_code", "finished_at", "error"):
        manifest.pop(key, None)
    manifest["status"] = "running"
    session.write_manifest()
    session.record("session_resumed", previous_status=previous_status,
                   accepted_angles=sorted(accepted))
    return session, accepted, silence


def existing_attempts(session, angles):
    attempts = {}
    for angle in angles:
        base = GEOMETRY.angle_label(angle)
        maximum = 0
        for path in session.path.glob(base + "*.wav"):
            suffix = path.stem[len(base):]
            if suffix == "":
                maximum = max(maximum, 1)
            elif suffix.startswith("__attempt") and suffix[9:].isdigit():
                maximum = max(maximum, int(suffix[9:]))
        attempts[float(angle)] = maximum
    return attempts


def validate_recording_state(state, expected_frames):
    recording_id = state.get("id")
    fmt = state.get("format") or {}
    if not isinstance(recording_id, str) or not recording_id or len(recording_id) > 128:
        raise CLI.CalibrationError("录制服务未返回有效录制编号。")
    if state.get("status") != "recording" or state.get("target_frames") != expected_frames:
        raise CLI.CalibrationError("录制服务未确认开始或目标帧数不符。")
    actual = (fmt.get("sample_rate"), fmt.get("channels"), fmt.get("sample_width_bytes"), fmt.get("sample_format"))
    if actual != (16000, 6, 2, "s16le"):
        raise CLI.CalibrationError(f"录制格式不符：{actual}")
    return recording_id


def record_raw(client, session, label, duration, destination, check_connection,
               sleep=time.sleep, clock=time.monotonic):
    expected_frames = round(duration * 16000)
    state = client.post("/api/audio/localization/recording/start", {
        "label": label, "duration_seconds": duration,
    })
    recording_id = validate_recording_state(state, expected_frames)
    endpoint = "/api/audio/localization/recording/" + quote(recording_id, safe="")
    session.record("steering_recording_started", phase=label, recording_id=recording_id,
                   duration_seconds=duration, service=CLI.diagnostic_metadata(state))
    deadline = clock() + duration + 20
    last_percent = -1
    while True:
        check_connection()
        state = client.get(endpoint)
        # A blocking status request may outlast an external playback signal.
        # Recheck before accepting a completed recording as covered by playback.
        check_connection()
        if state.get("id") != recording_id:
            raise CLI.CalibrationError("录制状态编号不匹配。")
        status = state.get("status")
        if status == "failed":
            raise RecordingFailure(state)
        recorded = int(state.get("recorded_frames") or 0)
        percent = min(100, int(recorded * 100 / max(expected_frames, 1)))
        if percent // 10 != last_percent // 10:
            print(f"六通道录音进度 {percent}%", flush=True)
            last_percent = percent
        if status == "completed":
            if recorded != expected_frames:
                raise CLI.CalibrationError("六通道录音帧数不完整。")
            break
        if status not in ("recording", "writing"):
            raise CLI.CalibrationError(f"未知录制状态：{status}")
        if clock() >= deadline:
            raise CLI.CalibrationError("等待六通道录音完成超时。")
        sleep(0.25)
    partial = destination.with_suffix(destination.suffix + ".part")
    if destination.exists() or partial.exists():
        raise CLI.CalibrationError(f"本机已有同名录音，未覆盖：{destination}")
    client.download(endpoint + "/audio", partial, expected_frames * 12 + 65536)
    CLI.validate_raw_wav(partial, expected_frames)
    partial.replace(destination)
    session.audio_saved(label, recording_id, destination, expected_frames)
    session.record("steering_recording_finished", phase=label, recording_id=recording_id,
                   wav_path=str(destination), service=CLI.diagnostic_metadata(state))
    return {"recording_id": recording_id, "frames": expected_frames,
            "wav_path": destination.name, "service": CLI.diagnostic_metadata(state)}


def capture_silence(client, session, check_connection, prompt=input, sleep=time.sleep):
    GEOMETRY.ask(prompt, "用途：记录环境噪声参考。确认外部扬声器未播放后按回车开始；q 退出：")
    print("正在记录 3 秒环境噪声；Ctrl+C 可停止整个脚本。", flush=True)
    destination = session.path / "silence.wav"
    record_raw(client, session, "steering_silence", 3, destination, check_connection, sleep=sleep)
    print(f"环境噪声参考已保存：{destination}", flush=True)
    return destination


def capture_direction(client, session, angle, duration, attempt, player, check_connection,
                      prompt=input, sleep=time.sleep):
    base = GEOMETRY.angle_label(angle)
    phase = base if attempt == 1 else f"{base}__attempt{attempt:02d}"
    choice = GEOMETRY.ask(prompt,
        f"用途：采集 {angle:+g}° 的六通道宽带声学模板。将单只外部扬声器放在"
        f" {GEOMETRY.angle_description(angle)}、约 1 米、麦克风高度，并让扬声器正面朝向机器人。"
        "确认机器人和扬声器不会移动后按回车开始；b 返回，q 退出：",
        ("", "b", "q"))
    if choice == "b":
        return None
    for seconds in (3, 2, 1):
        print(f"{seconds} 秒后播放并录音；Ctrl+C 可停止整个脚本。", flush=True)
        sleep(1)
    destination = session.path / f"{phase}.wav"
    try:
        player.start()
        print("本机已通过默认音频输出播放带限噪声。", flush=True)
        sleep(0.7)
        details = record_raw(client, session, phase, duration, destination, check_connection, sleep=sleep)
    finally:
        player.stop()
    details.update(label=base, azimuth_deg=float(angle), attempt=attempt)
    print(f"六通道录音已保存：{destination}", flush=True)
    return details


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="交互采集 M1 三麦实测导向模板数据集。")
    parser.add_argument("--host", default="192.168.137.169")
    parser.add_argument("--user", default="root")
    default_hosts = Path(__file__).resolve().parents[2] / ".tools" / "robot_known_hosts"
    parser.add_argument("--known-hosts", default=str(default_hosts) if default_hosts.is_file() else None)
    parser.add_argument("--url", help="已建立的 8095 转发地址")
    parser.add_argument("--duration", type=float, default=8)
    parser.add_argument("--angles", type=GEOMETRY.parse_angles,
                        default=GEOMETRY.parse_angles("0,30,60,90,120,150,180,-150,-120,-90,-60,-30"))
    parser.add_argument("--signal-file", help="自备单声道 PCM16 WAV；默认生成 400–3800 Hz 带限噪声")
    parser.add_argument("--resume", help="从已有会话目录继续，跳过已接受的方向")
    args = parser.parse_args(argv)
    if not math.isfinite(args.duration) or not 2 <= args.duration <= 12:
        parser.error("每个方向录音时长需在 2 到 12 秒")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.resume:
        session, accepted, silence = resume_session(args.resume, args.duration, args.angles)
    else:
        session = CLI.SessionLog({"mode": "steering_dataset", "host": args.host,
                                  "duration_seconds": args.duration, "angles": args.angles,
                                  "record_raw": True, "coordinate_frame": "base_link"})
        accepted, silence = {}, None
    print(f"本机会话日志：{session.path}", flush=True)
    status, exit_code, failure = "failed", 1, None
    player = None
    try:
        signal_duration = args.duration + 3
        if args.resume:
            signal_path = GEOMETRY.validate_signal_file(
                session.path / Path(session.manifest["config"]["signal_file"]).name, signal_duration)
        else:
            signal_path = (GEOMETRY.validate_signal_file(args.signal_file, signal_duration)
                           if args.signal_file else GEOMETRY.generate_calibration_signal(
                               session.path / "steering-noise.wav", signal_duration))
        player = GEOMETRY.SignalPlayer(signal_path)
        session.manifest["config"].update(signal_file=str(signal_path),
                                          signal_duration_seconds=signal_duration)
        session.write_manifest()
        with contextlib.ExitStack() as stack:
            tunnel = None
            url = args.url
            if not url:
                print(f"正在建立到 {args.user}@{args.host} 的本地转发……", flush=True)
                tunnel = stack.enter_context(CLI.SshTunnel(args.host, args.user, args.known_hosts))
                url = tunnel.url
            client = CLI.RecordingClient(CLI.HttpClient(url), session)
            check = tunnel.check if tunnel else (lambda: None)
            CLI.wait_ready(client, tunnel)
            print("本工具只建立声学训练数据集，不提交或切换定位模型。", flush=True)
            print("通道为 [背部、机器人左肩、机器人右肩]；角度正方向朝机器人左侧。", flush=True)
            print("每次录音都在确认后启动；q 退出，b 返回，Ctrl+C 中断。", flush=True)
            if silence is None:
                silence = capture_silence(client, session, check)
                write_dataset(session, accepted, silence)
            else:
                print(f"正在续采；已保留 {len(accepted)} 个已接受方向和环境噪声录音。", flush=True)
            attempts = existing_attempts(session, args.angles)
            index = next((i for i, value in enumerate(args.angles)
                          if float(value) not in accepted), len(args.angles))
            while index < len(args.angles):
                angle = float(args.angles[index])
                if angle in accepted:
                    choice = GEOMETRY.ask(input,
                        f"{angle:+g}° 已有已接受录音。回车保留，r 重采，b 返回，q 退出：",
                        ("", "r", "b", "q"))
                    if choice == "":
                        index += 1
                        continue
                    if choice == "b":
                        index = max(0, index - 1)
                        continue
                attempts[angle] = attempts.get(angle, 0) + 1
                try:
                    details = capture_direction(client, session, angle, args.duration,
                                                attempts[angle], player, check)
                except CLI.UserQuit:
                    raise
                except RecordingFailure as error:
                    session.record("steering_recording_failed", phase=GEOMETRY.angle_label(angle),
                                   attempt=attempts[angle], code=error.code,
                                   service=CLI.diagnostic_metadata(error.state))
                    print(str(error), file=sys.stderr, flush=True)
                    choice = GEOMETRY.ask(input,
                        "本段未保存。回车或 r 原地重采；b 返回上一方向；q 保存草稿并退出：",
                        ("", "r", "b", "q"), quit_on_q=False)
                    if choice == "b":
                        index = max(0, index - 1)
                    elif choice == "q":
                        status, exit_code = "draft_saved", 0
                        return exit_code
                    continue
                if details is None:
                    index = max(0, index - 1)
                    continue
                choice = GEOMETRY.ask(input,
                    "回车接受本段；r 保留文件但重采；b 保留文件并返回上一方向；q 保留文件并退出：",
                    ("", "r", "b", "q"), quit_on_q=False)
                if choice == "":
                    accepted[angle] = details
                    write_dataset(session, accepted, silence)
                    index += 1
                else:
                    session.record("steering_recording_withdrawn", phase=details["label"],
                                   attempt=details["attempt"], reason=choice)
                    if choice == "b":
                        index = max(0, index - 1)
                    elif choice == "q":
                        status, exit_code = "draft_saved", 0
                        return exit_code
            dataset_path = write_dataset(session, accepted, silence)
            analysis = ANALYZER.analyze_session(session.path)
            analysis_path = session.path / "steering-analysis.json"
            analysis_path.write_text(json.dumps(analysis, ensure_ascii=False, indent=2,
                                                allow_nan=False) + "\n", encoding="utf-8")
            print(f"数据集：{dataset_path}", flush=True)
            print(f"频段分析：{analysis_path}", flush=True)
            for name, coverage in analysis["coverage"].items():
                print(f"  {name}: 可用 {coverage['usable_directions']} 个方向，"
                      f"最大角度空缺 {coverage['maximum_angular_gap_deg']}°", flush=True)
            print("分析结果不会自动启用；请先检查覆盖率和频段质量。", flush=True)
            status, exit_code = "completed", 0
            return exit_code
    except (CLI.UserQuit, EOFError):
        status, exit_code = "draft_saved", 0
        print("已退出；已有 WAV 和数据集索引均保留，机器人当前模型未改变。", flush=True)
        return exit_code
    except KeyboardInterrupt:
        status, exit_code = "interrupted", 130
        print("\n已中断；已完成的 WAV 保留，机器人当前模型未改变。", flush=True)
        return exit_code
    except (CLI.CalibrationError, ValueError, OSError) as error:
        failure = str(error)
        print(f"数据集采集未完成：{error}", file=sys.stderr, flush=True)
        return exit_code
    finally:
        if player:
            player.stop()
        session.finish(status, exit_code, failure)


if __name__ == "__main__":
    raise SystemExit(main())
