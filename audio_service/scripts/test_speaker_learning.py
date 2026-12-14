#!/usr/bin/env python3
"""Replay labelled WAV files through speaker VAD/embedding/automatic learning.

No microphone, ROS, Agent, or network access. Each invocation creates a new
output directory and a private registry. See speaker-learning.dataset.example.json.
Python 3.10-3.12 and the audio_service speaker dependencies are required.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import sys
import time
import wave
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NEGATIVE = "__negative__"


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def load_dataset(path, sample_rate=16000):
    path = Path(path).resolve()
    data = read_json(path)
    clips, hashes, phase_seen = [], set(), False
    for index, item in enumerate(data.get("clips", [])):
        item = dict(item)
        phase = item.get("phase", "learn")
        if phase not in {"learn", "evaluate"}:
            raise ValueError("phase must be learn or evaluate")
        if phase_seen and phase == "learn":
            raise ValueError("All learn clips must precede evaluate clips")
        phase_seen |= phase == "evaluate"
        label = item.get("label")
        if label is not None and (not isinstance(label, str) or not label.strip()):
            raise ValueError("label must be a nonempty string or null (unlabelled)")
        state = item.get("acoustic_state", "idle")
        if state not in {"idle", "suppressed", "near_end"}:
            raise ValueError("Invalid acoustic_state")
        wav_path = (path.parent / item["path"]).resolve()
        with wave.open(str(wav_path), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, sample_rate, "NONE"):
                raise ValueError(f"Need {sample_rate} Hz mono PCM16 WAV: {wav_path}")
            pcm = wav.readframes(wav.getnframes())
        if not pcm:
            raise ValueError(f"Empty WAV: {wav_path}")
        digest = hashlib.sha256(pcm).hexdigest()
        if digest in hashes:
            raise ValueError(f"Repeated audio (including learn/evaluation leakage): {wav_path}")
        hashes.add(digest)
        clips.append({**item, "index": index, "path": str(wav_path), "phase": phase,
                      "label": label, "acoustic_state": state, "sha256": digest,
                      "duration_ms": len(pcm) * 1000 / (sample_rate * 2)})
    if not clips:
        raise ValueError("Dataset contains no clips")
    return data, clips


def summarise(events, clips, seed_labels):
    turns, bindings, registrations = {}, dict(seed_labels), []
    metrics = Counter()
    for row in events:
        event = row["event"]
        if event.get("type") == "speaker.identity":
            turns[event["speaker_turn_id"]] = row
        if event.get("type") == "speaker.auto_registered":
            evidence = [turns[t] for t in event.get("evidence", []) if t in turns]
            labels = {r["label"] for r in evidence}
            labelled = bool(evidence) and None not in labels and NEGATIVE not in labels
            if labelled and len(labels) == 1:
                bindings[event["speaker_id"]] = next(iter(labels))
            registrations.append({**event, "labels": sorted(str(v) for v in labels),
                                  "mixed_labels": len(labels) > 1,
                                  "negative_evidence": NEGATIVE in labels})
        if event.get("type") == "speaker.learning.failed" or event.get("status") == "failed":
            metrics["processing_errors"] += 1
    ids_by_label = defaultdict(set)
    for speaker_id, label in bindings.items():
        ids_by_label[label].add(speaker_id)
    expected_known_labels = set(ids_by_label) | {c["label"] for c in clips
        if c["phase"] == "learn" and c["label"] not in {None, NEGATIVE}}
    evaluated_clips = set()
    for row in turns.values():
        if row["phase"] != "evaluate":
            continue
        evaluated_clips.add(row["clip_index"])
        metrics["evaluation_decisions"] += 1
        label, event = row["label"], row["event"]
        if label is None:
            metrics["unlabelled_decisions"] += 1
            continue
        if event.get("status") == "failed":
            metrics["failed_decisions"] += 1
            continue
        accepted = event.get("status") == "verified"
        predicted = bindings.get(event.get("speaker_id"))
        if label != NEGATIVE and label in expected_known_labels:
            metrics["known_decisions"] += 1
            metrics["correct_known" if accepted and predicted == label else
                    "wrong_identity" if accepted else "missed_known"] += 1
        else:
            metrics["unknown_or_negative_decisions"] += 1
            metrics["false_accept" if accepted else "correct_reject"] += 1
    return {"metrics": dict(metrics), "label_bindings": bindings,
            "registrations": registrations,
            "duplicate_identities": {k: sorted(v) for k, v in ids_by_label.items() if len(v) > 1},
            "evaluation_clips_without_decisions": [c["index"] for c in clips
                if c["phase"] == "evaluate" and c["index"] not in evaluated_clips],
            "learn_labels_without_identity": sorted({c["label"] for c in clips
                if c["phase"] == "learn" and c["label"] not in {None, NEGATIVE}}
                - set(ids_by_label))}


async def replay(args, provider=None):
    root = Path(args.service_root).resolve()
    sys.path.insert(0, str(root / "src"))
    from input.audio_frame import AudioFormat, make_frame
    from speaker_identity import SpeakerIdentityService

    config_path = Path(args.config) if args.config else root / "config/speaker.json"
    cfg = read_json(config_path)
    original = copy.deepcopy(cfg)
    if (cfg.get("sample_rate", 16000), cfg.get("frame_ms", 20)) != (16000, 20):
        raise ValueError("This runner requires production 16 kHz / 20 ms configuration")
    dataset, clips = load_dataset(args.manifest)
    seed_labels = dataset.get("seed_labels", {})
    if not isinstance(seed_labels, dict) or any(not isinstance(v, str) or not v.strip()
            or v == NEGATIVE for v in seed_labels.values()):
        raise ValueError("seed_labels must map speaker IDs to nonempty person labels")
    # Validate everything before creating the isolated run directory.
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    cfg["registry_path"] = str(output / "speakers.json")
    cfg["enabled"] = True
    cfg["num_threads"] = 1
    cfg.setdefault("learning", {}).update(enabled=True, auto_register=True)
    cfg["history_size"] = 10000
    if args.seed_registry:
        seed = read_json(args.seed_registry)
        write_json(cfg["registry_path"], seed)
        missing = set(seed_labels) - {p["speaker_id"] for p in seed.get("items", [])}
        if missing:
            raise ValueError(f"seed_labels IDs absent from seed registry: {sorted(missing)}")
    elif seed_labels:
        raise ValueError("seed_labels requires --seed-registry")
    service = SpeakerIdentityService(cfg, root=root, provider=provider,
        acoustic_state_provider=lambda: {"last": {"state": acoustic[0]}})
    acoustic, events, sequence, evaluation_registry = ["idle"], [], 0, None
    frame_bytes = 640
    fmt = AudioFormat(16000, 1, 2)
    monotonic_anchor = time.monotonic_ns()
    current = [None]
    # Capture every event directly, independent of the service's bounded UI history.
    publish = service._publish
    with (output / "events.jsonl").open("w", encoding="utf-8") as event_file:
        async def collect(payload):
            await publish(payload)
            clip = current[0]
            row = {"clip_index": clip["index"], "path": clip["path"],
                   "phase": clip["phase"], "label": clip["label"],
                   "event": {**payload, "occurred_at": time.time()}}
            events.append(row)
            event_file.write(json.dumps(row, ensure_ascii=False) + "\n")
            event_file.flush()
        service._publish = collect

        async def drain():
            while service._inference_tasks:
                await asyncio.gather(*list(service._inference_tasks))

        async def feed(pcm, synthetic=False):
            nonlocal sequence
            sequence += 1
            floor = service._noise_floor_dbfs
            if synthetic:
                # Synthetic file boundaries must not manufacture higher SNR.
                # accept updates noise BEFORE quality evaluation; compensate first.
                service._noise_floor_dbfs = (floor + 96 * 0.02) / 0.98
            await service.accept(make_frame(sequence=sequence, pcm=pcm, fmt=fmt,
                captured_at_ns=monotonic_anchor + sequence * 20_000_000))
            if synthetic:
                service._noise_floor_dbfs = floor
            await drain()

        try:
            if not await service.start():
                raise RuntimeError(service.last_error)
            initial_profiles = service.list_profiles()
            for clip in clips:
                current[0] = clip
                if clip["phase"] == "evaluate" and evaluation_registry is None:
                    service.learning.config["enabled"] = False
                    evaluation_registry = copy.deepcopy(service.profiles)
                acoustic[0] = clip["acoustic_state"]
                service._clear_evidence()  # Never pool different labelled files.
                before = len(events)
                with wave.open(clip["path"], "rb") as wav:
                    while pcm := wav.readframes(320):
                        await feed(pcm.ljust(frame_bytes, b"\0"))
                        if args.realtime:
                            await asyncio.sleep(0.02)
                # An explicit independent-file boundary closes the final VAD turn.
                acoustic[0] = "idle"
                tail_frames = max(75, (service.end_silence_ms + service.pre_roll_ms + 400) // 20 + 2)
                for _ in range(tail_frames):
                    await feed(b"\0" * frame_bytes, synthetic=True)
                service._pre_roll.clear()
                service._pre_roll_states.clear()
                service._pre_roll_usable_voice.clear()
                service._pre_roll_dbfs.clear()
                service._clear_evidence()
                rows = events[before:]
                counts = Counter(e["event"]["type"] for e in rows)
                print(json.dumps({"clip": clip["index"], "label": clip["label"],
                    "phase": clip["phase"], "events": dict(counts),
                    "identities": [{k: r["event"].get(k) for k in
                        ("status", "reason", "speaker_id", "confidence", "audio_ms")}
                        for r in rows if r["event"]["type"] == "speaker.identity"],
                    "registered_ids": [r["event"]["speaker_id"] for r in rows
                        if r["event"]["type"] == "speaker.auto_registered"],
                    "profiles": len(service.profiles), "candidates": service.learning.status()["candidates"]},
                    ensure_ascii=False), flush=True)
            await drain()
            service._save_profiles()
            frozen = evaluation_registry is None or service.profiles == evaluation_registry
            report = {"completed": True, "output": str(output),
                "scope": "Offline WAV -> production VAD -> real embedding -> automatic learning; isolated registry",
                "limitations": ["Accelerated mode does not evaluate latency, TTL or enhancement cooldown",
                    "Independent files receive synthetic boundary silence; continuous split clips are not independent evidence",
                    "Playback state comes from manifest metadata; this does not validate AEC or playback detection",
                    "Exact duplicate PCM is rejected; independent annotation and provenance remain the dataset author's responsibility"],
                "realtime": bool(args.realtime), "clips": clips,
                "clip_count": len(clips), "audio_ms": sum(c["duration_ms"] for c in clips),
                "initial_profiles": initial_profiles, "final_profiles": service.list_profiles(),
                "production_config": original, "test_config": cfg,
                "evaluation_performed": evaluation_registry is not None,
                "evaluation_registry_unchanged": frozen if evaluation_registry is not None else None,
                "service_status": service.status(),
                **summarise(events, clips, seed_labels)}
            write_json(output / "report.json", report)
            if not frozen:
                raise RuntimeError("Registry changed during frozen evaluation")
            print("Report: " + str(output / "report.json"), flush=True)
            return report
        except BaseException as exc:
            write_json(output / "failure.json", {"completed": False,
                "error": f"{type(exc).__name__}: {exc}", "clip": current[0]})
            raise
        finally:
            await service.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", help="Labelled WAV dataset JSON; prompted if omitted")
    parser.add_argument("--service-root", default=str(ROOT))
    parser.add_argument("--config")
    parser.add_argument("--output", help="New directory; never reuses a registry")
    parser.add_argument("--seed-registry", help="Optional existing registry, copied read-only into test run")
    parser.add_argument("--realtime", action="store_true", help="Pace each input frame at 20 ms")
    args = parser.parse_args()
    if not args.manifest:
        print("仅回放已有 WAV；不采集麦克风、不访问云端、不修改正式声纹库。Ctrl+C 停止。")
        args.manifest = input("数据集 JSON 路径（空行退出）：").strip().strip('"')
        if not args.manifest:
            return
    if not args.output:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        args.output = str(Path(args.service_root) / "data/speaker-tests" / stamp)
    asyncio.run(replay(args))


if __name__ == "__main__":
    main()
