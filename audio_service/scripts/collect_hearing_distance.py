"""User-started distance check: short microphone samples plus matching Agent logs."""

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import time
import urllib.request
import wave
from array import array
from pathlib import Path

from websockets.asyncio.client import connect


AGENT_LOG = Path("/userdata/developer/audio-agent/logs/agent.log")
INPUT_URL = "ws://127.0.0.1:8093/ws/audio/input?delivery=continuous&pre_roll_ms=0"
LOCALIZATION_URL = "http://127.0.0.1:8095/api/audio/localization"
AUDIO_HEALTH_URL = "http://127.0.0.1:8093/api/health"
SECONDS = 35
BASELINE_SECONDS = 3


def log_cursor():
    if not AGENT_LOG.exists():
        return None
    stat = AGENT_LOG.stat()
    return stat.st_ino, stat.st_size


def save_log_slice(target, cursor):
    if cursor is None or not AGENT_LOG.exists():
        target.write_text("Agent log unavailable\n", encoding="utf-8")
    else:
        stat = AGENT_LOG.stat()
        offset = cursor[1] if stat.st_ino == cursor[0] and stat.st_size >= cursor[1] else 0
        with AGENT_LOG.open("rb") as source:
            source.seek(offset)
            target.write_bytes(source.read())
    os.chmod(target, 0o600)


def localization_snapshot():
    try:
        with urllib.request.urlopen(LOCALIZATION_URL, timeout=0.5) as response:
            return json.loads(response.read())
    except Exception as exc:
        return {"error": str(exc)}


def runtime_versions():
    runtime = {}
    try:
        with urllib.request.urlopen(AUDIO_HEALTH_URL, timeout=2) as response:
            health = json.load(response)
            runtime["audio_input_version"] = health.get("version")
    except Exception:
        runtime["audio_input_version"] = None
    release = Path("/userdata/developer/audio-agent/run/active-release")
    runtime["agent_release"] = release.read_text(encoding="utf-8").strip() if release.exists() else None
    return runtime


async def poll_localization(stop, path):
    with path.open("w", encoding="utf-8") as output:
        os.chmod(path, 0o600)
        while not stop.is_set():
            snapshot = await asyncio.to_thread(localization_snapshot)
            output.write(json.dumps({"received_at_epoch": time.time(), "snapshot": snapshot}, ensure_ascii=False) + "\n")
            output.flush()
            await asyncio.sleep(0.5)


def full_band_levels(pcm):
    samples = array("h")
    samples.frombytes(pcm)
    baseline_count = BASELINE_SECONDS * 16000
    window_count = 8000
    if len(samples) < baseline_count + window_count:
        raise RuntimeError("采集音频不足，无法比较环境基线")

    def rms(values):
        return math.sqrt(sum(value * value for value in values) / len(values))

    baseline = rms(samples[:baseline_count])
    windows = [rms(samples[index:index + window_count])
               for index in range(baseline_count, len(samples) - window_count + 1, window_count)]
    peak = max(windows)
    early = statistics.median(windows[4:24])
    late = statistics.median(windows[-20:])
    return {"baseline_rms": round(baseline, 2), "peak_half_second_rms": round(peak, 2),
            "peak_to_baseline_db": round(20 * math.log10((peak + 1) / (baseline + 1)), 2),
            "early_median_rms": round(early, 2), "late_median_rms": round(late, 2),
            "early_to_baseline_db": round(20 * math.log10((early + 1) / (baseline + 1)), 2),
            "late_to_baseline_db": round(20 * math.log10((late + 1) / (baseline + 1)), 2)}


