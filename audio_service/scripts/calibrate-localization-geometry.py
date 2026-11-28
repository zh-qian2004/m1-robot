#!/usr/bin/env python3
"""User-started interactive 360-degree acoustic geometry calibration."""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import math
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import wave

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from localization.geometry_calibration import fit_geometry_model  # noqa: E402


def _load_cli_helpers():
    path = Path(__file__).with_name("calibrate-localization.py")
    spec = importlib.util.spec_from_file_location("m1_localization_cli_helpers", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLI = _load_cli_helpers()
CALIBRATION = "/api/audio/localization/calibration"


def generate_calibration_signal(path, duration_seconds, sample_rate=48000, seed=20261115):
    """Create deterministic mono PCM16 noise limited to the useful DOA band."""
    frames = max(1, int(round(float(duration_seconds)*sample_rate)))
    rng = np.random.default_rng(seed)
    spectrum = np.fft.rfft(rng.standard_normal(frames))
    frequencies = np.fft.rfftfreq(frames, 1.0/sample_rate)
    spectrum[(frequencies < 400) | (frequencies > 3800)] = 0
    signal = np.fft.irfft(spectrum, n=frames)
    signal -= np.mean(signal)
    signal *= 0.12/max(float(np.sqrt(np.mean(signal**2))), 1e-12)
    peak = float(np.max(np.abs(signal), initial=0))
    if peak > 0.8:
        signal *= 0.8/peak
    fade = min(frames//2, int(round(sample_rate*0.1)))
    if fade:
        ramp = np.linspace(0, 1, fade, endpoint=False)
        signal[:fade] *= ramp
        signal[-fade:] *= ramp[::-1]
    pcm = np.rint(np.clip(signal, -1, 1)*32767).astype("<i2")
    path = Path(path)
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(pcm.tobytes())
    return path


class SignalPlayer:
    """Play one finite WAV through the local default output; never records audio."""
    READY_MARKER = b"M1_PLAYBACK_READY"

    def __init__(self, path, enabled=True, popen=subprocess.Popen):
        self.path, self.enabled, self.popen = Path(path).resolve(), enabled, popen
        self.process = None
        self._stderr = None
        self._stdout = None

    def _command(self):
        system = platform.system()
        if system == "Windows":
            escaped = str(self.path).replace("'", "''")
            script = ("$ErrorActionPreference='Stop';"
                      "[Console]::OutputEncoding=New-Object System.Text.UTF8Encoding;"
                      "try {$p=New-Object System.Media.SoundPlayer;"
                      f"$p.SoundLocation='{escaped}';$p.Load();"
                      "[Console]::Out.WriteLine('M1_PLAYBACK_READY');[Console]::Out.Flush();"
                      "$p.PlaySync();exit 0"
                      "} catch {[Console]::Error.WriteLine($_.Exception.ToString());exit 1}")
            return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
        for program, arguments in (("aplay", ["-q"]), ("paplay", []), ("afplay", [])):
            executable = shutil.which(program)
            if executable:
                return [executable, *arguments, str(self.path)]
        raise CLI.CalibrationError("本机没有可用 WAV 播放器；请安装 aplay/paplay/afplay 或使用 --no-playback")

    def start(self):
        if not self.enabled:
            return
        if self.process and self.process.poll() is None:
            raise CLI.CalibrationError("上一段标定信号仍在播放")
        self.stop()
        options = {}
        if platform.system() == "Windows":
            options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            # A file avoids a full stderr pipe blocking a player during capture.
            self._stderr = tempfile.TemporaryFile(mode="w+b")
            self._stdout = tempfile.TemporaryFile(mode="w+b")
            self.process = self.popen(self._command(), stdin=subprocess.DEVNULL,
                                      stdout=self._stdout, stderr=self._stderr, **options)
        except OSError as error:
            self.stop()
            raise CLI.CalibrationError(f"无法启动本机标定信号播放：{error}") from error
        except BaseException:
            self.stop()
            raise
        try:
            if platform.system() == "Windows":
                # PowerShell startup can exceed the whole recording duration.
                # Wait until Load has finished, immediately before PlaySync.
                deadline = time.monotonic() + 15
                while True:
                    self._stdout.seek(0)
                    if self.READY_MARKER in self._stdout.read(128):
                        break
                    self.check_playing()
                    if time.monotonic() >= deadline:
                        raise CLI.CalibrationError("本机标定信号播放器 15 秒内未就绪，已停止")
                    time.sleep(.05)
            else:
                time.sleep(0.15)
                self.check_playing()
        except BaseException:
            self.stop()
            raise

    def _exit_error(self, returncode, message):
        detail = ""
        if self._stderr is not None:
            self._stderr.seek(0)
            detail = self._stderr.read(8192).decode("utf-8", errors="replace").strip()
        return CLI.CalibrationError(
            f"{message}（退出码 {returncode}）" + (f"：{detail}" if detail else ""))

    def check_playing(self):
        """Fail if a required signal ended, retaining the player's real error."""
        if not self.enabled:
            return
        if self.process is None:
            raise CLI.CalibrationError("本机标定信号播放器尚未启动")
        returncode = self.process.poll()
        if returncode is not None:
            raise self._exit_error(returncode, "本机标定信号播放器已退出")

    def wait(self, timeout=None):
        """Wait for the finite WAV, allowing startup time and stopping on interruption."""
        if not self.enabled:
            return
        if self.process is None:
            raise CLI.CalibrationError("本机标定信号播放器尚未启动")
        if timeout is None:
            with wave.open(str(self.path), "rb") as source:
                timeout = source.getnframes()/source.getframerate() + 10
        try:
            returncode = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            self.stop()
            raise CLI.CalibrationError(f"本机标定信号播放超过 {timeout:g} 秒，已停止") from error
        except BaseException:
            self.stop()
            raise
        if returncode != 0:
            error = self._exit_error(returncode, "本机标定信号播放失败")
            self.stop()
            raise error

    def stop(self):
        try:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
        finally:
            self.process = None
            if self._stderr is not None:
                self._stderr.close()
                self._stderr = None
            if self._stdout is not None:
                self._stdout.close()
                self._stdout = None


def angle_label(angle):
    normalized = (float(angle) + 180.0) % 360.0 - 180.0
    sign = "p" if normalized >= 0 else "m"
    return f"geometry_{sign}{abs(int(round(normalized))):03d}"


def angle_description(angle):
    """Describe a base_link azimuth without observer-relative left/right."""
    normalized = (float(angle) + 180.0) % 360.0 - 180.0
    if math.isclose(abs(normalized), 180.0, abs_tol=1e-6):
        return "机器人正后方"
    if math.isclose(normalized, 0.0, abs_tol=1e-6):
        return "机器人正前方"
    if math.isclose(normalized, 90.0, abs_tol=1e-6):
        return "机器人正左侧"
    if math.isclose(normalized, -90.0, abs_tol=1e-6):
        return "机器人正右侧"
    side = "左" if normalized > 0 else "右"
    region = "前方" if abs(normalized) < 90 else "后方"
    return f"机器人{side}{region}"


def parse_angles(value):
    try:
        angles = [float(part.strip()) for part in value.split(",") if part.strip()]
    except ValueError as error:
        raise argparse.ArgumentTypeError("角度必须是逗号分隔的数字") from error
    normalized = [(angle + 180.0) % 360.0 - 180.0 for angle in angles]
    if len(normalized) < 8 or len({round(angle, 6) for angle in normalized}) != len(normalized):
        raise argparse.ArgumentTypeError("至少需要八个不重复方向")
    return normalized


def validate_signal_file(path, minimum_seconds):
    path = Path(path).resolve()
    if not path.is_file():
        raise CLI.CalibrationError(f"标定信号文件不存在：{path}")
    try:
        with wave.open(str(path), "rb") as source:
            duration = source.getnframes()/max(source.getframerate(), 1)
            if source.getnchannels() != 1 or source.getsampwidth() != 2:
                raise CLI.CalibrationError("标定 WAV 必须是单声道 PCM16")
            if duration < minimum_seconds:
                raise CLI.CalibrationError(f"标定 WAV 至少需要 {minimum_seconds:g} 秒")
    except (wave.Error, EOFError) as error:
        raise CLI.CalibrationError(f"标定 WAV 无效：{error}") from error
    return path


def ask(prompt, message, allowed=("", "q"), *, quit_on_q=True):
    while True:
        answer = prompt(message).strip().lower()
        if answer in allowed:
            if answer == "q" and quit_on_q:
                raise CLI.UserQuit()
            return answer
        print("请输入提示中的选项。", flush=True)


def draft_for(state, label):
    return next((item for item in state.get("draft_templates", [])
                 if isinstance(item, dict) and item.get("label") == label), None)


def wait_collection(client, state, duration, check_connection, sleep=time.sleep):
    deadline = time.monotonic() + duration + 15
    while state.get("collecting"):
        check_connection()
        accepted = int(state.get("accepted_frames") or 0)
        rejected = int(state.get("rejected_frames") or 0)
        progress = max(0.0, min(1.0, float(state.get("progress") or 0)))
        print(f"进度 {progress*100:.0f}%｜有效 {accepted} 帧｜拒绝 {rejected} 帧", flush=True)
        if time.monotonic() >= deadline:
            raise CLI.CalibrationError("采样超时；服务端草稿保持原样。")
        sleep(0.5)
        state = CLI.calibration_state(client.get(CALIBRATION))
    return state


def collect_direction(client, angle, duration, check_connection, signal_player,
                      prompt=input, sleep=time.sleep):
    label = angle_label(angle)
    while True:
        check_connection()
        state = CLI.calibration_state(client.get(CALIBRATION))
        while state.get("collecting"):
            print("服务端已有采样正在进行，等待结束。", flush=True)
            state = wait_collection(client, state, duration, check_connection, sleep)
        existing = draft_for(state, label)
        if existing:
            choice = ask(prompt, f"{angle:+g}° 已有几何草稿。回车保留，r 重采，b 返回，q 退出：",
                         ("", "r", "b", "q"))
            if choice == "":
                return "done"
            if choice == "b":
                return "back"
        else:
            choice = ask(prompt,
                f"将外部扬声器放在 {angle:+g}°（{angle_description(angle)}）、约 1 米、麦克风高度，"
                + ("确认本机默认音频输出连接到这只扬声器。" if signal_player.enabled else
                   "并让它准备持续播放自备宽带噪声。")
                + "按回车开始倒计时，b 返回，q 退出：",
                ("", "b", "q"))
            if choice == "b":
                return "back"
        for seconds in (3, 2, 1):
            print(f"{seconds} 秒后录音；Ctrl+C 可停止整个脚本。", flush=True)
            sleep(1)
        try:
            signal_player.start()
            if signal_player.enabled:
                print("本机已开始通过默认音频输出播放带限噪声。", flush=True)
                sleep(0.7)
            state = CLI.calibration_state(client.post(CALIBRATION + "/start", {
                "label": label, "azimuth_deg": angle, "duration_seconds": duration,
            }))
            print(f"正在录制 {duration:g} 秒外部宽带声源；保持机器人和扬声器不动。", flush=True)
            state = wait_collection(client, state, duration, check_connection, sleep)
        finally:
            signal_player.stop()
        result = state.get("last_capture") or {}
        if result.get("status") == "completed" and draft_for(state, label):
            print(f"{angle:+g}° 采样合格并已保存。", flush=True)
            return "done"
        reason = result.get("reason") or state.get("last_error") or "未生成有效时差"
        choice = ask(prompt, f"本段不合格：{reason}。回车重采，b 返回，q 退出：",
                     ("", "b", "q"))
        if choice == "b":
            return "back"


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="交互式标定 M1 三麦 360° 二维声学几何。")
    parser.add_argument("--host", default="192.168.137.169")
    parser.add_argument("--user", default="root")
    default_hosts = Path(__file__).resolve().parents[2] / ".tools" / "robot_known_hosts"
    parser.add_argument("--known-hosts", default=str(default_hosts) if default_hosts.is_file() else None)
    parser.add_argument("--url", help="已建立的 8095 转发地址")
    parser.add_argument("--duration", type=float, default=8)
    parser.add_argument("--angles", type=parse_angles,
                        default=parse_angles("0,30,60,90,120,150,180,-150,-120,-90,-60,-30"))
    parser.add_argument("--signal-file", help="自备单声道 PCM16 WAV；默认自动生成带限噪声")
    parser.add_argument("--no-playback", action="store_true",
                        help="不控制本机默认音频输出，由操作者提供持续外部宽带声源")
    args = parser.parse_args(argv)
    if not math.isfinite(args.duration) or not 1 <= args.duration <= 20:
        parser.error("采样时长需在 1 到 20 秒")
    return args


def main(argv=None):
    args = parse_args(argv)
    session = CLI.SessionLog({"mode": "geometry_2d", "host": args.host,
                              "duration_seconds": args.duration, "angles": args.angles})
    print(f"本机会话日志：{session.path}", flush=True)
    exit_code, status, failure = 1, "failed", None
    player = None
    try:
        signal_duration = args.duration + 3.0
        signal_path = (validate_signal_file(args.signal_file, signal_duration)
                       if args.signal_file else
                       generate_calibration_signal(session.path / "calibration-noise.wav", signal_duration))
        player = SignalPlayer(signal_path, enabled=not args.no_playback)
        session.manifest["config"].update(signal_file=str(signal_path),
                                          automatic_playback=not args.no_playback,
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
            print("用途：建立 [背部、左肩、右肩] 三麦的 360° 二维声学几何。", flush=True)
            print("角度以机器人自身为准：0° 正前，正角朝机器人左侧；面对机器人时，机器人的左侧是你的右侧。", flush=True)
            print("录音只会在本脚本中逐方向确认后启动；q 退出，b 返回，Ctrl+C 中断。", flush=True)
            if args.no_playback:
                print("本脚本不控制播放；每段录音期间需由外部单扬声器持续播放宽带信号。", flush=True)
            else:
                print(f"标定信号：{signal_path}", flush=True)
                print("倒计时后自动通过本机默认音频输出播放；请只连接一只外部扬声器。", flush=True)
            index = 0
            while index < len(args.angles):
                outcome = collect_direction(client, args.angles[index], args.duration, check, player)
                index = max(0, index-1) if outcome == "back" else index+1
            state = CLI.calibration_state(client.get(CALIBRATION))
            labels = {angle_label(angle) for angle in args.angles}
            templates = [item for item in state.get("draft_templates", [])
                         if isinstance(item, dict) and item.get("label") in labels]
            model = fit_geometry_model(templates)
            model_path = session.path / "geometry-model.json"
            model_path.write_text(json.dumps(model, ensure_ascii=False, indent=2), encoding="utf-8")
            fit = model["fit"]
            print("几何拟合完成：", flush=True)
            print("  麦克风坐标：" + json.dumps(model["microphones_m"], ensure_ascii=False), flush=True)
            print("  固定延迟：" + json.dumps(model["channel_delay_samples"]), flush=True)
            print("  麦克风对权重：" + json.dumps(model["pair_weights"]), flush=True)
            print(f"  残差中位数 {fit['residual_median_samples']:.3f} 样本，"
                  f"P90 {fit['residual_p90_samples']:.3f} 样本。", flush=True)
            choice = ask(input, "按回车原子应用 geometry v2；输入 q 保留草稿和本机模型但不应用：",
                         ("", "q"), quit_on_q=False)
            if choice == "q":
                status, exit_code = "draft_saved", 0
                return exit_code
            result = client.post("/api/audio/localization/geometry/commit", model)
            calibration = CLI.calibration_state(result)
            if calibration.get("calibrated") is not True or calibration.get("scope") != "horizontal_360":
                raise CLI.CalibrationError("服务返回后未确认 360° 几何模型生效")
            print("geometry v2 已应用；这只是拟合完成，不代表方向准确率已经验收。", flush=True)
            status, exit_code = "completed", 0
            return exit_code
    except (CLI.UserQuit, EOFError):
        status, exit_code = "cancelled", 0
        print("已退出；服务端草稿和当前生效模型保持原样。", flush=True)
        return exit_code
    except KeyboardInterrupt:
        status, exit_code = "interrupted", 130
        print("\n已中断；服务端草稿和当前生效模型保持原样。", flush=True)
        return exit_code
    except (CLI.CalibrationError, ValueError, OSError) as error:
        failure = str(error)
        print(f"几何标定未完成：{error}", file=sys.stderr, flush=True)
        return exit_code
    finally:
        if player:
            player.stop()
        session.finish(status, exit_code, failure)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
