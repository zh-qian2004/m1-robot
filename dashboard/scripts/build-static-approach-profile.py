#!/usr/bin/env python3
"""Build the motion-disabled approach profile from independently saved evidence.

This builder deliberately preserves unverified timing and vendor-target fields.
Its output can exercise profile loading and the verified static geometry path,
but cannot make ``/api/approach/preflight`` ready or authorize base motion.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys


SCHEMA = "m1-approach-perception-profile/v1"


class BuildError(ValueError):
    pass


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"),
                          parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (OSError, json.JSONDecodeError, ValueError) as error:
        raise BuildError(f"cannot read {path}: {error}") from error


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(payload).hexdigest()


def _matrix(translation, rotation):
    if (not isinstance(translation, list) or len(translation) != 3
            or not isinstance(rotation, list) or len(rotation) != 4
            or not all(_finite(item) for item in translation + rotation)
            or abs(sum(item * item for item in rotation) - 1) > .001):
        raise BuildError("invalid saved LiDAR transform")
    x, y, z, w = rotation
    return [
        [1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w), translation[0]],
        [2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w), translation[1]],
        [2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y), translation[2]],
        [0., 0., 0., 1.],
    ]


def build(horizontal, analysis):
    if (horizontal.get("schema") != "m1-horizontal-bearing-profile/v1"
            or horizontal.get("component_verified") is not True):
        raise BuildError("horizontal bearing component is not verified")
    model = horizontal.get("model") or {}
    if (model.get("verified") is not True or not model.get("evidence_id")
            or model.get("robot_bearing_convention") != "positive_left"
            or model.get("robot_bearing_sign") not in (-1, 1)):
        raise BuildError("horizontal bearing coordinate contract is incomplete")
    if (analysis.get("schema") != "m1-lidar-person-session-analysis/v1"
            or analysis.get("range_component_verified") is not True
            or analysis.get("cross_sensor_association_passed") is not True
            or analysis.get("operator_ground_truth_consistency_passed") is not True):
        raise BuildError("person/LiDAR range component is not verified")
    if analysis.get("profile_id") != horizontal.get("profile_id"):
        raise BuildError("bearing and range evidence profile IDs differ")
    mount = horizontal.get("lidar_mount_observation") or {}
    if (mount.get("observed_consistent") is not True or mount.get("source_frame") != "laser_frame"
            or mount.get("target_frame") != "base_link"):
        raise BuildError("saved LiDAR mount observation is incomplete")
    head = horizontal.get("head_reference") or {}
    if head.get("verified_for_component") is not True:
        raise BuildError("saved head reference is not verified for the component")

    transform_basis = {
        "lidar_mount": mount,
        "mic_result_frame": "base_link",
        "head_reference": head,
        "bearing_evidence_id": model["evidence_id"],
    }
    transform_id = "static-approach-extrinsics:" + _digest(transform_basis)[:24]
    range_id = "lidar-person-session:" + _digest(analysis)[:24]
    profile_id = "static-approach-candidate:" + _digest({
        "horizontal": horizontal, "analysis": analysis, "transform_id": transform_id,
    })[:24]
    camera_id = model["evidence_id"]
    identity = [[1., 0., 0., 0.], [0., 1., 0., 0.],
                [0., 0., 1., 0.], [0., 0., 0., 1.]]
    return {
        "schema": SCHEMA,
        "profile_id": profile_id,
        "deployable": False,
        "motion_allowed": False,
        "scope": "static geometry candidate; profile loading and no-motion diagnostics only",
        "camera": {
            "calibrated": True,
            "calibration_id": camera_id,
            "distortion_model": "none",
            "horizontal_bearing_model": model,
        },
        "transforms": {
            "verified": True,
            "calibration_id": transform_id,
            "base_frame": "base_link",
            "lidar_frame": "laser_frame",
            # The localization service already publishes azimuth in base_link.
            # This is a result-frame transform, not a microphone position claim.
            "mic_frame": "base_link",
            "static_during_window": True,
            "T_base_from_lidar": _matrix(mount.get("translation"), mount.get("rotation")),
            "T_base_from_mic": identity,
            "head_reference": {
                "verified": True,
                "evidence_id": model["evidence_id"] + ":static-head",
                "transform_calibration_id": transform_id,
                "yaw_deg": head.get("yaw_deg_median"),
                "pitch_deg": head.get("pitch_deg_median"),
                "yaw_tolerance_deg": 2.0,
                "pitch_tolerance_deg": .5,
                "max_age_ms": 500.,
                "max_sample_gap_ms": 200.,
            },
        },
        "fusion_config": {
            "max_age_seconds": .5,
            "max_skew_seconds": .25,
            "max_sound_age_seconds": 1.0,
            "sound_bearing_tolerance_deg": 30.,
            "min_cluster_points": int((analysis.get("fixed_gates") or {}).get("minimum_cluster_points", 3)),
            "range_association_profile": {
                "verified": True,
                "evidence_id": range_id,
                "mode": "empirical_horizontal_bearing_lidar_2d",
                "camera_calibration_id": camera_id,
                "transform_calibration_id": transform_id,
                "lidar_bearing_sign": model["robot_bearing_sign"],
                "cluster_range_gap_m": float((analysis.get("fixed_gates") or {}).get("cluster_range_gap_m", .2)),
                "min_depth_jump_m": .25,
                "min_width_m": .05,
                "max_width_m": .8,
                "allow_no_return_boundary": False,
            },
        },
        "timing": {
            "vision": {"verified": False, "evidence_id": None,
                       "reason": "non_anchor_capture_latency_bound_not_independently_verified"},
            "lidar": {"verified": False, "evidence_id": None,
                      "reason": "driver_to_scan_publication_latency_not_independently_verified"},
            "sound": {"verified": False, "evidence_id": None,
                      "upstream_latency_verified": False,
                      "reason": "alsa_capture_end_estimate_has_no_independent_physical_bound"},
            "utterance": {"verified": False, "evidence_id": None,
                          "upstream_latency_verified": False,
                          "reason": "upstream_dsp_and_alsa_latency_unverified"},
        },
        "native_target_mapping": {
            "verified": False,
            "evidence_id": None,
            "reason": "vendor_target_angle_distance_and_capture_timing_not_independently_verified",
            "timing": {"verified": False, "evidence_id": None},
        },
        "geometric_motion_route": {
            "verified": False,
            "evidence_id": None,
            "reason": "command_axes_footprint_clearance_travel_and_stop_not_independently_verified",
            "vehicle_footprint": {
                "verified": False,
                "evidence_id": None,
                "reason": "loaded_vendor_configuration_not_independent_physical_envelope_measurement",
                "configured_candidates": [
                    {
                        "scope": "running_audio_track_full_plan",
                        "shape": "rectangle",
                        "length_m": .32,
                        "width_m": .24,
                        "half_length_m": .16,
                        "half_width_m": .12,
                        "source_path": "/app/joyin/bin/audio_track/install/audio_track/share/audio_track/config/planner_params.yaml",
                        "source_sha256": "de2bf3c9646e7aac5ce3f4da75c53425409bf67e4ab440d49a62cf4cd029b3ff",
                        "process_load_observed": True,
                    },
                    {
                        "scope": "running_navigation_global_costmap",
                        "shape": "circle",
                        "radius_m": .21,
                        "source_path": "/app/joyin/bin/navigation/install/share/joyin_interactor/param/mini_navigation_params.yaml",
                        "source_sha256": "cbc3c33a98e1da597b360c95995c35faf7bf7c8a784798a0addc53a6f19bc7fa",
                        "process_load_observed": True,
                    },
                ],
            },
            "obstacle_clearance": {
                "verified": False,
                "evidence_id": None,
                "reason": "configured_full_plan_clearance_not_verified_for_repository_motion_route",
                "configured_candidate_m": .25,
                "corridor_tolerance_candidate_m": .02,
                "source_path": "/app/joyin/bin/audio_track/install/audio_track/share/audio_track/config/planner_params.yaml",
                "source_sha256": "de2bf3c9646e7aac5ce3f4da75c53425409bf67e4ab440d49a62cf4cd029b3ff",
                "process_load_observed": True,
            },
            "required_evidence": [
                "wheeled_forward_and_lateral_command_axes",
                "vehicle_footprint_and_clearance_margin",
                "metric_travel_observation",
                "independent_stop_with_fresh_wheel_feedback",
            ],
        },
        "source_evidence": {
            "horizontal_profile_id": horizontal.get("profile_id"),
            "horizontal_evidence_id": model["evidence_id"],
            "range_session_id": analysis.get("session_id"),
            "range_evidence_id": range_id,
            "limitations": [
                "The two recorded poses verify static visual/LiDAR association only.",
                "No field in this file authorizes head or base motion.",
                "Unverified timing and native target fields intentionally keep preflight closed.",
            ],
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--horizontal-profile", type=Path, required=True)
    parser.add_argument("--range-analysis", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = build(_read(args.horizontal_profile), _read(args.range_analysis))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2,
                                          sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    except (BuildError, OSError, ValueError, TypeError) as error:
        print(f"profile build failed: {error}", file=sys.stderr)
        return 2
    print(f"profile written to {args.output.resolve()}")
    print("deployable=false")
    print("motion_allowed=false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
