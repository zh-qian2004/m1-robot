#!/usr/bin/env python3
"""User-started, individually confirmed speaker WAV dataset capture.

This program never starts a recording before an interactive confirmation. It
doesn't itself edit Agent or production data; online services still run normally.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time
import uuid
from urllib.parse import urlsplit
from urllib.request import urlopen
import wave

SCHEMA = "m1-speaker-dataset/v1"
URL = "ws://127.0.0.1:8093/ws/audio/input?delivery=continuous&pre_roll_ms=0"
NEGATIVE = "__negative__"


class CaptureError(RuntimeError):
    pass


def atomic_json(path, payload):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        os.chmod(temporary, 0o600)
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    temporary.replace(path)


def open_dataset(root):
    root = Path(root)
    manifest_path = root / "dataset.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("schema") != SCHEMA or manifest.get("user_initiated") is not True:
            raise ValueError("该目录不是本程序创建的数据集，拒绝覆盖")
        for item in manifest.get("clips", []):
            relative = Path(item["path"])
            target = (root / relative).resolve()
            if relative.is_absolute() or root.resolve() not in target.parents or not target.is_file():
                raise ValueError("已有数据集包含非法路径或缺失录音，拒绝继续")
        return manifest
    # The launcher may have uploaded this recorder into the fresh session folder.
    if root.exists() and any(p.name != "collect_speaker_dataset.py" for p in root.iterdir()):
        raise ValueError("目录已有其他内容且没有有效 dataset.json，拒绝覆盖")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    (root / "clips").mkdir(mode=0o700)
    manifest = {
        "schema": SCHEMA, "user_initiated": True, "created_at": time.time(),
        "seed_labels": {}, "clips": [],
        "scope": "Human-labelled independent recordings for speaker learning and held-out evaluation",
        "annotation": "Labels are operator-provided ground truth, not recognition results",
        "services_modified": False,
    }
    atomic_json(manifest_path, manifest)
    return manifest


def validate_header(message):
    if not isinstance(message, dict) or message.get("type") != "audio_start":
        raise CaptureError("音频流未返回有效 audio_start")
    expected = {"encoding": "pcm_16000_16_1", "sample_rate": 16000,
                "channels": 1, "sample_width": 2, "frame_bytes": 640,
                "frame_ms": 20, "delivery": "continuous", "pre_roll_ms": 0}
    if message.get("online") is not True or any(message.get(k) != v for k, v in expected.items()):
        raise CaptureError("麦克风离线，或音频格式/连续传输配置不符")


def check_metadata(message, state, received_frames):
    if not isinstance(message, dict):
        raise CaptureError("音频元数据格式错误")
    if message.get("type") in {"audio_gap", "audio_end", "audio_error", "error"}:
        raise CaptureError("音频流报告中断或错误")
    if message.get("discontinuity") or message.get("dropped_frames", 0):
        raise CaptureError("本条出现丢帧或不连续，已丢弃")
    if message.get("online") is False:
        raise CaptureError("录音期间麦克风离线")
    if "encoding" in message and message["encoding"] != "pcm_16000_16_1":
        raise CaptureError("录音期间音频格式改变")
    if message.get("type") == "audio_start":
        raise CaptureError("录音期间音频流重启")
    if message.get("type") != "audio_stats":
        return
    sent = message.get("sent_frames")
    sequence = message.get("last_sequence")
    if type(sent) is not int or sent != received_frames or sent <= 0 or type(sequence) is not int:
        raise CaptureError("音频帧计数与服务统计不一致")
    sequence_origin = sequence - sent
    if "sequence_origin" in state and state["sequence_origin"] != sequence_origin:
        raise CaptureError("音频序号出现间断，已丢弃")
    state["sequence_origin"] = sequence_origin
    state["verified_frames"] = sent


def read_acoustic_status(url):
    parsed = urlsplit(url)
    scheme = "https" if parsed.scheme == "wss" else "http"
    endpoint = f"{scheme}://{parsed.netloc}/api/audio/status"
    try:
        with urlopen(endpoint, timeout=1) as response:
            payload = json.load(response)
        echo = payload.get("echo_suppression", {})
        return {"observed_at": time.time(), "available": bool(echo),
                "enabled": echo.get("enabled"), "state": echo.get("last", {}).get("state"),
                "playback_frames": echo.get("metrics", {}).get("playback_frames")}
    except Exception as exc:
        return {"observed_at": time.time(), "available": False, "error": type(exc).__name__}


def playback_observed(before, after):
    if before.get("state") in {"suppressed", "near_end"} or after.get("state") in {"suppressed", "near_end"}:
        return True
    first, last = before.get("playback_frames"), after.get("playback_frames")
    return type(first) is int and type(last) is int and last > first


async def capture(seconds, url=URL, *, connector=None, status_reader=read_acoustic_status):
    """Called only after main's per-clip confirmation; tests inject a fake stream."""
    if connector is None:
        from websockets.asyncio.client import connect
        connector = connect
    target_frames = int(round(seconds * 50))
    chunks, metadata, state = [], [], {}
    received = 0
    acoustic_before = await asyncio.to_thread(status_reader, url)
    started_at = time.time()
    async with connector(url, max_size=1024 * 1024, open_timeout=5, close_timeout=2) as ws:
        header = json.loads(await asyncio.wait_for(ws.recv(), 5))
        validate_header(header)
        metadata.append({"received_at": time.time(), **header})
        print("录音中；本条约 %.1f 秒，Ctrl+C 取消本条且不保存。" % seconds, flush=True)
        deadline = time.monotonic() + seconds + 6
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CaptureError("未在时限内收到完整音频及连续性统计")
            packet = await asyncio.wait_for(ws.recv(), min(3.0, remaining))
            if isinstance(packet, bytes):
                if len(packet) != 640:
                    raise CaptureError("音频帧大小改变或未对齐")
                received += 1
                if len(chunks) < target_frames:
                    chunks.append(packet)
            else:
                message = json.loads(packet)
                check_metadata(message, state, received)
                metadata.append({"received_at": time.time(), **message})
            # Require the first stats packet that covers the final retained frame.
            # Later audio is consumed only for the continuity check, never saved.
            if len(chunks) == target_frames and state.get("verified_frames", 0) >= target_frames:
                break
    pcm = b"".join(chunks)
    acoustic_after = await asyncio.to_thread(status_reader, url)
    return pcm, {
        "started_at": started_at, "finished_at": time.time(),
        "sample_rate": 16000, "channels": 1, "sample_width": 2,
        "retained_frames": target_frames, "received_frames": received,
        "duration_ms": len(pcm) / 32, "continuity_stats_verified": True,
        "metadata": metadata,
        "acoustic_status_before": acoustic_before, "acoustic_status_after": acoustic_after,
        "playback_observed": playback_observed(acoustic_before, acoustic_after),
        "observation_limit": "WebSocket drop and sequence statistics checked; per-ROS-frame source discontinuity is not exposed by this protocol",
        "acoustic_state_source": "Operator confirmation plus best-effort playback-counter snapshots; not an AEC measurement",
    }


