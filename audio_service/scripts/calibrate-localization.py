#!/usr/bin/env python3
"""在本机交互式完成三麦声源标定；仅依赖 Python 标准库与系统 SSH。"""
import argparse
import contextlib
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlparse
import wave


CALIBRATION = "/api/audio/localization/calibration"
POSITIONS = (("front", "正前方", 0), ("left", "机器人左前方", 45), ("right", "机器人右前方", -45))
REJECTIONS = {
    "playback": "机器人正在播放", "not_speech": "未检测到讲话", "speech": "未检测到讲话",
    "clipping": "声音削波", "consistency": "时差不一致", "inconsistent": "时差不一致",
    "coherence": "通道相关性不足", "ambiguous": "时差有歧义", "window": "采样窗口外",
    "missing": "缺少诊断数据", "invalid_tdoa": "时差无效", "tdoa": "时差无效",
    "peak": "时差峰值不明确", "stale": "采集数据已过期", "clip": "声音削波",
}


class CalibrationError(Exception):
    pass


class UserQuit(Exception):
    pass


class PreviousPhase(Exception):
    pass


def service_summary(value):
    """仅保留诊断元数据，不接收 PCM、逐帧样本或其他未知响应字段。"""
    scalars = ("id", "service", "status", "online", "valid", "reason", "source", "frame",
               "calibrated", "scope", "label", "azimuth_deg", "elevation_deg", "age_ms",
               "quality_score", "duration_seconds", "elapsed_seconds", "remaining_seconds",
               "progress", "accepted_frames", "rejected_frames", "collecting", "can_commit", "last_error",
               "warmup", "analysis_window_ms", "analysis_window_frames", "analysis_window_chunks", "spectral_smoothing_frames",
               "observation_age_ms", "observation_reference",
               "window_start_age_ms", "window_centre_age_ms", "window_end_age_ms",
               "start_mono", "end_mono", "centre_mono", "span_ms", "frames", "timestamp_kind")
    arrays = ("delays_samples", "tdoa_mad_samples", "channel_levels_db", "raw_tdoa_samples", "pair_coherence",
              "pair_peak_ratios", "pairs_tdoa_samples")

    def numeric(item):
        return isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(item)

    def vector(item):
        if isinstance(item, list) and len(item) <= 6 and all(numeric(part) for part in item):
            return item[:]
        if isinstance(item, dict):
            return {str(key)[:80]: part for key, part in list(item.items())[:20] if numeric(part)}
        return None

    def summary(item, depth=0):
        if not isinstance(item, dict) or depth > 3:
            return {}
        result = {}
        for key in scalars:
            part = item.get(key)
            if key in item and (part is None or isinstance(part, (str, bool)) or numeric(part)):
                result[key] = part[:1024] if isinstance(part, str) else part
        for key in arrays:
            if key in item:
                result[key] = vector(item[key])
        for key in ("rejection_counts", "playback_rejection_counts", "missing_diagnostics_counts"):
            if isinstance(item.get(key), dict):
                result[key] = vector(item[key])
        for key in ("calibration", "last_capture", "template", "capture", "analysis_window"):
            if isinstance(item.get(key), dict):
                result[key] = summary(item[key], depth + 1)
        for key in ("draft_templates", "templates"):
            if isinstance(item.get(key), list):
                result[key] = [summary(template, depth + 1) for template in item[key][:30]]
        diagnostics = item.get("diagnostics_summary")
        if isinstance(diagnostics, dict):
            result["diagnostics_summary"] = {}
            for key in ("channel_levels_db", "speech_band_level_db", "snr_db", "pair_coherence", "pair_peak_ratios"):
                if isinstance(diagnostics.get(key), dict):
                    result["diagnostics_summary"][key] = {
                        name: part if numeric(part) else vector(part)
                        for name, part in diagnostics[key].items() if name in ("frames", "mean", "min", "max", "last")
                    }
        return result

    return summary(value)


