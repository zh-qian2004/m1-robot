#!/usr/bin/env python3
"""Exercise the deployed head search through the no-base prelock endpoint.

Default is a plan; --execute permits a bounded head search. No audio is played
or recorded, and no captured call is fabricated: the utterance is deliberately
empty. The resulting call-binding rejection is expected. Only head-search and
cleanup evidence is evaluated; this cannot pass caller association or arrival.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import urllib.error
import urllib.request


def request(base, path, payload=None, timeout=8):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    call = urllib.request.Request(base.rstrip("/") + path, data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(call, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        return json.load(error)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--allow-charging-head-only", action="store_true",
        help="Permit this no-base head diagnostic while charging; wheel motion remains impossible")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    report = {"schema": "m1-caller-search-check/v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "purpose": "verify bounded deployed head search and cleanup without a captured call",
        "executed": args.execute, "audio_recorded": False, "audio_played": False,
        "base_start_requested": False, "caller_binding_verified": False,
        "physical_arrival_verified": False}
    try:
        if args.execute:
            before = request(args.base_url, "/api/approach/preflight")
            head = request(args.base_url, "/api/audio/head-tracking")
            native = before.get("native_session") or {}
            robot = (before.get("motion") or {}).get("robot") or {}
            business = (before.get("sensors") or {}).get("business") or {}

            def state(key):
                value = robot.get(key)
                return business.get(key) if value is None else value

            report["robot_before"] = {key: state(key) for key in
                ("is_on_car", "is_charging", "is_on_charger", "left_wheel_speed", "right_wheel_speed")}
            report["search_requested"] = False
            if (before.get("controller", {}).get("active") or head.get("enabled")
                    or any(native.get(k) for k in ("active", "pending_start", "owns_session"))
                    or any((head.get("vendor") or {}).get(k) for k in
                           ("active", "pending_start", "owns_session", "full_tracking_active"))):
                raise RuntimeError("another head or approach owner is active")
            charging = bool(state("is_charging") or state("is_on_charger"))
            if (state("is_on_car") != 1 or charging and not args.allow_charging_head_only or
                    any(state(k) != 0 for k in ("left_wheel_speed", "right_wheel_speed"))):
                raise RuntimeError(
                    "robot must be mounted and stopped; charging additionally requires "
                    "--allow-charging-head-only"
                )
            report["charging_head_only_exception"] = bool(charging and args.allow_charging_head_only)
            anchor = request(args.base_url, "/api/approach/sensors").get("server_mono")
            if not isinstance(anchor, (int, float)):
                raise RuntimeError("robot monotonic clock unavailable")
            started = time.monotonic()
            report["search_requested"] = True
            result = request(args.base_url, "/api/approach/prelock", {"utterance": {}}, timeout=28)
            report["elapsed_seconds"] = round(time.monotonic()-started, 3)
            report["prelock_reason"] = result.get("reason")
            report["prelock_detail"] = result.get("detail")
            report["head_search"] = result.get("vendor_head_search")
            if result.get("motion_ready") or result.get("target_lock_verified"):
                raise RuntimeError("empty diagnostic call unexpectedly acquired a caller lock")
            after = request(args.base_url, "/api/approach/preflight")
            head_after = request(args.base_url, "/api/audio/head-tracking")
            report["head_search"] = report["head_search"] or head_after.get("last_search")
            robot_after = (after.get("motion") or {}).get("robot") or {}
            report["robot_after"] = {key: robot_after.get(key) for key in
                ("left_wheel_speed", "right_wheel_speed", "head_yaw", "head_pitch")}
            report["controller_state"] = (after.get("controller") or {}).get("state")
            report["head_vendor_after"] = head_after.get("vendor")
            report["native_session_after"] = {key: (after.get("native_session") or {}).get(key)
                for key in ("active", "owns_session", "pending_start", "preparation_owned")}
            search = report["head_search"] or {}
            if not isinstance(search.get("started_mono"), (int, float)) or search["started_mono"] < anchor:
                raise RuntimeError("no search evidence from this diagnostic request")
            sweep = search.get("sweep") or {}
            report["search_completed"] = search.get("completed") is True
            report["person_observed"] = search.get("person_observed") is True
            report["evidence_source"] = search.get("evidence_source")
            report["search_timings"] = search.get("timings")
            report["post_stop_correction"] = search.get("post_stop_correction")
            report["visual_centering"] = search.get("visual_centering")
            report["restore_confirmed"] = (sweep.get("restoration") or {}).get("confirmed")
            report["base_stopped_after"] = all(robot_after.get(key) == 0 for key in
                ("left_wheel_speed", "right_wheel_speed"))
            report["search_coverage_complete"] = bool(sweep.get("attempted") and sweep.get("poses")
                and not sweep.get("unvisited_yaws_deg") and all(pose.get("reason") in
                    ("fresh_empty_frames", "unique_person_observed") for pose in sweep["poses"]))
            report["search_objective_met"] = report["person_observed"] or report["search_coverage_complete"]
            report["cleanup_confirmed"] = (not any(report["native_session_after"].values())
                and not any((report["head_vendor_after"] or {}).get(key) for key in
                    ("active", "pending_start", "owns_session", "full_tracking_active")))
            report["passed"] = bool(report["search_completed"] and report["search_objective_met"]
                and report["base_stopped_after"] and report["cleanup_confirmed"]
                and (report["person_observed"] or report["restore_confirmed"] is True))
    except Exception as error:
        report["error"] = str(error)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")
    print(json.dumps({key: report.get(key) for key in ("executed", "search_completed",
        "search_requested", "person_observed", "evidence_source", "search_timings", "post_stop_correction", "visual_centering",
        "search_coverage_complete", "search_objective_met", "restore_confirmed", "base_stopped_after",
        "cleanup_confirmed", "passed", "prelock_reason", "error")}, ensure_ascii=False))
    return 1 if report.get("error") or report.get("passed") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
