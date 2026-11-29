#!/usr/bin/env python3
"""Read-only robot runtime audit for the approach stack."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import shlex
import subprocess
import time


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FILES = {
    "audio_main": ("audio_service/src/main.py", "/userdata/audio_service/src/main.py"),
    "localization_main": ("audio_service/src/localization_main.py", "/userdata/audio_service/src/localization_main.py"),
    "localization_service": ("audio_service/src/localization/service.py", "/userdata/audio_service/src/localization/service.py"),
    "localization_dsp": ("audio_service/src/localization/dsp.py", "/userdata/audio_service/src/localization/dsp.py"),
    "recent_observation": ("audio_service/src/localization/recent_observation.py", "/userdata/audio_service/src/localization/recent_observation.py"),
    "localization_config": ("audio_service/config/localization.json", "/userdata/audio_service/config/localization.json"),
    "dashboard_main": ("dashboard/src/main.py", "/userdata/developer/dashboard/src/main.py"),
    "approach_perception": ("dashboard/src/approach_perception.py", "/userdata/developer/dashboard/src/approach_perception.py"),
    "approach_controller": ("dashboard/src/approach_person.py", "/userdata/developer/dashboard/src/approach_person.py"),
    "person_fusion": ("dashboard/src/person_fusion.py", "/userdata/developer/dashboard/src/person_fusion.py"),
    "dashboard_config": ("dashboard/config/dashboard.json", "/userdata/developer/dashboard/config/dashboard.json"),
    "head_tracking": ("dashboard/src/head_tracking.py", "/userdata/developer/dashboard/src/head_tracking.py"),
    "head_tracking_ros": ("dashboard/src/head_tracking_ros.py", "/userdata/developer/dashboard/src/head_tracking_ros.py"),
    "head_search": ("dashboard/src/head_search.py", "/userdata/developer/dashboard/src/head_search.py"),
    "head_command": ("dashboard/src/head_command.py", "/userdata/developer/dashboard/src/head_command.py"),
}
SENSITIVE = re.compile(r"(api.?key|token|password|secret|authorization|cookie)", re.I)


def redact(value):
    if isinstance(value, dict):
        return {key: ("<redacted>" if SENSITIVE.search(str(key)) else redact(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class Robot:
    def __init__(self, host, user, known_hosts):
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", host) or not re.fullmatch(r"[A-Za-z0-9_.-]+", user):
            raise ValueError("invalid SSH host or user")
        self.base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
        if known_hosts:
            self.base += ["-o", f"UserKnownHostsFile={Path(known_hosts).resolve()}",
                          "-o", "StrictHostKeyChecking=yes"]
        self.base += [f"{user}@{host}"]

    def run(self, command, timeout=30):
        completed = subprocess.run([*self.base, command], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=timeout)
        if completed.returncode:
            raise RuntimeError(completed.stderr.strip() or f"SSH failed with {completed.returncode}")
        return completed.stdout

    def json_http(self, path, port):
        url = f"http://127.0.0.1:{port}{path}"
        program = ("import json,urllib.request;"
                   f"r=urllib.request.urlopen({url!r},timeout=5);"
                   "print(json.dumps(json.load(r),ensure_ascii=False,allow_nan=False))")
        output = self.run("python3 -c " + shlex.quote(program), timeout=12)
        return json.loads(output)

    def json_file(self, path):
        output = self.run("cat " + shlex.quote(path), timeout=8)
        return json.loads(output)

    def input_snapshots(self):
        # Collect on the robot in one SSH call. Several SSH handshakes between
        # snapshots otherwise add seconds to apparent sound/vision ages.
        program = """import json,urllib.request
values, errors = {}, {}
for name,port,path in [('sound',8095,'/api/audio/localization'),
                       ('vision',8092,'/api/vision/tracks/latest'),
                       ('sensors',8080,'/api/approach/sensors')]:
    try:
        with urllib.request.urlopen('http://127.0.0.1:%s%s'%(port,path),timeout=5) as response:
            values[name] = json.load(response)
    except Exception as error:
        values[name], errors[name] = {}, str(error)