class SessionLog:
    def __init__(self, config, base_dir=None, utc_now=None):
        self.utc_now = utc_now or (lambda: datetime.now(timezone.utc))
        started = self.utc_now().astimezone(timezone.utc)
        base = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[1] / "data" / "localization-sessions"
        base.mkdir(parents=True, exist_ok=True)
        stamp = started.strftime("%Y%m%dT%H%M%S.%fZ")
        self.path = base / stamp
        suffix = 1
        while True:
            try:
                self.path.mkdir()
                break
            except FileExistsError:
                suffix += 1
                self.path = base / f"{stamp}-{suffix}"
        self.path = self.path.resolve()
        self.current_label = None
        mode = config.get("mode") or (("raw_audio_verification" if config.get("record_raw") else "verification_metadata")
                                      if config.get("verify") else
                                      ("raw_audio_diagnostic" if config.get("record_raw") else "metadata"))
        self.manifest = {"schema": "m1-localization-session/v1", "started_at": self.timestamp(started),
                         "status": "running", "mode": mode,
                         "audio_recorded": False, "recordings": [], "config": config}
        self.write_manifest()
        self.record("session_started")

    @staticmethod
    def timestamp(value):
        return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def write_manifest(self):
        temporary = self.path / "manifest.tmp"
        temporary.write_text(json.dumps(self.manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path / "manifest.json")

    def record(self, event, label=None, **fields):
        entry = {"utc": self.timestamp(self.utc_now()), "event": event,
                 "label": label if label is not None else self.current_label, **fields}
        with (self.path / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")

    def finish(self, status, exit_code, error=None):
        self.record("session_finished", status=status, exit_code=exit_code, error=error)
        self.manifest.update(status=status, exit_code=exit_code, finished_at=self.timestamp(self.utc_now()), error=error)
        self.write_manifest()

    def audio_saved(self, phase, recording_id, path, frames):
        self.manifest["recordings"].append({"phase": phase, "recording_id": recording_id,
                                            "wav_path": str(path), "frames": frames,
                                            "saved_at": self.timestamp(self.utc_now())})
        self.manifest["audio_recorded"] = True
        self.write_manifest()
        self.record("recording_downloaded", phase=phase, recording_id=recording_id, wav_path=str(path), frames=frames)


class RecordingClient:
    """记录已有请求，不增加采样前后的网络操作。"""
    def __init__(self, client, session):
        self.client, self.session = client, session

    def request(self, method, path, payload=None):
        label = (payload or {}).get("label") or self.session.current_label
        self.session.record("api_request", label=label, method=method, path=path,
                            request=service_summary(payload or {}))
        started = time.monotonic()
        try:
            value = self.client.get(path) if method == "GET" else self.client.post(path, payload)
        except Exception as error:
            self.session.record("api_error", label=label, method=method, path=path, error=str(error)[:1024])
            raise
        self.session.record("api_response", label=label or value.get("label"), method=method, path=path,
                            elapsed_ms=round((time.monotonic() - started) * 1000, 2), service=service_summary(value))
        return value

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, payload=None):
        return self.request("POST", path, payload or {})

    def download(self, path, destination, max_bytes):
        self.session.record("api_download_started", method="GET", path=path, destination=str(destination))
        try:
            size = self.client.download(path, destination, max_bytes)
        except Exception as error:
            self.session.record("api_error", method="GET", path=path, error=str(error)[:1024])
            raise
        self.session.record("api_download_finished", method="GET", path=path, bytes=size)
        return size


def diagnostic_metadata(value, depth=0):
    """保留状态数值与标签；过滤音频、二进制和超长数组。"""
    if depth > 10:
        return None
    if isinstance(value, dict):
        result = {}
        for key, part in value.items():
            name = str(key).lower()
            if (any(token in name for token in ("pcm", "base64", "waveform", "raw_audio"))
                    or name in ("audio", "audio_data", "samples", "raw_samples", "buffer", "data")):
                continue
            result[str(key)] = diagnostic_metadata(part, depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [diagnostic_metadata(part, depth + 1) for part in value] if len(value) <= 64 else None
    if isinstance(value, str):
        return value[:1024]
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


class DiagnosticWizard:
    """只读轮询现有状态；不启动标定、不提交、不采集原始音频。"""
    def __init__(self, client, session, duration=8, prompt=input, output=print,
                 sleep=time.sleep, clock=time.monotonic, check_connection=None):
        self.client, self.session, self.duration = client, session, duration
        self.prompt, self.output, self.sleep, self.clock = prompt, output, sleep, clock
        self.check_connection = check_connection or (lambda: None)
        self.seen = set()

    def phase(self, label, title, seconds):
        self.prepare(label, title)
        started = self.clock()
        deadline = started + seconds
        self.output(f"现在开始：{title}，持续 {seconds:g} 秒。")
        self.session.record("phase_started", phase=label, duration_seconds=seconds)
        totals = {"polls": 0, "unique_observations": 0, "within_phase": 0, "duplicates": 0, "excluded": 0}
        while self.clock() < deadline:
            self.check_connection()
            sent = self.clock()
            value = self.client.get("/api/audio/localization")
            received = self.clock()
            self.observe(label, value, sent, received, started, seconds, totals)
            remaining = max(0, deadline - self.clock())
            if remaining:
                self.sleep(min(0.12, remaining))
        self.session.record("phase_finished", phase=label, elapsed_seconds=round(self.clock() - started, 3), **totals)
        self.output(f"本阶段结束：唯一观测 {totals['unique_observations']} 条，阶段内 {totals['within_phase']} 条，"
                    f"重复读取 {totals['duplicates']} 次，边界或不可用 {totals['excluded']} 条。")

    def prepare(self, label, title, allow_back=False):
        self.session.current_label = label
        navigation = "，b 返回上一阶段" if allow_back else ""
        message = f"{title}。就位后按回车开始倒计时{navigation}，或输入 q 退出："
        self.session.record("prompt", phase=label, message=message)
        while True:
            answer = self.prompt(message).strip().lower()
            choices = ("", "q", "b") if allow_back else ("", "q")
            self.session.record("choice", phase=label, choice=answer if answer in choices else "invalid")
            if answer == "q":
                raise UserQuit()
            if allow_back and answer == "b":
                raise PreviousPhase()
            if answer == "":
                break
            self.output("请输入提示中的选项。")
        for countdown in (3, 2, 1):
            self.output(f"{countdown} 秒后开始。")
            self.sleep(1)

    def observe(self, label, value, sent, received, started, seconds, totals):
        totals["polls"] += 1
        metrics = value.get("metrics") or {}
        counter = metrics.get("processed_chunks")
        identified = isinstance(counter, int) and not isinstance(counter, bool) and counter >= 0
        identity = (value.get("pid"), counter) if identified else None
        duplicate = identified and identity in self.seen
        reference = value.get("observation_reference", "window_end")
        age = value.get("window_end_age_ms")
        if age is None and reference == "window_end":
            age = value.get("observation_age_ms")
        age_known = isinstance(age, (int, float)) and not isinstance(age, bool) and math.isfinite(age) and age >= 0
        capture = value.get("capture") or {}
        frames, rate = number(capture.get("chunk_frames")), number(capture.get("sample_rate"))
        frame_ms = number(value.get("analysis_window_ms"))
        duration_basis = "analysis_window_ms"
        if frame_ms <= 0:
            frame_ms = 1000 * frames / rate if frames > 0 and rate > 0 else None
            duration_basis = "capture_chunk"
        start_age = value.get("window_start_age_ms")
        start_age_known = isinstance(start_age, (int, float)) and not isinstance(start_age, bool) and math.isfinite(start_age) and start_age >= 0
        full_start_age = max(start_age if start_age_known else 0, age + frame_ms) if age_known and frame_ms is not None else None
        start_lower = (sent - started) * 1000 - full_start_age if full_start_age is not None else None
        end_upper = (received - started) * 1000 - age if age_known else None
        warmup = (value.get("warmup") is True or value.get("reason") in ("warmup", "warming_up")
                  or value.get("dsp_reason") in ("warmup", "warming_up"))
        if duplicate:
            classification = "duplicate"
            totals["duplicates"] += 1
        elif not identified:
            classification = "counter_unknown"
        elif warmup:
            classification = "warmup"
        elif not age_known or frame_ms is None:
            classification = "timing_unknown"
        elif age > 500:
            classification = "stale"
        elif start_lower < 0:
            classification = "boundary_old"
        elif end_upper > seconds * 1000:
            classification = "boundary_end"
        elif value.get("online") is not True:
            classification = "capture_offline"
        else:
            classification = "within_phase"
            totals["within_phase"] += 1
        timing = {"request_offset_ms": round((sent - started) * 1000, 3),
                  "received_offset_ms": round((received - started) * 1000, 3),
                  "round_trip_ms": round((received - sent) * 1000, 3),
                  "observation_age_ms": age if age_known else None,
                  "observation_reference": reference, "age_basis": "window_end_age_ms" if value.get("window_end_age_ms") is not None else reference,
                  "age_ms": diagnostic_metadata(value.get("age_ms")), "frame_duration_ms": frame_ms,
                  "frame_duration_basis": duration_basis, "analysis_window_frames": diagnostic_metadata(value.get("analysis_window_frames")),
                  "window_start_age_ms": start_age if start_age_known else None,
                  "window_centre_age_ms": diagnostic_metadata(value.get("window_centre_age_ms")), "warmup": warmup,
                  "estimated_frame_start_lower_ms": start_lower,
                  "estimated_frame_end_upper_ms": end_upper,
                  "classification": classification, "processed_chunks": counter if identified else None}
        if duplicate:
            self.session.record("diagnostic_poll", phase=label, timing=timing)
        else:
            if identified:
                self.seen.add(identity)
                totals["unique_observations"] += 1
            if classification != "within_phase":
                totals["excluded"] += 1
            self.session.record("diagnostic_snapshot", phase=label, timing=timing,
                                snapshot=diagnostic_metadata(value))

    def run(self):
        self.output("只读状态诊断：静默 5 秒、正前方持续讲话、机器人左前方持续讲话。")
        self.output("请保持约 1 米、同一说话高度、头部固定；面对机器人时，它的左侧是你的右侧。请暂停 Agent 对话。")
        self.output("本次保存数值状态，不保存原始音频；采样中请保持各阶段要求。")
        self.session.record("diagnostic_protocol", poll_seconds=0.12,
                            timing_basis="observation_age_ms", stale_after_ms=500,
                            note="仅记录轮询时最新状态；按处理计数去重。阶段边界与未知时序不算阶段内观测。")
        self.phase("silence", "保持静默", 5)
        self.phase("front", "站在机器人正前方，连续朗读", self.duration)
        self.phase("left", "站在机器人左前方约 45°，以相同距离连续朗读", self.duration)
        self.session.current_label = None
        self.output("诊断记录已完成，请将上方会话日志目录交给分析者。")


def validate_raw_wav(path, expected_frames):
    try:
        with wave.open(str(path), "rb") as reader:
            if (reader.getnchannels(), reader.getframerate(), reader.getsampwidth(), reader.getcomptype()) != (6, 16000, 2, "NONE"):
                raise CalibrationError("录音格式不符：需要 6 通道、16000 Hz、16 位 PCM WAV。")
            if reader.getnframes() != expected_frames:
                raise CalibrationError(f"录音帧数不符：需要 {expected_frames}，实际 {reader.getnframes()}。")
            if len(reader.readframes(expected_frames + 1)) != expected_frames * 6 * 2:
                raise CalibrationError("录音文件内容不完整。")
    except (wave.Error, EOFError) as error:
        raise CalibrationError(f"无法解析录音 WAV：{error}") from error


class RawDiagnosticWizard(DiagnosticWizard):
    def phase(self, label, title, seconds):
        self.prepare(label, title)
        started = self.clock()
        requested_at = self.session.timestamp(self.session.utc_now())
        state = self.client.post("/api/audio/localization/recording/start", {
            "label": label, "duration_seconds": seconds,
        })
        recording_id = state.get("id")
        if not isinstance(recording_id, str) or not recording_id or len(recording_id) > 128:
            raise CalibrationError("录制服务未返回有效录制编号。")
        self.session.record("recording_created", phase=label, recording_id=recording_id,
                            service=diagnostic_metadata(state))
        expected_frames = round(seconds * 16000)
        fmt = state.get("format") or {}
        if state.get("status") != "recording" or state.get("target_frames") != expected_frames:
            raise CalibrationError("录制服务未确认开始或目标帧数不符，详情已保存在日志。")
        if (fmt.get("sample_rate"), fmt.get("channels"), fmt.get("sample_width_bytes"), fmt.get("sample_format")) != (16000, 6, 2, "s16le"):
            raise CalibrationError("录制服务返回的原始音频格式不符，详情已保存在日志。")
        self.output("现在开始保持静默，直到脚本显示本阶段结束。" if label.startswith("silence")
                    else "现在开始连续循环朗读，直到脚本显示本阶段结束；请保持位置和自然音量。")
        self.session.record("phase_started", phase=label, recording_id=recording_id,
                            duration_seconds=seconds, window_basis="server_recording_metadata")
        endpoint = "/api/audio/localization/recording/" + quote(recording_id, safe="")
        deadline = self.clock() + seconds + 20
        totals = {"polls": 0, "unique_observations": 0, "within_phase": 0, "duplicates": 0, "excluded": 0}
        announced_stop, last_remaining, snapshot_warning = False, None, False
        state = self.client.get(endpoint)
        while True:
            self.check_connection()
            self.session.record("recording_status", phase=label, recording_id=recording_id,
                                service=diagnostic_metadata(state), elapsed_seconds=round(self.clock() - started, 3))
            if state.get("id") != recording_id:
                raise CalibrationError("录制状态编号不匹配，已停止本地流程。")
            status = state.get("status")
            recorded = number(state.get("recorded_frames"))
            if recorded >= expected_frames and not announced_stop:
                self.output("本阶段结束，录音已采满，可以停止讲话或保持静默；正在保存录音。")
                self.session.record("recording_target_reached", phase=label, recording_id=recording_id,
                                    recorded_frames=recorded)
                announced_stop = True
            if status == "failed":
                raise CalibrationError(f"录制失败（{recording_id}）：{state.get('error') or state.get('reason') or '请查看会话日志。'}")
            if status in ("writing", "completed") and recorded != expected_frames:
                raise CalibrationError("服务端录制已停止，但帧数未达到预期，详情已保留。")
            if status == "completed":
                break
            if status not in ("recording", "writing"):
                raise CalibrationError(f"录制状态无效：{status}。")
            if self.clock() >= deadline:
                raise CalibrationError(f"等待录制完成超时（{recording_id}）。已有文件与服务端草稿已保留。")
            if status == "recording":
                remaining = math.ceil(max(0, number(state.get("remaining_seconds"), (expected_frames - recorded) / 16000)))
                if remaining != last_remaining:
                    self.output(f"剩余约 {remaining} 秒｜已录制 {int(recorded)}/{expected_frames} 帧。")
                    last_remaining = remaining
                sent = self.clock()
                try:
                    snapshot = self.client.get("/api/audio/localization")
                except CalibrationError as error:
                    self.session.record("snapshot_error", phase=label, recording_id=recording_id, error=str(error))
                    if not snapshot_warning:
                        self.output("暂时无法读取定位状态，继续等待当前录音完成。")
                        snapshot_warning = True
                else:
                    self.observe(label, snapshot, sent, self.clock(), started, seconds, totals)
            self.sleep(0.25)
            state = self.client.get(endpoint)
        destination = self.session.path / f"{label}.wav"
        partial = self.session.path / f"{label}.wav.part"
        if destination.exists() or partial.exists():
            raise CalibrationError(f"本机已有同名录音文件，未覆盖：{destination}")
        self.client.download(endpoint + "/audio", partial, expected_frames * 12 + 65536)
        validate_raw_wav(partial, expected_frames)
        partial.replace(destination)
        self.session.audio_saved(label, recording_id, destination, expected_frames)
        phase_metadata = {"phase": label, "recording_id": recording_id, "requested_at_utc": requested_at,
                          "saved_at_utc": self.session.timestamp(self.session.utc_now()),
                          "wav_path": str(destination), "validated_frames": expected_frames,
                          "service": diagnostic_metadata(state),
                          "snapshot_timing_note": "快照时间范围由本机start请求估计；录音精确时段以服务端metadata为准。"}
        (self.session.path / f"{label}.json").write_text(json.dumps(phase_metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        self.session.record("phase_finished", phase=label, recording_id=recording_id,
                            elapsed_seconds=round(self.clock() - started, 3), **totals)
        self.output(f"录音已校验并保存：{destination}")

    def run(self):
        self.output("六通道录音诊断：静默 3 秒、正前方讲话、机器人左前方讲话。每段会单独询问是否就位。")
        self.output("请距机器人约 1 米，保持同一说话高度、嘴朝机器人；保持机器人头部固定，并暂停 Agent 对话。")
        self.output("面对机器人时，它的左侧是你的右侧。开始提示出现后连续朗读，直到脚本明确显示本阶段结束。")
        self.output("请循环朗读：今天我在测试机器人的麦克风，我会站在这里用自然的声音连续说话。")
        self.session.record("diagnostic_protocol", record_raw=True, poll_seconds=0.25,
                            silence_seconds=3, speech_seconds=self.duration,
                            note="共享输入六通道原始录音；精确录音边界以服务端metadata为准。")
        self.phase("silence", "请保持静默", 3)
        self.phase("front", "请站在机器人正前方，准备连续循环朗读", self.duration)
        self.phase("left", "请站在机器人左前方约 45°、相同距离，准备连续循环朗读", self.duration)
        self.session.current_label = None
        self.output("六通道录音诊断完成，请将会话日志目录交给分析者。")


class VerificationWizard(DiagnosticWizard):
    """独立有标签验收；只读模型，显式选择时才保存原始录音。"""
    def __init__(self, client, session, duration=8, positions=None, repeats=2, record_raw=False, **kwargs):
        super().__init__(client, session, duration, **kwargs)
        self.positions = tuple(positions or (item[0] for item in POSITIONS))
        self.repeats, self.record_raw = repeats, record_raw
        self.trials, self.current_trial, self.frozen = [], None, None
        self.stage_index, self.phase_attempts = 0, {}
        self.version_consistent = True
        self.labels = {}
        self.raw = RawDiagnosticWizard(client, session, duration, **kwargs) if record_raw else None
        if self.raw:
            self.raw.observe = self.observe
            self.raw.prepare = self.prepare

    def prepare(self, label, title):
        while True:
            try:
                return super().prepare(label, title, allow_back=True)
            except PreviousPhase:
                if self.stage_index > 0:
                    raise
                self.output("已是第一阶段，无法返回；按回车开始本阶段，或 q 退出。")

    def review(self, last=False):
        next_action = "完成验收" if last else "确认并进入下一阶段"
        message = f"本阶段已保存。回车{next_action}，r 撤销本段并重采，b 撤销并返回上一阶段，q 退出："
        self.session.record("prompt", phase=self.current_trial["capture_phase"], message=message)
        while True:
            answer = self.prompt(message).strip().lower()
            self.session.record("verification_review_choice", phase=self.current_trial["phase"],
                                capture_phase=self.current_trial["capture_phase"], choice=answer)
            if answer == "q":
                raise UserQuit()
            if answer == "b" and self.stage_index == 0:
                self.output("已是第一阶段，无法返回；可输入 r 重采本段。")
                continue
            if answer in ("", "r", "b"):
                return answer
            self.output("请输入回车、r、b 或 q。")

    def withdraw_from(self, stage_index, reason):
        for item in self.trials:
            if item["stage_index"] >= stage_index and item["status"] in ("prepared", "recorded", "completed"):
                item.update(status="withdrawn", included_in_statistics=False, withdrawal_reason=reason)
                self.session.record("verification_attempt_withdrawn", phase=item["phase"],
                                    capture_phase=item["capture_phase"], attempt=item["attempt"], reason=reason)
        self.report(False)

    def sync_attempt_metadata(self, item):
        capture_phase = item.get("capture_phase")
        if not capture_phase:
            return
        fields = {"logical_phase": item["phase"], "attempt": item["attempt"],
                  "attempt_status": item["status"], "included_in_statistics": item["status"] == "completed",
                  "dataset_role": "verification_only", "training_allowed": False,
                  "expected_label": item["expected"], "repeat": item["repeat"], "fixed_version": self.frozen}
        if item.get("withdrawal_reason"):
            fields["withdrawal_reason"] = item["withdrawal_reason"]
        for recording in self.session.manifest["recordings"]:
            if recording["phase"] == capture_phase:
                recording.update(fields)
        path = self.session.path / f"{capture_phase}.json"
        if path.exists():
            metadata = json.loads(path.read_text(encoding="utf-8"))
            metadata.update(fields)
            path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def fingerprint(value):
        calibration = value.get("calibration") or {}
        model = calibration.get("active_model")
        if not isinstance(model, dict) or calibration.get("calibrated") is not True:
            raise CalibrationError("验收需要已生效的标定模型；当前状态未提供可固定的模型。")
        fingerprint_v3 = model.get("schema") == "m1-localization-calibration/v3"
        if fingerprint_v3:
            digest = model.get("fingerprint_sha256")
            angles = model.get("angles_deg")
            if (model.get("mode") != "empirical_cross_spectrum"
                    or model.get("fingerprint_file") != "data/localization-steering-fingerprint.json"
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)
                    or not isinstance(angles, list) or len(angles) < 2
                    or any(isinstance(angle, bool) or not isinstance(angle, (int, float))
                           or not math.isfinite(angle) for angle in angles)
                    or len(set(angles)) != len(angles)):
                raise CalibrationError("当前 v3 指纹模型缺少有效文件哈希或方位摘要，无法冻结验收版本。")
            estimator = value.get("estimator_version")
            if not isinstance(estimator, str) or not estimator.startswith("cross-spectrum-fingerprint-"):
                raise CalibrationError("当前 v3 模型未提供指纹定位器版本，无法冻结验收版本。")
        elif not model.get("templates"):
            raise CalibrationError("验收需要已生效的标定模型；当前状态未提供可固定的模型。")
        profile = value.get("noise_profile_id", calibration.get("noise_profile_id", model.get("noise_profile_id")))
        version = value.get("processing_version", calibration.get("processing_version", model.get("processing_version")))
        if not isinstance(version, str) or not version:
            raise CalibrationError("当前服务未提供处理版本，无法固定验收版本。")
        canonical = json.dumps(model, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        policy = value.get("runtime_policy")
        if policy is not None and not isinstance(policy, dict):
            raise CalibrationError("当前服务运行策略格式无效，无法固定验收版本。")
        runtime_policy = {key: policy.get(key) for key in ("temporal_policy", "temporal_confirmation_frames",
                          "recent_observation_max_age_ms", "stale_after_ms")} if policy is not None else None
        identity = {"model_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
                    "noise_profile_id": profile, "processing_version": version, "runtime_policy": runtime_policy}
        if fingerprint_v3:
            identity["estimator_version"] = estimator
            identity["fingerprint_sha256"] = digest
        identity["fixed_sha256"] = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"),
                                                             ensure_ascii=False).encode("utf-8")).hexdigest()
        return identity, model

    def check_version(self, value):
        identity, _model = self.fingerprint(value)
        if identity != self.frozen:
            self.version_consistent = False
            if self.current_trial is not None:
                self.current_trial["status"] = "version_changed"
            self.session.record("verification_version_changed", expected=self.frozen, actual=identity)
            raise CalibrationError("模型、噪声参考、处理版本或运行策略在验收期间发生变化，已停止混合统计；已有数据保留。")

    def direction(self, label=None, azimuth=None):
        if isinstance(label, str) and label in self.labels:
            return self.labels[label]
        if isinstance(azimuth, (int, float)) and not isinstance(azimuth, bool) and math.isfinite(azimuth):
            return "left" if azimuth > 15 else "right" if azimuth < -15 else "front"
        return "none"

    def observe(self, label, value, sent, received, started, seconds, totals):
        self.check_version(value)
        before = totals["within_phase"]
        super().observe(label, value, sent, received, started, seconds, totals)
        if totals["within_phase"] == before:
            return
        trial = self.current_trial
        trial["eligible_windows"] += 1
        measurement_age = value.get("measurement_age_ms", value.get("age_ms"))
        age_basis = "measurement_age_ms" if "measurement_age_ms" in value else "age_ms"
        if measurement_age is None:
            measurement_age = value.get("window_end_age_ms", value.get("observation_age_ms"))
            age_basis = "window_end_fallback_for_direct_valid"
        measurement_fresh = (isinstance(measurement_age, (int, float)) and not isinstance(measurement_age, bool)
                             and math.isfinite(measurement_age) and 0 <= measurement_age <= 500)
        held_at_top = value.get("held") is True or value.get("holding") is True
        direct = self.direction(value.get("label"), value.get("azimuth_deg")) if (
            value.get("valid") is True and measurement_fresh and not held_at_top) else "none"
        candidate = self.direction(value.get("candidate_label"), value.get("candidate_azimuth_deg"))
        recent = value.get("recent_observation") or value.get("recent_bearing") or {}
        if not isinstance(recent, dict):
            recent = {}
        recent_age = recent.get("age_ms")
        recent_available = ((recent.get("available") is True or recent.get("valid") is True)
                            and isinstance(recent_age, (int, float)) and not isinstance(recent_age, bool)
                            and math.isfinite(recent_age) and 0 <= recent_age <= number(recent.get("max_age_ms"), 3000))
        held = self.direction(recent.get("label"), recent.get("azimuth_deg")) if recent_available else "none"
        if held_at_top:
            held = self.direction(value.get("label"), value.get("azimuth_deg"))
        for category, result in (("direct", direct), ("candidate", candidate), ("held", held)):
            trial[category][result] += 1
        if held != "none" and recent_available:
            trial.setdefault("recent_held_ages_ms", []).append(recent_age)
        latency = round((received - started) * 1000, 3)
        if direct != "none" and trial["first_reliable_ms"] is None:
            trial["first_reliable_ms"] = latency
        if direct == trial["expected"] and direct != "none" and trial["first_correct_ms"] is None:
            trial["first_correct_ms"] = latency
        self.session.record("verification_observation", phase=label, expected=trial["expected"],
                            logical_phase=trial["phase"], attempt=trial.get("attempt", 1),
                            direct=direct, candidate=candidate, held=held, measurement_age_ms=diagnostic_metadata(measurement_age),
                            measurement_age_basis=age_basis, measurement_fresh=measurement_fresh,
                            recent_held_age_ms=diagnostic_metadata(recent_age),
                            window_end_age_ms=value.get("window_end_age_ms", value.get("observation_age_ms")),
                            analysis_window_ms=value.get("analysis_window_ms"), elapsed_ms=latency)

    def trial(self, phase, expected, title, duration, repeat=None):
        self.current_trial = None
        self.check_version(self.client.get("/api/audio/localization"))
        attempt = self.phase_attempts.get(phase, 0) + 1
        self.phase_attempts[phase] = attempt
        capture_phase = phase if attempt == 1 else f"{phase}__attempt{attempt:02d}"
        item = {"phase": phase, "capture_phase": capture_phase, "attempt": attempt, "stage_index": self.stage_index,
                "expected": expected, "repeat": repeat, "duration_seconds": duration,
                "status": "prepared", "included_in_statistics": False,
                "eligible_windows": 0, "first_reliable_ms": None, "first_correct_ms": None,
                **{kind: {label: 0 for label in ("front", "left", "right", "none")} for kind in ("direct", "candidate", "held")}}
        self.trials.append(item)
        self.current_trial = item
        self.session.record("verification_label", phase=capture_phase, logical_phase=phase, attempt=attempt,
                            expected=expected, repeat=repeat,
                            dataset_role="verification_only", training_allowed=False)
        runner = self.raw if self.raw else self
        runner.phase(capture_phase, title, duration)
        item["status"] = "recorded"
        self.check_version(self.client.get("/api/audio/localization"))
        self.sync_attempt_metadata(item)
        return item

    def report(self, completed):
        for item in self.trials:
            item["included_in_statistics"] = item["status"] == "completed"
            self.sync_attempt_metadata(item)
        self.session.write_manifest()
        confirmed = [item for item in self.trials if item["status"] == "completed"]
        confusion = {kind: {truth: {prediction: 0 for prediction in ("front", "left", "right", "none")}
                            for truth in ("front", "left", "right", "silence")} for kind in ("direct", "candidate", "held")}
        for item in confirmed:
            for kind in confusion:
                for prediction, count in item[kind].items():
                    confusion[kind][item["expected"]][prediction] += count
        positive = [item for item in confirmed if item["expected"] != "silence"]
        negative = [item for item in confirmed if item["expected"] == "silence"]
        positive_windows = sum(item["eligible_windows"] for item in positive)
        negative_windows = sum(item["eligible_windows"] for item in negative)
        missing = sum(item["direct"]["none"] for item in positive)
        negative_outputs = sum(item["eligible_windows"] - item["direct"]["none"] for item in negative)
        held_windows = sum(item["eligible_windows"] - item["held"]["none"] for item in positive)
        wrong_held = sum(item["eligible_windows"] - item["held"]["none"] - item["held"][item["expected"]] for item in positive)
        held_ages = [age for item in positive + negative for age in item.get("recent_held_ages_ms", [])]
        result = {"schema": "m1-localization-verification/v1", "completed": completed,
                  "dataset_role": "verification_only", "training_allowed": False,
                  "fixed_version": self.frozen, "version_consistent": self.version_consistent,
                  "positions": list(self.positions), "repeats": self.repeats,
                  "withdrawn_attempts": sum(item["status"] == "withdrawn" for item in self.trials),
                  "unconfirmed_attempts": sum(item["status"] in ("prepared", "recorded") for item in self.trials),
                  "positive_trials_completed": sum(item["status"] == "completed" for item in positive),
                  "negative_trials_completed": sum(item["status"] == "completed" for item in negative),
                  "positive_windows": positive_windows, "negative_windows": negative_windows,
                  "no_output_rate": missing / positive_windows if positive_windows else None,
                  "silence_false_output_rate": negative_outputs / negative_windows if negative_windows else None,
                  "recent_held_coverage": held_windows / positive_windows if positive_windows else None,
                  "recent_held_wrong_direction_rate": wrong_held / held_windows if held_windows else None,
                  "recent_held_age_ms": {"count": len(held_ages), "min": min(held_ages), "max": max(held_ages),
                                         "mean": sum(held_ages) / len(held_ages)} if held_ages else None,
                  "confusion": confusion, "trials": self.trials,
                  "limitations": ["同一位置短时间、同一说话高度的粗方向验收；未验证说话人身份或距离。",
                                  "重叠分析窗相关，窗口数量不等同于独立样本数量；候选和保持结果不算直接可靠输出。"]}
        (self.session.path / "verification-summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        self.session.record("verification_summary", completed=completed, positive_windows=positive_windows,
                            negative_windows=negative_windows, no_output_rate=result["no_output_rate"],
                            silence_false_output_rate=result["silence_false_output_rate"])
        return result

    def run(self):
        self.output("独立定位验收：数据仅用于评估，不能作为标定模板或噪声参考。")
        positive_segments = len(self.positions) * self.repeats
        self.output(f"本次 {len(self.positions)} 个方向，每方向 {self.repeats} 段，每段 {self.duration:g} 秒，前后静默各 3 秒。"
                    f"采集共 {positive_segments * self.duration + 6:g} 秒，另有 {(positive_segments + 2) * 3} 秒倒计时和就位、保存时间。")
        self.output("已显式选择保存六通道原始音频，用于重放本次独立验收。" if self.record_raw
                    else "本次仅记录状态，未启用原始音频保存。")
        self.output("每个方向重复短段测试，前后各一段静默。请保持约 1 米、相同说话高度，固定机器人头部并暂停 Agent 对话。")
        self.output("每段开始前按回车确认就位，b 撤回上一阶段；录完后回车确认，r 重采本段，b 返回上一阶段，q 退出。")
        self.output("撤回用于纠正站位或采集操作失误；旧录音与日志保留，未确认或撤回的数据不计入验收汇总。")
        self.output("过程中 Ctrl+C 停止本机流程。面对机器人时，它的左侧是你的右侧。")
        if self.record_raw:
            self.output("Ctrl+C 停止后，已经启动的短录音会在本段设定时长后自行结束。")
        self.output("讲话段请循环朗读：今天我在测试机器人的麦克风，我会站在这里用自然的声音连续说话。直到显示本阶段结束再停。")
        self.frozen, model = self.fingerprint(self.client.get("/api/audio/localization"))
        if self.frozen["runtime_policy"] is None:
            self.output("提示：当前旧版服务未提供运行策略，已记录为空；本次无法核实其时序策略是否保持一致。")
            self.session.record("verification_policy_unavailable", runtime_policy=None)
        self.labels = {item["label"]: self.direction(azimuth=item.get("azimuth_deg")) for item in model["templates"]}
        frozen = {"identity": self.frozen, "active_model": model,
                  "profile_identity_note": "noise_profile_id由服务端对参考metadata和频谱内容校验派生。",
                  "dataset_role": "verification_only", "training_allowed": False}
        (self.session.path / "verification-version.json").write_text(json.dumps(frozen, ensure_ascii=False, indent=2), encoding="utf-8")
        self.session.manifest["verification"] = {"fixed_version": self.frozen, "dataset_role": "verification_only", "training_allowed": False}
        self.session.write_manifest()
        completed = False
        try:
            stages = [("silence_pre", "silence", "验收负样本：保持静默", 3, None)]
            by_label = {item[0]: item for item in POSITIONS}
            for position in self.positions:
                for repeat in range(1, self.repeats + 1):
                    title = f"验收 {by_label[position][1]}，第 {repeat}/{self.repeats} 段，准备连续朗读"
                    stages.append((f"{position}_{repeat:02d}", position, title, self.duration, repeat))
            stages.append(("silence_post", "silence", "验收负样本：再次保持静默", 3, None))
            while self.stage_index < len(stages):
                self.output(f"阶段 {self.stage_index + 1}/{len(stages)}：{stages[self.stage_index][0]}")
                try:
                    item = self.trial(*stages[self.stage_index])
                except PreviousPhase:
                    self.stage_index -= 1
                    self.withdraw_from(self.stage_index, "back_before_start")
                    self.output("已撤回上一阶段；旧文件保留，请重新确认就位。")
                    continue
                self.report(False)
                choice = self.review(last=self.stage_index == len(stages) - 1)
                if choice == "":
                    self.check_version(self.client.get("/api/audio/localization"))
                    item["status"] = "completed"
                    self.session.record("verification_attempt_confirmed", phase=item["phase"],
                                        capture_phase=item["capture_phase"], attempt=item["attempt"])
                    self.stage_index += 1
                    self.report(False)
                else:
                    if choice == "b":
                        self.stage_index -= 1
                    self.withdraw_from(self.stage_index, "back_after_recording" if choice == "b" else "retry_current")
                    self.output("已撤回；旧文件保留，接下来会重新询问是否开始采样。")
            completed = True
        finally:
            summary = self.report(completed)
        self.session.current_label = None
        self.output(f"验收数据已保存：{self.session.path / 'verification-summary.json'}")
        self.output(f"已完成讲话短段 {summary['positive_trials_completed']} 段、静默短段 {summary['negative_trials_completed']} 段。")


class HttpClient:
    def __init__(self, url, timeout=3):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method, path, payload=None):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.url + path, data=body, method=method,
                                         headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                value = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                detail = json.loads(error.read().decode("utf-8")).get("error", {})
                message = detail.get("message") or detail.get("code") or str(error.code)
            except (ValueError, AttributeError, UnicodeError):
                message = str(error.code)
            raise CalibrationError(f"请求失败（HTTP {error.code}）：{message}") from error
        except (OSError, ValueError, UnicodeError) as error:
            raise CalibrationError(f"无法读取定位服务：{error}") from error
        if not isinstance(value, dict):
            raise CalibrationError("定位服务返回的内容格式无效。")
        return value

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, payload=None):
        return self.request("POST", path, payload or {})

    def download(self, path, destination, max_bytes):
        request = urllib.request.Request(self.url + path, headers={"Accept": "audio/wav"})
        size = 0
        try:
            with self.opener.open(request, timeout=self.timeout) as response, Path(destination).open("xb") as handle:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise CalibrationError("下载的音频超过预期大小，已停止下载。")
                    handle.write(chunk)
        except urllib.error.HTTPError as error:
            raise CalibrationError(f"下载录音失败（HTTP {error.code}），服务端录制编号已保存在日志。") from error
        except OSError as error:
            raise CalibrationError(f"下载录音失败：{error}") from error
        return size


