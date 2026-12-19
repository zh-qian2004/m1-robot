"""Shared synthetic perception inputs; this module is not a test suite."""
from __future__ import annotations

import copy
from pathlib import Path
import sys


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from approach_perception import ApproachPerception, SCHEMA  # noqa: E402


ROBOT_D = [.72029869, .08618949, .00011812, -.00001445, .00069521,
           1.07003633, .25068573, .00906227]


def person_fusion_fixture():
    camera = {
        "calibrated": True,
        "calibration_id": "synthetic-camera",
        "frame_id": "optical",
        "width": 640,
        "height": 480,
        "K": [400, 0, 320, 0, 400, 240, 0, 0, 1],
        "D": [],
        "distortion_model": "none",
        "image_mapping": {
            "verified": True,
            "evidence_id": "synthetic-pairs",
            "source_width": 640,
            "source_height": 480,
            "camera_width": 640,
            "camera_height": 480,
            "camera_calibration_id": "synthetic-camera",
            "affine": [1, 0, 0, 0, 1, 0],
        },
    }
    transforms = {
        "verified": True,
        "calibration_id": "synthetic-extrinsics",
        "base_frame": "base_link",
        "camera_frame": "optical",
        "lidar_frame": "laser",
        "mic_frame": "mic_array",
        "static_during_window": True,
        "head_reference": {
            "verified": True,
            "evidence_id": "synthetic-fixed-head",
            "transform_calibration_id": "synthetic-extrinsics",
            "yaw_deg": 0.,
            "pitch_deg": 0.,
            "yaw_tolerance_deg": 2.,
            "pitch_tolerance_deg": 2.,
            "max_age_ms": 300.,
            "max_sample_gap_ms": 150.,
        },
        "head_pose_samples": [
            {"yaw_deg": 0., "pitch_deg": 0., "received_mono": 9.6 + index / 10, "sequence": index + 1}
            for index in range(5)
        ],
        "T_camera_from_base": [[0, -1, 0, 0], [0, 0, -1, 1], [1, 0, 0, 0], [0, 0, 0, 1]],
        "T_base_from_lidar": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, .4], [0, 0, 0, 1]],
        "T_base_from_mic": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 1], [0, 0, 0, 1]],
    }
    frame = {
        "tracking_epoch": "epoch-a",
        "source_frame_sequence": 10,
        "source_width": 640,
        "source_height": 480,
        "source_capture_mono": 9.9,
        "source_timestamp_kind": "capture_monotonic",
        "source_time_uncertainty_ms": 2,
        "tracks": [{
            "label": "person",
            "track_id": 1,
            "tracking_epoch": "epoch-a",
            "track_state": "confirmed",
            "missed_frames": 0,
            "confidence": .9,
            "bbox_normalized": {"x1": .46, "y1": .2, "x2": .54, "y2": .98},
        }],
    }
    scan = {
        "frame_id": "laser",
        "stamp_mono": 9.9,
        "timestamp_kind": "capture_monotonic",
        "time_uncertainty_ms": 2,
        "angle_min": -.6,
        "angle_increment": .01,
        "range_min": .05,
        "range_max": 10,
        "ranges": [2.0 if 54 <= index <= 66 else 5.0 for index in range(121)],
    }
    old = copy.deepcopy(scan)
    old["stamp_mono"] = 9.8
    scan["history"] = [old]
    sound = {
        "valid": True,
        "calibrated": True,
        "utterance_id": "utterance-a",
        "azimuth_deg": 0,
        "frame": "mic_array",
        "stamp_mono": 9.9,
        "timestamp_kind": "capture_monotonic",
        "time_uncertainty_ms": 10,
    }
    config = {
        "range_association_profile": {
            "verified": True,
            "evidence_id": "synthetic-range-validation",
            "camera_calibration_id": "synthetic-camera",
            "transform_calibration_id": "synthetic-extrinsics",
        }
    }
    return [config, frame, scan, camera, transforms, sound]


class Clock:
    value = 10.

    def __call__(self):
        return self.value


class Sources:
    def __init__(self, clock):
        self.clock = clock
        self.counter = 0
        self.vision = self.sound = self.sensors = self.native = {}

    def latest_tracks(self):
        return 200, copy.deepcopy(self.vision)

    def snapshot(self):
        return copy.deepcopy(self.sound)

    def sensor_snapshot(self, **kwargs):
        self.sensor_snapshot_options = kwargs
        return copy.deepcopy(self.sensors)

    def native_target(self):
        return copy.deepcopy(self.native)

    def set_frame(self, now, *, sound_valid=True, sound_label="front", sound_angle=0.,
                  epoch="epoch-a", track_id=1, native_angle=0.):
        self.clock.value = now
        self.counter += 1
        _config, frame, scan, camera, _transforms, _sound = person_fusion_fixture()
        frame.update(
            tracking_epoch=epoch,
            source_frame_sequence=self.counter,
            source_capture_mono=now - .02,
            received_monotonic=now,
        )
        frame["tracks"][0].update(track_id=track_id, tracking_epoch=epoch)
        scan.pop("history")
        scan.pop("stamp_mono")
        scan.update(
            captured_mono=now - .02,
            received_mono=now,
            timestamp_valid=True,
            timestamp_source="message_header_ros_clock",
            sequence=self.counter,
        )
        self.vision = {"available": True, "stale": False, "result": frame}
        self.sensors = {
            "scan": scan,
            "camera": {
                "k": camera["K"],
                "d": camera["D"],
                **{key: camera[key] for key in ("width", "height", "frame_id", "distortion_model")},
            },
            "head": {"yaw_deg": 0., "pitch_deg": 0., "received_mono": now, "sequence": self.counter},
        }
        self.sound = {
            "valid": sound_valid,
            "calibrated": True,
            "calibration": {"calibrated": True},
            "azimuth_deg": sound_angle if sound_valid else None,
            "label": sound_label if sound_valid else None,
            "frame": "mic_array",
            "source": "srp_phat_empirical",
            "candidate_accepted": sound_valid,
            "candidate_label": sound_label if sound_valid else None,
            "analysis_window": {
                "start_mono": now - .34,
                "end_mono": now - .02,
                "timestamp_kind": "capture_end_estimate",
            },
            "noise_profile_id": "noise-a",
            "processing_version": "test-v1",
            "quality_score": .9,
        }
        self.native = {
            "valid": True,
            "source": "vendor_visual_person",
            "age_ms": 0.,
            "raw": {"angle": native_angle, "distance": 2.0},
            "azimuth_deg": native_angle,
            "distance_m": 2.,
            "frame": "base_link",
            "angle_convention": "vendor_unverified",
        }


