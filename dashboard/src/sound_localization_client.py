"""Cached proxy for the local raw-three-microphone localization worker."""
from __future__ import annotations

import copy
import json
import math
import threading
import time
import urllib.error
import urllib.request


class SoundLocalizationClient:
    PATH = "/api/audio/localization"
    ACTIONS = {"start", "commit", "reset"}

    def __init__(self, config=None, transport=None, clock=time.monotonic):
        config = config or {}
        self.base_url = str(config.get("base_url", "http://127.0.0.1:8095")).rstrip("/")
        self.timeout = float(config.get("request_timeout_seconds", 0.7))
        self.interval = max(0.1, float(config.get("poll_interval_seconds", 0.2)))
        self.stale_after_ms = max(100, float(config.get("stale_after_ms", 600)))
        self.gaze_source = config.get("gaze_source", "recent_observation")
        self.transport = transport or self._http_request
        self.clock = clock
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.cache = self._unavailable("not_started")
        self.cache_at = self.clock()

    def _unavailable(self, detail):
        return {
            "online": False, "valid": False, "reason": "localization_unavailable",
            "source": "srp_phat", "frame": "mic_array", "azimuth_deg": None,
            "elevation_deg": None, "distance_m": None, "confidence": None,
            "quality_score": None, "age_ms": None, "transport_error": str(detail),
            "capture": {"online": False}, "calibration": {"calibrated": False},
            "recent_observation": {"available": False, "observation_state": "unavailable", "is_current": False,
                                   "label": None, "azimuth_deg": None, "elevation_deg": None,
                                   "age_ms": None, "max_age_ms": 3000, "reason": "localization_unavailable"},
        }

    def _http_request(self, method, path, payload=None, timeout=None):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.base_url + path, data=body, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def _call(self, method, path, payload=None):
        status, body = self.transport(method, path, payload, self.timeout)
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        result = json.loads(body) if isinstance(body, str) else body
        if not isinstance(result, dict):
            raise ValueError("localization response must be a JSON object")
        return int(status), result

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name="sound-localization-proxy", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=self.timeout + 1)
        self.thread = None

    def _loop(self):
        while not self.stop_event.is_set():
            self.refresh()
            self.stop_event.wait(self.interval)

    def refresh(self):
        try:
            status, payload = self._call("GET", self.PATH)
            if status != 200:
                raise ValueError(f"localization worker returned HTTP {status}")
            payload = copy.deepcopy(payload)
            payload.setdefault("online", True)
        except Exception as error:
            payload = self._unavailable(error)
        with self.lock:
            self.cache, self.cache_at = payload, self.clock()
        return self.snapshot()

    @staticmethod
    def _finite(value):
        return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)

    def _recent_snapshot(self, result, elapsed_ms):
        recent = copy.deepcopy(result.get("recent_observation"))
        if not isinstance(recent, dict):
            return {"available": False, "reason": "no_measurement", "azimuth_deg": None,
                    "age_ms": None, "is_current": False}
        recent["is_current"] = False
        recent_age = recent.get("age_ms")
        limit = recent.get("max_age_ms", 3000)
        if not self._finite(limit) or limit <= 0:
            limit = 3000
        recent["max_age_ms"] = limit
        if self._finite(recent_age) and recent_age >= 0:
            recent["age_ms"] = round(recent_age + elapsed_ms, 1)
        offline = result.get("online") is False or (result.get("capture") or {}).get("online") is False
        if elapsed_ms > max(1500, self.stale_after_ms * 2):
            offline = True
        recent_reason = "localization_unavailable" if offline else None
        if not recent_reason and recent.get("available") is True:
            if not self._finite(recent_age) or recent_age < 0 or not self._finite(recent.get("azimuth_deg")):
                recent_reason = "invalid_recent_payload"
            elif recent["age_ms"] > limit:
                recent_reason = "stale"
            elif any(key in result and key in recent and result[key] != recent[key]
                     for key in ("noise_profile_id", "processing_version")):
                recent_reason = "version_mismatch"
        if recent_reason or recent.get("available") is not True:
            recent.update(available=False, observation_state="unavailable", label=None,
                          azimuth_deg=None, elevation_deg=None)
            if recent_reason:
                recent["reason"] = recent_reason
        return recent

    def gaze_snapshot(self):
        """Return only the small recent-bearing view needed by sound gaze."""
        with self.lock:
            if self.gaze_source == "vendor_doa":
                result = {"online": self.cache.get("online"), "capture": self.cache.get("capture"),
                          "recent_observation": (self.cache.get("vendor_doa") or {}).get("recent_observation")}
                return {"recent_observation": self._recent_snapshot(result, max(0, self.clock() - self.cache_at) * 1000)}
            result = {key: copy.deepcopy(self.cache.get(key)) for key in (
                "online", "capture", "noise_profile_id", "processing_version", "recent_observation")}
            elapsed_ms = max(0, self.clock() - self.cache_at) * 1000
        return {"recent_observation": self._recent_snapshot(result, elapsed_ms)}

    def snapshot(self):
        with self.lock:
            result = copy.deepcopy(self.cache)
            elapsed_ms = max(0, self.clock() - self.cache_at) * 1000
        result.setdefault("frame", "mic_array")
        result.setdefault("source", "srp_phat")
        result.setdefault("distance_m", None)
        result.setdefault("confidence", None)
        age = result.get("age_ms")
        if self._finite(age):
            result["age_ms"] = round(max(0, age) + elapsed_ms, 1)
        calibration = result.get("calibration") or {}
        reason = None
        if result.get("valid") is True:
            if calibration.get("calibrated") is False:
                reason = "uncalibrated"
            elif not self._finite(result.get("azimuth_deg")) or not self._finite(age):
                reason = "invalid_localization_payload"
            elif result["age_ms"] > self.stale_after_ms:
                reason = "stale"
        if elapsed_ms > max(1500, self.stale_after_ms * 2):
            result["online"] = False
            reason = "localization_unavailable"
        if reason:
            result.update(valid=False, reason=reason)
        if result.get("valid") is not True:
            result.update(valid=False, azimuth_deg=None, elevation_deg=None)
        if isinstance(result.get("recent_observation"), dict):
            result["recent_observation"] = self._recent_snapshot(result, elapsed_ms)
        return result

    def calibration(self):
        try:
            return self._call("GET", self.PATH + "/calibration")
        except Exception as error:
            return 503, {"error": {"code": "localization_unavailable", "message": str(error)}}

    def control_calibration(self, action, payload=None):
        if action not in self.ACTIONS:
            raise ValueError("unsupported localization calibration action")
        try:
            status, result = self._call("POST", self.PATH + "/calibration/" + action, payload or {})
        except Exception as error:
            return 503, {"error": {"code": "localization_unavailable", "message": str(error)}}
        self.refresh()
        return status, result

    def commit_geometry(self, payload):
        try:
            status, result = self._call("POST", self.PATH + "/geometry/commit", payload)
        except Exception as error:
            return 503, {"error": {"code": "localization_unavailable", "message": str(error)}}
        self.refresh()
        return status, result