async def capture(path, localization_path):
    chunks = []
    async with connect(INPUT_URL, max_size=None) as ws:
        header = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if header.get("encoding") != "pcm_16000_16_1" or not header.get("online"):
            raise RuntimeError("机器人麦克风未就绪或输入格式不匹配")
        print(f"采集中（{SECONDS} 秒）：前 {BASELINE_SECONDS} 秒保持安静；看到 PLAY 再用手机开始播放 test-white-noise-120s.mp3", flush=True)
        stop = asyncio.Event()
        poller = asyncio.create_task(poll_localization(stop, localization_path))
        try:
            started = time.monotonic()
            play_announced = False
            while time.monotonic() - started < SECONDS:
                packet = await asyncio.wait_for(ws.recv(), 5)
                if isinstance(packet, bytes):
                    chunks.append(packet)
                if not play_announced and time.monotonic() - started >= BASELINE_SECONDS:
                    print("PLAY：现在开始播放，直到本段采集结束后暂停", flush=True)
                    play_announced = True
        finally:
            stop.set()
            await poller
    pcm = b"".join(chunks)
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    os.chmod(path, 0o600)
    return len(pcm) / 32000, full_band_levels(pcm)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--distances", default="1.5,3,5")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("请在交互式终端由用户启动；SSH 需使用 -tt")
    distances = [item.strip() for item in args.distances.split(",")]
    if not distances or len(distances) > 6 or any(not item.replace(".", "", 1).isdigit() for item in distances):
        parser.error("--distances 应是最多 6 个正数，用逗号分隔")
    if any(float(item) <= 0 for item in distances):
        parser.error("距离必须大于 0")

    root = Path(args.output)
    print("用途：比较不同距离下，机器人实际收到的全频带音频与现场底噪；不判断语义，不改变 Agent 或音频服务。")
    print("信号：手机播放同一段 120 秒的连续带限白噪声 test-white-noise-120s.mp3；每段采集结束时暂停播放。")
    print(f"每个距离录制 {SECONDS} 秒处理后麦克风音频，前 {BASELINE_SECONDS} 秒为安静基线；同时保存服务和定位快照；Ctrl+C 可停止。")
    print(f"机器人产物：{root}；结束后由启动脚本复制到开发电脑的 artifacts。")
    if input("输入 START 建立测试会话；其他输入退出：").strip() != "START":
        return
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    manifest = {"schema": "m1-hearing-distance/v4", "purpose": "broadband distance detectability check",
                "user_initiated": True, "signal": "test-white-noise-120s.mp3", "capture_seconds": SECONDS,
                "baseline_seconds": BASELINE_SECONDS,
                "stop_method": f"{SECONDS}-second automatic limit or user q/Ctrl+C",
                "started_at_epoch": time.time(), "runtime": runtime_versions(), "samples": []}
    manifest_path = root / "manifest.json"
    try:
        for index, distance in enumerate(distances, 1):
            print(f"第 {index}/{len(distances)} 段：距离 {distance} 米。手机与人放在机器人正前方，朝向机器人；音量全程不变。")
            print("等机器人说完上一轮、现场安静后再开始。")
            if input("摆好后按回车开始本段；输入 q 结束：").strip().lower() == "q":
                break
            cursor = log_cursor()
            start = time.time()
            name = f"{index:02d}-{distance.replace('.', 'p')}m"
            wav_path = root / f"{name}.wav"
            try:
                duration, levels = asyncio.run(capture(wav_path, root / f"{name}-localization.jsonl"))
            except Exception as exc:
                print(f"本段采集失败：{exc}", flush=True)
                continue
            print("本段采集结束：请暂停手机播放。等待 2 秒保留同期服务日志。", flush=True)
            time.sleep(2)
            save_log_slice(root / f"{name}-agent.log", cursor)
            manifest["samples"].append({"distance_m": float(distance), "file": wav_path.name,
                                         "agent_log": f"{name}-agent.log", "full_band_levels": levels,
                                         "localization": f"{name}-localization.jsonl", "started_at_epoch": start,
                                         "duration_seconds": duration})
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(manifest_path, 0o600)
    except KeyboardInterrupt:
        print("\n已停止；已完成的段落保留。", flush=True)
    finally:
        manifest["ended_at_epoch"] = time.time()
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(manifest_path, 0o600)
    print(f"测试产物：{root}", flush=True)


if __name__ == "__main__":
    main()