class SshTunnel:
    def __init__(self, host, user, known_hosts=None, remote_port=8095):
        self.host, self.user, self.known_hosts = host, user, known_hosts
        if not isinstance(remote_port, int) or isinstance(remote_port, bool) or not 1 <= remote_port <= 65535:
            raise CalibrationError("转发端口无效。")
        self.remote_port = remote_port
        self.process = None
        self.error_log = None
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        command = ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                   "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
                   "-o", "StrictHostKeyChecking=yes"]
        if self.known_hosts:
            command += ["-o", f"UserKnownHostsFile={Path(self.known_hosts).resolve().as_posix()}"]
        command += ["-L", f"127.0.0.1:{self.port}:127.0.0.1:{self.remote_port}", f"{self.user}@{self.host}"]
        self.error_log = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=self.error_log,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as error:
            self.close()
            raise CalibrationError(f"无法启动 SSH：{error}") from error
        return self

    def check(self):
        if self.process and self.process.poll() is not None:
            self.error_log.seek(0)
            detail = self.error_log.read().decode("utf-8", errors="replace").strip()
            raise CalibrationError(f"SSH 转发已退出：{detail or '请检查连接与公钥认证。'}")

    def close(self):
        try:
            if self.process and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=3)
        finally:
            if self.error_log:
                self.error_log.close()
                self.error_log = None

    def __exit__(self, *_args):
        self.close()


