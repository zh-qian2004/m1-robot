"""Manual robot rotation must produce correct frozen source bearings.

These tests operate only on JSON metadata and offline previews. They never
contact a robot, record audio, play a signal, or command a physical rotation.
"""
import copy
import importlib.util
import json
import math
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SPEC = importlib.util.spec_from_file_location(
    "rotation_plan_collector", SCRIPTS / "collect-localization-verification.py")
COLLECT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COLLECT)
PLAN = COLLECT.PLAN


def rotation_plan():
    return {
        "schema": "m1-localization-sampling-plan/v1",
        "dataset_role": "development",
        "placement_mode": "rotate_robot_fixed_source",
        "fixed_source_initial_frame_m": {"x_m": 2.0, "y_m": 0.0},
        "area": {"width_m": 4.0, "depth_m": 4.0},
        "room_label": "rotation-test-room",
        "scope": "manual_rotation_four_directions",
        "mic_height_m": 0.4,
        "mic_height_estimated": True,
        "source_height_m": 1.5,
        "source_position_reference": "phone_body_center_approximation",
        "source_extent_measured": False,
        "repeats": 2,
        "duration_seconds": 5,
        "playback": {"device": "phone_file", "channel": "right",
                     "require_effective_single_source": False},
        "points": [
            {"id": "front", "robot_yaw_deg": 0, "x_m": 2, "y_m": 0},
            {"id": "right", "robot_yaw_deg": 90, "x_m": 0, "y_m": -2},
            {"id": "rear", "robot_yaw_deg": 180, "x_m": -2, "y_m": 0},
            {"id": "left", "robot_yaw_deg": 270, "x_m": 0, "y_m": 2},
        ],
    }


def write_plan(tmp_path, value=None):
    path = tmp_path / "rotation.json"
    path.write_text(json.dumps(rotation_plan() if value is None else value), encoding="utf-8")
    return path


def parsed_args(tmp_path, value=None):
    return COLLECT.parse_args(["--plan", str(write_plan(tmp_path, value)), "--preview-plan"])


def test_four_yaws_give_front_right_rear_left_in_robot_coordinates():
    source = rotation_plan()
    original = copy.deepcopy(source)
    normalized = PLAN.normalize_plan(source)
    assert source == original
    assert [point["expected_azimuth_deg"] for point in normalized["points"]] == [0, -90, -180, 90]
    assert [point["distance_m"] for point in normalized["points"]] == [2, 2, 2, 2]
    assert all(point["expected_elevation_deg"] == pytest.approx(math.degrees(math.atan2(1.1, 2)))
               for point in normalized["points"])
    trials = PLAN.trials_from_plan(normalized)
    assert len(trials) == 8
    assert len(set(trials)) == 8


@pytest.mark.parametrize("index,yaw", [(0, 360), (3, -90)])
def test_yaw_wrap_preserves_the_same_physical_bearing(index, yaw):
    source = rotation_plan()
    source["points"][index]["robot_yaw_deg"] = yaw
    normalized = PLAN.normalize_plan(source)
    expected = [0, -90, -180, 90][index]
    assert normalized["points"][index]["expected_azimuth_deg"] == expected
    assert PLAN.normalize_plan(normalized) == normalized


def test_rotation_normalization_is_idempotent_for_resume():
    normalized = PLAN.normalize_plan(rotation_plan())
    assert PLAN.normalize_plan(normalized) == normalized


@pytest.mark.parametrize("change", ["wrong_side", "changed_radius", "changed_yaw", "missing_yaw", "nonfinite_yaw"])
def test_inconsistent_rotation_geometry_cannot_be_labelled_as_valid(change):
    source = rotation_plan()
    if change == "wrong_side": source["points"][1]["y_m"] = 2
    if change == "changed_radius": source["points"][0]["x_m"] = 1.5
    if change == "changed_yaw": source["points"][1]["robot_yaw_deg"] = 45
    if change == "missing_yaw": source["points"][1].pop("robot_yaw_deg")
    if change == "nonfinite_yaw": source["points"][1]["robot_yaw_deg"] = float("nan")
    with pytest.raises(ValueError):
        PLAN.normalize_plan(source)