print(json.dumps({'values':values,'errors':errors},ensure_ascii=False,allow_nan=False))
"""
        return json.loads(self.run("python3 -c " + shlex.quote(program), timeout=20))


def remote_hashes(robot, paths):
    quoted = " ".join(shlex.quote(path) for path in paths)
    output = robot.run("for p in " + quoted + "; do if [ -f \"$p\" ]; then sha256sum \"$p\"; "
                       "else printf 'MISSING  %s\\n' \"$p\"; fi; done")
    values = {}
    for line in output.splitlines():
        digest, _, path = line.partition("  ")
        values[path] = None if digest == "MISSING" else digest
    return values


def compare_files(robot):
    remote = remote_hashes(robot, [item[1] for item in DEFAULT_FILES.values()])
    entries = []
    for component, (local_name, remote_name) in DEFAULT_FILES.items():
        local_path = ROOT / local_name
        local_hash = sha256(local_path) if local_path.is_file() else None
        remote_hash = remote.get(remote_name)
        status = ("same" if local_hash and local_hash == remote_hash else
                  "local_only" if local_hash and not remote_hash else
                  "robot_only" if remote_hash and not local_hash else
                  "different" if local_hash and remote_hash else "missing_both")
        entries.append({"component": component, "local_path": local_name,
                        "robot_path": remote_name, "local_sha256": local_hash,
                        "robot_sha256": remote_hash, "comparison": status})
    return {"schema": "m1-runtime-file-comparison/v1", "files": entries,
            "note": "different is content-only; timestamps cannot prove which side is newer"}


def slim_robot_state(health, preflight, sensors):
    perception = preflight.get("perception") or {} if isinstance(preflight, dict) else {}
    ros = preflight.get("ros") or {} if isinstance(preflight, dict) else {}
    motion = preflight.get("motion") or {} if isinstance(preflight, dict) else {}
    native = preflight.get("native_session") or {} if isinstance(preflight, dict) else {}
    preflight_summary = {
        "controller": preflight.get("controller") if isinstance(preflight, dict) else None,
        "perception": {key: perception.get(key) for key in (
            "running", "ready", "profile_id", "profile_path", "profile_error",
            "blocking_reasons", "missing_calibration", "retains_pcm", "deployable",
            "motion_allowed", "motion_authorized")},
        "ros": {key: ros.get(key) for key in (
            "ros_online", "nav_server_available", "navigation_lifecycle", "ready",
            "blocking_reasons", "last_error", "wheel_navigation_verified", "mapping_ready")},
        "motion": {"emergency": motion.get("emergency"), "robot": motion.get("robot")},
        "native_session": {key: native.get(key) for key in (
            "ready", "active", "owns_session", "stop_confirmed", "last_error",
            "execution_state", "full_tracking_active", "target_lock_verified")},
    }
    return redact({
        "dashboard_health": health,
        "approach_preflight": preflight_summary,
        "business": (sensors.get("sensors") or {}).get("business") if isinstance(sensors, dict) else None,
        "business_event": (sensors.get("sensors") or {}).get("business_event") if isinstance(sensors, dict) else None,
        "vehicle": (sensors.get("sensors") or {}).get("vehicle") if isinstance(sensors, dict) else None,
        "head": (sensors.get("sensors") or {}).get("head") if isinstance(sensors, dict) else None,
        "safety_note": "Read-only audit; no base, head, audio recording, or calibration action was sent.",
    })


def _object(value):
    return value if isinstance(value, dict) else {}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _fields(value, names):
    value = _object(value)
    # These diagnostic fields are scalar metadata. Never retain a nested
    # payload merely because an upstream producer used a known field name.
    return {name: value.get(name) if isinstance(value.get(name), (str, int, float, bool, type(None)))
            and (not isinstance(value.get(name), float) or math.isfinite(value[name])) else None
            for name in names}


def _age(now, stamp):
    # All timestamps must come from this robot's monotonic clock. In particular,
    # never subtract a robot timestamp from the Windows audit process clock.
    if not _finite(now) or not _finite(stamp) or stamp > now:
        return None
    return round((now-stamp)*1000, 3)


def input_state(sensors, sound, vision, profile, config, errors=None):
    """Small, read-only diagnostic projection; does not evaluate motion gates."""
    sensors, sound, vision = map(_object, (sensors, sound, vision))
    profile, config = map(_object, (profile, config))
    now = sensors.get("server_mono")
    sources = _object(sensors.get("sensors"))
    transforms = _object(profile.get("transforms"))
    camera = _object(_object(profile.get("camera")).get("horizontal_bearing_model"))
    range_policy = _object(_object(profile.get("fusion_config")).get("range_association_profile"))
    head_policy = _object(transforms.get("head_yaw_compensation"))
    rows = {}

    def timing(source, capture, receipt):
        return {**_fields(source, ("timestamp_valid", "timestamp_source", "timestamp_note")),
                "capture_mono": capture if _finite(capture) else None,
                "receipt_mono": receipt if _finite(receipt) else None,
                "capture_age_ms": _age(now, capture), "receipt_age_ms": _age(now, receipt),
                "clock_error": "timestamp_after_audit_anchor" if _finite(now) and
                    any(_finite(stamp) and stamp > now for stamp in (capture, receipt)) else None}

    window = _object(sound.get("analysis_window"))
    rows["sound"] = {**_fields(sound, ("status", "online", "valid", "reason", "frame", "azimuth_deg")),
        "source": "/api/audio/localization", "present": bool(sound), "configured_frame": transforms.get("mic_frame"),
        "bearing_sign": None,
        "timing": {**timing(sound, window.get("end_mono"), sound.get("received_mono")),
                   "timestamp_source": window.get("timestamp_kind"),
                   "producer_observation_age_ms": sound.get("observation_age_ms"),
                   "input_capture_age_ms": _object(sound.get("capture")).get("age_ms")},
        "note": "Capture is the analysis-window end estimate; no inferred timestamp validity or direction accuracy."}
    frame = _object(vision.get("result"))
    tracks = frame.get("tracks")
    rows["vision"] = {**_fields(vision, ("available", "stale")),
        **_fields(frame, ("frame_id", "source_frame_sequence", "source_timestamp_kind", "source_time_uncertainty_ms")),
        "source": "/api/vision/tracks/latest", "present": bool(frame), "frame": frame.get("frame_id"),
        "configured_frame": "detector_pixels", "bearing_sign": camera.get("robot_bearing_sign"),
        "timing": {**timing(frame, frame.get("source_capture_mono"), frame.get("received_monotonic")),
                   "timestamp_source": frame.get("source_timestamp_kind"),
                   "producer_receipt_age_ms": round(vision["age_seconds"]*1000, 3)
                        if _finite(vision.get("age_seconds")) else None},
        "confirmed_person_count": sum(1 for item in tracks if isinstance(item, dict)
            and item.get("label") == "person" and item.get("track_state") == "confirmed"
            and item.get("missed_frames", 0) == 0) if isinstance(tracks, list) else None,
        "note": "Detector frame metadata; CameraInfo/source-header freshness is not substituted for it."}
    for name in ("head", "scan", "vehicle"):
        source = _object(sources.get(name))
        rows[name] = {**_fields(source, ("sequence", "timestamp_valid", "frame_id")),
            "source": "/api/approach/sensors", "present": bool(source), "frame": source.get("frame_id"),
            "configured_frame": transforms.get("lidar_frame") if name == "scan" else None,
            "bearing_sign": range_policy.get("lidar_bearing_sign") if name == "scan" else
                            head_policy.get("yaw_sign") if name == "head" else None,
            "timing": timing(source, source.get("captured_mono"), source.get("received_mono"))}
    rows["head"].update(_fields(sources.get("head"), ("yaw_deg", "pitch_deg", "topic")))
    rows["head"]["note"] = "Vendor head feedback; configured yaw sign converts the stable yaw delta into base bearing. Pitch is raw feedback."
    rows["scan"].update(_fields(sources.get("scan"), ("valid_count", "angle_min", "angle_increment")))
    rows["scan"]["note"] = "Configured sign applies to the bearing after the saved lidar-to-base transform, not the raw scan angle."
    rows["vehicle"].update(_fields(sources.get("vehicle"), ("left_speed_raw", "right_speed_raw", "units_verified")))
    rows["vehicle"]["note"] = "Wheel feedback has no spatial frame or bearing sign; raw speed units remain as reported."
    approach = _object(config.get("person_approach"))
    return {"schema": "m1-approach-input-state/v1", "read_only": True,
        "server_mono": now if _finite(now) else None,
        "scope": "Sequential current snapshots, not synchronized sampling, calibration or a motion preflight.",
        "timestamp_note": "Capture age may be an uncalibrated estimate; null means unavailable. Receipt age does not measure acquisition latency.",
        "coordinate_contract": {"base_frame": transforms.get("base_frame"),
            "repository_convention": "x forward, y left; horizontal bearing positive left",
            "evidence_scope": "Loaded profile/configuration values only; this audit does not validate physical signs.",
            "profile_id": profile.get("profile_id"),
            "visual_bearing_formula": camera.get("bearing_formula"),
            "head_yaw_field_validation_required": head_policy.get("field_validation_required"),
            "development_native_target": _fields(approach.get("development_native_target"),
                ("enabled", "scope", "frame", "angle_sign", "angle_unit", "distance_unit"))},
        "inputs": rows, "errors": errors or {}}


def input_state_markdown(value):
    def cell(item):
        return "unknown" if item is None else str(item).replace("|", "\\|").replace("\n", " ")
    lines = ["\n## Input freshness and coordinates\n",
        "Sequential snapshots on the robot monotonic clock; ages are milliseconds. Capture estimates and receipt times are distinct.\n",
        "| Input | Observed frame | Configured frame | Configured bearing sign | Capture age | Receipt age | timestamp_valid |",
        "|---|---|---|---:|---:|---:|---|"]
    for name, row in value["inputs"].items():
        timing = row["timing"]
        lines.append("| " + " | ".join(cell(item) for item in (name, row.get("frame"), row.get("configured_frame"),
            row.get("bearing_sign"), timing.get("capture_age_ms"), timing.get("receipt_age_ms"),
            timing.get("timestamp_valid"))) + " |")
    lines.extend(["", "Signs are configuration values, not new physical calibration. A valid publisher timestamp does not prove acquisition latency is calibrated.",
                  "See `input-state.json` for availability, source timing, person count, and per-input errors. Missing data remains unknown."])
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读审计机器人靠近功能的实际运行版本。")
    parser.add_argument("--host", default="192.168.137.169")
    parser.add_argument("--user", default="root")
    parser.add_argument("--known-hosts", default=str(ROOT / ".tools" / "robot_known_hosts"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = (args.output or ROOT / "artifacts" / f"approach-runtime-audit-{stamp}").resolve()
    output.mkdir(parents=True, exist_ok=False)
    robot = Robot(args.host, args.user, args.known_hosts)
    identity = robot.run("hostname; date -Iseconds; uname -a").splitlines()
    process_text = robot.run("ps -eo pid,lstart,etimes,args | grep -E 'audio_service|dashboard|vision_service|edge-supervisor|edge-run|localization' | grep -v grep || true")
    port_text = robot.run("(ss -lntp 2>/dev/null || netstat -lntp 2>/dev/null) | grep -E ':(8080|8091|8092|8093|8095) ' || true")
    backup_text = robot.run("for p in /userdata/audio_service/backups /userdata/developer/dashboard/backups /userdata/developer/audio-agent/backups; do echo \"[$p]\"; ls -1dt \"$p\"/* 2>/dev/null | head -10 || true; done; "
                            "printf '[active-release]\\n'; readlink /userdata/developer/audio-agent/run/active-release 2>/dev/null || cat /userdata/developer/audio-agent/run/active-release 2>/dev/null || true")
    endpoints = {"audio": (8091, "/api/health"), "localization": (8095, "/api/audio/localization"),
                 "vision": (8092, "/api/health"), "dashboard": (8080, "/api/health")}
    rounds = []
    for index in range(3):
        values = {}
        for name, (port, path) in endpoints.items():
            try:
                values[name] = {"ok": True, "payload": redact(robot.json_http(path, port))}
            except Exception as error:
                values[name] = {"ok": False, "error": str(error)}
        try:
            agent = redact(robot.json_file("/userdata/developer/audio-agent/run/supervisor-state.json"))
            values["audio_agent"] = {"ok": True, "payload": agent}
        except Exception as error:
            values["audio_agent"] = {"ok": False, "error": str(error)}
        rounds.append({"round": index + 1, "checked_at": datetime.now(timezone.utc).isoformat(),
                       "services": values})
        if index < 2:
            time.sleep(1)
    try:
        preflight = robot.json_http("/api/approach/preflight", 8080)
    except Exception as error:
        preflight = {"available": False, "audit_error": str(error)}
    # Sensors is fetched last, on the robot, to provide the common monotonic
    # anchor without interleaved SSH setup delays or the developer PC clock.
    try:
        bundle = robot.input_snapshots()
        input_values, input_errors = bundle["values"], bundle["errors"]
        sensors = input_values["sensors"]
    except Exception as error:
        sensors = {"available": False, "audit_error": str(error)}
        input_values = {"sound": {}, "vision": {}}
        input_errors = {"input_snapshots": str(error)}
    settings = {}
    for name, path in (("profile", _object(preflight.get("perception")).get("profile_path")),
                       ("config", "/userdata/developer/dashboard/config/dashboard.json")):
        try:
            if not isinstance(path, str) or not path:
                raise ValueError("runtime profile path unavailable")
            settings[name] = robot.json_file(path)
        except Exception as error:
            settings[name], input_errors[name] = {}, str(error)
    inputs = input_state(sensors, input_values["sound"], input_values["vision"],
                         settings["profile"], settings["config"], input_errors)
    services = {"schema": "m1-approach-runtime-audit/v1", "host": args.host,
                "identity": {"hostname": identity[0] if identity else None,
                             "robot_time": identity[1] if len(identity) > 1 else None,
                             "uname": identity[2] if len(identity) > 2 else None},
                "health_rounds": rounds, "processes": process_text.splitlines(),
                "listeners": port_text.splitlines(), "backups_and_release": backup_text.splitlines()}
    files = compare_files(robot)
    robot_state = slim_robot_state(rounds[-1]["services"]["dashboard"].get("payload", {}), preflight, sensors)
    for name, value in (("services.json", services), ("file-hashes.json", files),
                        ("robot-state.json", robot_state), ("input-state.json", inputs)):
        (output / name).write_text(json.dumps(value, ensure_ascii=False, indent=2,
                                               allow_nan=False) + "\n", encoding="utf-8")
    all_reachable = all(item["ok"] for round_ in rounds for item in round_["services"].values())
    def state_of(item):
        payload = item.get("payload") or {}
        return (item.get("ok"), payload.get("status", payload.get("state")))
    services_named = list(endpoints) + ["audio_agent"]
    status_consistent = all(state_of(rounds[0]["services"][name]) == state_of(round_["services"][name])
                            for name in services_named for round_ in rounds[1:])
    all_ready = all((round_["services"][name].get("payload") or {}).get("status") in ("ok", "ready", "healthy")
                    for round_ in rounds for name in ("audio", "localization", "dashboard"))
    all_ready = all_ready and all((round_["services"]["vision"].get("payload") or {}).get("status") in
                                  ("ok", "ready", "healthy") for round_ in rounds)
    all_ready = all_ready and all((round_["services"]["audio_agent"].get("payload") or {}).get("state") == "healthy"
                                  for round_ in rounds)
    comparisons = {kind: sum(item["comparison"] == kind for item in files["files"])
                   for kind in ("same", "different", "local_only", "robot_only", "missing_both")}
    report = (f"# Approach runtime audit\n\n- UTC: {stamp}\n- Robot: `{args.host}` / `{services['identity']['hostname']}`\n"
              f"- Three health rounds all reachable: `{str(all_reachable).lower()}`\n"
              f"- Health states consistent across rounds: `{str(status_consistent).lower()}`\n"
              f"- All services report ready/healthy: `{str(all_ready).lower()}`\n"
              f"- File comparison: `{json.dumps(comparisons, ensure_ascii=False)}`\n"
              "- Safety: read-only inspection only; no recording, calibration, head, or base action was initiated.\n\n"
              "See `services.json`, `file-hashes.json`, and `robot-state.json` for evidence. A `different` hash does not infer which side is newer.\n")
    (output / "report.md").write_text(report + input_state_markdown(inputs), encoding="utf-8")
    print(json.dumps({"output": str(output), "health_all_reachable": all_reachable,
                      "health_states_consistent": status_consistent, "all_services_ready": all_ready,
                      "comparisons": comparisons}, ensure_ascii=False, indent=2))
    return 0 if all_reachable else 2


if __name__ == "__main__":
    raise SystemExit(main())
