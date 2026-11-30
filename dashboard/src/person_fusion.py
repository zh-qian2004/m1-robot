"""Calibrated geometric person candidates; no actuator, sensor or identity I/O.

All timestamps are robot-host monotonic seconds. Callers supply real calibration,
capture timing (or a separately verified receipt-latency bound), and prior scans.
Missing evidence is unavailable. A track ID is never itself a speaker identity.
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics
import time


class FusionUnavailable(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise FusionUnavailable(reason)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _matrix(value):
    _require(isinstance(value, (list, tuple)) and len(value) == 4
             and all(isinstance(row, (list, tuple)) and len(row) == 4 for row in value), "invalid_transform")
    _require(all(_number(item) for row in value for item in row), "invalid_transform")
    _require(max(abs(value[3][i] - (1 if i == 3 else 0)) for i in range(4)) < 1e-6, "invalid_transform")
    rotation = [row[:3] for row in value[:3]]
    for first in range(3):
        for second in range(3):
            dot = sum(rotation[k][first]*rotation[k][second] for k in range(3))
            _require(abs(dot-(1 if first == second else 0)) < 1e-4, "nonrigid_transform")
    determinant = sum(rotation[0][i]*(rotation[1][(i+1)%3]*rotation[2][(i+2)%3]
                                    - rotation[1][(i+2)%3]*rotation[2][(i+1)%3]) for i in range(3))
    _require(abs(determinant-1) < 1e-4, "nonrigid_transform")
    return value


def _point(matrix, point):
    return [sum(matrix[row][col]*point[col] for col in range(3))+matrix[row][3] for row in range(3)]


def _inverse_point(matrix, point):
    delta = [point[i]-matrix[i][3] for i in range(3)]
    return [sum(matrix[col][row]*delta[col] for col in range(3)) for row in range(3)]


def _angle_difference(a, b):
    return abs((a-b+180) % 360-180)


def _project(point, camera):
    _require(isinstance(point, (list, tuple)) and len(point) == 3 and all(_number(value) for value in point), "nonfinite_camera_projection")
    if point[2] <= 0:
        return None
    x, y = point[0]/point[2], point[1]/point[2]
    distortion = camera.get("D", camera.get("d", []))
    model = camera.get("distortion_model")
    _require(model in ("none", "plumb_bob", "rational_polynomial"), "unsupported_camera_distortion")
    lengths = (8,) if model == "rational_polynomial" else (0, 4, 5)
    _require(isinstance(distortion, (list, tuple)) and len(distortion) in lengths
             and all(_number(value) for value in distortion), "invalid_camera_distortion")
    _require(model != "none" or not any(distortion), "invalid_camera_distortion")
    k1, k2, p1, p2, k3, k4, k5, k6 = (list(distortion)+[0]*8)[:8]
    r2 = x*x+y*y
    _require(_number(r2), "nonfinite_camera_projection")
    # OpenCV calib3d: k1,k2,p1,p2,k3,k4,k5,k6. Rational's last
    # three terms are the radial denominator, not extra numerator terms.
    # https://docs.opencv.org/4.x/d9/d0c/group__calib3d.html
    numerator = 1+r2*(k1+r2*(k2+r2*k3))
    denominator = 1+r2*(k4+r2*(k5+r2*k6))
    _require(_number(numerator) and _number(denominator), "nonfinite_camera_projection")
    scale = max(1., abs(k4*r2), abs(k5*r2*r2), abs(k6*r2*r2*r2))
    _require(_number(scale) and abs(denominator) > 1e-12*scale, "singular_camera_distortion")
    radial = numerator/denominator
    xd = x*radial+2*p1*x*y+p2*(r2+2*x*x)
    yd = y*radial+p1*(r2+2*y*y)+2*p2*x*y
    k = camera.get("K", camera.get("k"))
    projected = k[0]*xd+k[1]*yd+k[2], k[4]*yd+k[5]
    _require(all(_number(value) for value in projected), "nonfinite_camera_projection")
    return projected


def _camera_box(track, frame, camera):
    box = track.get("bbox_normalized")
    _require(isinstance(box, dict) and all(_number(box.get(k)) for k in ("x1", "y1", "x2", "y2")), "invalid_person_box")
    _require(0 <= box["x1"] < box["x2"] <= 1 and 0 <= box["y1"] < box["y2"] <= 1, "invalid_person_box")
    mapping = camera["image_mapping"]
    affine = mapping.get("affine")
    if affine is None and all(_number(mapping.get(k)) for k in ("scale_x", "scale_y", "offset_x", "offset_y")):
        affine = [mapping["scale_x"], 0, mapping["offset_x"], 0, mapping["scale_y"], mapping["offset_y"]]
    _require(isinstance(affine, (list, tuple)) and len(affine) == 6 and all(_number(v) for v in affine), "image_mapping_unavailable")
    corners = []
    for x in (box["x1"]*frame["source_width"], box["x2"]*frame["source_width"]):
        for y in (box["y1"]*frame["source_height"], box["y2"]*frame["source_height"]):
            corners.append((affine[0]*x+affine[1]*y+affine[2], affine[3]*x+affine[4]*y+affine[5]))
    result = [min(p[0] for p in corners), min(p[1] for p in corners),
              max(p[0] for p in corners), max(p[1] for p in corners)]
    _require(0 <= result[0] < result[2] <= camera["width"]
             and 0 <= result[1] < result[3] <= camera["height"], "box_outside_calibrated_image")
    return result


def _bearing_interval(track, frame, camera, base_yaw_offset_deg=0.0):
    box = track.get("bbox_normalized")
    _require(isinstance(box, dict) and all(_number(box.get(k)) for k in ("x1", "y1", "x2", "y2")), "invalid_person_box")
    _require(0 <= box["x1"] < box["x2"] <= 1 and 0 <= box["y1"] < box["y2"] <= 1, "invalid_person_box")
    model = camera.get("horizontal_bearing_model") or {}
    _require(model.get("verified") is True and bool(model.get("evidence_id")), "horizontal_bearing_model_unverified")
    _require(model.get("kind") == "detector_pixel_tangent_affine"
             and model.get("source_width") == frame.get("source_width")
             and model.get("source_height") == frame.get("source_height"), "horizontal_bearing_model_mismatch")
    slope, intercept, sign = model.get("tan_slope_per_pixel"), model.get("tan_intercept"), model.get("robot_bearing_sign")
    _require(_number(slope) and slope > 0 and _number(intercept) and sign in (-1, 1), "invalid_horizontal_bearing_model")
    _require(_number(base_yaw_offset_deg), "invalid_head_yaw_compensation")
    values = [base_yaw_offset_deg + sign * math.degrees(math.atan(slope * box[key] * frame["source_width"] + intercept))
              for key in ("x1", "x2")]
    return [min(values), max(values)]


def _bearing_center(track, frame, camera, base_yaw_offset_deg=0.0):
    """Project the pixel midpoint, not the mean of nonlinear edge angles."""
    _bearing_interval(track, frame, camera, base_yaw_offset_deg)
    box = track["bbox_normalized"]
    model = camera["horizontal_bearing_model"]
    u = (box["x1"] + box["x2"]) * frame["source_width"] / 2
    return base_yaw_offset_deg + model["robot_bearing_sign"] * math.degrees(
        math.atan(model["tan_slope_per_pixel"] * u + model["tan_intercept"]))


class PersonFusion:
    """Stateless resolution; a returned lock_context must be retained by its caller.

    ``scan`` holds a full LaserScan plus ``history`` containing earlier scans.
    ``camera`` contains K/D, calibration_id and verified image_mapping. Transform
    names follow T_destination_from_source and use ROS optical x-right/y-down/z-forward.
    ``range_association_profile`` is independent field validation, not an algorithm
    correctness probability. This version requires a static mounting/head pose
    during the synchronized window; a moving head needs pose-history compensation.
    """

    def __init__(self, config=None):
        self.config = dict(config or {})
        self.max_age = float(self.config.get("max_age_seconds", .5))
        self.max_skew = float(self.config.get("max_skew_seconds", .25))
        self.sound_age = float(self.config.get("max_sound_age_seconds", 1.0))
        self.max_lock_age = float(self.config.get("max_lock_age_seconds", .75))
        self.sound_tolerance = float(self.config.get("sound_bearing_tolerance_deg", 30))
        self.min_points = max(3, int(self.config.get("min_cluster_points", 3)))
        self.max_speed = float(self.config.get("max_relative_speed_m_s", 1.5))
        self.max_uncertainty = float(self.config.get("max_uncertainty_m", .35))

    def _time(self, value, now, name, camera=None, max_age=None):
        stamp = value.get("source_capture_mono", value.get("stamp_mono"))
        uncertainty_ms = value.get("source_time_uncertainty_ms", value.get("time_uncertainty_ms", 0))
        basis = value.get("source_timestamp_kind", value.get("timestamp_kind"))
        if not _number(stamp):
            timing = (camera or {}).get("timing_calibration", {})
            _require(timing.get("verified") is True and bool(timing.get("evidence_id"))
                     and _number(timing.get("latency_bound_ms")) and timing["latency_bound_ms"] >= 0
                     and _number(value.get("received_monotonic")), name+"_capture_time_unavailable")
            stamp = value["received_monotonic"]-timing["latency_bound_ms"]/2000
            uncertainty_ms = timing["latency_bound_ms"]/2
            basis = "independently_bounded_receipt_interval"
        _require(isinstance(basis, str) and basis and "unavailable" not in basis, name+"_timestamp_basis_unavailable")
        _require(_number(uncertainty_ms) and 0 <= uncertainty_ms <= self.max_skew*1000, name+"_time_uncertainty_unavailable")
        uncertainty = uncertainty_ms/1000
        age_limit = self.max_age if max_age is None else max_age
        _require(_number(age_limit) and self.max_age <= age_limit <= 1.0,
                 name+"_age_limit_invalid")
        _require(stamp <= now+.001 and now-stamp+uncertainty <= age_limit, name+"_stale")
        return float(stamp), uncertainty

    def _geometry(self, frame, camera, transforms):
        _require(camera.get("calibrated") is True and bool(camera.get("calibration_id")), "camera_calibration_unavailable")
        policy = self.config.get("range_association_profile", {})
        if policy.get("mode") == "empirical_horizontal_bearing_lidar_2d":
            model = camera.get("horizontal_bearing_model") or {}
            _require(model.get("verified") is True and bool(model.get("evidence_id")), "horizontal_bearing_model_unverified")
            _bearing_interval({"bbox_normalized":{"x1":.4,"y1":.1,"x2":.6,"y2":.9}}, frame, camera)
            _require(transforms.get("verified") is True and bool(transforms.get("calibration_id")), "extrinsics_unavailable")
            _require(transforms.get("static_during_window") is True, "dynamic_transform_history_unavailable")
            _require(bool(transforms.get("base_frame")) and bool(transforms.get("lidar_frame")), "lidar_transform_frame_mismatch")
            return None, _matrix(transforms.get("T_base_from_lidar"))
        k = camera.get("K", camera.get("k"))
        d = camera.get("D", camera.get("d", []))
        _require(isinstance(k, (list, tuple)) and len(k) == 9 and all(_number(v) for v in k)
                 and k[0] > 0 and k[4] > 0 and abs(k[6])+abs(k[7])+abs(k[8]-1) < 1e-6, "invalid_camera_intrinsics")
        model = camera.get("distortion_model")
        _require(model in ("plumb_bob", "none", "rational_polynomial"), "unsupported_camera_distortion")
        lengths = (8,) if model == "rational_polynomial" else (0, 4, 5)
        _require(isinstance(d, (list, tuple)) and len(d) in lengths and all(_number(v) for v in d), "invalid_camera_distortion")
        _require(camera.get("distortion_model") != "none" or not any(d), "invalid_camera_distortion")
        mapping = camera.get("image_mapping", {})
        _require(mapping.get("verified") is True and bool(mapping.get("evidence_id")), "image_mapping_unverified")
        _require(mapping.get("source_width") == frame.get("source_width")
                 and mapping.get("source_height") == frame.get("source_height")
                 and mapping.get("camera_width") == camera.get("width")
                 and mapping.get("camera_height") == camera.get("height")
                 and mapping.get("camera_calibration_id") == camera["calibration_id"], "image_mapping_mismatch")
        _require(transforms.get("verified") is True and bool(transforms.get("calibration_id")), "extrinsics_unavailable")
        _require(transforms.get("static_during_window") is True, "dynamic_transform_history_unavailable")
        _require(transforms.get("camera_frame") == camera.get("frame_id")
                 and bool(transforms.get("base_frame")), "camera_transform_frame_mismatch")
        return _matrix(transforms.get("T_camera_from_base")), _matrix(transforms.get("T_base_from_lidar"))

    def _head_pose(self, transforms, start, end, now):
        """Static extrinsics apply only at an observed, calibrated head pose.

        Head feedback currently has receipt timestamps. Its temporal coverage
        and feedback latency therefore need independent validation in the
        supplied reference profile; no dynamic kinematic chain is inferred.
        """
        reference = transforms.get("head_reference") or {}
        _require(reference.get("verified") is True and bool(reference.get("evidence_id")), "head_reference_unverified")
        _require(reference.get("transform_calibration_id") == transforms.get("calibration_id"), "head_reference_calibration_mismatch")
        names = ("yaw_deg", "pitch_deg", "yaw_tolerance_deg", "pitch_tolerance_deg", "max_age_ms", "max_sample_gap_ms")
        _require(all(_number(reference.get(key)) for key in names)
                 and 0 < reference["yaw_tolerance_deg"] <= 5 and 0 < reference["pitch_tolerance_deg"] <= 5
                 and 0 < reference["max_age_ms"] <= self.max_age*1000
                 and 0 < reference["max_sample_gap_ms"] <= self.max_skew*1000, "invalid_head_reference")
        samples = transforms.get("head_pose_samples")
        _require(isinstance(samples, (list, tuple)) and 1 <= len(samples) <= 128, "head_pose_unavailable")
        ordered, by_sequence = [], {}
        for sample in samples:
            _require(isinstance(sample, dict) and all(_number(sample.get(key)) for key in ("yaw_deg", "pitch_deg", "received_mono"))
                     and isinstance(sample.get("sequence"), int) and not isinstance(sample["sequence"], bool), "invalid_head_feedback")
            if sample["received_mono"] > now+.001:
                continue
            previous = by_sequence.get(sample["sequence"])
            _require(previous is None or previous == sample, "head_feedback_sequence_reused")
            if previous is None:
                ordered.append(sample)
                by_sequence[sample["sequence"]] = sample
        ordered.sort(key=lambda sample: sample["received_mono"])
        _require(ordered, "head_pose_unavailable")
        latest = ordered[-1]["received_mono"]
        _require(now-latest <= reference["max_age_ms"]/1000, "head_pose_stale")
        before = [index for index, sample in enumerate(ordered) if sample["received_mono"] <= start]
        max_gap = reference["max_sample_gap_ms"]/1000
        development_hold = "development_head_pitch_tolerance_deg" in transforms
        extrapolation = max(0., end-latest)
        _require(before and (latest >= end or development_hold and extrapolation <= max_gap),
                 "head_pose_window_uncovered")
        window = ordered[before[-1]:]
        latest_age_limit = (reference["max_age_ms"]/1000 if development_hold else max_gap)
        _require(now-latest <= latest_age_limit and all(0 < right["received_mono"]-left["received_mono"] <= max_gap+1e-9
            for left, right in zip(window, window[1:])), "head_pose_feedback_gap")
        compensation = transforms.get("head_yaw_compensation") or {}
        dynamic = compensation.get("enabled") is True
        if dynamic:
            # The empirical camera model produces a bearing relative to the
            # calibrated straight-ahead head pose.  A stable yaw is therefore
            # sufficient to rotate that interval into base_link; pitch remains
            # constrained because a 2-D LiDAR cannot compensate vertical aim.
            _require(compensation.get("scope") == "single_person_development"
                     and compensation.get("yaw_sign") in (-1, 1)
                     and _number(compensation.get("max_abs_yaw_deg"))
                     and 0 < compensation["max_abs_yaw_deg"] <= 90,
                     "head_yaw_compensation_unverified")
            _require(all(abs(sample["pitch_deg"]-reference["pitch_deg"])
                         <= reference["pitch_tolerance_deg"] for sample in window),
                     "outside_calibrated_head_pitch")
            _require(all(abs((sample["yaw_deg"]-window[0]["yaw_deg"]+180)%360-180)
                         <= reference["yaw_tolerance_deg"]
                         and abs(sample["pitch_deg"]-window[0]["pitch_deg"])
                         <= reference["pitch_tolerance_deg"] for sample in window),
                     "head_pose_changed_during_window")
            yaw_delta = (ordered[-1]["yaw_deg"]-reference["yaw_deg"]+180)%360-180
            _require(abs(yaw_delta) <= compensation["max_abs_yaw_deg"],
                     "head_yaw_outside_development_scope")
            base_yaw_offset = compensation["yaw_sign"] * yaw_delta
        else:
            for sample in window:
                _require(_angle_difference(sample["yaw_deg"], reference["yaw_deg"]) <= reference["yaw_tolerance_deg"]
                         and abs(sample["pitch_deg"]-reference["pitch_deg"]) <= reference["pitch_tolerance_deg"], "outside_calibrated_head_pose")
            _require(all(_angle_difference(sample["yaw_deg"], window[0]["yaw_deg"]) <= reference["yaw_tolerance_deg"]
                         and abs(sample["pitch_deg"]-window[0]["pitch_deg"]) <= reference["pitch_tolerance_deg"]
                         for sample in window), "head_pose_changed_during_window")
            base_yaw_offset = 0.0
        return {"reference_evidence_id":reference["evidence_id"], "reference_yaw_deg":reference["yaw_deg"],
            "reference_pitch_deg":reference["pitch_deg"], "latest_yaw_deg":ordered[-1]["yaw_deg"],
            "latest_pitch_deg":ordered[-1]["pitch_deg"], "feedback_age_ms":max(0.,now-latest)*1000,
            "samples":len(window), "coverage_start_mono":window[0]["received_mono"],
            "coverage_end_mono":latest, "timing_basis":"profile_verified_receipt_time_feedback",
            "coverage_extrapolation_ms":extrapolation*1000,
            "coverage_kind":"bounded_development_hold" if extrapolation else "measured_feedback",
            "dynamic_head_extrinsics_supported":dynamic,
            "base_yaw_offset_deg":base_yaw_offset,
            "compensation_scope":compensation.get("scope") if dynamic else None}

    def _range(self, scan, box, camera, transforms, camera_from_base, base_from_lidar, policy):
        _require(scan.get("frame_id") == transforms.get("lidar_frame"), "lidar_transform_frame_mismatch")
        ranges = scan.get("ranges")
        _require(isinstance(ranges, (list, tuple)) and 3 <= len(ranges) <= 20000, "raw_lidar_scan_unavailable")
        amin, inc, rmin, rmax = [scan.get(k) for k in ("angle_min", "angle_increment", "range_min", "range_max")]
        _require(all(_number(v) for v in (amin, inc, rmin, rmax)) and inc != 0 and 0 <= rmin < rmax, "invalid_lidar_geometry")
        points, selected = {}, []
        for index, distance in enumerate(ranges):
            if not _number(distance) or not rmin < distance < rmax:
                continue
            angle = amin+index*inc
            point = _point(base_from_lidar, [distance*math.cos(angle), distance*math.sin(angle), 0])
            pixel = _project(_point(camera_from_base, point), camera)
            radial = math.hypot(point[0], point[1])
            points[index] = (radial, point, pixel)
            if pixel and box[0] <= pixel[0] <= box[2] and box[1] <= pixel[1] <= box[3]:
                selected.append((radial, index, point))
        groups = []
        for item in sorted(selected):
            if not groups or item[0]-groups[-1][-1][0] > float(policy.get("cluster_range_gap_m", .2)):
                groups.append([])
            groups[-1].append(item)
        groups = [group for group in groups if len(group) >= self.min_points]
        _require(len(groups) == 1, "range_clusters_ambiguous" if len(groups) > 1 else "insufficient_lidar_support")
        group = groups[0]
        indices = sorted(item[1] for item in group)
        circular = abs(inc)*len(ranges) >= 2*math.pi-2*abs(inc)
        if circular:
            gaps = [(indices[(i+1)%len(indices)]-indices[i]) % len(ranges) for i in range(len(indices))]
            cut = max(range(len(gaps)), key=gaps.__getitem__)
            first, last = indices[(cut+1)%len(indices)], indices[cut]
        else:
            first, last = indices[0], indices[-1]
        radial = statistics.median(item[0] for item in group)
        jump = float(policy.get("min_depth_jump_m", .25))
        boundaries = []
        for index in (first-1, last+1):
            if circular:
                index %= len(ranges)
            neighbour = points.get(index)
            if neighbour is None:
                _require(policy.get("allow_no_return_boundary") is True, "foreground_boundary_unavailable")
                boundaries.append("validated_no_return")
            else:
                # A continuous same-depth surface extending through a box edge
                # is a wall/background candidate, not a verified person range.
                _require(neighbour[0]-radial >= jump, "surface_extends_beyond_person_box")
                boundaries.append("depth_jump")
        xy = [(item[2][0], item[2][1]) for item in group]
        width = max(math.dist(a, b) for a in xy for b in xy)
        _require(float(policy.get("min_width_m", .05)) <= width <= float(policy.get("max_width_m", .8)), "foreground_shape_unverified")
        position = [statistics.median(item[2][axis] for item in group) for axis in range(3)]
        spread = statistics.median(abs(item[0]-radial) for item in group)
        return {"point": position, "distance_m": math.hypot(*position[:2]), "points": len(group),
                "width_m": width, "spread_m": spread, "boundaries": boundaries}

    def _range_bearing(self, scan, interval, transforms, base_from_lidar, policy,
                       *, allow_unbounded_surface=False, reference_bearing=None):
        _require(scan.get("frame_id") == transforms.get("lidar_frame"), "lidar_transform_frame_mismatch")
        ranges = scan.get("ranges")
        _require(isinstance(ranges, (list, tuple)) and 3 <= len(ranges) <= 20000, "raw_lidar_scan_unavailable")
        amin, inc, rmin, rmax = [scan.get(k) for k in ("angle_min", "angle_increment", "range_min", "range_max")]
        _require(all(_number(v) for v in (amin, inc, rmin, rmax)) and inc != 0 and 0 <= rmin < rmax, "invalid_lidar_geometry")
        sign = policy.get("lidar_bearing_sign")
        _require(sign in (-1, 1), "invalid_lidar_bearing_sign")
        points, selected = {}, []
        for index, distance in enumerate(ranges):
            if not _number(distance) or not rmin < distance < rmax:
                continue
            angle = amin + index * inc
            point = _point(base_from_lidar, [distance * math.cos(angle), distance * math.sin(angle), 0])
            point = [point[0], sign * point[1], point[2]]
            radial = math.hypot(point[0], point[1])
            bearing = math.degrees(math.atan2(point[1], point[0]))
            points[index] = (radial, point, bearing)
            if interval[0] <= bearing <= interval[1]:
                selected.append((index, radial, point))
        groups = []
        gap = float(policy.get("cluster_range_gap_m", .2))
        for item in selected:
            if not groups or item[0] != groups[-1][-1][0] + 1 or abs(item[1] - groups[-1][-1][1]) > gap:
                groups.append([])
            groups[-1].append(item)
        groups = [group for group in groups if len(group) >= self.min_points]
        _require(groups, "insufficient_lidar_support")
        jump = float(policy.get("min_depth_jump_m", .25))
        circular = abs(inc) * len(ranges) >= 2 * math.pi - 2 * abs(inc)
        candidates, rejected = [], []
        # A person's angular box grows during approach. Applying that box to
        # the previous scan can include wall groups beside the narrower older
        # foreground. Those groups are not alternative person ranges unless
        # they pass the same boundary and shape checks as the foreground.
        for group in groups:
            try:
                first, last = group[0][0], group[-1][0]
                radial = statistics.median(item[1] for item in group)
                boundaries = []
                if allow_unbounded_surface:
                    boundaries.append("visual_interval_only")
                else:
                    for index in (first - 1, last + 1):
                        if circular:
                            index %= len(ranges)
                        neighbour = points.get(index)
                        if neighbour is None:
                            _require(policy.get("allow_no_return_boundary") is True, "foreground_boundary_unavailable")
                            boundaries.append("validated_no_return")
                        else:
                            _require(neighbour[0] - radial >= jump, "surface_extends_beyond_person_box")
                            boundaries.append("depth_jump")
                xy = [(item[2][0], item[2][1]) for item in group]
                width = max(math.dist(a, b) for a in xy for b in xy)
                if not allow_unbounded_surface:
                    _require(float(policy.get("min_width_m", .05)) <= width <= float(policy.get("max_width_m", .8)), "foreground_shape_unverified")
                position = [statistics.median(item[2][axis] for item in group) for axis in range(3)]
                spread = statistics.median(abs(item[1] - radial) for item in group)
                candidates.append({"point": position, "distance_m": math.hypot(*position[:2]), "points": len(group),
                    "width_m": width, "spread_m": spread, "boundaries": boundaries,
                    "bearing_interval_deg": interval,
                    "bearing_deg": math.degrees(math.atan2(position[1], position[0]))})
            except FusionUnavailable as error:
                rejected.append(str(error))
        _require(candidates, rejected[0] if rejected else "insufficient_lidar_support")
        if allow_unbounded_surface:
            _require(_number(reference_bearing), "visual_bearing_unavailable")
            selected = min(candidates, key=lambda item: (
                abs((item["bearing_deg"]-reference_bearing+180)%360-180),
                item["distance_m"]))
            selected["candidate_count"] = len(candidates)
            selected["selection"] = "closest_to_unique_visual_bearing"
            return selected
        _require(len(candidates) == 1, "range_clusters_ambiguous")
        return candidates[0]

    def resolve(self, vision, scan, camera, transforms, sound_context=None,
                target_track_id=None, lock_context=None, now_mono=None,
                association_mode=None):
        now = time.monotonic() if now_mono is None else now_mono
        base = {"available": False, "reason": None, "candidates": [], "target": None,
                "association_scope": "sound_visual_candidate", "identity_verified": False}
        try:
            _require(_number(now), "invalid_now")
            _require(isinstance(vision, dict) and vision.get("available", True) is True
                     and not vision.get("stale", False), "vision_unavailable")
            frame = vision.get("result", vision)
            _require(isinstance(frame, dict) and bool(frame.get("tracking_epoch")), "tracking_epoch_unavailable")
            post_aim = association_mode == "post_vendor_head_aim"
            observation_age = self.max_age
            if post_aim and _number(transforms.get("development_observation_max_age_seconds")):
                observation_age = float(transforms["development_observation_max_age_seconds"])
                _require(self.max_age <= observation_age <= 1.0,
                         "invalid_development_observation_age")
            vt, vu = self._time(frame, now, "vision", camera, max_age=observation_age)
            cfb, bfl = self._geometry(frame, camera, transforms)
            st, su = self._time(scan, now, "lidar", max_age=observation_age)
            _require(abs(st-vt)+su+vu <= self.max_skew, "sensor_time_mismatch")
            policy = self.config.get("range_association_profile", {})
            _require(policy.get("verified") is True and bool(policy.get("evidence_id"))
                     and policy.get("camera_calibration_id") == camera["calibration_id"]
                     and policy.get("transform_calibration_id") == transforms["calibration_id"], "range_association_unverified")
            previous = []
            history_age = self.max_age
            if post_aim and _number(transforms.get("development_range_history_max_age_seconds")):
                history_age = float(transforms["development_range_history_max_age_seconds"])
                _require(self.max_age <= history_age <= 1.0,
                         "invalid_development_range_history_age")
            for old in scan.get("history", []):
                try:
                    ot, ou = self._time(old, now, "lidar_history", max_age=history_age)
                    # The previous scan establishes short-term range
                    # consistency; it is not another projection of this exact
                    # camera frame.  In the single-static-caller post-aim mode,
                    # freshness plus the independently checked stable head
                    # pose are the relevant bounds.  Requiring it to overlap
                    # the same vision interval makes two ~5 Hz scans fit into
                    # a sub-100 ms window and is physically impossible on the
                    # robot.  Current scan/vision synchronization above remains
                    # mandatory.
                    if ot < st and (post_aim or abs(ot-vt)+ou+vu <= self.max_skew):
                        previous.append((ot, old))
                except FusionUnavailable:
                    continue
            _require(previous, "range_history_unavailable")
            pt, past = max(previous, key=lambda item: item[0])
            window_start, window_end = min(pt, st-su, vt-vu), max(st+su, vt+vu)
            if isinstance(sound_context, dict) and not post_aim:
                sound_stamp = sound_context.get("stamp_mono", sound_context.get("source_capture_mono"))
                sound_uncertainty = sound_context.get("time_uncertainty_ms", sound_context.get("source_time_uncertainty_ms"))
                if _number(sound_stamp) and _number(sound_uncertainty) and sound_uncertainty >= 0:
                    window_start = min(window_start, sound_stamp-sound_uncertainty/1000)
                    window_end = max(window_end, sound_stamp+sound_uncertainty/1000)
            base["head_pose_evidence"] = self._head_pose(transforms, window_start, window_end, now)
            tracks = [track for track in frame.get("tracks", []) if track.get("label") == "person"
                      and track.get("track_state") == "confirmed" and track.get("missed_frames") == 0
                      and _number(track.get("confidence")) and track["confidence"] >= .5]
            _require(tracks, "no_fresh_confirmed_people")
            for track in tracks:
                item = {"track_id": track.get("track_id"), "tracking_epoch": frame["tracking_epoch"], "range_available": False}
                try:
                    _require(track.get("tracking_epoch", frame["tracking_epoch"]) == frame["tracking_epoch"], "track_epoch_mismatch")
                    if policy.get("mode") == "empirical_horizontal_bearing_lidar_2d":
                        box = _bearing_interval(
                            track, frame, camera,
                            base["head_pose_evidence"].get("base_yaw_offset_deg", 0.0))
                        current = self._range_bearing(scan, box, transforms, bfl, policy)
                        before = self._range_bearing(past, box, transforms, bfl, policy)
                        box_key = "bearing_interval_deg"
                    else:
                        box = _camera_box(track, frame, camera)
                        current = self._range(scan, box, camera, transforms, cfb, bfl, policy)
                        before = self._range(past, box, camera, transforms, cfb, bfl, policy)
                        box_key = "bbox_camera"
                    delta = math.dist(current["point"][:2], before["point"][:2])
                    _require(delta <= .1+self.max_speed*(st-pt), "range_temporally_inconsistent")
                    uncertainty = max(.04, 3*current["spread_m"], delta/2)+self.max_speed*(abs(st-vt)+su+vu)
                    _require(uncertainty <= self.max_uncertainty, "range_uncertainty_too_large")
                    item.update(range_available=True, point=current["point"], distance_m=current["distance_m"],
                                uncertainty_m=uncertainty, **{box_key: box},
                                evidence={"lidar_points": current["points"], "foreground_width_m": current["width_m"],
                                          "foreground_boundaries": current["boundaries"], "range_delta_m": delta,
                                          "range_profile_id": policy["evidence_id"], "scan_times_mono": [pt, st]})
                except FusionUnavailable as error:
                    item["reason"] = str(error)
                base["candidates"].append(item)
            chosen = None
            if target_track_id is not None:
                _require(isinstance(lock_context, dict) and lock_context.get("schema") == "m1-person-geometric-lock/v1"
                         and bool(lock_context.get("association_evidence_id")), "target_lock_context_required")
                _require(lock_context.get("tracking_epoch") == frame["tracking_epoch"]
                         and lock_context.get("track_id") == target_track_id, "target_lock_epoch_mismatch")
                _require(lock_context.get("camera_calibration_id") == camera["calibration_id"]
                         and lock_context.get("transform_calibration_id") == transforms["calibration_id"], "target_lock_calibration_changed")
                last = lock_context.get("last_observation_mono")
                _require(_number(last) and last <= vt and now-last <= self.max_lock_age, "target_lock_stale")
                chosen = next((item for item in base["candidates"] if item["track_id"] == target_track_id), None)
                _require(chosen is not None, "locked_target_lost")
                _require(chosen["range_available"], chosen.get("reason", "locked_target_range_unavailable"))
                old_point = lock_context.get("last_position_base_m")
                _require(isinstance(old_point, dict) and _number(old_point.get("x")) and _number(old_point.get("y")), "invalid_target_lock")
                _require(math.dist(chosen["point"][:2], [old_point["x"], old_point["y"]])
                         <= .15+self.max_speed*(vt-last), "locked_target_position_jump")
                association_id = lock_context["association_evidence_id"]
                utterance_id = lock_context.get("utterance_id")
            else:
                _require(isinstance(sound_context, dict) and sound_context.get("valid") is True
                         and sound_context.get("calibrated") is True and bool(sound_context.get("utterance_id")), "current_utterance_sound_unavailable")
                if post_aim:
                    at = sound_context.get("stamp_mono")
                    _require(_number(at) and at <= vt and now-at <= float(
                        self.config.get("max_post_aim_sound_age_seconds", 10.0)),
                        "post_aim_sound_stale")
                else:
                    at, au = self._time(sound_context, now, "sound")
                    _require(now-at <= self.sound_age and abs(at-vt)+au+vu <= self.max_skew, "utterance_vision_time_mismatch")
                _require(sound_context.get("frame") == transforms.get("mic_frame")
                         and _number(sound_context.get("azimuth_deg")), "sound_frame_unavailable")
                mic = _matrix(transforms.get("T_base_from_mic"))
                _require(abs(mic[2][0])+abs(mic[2][1])+abs(mic[0][2])+abs(mic[1][2]) < .02, "sound_frame_tilt_unsupported")
                _require(all(item["range_available"] for item in base["candidates"]), "unresolved_visual_candidates")
                compatible = []
                for item in base["candidates"]:
                    p = _inverse_point(mic, item["point"])
                    bearing = math.degrees(math.atan2(p[1], p[0]))
                    item["sound_bearing_error_deg"] = _angle_difference(bearing, sound_context["azimuth_deg"])
                    if p[0] > 0 and item["sound_bearing_error_deg"] <= self.sound_tolerance:
                        compatible.append(item)
                _require(len(compatible) == 1, "sound_visual_ambiguous" if compatible else "sound_visual_mismatch")
                chosen = compatible[0]
                utterance_id = sound_context["utterance_id"]
                payload = [utterance_id, at, frame["tracking_epoch"], chosen["track_id"],
                           frame.get("source_frame_sequence"), association_mode]
                association_id = hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()[:24]
            point = chosen["point"]
            lock = {"schema": "m1-person-geometric-lock/v1", "association_evidence_id": association_id,
                    "utterance_id": utterance_id, "tracking_epoch": frame["tracking_epoch"], "track_id": chosen["track_id"],
                    "camera_calibration_id": camera["calibration_id"], "transform_calibration_id": transforms["calibration_id"],
                    "last_observation_mono": vt, "last_position_base_m": {"x": point[0], "y": point[1]}}
            target = {"track_id": chosen["track_id"], "tracking_epoch": frame["tracking_epoch"],
                      "position_base_m": {"x": point[0], "y": point[1]}, "frame": transforms["base_frame"],
                      "distance_m": chosen["distance_m"], "bearing_deg": math.degrees(math.atan2(point[1], point[0])),
                      "age_ms": (now-min(st, vt))*1000, "uncertainty_m": chosen["uncertainty_m"],
                      "range_scope": "projected_lidar_surface_candidate", "identity_verified": False,
                      "association_scope": "post_vendor_head_aim_single_person" if post_aim else "sound_visual_candidate",
                      "evidence": chosen["evidence"], "lock_context": lock}
            target["evidence"]["head_pose"] = base["head_pose_evidence"]
            base.update(available=True, target=target, lock_context=lock)
        except FusionUnavailable as error:
            base["reason"] = str(error)
        except (TypeError, KeyError, IndexError, ValueError, OverflowError):
            base["reason"] = "invalid_fusion_payload"
        return base