@pytest.mark.parametrize("change", ["verification", "unspecified_role", "computer_playback", "missing_fixed_source"])
def test_rotation_plan_requires_explicit_development_and_fixed_phone(change):
    source = rotation_plan()
    if change == "verification": source["dataset_role"] = "verification_only"
    if change == "unspecified_role": source.pop("dataset_role")
    if change == "computer_playback": source["playback"]["device"] = "computer_builtin"
    if change == "missing_fixed_source": source.pop("fixed_source_initial_frame_m")
    with pytest.raises(ValueError):
        PLAN.normalize_plan(source)


def test_yaw_is_rejected_without_rotation_placement_mode():
    source = rotation_plan()
    source.pop("placement_mode")
    source.pop("fixed_source_initial_frame_m")
    with pytest.raises(ValueError):
        PLAN.normalize_plan(source)


def test_recording_metadata_freezes_yaw_fixed_source_and_base_link_coordinates(tmp_path):
    args = parsed_args(tmp_path)
    metadata = COLLECT.placement_metadata(args, 2.0, -90.0)
    assert metadata["robot_yaw_deg"] == 90
    assert metadata["placement_mode"] == "rotate_robot_fixed_source"
    assert metadata["source_x_m"] == 0
    assert metadata["source_y_m"] == -2
    assert metadata["fixed_source_initial_frame_m"] == {"x_m": 2.0, "y_m": 0.0}
    # Editing a downstream record must not change the frozen plan for another
    # repetition or allow a resume check to validate against altered geometry.
    metadata["fixed_source_initial_frame_m"]["x_m"] = 99
    assert args.sampling_plan["fixed_source_initial_frame_m"]["x_m"] == 2
    assert COLLECT.placement_metadata(args, 2.0, -90.0)["fixed_source_initial_frame_m"]["x_m"] == 2


@pytest.mark.parametrize("angle", [0.0, -90.0, -180.0, 90.0])
def test_rotation_instruction_requests_manual_robot_rotation_not_moving_phone(tmp_path, angle):
    args = parsed_args(tmp_path)
    instruction = COLLECT.placement_instruction(args, 2.0, angle)
    assert "手机" in instruction
    assert "手动" in instruction
    assert "固定" in instruction or "原位" in instruction
    assert "将手机机身中心" not in instruction
    assert "将手机放到" not in instruction
    assert "将手机移动" not in instruction


def test_rotation_preview_never_uses_hardware_or_creates_a_session(tmp_path, monkeypatch, capsys):
    path = write_plan(tmp_path)
    def forbidden(*args, **kwargs):
        raise AssertionError("Offline rotation preview attempted hardware/session operation")
    for module, name in [(COLLECT.CLI, "SshTunnel"), (COLLECT.CLI, "HttpClient"),
                         (COLLECT.CLI, "SessionLog"), (COLLECT.GEOMETRY, "SignalPlayer"),
                         (COLLECT.GEOMETRY, "generate_calibration_signal"),
                         (COLLECT.STEERING, "record_raw")]:
        monkeypatch.setattr(module, name, forbidden)
    assert COLLECT.main(["--plan", str(path), "--preview-plan"]) == 0
    output = capsys.readouterr().out
    assert "development" in output
    assert "手动" in output and "手机" in output
    assert "机器人朝向和头部保持固定" not in output
    assert "90" in output and "180" in output and "270" in output
    assert list(tmp_path.iterdir()) == [path]


def test_shipped_rotation_plan_freezes_expected_development_geometry():
    path = SCRIPTS.parent / "config/sampling-plans/phone-development-rotation-2m.json"
    plan = PLAN.load_plan(path)
    assert plan["dataset_role"] == "development"
    assert plan["placement_mode"] == "rotate_robot_fixed_source"
    assert plan["fixed_source_initial_frame_m"] == {"x_m": 2.0, "y_m": 0.0}
    assert plan["source_height_m"] == 1.5
    assert [p["expected_azimuth_deg"] for p in plan["points"]] == [0, -90, -180, 90]
    assert len(PLAN.trials_from_plan(plan)) == 8