def make_profile():
    config, _, _, camera, transforms, _ = person_fusion_fixture()
    profile = {
        "schema": SCHEMA,
        "profile_id": "synthetic-only",
        "camera": camera,
        "transforms": transforms,
        "fusion_config": config,
        "timing": {
            name: {
                "verified": True,
                "evidence_id": "synthetic-timing-" + name,
                "time_uncertainty_ms": 2.,
                "latency_bound_ms": 20.,
            }
            for name in ("vision", "lidar", "sound")
        },
        "native_target_mapping": {
            "verified": True,
            "evidence_id": "synthetic-native",
            "angle_unit": "degrees",
            "angle_sign": 1,
            "angle_offset_deg": 0.,
            "distance_unit": "m",
            "frame": "base_link",
            "bearing_tolerance_deg": 5.,
            "distance_tolerance_m": .2,
            "timing": {
                "verified": True,
                "evidence_id": "synthetic-native-time",
                "latency_bound_ms": 20.,
            },
        },
    }
    profile["timing"]["sound"].update(
        upstream_latency_verified=True,
        bias_ms=0.,
        expected_timestamp_kind="capture_end_estimate",
    )
    profile["timing"]["utterance"] = {
        "verified": True,
        "evidence_id": "synthetic-ros-aec-timing",
        "upstream_latency_verified": True,
        "bias_ms": 0.,
        "time_uncertainty_ms": 2.,
        "expected_timing_source": "ros_arrival_rechunked",
    }
    return profile


def utterance(start=9.2, end=9.8):
    return {
        "session_id": "session-a",
        "turn_id": "turn-a",
        "start_captured_mono": start,
        "end_captured_mono": end,
        "discontinuity": False,
        "upstream_latency_verified": False,
        "timing_uncertainty_ms": None,
        "timing_source": "ros_arrival_rechunked",
        "audio_rechunk_uncertainty_ms": 20.,
    }


def build_approach(profile=None):
    clock = Clock()
    source = Sources(clock)
    provider = ApproachPerception(
        source,
        source,
        source,
        source.native_target,
        config={"profile": make_profile() if profile is None else profile},
        clock=clock,
    )
    return provider, source, clock


def populate_approach(provider, source, **kwargs):
    for index in range(11):
        source.set_frame(9. + index / 10, **kwargs)
        if not provider.poll_once():
            raise AssertionError("synthetic perception poll failed")


def visual_search_fixture(source_name, *, sound_valid=False, sound_angle=0.):
    profile = make_profile()
    profile["camera"]["horizontal_bearing_model"] = {
        "verified": True,
        "evidence_id": "synthetic-horizontal",
        "kind": "detector_pixel_tangent_affine",
        "source_width": 640,
        "source_height": 480,
        "tan_slope_per_pixel": 1 / 400,
        "tan_intercept": -.8,
        "robot_bearing_sign": -1,
    }
    profile["transforms"]["head_yaw_compensation"] = {
        "enabled": True,
        "scope": "single_person_development",
        "yaw_sign": 1,
        "max_abs_yaw_deg": 45.,
    }
    profile["fusion_config"]["max_post_aim_sound_age_seconds"] = 10.
    provider, source, clock = build_approach(profile)
    populate_approach(provider, source, sound_valid=sound_valid, sound_angle=sound_angle)
    frame = next(
        item["vision"]["result"]
        for item in provider.history
        if abs(item["collected_mono"] - 9.8) < 1e-6
    )
    evidence = {
        "track_id": 1,
        "tracking_epoch": "epoch-a",
        "source_frame_sequence": frame["source_frame_sequence"],
        "received_monotonic": frame["received_monotonic"],
        "source_capture_mono": frame.get("source_capture_mono"),
        "head_settled_mono": 9.75,
        "head_yaw_deg": 0.,
        "head_pitch_deg": 0.,
    }
    search = {
        "completed": True,
        "person_observed": True,
        "stop_confirmed": True,
        "evidence_source": source_name,
        "visual_evidence": evidence,
        "feedback": None if source_name == "current_view_visual" else 6,
        "started_mono": 9.6,
        "completed_mono": 9.81,
        "head_after": {"yaw": 0., "pitch": 0.},
    }
    return provider, source, clock, search
