#!/usr/bin/env python3
"""Reusable, placement-confirmed localization dataset collector.

The collector never starts recording before an explicit confirmation.  It
defaults to verification-only WAV files. Explicit development sessions use a
separate index/schema and cannot be resumed as verification. No model is trained,
committed or switched by this collector.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HERE = Path(__file__).resolve().parent
STEERING = _load("m1_verification_recording_helpers", HERE / "collect-localization-steering.py")
GEOMETRY = STEERING.GEOMETRY
CLI = STEERING.CLI
PLAN = _load("m1_localization_sampling_plan", HERE / "localization_sampling_plan.py")
PLAYBACK = _load("m1_localization_playback", HERE / "localization_playback.py")

ROLES = {
    "verification_only": ("m1-localization-independent-verification/v1",
                          "independent_localization_verification", "verification-dataset.json", False),
    "development": ("m1-localization-development/v1",
                    "localization_development", "development-dataset.json", True),
}


def role_spec(role):
    if not isinstance(role, str) or role not in ROLES:
        raise CLI.CalibrationError("数据用途必须是 verification_only 或 development。")
    return ROLES[role]


def parse_csv_numbers(value, *, name, minimum, maximum, min_count=1):
    try:
        values = [float(part.strip()) for part in value.split(",") if part.strip()]
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"{name}必须是逗号分隔的数字") from error
    if len(values) < min_count or len({round(item, 6) for item in values}) != len(values):
        raise argparse.ArgumentTypeError(f"{name}至少需要 {min_count} 个不重复值")
    if any(not math.isfinite(item) or item < minimum or item > maximum for item in values):
        raise argparse.ArgumentTypeError(f"{name}范围必须在 {minimum:g} 到 {maximum:g}")
    return values


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def fixed_version(client):
    identity, model = CLI.VerificationWizard.fingerprint(client.get("/api/audio/localization"))
    return {"identity": identity, "active_model": model}


def ensure_version(client, frozen):
    current = fixed_version(client)
    if current["identity"] != frozen["identity"]:
        raise CLI.CalibrationError("验收期间模型、噪声参考、处理版本或运行策略发生变化；已停止混合统计。")


def document(session, frozen, accepted, *, room, source_height, angles, distances, repeats, completed,
             sampling_plan=None, mic_height=None, playback_channel="mono", source_description=None):
    config = getattr(session, "manifest", {}).get("config", {})
    supplied_signal = config.get("signal_kind") == "provided_wav"
    role = config.get("dataset_role", "verification_only")
    schema, _, _, training_allowed = role_spec(role)
    return {
        "schema": schema,
        "completed": bool(completed),
        "dataset_role": role,
        "training_allowed": training_allowed,
        "coordinate_frame": "base_link",
        "ground_truth_origin": "operator_array_reference_ground_projection",
        "base_link_translation_verified": False,
        "sample_rate": 16000,
        "channels": 6,
        "channel_indices": [0, 2, 3],
        "channel_mapping": ["rear", "left_shoulder", "right_shoulder"],
        "signal": {"kind": "provided_wav" if supplied_signal else "external_band_limited_noise",
                   "band_hz": None if supplied_signal else [400, 3800]},
        "room_label": room,
        "source_height_m": source_height,
        "microphone_height_m": mic_height,
        "distance_definition": "horizontal_from_array_reference_ground_projection",
        "sampling_plan": sampling_plan,
        "evaluation_scope": sampling_plan.get("scope") if sampling_plan else "planned_angles_and_distances",
        "source_description": source_description,
        "source_position_reference": sampling_plan.get("source_position_reference") if sampling_plan else None,
        "source_extent_measured": sampling_plan.get("source_extent_measured") if sampling_plan else None,
        "playback_channel": playback_channel,
        "playback_mode": config.get("playback_mode", "local"),
        "playback_monitoring": config.get("playback_monitoring", "local_process"),
        "single_source_confirmed": getattr(session, "manifest", {}).get("config", {}).get("single_source_confirmed", False),
        "playback_signal": getattr(session, "manifest", {}).get("config", {}).get("playback_signal"),
        "planned_angles_deg": angles,
        "planned_distances_m": distances,
        "repeats": repeats,
        "fixed_version": frozen,
        "recordings": accepted,
        "limitations": [
            "Only independently confirmed recordings are included; withdrawn files remain outside this index.",
            "This collector does not train, commit, deploy, or activate any model.",
            "Room label and physical ground truth are operator-provided and must be reviewed before claiming accuracy.",
        ] + (list(sampling_plan.get("limitations", [])) if sampling_plan else []),
    }


def write_document(session, frozen, accepted, **metadata):
    role = getattr(session, "manifest", {}).get("config", {}).get("dataset_role", "verification_only")
    path = session.path / role_spec(role)[2]
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(document(session, frozen, accepted, **metadata),
                                    ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)
    return path


def recording_key(item):
    if item.get("kind") == "negative":
        phase = item.get("negative_phase") or Path(str(item.get("wav_path") or "")).stem
        return ("negative", str(phase))
    if item.get("kind") == "positive":
        return ("positive", float(item.get("distance_m")),
                float(item.get("expected_azimuth_deg")), int(item.get("repeat")))
    raise CLI.CalibrationError("验收索引包含未知录音类型。")


def planned_trials(angles, distances, repeats):
    return [(float(distance), float(angle), repeat)
            for distance in distances for angle in angles for repeat in range(1, repeats + 1)]


def session_trials(args):
    if args.sampling_plan:
        return PLAN.trials_from_plan(args.sampling_plan)
    return planned_trials(args.angles, args.distances, args.repeats)


def placement_metadata(args, distance, angle):
    if not args.sampling_plan:
        return {}
    point = PLAN.point_for_trial(args.sampling_plan, distance, angle)
    result = {"point_id": point["id"], "source_x_m": point["x_m"], "source_y_m": point["y_m"],
              "microphone_height_m": args.mic_height_m,
              "microphone_height_estimated": args.sampling_plan.get("mic_height_estimated", False),
              "distance_definition": "horizontal_from_array_reference_ground_projection"}
    if args.mic_height_m is not None:
        dz = args.source_height_m - args.mic_height_m
        result.update(slant_distance_m=math.hypot(distance, dz),
                      expected_elevation_deg=math.degrees(math.atan2(dz, distance)))
    if args.sampling_plan.get("placement_mode") == "rotate_robot_fixed_source":
        result.update(placement_mode="rotate_robot_fixed_source", robot_yaw_deg=point["robot_yaw_deg"],
                      fixed_source_initial_frame_m=dict(args.sampling_plan["fixed_source_initial_frame_m"]),
                      yaw_reference="initial_robot_orientation; positive counterclockwise from above",
                      reference_position_requirement="rear acoustic-port ground projection stays on the marked origin")
    return result


def placement_instruction(args, distance, angle):
    """Describe one physical operation; never command robot movement."""
    point = placement_metadata(args, distance, angle)
    if point.get("placement_mode") == "rotate_robot_fixed_source":
        yaw = point["robot_yaw_deg"]
        shortest = (yaw+180)%360-180
        fixed = point["fixed_source_initial_frame_m"]
        initially_front = fixed["x_m"] > 0 and abs(fixed["y_m"]) < 1e-8
        if abs(shortest) < 1e-8:
            turn = "回到初始正面朝向手机的方向" if initially_front else "回到初始朝向"
        elif abs(abs(shortest)-180) < 1e-8:
            turn = "相对初始转 180°" + ("，背面对着手机" if initially_front else "")
        else:
            turn = f"相对初始向{'左' if shortest>0 else '右'}转 {abs(shortest):g}°"
        return (f"手机保持原位、高 {args.source_height_m:g} 米，朝向和音量不变；手动将整个机器人{turn}。"
                f"背部麦克风地面投影对回原标记，保持直立，头部相对机身不变；"
                f"手机此时位于机器人 {angle:+g}°（{GEOMETRY.angle_description(angle)}），水平距离 {distance:g} 米；")
    position = (f"坐标 {point['point_id']}: x={point['source_x_m']:+.3f} 米（朝前）、"
                f"y={point['source_y_m']:+.3f} 米（朝左）；" if point else "")
    source_reference = ("手机机身中心（近似声源位置）" if args.sampling_plan
                        and args.sampling_plan.get("source_position_reference") == "phone_body_center_approximation"
                        else "扬声器发声区域中心")
    return (f"{position}将{source_reference}放在 {angle:+g}°（{GEOMETRY.angle_description(angle)}）、"
            f"距离 {distance:g} 米、高 {args.source_height_m:g} 米；保持发声设备朝向和音量固定；")


def next_artifact(session, phase):
    """Keep interrupted/unaccepted recordings; never reuse their filenames."""
    candidate = session.path / f"{phase}.wav"
    attempt = 1
    while candidate.exists() or candidate.with_suffix(".wav.part").exists():
        attempt += 1
        candidate = session.path / f"{phase}__attempt{attempt:02d}.wav"
    return candidate


def resume_session(path, args):
    session_path = Path(path).expanduser().resolve()
    manifest_path = session_path / "manifest.json"
    indexes = [session_path / spec[2] for spec in ROLES.values() if (session_path / spec[2]).is_file()]
    if not session_path.is_dir() or not manifest_path.is_file() or len(indexes) != 1:
        raise CLI.CalibrationError("续采目录必须有 manifest.json 和唯一的数据用途索引。")
    dataset_path = indexes[0]
    if manifest_path.stat().st_size > 2 * 1024 * 1024 or dataset_path.stat().st_size > 2 * 1024 * 1024:
        raise CLI.CalibrationError("续采索引文件异常过大。")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    config = manifest.get("config") or {}
    role = dataset.get("dataset_role")
    schema, mode, filename, training_allowed = role_spec(role)
    if args.dataset_role is not None and args.dataset_role != role:
        raise CLI.CalibrationError("不能在续采时更改数据用途；开发数据不能改为验收数据。")
    if (manifest.get("schema") != "m1-localization-session/v1"
            or manifest.get("mode") != mode or config.get("mode", mode) != mode
            or dataset.get("schema") != schema or dataset_path.name != filename
            or config.get("dataset_role", "verification_only") != role
            or config.get("training_allowed", False) is not training_allowed):
        raise CLI.CalibrationError("续采 manifest、schema 与数据用途不一致。")
    if dataset.get("completed") is True:
        raise CLI.CalibrationError("该采集会话已经完成，无需续采。")
    if dataset.get("training_allowed") is not training_allowed:
        raise CLI.CalibrationError("续采索引不满足训练/验收隔离要求。")
    args.dataset_role = role

    saved_plan = config.get("sampling_plan")
    if saved_plan is not None:
        saved_plan = PLAN.normalize_plan(saved_plan)
        if saved_plan.get("dataset_role", role) != role:
            raise CLI.CalibrationError("续采计划与会话的数据用途不一致。")
        if dataset.get("sampling_plan") != saved_plan:
            raise CLI.CalibrationError("续采计划与数据索引不一致。")
        if args.sampling_plan is not None and args.sampling_plan != saved_plan:
            raise CLI.CalibrationError("续采坐标计划必须与原会话一致。")
    elif args.sampling_plan is not None:
        raise CLI.CalibrationError("旧会话不能在续采时更换为坐标计划。")
    for supplied, original, label in (
            (args.mic_height_m, config.get("mic_height_m"), "麦克风高度"),
            (args.playback_channel, config.get("playback_channel", "mono"), "播放通道"),
            (args.source_description, config.get("source_description"), "发声设备说明")):
        if supplied is not None and supplied != original:
            raise CLI.CalibrationError(f"续采{label}必须与原会话一致。")
    args.sampling_plan = saved_plan
    args.mic_height_m = config.get("mic_height_m")
    args.playback_channel = config.get("playback_channel", "mono")
    args.source_description = config.get("source_description")
    saved_mode = config.get("playback_mode", "local")
    if saved_mode not in ("local", "external_manual") or dataset.get("playback_mode", "local") != saved_mode:
        raise CLI.CalibrationError("续采播放方式与数据索引不一致。")
    if saved_mode == "local" and args.external_playback:
        raise CLI.CalibrationError("不能将电脑播放的旧会话续采为手机声源；请新建手机会话。")
    args.external_playback = saved_mode == "external_manual"
    args.single_source_confirmed = config.get("single_source_confirmed", False)
    if (saved_plan and saved_plan["playback"].get("require_effective_single_source")
            and (args.single_source_confirmed is not True or dataset.get("single_source_confirmed") is not True)):
        raise CLI.CalibrationError("续采缺少原始单一发声区域确认。")

    metadata = {
        "room": str(config.get("room_label") or dataset.get("room_label") or "").strip(),
        "source_height": float(config.get("source_height_m", dataset.get("source_height_m"))),
        "angles": [float(value) for value in config.get("angles") or dataset.get("planned_angles_deg") or []],
        "distances": [float(value) for value in config.get("distances") or dataset.get("planned_distances_m") or []],
        "repeats": int(config.get("repeats", dataset.get("repeats", 0))),
    }
    duration = float(config.get("duration_seconds", -1))
    if not metadata["room"] or not metadata["angles"] or not metadata["distances"] or metadata["repeats"] < 1:
        raise CLI.CalibrationError("续采会话缺少原始物理计划。")
    overrides = ((args.room_label, metadata["room"], "房间标签"),
                 (args.source_height_m, metadata["source_height"], "声源高度"),
                 (args.angles, metadata["angles"], "角度计划"),
                 (args.distances, metadata["distances"], "距离计划"),
                 (args.repeats, metadata["repeats"], "重复次数"),
                 (args.duration, duration, "录音时长"))
    for supplied, original, label in overrides:
        if supplied is not None and supplied != original:
            raise CLI.CalibrationError(f"续采{label}必须与原会话一致。")

    args.room_label, args.source_height_m = metadata["room"], metadata["source_height"]
    args.angles, args.distances = metadata["angles"], metadata["distances"]
    args.repeats, args.duration = metadata["repeats"], duration
    signal_name = Path(str(config.get("signal_file") or "")).name
    signal_path = session_path / signal_name
    if not signal_name or not signal_path.is_file():
        raise CLI.CalibrationError("续采目录缺少原始验收播放信号。")
    signal_path = PLAYBACK.validate_playback_file(signal_path, args.playback_channel,
                                                 args.duration + (5 if args.external_playback else 3))
    if config.get("signal_sha256") and sha256(signal_path) != config["signal_sha256"]:
        raise CLI.CalibrationError("续采播放信号哈希已变化。")

    accepted, seen = [], set()
    valid_trials = set(session_trials(args))
    for item in dataset.get("recordings") or []:
        if item.get("included") is not True:
            raise CLI.CalibrationError("续采索引包含未确认录音。")
        raw_name = str(item.get("wav_path") or "")
        wav_name = Path(raw_name).name
        wav_path = session_path / wav_name
        if not wav_name or raw_name != wav_name or not wav_path.is_file() or sha256(wav_path) != item.get("sha256"):
            raise CLI.CalibrationError("续采录音缺失、路径越界或哈希已变化。")
        key = recording_key(item)
        if key in seen:
            raise CLI.CalibrationError("续采索引包含重复物理标签。")
        if key[0] == "positive" and key[1:] not in valid_trials:
            raise CLI.CalibrationError("续采索引包含计划外的正样本。")
        if key[0] == "positive" and saved_plan:
            expected = placement_metadata(args, key[1], key[2])
            if any(item.get(name) != value for name, value in expected.items()):
                raise CLI.CalibrationError("续采物理坐标标签与冻结计划不一致。")
        if key[0] == "negative" and key[1] not in ("ambient_pre", "ambient_post"):
            raise CLI.CalibrationError("续采索引包含计划外的负样本。")
        seen.add(key)
        accepted.append(item)

    frozen = dataset.get("fixed_version")
    if not isinstance(frozen, dict) or not isinstance(frozen.get("identity"), dict):
        raise CLI.CalibrationError("续采索引缺少固定运行版本。")
    session = object.__new__(CLI.SessionLog)
    session.utc_now = lambda: datetime.now(timezone.utc)
    session.path, session.current_label, session.manifest = session_path, None, manifest
    previous_status = manifest.get("status")
    for key in ("exit_code", "finished_at", "error"):
        manifest.pop(key, None)
    manifest["status"] = "running"
    session.write_manifest()
    session.record("independent_verification_resumed", previous_status=previous_status,
                   accepted_recordings=len(accepted))
    return session, frozen, accepted, signal_path


def existing_attempts(session, trials):
    attempts = {}
    for distance, angle, repeat in trials:
        base = f"verify_d{distance:g}_a{angle:+g}_r{repeat:02d}".replace(".", "p").replace("+", "p").replace("-", "m")
        maximum = 0
        for path in session.path.glob(base + "*.wav"):
            suffix = path.stem[len(base):]
            if suffix == "":
                maximum = max(maximum, 1)
            elif suffix.startswith("__attempt") and suffix[9:].isdigit():
                maximum = max(maximum, int(suffix[9:]))
        attempts[(distance, angle, repeat)] = maximum
    return attempts


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="可复用声源定位采集；默认独立验收，开发数据需显式选择用途。")
    parser.add_argument("--dataset-role", choices=tuple(ROLES),
                        help="默认 verification_only；development 仅用于开发诊断/标定，不能作为独立验收")
    parser.add_argument("--host", default="192.168.137.169")
    parser.add_argument("--user", default="root")
    default_hosts = Path(__file__).resolve().parents[2] / ".tools" / "robot_known_hosts"
    parser.add_argument("--known-hosts", default=str(default_hosts) if default_hosts.is_file() else None)
    parser.add_argument("--url", help="已建立的 8095 转发地址")
    parser.add_argument("--room-label", help="房间/声学条件标签，不得包含个人信息")
    parser.add_argument("--source-height-m", type=float, help="扬声器中心离地高度（米）")
    parser.add_argument("--mic-height-m", type=float, help="阵列参考点离地高度（米），与声源高度分别记录")
    parser.add_argument("--plan", type=Path, help="可复用 JSON 坐标计划；坐标单位米，x 朝前、y 朝机器人左侧")
    parser.add_argument("--preview-plan", action="store_true", help="只显示计划，不联网、不播放、不录音、不创建会话")
    parser.add_argument("--test-playback", action="store_true", help="仅播放选定通道的测试音（默认 3 秒），不连接机器人、不录音")
    parser.add_argument("--test-playback-duration", type=float, help="试听信号时长，2–15 秒；仅用于 --test-playback")
    parser.add_argument("--playback-channel", choices=("left", "right", "mono"), help="默认音频设备的播放通道")
    parser.add_argument("--external-playback", action="store_true", help="手机等外部设备手动播放 --signal-file；电脑只录音，不控制手机")
    parser.add_argument("--single-source-confirmed", action="store_true", help="已核实只有一个实际发声区域，且位置标签以该区域为准")
    parser.add_argument("--source-description", help="记录实际发声区域及其中心参考点、设备和音量设置，便于复用")
    parser.add_argument("--output-root", type=Path, help="会话根目录；默认 audio_service/data/localization-sessions")
    parser.add_argument("--angles", type=lambda value: parse_csv_numbers(
        value, name="角度", minimum=-180, maximum=180, min_count=4),
        default=None)
    parser.add_argument("--distances", type=lambda value: parse_csv_numbers(
        value, name="距离", minimum=.3, maximum=6, min_count=2),
        default=None)
    parser.add_argument("--repeats", type=int, choices=(1, 2, 3))
    parser.add_argument("--duration", type=float)
    parser.add_argument("--signal-file", help="自备 PCM16 WAV；电脑模式输入单声道，外部模式输入手机实际播放的已分声道文件")
    parser.add_argument("--resume", help="从已有未完成会话目录继续，保留已确认录音")
    args = parser.parse_args(argv)
    if args.external_playback and args.test_playback:
        parser.error("外部播放请在手机直接打开试听文件；--test-playback 仅用于电脑播放")
    if args.test_playback_duration is not None:
        if not args.test_playback:
            parser.error("--test-playback-duration 仅用于 --test-playback")
        if not math.isfinite(args.test_playback_duration) or not 2 <= args.test_playback_duration <= 15:
            parser.error("--test-playback-duration 范围需在 2 到 15 秒")
    else:
        args.test_playback_duration = 3
    if args.resume and (args.preview_plan or args.test_playback or args.signal_file or args.output_root):
        parser.error("--resume 不能与预览/试听/新信号/新输出目录一起使用")
    if args.preview_plan and args.test_playback:
        parser.error("预览与试听是两个独立操作")
    args.sampling_plan = None
    if args.plan:
        if args.angles is not None or args.distances is not None:
            parser.error("--plan 使用显式坐标，不能同时提供 --angles/--distances")
        try:
            plan = PLAN.load_plan(args.plan)
            for attribute, name in (("room_label", "room_label"), ("source_height_m", "source_height_m"),
                                    ("mic_height_m", "mic_height_m"), ("repeats", "repeats"),
                                    ("duration", "duration_seconds")):
                if getattr(args, attribute) is not None:
                    plan[name] = getattr(args, attribute)
            if args.playback_channel:
                plan["playback"]["channel"] = args.playback_channel
            args.sampling_plan = PLAN.normalize_plan(plan)
            plan_role = args.sampling_plan.get("dataset_role")
            if plan_role is not None:
                if args.dataset_role is not None and args.dataset_role != plan_role:
                    parser.error("--dataset-role 与计划中的冻结用途不一致")
                args.dataset_role = plan_role
            for attribute, name in (("room_label", "room_label"), ("source_height_m", "source_height_m"),
                                    ("mic_height_m", "mic_height_m"), ("repeats", "repeats"),
                                    ("duration", "duration_seconds")):
                setattr(args, attribute, args.sampling_plan.get(name))
            args.playback_channel = args.sampling_plan["playback"]["channel"]
            args.angles = sorted({p["expected_azimuth_deg"] for p in args.sampling_plan["points"]})
            args.distances = sorted({p["distance_m"] for p in args.sampling_plan["points"]})
        except (OSError, ValueError, TypeError) as error:
            parser.error(str(error))
    if not args.resume:
        args.dataset_role = args.dataset_role or "verification_only"
        args.angles = args.angles or parse_csv_numbers(
            "15,75,135,-165,-105,-45", name="角度", minimum=-180, maximum=180, min_count=4)
        args.distances = args.distances or parse_csv_numbers(
            "0.75,2.5", name="距离", minimum=.3, maximum=6, min_count=2)
        args.repeats = 2 if args.repeats is None else args.repeats
        args.duration = 5 if args.duration is None else args.duration
        args.playback_channel = args.playback_channel or "mono"
        if not (args.preview_plan or args.test_playback) and (args.room_label is None or args.source_height_m is None):
            parser.error("新会话必须提供 --room-label 和 --source-height-m")
        if (args.sampling_plan and not (args.preview_plan or args.test_playback)
                and args.sampling_plan["playback"].get("require_effective_single_source", False)
                and not args.single_source_confirmed):
            parser.error("请先试听核实实际单一发声区域，再提供 --single-source-confirmed 开始采集")
        if args.external_playback and not args.preview_plan and not args.signal_file:
            parser.error("外部播放必须提供与手机实际播放文件相同的 --signal-file")
        if (args.sampling_plan and args.sampling_plan["playback"]["device"] == "phone_file"
                and not args.preview_plan and not args.external_playback):
            parser.error("手机文件播放计划必须提供 --external-playback，避免误用电脑扬声器")
        if (args.external_playback and args.sampling_plan
                and args.sampling_plan["playback"]["device"] == "computer_builtin"):
            parser.error("手机播放请使用独立手机计划，不与电脑声源混用")
    if args.source_height_m is not None and (not math.isfinite(args.source_height_m) or not .1 <= args.source_height_m <= 3):
        parser.error("--source-height-m 范围需在 0.1 到 3 米")
    if args.duration is not None and (not math.isfinite(args.duration) or not 2 <= args.duration <= 12):
        parser.error("--duration 范围需在 2 到 12 秒")
    if args.room_label is not None and (not args.room_label.strip() or len(args.room_label) > 80):
        parser.error("--room-label 需为 1 到 80 个字符")
    if args.mic_height_m is not None and (not math.isfinite(args.mic_height_m) or not .1 <= args.mic_height_m <= 3):
        parser.error("--mic-height-m 范围需在 0.1 到 3 米")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.preview_plan:
        print("数据用途：" + args.dataset_role + "；不会联网、录音或修改模型。")
        if args.sampling_plan:
            print(PLAN.format_plan(args.sampling_plan))
        else:
            print(json.dumps({"trials": session_trials(args), "source_height_m": args.source_height_m,
                              "microphone_height_m": args.mic_height_m}, ensure_ascii=False, indent=2))
        return 0
    if args.test_playback:
        print(f"用途：检查电脑默认输出的 {args.playback_channel} 通道，测试音 {args.test_playback_duration:g} 秒，播放完成后自动停止；Ctrl+C 停止。不会录音。", flush=True)
        print("请以低音量试听，核实实际发声区域；大扬声器用该区域中心作为参考点。系统单声道合并/空间音效可能让两侧都响。", flush=True)
        try:
            with tempfile.TemporaryDirectory(prefix="m1-playback-") as directory:
                original = GEOMETRY.generate_calibration_signal(Path(directory) / "mono.wav", args.test_playback_duration)
                routed = PLAYBACK.prepare_signal(original, Path(directory) / "routed.wav", args.playback_channel)
                player = GEOMETRY.SignalPlayer(routed)
                try:
                    player.start()
                    player.wait()
                finally:
                    player.stop()
        except KeyboardInterrupt:
            print("\n试听已中断，播放器已停止。", flush=True)
            return 130
        except (CLI.CalibrationError, OSError, ValueError, RuntimeError) as error:
            print(f"试听失败：{error}", file=sys.stderr, flush=True)
            return 1
        print("播放器已正常结束；实际扬声器是否发声仍以现场试听为准。", flush=True)
        return 0
    if args.resume:
        session, frozen, accepted, signal_path = resume_session(args.resume, args)
    else:
        _, mode, _, training_allowed = role_spec(args.dataset_role)
        config = {"mode": mode, "host": args.host,
                  "room_label": args.room_label, "source_height_m": args.source_height_m,
                  "angles": args.angles, "distances": args.distances, "repeats": args.repeats,
                  "duration_seconds": args.duration, "record_raw": True,
                  "sampling_plan": args.sampling_plan, "mic_height_m": args.mic_height_m,
                  "playback_channel": args.playback_channel, "source_description": args.source_description,
                  "playback_mode": "external_manual" if args.external_playback else "local",
                  "playback_monitoring": "operator_confirmation_only" if args.external_playback else "local_process",
                  "single_source_confirmed": args.single_source_confirmed,
                  "signal_kind": "provided_wav" if args.signal_file else "external_band_limited_noise",
                  "dataset_role": args.dataset_role, "training_allowed": training_allowed}
        session = CLI.SessionLog(config, base_dir=args.output_root)
        frozen, accepted, signal_path = None, [], None
    player = None
    status, exit_code, failure = "failed", 1, None
    print(f"本机会话日志：{session.path}", flush=True)
    try:
        signal_duration = args.duration + (5 if args.external_playback else 3)
        if signal_path is None:
            if args.external_playback:
                source_signal = PLAYBACK.validate_playback_file(args.signal_file, args.playback_channel, signal_duration)
                signal_path = session.path / "playback-signal.wav"
                shutil.copyfile(source_signal, signal_path)
            elif args.signal_file:
                source_signal = GEOMETRY.validate_signal_file(args.signal_file, signal_duration)
                signal_path = session.path / "verification-signal.wav"
                shutil.copyfile(source_signal, signal_path)
                signal_path = GEOMETRY.validate_signal_file(signal_path, signal_duration)
            else:
                signal_path = GEOMETRY.generate_calibration_signal(
                    session.path / "verification-noise.wav", signal_duration, seed=20261126)
            if not args.external_playback:
                signal_path = PLAYBACK.prepare_signal(signal_path, session.path / "playback-signal.wav", args.playback_channel)
            session.manifest["config"]["signal_file"] = str(signal_path)
            session.manifest["config"]["signal_sha256"] = sha256(signal_path)
            session.manifest["config"]["playback_signal"] = PLAYBACK.signal_metadata(signal_path, args.playback_channel)
            session.write_manifest()
        player = None if args.external_playback else GEOMETRY.SignalPlayer(signal_path)
        with contextlib.ExitStack() as stack:
            tunnel = None
            url = args.url
            if not url:
                print(f"正在建立到 {args.user}@{args.host} 的本地转发……", flush=True)
                tunnel = stack.enter_context(CLI.SshTunnel(args.host, args.user, args.known_hosts))
                url = tunnel.url
            client = CLI.RecordingClient(CLI.HttpClient(url), session)
            check = tunnel.check if tunnel else (lambda: None)
            CLI.wait_ready(client, tunnel)
            current = fixed_version(client)
            if frozen is None:
                frozen = current
            elif current["identity"] != frozen["identity"]:
                raise CLI.CalibrationError("续采时机器人模型、噪声参考、处理版本或运行策略已变化。")
            metadata = dict(room=args.room_label.strip(), source_height=args.source_height_m,
                            angles=args.angles, distances=args.distances, repeats=args.repeats,
                            sampling_plan=args.sampling_plan, mic_height=args.mic_height_m,
                            playback_channel=args.playback_channel, source_description=args.source_description)
            write_document(session, frozen, accepted, completed=False, **metadata)
            trials = session_trials(args)
            total = len(trials)
            if args.dataset_role == "development":
                print("用途：采集开发诊断/标定数据，可以用于后续建模；本批不能作为独立验收。本工具不会训练、提交或切换模型。", flush=True)
            else:
                print("用途：采集与训练数据隔离的独立声源定位验收集；本工具不会训练、提交或切换模型。", flush=True)
            print(f"录制内容：机器人六通道麦克风听到指定测试 WAV 时的音频；每个位置 {args.repeats} 段，每段 {args.duration:g} 秒。开始和结束各录 3 秒环境声。", flush=True)
            print("产物：原始 WAV、位置与高度标签、播放文件哈希和固定模型版本；用于分析方位误差、无输出及环境误定位。无需人说话。", flush=True)
            print(f"计划采集 {total} 段外部宽带声源和 2 段环境负样本。每段只在你按回车确认后开始。", flush=True)
            print("q 退出，Ctrl+C 中断；已确认的数据会保留为未完成草稿。", flush=True)
            if args.external_playback:
                print(f"外部播放：手机手动播放同一 WAV；电脑不播放，也不能检测或停止手机。录音前须确认仍有至少 {math.ceil(args.duration + 5)} 秒声音，确认后才开始。", flush=True)
                print("手机暂停播放后采环境负样本；退出/Ctrl+C 时请同时在手机暂停。", flush=True)
            if args.sampling_plan:
                print(PLAN.format_plan(args.sampling_plan), flush=True)
            accepted_keys = {recording_key(item) for item in accepted}
            if ("negative", "ambient_pre") not in accepted_keys:
                negative = "ambient_pre"
                GEOMETRY.ask(input, "用途：采集环境负样本。确认外部扬声器停止且机器人不播放后按回车开始；q 退出：")
                ensure_version(client, frozen)
                path = next_artifact(session, negative)
                details = STEERING.record_raw(client, session, negative, 3, path, check)
                ensure_version(client, frozen)
                details.update(kind="negative", condition="ambient", negative_phase="ambient_pre",
                               included=True, sha256=sha256(path))
                accepted.append(details)
                accepted_keys.add(recording_key(details))
                write_document(session, frozen, accepted, completed=False, **metadata)
            attempts = existing_attempts(session, trials)
            index = next((i for i, trial in enumerate(trials)
                          if ("positive", *trial) not in accepted_keys), len(trials))
            while index < len(trials):
                        distance, angle, repeat = trials[index]
                        key = ("positive", distance, angle, repeat)
                        if key in accepted_keys:
                            choice = GEOMETRY.ask(input,
                                f"[{index+1}/{total}] {distance:g} 米、{angle:+g}°、第 {repeat} 次已有已确认录音。"
                                "回车保留；r 撤回并重采；b 返回上一条；q 保存草稿退出：",
                                ("", "r", "b", "q"), quit_on_q=False)
                            if choice == "":
                                index += 1
                                continue
                            if choice == "b":
                                index = max(0, index - 1)
                                continue
                            if choice == "q":
                                status, exit_code = "draft_saved", 0
                                return exit_code
                            removed = next(item for item in accepted if recording_key(item) == key)
                            accepted.remove(removed)
                            accepted_keys.remove(key)
                            session.record("verification_recording_withdrawn", phase=removed.get("label"),
                                           reason="operator_retry_accepted", wav_path=removed.get("wav_path"))
                            write_document(session, frozen, accepted, completed=False, **metadata)
                        phase = f"verify_d{distance:g}_a{angle:+g}_r{repeat:02d}".replace(".", "p").replace("+", "p").replace("-", "m")
                        point_metadata = placement_metadata(args, distance, angle)
                        purpose = "开发诊断/标定" if args.dataset_role == "development" else "独立验收"
                        choice = GEOMETRY.ask(input,
                            f"[{index+1}/{total}] 用途：{purpose}。" + placement_instruction(args,distance,angle)
                            + (f"手机开始播放同一 WAV 后，确认声音持续且剩余至少 {math.ceil(args.duration + 5)} 秒，按回车录音；b 返回，q 退出：" if args.external_playback
                               else "确认不会移动后按回车开始；b 返回，q 退出："),
                            ("", "b", "q"))
                        if choice == "b":
                            index = max(0, index - 1)
                            continue
                        attempt = attempts.get((distance, angle, repeat), 0)
                        while True:
                            attempt += 1
                            attempts[(distance, angle, repeat)] = attempt
                            attempt_phase = phase if attempt == 1 else f"{phase}__attempt{attempt:02d}"
                            ensure_version(client, frozen)
                            if args.external_playback:
                                print("正在录音；保持手机持续播放并固定摆位。Ctrl+C 停止采集，手机需手动暂停。", flush=True)
                            else:
                                for seconds in (3, 2, 1):
                                    print(f"{seconds} 秒后播放并录音；Ctrl+C 可停止整个脚本。", flush=True)
                                    CLI.time.sleep(1)
                            path = next_artifact(session, attempt_phase)
                            try:
                                playback_evidence = None
                                if player:
                                    player.start()
                                    CLI.time.sleep(.7)
                                else:
                                    playback_evidence = {"mode": "external_manual",
                                                         "signal_sha256": session.manifest["config"]["signal_sha256"],
                                                         "started_confirmation": "operator",
                                                         "automatic_playback_verified": False}
                                    session.record("external_playback_confirmed", phase=attempt_phase,
                                                   playback=playback_evidence)
                                def check_playback():
                                    check()
                                    if player:
                                        player.check_playing()
                                details = STEERING.record_raw(client, session, attempt_phase, args.duration, path, check_playback)
                                if playback_evidence is not None:
                                    details["playback_evidence"] = playback_evidence
                            finally:
                                if player:
                                    player.stop()
                            ensure_version(client, frozen)
                            review_message = ("确认本段手机始终发声且未移动，回车纳入；若停止/来电/切后台中断则 r 重采；b 返回；q 保存草稿退出："
                                              if args.external_playback else
                                              "回车确认物理标签和本段有效；r 撤回并立即重采；b 撤回并返回上一条；q 保存草稿退出：")
                            review = GEOMETRY.ask(input, review_message,
                                                 ("", "r", "b", "q"), quit_on_q=False)
                            if review == "q":
                                session.record("verification_recording_unconfirmed", phase=attempt_phase, wav_path=path.name)
                                status, exit_code = "draft_saved", 0
                                return exit_code
                            if review == "r":
                                session.record("verification_recording_withdrawn", phase=attempt_phase,
                                               reason="operator_retry")
                                if args.external_playback:
                                    GEOMETRY.ask(input, "重新在手机播放同一文件，确认摆位与持续发声后按回车重采；q 退出：")
                                continue
                            if review == "b":
                                session.record("verification_recording_withdrawn", phase=attempt_phase,
                                               reason="operator_back")
                                index = max(0, index - 1)
                                break
                            break
                        if review == "b":
                            continue
                        details.update(kind="positive", expected_azimuth_deg=float(angle),
                                       distance_m=float(distance), source_height_m=args.source_height_m,
                                       room_label=args.room_label.strip(), repeat=repeat,
                                       included=True, sha256=sha256(path))
                        if args.external_playback:
                            details["playback_evidence"]["continuous_playback_confirmation"] = "operator"
                        details.update(point_metadata)
                        accepted.append(details)
                        accepted_keys.add(recording_key(details))
                        write_document(session, frozen, accepted, completed=False, **metadata)
                        index += 1
            if ("negative", "ambient_post") not in accepted_keys:
                GEOMETRY.ask(input, "用途：采集收尾环境负样本。确认外部扬声器停止且机器人不播放后按回车开始；q 退出：")
                ensure_version(client, frozen)
                path = next_artifact(session, "ambient_post")
                details = STEERING.record_raw(client, session, "ambient_post", 3, path, check)
                ensure_version(client, frozen)
                details.update(kind="negative", condition="ambient", negative_phase="ambient_post",
                               included=True, sha256=sha256(path))
                accepted.append(details)
            dataset = write_document(session, frozen, accepted, completed=True, **metadata)
            print(f"{args.dataset_role} 数据已完成：{dataset}", flush=True)
            if args.dataset_role == "development":
                print("下一步交给离线开发诊断；此数据不可作为独立准确率验收。", flush=True)
            else:
                print("下一步只运行离线评估；不要把本目录输入训练或标定工具。", flush=True)
            status, exit_code = "completed", 0
            return exit_code
    except (CLI.UserQuit, EOFError):
        status, exit_code = "draft_saved", 0
        print("已退出；已确认录音和未完成索引保留，机器人模型未改变。", flush=True)
        return exit_code
    except KeyboardInterrupt:
        status, exit_code = "interrupted", 130
        print("\n已中断；已确认录音和未完成索引保留，机器人模型未改变。", flush=True)
        return exit_code
    except (CLI.CalibrationError, OSError, ValueError, RuntimeError) as error:
        failure = str(error)
        print(f"验收采集未完成：{error}", file=sys.stderr, flush=True)
        return exit_code
    finally:
        if player:
            player.stop()
        session.finish(status, exit_code, failure)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
