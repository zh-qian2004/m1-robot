#!/usr/bin/env python3
"""Isolated live calibration: labelled embeddings and scores, never update templates."""
import argparse
import asyncio
import json
import os
import sys
import time
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def write_json(path, value):
    with open(path, "w", encoding="utf-8") as handle:
        os.chmod(path, 0o600)
        json.dump(value, handle, ensure_ascii=False, indent=2)


def prepare():
    cfg_path = ROOT / "config/speaker.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    registry = Path(cfg["registry_path"])
    session = ROOT / "data/calibration" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    session.mkdir(parents=True, exist_ok=False, mode=0o700)
    write_json(session / "speaker-config.before.json", cfg)
    write_json(session / "speakers.snapshot.json", json.loads(registry.read_text(encoding="utf-8")))
    cfg.setdefault("learning", {})["enabled"] = False
    write_json(cfg_path, cfg)
    write_json(session / "manifest.json", {"created_at": time.time(), "status": "prepared",
               "raw_audio_saved": False, "template_updates": False,
               "resume_agent": not (Path("/userdata/developer/audio-agent/run/manual-stop")).exists()})
    print(json.dumps({"session": str(session), "learning_enabled": False}, ensure_ascii=False), flush=True)
    return session


async def capture(args):
    from websockets.asyncio.client import connect
    from speaker_identity import SpeakerIdentityService, SherpaOnnxSpeakerProvider, _cosine
    from input.audio_frame import AudioFormat, make_frame

    session = Path(args.session).resolve()
    if not (session / "speakers.snapshot.json").is_file():
        raise ValueError("invalid calibration session")
    cfg = json.loads((session / "speaker-config.before.json").read_text(encoding="utf-8"))
    cfg["registry_path"] = str(session / "speakers.snapshot.json")
    cfg["learning"] = {"enabled": False}
    cfg["evidence_max_gap_ms"] = 0
    cfg["min_audio_ms"] = 1500
    cfg["max_audio_ms"] = 6000
    cfg["history_size"] = 500
    vectors = []

    class Provider(SherpaOnnxSpeakerProvider):
        def embed(self, pcm, sample_rate=16000):
            vector = super().embed(pcm, sample_rate)
            vectors.append(vector)
            return vector

    service = SpeakerIdentityService(cfg, root=ROOT, provider=Provider(cfg["model_path"]))
    if not await service.start():
        raise RuntimeError(service.last_error)
    rows = []
    seen = set()

    def collect():
        for event in service._events:
            key = event.get("speaker_turn_id")
            if event.get("type") != "speaker.identity" or key in seen:
                continue
            seen.add(key)
            row = {"label": args.label, "condition": args.condition, "captured_at": time.time(), **event}
            if "confidence" in event and event.get("confidence") is not None and vectors:
                vector = vectors.pop(0)
                row["embedding"] = vector
                row["scores"] = {p["speaker_id"]: round(_cosine(vector, p["embedding"]), 5)
                                 for p in service.profiles.values()}
            rows.append(row)
            print(json.dumps({k: row.get(k) for k in ("label", "status", "reason", "audio_ms", "confidence", "margin")}, ensure_ascii=False), flush=True)

    async def record():
        url = "ws://127.0.0.1:8093/ws/audio/input?delivery=continuous&pre_roll_ms=0"
        async with connect(url, max_size=None) as ws:
            sequence = 0
            metadata = json.loads(await ws.recv())
            if metadata.get("encoding") != "pcm_16000_16_1" or not metadata.get("online"):
                raise ValueError("音频格式不匹配或麦克风离线")
            print("开始朗读！采样 %d 秒，每句话之间停顿 1～2 秒。" % args.seconds, flush=True)
            started = time.monotonic()
            next_progress = 15
            while True:
                packet = await asyncio.wait_for(ws.recv(), timeout=10)
                if isinstance(packet, str):
                    meta = json.loads(packet)
                    if meta.get("type") == "audio_start" and meta.get("encoding") != "pcm_16000_16_1":
                        raise ValueError("unexpected input encoding")
                    if meta.get("dropped_frames", 0):
                        raise ValueError("audio dropped during calibration; repeat this round")
                    continue
                sequence += 1
                await service.accept(make_frame(sequence=sequence, pcm=packet,
                    fmt=AudioFormat(16000, 1, 2), captured_at_ns=time.monotonic_ns()))
                collect()
                elapsed = time.monotonic() - started
                if elapsed >= next_progress:
                    print("进度 %ds / %ds，已提取 %d 个有效声纹片段" %
                          (int(elapsed), args.seconds, sum("embedding" in r for r in rows)), flush=True)
                    next_progress += 15
                if elapsed >= args.seconds:
                    break

    print("CALIBRATION_ARMED: " + args.label + " / " + args.condition, flush=True)
    if getattr(args, "wait_for_enter", False):
        # Probe and close before waiting: do not collect buffered pre-start audio.
        async with connect("ws://127.0.0.1:8093/ws/audio/input?delivery=continuous&pre_roll_ms=0") as probe:
            metadata = json.loads(await asyncio.wait_for(probe.recv(), timeout=10))
            if metadata.get("encoding") != "pcm_16000_16_1" or not metadata.get("online"):
                raise ValueError("麦克风尚未就绪")
        input("模型和麦克风就绪。准备好后按回车开始朗读：")
    await asyncio.sleep(args.delay)
    completed = False
    try:
        await record()
        completed = True
    finally:
        # Flush the last utterance through VAD using silence; no audio is published.
        sequence = (service.last_sequence or 0) + 1
        for i in range(30):
            await service.accept(make_frame(sequence=sequence+i, pcm=b"\0" * 640,
                fmt=AudioFormat(16000, 1, 2), captured_at_ns=time.monotonic_ns()))
        if service._inference_tasks:
            await asyncio.gather(*service._inference_tasks)
        collect()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = session / ("samples-" + stamp + "-" + uuid.uuid4().hex[:6] + ".json")
        write_json(path, {"label": args.label, "condition": args.condition,
                          "completed": completed, "samples": rows})
        await service.stop()
        print(json.dumps({"saved": str(path), "segments": len(rows),
                          "embeddings": sum("embedding" in row for row in rows)}, ensure_ascii=False), flush=True)