def wait_ready(client, tunnel=None, timeout=15, sleep=time.sleep, clock=time.monotonic):
    deadline = clock() + timeout
    last_error = "三麦采集尚未就绪。"
    while clock() < deadline:
        if tunnel:
            tunnel.check()
        try:
            health = client.get("/api/health")
        except CalibrationError as error:
            last_error = str(error)
        else:
            if health.get("service") != "sound_localization":
                raise CalibrationError("该地址不是三麦声源定位服务，请检查转发端口或 --url。")
            if health.get("online") is True and health.get("status") == "ok":
                return
            last_error = "三麦采集尚未就绪：" + str(health.get("last_error") or health.get("status"))
        sleep(0.3)
    raise CalibrationError(f"等待定位服务超时。{last_error}")


def calibration_state(value):
    state = value.get("calibration", value)
    if not isinstance(state, dict):
        raise CalibrationError("标定状态格式无效。")
    return state


def number(value, default=0):
    try:
        converted = float(value)
        return converted if math.isfinite(converted) else default
    except (TypeError, ValueError):
        return default


class CalibrationWizard:
    def __init__(self, client, duration=8, prompt=input, output=print,
                 sleep=time.sleep, clock=time.monotonic, check_connection=None, session=None, positions=None):
        self.client, self.duration = client, duration
        self.prompt, self.output, self.sleep, self.clock = prompt, output, sleep, clock
        self.check_connection = check_connection or (lambda: None)
        self.session = session
        labels = tuple(positions) if positions is not None else tuple(item[0] for item in POSITIONS)
        by_label = {item[0]: item for item in POSITIONS}
        if not labels or len(set(labels)) != len(labels) or any(label not in by_label for label in labels):
            raise CalibrationError("标定方向需为不重复的 front、left、right。")
        self.positions = tuple(by_label[label] for label in labels)
        self.partial_positions = set(labels) != set(by_label)

    def record(self, event, **fields):
        if self.session:
            self.session.record(event, **fields)

    def ask(self, message, allowed=("", "q")):
        while True:
            self.record("prompt", message=message)
            answer = self.prompt(message).strip().lower()
            self.record("choice", choice=answer if answer in allowed or answer == "q" else "invalid")
            if answer == "q":
                raise UserQuit()
            if answer in allowed:
                return answer
            self.output("请输入提示中的选项，或输入 q 退出。")

    def status(self):
        self.check_connection()
        return calibration_state(self.client.get(CALIBRATION))

    def progress(self, state):
        self.record("progress", service=service_summary(state))
        item = state if state.get("collecting") else state.get("last_capture") or state
        percent = max(0, min(100, number(item.get("progress")) * 100))
        accepted = int(number(item.get("accepted_frames")))
        rejected = int(number(item.get("rejected_frames")))
        counts = item.get("rejection_counts") or {}
        details = "、".join(f"{REJECTIONS.get(key, key)} {count}"
                           for key, count in counts.items() if count) if isinstance(counts, dict) else ""
        self.output(f"进度 {percent:.0f}%｜有效 {accepted} 帧｜拒绝 {rejected} 帧"
                    f"｜拒绝原因：{details or '无'}")

    def wait_collection(self, state):
        timeout = max(1, number(state.get("remaining_seconds"), self.duration)) + 15
        deadline = self.clock() + timeout
        while state.get("collecting"):
            self.progress(state)
            if self.clock() >= deadline:
                raise CalibrationError("采样迟迟未结束。已保留服务端草稿，请稍后重新运行。")
            self.sleep(0.5)
            state = self.status()
        self.progress(state)
        return state

    def resolve_busy(self, state):
        while state.get("collecting"):
            self.output(f"已有方向正在采样：{state.get('label', '未知')}，不会覆盖。")
            self.ask("按回车等待它结束，或输入 q 退出：")
            state = self.wait_collection(state)
        return state

    @staticmethod
    def find_template(state, angle):
        return next((item for item in state.get("draft_templates", [])
                     if isinstance(item, dict) and abs(number(item.get("azimuth_deg"), 999) - angle) < 0.5), None)

    def show_templates(self, state):
        self.output("当前草稿模板：")
        for item in state.get("draft_templates", []):
            self.output(f"  {item.get('label', '未知')}：{item.get('azimuth_deg')}°，"
                        f"有效 {item.get('accepted_frames', '未知')} 帧，"
                        f"三组时差 {item.get('delays_samples', '未知')}")

    def sample_position(self, label, title, angle):
        if self.session:
            self.session.current_label = label
        self.record("position", title=title, azimuth_deg=angle)
        while True:
            state = self.resolve_busy(self.status())
            existing = self.find_template(state, angle)
            if existing:
                answer = self.ask(f"{title} {angle:+d}° 已有草稿。回车保留并跳过采样，r 重新采样，q 退出：",
                                  ("", "r", "q"))
                if answer == "":
                    return
                capture_label = existing.get("label") or label
            else:
                capture_label = label
            self.ask(f"请站在{title}（{angle:+d}°），保持与标定时相同的说话高度。就位后按回车，q 退出：")
            for seconds in (3, 2, 1):
                self.output(f"{seconds} 秒后开始，请保持位置。")
                self.sleep(1)
            try:
                state = calibration_state(self.client.post(CALIBRATION + "/start", {
                    "label": capture_label, "azimuth_deg": angle, "duration_seconds": self.duration,
                }))
                self.output(f"现在开始连续讲话，持续约 {self.duration:g} 秒，保持位置。")
                state = self.wait_collection(state)
            except CalibrationError as error:
                self.record("sample_error", error=str(error))
                self.output(str(error))
                self.ask("按回车重新检查并重试，或输入 q 退出：")
                continue
            result = state.get("last_capture") or {}
            self.record("sample_result", service=service_summary(state))
            if (result.get("status") == "completed" and result.get("label") == capture_label
                    and self.find_template(state, angle)):
                self.output(f"{title}采样合格，草稿已保存。")
                return
            self.output("本次采样不合格：" + str(result.get("reason") or state.get("last_error") or "未生成有效模板"))
            self.ask("可保持位置再说一次。按回车重试，或输入 q 退出：")

    def run(self):
        self.output("三麦声源标定：依次采集" + "、".join(item[1] for item in self.positions) + "。")
        if self.partial_positions:
            self.output("本次仅采集指定方向；其他方向已有草稿会保留。")
        self.output("左侧指机器人的左侧；面对机器人时，是你的右侧。请距机器人约 1 米，保持同一说话高度，头部固定。")
        self.output("标定期间请暂停 Agent 对话，或连续朗读以避免它回复打断；请保持环境安静、扬声器停止播放。输入 q 可退出。")
        state = self.resolve_busy(self.status())
        if state.get("draft_templates"):
            self.show_templates(state)
            self.output("现有草稿会保留；每个方向可选择跳过或重新采样。")
        while True:
            for label, title, angle in self.positions:
                self.sample_position(label, title, angle)
            if self.session:
                self.session.current_label = None
            state = self.resolve_busy(self.status())
            self.show_templates(state)
            if state.get("can_commit") is not True:
                self.output("草稿暂不满足应用条件：" + str(state.get("last_error") or "三个方向需有效且能够区分。"))
                if self.partial_positions:
                    missing = [item for item in POSITIONS if not self.find_template(state, item[2])]
                    if missing:
                        self.output("还缺少方向草稿：" + "、".join(item[1] for item in missing) + "。")
                        self.output("下次可补采：--positions " + " ".join(item[0] for item in missing))
                    else:
                        self.output("三个方向草稿均存在，但服务端尚未允许应用；请检查质量和方向可区分性后选择重采方向。")
                    self.output("当前草稿已保留，本次结束，尚未应用标定。")
                    self.record("draft_saved", missing_positions=[item[0] for item in missing], service=service_summary(state))
                    return "draft_saved"
                self.ask("输入 r 返回各位置选择重采，或输入 q 退出：", ("r", "q"))
                continue
            self.ask("请检查以上模板。按回车应用这组三方向标定，或输入 q 保留草稿并退出：")
            result = calibration_state(self.client.post(CALIBRATION + "/commit"))
            if result.get("calibrated") is not True:
                raise CalibrationError("提交请求已返回，但未确认标定生效，请检查服务状态。")
            self.output("标定已成功应用。结果仅表示前方标定高度附近的粗方向，质量分不是正确概率。")
            return


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="交互式标定机器人三麦声源定位。")
    parser.add_argument("--host", default="192.168.137.169", help="机器人地址，默认 192.168.137.169")
    parser.add_argument("--user", default="root", help="SSH 用户名，默认 root")
    default_hosts = Path(__file__).resolve().parents[2] / ".tools" / "robot_known_hosts"
    parser.add_argument("--known-hosts", default=str(default_hosts) if default_hosts.is_file() else None,
                        help="SSH 已知主机文件；优先使用本工程 .tools/robot_known_hosts")
    parser.add_argument("--url", help="复用机器人 8095 的转发地址，例如 http://127.0.0.1:18095；不适用 8091/8080，不新建 SSH")
    parser.add_argument("--duration", type=float, default=8, help="每个方向采样秒数，默认 8，范围 1 到 20")
    parser.add_argument("--diagnostic", action="store_true", help="只读诊断：静默 5 秒、正前/左前讲话，仅记录状态")
    parser.add_argument("--verify", action="store_true", help="独立定位验收：指定位置各重复 2 段，含前后静默负样本")
    parser.add_argument("--repeats", type=int, choices=(2, 3), help="验收每位置重复段数，默认 2")
    parser.add_argument("--record-raw", action="store_true", help="与 --diagnostic 或 --verify 合用，显式保存六通道 WAV")
    parser.add_argument("--positions", nargs="+", choices=[item[0] for item in POSITIONS],
                        help="仅补采指定标定方向，例如 --positions right；默认 front left right")
    args = parser.parse_args(argv)
    if not math.isfinite(args.duration) or not 1 <= args.duration <= 20:
        parser.error("采样时长需在 1 到 20 秒。")
    if args.verify and args.diagnostic:
        parser.error("--verify 与 --diagnostic 请选择一种模式。")
    if args.repeats is not None and not args.verify:
        parser.error("--repeats 仅用于 --verify。")
    args.repeats = args.repeats or 2
    if args.record_raw and (not (args.diagnostic or args.verify) or args.duration > 12):
        parser.error("--record-raw 需与 --diagnostic 或 --verify 合用，每段讲话时长需在 1 到 12 秒。")
    if args.positions is not None and (args.diagnostic or len(set(args.positions)) != len(args.positions)):
        parser.error("--positions 仅用于普通标定，方向不能重复。")
    args.positions = args.positions or [item[0] for item in POSITIONS]
    if args.url and (urlparse(args.url).scheme not in ("http", "https") or not urlparse(args.url).netloc):
        parser.error("--url 需为完整的 HTTP 或 HTTPS 地址。")
    if not args.url and args.known_hosts and not Path(args.known_hosts).is_file():
        parser.error("指定的已知主机文件不存在。")
    return args


