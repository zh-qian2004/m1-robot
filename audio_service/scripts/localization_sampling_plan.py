"""Reusable, device-independent geometry for localization collection plans.

Coordinates describe the effective emitting speaker relative to the microphone
array reference projected onto the floor. Distances in the existing verification
dataset are horizontal distances; height and slant distance are separate fields.
Nothing in this module connects to a robot, plays audio, or records a microphone.
"""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import re


SCHEMA = "m1-localization-sampling-plan/v1"
ORIGIN = "microphone_projection_at_area_center"
AXES = {"x": "robot_forward", "y": "robot_left"}
MAX_PLAN_BYTES = 1024 * 1024
_POINT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")


def _number(value, field, *, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} 必须是有限数字")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} 必须是有限数字")
    if minimum is not None and number < minimum:
        raise ValueError(f"{field} 不能小于 {minimum:g}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{field} 不能大于 {maximum:g}")
    return number


def _optional_height(value, field):
    return None if value is None else _number(value, field, minimum=.1, maximum=3)


def _text(value, field, *, optional=False, max_length=80):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > max_length:
        raise ValueError(f"{field} 必须为 1 到 {max_length} 个字符")
    return value.strip()


def _boolean(value, field):
    if not isinstance(value, bool):
        raise ValueError(f"{field} 必须是布尔值")
    return value


