#!/usr/bin/env python3
"""Configure the vendor's persistent approach distance; never start motion.

The vendor binary loads these settings during node construction. ROS parameter
service success alone is not a reload. Apply writes a reversible YAML change;
restart audio_track_main separately, then verify a new PID AND ROS readback.
Even successful reload verification is not a physical arrival test.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time

DEFAULT_CONFIG = "/app/joyin/bin/audio_track/install/audio_track/share/audio_track/config/planner_params.yaml"
KEYS = ("follow_distance_", "stop_hold_distance_threshold_",
        "enable_head_buffer_stop_", "head_buffer_stop_thresh_")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_fields(data, section_name="data_source", keys=KEYS):
    """Locate the vendor data_source block without reformatting unrelated YAML."""
    text = data.decode("utf-8")
    sections = list(re.finditer(r"(?m)^( +)" + re.escape(section_name)
                               + r":[ \t]*(?:#[^\r\n]*)?\r?$", text))
    if len(sections) != 1:
        raise ValueError("expected exactly one " + section_name + " section")
    section = sections[0]
    indent = len(section.group(1))
    end = len(text)
    for line in re.finditer(r"(?m)^( *)([^ #\r\n][^\r\n]*)(?:\r?\n|$)", text[section.end():]):
        if len(line.group(1)) <= indent:
            end = section.end() + line.start()
            break
    block = text[section.end():end]
    fields = {}
    for key in keys:
        matches = list(re.finditer(r"(?m)^( +)" + re.escape(key)
                                  + r":[ \t]*([^#\r\n]*?)([ \t]*(?:#[^\r\n]*)?)(?:\r?$)", block))
        if len(matches) != 1 or len(matches[0].group(1)) <= indent:
            raise ValueError("expected exactly one " + section_name + "." + key)
        match = matches[0]
        raw = match.group(2).strip()
        if key == "enable_head_buffer_stop_":
            if raw not in ("true", "false"):
                raise ValueError("head buffer flag must be a YAML boolean")
            value = raw == "true"
        elif key in ("head_buffer_stop_thresh_", "startup_head_pitch_cmd_"):
            value = int(raw)
        else:
            value = float(raw)
            if not math.isfinite(value) or value <= 0:
                raise ValueError("invalid vendor distance: " + key)
        fields[key] = {"value": value,
                       "span": (section.end() + match.start(2), section.end() + match.end(2))}
    return text, fields


def prepare(data, distance, head_pitch=None):
    if not math.isfinite(distance) or distance <= 0:
        raise ValueError("distance must be positive and finite")
    text, fields = read_fields(data)
    before = {key: field["value"] for key, field in fields.items()}
    # follow_min/max_radius constrain robot-centred local waypoint candidates,
    # not the person-distance StopHold trigger; preserve those planner settings.
    expected = dict(before, follow_distance_=float(distance),
                    stop_hold_distance_threshold_=float(distance), enable_head_buffer_stop_=False)
    changes = []
    replacements = []
    for key in KEYS:
        if expected[key] != before[key]:
            changes.append({"parameter": "data_source." + key, "before": before[key], "after": expected[key]})
            value = "false" if expected[key] is False else str(expected[key])
            replacements.append((*fields[key]["span"], value))
    for start, end, value in sorted(replacements, reverse=True):
        text = text[:start] + value + text[end:]
    candidate = text.encode("utf-8")
    # Catch any accidental scope/format problem before touching the live file.
    assert {key: field["value"] for key, field in read_fields(candidate)[1].items()} == expected
    expected_parameters = {"data_source." + key: value for key, value in expected.items()}
    if head_pitch is not None:
        if type(head_pitch) is not int or not -3276 <= head_pitch <= 3276:
            raise ValueError("head pitch must be integer degrees representable after int16 x10 encoding")
        # Manufacturer as_int() -> signed int16 degrees -> topic int16 x10.
        # These are command coordinates, not raw hardware pitch feedback.
        for section_name in ("head_only", "head_plan"):
            text, fields = read_fields(candidate, section_name, ("startup_head_pitch_cmd_",))
            field = fields["startup_head_pitch_cmd_"]
            name = section_name + ".startup_head_pitch_cmd_"
            expected_parameters[name] = head_pitch
            if field["value"] != head_pitch:
                start, end = field["span"]
                text = text[:start] + str(head_pitch) + text[end:]
                changes.append({"parameter": name, "before": field["value"], "after": head_pitch})
                candidate = text.encode("utf-8")
    return candidate, changes, expected_parameters


def process_snapshot(config, proc_root=Path("/proc")):
    records = []
    if not proc_root.is_dir():
        return records
    for directory in proc_root.iterdir():
        if not directory.name.isdigit():
            continue
        try:
            args = (directory / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
            if not args or Path(args[0]).name != "audio_track_main":
                continue
            param_paths = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--params-file"]
            if Path(config) not in (Path(path) for path in param_paths):
                continue
            proc_stat = (directory / "stat").read_text().rsplit(")", 1)[1].split()
            records.append({"pid": int(directory.name), "start_ticks": int(proc_stat[19]), "argv": args})
        except (OSError, UnicodeError, ValueError, IndexError):
            continue
    return sorted(records, key=lambda item: item["pid"])


def atomic_replace(path, data):
    current_stat = path.stat()
    descriptor, temporary_name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, stat.S_IMODE(current_stat.st_mode))
        if hasattr(os, "chown"):
            os.chown(temporary, current_stat.st_uid, current_stat.st_gid)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def apply(config, receipt_path, distance, expected_sha256, head_pitch=None):
    config = config.resolve()
    original = config.read_bytes()
    if sha256(original) != expected_sha256:
        raise ValueError("config changed since plan; run plan again")
    candidate, changes, expected = prepare(original, distance, head_pitch)
    receipt = {"schema_version": 1, "operation": "vendor_approach_config",
               "created_utc": datetime.now(timezone.utc).isoformat(), "config": str(config),
               "before_sha256": sha256(original), "after_sha256": sha256(candidate),
               "backup_base64": base64.b64encode(original).decode("ascii"),
               "changes": changes, "expected_parameters": expected,
               "processes_before": process_snapshot(config)}
    # Exclusive create: never overwrite the only copy of a previous backup.
    with receipt_path.open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    if config.read_bytes() != original:
        raise ValueError("config changed while preparing backup; no change applied")
    atomic_replace(config, candidate)
    return {"config_written": config.read_bytes() == candidate, "receipt": str(receipt_path),
            "changes": changes, "requires_process_restart": True,
            "runtime_reload_verified": False, "physical_arrival_verified": False}


def load_receipt(path):
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if receipt.get("schema_version") != 1 or receipt.get("operation") != "vendor_approach_config":
        raise ValueError("not a vendor approach configuration receipt")
    backup = base64.b64decode(receipt["backup_base64"], validate=True)
    if sha256(backup) != receipt["before_sha256"]:
        raise ValueError("backup checksum mismatch")
    return receipt, backup


def rollback(receipt_path):
    receipt, backup = load_receipt(receipt_path)
    config = Path(receipt["config"])
    current_hash = sha256(config.read_bytes())
    if current_hash not in (receipt["after_sha256"], receipt["before_sha256"]):
        raise ValueError("config changed after apply; refusing to overwrite newer edits")
    if current_hash != receipt["before_sha256"]:
        atomic_replace(config, backup)
    return {"config_restored": config.read_bytes() == backup, "requires_process_restart": True,
            "runtime_reload_verified": False, "physical_arrival_verified": False}


def read_ros_parameters(names, timeout):
    import rclpy
    from rcl_interfaces.srv import GetParameters
    from rclpy.context import Context
    from rclpy.executors import SingleThreadedExecutor

    context = Context()
    rclpy.init(context=context)
    node = rclpy.create_node("verify_vendor_approach_config", context=context)
    executor = SingleThreadedExecutor(context=context)
    executor.add_node(node)
    try:
        client = node.create_client(GetParameters, "/audio_track_node/get_parameters")
        if not client.wait_for_service(timeout_sec=timeout):
            raise TimeoutError("vendor parameter service unavailable")
        request = GetParameters.Request()
        request.names = list(names)
        future = client.call_async(request)
        deadline = time.monotonic() + timeout
        while not future.done() and time.monotonic() < deadline:
            executor.spin_once(timeout_sec=min(.1, max(0, deadline - time.monotonic())))
        if not future.done():
            future.cancel()
            raise TimeoutError("vendor parameter read timed out")
        values = future.result().values
        fields = {1: "bool_value", 2: "integer_value", 3: "double_value"}
        return {name: getattr(value, fields[value.type]) if value.type in fields else None
                for name, value in zip(names, values)}
    finally:
        executor.shutdown()
        node.destroy_node()
        context.shutdown()


def verification(receipt, file_bytes, processes, actual_parameters):
    before = receipt["processes_before"]
    fresh = (len(before) == len(processes) == 1
             and before[0]["pid"] != processes[0]["pid"]
             and before[0]["start_ticks"] != processes[0]["start_ticks"])
    disk_matches = sha256(file_bytes) == receipt["after_sha256"]
    expected = receipt["expected_parameters"]
    store_matches = all(name in actual_parameters and type(actual_parameters[name]) is type(value)
                        and actual_parameters[name] == value for name, value in expected.items())
    return {"config_matches": disk_matches, "new_process_verified": fresh,
            "processes_before": before, "processes_after": processes,
            "expected_parameters": expected, "actual_parameters": actual_parameters,
            "ros_parameter_store_matches": store_matches,
            "runtime_reload_verified": disk_matches and fresh and store_matches,
            "runtime_reload_basis": "new audio_track_main process with original params-file and matching ROS parameters",
            "module_behavior_verified": False, "physical_arrival_verified": False,
            "remaining_evidence": ("FullPlan module logs must show head_buffer_stop disabled and TooClose "
                                   f"D={expected['data_source.stop_hold_distance_threshold_']:.2f}; "
                                   "physical arrival still needs an end-to-end run")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("plan", "apply", "rollback", "verify"))
    parser.add_argument("--config", type=Path, default=Path(DEFAULT_CONFIG))
    parser.add_argument("--distance", type=float, default=.3)
    parser.add_argument("--head-pitch", type=int, default=None,
                        help="optional integer command degrees for BOTH vendor head profiles; leaves yaw PID and realignment thresholds unchanged")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--expect-sha256")
    parser.add_argument("--timeout", type=float, default=3.)
    args = parser.parse_args()
    if args.operation != "plan" and args.receipt is None:
        parser.error("--receipt is required")
    if args.operation == "apply" and not args.expect_sha256:
        parser.error("apply requires --expect-sha256 from plan")
    try:
        if args.operation == "plan":
            original = args.config.read_bytes()
            candidate, changes, expected = prepare(original, args.distance, args.head_pitch)
            result = {"config": str(args.config.resolve()), "before_sha256": sha256(original),
                      "after_sha256": sha256(candidate), "changes": changes, "expected_parameters": expected,
                      "processes_before": process_snapshot(args.config.resolve()),
                      "requires_process_restart": True, "runtime_reload_verified": False}
        elif args.operation == "apply":
            result = apply(args.config, args.receipt, args.distance, args.expect_sha256, args.head_pitch)
        elif args.operation == "rollback":
            result = rollback(args.receipt)
        else:
            receipt, _ = load_receipt(args.receipt)
            config = Path(receipt["config"])
            result = verification(receipt, config.read_bytes(), process_snapshot(config),
                                  read_ros_parameters(receipt["expected_parameters"], args.timeout))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if args.operation != "verify" or result["runtime_reload_verified"] else 2
    except Exception as error:
        print(json.dumps({"error": str(error), "runtime_reload_verified": False}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