def save_clip(root, manifest, pcm, metadata, *, label, phase, note):
    if phase not in {"learn", "evaluate"} or not isinstance(label, str) or not label.strip():
        raise ValueError("Invalid phase or label")
    if phase == "learn" and label == NEGATIVE:
        raise ValueError("Negative samples are held-out evaluation only")
    if not pcm or len(pcm) % 640:
        raise ValueError("Invalid PCM payload")
    digest = hashlib.sha256(pcm).hexdigest()
    if any(c.get("sha256_pcm") == digest for c in manifest["clips"]):
        raise ValueError("本条 PCM 与已有样本完全重复，未保存")
    root = Path(root)
    clip_id = uuid.uuid4().hex[:12]
    relative = f"clips/{clip_id}.wav"
    target = root / relative
    temporary = target.with_suffix(".wav.tmp")
    with wave.open(str(temporary), "wb") as wav:
        os.chmod(temporary, 0o600)
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    temporary.replace(target)
    atomic_json(target.with_suffix(".json"), metadata)
    item = {
        "path": relative, "label": label.strip(), "phase": phase,
        "acoustic_state": "idle", "note": note, "captured_at": metadata["started_at"],
        "duration_ms": len(pcm) / 32, "sha256_pcm": digest,
        "capture_metadata": relative.replace(".wav", ".json"),
        "independent_recording": True, "operator_confirmed_no_robot_playback": True,
        "operator_confirmed_single_speaker": label != NEGATIVE,
        "operator_confirmed_no_speech": label == NEGATIVE,
    }
    manifest["clips"].append(item)
    # Recording order is preserved separately from replay order; evaluation never
    # updates the test library, and all learning must precede evaluation.
    manifest["clips"].sort(key=lambda c: (c["phase"] != "learn", c["captured_at"]))
    manifest["updated_at"] = time.time()
    atomic_json(root / "dataset.json", manifest)
    return item