def normalize_plan(value):
    """Validate and copy a plan, recomputing all geometry from physical labels.

    Room/source height may be absent while planning; the collector must require
    those facts before recording. Normalizing an already normalized plan is
    idempotent, so a frozen plan can be checked again during session resume.
    """
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        raise ValueError(f"采样计划 schema 必须是 {SCHEMA}")
    plan = copy.deepcopy(value)
    if "dataset_role" in plan and plan["dataset_role"] not in ("verification_only", "development"):
        raise ValueError("dataset_role 必须是 verification_only 或 development")
    if plan.get("coordinate_frame", "base_link") != "base_link":
        raise ValueError("coordinate_frame 必须是 base_link")
    if plan.get("axes", AXES) != AXES:
        raise ValueError("坐标轴必须为 x 朝机器人前方、y 朝机器人左侧")
    plan["coordinate_frame"], plan["axes"] = "base_link", dict(AXES)

    area = plan.get("area")
    if not isinstance(area, dict):
        raise ValueError("采样计划必须提供 area.width_m 和 area.depth_m")
    width = _number(area.get("width_m"), "area.width_m")
    depth = _number(area.get("depth_m"), "area.depth_m")
    if width <= 0 or depth <= 0:
        raise ValueError("area 宽度和深度必须大于 0")
    if area.get("origin", ORIGIN) != ORIGIN:
        raise ValueError("area.origin 必须是麦克风参考点地面投影位于区域中心")
    area.update(width_m=width, depth_m=depth, origin=ORIGIN)

    plan["room_label"] = _text(plan.get("room_label"), "room_label", optional=True)
    plan["mic_height_m"] = _optional_height(plan.get("mic_height_m"), "mic_height_m")
    plan["source_height_m"] = _optional_height(plan.get("source_height_m"), "source_height_m")
    plan["mic_height_estimated"] = _boolean(
        plan.get("mic_height_estimated", True), "mic_height_estimated"
    )
    repeats = plan.get("repeats", 2)
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats not in (1, 2, 3):
        raise ValueError("repeats 必须为 1、2 或 3")
    plan["repeats"] = repeats
    plan["duration_seconds"] = _number(
        plan.get("duration_seconds", 5), "duration_seconds", minimum=2, maximum=12
    )
    plan["scope"] = _text(plan.get("scope", "near_field_grid"), "scope")
    playback = plan.get("playback", {})
    if not isinstance(playback, dict):
        raise ValueError("playback 必须是对象")
    playback["device"] = _text(playback.get("device", "computer_builtin"), "playback.device")
    channel = playback.get("channel", "left")
    if channel not in ("left", "right"):
        raise ValueError("playback.channel 必须是 left 或 right")
    playback["channel"] = channel
    playback["require_effective_single_source"] = _boolean(
        playback.get("require_effective_single_source", True),
        "playback.require_effective_single_source",
    )
    plan["playback"] = playback

    placement_mode = plan.get("placement_mode", "move_source")
    if placement_mode not in ("move_source", "rotate_robot_fixed_source"):
        raise ValueError("未知 placement_mode")
    fixed_source = None
    if placement_mode == "rotate_robot_fixed_source":
        if plan.get("dataset_role") != "development" or playback["device"] != "phone_file":
            raise ValueError("手动旋转计划必须显式使用 development 用途和 phone_file")
        source = plan.get("fixed_source_initial_frame_m")
        if not isinstance(source, dict):
            raise ValueError("手动旋转计划必须提供 fixed_source_initial_frame_m")
        fixed_source = {axis: _number(source.get(axis), f"fixed_source_initial_frame_m.{axis}")
                        for axis in ("x_m", "y_m")}
        if not .3 <= math.hypot(fixed_source["x_m"], fixed_source["y_m"]) <= 6:
            raise ValueError("固定手机的水平距离必须在 0.3 到 6 米")
        plan["fixed_source_initial_frame_m"] = fixed_source
    elif "fixed_source_initial_frame_m" in plan:
        raise ValueError("固定手机坐标只能用于手动旋转计划")

    points = plan.get("points")
    if not isinstance(points, list) or not 1 <= len(points) <= 100:
        raise ValueError("points 必须包含 1 到 100 个位置")
    identifiers, coordinates = set(), []
    for point in points:
        if not isinstance(point, dict):
            raise ValueError("points 每个位置必须是对象")
        label = point.get("id")
        if not isinstance(label, str) or not _POINT_ID.fullmatch(label):
            raise ValueError("位置 id 仅允许 ASCII 字母、数字、下划线和连字符，长度 1 到 64")
        if label in identifiers:
            raise ValueError(f"位置 id 重复：{label}")
        identifiers.add(label)
        x = _number(point.get("x_m"), f"{label}.x_m")
        y = _number(point.get("y_m"), f"{label}.y_m")
        if fixed_source is not None:
            yaw = _number(point.get("robot_yaw_deg"), f"{label}.robot_yaw_deg", minimum=-360, maximum=360)
            theta = math.radians(yaw)
            sx, sy = fixed_source["x_m"], fixed_source["y_m"]
            expected_x = math.cos(theta)*sx + math.sin(theta)*sy
            expected_y = -math.sin(theta)*sx + math.cos(theta)*sy
            if not (math.isclose(x,expected_x,rel_tol=0,abs_tol=1e-8)
                    and math.isclose(y,expected_y,rel_tol=0,abs_tol=1e-8)):
                raise ValueError(f"位置 {label} 的坐标与固定手机/机器人旋转角不一致")
            point["robot_yaw_deg"] = yaw
        elif "robot_yaw_deg" in point:
            raise ValueError("robot_yaw_deg 只能用于手动旋转计划")
        if abs(x) > depth / 2 + 1e-9 or abs(y) > width / 2 + 1e-9:
            raise ValueError(f"位置 {label} 超出区域边界")
        if any(math.isclose(x, px, rel_tol=0, abs_tol=1e-9)
               and math.isclose(y, py, rel_tol=0, abs_tol=1e-9) for px, py in coordinates):
            raise ValueError(f"位置 {label} 的坐标重复")
        coordinates.append((x, y))
        distance = math.hypot(x, y)
        if not .3 <= distance <= 6:
            raise ValueError(f"位置 {label} 的水平距离必须在 0.3 到 6 米")
        angle = (math.degrees(math.atan2(y, x)) + 180) % 360 - 180
        point.update(x_m=x, y_m=y, distance_m=distance, expected_azimuth_deg=angle)
        delta = None
        if plan["mic_height_m"] is not None and plan["source_height_m"] is not None:
            delta = plan["source_height_m"] - plan["mic_height_m"]
        point["height_difference_m"] = delta
        point["slant_distance_m"] = math.hypot(distance, delta) if delta is not None else None
        point["expected_elevation_deg"] = (
            math.degrees(math.atan2(delta, distance)) if delta is not None else None
        )
    return plan


