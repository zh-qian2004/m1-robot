#!/usr/bin/env python3
"""Interactive external-source timing collection using the shared field framework.

The low-level collector runs on the robot so timing anchors use the robot's
monotonic clock. This wizard reuses the localization SessionLog and prompt
helpers: recording requires confirmation, rejected attempts remain excluded,
and interrupted sessions can be resumed.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import shlex
import subprocess
import sys
import wave


PROJECT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
ANALYZER = HERE / "analyze-audio-pipeline-timing.py"
AGGREGATE_ANALYZER = HERE / "analyze-external-audio-timing-session.py"
DEFAULT_SIGNAL = PROJECT / "artifacts" / "external-audio-timing-signal-v1.wav"
INDEX_NAME = "timing-dataset.json"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# These are the same session/prompt components used by the existing phone
# localization collector, not another incompatible field workflow.
CLI = _load("m1_timing_cli", HERE / "calibrate-localization.py")
GEOMETRY = _load("m1_timing_geometry", HERE / "calibrate-localization-geometry.py")


def _tag():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _validate_signal(path, signal_id):
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise CLI.CalibrationError(f"测试音文件不存在：{path}")
    try:
        with wave.open(str(path), "rb") as source:
            properties = (source.getnchannels(), source.getframerate(), source.getsampwidth(),
                          source.getnframes(), source.getcomptype())
    except (wave.Error, EOFError) as error:
        raise CLI.CalibrationError(f"测试音无法解析：{error}") from error
    if properties != (1, 16000, 2, 160000, "NONE"):
        raise CLI.CalibrationError("测试音必须是10秒、单声道、16000 Hz、16位 PCM WAV。")
    digest = _sha256(path)
    expected = "external-broadband-chirp-v1:" + digest[:16]
    if signal_id != expected:
        raise CLI.CalibrationError(f"信号 ID 与文件哈希不一致：应为 {expected}")
    return path, digest


def _remote_command(args, remote_output):
    values = [
        "cd /userdata/audio_service",
        "export LD_LIBRARY_PATH=/middleware/pub/lib:/app/joyin/lib:/app/joyin/lib/thirdparty",
        ".venv/bin/python", "-X", "utf8", "-u", "scripts/collect-audio-pipeline-timing.py",
        "--duration", str(args.duration), "--source-device", args.source_device,
        "--source-placement", args.source_placement, "--signal-id", args.signal_id,
        "--output", remote_output,
    ]
    return values[0] + " && " + values[1] + " && " + " ".join(
        shlex.quote(value) for value in values[2:]
    )


def _ssh_base(args):
    return ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={args.known_hosts}",
            "-i", str(args.identity)]


def _write_index(session, accepted, completed):
    config = session.manifest["config"]
    value = {
        "schema": "m1-external-audio-timing-dataset/v1",
        "completed": bool(completed),
        "dataset_role": "development_timing",
        "training_allowed": False,
        "signal": {"path": Path(config["signal_file"]).name,
                   "sha256": config["signal_sha256"], "signal_id": config["signal_id"]},
        "source_device": config["source_device"],
        "source_placement": config["source_placement"],
        "duration_seconds": config["duration_seconds"],
        "planned_repeats": config["repeats"],
        "accepted_attempts": accepted,
        "limitations": [
            "Operator confirmation proves playback continuity, not acoustic ground-truth onset.",
            "This development dataset cannot authorize motion or profile activation.",
        ],
    }
    path = session.path / INDEX_NAME
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                         encoding="utf-8")
    temporary.replace(path)
    return path


def _resume(path, args):
    root = Path(path).expanduser().resolve()
    manifest_path, index_path = root / "manifest.json", root / INDEX_NAME
    if not root.is_dir() or not manifest_path.is_file() or not index_path.is_file():
        raise CLI.CalibrationError("续采目录必须包含 manifest.json 和 timing-dataset.json。")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    index = json.loads(index_path.read_text(encoding="utf-8"))
    config = manifest.get("config") or {}
    if (manifest.get("schema") != "m1-localization-session/v1"
            or manifest.get("mode") != "external_audio_pipeline_timing"
            or index.get("schema") != "m1-external-audio-timing-dataset/v1"):
        raise CLI.CalibrationError("续采会话 schema 或模式不匹配。")
    if index.get("completed") is True:
        raise CLI.CalibrationError("该时序会话已经完成，无需续采。")
    args.duration, args.repeats = config["duration_seconds"], config["repeats"]
    args.source_device, args.source_placement = config["source_device"], config["source_placement"]
    args.signal_id = config["signal_id"]
    signal, digest = _validate_signal(root / Path(config["signal_file"]).name, args.signal_id)
    if digest != config.get("signal_sha256"):
        raise CLI.CalibrationError("续采测试音哈希已变化。")
    args.signal_file = signal
    accepted = list(index.get("accepted_attempts") or [])
    repeats = {item.get("repeat") for item in accepted}
    if any(not isinstance(value, int) or not 1 <= value <= args.repeats for value in repeats):
        raise CLI.CalibrationError("续采索引包含计划外轮次。")
    session = object.__new__(CLI.SessionLog)
    session.utc_now = lambda: datetime.now(timezone.utc)
    session.path, session.current_label, session.manifest = root, None, manifest
    for key in ("exit_code", "finished_at", "error"):
        manifest.pop(key, None)
    manifest["status"] = "running"
    session.write_manifest()
    session.record("external_timing_session_resumed", accepted_repeats=sorted(repeats))
    return session, accepted


def _run_attempt(args, session, repeat, attempt):
    name = f"repeat-{repeat:02d}" + ("" if attempt == 1 else f"__attempt{attempt:02d}")
    local_output = session.path / name
    remote_output = f"/userdata/audio_service/data/pipeline-timing-sessions/{_tag()}-{name}"
    remote = f"root@{args.host}"
    session.record("timing_attempt_started", phase=name, repeat=repeat, attempt=attempt,
                   remote_output=remote_output)
    process = subprocess.Popen(
        ["ssh.exe", *_ssh_base(args), remote, _remote_command(args, remote_output)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1)
    ready = False
    assert process.stdout is not None
    for line in process.stdout:
        print(line, end="", flush=True)
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("ready") is True and not ready:
            ready = True
            session.record("robot_recording_ready", phase=name, repeat=repeat, attempt=attempt,
                           recording_id=event.get("recording_id"))
            print("机器人已开始录音：现在立即在手机上从头播放一次测试 WAV。", flush=True)
    code = process.wait()
    if code:
        raise CLI.CalibrationError(f"机器人采集器退出码 {code}；远端数据保留在 {remote_output}")
    if not ready:
        raise CLI.CalibrationError("机器人采集完成但从未返回 ready=true。")
    copied = subprocess.run(
        ["scp.exe", *_ssh_base(args), "-r", f"{remote}:{remote_output}", str(local_output)],
        check=False)
    if copied.returncode:
        raise CLI.CalibrationError(f"下载失败（退出码 {copied.returncode}）；远端数据保留在 {remote_output}")
    analyzed = subprocess.run([sys.executable, "-X", "utf8", str(ANALYZER), str(local_output)],
                              check=False)
    analysis_path = local_output / "analysis.json"
    analysis = json.loads(analysis_path.read_text(encoding="utf-8")) if analysis_path.is_file() else None
    hashes = {name: _sha256(local_output / name) for name in (
        "raw-array.wav", "processed-mono.wav", "manifest.json", "analysis.json"
    ) if (local_output / name).is_file()}
    result = {"repeat": repeat, "attempt": attempt, "phase": name, "path": name,
              "remote_output": remote_output, "analysis_exit_code": analyzed.returncode,
              "sha256": hashes,
              "quality_gate": (analysis or {}).get("quality_gate"),
              "processed_minus_raw_audio_content_ms": (
                  (analysis or {}).get("processed_minus_raw_audio_content_ms")),
              "included": False}
    session.manifest["audio_recorded"] = True
    session.manifest["recordings"].append({
        "phase": name, "repeat": repeat, "attempt": attempt,
        "raw_wav_path": f"{name}/raw-array.wav",
        "processed_wav_path": f"{name}/processed-mono.wav",
        "included_in_statistics": False, "sha256": hashes,
        "saved_at": session.timestamp(session.utc_now()),
    })
    session.write_manifest()
    session.record("timing_attempt_downloaded", **result)
    return result


def run_interactive(args, prompt=input):
    for path, label in ((args.known_hosts, "known-hosts 文件"), (args.identity, "SSH 私钥"),
                        (ANALYZER, "分析器")):
        if not Path(path).is_file():
            raise CLI.CalibrationError(f"{label}不存在：{path}")
    if args.resume:
        session, accepted = _resume(args.resume, args)
    else:
        signal, digest = _validate_signal(args.signal_file, args.signal_id)
        config = {"mode": "external_audio_pipeline_timing", "dataset_role": "development_timing",
                  "training_allowed": False, "host": args.host, "duration_seconds": args.duration,
                  "repeats": args.repeats, "source_device": args.source_device,
                  "source_placement": args.source_placement, "signal_id": args.signal_id,
                  "signal_file": signal.name, "signal_sha256": digest}
        session = CLI.SessionLog(config, base_dir=args.output_root.resolve() / "audio-pipeline-timing-sessions")
        (session.path / signal.name).write_bytes(signal.read_bytes())
        accepted = []
        _write_index(session, accepted, completed=False)
    print(f"本机会话目录：{session.path}", flush=True)
    print("用途：测量外部声音在六通道原始阵列与处理后单声道之间的时间差；不评估定位准确率，也不授权运动。", flush=True)
    print(f"内容：手机播放同一10秒测试 WAV；共 {args.repeats} 个确认轮次，每轮机器人录音 {args.duration:g} 秒。", flush=True)
    print("产物：每次尝试的 raw-array.wav、processed-mono.wav、manifest.json、analysis.json，以及可续采的会话索引。", flush=True)
    print("每轮先确认摆位，再等待 ready=true 后播放；录完可确认、重采、返回或保存草稿退出。", flush=True)
    print("输入 q 或 Ctrl+C 会停止本机流程；机器人端当前录音有时长上限，会自动结束。", flush=True)
    accepted_repeats = {item["repeat"] for item in accepted if item.get("included") is True}
    attempts = {}
    for child in session.path.glob("repeat-*"):
        stem = child.name
        if not child.is_dir():
            continue
        try:
            repeat = int(stem[7:9])
            attempt = int(stem.split("__attempt", 1)[1]) if "__attempt" in stem else 1
        except ValueError:
            continue
        attempts[repeat] = max(attempts.get(repeat, 0), attempt)
    status, exit_code, failure = "failed", 1, None
    try:
        repeat = next((value for value in range(1, args.repeats + 1)
                       if value not in accepted_repeats), args.repeats + 1)
        while repeat <= args.repeats:
            choice = GEOMETRY.ask(
                prompt,
                f"[{repeat}/{args.repeats}] {args.source_placement}。确认音量、摆位固定且 WAV 停在开头；"
                "回车启动录音，看到 ready=true 后立即播放；b 返回上一轮，q 保存草稿退出：",
                ("", "b", "q"), quit_on_q=False)
            if choice == "q":
                status, exit_code = "draft_saved", 0
                return exit_code
            if choice == "b":
                repeat = max(1, repeat - 1)
                continue
            attempt = attempts.get(repeat, 0) + 1
            attempts[repeat] = attempt
            result = _run_attempt(args, session, repeat, attempt)
            gate = result.get("quality_gate") or {}
            print(f"本轮分析：质量门={'通过' if gate.get('passed') else '未通过'}；"
                  f"连续流={'通过' if gate.get('continuity_passed') else '未通过'}；"
                  f"一致通道={gate.get('consensus_channels')}。", flush=True)
            review = GEOMETRY.ask(
                prompt,
                "确认手机在 ready=true 后从头完整播放且摆位未变：回车保留；r 排除本次并重采；"
                "b 排除并返回；q 保留为未确认尝试并保存草稿退出：",
                ("", "r", "b", "q"), quit_on_q=False)
            if review == "q":
                session.record("timing_attempt_unconfirmed", phase=result["phase"], repeat=repeat)
                status, exit_code = "draft_saved", 0
                return exit_code
            if review in ("r", "b"):
                session.record("timing_attempt_withdrawn", phase=result["phase"], repeat=repeat,
                               reason="operator_retry" if review == "r" else "operator_back")
                if review == "b":
                    repeat = max(1, repeat - 1)
                continue
            result["included"] = True
            result["operator_playback_confirmation"] = "complete_from_start_after_ready"
            for recording in session.manifest["recordings"]:
                if recording.get("phase") == result["phase"]:
                    recording["included_in_statistics"] = True
                    recording["operator_playback_confirmation"] = result["operator_playback_confirmation"]
            session.write_manifest()
            accepted = [item for item in accepted if item.get("repeat") != repeat]
            accepted.append(result)
            accepted.sort(key=lambda item: item["repeat"])
            accepted_repeats.add(repeat)
            _write_index(session, accepted, completed=False)
            session.record("timing_attempt_accepted", phase=result["phase"], repeat=repeat)
            repeat += 1
        index = _write_index(session, accepted, completed=True)
        print(f"交互式时序采集完成：{index}", flush=True)
        inputs_complete = (args.repeats >= 3 and all(
            (session.path / item["path"] / "analysis.json").is_file() for item in accepted
        ))
        if inputs_complete and AGGREGATE_ANALYZER.is_file():
            aggregate = subprocess.run(
                [sys.executable, "-X", "utf8", str(AGGREGATE_ANALYZER), str(session.path)],
                check=False,
            )
            session.record("timing_aggregate_analyzed", exit_code=aggregate.returncode,
                           report="report.md", result="aggregate-analysis.json")
            if aggregate.returncode == 0:
                print(f"跨轮汇总：{session.path / 'report.md'}", flush=True)
            else:
                print("跨轮汇总失败；原始三轮数据与分轮分析均已保留。", file=sys.stderr, flush=True)
        status, exit_code = "completed", 0
        return exit_code
    except (CLI.UserQuit, EOFError):
        status, exit_code = "draft_saved", 0
        print("已保存草稿；可使用 --resume 继续。", flush=True)
        return exit_code
    except KeyboardInterrupt:
        status, exit_code = "interrupted", 130
        print("\n已中断并保留草稿；机器人端当前轮次会按时长上限自动结束。", flush=True)
        return exit_code
    except (CLI.CalibrationError, OSError, ValueError, RuntimeError, json.JSONDecodeError) as error:
        failure = str(error)
        print(f"采集未完成：{error}", file=sys.stderr, flush=True)
        return exit_code
    finally:
        _write_index(session, accepted, completed=status == "completed")
        session.finish(status, exit_code, failure)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="192.168.137.169")
    parser.add_argument("--duration", type=float, default=12.)
    parser.add_argument("--repeats", type=int, default=3, choices=(1, 2, 3, 4, 5))
    parser.add_argument("--source-device", default="phone")
    parser.add_argument("--source-placement",
                        default="手机在机器人正前方约1米、离地约1.2米，扬声器朝向机器人，音量固定50%–70%")
    parser.add_argument("--signal-id", default="external-broadband-chirp-v1:9b2cc981bfc3e568")
    parser.add_argument("--signal-file", type=Path, default=DEFAULT_SIGNAL)
    parser.add_argument("--known-hosts", type=Path, default=PROJECT / ".tools" / "robot_known_hosts")
    parser.add_argument("--identity", type=Path, default=Path.home() / ".ssh" / "id_ed25519")
    parser.add_argument("--output-root", type=Path, default=PROJECT / "artifacts")
    parser.add_argument("--resume", type=Path, help="继续已有未完成的交互式时序会话")
    args = parser.parse_args(argv)
    if not 6 <= args.duration <= 12:
        parser.error("--duration 必须在6到12秒之间")
    return args


def main(argv=None):
    try:
        return run_interactive(parse_args(argv))
    except (CLI.CalibrationError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f"采集无法启动：{error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