def summary(manifest):
    counts = defaultdict(lambda: {"clips": 0, "audio_seconds": 0})
    for clip in manifest["clips"]:
        entry = counts[(clip["phase"], clip["label"])]
        entry["clips"] += 1
        entry["audio_seconds"] += clip["duration_ms"] / 1000
    return [{"phase": phase, "label": label, "clips": value["clips"],
             "audio_seconds": round(value["audio_seconds"], 2)}
            for (phase, label), value in sorted(counts.items())]


def show_summary(manifest):
    print("已保留样本（时长含静音，不代表有效声纹时长或识别准确率）：")
    for row in summary(manifest):
        print("  %s / %s：%d 条，%.2f 秒" % (row["phase"], row["label"], row["clips"], row["audio_seconds"]))
    if not manifest["clips"]:
        print("  暂无")


def interactive(args):
    if not sys.stdin.isatty():
        raise ValueError("必须由用户在交互式终端启动；SSH 请使用 -tt")
    print("用途：采集带人工说话人标签的独立 WAV，测试陌生人自动注册与后续匹配。")
    print("本程序只在每条确认后订阅麦克风，不访问云端，不主动修改 Agent 或正式声纹库。")
    print("在线 Agent 和声纹学习仍照常运行，可能回应或更新正式库；离线回放测试使用独立库。")
    print("标签由你核对；无需唤醒词。每条独立录制，训练与验证用不同内容和不同录次。")
    print("每条默认 8 秒，自动结束；录音中 Ctrl+C 取消本条，菜单 q 退出并保留已保存样本。")
    print("请选择只有目标说话人且机器人没有播放声音的时段；若出现其他声音，可丢弃本条。")
    if input("输入 START 创建/恢复数据集；其他输入退出：").strip() != "START":
        return
    root = Path(args.output)
    manifest = open_dataset(root)
    try:
        while True:
            show_summary(manifest)
            choice = input("l 学习样本 / v 独立验证样本 / n 纯背景噪声验证 / q 保存并退出：").strip().lower()
            if choice == "q":
                break
            if choice not in {"l", "v", "n"}:
                continue
            phase = "learn" if choice == "l" else "evaluate"
            label = NEGATIVE if choice == "n" else input("真实说话人姓名或代号（q 返回）：").strip()
            if not label or label == "q":
                continue
            if label == NEGATIVE and choice != "n":
                print("此标签保留给纯背景噪声。未学习的人声请用其独立姓名或代号。")
                continue
            note = input("备注（距离、环境、内容等，可空）：").strip()
            condition = "无人声且机器人没有播放声音" if choice == "n" else "只有这一位说话人且机器人没有播放声音"
            if input("确认本条条件：%s？输入 y 确认，其他返回：" % condition).strip().lower() != "y":
                continue
            print("本条用途：%s，人工标签：%s，约 %.1f 秒。" % (phase, label, args.seconds))
            if input("按回车开始本条录音；输入任意内容返回：").strip():
                continue
            try:
                pcm, metadata = asyncio.run(capture(args.seconds, args.url))
            except KeyboardInterrupt:
                print("\n本条已取消，没有保存。")
                continue
            except Exception as exc:
                print("本条失败，没有保存：", exc)
                continue
            if metadata["playback_observed"]:
                print("检测到机器人播放活动，本条不作为干净声纹样本保存；仅保留拒收原因。")
                atomic_json(root / ("rejected-" + uuid.uuid4().hex[:12] + ".json"),
                    {"reason": "robot_playback_observed", "label": label, "phase": phase, "metadata": metadata})
                continue
            if not all(m.get("available") for m in
                    (metadata["acoustic_status_before"], metadata["acoustic_status_after"])):
                print("播放状态接口不可用，本条只能依赖你对无播放环境的人工确认。")
            if input("确认标签与环境正确并保留本条？y 保留，其他丢弃：").strip().lower() != "y":
                continue
            try:
                item = save_clip(root, manifest, pcm, metadata, label=label, phase=phase, note=note)
                print("已保存：", item["path"])
            except Exception as exc:
                print("保存失败：", exc)
    except (KeyboardInterrupt, EOFError):
        print("\n已结束；已保存的样本保留。")
    finally:
        atomic_json(root / "summary.json", {"samples": summary(manifest), "clip_count": len(manifest["clips"]),
            "quality_evaluated": False, "accuracy_evaluated": False})
        print("数据集：", root / "dataset.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="New session folder or this program's existing dataset")
    parser.add_argument("--url", default=URL)
    parser.add_argument("--seconds", type=float, default=8)
    args = parser.parse_args()
    if not math.isfinite(args.seconds) or not 6 <= args.seconds <= 8:
        parser.error("--seconds 必须在 6～8 秒之间")
    try:
        interactive(args)
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
