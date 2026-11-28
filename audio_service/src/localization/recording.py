"""Explicit, bounded raw-array diagnostics using the existing capture reader."""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import queue
import re
import threading
import time
import uuid
import wave
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger("audio_service.localization.recording")
FORMAT = {"sample_rate": 16000, "channels": 6, "sample_format": "s16le",
          "sample_width_bytes": 2, "channel_indices": [0, 1, 2, 3, 4, 5]}
ID = re.compile(r"^[0-9a-f]{32}$")


class RecordingError(ValueError):
    def __init__(self, code, message, status_code=409):
        super().__init__(message)
        self.code, self.status_code = code, status_code


def utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class RawRecorder:
    """The capture callback only queues immutable PCM; the writer owns disk IO."""
    def __init__(self, root, *, clock=time.monotonic, wall_clock=time.time,
                 queue_capacity=32, inactivity_timeout=1.5):
        self.root = Path(root) / "data" / "localization-recordings"
        self.clock, self.wall_clock = clock, wall_clock
        self.queue_capacity = max(1, min(64, int(queue_capacity)))
        self.inactivity_timeout = max(0.1, float(inactivity_timeout))
        self.lock = threading.RLock()
        self.jobs = OrderedDict()
        self.active = None
        self._load_existing()

    def is_active(self):
        """Return whether a raw capture owns the input stream processing budget."""
        with self.lock:
            return self.active is not None

    def _path(self, identifier, suffix):
        if not isinstance(identifier, str) or not ID.fullmatch(identifier):
            raise RecordingError("recording_not_found", "录音不存在", 404)
        return self.root / (identifier + suffix)

    def _public(self, job):
        result = {key: copy.deepcopy(value) for key, value in job.items() if not key.startswith("_")}
        result["progress"] = min(1.0, result["recorded_frames"] / result["target_frames"])
        result["remaining_seconds"] = max(0, (result["target_frames"] - result["recorded_frames"]) / 16000)
        return result

    def _metadata(self, job, *, status=None):
        with self.lock:
            payload = self._public(job)
        if status is not None:
            payload["status"] = status
        path = self._path(job["id"], ".json")
        temporary = self._path(job["id"], ".json.part")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(path)

    def _delete(self, identifier):
        for suffix in (".wav", ".json", ".wav.part", ".json.part"):
            self._path(identifier, suffix).unlink(missing_ok=True)
        self.jobs.pop(identifier, None)

    def _prune(self, keep=6):
        def total():
            return sum(path.stat().st_size for path in self.root.glob("*")
                       if ID.fullmatch(path.name.split(".", 1)[0]) and path.is_file()) if self.root.exists() else 0
        while self.jobs and (len(self.jobs) > keep or total() > 14000000):
            self._delete(next(iter(self.jobs)))

    def _load_existing(self):
        if not self.root.exists():
            return
        self.root.chmod(0o700)
        for path in sorted(self.root.glob("*.json"), key=lambda item: item.stat().st_mtime):
            if not ID.fullmatch(path.stem):
                continue
            try:
                if path.stat().st_size > 65536:
                    raise ValueError("oversized recording metadata")
                value = json.loads(path.read_text(encoding="utf-8"))
                if (value.get("id") != path.stem or value.get("format") != FORMAT
                        or not isinstance(value.get("target_frames"), int)
                        or not 1 <= value["target_frames"] <= 192000):
                    raise ValueError("invalid recording metadata")
                if value.get("status") not in ("completed", "failed"):
                    value.update(status="failed", error={"code": "service_restarted", "message": "服务重启，中止未完成录音"})
                if value["status"] != "completed":
                    self._path(path.stem, ".wav").unlink(missing_ok=True)
                self.jobs[path.stem] = value
            except (OSError, ValueError, TypeError, AttributeError):
                self._delete(path.stem)
        for path in self.root.glob("*"):
            identifier = path.name.split(".", 1)[0]
            if ID.fullmatch(identifier) and (identifier not in self.jobs or path.name.endswith(".part")):
                path.unlink(missing_ok=True)
            elif ID.fullmatch(identifier) and path.is_file():
                path.chmod(0o600)
        self._prune()

    def start(self, label, duration_seconds):
        if not isinstance(label, str) or not label.strip() or len(label) > 80:
            raise RecordingError("invalid_label", "录音标签不能为空且最多80字符", 422)
        if (isinstance(duration_seconds, bool) or not isinstance(duration_seconds, (int, float))
                or not math.isfinite(duration_seconds) or not 1 / 16000 <= duration_seconds <= 12):
            raise RecordingError("invalid_duration", "录音时长需大于等于一个采样帧且最多12秒", 422)
        with self.lock:
            if self.active is not None:
                raise RecordingError("recording_busy", "已有录音正在采集或写入")
            try:
                self._prune(keep=5)
            except OSError as error:
                raise RecordingError("recording_storage_unavailable", str(error), 503) from error
            now, wall = self.clock(), self.wall_clock()
            target = int(round(float(duration_seconds) * 16000))
            identifier = uuid.uuid4().hex
            job = {"id": identifier, "label": label.strip(), "status": "recording", "error": None,
                   "recorded_frames": 0, "target_frames": target, "duration_seconds": target / 16000,
                   "format": copy.deepcopy(FORMAT),
                   "metadata": {"requested_at_utc": utc(wall), "requested_mono": now,
                                "first_frame_at_utc": None, "last_frame_at_utc": None,
                                "first_captured_mono": None, "last_captured_mono": None,
                                "first_sequence": None, "last_sequence": None, "timestamp_kind": None,
                                "sequence_gaps": 0, "input_discontinuities": 0, "queue_overruns": 0,
                                "prefix_chunks_skipped": 0, "channel_order": [0, 1, 2, 3, 4, 5],
                                "timestamp_accuracy": "ALSA read completion minus available frames estimate"},
                   "_queue": queue.Queue(self.queue_capacity), "_failure": None,
                   "_requested": now, "_last_feed": now, "_wall": wall, "_sequence": None}
            self.jobs[identifier], self.active = job, job
            thread = threading.Thread(target=self._write, args=(job,), name="localization-raw-writer", daemon=True)
            job["_thread"] = thread
            response = self._public(job)
            thread.start()
            return response

    def _fail(self, job, code, message):
        job["_failure"] = {"code": code, "message": message}
        job.update(status="failed", error=job["_failure"])

    def feed(self, pcm, metadata):
        if self.active is None:
            return
        with self.lock:
            job = self.active
            if job is None or job["status"] != "recording":
                return
            captured = metadata.get("captured_mono")
            if (not isinstance(pcm, bytes) or not pcm or len(pcm) % 12
                    or not isinstance(captured, (int, float)) or not math.isfinite(captured)):
                self._fail(job, "invalid_capture_frame", "原始六通道帧或时间戳无效")
                return
            frames = len(pcm) // 12
            frame_start = captured - frames / 16000
            if frame_start < job["_requested"]:
                job["metadata"]["prefix_chunks_skipped"] += 1
                return
            sequence = metadata.get("sequence")
            if not isinstance(sequence, int) or isinstance(sequence, bool):
                self._fail(job, "invalid_capture_sequence", "输入缺少连续序号")
                return
            if job["recorded_frames"]:
                if sequence != job["_sequence"] + 1:
                    job["metadata"]["sequence_gaps"] += max(1, sequence - job["_sequence"] - 1)
                    self._fail(job, "capture_sequence_gap", "原始音频序号不连续，录音已终止")
                    return
                if metadata.get("discontinuity"):
                    job["metadata"]["input_discontinuities"] += 1
                    self._fail(job, "capture_discontinuity", "输入流发生中断，录音已终止")
                    return
                previous_end = job["metadata"]["last_captured_mono"]
                # Small reader scheduling/available-frame estimates fluctuate;
                # a missing complete 64 ms block must never be silently spliced.
                if abs(frame_start - previous_end) > 0.05:
                    self._fail(job, "capture_timing_gap", "原始音频采集时序不连续")
                    return
            count = min(frames, job["target_frames"] - job["recorded_frames"])
            try:
                job["_queue"].put_nowait(pcm if count == frames else pcm[:count * 12])
            except queue.Full:
                job["metadata"]["queue_overruns"] += 1
                self._fail(job, "recording_queue_full", "录音写入队列已满，未丢帧拼接")
                return
            end = frame_start + count / 16000
            info = job["metadata"]
            if not job["recorded_frames"]:
                info.update(first_captured_mono=frame_start,
                            first_frame_at_utc=utc(job["_wall"] + frame_start - job["_requested"]),
                            first_sequence=sequence, timestamp_kind=str(metadata.get("timestamp_kind", "unspecified"))[:160])
            info.update(last_captured_mono=end, last_frame_at_utc=utc(job["_wall"] + end - job["_requested"]),
                        last_sequence=sequence)
            job["_sequence"], job["_last_feed"] = sequence, self.clock()
            job["recorded_frames"] += count
            if job["recorded_frames"] == job["target_frames"]:
                job["status"] = "writing"

    def _write(self, job):
        identifier = job["id"]
        temporary = self._path(identifier, ".wav.part")
        output = self._path(identifier, ".wav")
        written = 0
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.root.chmod(0o700)
            self._metadata(job)
            with wave.open(str(temporary), "wb") as wav:
                temporary.chmod(0o600)
                wav.setnchannels(6)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                while written < job["target_frames"]:
                    with self.lock:
                        failure = job["_failure"]
                        inactive = (job["status"] == "recording" and job["_queue"].empty()
                                    and self.clock() - job["_last_feed"] > self.inactivity_timeout)
                        expired = (job["status"] == "recording"
                                   and self.clock() - job["_requested"] > job["duration_seconds"] + 2)
                    if failure:
                        raise RecordingError(failure["code"], failure["message"])
                    if inactive or expired:
                        raise RecordingError("capture_timeout", "原始输入断流或录音未在期限内采满")
                    try:
                        pcm = job["_queue"].get(timeout=0.1)
                    except queue.Empty:
                        continue
                    wav.writeframesraw(pcm)
                    written += len(pcm) // 12
            with self.lock:
                if job["_failure"]:
                    raise RecordingError(job["_failure"]["code"], job["_failure"]["message"])
                if written != job["target_frames"] or job["recorded_frames"] != written:
                    raise RecordingError("recording_size_mismatch", "录音帧数不匹配")
                job["written_frames"] = written
                job["metadata"]["finished_at_utc"] = utc(self.wall_clock())
            temporary.replace(output)
            self._metadata(job, status="completed")
            with self.lock:
                if job["_failure"]:
                    raise RecordingError(job["_failure"]["code"], job["_failure"]["message"])
                job["status"] = "completed"
        except Exception as error:
            with self.lock:
                self._fail(job, getattr(error, "code", "recording_write_failed"), str(error))
                job["metadata"]["finished_at_utc"] = utc(self.wall_clock())
            for path in (temporary, output):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                self._metadata(job)
            except (OSError, ValueError, TypeError):
                LOG.warning("Cannot save raw recording metadata", exc_info=True)
        finally:
            with self.lock:
                if self.active is job:
                    self.active = None

    def get(self, identifier):
        self._path(identifier, ".json")
        with self.lock:
            job = self.jobs.get(identifier)
            if job is None:
                raise RecordingError("recording_not_found", "录音不存在", 404)
            return self._public(job)

    def audio_path(self, identifier):
        result = self.get(identifier)
        if result["status"] != "completed":
            raise RecordingError("recording_not_ready", "录音尚未成功完成")
        path = self._path(identifier, ".wav")
        if not path.is_file():
            raise RecordingError("recording_not_found", "录音文件不存在", 404)
        return path

    def stop(self):
        with self.lock:
            job = self.active
            if job is not None:
                self._fail(job, "service_stopped", "服务停止，中止录音")
        if job is not None:
            job["_thread"].join(timeout=3)