def load_plan(path):
    """Read one bounded-size UTF-8 JSON plan and return normalized metadata."""
    path = Path(path)
    if path.stat().st_size > MAX_PLAN_BYTES:
        raise ValueError("采样计划文件超过 1 MiB")
    return normalize_plan(json.loads(path.read_text(encoding="utf-8-sig")))


def trials_from_plan(plan):
    """Return only explicitly listed points, not their angle/distance product."""
    return [(point["distance_m"], point["expected_azimuth_deg"], repeat)
            for point in plan["points"] for repeat in range(1, plan["repeats"] + 1)]


def point_for_trial(plan, distance, angle):
    """Resolve one trial's geometry; reject missing or ambiguous labels."""
    matches = [point for point in plan["points"]
               if point["distance_m"] == distance and point["expected_azimuth_deg"] == angle]
    if len(matches) != 1:
        raise ValueError("试验的距离/角度无法唯一对应计划位置")
    return copy.deepcopy(matches[0])


def format_plan(plan):
    """Human-readable placement preview; does not start playback or capture."""
    area = plan["area"]
    phone_center = plan.get("source_position_reference") == "phone_body_center_approximation"
    rotation = plan.get("placement_mode") == "rotate_robot_fixed_source"
    lines = [
        f"场地：宽 {area['width_m']:g} m × 深 {area['depth_m']:g} m；范围：{plan['scope']}",
        "原点：麦克风阵列参考点的地面投影，位于区域中心。",
        "x 正方向 = 机器人正前方；y 正方向 = 机器人左侧。",
        ("机器人朝向和头部保持固定；以手机机身中心近似标注声源位置。" if phone_center else
         "机器人朝向和头部保持固定；测量位置指有效发声单元，而非电脑中心。"),
        f"房间标签：{plan['room_label'] or '待提供'}",
    ]
    if rotation:
        source = plan["fixed_source_initial_frame_m"]
        lines[0] = f"手机固定、手动旋转机器人；范围：{plan['scope']}（不要求手机绕机器人移动）"
        lines[3] = "每段录音期间机器人不动；段间手动转整个机器人，头部相对机身保持不变。"
        lines.extend([
            f"手机固定在初始坐标 x={source['x_m']:g} m、y={source['y_m']:g} m，朝向和音量不变。",
            "旋转角相对初始朝向：从上往下看，向左/逆时针为正。",
            "每次转完，把背部麦克风声孔的地面投影对回同一个地面标记，保持直立。",
            "下表 x/y 是旋转后机器人视角的声源标签，不是让你移动手机；工具不会控制机器人电机。",
        ])
    height = plan["mic_height_m"]
    lines.append("麦克风参考高度：" + ("待提供" if height is None else
                 f"{height:g} m" + ("（估计值）" if plan["mic_height_estimated"] else "")))
    source_height = plan["source_height_m"]
    lines.append(("手机中心高度：" if phone_center else "有效发声单元高度：")
                 + ("待实测提供" if source_height is None else f"{source_height:g} m"))
    playback = plan["playback"]
    lines.append(f"播放设备：{playback['device']}；测试声道：{playback['channel']}")
    if playback["device"] == "computer_builtin":
        lines.append("电脑内置扬声器：先检查单侧播放实际只激活一侧；系统混音可能仍驱动多个单元。")
    lines.append("点位（坐标单位 cm；距离为地面水平距离）：")
    for point in plan["points"]:
        lines.append(
            f"  {point['id']}: " + (f"手动转到相对初始 {point['robot_yaw_deg']:+g}°；" if rotation else "")
            + f"x={point['x_m']*100:+g}, y={point['y_m']*100:+g}; "
            f"距离={point['distance_m']:.3f} m, 方位={point['expected_azimuth_deg']:+.3f}°"
        )
    lines.append(f"共 {len(plan['points'])} 个位置 × {plan['repeats']} 次 = "
                 f"{len(trials_from_plan(plan))} 段正样本，另有前后环境负样本各一段。")
    lines.append(f"每段正样本 {plan['duration_seconds']:g} 秒；物理摆位确认后才开始。")
    lines.append("仅覆盖上述位置、高度和设备；不据此宣称远场或完整 360° 准确率。")
    return "\n".join(lines)
