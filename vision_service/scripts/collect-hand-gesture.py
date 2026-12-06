#!/usr/bin/env python3
"""Collect labelled vendor gesture events for one short, user-run session."""

import json
import sys
import time
import urllib.request
from pathlib import Path

import rclpy
from rclpy.qos import qos_profile_sensor_data
from hardware.msg import HeadPosition
from std_msgs.msg import Int16MultiArray, Int32


PHASES = (
    ("rest", "双手自然放下，不做手势", 8),
    ("wave", "面向机器人，举起一只手左右挥动", 8),
    ("palm", "同一只手保持张掌不动", 8),
    ("ordinary_motion", "手放下，做一次普通抬手或整理衣服动作", 8),
)


def timestamp():
    return {"wall_unix_s": time.time(), "monotonic_s": time.monotonic()}


def visible_people():
    with urllib.request.urlopen(
        "http://127.0.0.1:8092/api/vision/detections/latest", timeout=2
    ) as response:
        payload = json.load(response)
    if payload.get("available") is not True or payload.get("stale") is True:
        return []
    return [item for item in (payload.get("result") or {}).get("detections", [])
            if item.get("label") == "person" and item.get("track_state") == "confirmed"]


def main():
    output = Path(sys.argv[1]).resolve()
    output.mkdir(parents=True, exist_ok=False)
    stream = (output / "events.jsonl").open("w", encoding="utf-8", buffering=1)
    rclpy.init()
    node = rclpy.create_node("hand_gesture_collection")
    enabled = False
    head_commanded = False
    head_feedback = {"pitch_deg": None, "at": 0.0}

    def write(record):
        stream.write(json.dumps({**timestamp(), **record}, ensure_ascii=False) + "\n")

    def on_result(message):
        write({"kind": "gesture_result", "value": int(message.data), "phase": phase[0]})

    phase = ("preflight", "", 0)
    def on_head(message):
        if len(message.data) >= 3:
            head_feedback.update(pitch_deg=float(message.data[2]) / 100,
                                 at=time.monotonic())

    result = node.create_subscription(
        Int32, "/vision/hand_gesture_result", on_result, qos_profile_sensor_data
    )
    head = node.create_subscription(
        HeadPosition, "/HardwareHeadPosition_topic", on_head, qos_profile_sensor_data
    )
    enable = node.create_publisher(Int32, "/vision/hand_gesture_enable", 10)
    disable = node.create_publisher(Int32, "/vision/hand_gesture_disable", 10)
    head_control = node.create_publisher(Int16MultiArray, "/ControlHeadMotion_topic", 10)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            rclpy.spin_once(node, timeout_sec=0.2)
            if enable.get_subscription_count() and head_control.get_subscription_count() and head_feedback["at"]:
                break
        else:
            raise RuntimeError("厂家手势接口或头部控制/反馈不可用；未开始采集")

        print("正在抬头并确认摄像头视角……", flush=True)
        head_control.publish(Int16MultiArray(data=[0, -250, 100, 100]))
        head_commanded = True
        write({"kind": "head_command", "target_yaw_deg": 0, "target_pitch_command_deg": -25})
        deadline = time.monotonic() + 6
        settled = 0
        while time.monotonic() < deadline:
            rclpy.spin_once(node, timeout_sec=0.1)
            pitch = head_feedback["pitch_deg"]
            if (time.monotonic() - head_feedback["at"] < 0.5
                    and pitch is not None and abs(pitch - 20.5) <= 2):
                settled += 1
                if settled >= 5:
                    break
            else:
                settled = 0
        else:
            raise RuntimeError(f"抬头后反馈未稳定在预期视角；pitch={head_feedback['pitch_deg']}，未开始采集")
        write({"kind": "head_ready", "feedback_pitch_deg": head_feedback["pitch_deg"]})

        (output / "manifest.json").write_text(
            json.dumps({
                "purpose": "验证厂家原生手势结果是否对应左右挥手",
                "source": "/vision/hand_gesture_result (std_msgs/msg/Int32)",
                "phases": [{"label": p, "instruction": i, "duration_s": s} for p, i, s in PHASES],
                "start": timestamp(),
                "image_or_audio_recorded": False,
            }, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("准备就绪：将采集手势类别数值与阶段时间，不录图像或声音。", flush=True)
        input("站在机器人摄像头前约 1.5 米、画面中央；准备好后按回车开始：")
        people = visible_people()
        if not people:
            raise RuntimeError("摄像头中未识别到人；未开始采集")
        print(f"摄像头识别到 {len(people)} 人；请确认挥手者处于画面中央。", flush=True)
        write({"kind": "person_visible", "count": len(people),
               "boxes_normalized": [person.get("bbox_normalized") for person in people]})
        for _ in range(3):
            enable.publish(Int32(data=1))
            rclpy.spin_once(node, timeout_sec=0.1)
        enabled = True
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not node.count_publishers("/vision/hand_gesture_result"):
            rclpy.spin_once(node, timeout_sec=0.1)
        if not node.count_publishers("/vision/hand_gesture_result"):
            raise RuntimeError("启用后仍未发现厂家手势结果发布者")
        for phase in PHASES:
            if (time.monotonic() - head_feedback["at"] > 0.5
                    or abs(head_feedback["pitch_deg"] - 20.5) > 2):
                raise RuntimeError("采集中头部偏离抬头视角，停止采集")
            print(f"\n[{phase[0]}] {phase[1]}，持续 {phase[2]} 秒。", flush=True)
            write({"kind": "phase_start", "phase": phase[0]})
            end = time.monotonic() + phase[2]
            while time.monotonic() < end:
                rclpy.spin_once(node, timeout_sec=min(0.1, max(0, end - time.monotonic())))
                if (time.monotonic() - head_feedback["at"] > 0.5
                        or abs(head_feedback["pitch_deg"] - 20.5) > 2):
                    raise RuntimeError("采集中头部偏离抬头视角，停止采集")
            write({"kind": "phase_end", "phase": phase[0]})
        print("采集完成。", flush=True)
    finally:
        if enabled:
            for _ in range(3):
                disable.publish(Int32(data=1))
                rclpy.spin_once(node, timeout_sec=0.1)
        if head_commanded:
            head_control.publish(Int16MultiArray(data=[0, 0, 100, 100]))
            write({"kind": "head_return_neutral", "target_yaw_deg": 0, "target_pitch_command_deg": 0})
            for _ in range(10):
                rclpy.spin_once(node, timeout_sec=0.1)
        node.destroy_subscription(result)
        node.destroy_subscription(head)
        node.destroy_node()
        rclpy.shutdown()
        stream.close()
        print(f"机器人端产物：{output}", flush=True)


if __name__ == "__main__":
    main()