SENTENCES = [
    "现在开始测试机器人的声纹识别，请记住我平时说话的声音。",
    "今天房间里很安静，我用正常的音量和机器人交流。",
    "请告诉我机器人现在的电量，还有它目前的运行状态。",
    "我希望你能够听清不同距离和不同语气下的声音。",
    "明天如果天气不错，我准备吃完早饭以后出去散步。",
    "桌子上放着一本书，旁边还有一个装着温水的杯子。",
    "如果你没有听清楚我的话，可以请我再说一遍。",
    "我现在继续自然地说话，不刻意压低或者提高声音。",
    "这次测试只校准声音，不需要机器人执行运动操作。",
    "我的这一轮朗读已经结束，现在安静等待采样结果。",
]


def service_control(script, action=None):
    subprocess.run(["bash", str(script)] + ([action] if action else []), check=True)


def report(session):
    groups = {}
    files = sorted(session.glob("samples-*.json"))
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not payload.get("completed", False):
            continue
        for row in payload.get("samples", []):
            if "embedding" in row:
                groups.setdefault(row["label"], []).append(row)
    profiles = json.loads((session / "speakers.snapshot.json").read_text(encoding="utf-8"))["items"]
    output = {}
    for label, rows in groups.items():
        own = [r["scores"][label] for r in rows if label in r.get("scores", {})]
        others = [v for r in rows for key, v in r.get("scores", {}).items() if key != label]
        output[label] = {"samples": len(rows), "own_min": min(own) if own else None,
                         "own_median": sorted(own)[len(own)//2] if own else None,
                         "other_max": max(others) if others else None}
    write_json(session / "summary.json", {"groups": output, "profiles": [
        {"speaker_id": p["speaker_id"], "display_name": p["display_name"]} for p in profiles],
        "thresholds_applied": False})
    print("\n采样汇总（未自动修改阈值）：")
    print(json.dumps(output, ensure_ascii=False, indent=2))
    print("数据目录：", session)


def interactive(args):
    if args.session:
        session = Path(args.session).resolve()
    else:
        pending = sorted((ROOT / "data/calibration").glob("*/manifest.json"))
        pending = [p.parent for p in pending if json.loads(p.read_text()).get("status") != "completed"]
        session = pending[-1] if pending else prepare()
    original = json.loads((session / "speaker-config.before.json").read_text(encoding="utf-8"))
    profiles = json.loads((session / "speakers.snapshot.json").read_text(encoding="utf-8"))["items"]
    agent_script = Path("/userdata/developer/audio-agent/run/autostart-install/edge-service.sh")
    # Remember whether this invocation owns the Agent pause; old prepared sessions
    # were paused by the guided calibration and should resume when completed.
    manifest = json.loads((session / "manifest.json").read_text(encoding="utf-8"))
    if "resume_agent" not in manifest:
        manifest["resume_agent"] = not (agent_script.parent.parent / "manual-stop").exists()
    if args.resume_agent:
        manifest["resume_agent"] = True
    write_json(session / "manifest.json", manifest)
    print("\n声纹交互式校准：只保存特征与分数，不写入正式声纹库。")
    print("退出时恢复校准前的自动学习开关和 Agent 状态。\n会话：", session)
    try:
        if agent_script.exists():
            service_control(agent_script, "stop")
        cfg_path = ROOT / "config/speaker.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg.setdefault("learning", {})["enabled"] = False
        write_json(cfg_path, cfg)
        service_control(ROOT / "scripts/stop-input.sh")
        service_control(ROOT / "scripts/run-input.sh")
        while True:
            print("\n选择说话人：")
            for i, p in enumerate(profiles, 1):
                print(f"  {i}. {p['display_name']} ({p['speaker_id']})")
            print("  n. 未注册说话人    r. 查看汇总    q. 保存并退出")
            choice = input("> ").strip().lower()
            if choice == "q":
                break
            if choice == "r":
                report(session)
                continue
            if choice == "n":
                label = "unknown:" + (input("陌生人代号（例如 guest-a）：").strip() or "guest-a")
            elif choice.isdigit() and 1 <= int(choice) <= len(profiles):
                label = profiles[int(choice)-1]["speaker_id"]
            else:
                print("请输入有效编号。")
                continue
            conditions = ["normal-1m", "near-0.5m", "far-2m", "quiet-1m", "normal-1m-validation"]
            print("场景：1 正常/1米，2 近距/0.5米，3 远距/2米，4 轻声/1米，5 独立验证/1米")
            condition = input("场景编号 [1]：").strip() or "1"
            if not condition.isdigit() or not 1 <= int(condition) <= len(conditions):
                print("场景编号无效。")
                continue
            print("\n请仅让选中的人朗读，每句间停 1～2 秒：")
            for i, sentence in enumerate(SENTENCES, 1):
                print(f"{i}. {sentence}")
            print("模型加载后会等待你按回车，再开始计时。")
            rec = argparse.Namespace(session=str(session), label=label,
                    condition=conditions[int(condition)-1], seconds=90, delay=0, wait_for_enter=True)
            asyncio.run(capture(rec))
            report(session)
    finally:
        cfg_path = ROOT / "config/speaker.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg.setdefault("learning", {})["enabled"] = original.get("learning", {}).get("enabled", False)
        write_json(cfg_path, cfg)
        service_control(ROOT / "scripts/stop-input.sh")
        service_control(ROOT / "scripts/run-input.sh")
        if manifest.get("resume_agent") and agent_script.exists():
            service_control(agent_script, "start")
        manifest["status"] = "completed"
        write_json(session / "manifest.json", manifest)
        report(session)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    wizard = commands.add_parser("interactive")
    wizard.add_argument("--session")
    wizard.add_argument("--resume-agent", action="store_true", help="退出时启动 Agent（恢复先前已暂停的校准会话）")
    rec = commands.add_parser("capture")
    rec.add_argument("--session", required=True)
    rec.add_argument("--label", required=True)
    rec.add_argument("--condition", default="normal-1m")
    rec.add_argument("--seconds", type=int, choices=range(10, 181), default=90)
    rec.add_argument("--delay", type=int, choices=range(0, 31), default=10)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    elif args.command == "interactive":
        try:
            interactive(args)
        except KeyboardInterrupt:
            print("\n已中断，样本和退出恢复流程已执行。")
    else:
        asyncio.run(capture(args))
