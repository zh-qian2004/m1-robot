#!/usr/bin/env python3
"""Collect a bounded, read-only timing audit from the running approach stack.

This never enables perception, records audio, or sends head/base commands.  It
samples already-published metadata to quantify LiDAR header-to-receipt delay and
copies the Vision service's independently anchored latency distribution.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import time
import urllib.request


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _distribution(values):
    values = sorted(float(value) for value in values if _finite(value))
    if not values:
        return None
    def percentile(fraction):
        position = fraction * (len(values) - 1)
        lower = int(math.floor(position))
        upper = int(math.ceil(position))
        if lower == upper:
            return values[lower]
        weight = position - lower
        return values[lower] * (1 - weight) + values[upper] * weight
    return {
        "sample_count": len(values),
        "min_ms": min(values),
        "median_ms": statistics.median(values),
        "p95_ms": percentile(.95),
        "p99_ms": percentile(.99),
        "max_ms": max(values),
    }


def summarize(rows, vision_start, vision_end, errors):
    scans = {}
    for row in rows:
        scan = row.get("scan") or {}
        sequence = scan.get("sequence")
        captured, received = scan.get("captured_mono"), scan.get("received_mono")
        if (isinstance(sequence, int) and not isinstance(sequence, bool)
                and scan.get("timestamp_valid") is True
                and _finite(captured) and _finite(received) and received >= captured):
            scans[sequence] = (received - captured) * 1000
    latencies = list(scans.values())
    vision = ((vision_end.get("ros") or {}).get("capture_to_detector_result_latency")
              if isinstance(vision_end, dict) else None)
    stable_vision = (vision == ((vision_start.get("ros") or {}).get("capture_to_detector_result_latency")
                                if isinstance(vision_start, dict) else None))
    return {
        "schema": "m1-approach-timing-audit/v1",
        "development_only": True,
        "timing_verified": False,
        "motion_commands_sent": 0,
        "head_commands_sent": 0,
        "audio_recordings_started": 0,
        "http_samples": len(rows),
        "http_errors": list(errors),
        "lidar": {
            "unique_sequences": len(scans),
            "header_to_dashboard_receipt_ms": _distribution(latencies),
            "timestamp_scope": "ROS header to Dashboard callback; sensor acquisition semantics remain vendor-declared",
        },
        "vision": {
            "capture_to_detector_result_latency": vision,
            "distribution_unchanged_during_audit": stable_vision,
            "exact_anchor_sample_count": (vision or {}).get("sample_count") if isinstance(vision, dict) else None,
        },
        "quality_gate": {
            "minimum_unique_lidar_sequences": 50,
            "lidar_sample_count_passed": len(scans) >= 50,
            "vision_exact_anchor_count_passed": isinstance(vision, dict) and vision.get("sample_count", 0) >= 50,
            "http_error_free": not errors,
            "passed_for_development": (len(scans) >= 50 and isinstance(vision, dict)
                                       and vision.get("sample_count", 0) >= 50 and not errors),
            "passed_for_profile_activation": False,
        },
        "limitations": [
            "One runtime audit cannot establish a cross-boot worst-case bound.",
            "LiDAR header-to-receipt delay does not independently prove the sensor acquisition timestamp.",
            "No field in this artifact authorizes motion or changes a calibration profile.",
        ],
    }


def _get(base_url, path, timeout=3):
    request = urllib.request.Request(base_url.rstrip("/") + path, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _compact(payload):
    sensors = payload.get("sensors") or {}
    scan = sensors.get("scan") or {}
    vehicle = sensors.get("vehicle") or {}
    business = sensors.get("business") or {}
    return {
        "server_mono": payload.get("server_mono"),
        "scan": {key: scan.get(key) for key in (
            "sequence", "captured_mono", "received_mono", "timestamp_valid", "timestamp_source",
            "header_stamp_seconds", "age_ms", "received_age_ms", "valid_count")},
        "vehicle": {key: vehicle.get(key) for key in (
            "sequence", "received_mono", "received_age_ms", "left_speed_raw", "right_speed_raw")},
        "business": {key: business.get(key) for key in (
            "received_mono", "received_age_ms", "is_on_car", "is_on_charger", "is_charging")},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--duration", type=float, default=20.)
    parser.add_argument("--interval", type=float, default=.1)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if not 5 <= args.duration <= 60 or not .05 <= args.interval <= 1:
        parser.error("duration must be 5..60 seconds and interval 0.05..1 second")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    started = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    vision_start = _get(args.base_url, "/api/vision/status")
    rows, errors = [], []
    deadline = time.monotonic() + args.duration
    while time.monotonic() < deadline:
        tick = time.monotonic()
        try:
            rows.append(_compact(_get(args.base_url, "/api/approach/sensors")))
        except Exception as error:  # retain bounded failures as audit evidence
            errors.append({"at_mono": tick, "type": type(error).__name__, "message": str(error)})
        time.sleep(max(0., args.interval - (time.monotonic() - tick)))
    vision_end = _get(args.base_url, "/api/vision/status")
    summary = summarize(rows, vision_start, vision_end, errors)
    manifest = {
        "schema": "m1-approach-timing-audit-collection/v1",
        "started_at_utc": started,
        "completed_at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "base_url": args.base_url,
        "duration_seconds": args.duration,
        "interval_seconds": args.interval,
        "rows": rows,
        "vision_start": vision_start,
        "vision_end": vision_end,
        "safety": {"read_only": True, "motion_commands_sent": 0, "head_commands_sent": 0,
                   "audio_recordings_started": 0},
    }
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2,
                                                       allow_nan=False) + "\n", encoding="utf-8")
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2,
                                                      allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output), "quality_gate": summary["quality_gate"],
                      "lidar": summary["lidar"], "vision": summary["vision"]}, ensure_ascii=False))
    return 0 if summary["quality_gate"]["passed_for_development"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