def main(argv=None):
    args = parse_args(argv)
    session = None
    status, exit_code, failure = "failed", 1, None
    try:
        session = SessionLog({"host": args.host if not args.url else None, "user": args.user if not args.url else None,
                              "connection": "url" if args.url else "ssh", "duration_seconds": args.duration,
                              "diagnostic": args.diagnostic, "record_raw": args.record_raw,
                              "positions": args.positions if not args.diagnostic else None,
                              "verify": args.verify, "repeats": args.repeats if args.verify else None})
        print(f"本机会话日志：{session.path}", flush=True)

        def output(text):
            session.record("message", message=text)
            print(text, flush=True)

        with contextlib.ExitStack() as stack:
            tunnel = None
            url = args.url
            if not url:
                print(f"正在建立到 {args.user}@{args.host} 的本地转发……", flush=True)
                tunnel = stack.enter_context(SshTunnel(args.host, args.user, args.known_hosts))
                url = tunnel.url
            client = RecordingClient(HttpClient(url), session)
            wait_ready(client, tunnel)
            print("三麦定位服务已就绪。", flush=True)
            if args.verify:
                outcome = VerificationWizard(client, session, args.duration, positions=args.positions,
                    repeats=args.repeats, record_raw=args.record_raw, output=output,
                    check_connection=tunnel.check if tunnel else None).run()
            elif args.diagnostic:
                wizard = RawDiagnosticWizard if args.record_raw else DiagnosticWizard
                outcome = wizard(client, session, args.duration, output=output,
                                 check_connection=tunnel.check if tunnel else None).run()
            else:
                outcome = CalibrationWizard(client, args.duration, output=output, session=session, positions=args.positions,
                                            check_connection=tunnel.check if tunnel else None).run()
        status, exit_code = "draft_saved" if outcome == "draft_saved" else "completed", 0
    except (UserQuit, EOFError):
        status, exit_code = "cancelled", 0
        print("已退出。服务端现有草稿和已生效标定保持原样；进行中的采样会自行结束。", flush=True)
    except KeyboardInterrupt:
        status, exit_code = "interrupted", 130
        print("\n已中断。服务端现有草稿和已生效标定保持原样；进行中的采样会自行结束。", flush=True)
    except (CalibrationError, OSError) as error:
        failure = str(error)
        print(f"标定未完成：{error}\n服务端草稿与已生效标定已保留。", file=sys.stderr, flush=True)
    finally:
        if session:
            try:
                session.finish(status, exit_code, failure)
            except OSError as error:
                print(f"会话日志未能完整写入：{error}", file=sys.stderr, flush=True)
    return exit_code


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
