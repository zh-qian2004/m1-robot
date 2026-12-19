#!/usr/bin/env python3
"""Save a short input/output point-cloud trace on the next native PathFailed."""

import argparse
import base64
from collections import deque
import gzip
import json
from pathlib import Path
import time


RAW_TOPIC = "/tof_selected"
FUSED_TOPIC = "/audio_track/stacked_scans"
POLAR_TOPIC = "/audio_track/polar_target"
DEFAULT_LOG = Path("/userdata/log/audio_track_log/audio_track.log")
MAX_BYTES = 12 * 1024 * 1024


class TraceWindow:
    def __init__(self, seconds):
        self.span_ns = int(seconds * 1e9)
        self.records = deque()
        self.bytes = 0

    def append(self, record, payload=b""):
        self.bytes += len(payload)
        cutoff = record["received_mono_ns"] - self.span_ns
        self.records.append((record, payload))
        while (self.bytes > MAX_BYTES or len(self.records) > 800
               or self.records[0][0]["received_mono_ns"] < cutoff):
            _, discarded = self.records.popleft()
            self.bytes -= len(discarded)

    def save(self, output, failure):
        with output.open("xb") as destination, gzip.GzipFile(fileobj=destination, mode="wb") as stream:
            write = lambda item: stream.write((json.dumps(item, separators=(",", ":")) + "\n").encode())
            write({"schema": 1, "event": "PathFailed", "planner_log": failure})
            for metadata, payload in self.records:
                if payload:
                    metadata = dict(metadata, data_b64=base64.b64encode(payload).decode("ascii"))
                write(metadata)


class LogTail:
    def __init__(self, path):
        self.path = path
        self.stream = path.open("rb")
        self.inode = path.stat().st_ino
        self.stream.seek(0, 2)

    def close(self):
        self.stream.close()

    def next_failure(self):
        stat = self.path.stat()
        if stat.st_ino != self.inode:
            self.close()
            self.stream = self.path.open("rb")
            self.inode = stat.st_ino
        elif stat.st_size < self.stream.tell():
            self.stream.seek(0)
        for line in self.stream:
            if b"[triggerPathFailRecovery]" in line and b"PathFailed" in line:
                return line.decode(errors="replace").rstrip()
        return None


def stamp(message):
    return message.header.stamp.sec * 10**9 + message.header.stamp.nanosec


def record(output, duration, before, after, planner_log):
    import rclpy
    from rclpy.qos import qos_profile_sensor_data
    from sensor_msgs.msg import PointCloud2
    from std_msgs.msg import String
    from tf2_msgs.msg import TFMessage

    window = TraceWindow(before + after)
    tail = LogTail(planner_log)
    rclpy.init()
    node = rclpy.create_node("fullplan_path_failure_capture")

    def received(topic, **fields):
        return {"topic": topic, "received_mono_ns": time.monotonic_ns(),
                "received_wall_ns": time.time_ns(), **fields}

    def cloud(message, topic):
        window.append(received(
            topic, stamp_ns=stamp(message), frame=message.header.frame_id,
            width=message.width, height=message.height, point_step=message.point_step,
            row_step=message.row_step, big_endian=message.is_bigendian,
            fields=[(field.name, field.offset, field.datatype, field.count) for field in message.fields],
        ), bytes(message.data))

    def transforms(message):
        for transform in message.transforms:
            if (transform.header.frame_id.lstrip("/"), transform.child_frame_id.lstrip("/")) != (
                "odom_combined", "base_link"
            ):
                continue
            p, q = transform.transform.translation, transform.transform.rotation
            window.append(received("/tf", stamp_ns=stamp(transform),
                                   xyz=[p.x, p.y, p.z], xyzw=[q.x, q.y, q.z]))

    node.create_subscription(PointCloud2, RAW_TOPIC, lambda m: cloud(m, RAW_TOPIC), qos_profile_sensor_data)
    node.create_subscription(PointCloud2, FUSED_TOPIC, lambda m: cloud(m, FUSED_TOPIC), qos_profile_sensor_data)
    node.create_subscription(TFMessage, "/tf", transforms, qos_profile_sensor_data)
    node.create_subscription(String, POLAR_TOPIC,
                             lambda m: window.append(received(POLAR_TOPIC, raw=m.data)),
                             qos_profile_sensor_data)

    print(f"Listening for PathFailed for at most {duration:g}s", flush=True)
    deadline = time.monotonic() + duration
    poll_at = 0.
    failure = None
    try:
        while time.monotonic() < deadline:
            rclpy.spin_once(node, timeout_sec=0.05)
            now = time.monotonic()
            if failure is None and now >= poll_at:
                poll_at = now + .10
                failure = tail.next_failure()
                if failure is not None:
                    deadline = now + after
                    window.append(received("planner_log", text=failure))
        if failure is None:
            print("No PathFailed observed", flush=True)
            return
        window.save(output, failure)
        print(f"Saved {len(window.records)} records to {output}", flush=True)
    finally:
        tail.close()
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seconds", type=float, default=180)
    parser.add_argument("--before", type=float, default=4)
    parser.add_argument("--after", type=float, default=.5)
    parser.add_argument("--planner-log", type=Path, default=DEFAULT_LOG)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 600 or not 1 <= args.before <= 10 or not 0 <= args.after <= 2:
        parser.error("Use a 1–600s session, 1–10s pre-window and 0–2s post-window")
    if args.output.exists():
        parser.error("The output already exists")
    record(args.output, args.seconds, args.before, args.after, args.planner_log)
