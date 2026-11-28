import copy
import json
import math
import re
import time
from collections import deque

from processors.base import BaseProcessor, ProcessorError


BOX_TYPES = (("body_boxes", 0, "person", "body"),)
IGNORED_BOX_TYPES = ("head_boxes", "face_boxes", "hand_boxes")
DEBUG_SOURCE_MAX_BYTES = 128 * 1024
_DEBUG_FIELDS = ("body_boxes", "head_boxes", "face_boxes", "hand_boxes", "keypoints")
_OMIT = object()


def sanitize_source_metadata(raw):
    """Bounded numeric original coordinates, solely for diagnostic calibration.

    No normalized/clamped boxes replace the original values. Image, PCM and
    arbitrary string payloads are not retained, including inside keypoints.
    """
    if isinstance(raw, str) and len(raw) > 2*1024*1024:
        raise ValueError("source message exceeds diagnostic input limit")
    payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if not isinstance(payload, dict):
        raise ValueError("source metadata must be an object")
    state = {"nodes": 0, "truncated": False}

    def clean(value, depth=0, key=""):
        state["nodes"] += 1
        if state["nodes"] > 8192 or depth > 7:
            state["truncated"] = True
            return _OMIT
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value if math.isfinite(value) and abs(value) < 1e20 else _OMIT
        if isinstance(value, str):
            if key in ("name", "label", "type") and re.fullmatch(r"[\w .:-]{1,64}", value):
                return value
            return _OMIT
        if isinstance(value, (list, tuple)):
            output = []
            if len(value) > 128:
                state["truncated"] = True
            for item in value[:128]:
                result = clean(item, depth+1)
                if result is not _OMIT:
                    output.append(result)
                if state["nodes"] > 8192:
                    break
            return output
        if isinstance(value, dict):
            output = {}
            for index, (name, item) in enumerate(value.items()):
                if index >= 48:
                    state["truncated"] = True
                    break
                if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", name)
                        or any(word in name.lower() for word in ("image", "jpeg", "png", "nv12", "pcm", "base64", "buffer", "payload"))
                        or name.lower() in ("data", "samples", "audio", "pixels")):
                    continue
                result = clean(item, depth+1, name)
                if result is not _OMIT:
                    output[name] = result
                if state["nodes"] > 8192:
                    break
            return output
        return _OMIT

    result, truncated = {}, []
    for key in ("frame_seq", "model_input_width", "model_input_height", "body_count", "head_count",
                "face_count", "hand_count", "keypoints_count"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and abs(value) < 1e20:
            result[key] = value
    remaining = DEBUG_SOURCE_MAX_BYTES-4096-len(json.dumps(result, separators=(",", ":")).encode())
    for key in _DEBUG_FIELDS:
        values = payload.get(key)
        if not isinstance(values, list):
            continue
        output = []
        if len(values) > 128:
            truncated.append(key)
        for value in values[:128]:
            before = state["truncated"]
            item = clean(value)
            if item is _OMIT:
                continue
            size = len(json.dumps(item, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode())+1
            if size > remaining:
                truncated.append(key)
                break
            output.append(item)
            remaining -= size
            if state["truncated"] and not before:
                truncated.append(key)
            if state["nodes"] > 8192:
                truncated.append(key)
                break
        result[key] = output
    return {"payload": result, "truncated": bool(truncated) or state["truncated"],
            "truncated_fields": sorted(set(truncated)),
            "payload_bytes": len(json.dumps(result, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode())}


def _finite_number(value, name):
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} is not numeric") from error
    if not math.isfinite(number):
        raise ValueError(f"{name} is not finite")
    return number


def parse_multitask_result(raw, confidence_threshold=0.5, received_at=None,
                           received_monotonic=None, model=None):
    try:
        payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise ValueError(f"invalid multitask JSON: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError("multitask result must be an object")

    width = int(payload.get("model_input_width", 0))
    height = int(payload.get("model_input_height", 0))
    if width <= 0 or height <= 0:
        raise ValueError("model input dimensions must be positive")
    frame_sequence = int(payload.get("frame_seq", 0))
    received_at = time.time() if received_at is None else float(received_at)
    received_monotonic = time.monotonic() if received_monotonic is None else float(received_monotonic)
    threshold = max(0.0, min(1.0, float(confidence_threshold)))
    detections = []
    rejected = 0

    for field, class_id, label, source_label in BOX_TYPES:
        boxes = payload.get(field, [])
        if not isinstance(boxes, list):
            rejected += 1
            continue
        for index, box in enumerate(boxes):
            if not isinstance(box, dict):
                rejected += 1
                continue
            try:
                confidence = _finite_number(box.get("confidence"), "confidence")
                x1 = _finite_number(box.get("x_offset"), "x_offset")
                y1 = _finite_number(box.get("y_offset"), "y_offset")
                box_width = _finite_number(box.get("width"), "width")
                box_height = _finite_number(box.get("height"), "height")
            except ValueError:
                rejected += 1
                continue
            if confidence < threshold or box_width <= 0 or box_height <= 0:
                continue
            x1 = max(0.0, min(float(width), x1))
            y1 = max(0.0, min(float(height), y1))
            x2 = max(0.0, min(float(width), x1 + box_width))
            y2 = max(0.0, min(float(height), y1 + box_height))
            if x2 <= x1 or y2 <= y1:
                rejected += 1
                continue
            bbox = {
                "x1": round(x1, 3), "y1": round(y1, 3),
                "x2": round(x2, 3), "y2": round(y2, 3),
                "width": round(x2 - x1, 3), "height": round(y2 - y1, 3),
            }
            normalized = {
                "x1": round(x1 / width, 6), "y1": round(y1 / height, 6),
                "x2": round(x2 / width, 6), "y2": round(y2 / height, 6),
            }
            detections.append({
                "id": f"{frame_sequence}:{source_label}:{index}",
                "class_id": class_id,
                "label": label,
                "source_label": source_label,
                "confidence": round(max(0.0, min(1.0, confidence)), 6),
                "bbox": bbox,
                "bbox_normalized": normalized,
            })

    return {
        "type": "detection_frame",
        "processor": "object_detection",
        "source": "vendor_multitask",
        "model": model,
        "source_frame_sequence": frame_sequence,
        "source_timestamp": None,
        "source_capture_mono": None,
        "source_timestamp_kind": "receipt_only_capture_time_unavailable",
        "source_time_uncertainty_ms": None,
        "received_at": round(received_at, 6),
        "received_monotonic": received_monotonic,
        "source_width": width,
        "source_height": height,
        "confidence_threshold": threshold,
        "detections": detections,
        "detection_count": len(detections),
        "metadata": {
            "body_count": int(payload.get("body_count", 0) or 0),
            "ignored_source_boxes": sum(
                len(payload.get(field, []))
                for field in IGNORED_BOX_TYPES
                if isinstance(payload.get(field, []), list)
            ),
            "rejected_boxes": rejected,
        },
    }


class ObjectDetectionProcessor(BaseProcessor):
    def __init__(self, config, result_bus, ros_runtime, on_frame=None):
        super().__init__("object_detection", config)
        self.result_bus = result_bus
        self.ros_runtime = ros_runtime
        self.enabled = bool(config.get("enabled", True))
        self.auto_start = bool(config.get("auto_start", False))
        self.manage_source_enable = bool(config.get("manage_source_enable", True))
        self.threshold = float(config.get("confidence_threshold", 0.5))
        self.source_stale_after = float(config.get("source_stale_after_seconds", 1.0))
        self.warmup_seconds = float(config.get("warmup_seconds", 3.0))
        self.probe_seconds = float(config.get("probe_existing_stream_seconds", 0.75))
        self.model = config.get("model")
        self.on_frame = on_frame
        self.owns_source_enable = False
        self.last_raw_at = None
        self.last_raw_monotonic = None
        self.last_result_at = None
        self.last_result_monotonic = None
        self.input_messages = 0
        self.output_frames = 0
        self.parse_errors = 0
        self.input_times = deque(maxlen=300)
        self.output_times = deque(maxlen=300)
        self._debug_source = None
        self._debug_source_error = "no_source_metadata"

    def source_debug_snapshot(self, now_monotonic=None):
        now = time.monotonic() if now_monotonic is None else now_monotonic
        with self.lock:
            cached = copy.deepcopy(self._debug_source)
            error = self._debug_source_error
        stamp = None if cached is None else cached.get("received_monotonic")
        age = max(0., now-stamp) if isinstance(stamp, (int, float)) and math.isfinite(stamp) and math.isfinite(now) and stamp <= now+.001 else None
        stale = age is None or age > self.source_stale_after
        return {"available": cached is not None and not stale, "stale": stale,
                "age_seconds": age, "age_ms": None if age is None else age*1000,
                "diagnostic_only": True, "geometry_validated": False,
                "source_timestamp_kind": "receipt_only_capture_time_unavailable", "source_capture_mono": None,
                "max_bytes": DEBUG_SOURCE_MAX_BYTES, "reason": error or ("stale" if stale else None),
                **({} if cached is None else cached)}

    def start(self):
        if not self.enabled:
            raise ProcessorError("object_detection is disabled by configuration")
        with self.lock:
            if self.state in ("starting", "running", "degraded"):
                return self.status()
            self._set_state("starting")

        try:
            if self.manage_source_enable and not self._source_recent():
                deadline = time.monotonic() + max(0.0, self.probe_seconds)
                while time.monotonic() < deadline and not self._source_recent():
                    time.sleep(0.05)
                if not self._source_recent():
                    self.ros_runtime.set_detection_enabled(True)
                    self.owns_source_enable = True
            self._set_state("running")
            return self.status()
        except Exception as error:
            self._set_state("failed", {
                "code": "start_failed", "message": str(error),
            })
            raise

    def stop(self):
        with self.lock:
            if self.state == "stopped":
                return self.status()
            try:
                if self.owns_source_enable:
                    self.ros_runtime.set_detection_enabled(False)
                    self.owns_source_enable = False
                    self.last_raw_monotonic = None
                self._set_state("stopped")
                return self.status()
            except Exception as error:
                self._set_state("failed", {
                    "code": "stop_failed", "message": str(error),
                })
                raise

    def _source_recent(self):
        return (self.last_raw_monotonic is not None and
                time.monotonic() - self.last_raw_monotonic <= self.source_stale_after)

    def handle_raw_result(self, raw, received_at=None, received_monotonic=None):
        received_at = time.time() if received_at is None else received_at
        received_monotonic = time.monotonic() if received_monotonic is None else received_monotonic
        try:
            diagnostic = sanitize_source_metadata(raw)
            source_sequence = diagnostic.get("payload", {}).get("frame_seq")
            capture_binding = (self.ros_runtime.capture_binding(int(source_sequence))
                               if hasattr(self.ros_runtime, "capture_binding")
                               and isinstance(source_sequence, (int, float))
                               and not isinstance(source_sequence, bool)
                               and math.isfinite(source_sequence) and int(source_sequence) == source_sequence
                               else None)
            if isinstance(capture_binding, dict):
                header_received = capture_binding.get("camera_header_received_mono")
                source_captured = capture_binding.get("source_capture_mono")
                if isinstance(header_received, (int, float)) and math.isfinite(header_received):
                    capture_binding["detector_result_after_camera_header_ms"] = max(
                        0.0, (received_monotonic-header_received)*1000
                    )
                if isinstance(source_captured, (int, float)) and math.isfinite(source_captured):
                    capture_binding["capture_to_detector_result_ms"] = max(
                        0.0, (received_monotonic-source_captured)*1000
                    )
                if hasattr(self.ros_runtime, "note_capture_binding"):
                    self.ros_runtime.note_capture_binding(capture_binding)
            diagnostic.update(received_at=received_at if isinstance(received_at, (int, float)) and math.isfinite(received_at) else None,
                received_monotonic=received_monotonic if isinstance(received_monotonic, (int, float)) and math.isfinite(received_monotonic) else None)
            if isinstance(capture_binding, dict):
                diagnostic.update(
                    source_capture_mono=capture_binding["source_capture_mono"],
                    source_timestamp_kind=capture_binding["source_timestamp_kind"],
                    source_time_uncertainty_ms=capture_binding.get("source_time_uncertainty_ms"),
                    source_capture_binding=copy.deepcopy(capture_binding),
                )
            debug_error = None
        except (ValueError, TypeError, RecursionError, OverflowError):
            diagnostic, debug_error = None, "invalid_source_metadata"
        with self.lock:
            self._debug_source, self._debug_source_error = diagnostic, debug_error
            self.last_raw_at = received_at
            self.last_raw_monotonic = received_monotonic
            self.input_messages += 1
            self.input_times.append(received_monotonic)
            active = self.state in ("starting", "running", "degraded")
        if not active:
            return None
        try:
            event = parse_multitask_result(
                raw,
                confidence_threshold=self.threshold,
                received_at=received_at,
                received_monotonic=received_monotonic,
                model=self.model,
            )
            if isinstance(capture_binding, dict):
                event.update(
                    source_capture_mono=capture_binding["source_capture_mono"],
                    source_timestamp_kind=capture_binding["source_timestamp_kind"],
                    source_time_uncertainty_ms=capture_binding.get("source_time_uncertainty_ms"),
                    source_capture_binding=copy.deepcopy(capture_binding),
                )
        except ValueError as error:
            with self.lock:
                self.parse_errors += 1
                self.last_error = {"code": "invalid_source_result", "message": str(error)}
            return None
        published = self.result_bus.publish(event)
        if self.on_frame is not None:
            self.on_frame(published)
        with self.lock:
            self.last_result_at = received_at
            self.last_result_monotonic = received_monotonic
            self.output_frames += 1
            self.output_times.append(received_monotonic)
            self.last_error = None
        return published

    @staticmethod
    def _rate(samples, now):
        while samples and now - samples[0] > 10.0:
            samples.popleft()
        if len(samples) < 2:
            return 0.0
        duration = samples[-1] - samples[0]
        return round((len(samples) - 1) / duration, 2) if duration > 0 else 0.0

    def status(self):
        now = time.monotonic()
        with self.lock:
            reported_state = self.state
            source_age = None
            if self.last_raw_monotonic is not None:
                source_age = max(0.0, now - self.last_raw_monotonic)
            if reported_state == "running" and self.started_at is not None:
                runtime = time.time() - self.started_at
                if runtime > self.warmup_seconds and not self._source_recent():
                    reported_state = "degraded"
            base = super().status()
            base.update({
                "state": reported_state,
                "enabled": self.enabled,
                "auto_start": self.auto_start,
                "source": self.config.get("source", "vendor_multitask"),
                "result_topic": self.config.get("result_topic"),
                "enable_topic": self.config.get("enable_topic"),
                "manage_source_enable": self.manage_source_enable,
                "owns_source_enable": self.owns_source_enable,
                "model": self.model,
                "confidence_threshold": self.threshold,
                "source_online": source_age is not None and source_age <= self.source_stale_after,
                "source_age_seconds": round(source_age, 3) if source_age is not None else None,
                "last_raw_at": self.last_raw_at,
                "last_result_at": self.last_result_at,
                "input_messages": self.input_messages,
                "output_frames": self.output_frames,
                "parse_errors": self.parse_errors,
                "input_rate_hz": self._rate(self.input_times, now),
                "output_rate_hz": self._rate(self.output_times, now),
            })
            return base
