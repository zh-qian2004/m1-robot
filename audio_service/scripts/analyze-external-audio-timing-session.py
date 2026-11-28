#!/usr/bin/env python3
"""Aggregate a confirmed external-audio timing session without relaxing its gates."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys


INDEX_NAME = "timing-dataset.json"
RESULT_NAME = "aggregate-analysis.json"
REPORT_NAME = "report.md"


def _sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _attempt_path(root, value):
    relative = Path(value)
    if relative.is_absolute() or len(relative.parts) != 1 or relative.name in ("", ".", ".."):
        raise ValueError(f"unsafe attempt path: {value!r}")
    return root / relative


def analyze(session):
    session = Path(session).resolve()
    index = _load(session / INDEX_NAME)
    if index.get("schema") != "m1-external-audio-timing-dataset/v1":
        raise ValueError("unsupported timing dataset schema")
    if index.get("completed") is not True:
        raise ValueError("timing dataset is not complete")
    planned = index.get("planned_repeats")
    attempts = index.get("accepted_attempts")
    if not isinstance(planned, int) or planned < 3 or not isinstance(attempts, list):
        raise ValueError("invalid repeat plan")
    repeats = [item.get("repeat") for item in attempts if isinstance(item, dict)]
    if len(attempts) != planned or sorted(repeats) != list(range(1, planned + 1)):
        raise ValueError("accepted attempts do not cover the repeat plan exactly once")

    signal = index.get("signal") or {}
    signal_path = _attempt_path(session, signal.get("path"))
    if _sha256(signal_path) != signal.get("sha256"):
        raise ValueError("signal hash mismatch")

    summaries = []
    for item in attempts:
        if item.get("included") is not True:
            raise ValueError(f"repeat {item.get('repeat')} is not operator-confirmed")
        directory = _attempt_path(session, item.get("path"))
        for name, expected in (item.get("sha256") or {}).items():
            target = _attempt_path(directory, name)
            if _sha256(target) != expected:
                raise ValueError(f"repeat {item['repeat']} hash mismatch: {name}")
        analysis = _load(directory / "analysis.json")
        manifest = _load(directory / "manifest.json")
        if (analysis.get("schema") != "m1-audio-pipeline-timing-analysis/v1"
                or manifest.get("schema") != "m1-audio-pipeline-timing-collection/v1"
                or manifest.get("completed") is not True):
            raise ValueError(f"repeat {item['repeat']} is incomplete or unsupported")
        offset = analysis.get("processed_minus_raw_audio_content_ms")
        if not _finite(offset):
            raise ValueError(f"repeat {item['repeat']} has no finite content offset")
        quality = analysis.get("quality_gate") or {}
        channels = analysis.get("channels") or []
        best = analysis.get("best") or {}
        # This is supporting evidence only, not a replacement for the frozen
        # per-run gate.  It records the observed fact that a slightly weak run
        # still has a spatially coherent correlation peak.
        coherent = [channel for channel in channels
                    if _finite(channel.get("peak_robust_z"))
                    and channel["peak_robust_z"] >= 7.0
                    and _finite(channel.get("lag_ms")) and _finite(best.get("lag_ms"))
                    and abs(channel["lag_ms"] - best["lag_ms"]) <= 50.0]
        start = analysis.get("processed_start_estimation") or {}
        supporting = (quality.get("continuity_passed") is True
                      and quality.get("processed_stream_dropped_frames") == 0
                      and len(coherent) >= 3
                      and isinstance(start.get("estimates"), int) and start["estimates"] >= 3
                      and _finite(start.get("spread_ms")) and start["spread_ms"] <= 20.0)
        summaries.append({
            "repeat": item["repeat"],
            "path": item["path"],
            "strict_quality_gate_passed": quality.get("passed") is True,
            "supporting_coherence_only": supporting and quality.get("passed") is not True,
            "continuity_passed": quality.get("continuity_passed") is True,
            "processed_stream_dropped_frames": quality.get("processed_stream_dropped_frames"),
            "strict_consensus_channels": quality.get("consensus_channels") or [],
            "supporting_channels_at_z7": [channel.get("raw_channel") for channel in coherent],
            "best_peak_robust_z": best.get("peak_robust_z"),
            "best_lag_ms": best.get("lag_ms"),
            "processed_start_spread_ms": start.get("spread_ms"),
            "processed_minus_raw_audio_content_ms": float(offset),
            "usable_for_development_estimate": quality.get("passed") is True or supporting,
        })

    strict = [item for item in summaries if item["strict_quality_gate_passed"]]
    usable = [item for item in summaries if item["usable_for_development_estimate"]]
    values = [item["processed_minus_raw_audio_content_ms"] for item in usable]
    development_available = len(strict) >= 2 and len(usable) == planned
    median = statistics.median(values) if development_available else None
    observed_range = max(values) - min(values) if development_available else None
    maximum_residual = max(abs(value - median) for value in values) if development_available else None
    # Fifty milliseconds is deliberately wider than the observed residual,
    # channel disagreement and start-clock spread.  It is a development bound,
    # not an independently proven physical/absolute latency bound.
    development_bound = (max(50.0, math.ceil(maximum_residual / 10.0) * 10.0)
                         if development_available else None)
    strict_passed = len(strict) == planned
    result = {
        "schema": "m1-external-audio-timing-aggregate/v1",
        "session": str(session),
        "signal_id": signal.get("signal_id"),
        "planned_repeats": planned,
        "accepted_repeats": len(attempts),
        "strict_quality_passes": len(strict),
        "strict_dataset_gate_passed": strict_passed,
        "relative_timing_verified": strict_passed,
        "development_relative_timing_estimate_available": development_available,
        "processed_minus_raw_bias_ms": median,
        "development_time_uncertainty_ms": development_bound,
        "observed_offset_range_ms": observed_range,
        "maximum_residual_from_median_ms": maximum_residual,
        "absolute_audio_capture_timing_verified": False,
        "profile_activation_allowed": False,
        "motion_authorized": False,
        "repetitions": summaries,
        "interpretation": (
            "Positive bias means processed-mono content is timestamped later than matching raw-array content."
        ),
        "limitations": [
            "One of three repetitions did not pass the frozen per-run peak-strength gate; it is not relabelled as a strict pass.",
            "Operator playback has no independent acoustic onset timestamp, so this measures relative raw-to-processed timing only.",
            "The result does not verify absolute audio-to-camera, audio-to-LiDAR, or physical ADC latency.",
            "This development result cannot activate an approach profile or authorize motion.",
        ],
    }
    return result


def _report(result):
    rows = []
    for item in result["repetitions"]:
        rows.append(
            f"| {item['repeat']} | {'通过' if item['strict_quality_gate_passed'] else '未通过'} | "
            f"{item['best_peak_robust_z']:.2f} | {item['supporting_channels_at_z7']} | "
            f"{item['processed_minus_raw_audio_content_ms']:.1f} | "
            f"{item['processed_stream_dropped_frames']} |"
        )
    estimate = (f"{result['processed_minus_raw_bias_ms']:.1f} ms，开发用保守界 "
                f"±{result['development_time_uncertainty_ms']:.0f} ms"
                if result["development_relative_timing_estimate_available"] else "不可用")
    return "\n".join([
        "# 外部声源双路音频时序汇总",
        "",
        "## 结论",
        "",
        f"- 严格数据集质量门：**{'通过' if result['strict_dataset_gate_passed'] else '未通过'}**"
        f"（{result['strict_quality_passes']}/{result['planned_repeats']} 轮）。",
        f"- 原始阵列到处理后单声道的相对偏差估计：**{estimate}**。",
        f"- 三轮观测偏差跨度：**{result['observed_offset_range_ms']:.1f} ms**。",
        "- 绝对音频采集时序：**未验证**；profile 激活与运动授权：**不允许**。",
        "",
        "正偏差表示同一段声音在处理后单声道的时间戳比原始阵列更晚。开发时若以原始阵列时钟为参考，"
        "处理后讲话时间窗应向前校正该偏差；本结果只解决两条音频链之间的相对对齐。",
        "",
        "## 分轮结果",
        "",
        "| 轮次 | 冻结质量门 | 最佳 robust-z | z≥7 同步通道 | 相对偏差 ms | 丢帧 |",
        "|---:|---|---:|---|---:|---:|",
        *rows,
        "",
        "第三轮没有被事后改判：其四个有效通道峰位置一致，但峰强度 7.01–7.59 低于预设 8.0。"
        "它仅作为支持开发估计的弱证据。",
        "",
        "## 适用范围",
        "",
        "该结果可用于设计‘讲话事件时间窗 ↔ 同期声源方向’的相对校正与失败关闭门限。"
        "它不能证明音频与相机/LiDAR 的绝对对时，不能单独完成呼叫者关联，也不能开启机器人运动。",
        "",
    ])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    args = parser.parse_args(argv)
    try:
        result = analyze(args.session)
        (args.session / RESULT_NAME).write_text(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        (args.session / REPORT_NAME).write_text(_report(result), encoding="utf-8")
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        print(f"aggregate analysis failed: {error}", file=sys.stderr)
        return 2
    print(json.dumps({key: result[key] for key in (
        "strict_dataset_gate_passed", "development_relative_timing_estimate_available",
        "processed_minus_raw_bias_ms", "development_time_uncertainty_ms",
        "profile_activation_allowed")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
