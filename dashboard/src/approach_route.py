"""Read-only audit boundary for a repository-owned geometric approach route.

The module can describe a closed-loop route candidate from an already-bound
person target.  It never dispatches vendor commands and never authorizes
motion.  Missing physical evidence remains an explicit blocker.
"""
from __future__ import annotations

import copy
import math


SCHEMA = "m1-geometric-route-audit/v1"
ALLOWED_AXES = {
    "forward": "move_forward",
    "left": "strafe_left",
    "right": "strafe_right",
    "stop": "motion_stop",
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _verified(value):
    return (isinstance(value, dict) and value.get("verified") is True
            and isinstance(value.get("evidence_id"), str) and bool(value["evidence_id"].strip()))


def _fresh(value, maximum):
    return _finite(value) and 0 <= value <= maximum


def _component_blockers(profile):
    blockers = []
    if not _verified(profile):
        blockers.append("geometric_motion_route_unverified")
    axes = profile.get("command_axes") if isinstance(profile, dict) else None
    if (not _verified(axes) or any(axes.get(key) != value for key, value in ALLOWED_AXES.items())):
        blockers.append("geometric_command_axes_unverified")
    footprint = profile.get("vehicle_footprint") if isinstance(profile, dict) else None
    if (not _verified(footprint) or not _finite(footprint.get("half_width_m"))
            or not .1 <= footprint["half_width_m"] <= 1.):
        blockers.append("vehicle_footprint_unverified")
    travel = profile.get("travel_observation") if isinstance(profile, dict) else None
    if (not _verified(travel) or travel.get("kind") not in ("fresh_odometry", "verified_vehicle_mileage")
            or not _finite(travel.get("maximum_age_ms")) or travel["maximum_age_ms"] <= 0):
        blockers.append("travel_observation_unverified")
    clearance = profile.get("obstacle_clearance") if isinstance(profile, dict) else None
    if (not _verified(clearance) or not _finite(clearance.get("minimum_clearance_m"))
            or clearance["minimum_clearance_m"] <= 0):
        blockers.append("obstacle_clearance_unverified")
    stop = profile.get("independent_stop") if isinstance(profile, dict) else None
    if (not _verified(stop) or stop.get("command_id") != "motion_stop"
            or stop.get("fresh_wheel_feedback_required") is not True):
        blockers.append("independent_stop_unverified")
    return blockers


def audit_geometric_route(association, sensors, route_profile, *, stop_distance_m=1.2,
                          call_event_id=None):
    """Return an auditable plan candidate without moving or reserving hardware."""
    association = association if isinstance(association, dict) else {}
    sensors = sensors if isinstance(sensors, dict) else {}
    route_profile = route_profile if isinstance(route_profile, dict) else {}
    blockers = _component_blockers(route_profile)
    if not _finite(stop_distance_m) or not 1.2 <= stop_distance_m <= 2.0:
        blockers.append("stop_distance_invalid")

    target = association.get("target") if isinstance(association.get("target"), dict) else {}
    lock_context = association.get("lock_context") if isinstance(association.get("lock_context"), dict) else {}
    utterance_binding = (association.get("utterance_binding")
                         if isinstance(association.get("utterance_binding"), dict) else {})
    bound_utterance_id = utterance_binding.get("utterance_id")
    if not isinstance(call_event_id, str) or not call_event_id.strip():
        blockers.append("call_event_id_required")
        call_binding_valid = False
    else:
        call_binding_valid = (isinstance(bound_utterance_id, str) and bool(bound_utterance_id.strip())
                              and lock_context.get("utterance_id") == bound_utterance_id)
        if not call_binding_valid:
            blockers.append("call_event_binding_unverified")
    position = target.get("position_base_m") if isinstance(target.get("position_base_m"), dict) else {}
    x, y = position.get("x"), position.get("y")
    uncertainty, age = target.get("uncertainty_m"), target.get("age_ms")
    target_valid = (association.get("available") is True
                    and association.get("target_lock_verified") is True
                    and call_binding_valid
                    and bool(lock_context.get("association_evidence_id"))
                    and target.get("frame") == "base_link"
                    and all(_finite(value) for value in (x, y, uncertainty, age))
                    and uncertainty >= 0 and age >= 0)
    if not target_valid:
        blockers.append("geometric_caller_target_unavailable")
    else:
        max_age = route_profile.get("max_target_age_ms")
        max_uncertainty = route_profile.get("max_target_uncertainty_m")
        if not _finite(max_age) or age > max_age:
            blockers.append("geometric_target_stale")
        if not _finite(max_uncertainty) or uncertainty > max_uncertainty:
            blockers.append("geometric_target_uncertainty_excessive")
        if x <= 0:
            blockers.append("target_behind_unplannable_without_verified_rotation")

    business = sensors.get("business") if isinstance(sensors.get("business"), dict) else {}
    scan = sensors.get("scan") if isinstance(sensors.get("scan"), dict) else {}
    vehicle = sensors.get("vehicle") if isinstance(sensors.get("vehicle"), dict) else {}
    sensor_age = route_profile.get("sensor_max_age_ms", 700.)
    business_age = route_profile.get("business_max_age_ms", 3000.)
    if not _finite(sensor_age) or sensor_age <= 0:
        sensor_age = 700.
    if not _finite(business_age) or business_age <= 0:
        business_age = 3000.
    if not _fresh(business.get("received_age_ms"), business_age):
        blockers.append("business_state_unavailable")
    if business.get("is_on_car") not in (1, True):
        blockers.append("not_on_vehicle")
    if business.get("is_on_charger") not in (0, False) or business.get("is_charging") not in (0, False):
        blockers.append("charging_or_charger_state_unverified")
    if business.get("is_lift") not in (None, 0, False):
        blockers.append("robot_lifted")
    if (scan.get("timestamp_valid") is not True or not _fresh(scan.get("age_ms"), sensor_age)
            or not isinstance(scan.get("sequence"), int) or scan.get("valid_count", 0) <= 0):
        blockers.append("scan_unavailable")
    corridor = sensors.get("route_corridor_clearance")
    if (not _verified(corridor) or corridor.get("clear") is not True
            or corridor.get("scan_sequence") != scan.get("sequence")):
        blockers.append("route_corridor_clearance_unavailable")
    if (not _fresh(vehicle.get("received_age_ms"), sensor_age)
            or not isinstance(vehicle.get("sequence"), int)
            or not all(_finite(vehicle.get(key)) for key in ("left_speed_raw", "right_speed_raw"))):
        blockers.append("vehicle_feedback_unavailable")
    if vehicle.get("left_fault") not in (0, False) or vehicle.get("right_fault") not in (0, False):
        blockers.append("vehicle_fault_unverified")

    # Stable order and no duplicate reasons make the result diff/audit friendly.
    blockers = list(dict.fromkeys(blockers))
    target_summary = None
    intent = None
    phases = []
    if target_valid:
        distance = math.hypot(x, y)
        bearing = math.degrees(math.atan2(y, x))
        target_summary = {
            "track_id": target.get("track_id"),
            "tracking_epoch": target.get("tracking_epoch"),
            "position_base_m": {"x": x, "y": y},
            "distance_m": distance,
            "bearing_deg": bearing,
            "uncertainty_m": uncertainty,
            "age_ms": age,
            "association_evidence_id": lock_context.get("association_evidence_id"),
            "bound_utterance_id": bound_utterance_id,
        }
        intent = {
            "desired_stop_distance_m": stop_distance_m if _finite(stop_distance_m) else None,
            "forward_remaining_m": (max(0., x - stop_distance_m)
                                    if _finite(stop_distance_m) else None),
            "lateral_remaining_m": y,
            "already_within_stop_bound": distance - uncertainty <= stop_distance_m,
        }

    dry_run_ready = not blockers
    if dry_run_ready:
        lateral_tolerance = route_profile.get("lateral_tolerance_m")
        if not _finite(lateral_tolerance) or not .02 <= lateral_tolerance <= .5:
            blockers.append("lateral_tolerance_invalid")
            dry_run_ready = False
        elif intent["already_within_stop_bound"]:
            phases.append({"kind": "hold_position", "command_id": None,
                           "stop_condition": "target_surface_within_stop_bound"})
        else:
            if abs(y) > lateral_tolerance:
                phases.append({
                    "kind": "observed_lateral_alignment",
                    "command_id": route_profile["command_axes"]["left" if y > 0 else "right"],
                    "stop_command_id": route_profile["command_axes"]["stop"],
                    "stop_condition": f"abs(target_y_base_m)<={lateral_tolerance:g}",
                })
            phases.append({
                "kind": "observed_forward_approach",
                "command_id": route_profile["command_axes"]["forward"],
                "stop_command_id": route_profile["command_axes"]["stop"],
                "stop_condition": "target_distance_minus_uncertainty<=desired_stop_distance",
            })

    return {
        "schema": SCHEMA,
        "call_event_id": call_event_id if isinstance(call_event_id, str) else None,
        "route_mode": "repository_geometric_target_closed_loop_candidate",
        "dry_run_only": True,
        "dry_run_ready": dry_run_ready,
        "movement_requested": False,
        "movement_started": False,
        "movement_authorized": False,
        "blocking_reasons": blockers,
        "target": target_summary,
        "intent": intent,
        "candidate_phases": copy.deepcopy(phases),
        "execution_contract": {
            "open_loop_duration_commands_forbidden": True,
            "each_phase_requires_fresh_target_scan_vehicle_and_travel_observation": True,
            "each_phase_terminates_with_independent_motion_stop": True,
            "this_endpoint_dispatches_commands": False,
        },
    }
