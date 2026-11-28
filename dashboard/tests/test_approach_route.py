import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from approach_route import audit_geometric_route


def verified(evidence_id, **values):
    return {"verified": True, "evidence_id": evidence_id, **values}


def profile():
    return verified("route-test",
        command_axes=verified("axes-test", forward="move_forward", left="strafe_left",
                              right="strafe_right", stop="motion_stop"),
        vehicle_footprint=verified("footprint-test", half_width_m=.3),
        travel_observation=verified("odom-test", kind="fresh_odometry", maximum_age_ms=500.),
        obstacle_clearance=verified("clearance-test", minimum_clearance_m=.25),
        independent_stop=verified("stop-test", command_id="motion_stop",
                                  fresh_wheel_feedback_required=True),
        max_target_age_ms=500., max_target_uncertainty_m=.25,
        lateral_tolerance_m=.1, sensor_max_age_ms=700., business_max_age_ms=3000.)


def association(x=2., y=.4):
    return {"available": True, "target_lock_verified": True,
            "lock_context": {"association_evidence_id": "association-test",
                             "utterance_id": "session-a:turn-a"},
            "utterance_binding": {"utterance_id": "session-a:turn-a"},
            "target": {"frame": "base_link", "track_id": 4, "tracking_epoch": "epoch-a",
                       "position_base_m": {"x": x, "y": y}, "uncertainty_m": .08,
                       "age_ms": 100.}}


def sensors():
    return {"business": {"received_age_ms": 20., "is_on_car": 1, "is_on_charger": 0,
                         "is_charging": 0, "is_lift": 0},
            "scan": {"timestamp_valid": True, "age_ms": 30., "sequence": 3,
                     "valid_count": 400},
            "route_corridor_clearance": verified("corridor-test", clear=True, scan_sequence=3),
            "vehicle": {"received_age_ms": 10., "sequence": 5, "left_speed_raw": 0,
                        "right_speed_raw": 0, "left_fault": 0, "right_fault": 0}}


class GeometricRouteAuditTests(unittest.TestCase):
    def audit(self, current_association=None, current_sensors=None, current_profile=None, **kwargs):
        return audit_geometric_route(
            association() if current_association is None else current_association,
            sensors() if current_sensors is None else current_sensors,
            profile() if current_profile is None else current_profile,
            call_event_id="call-test", **kwargs,
        )

    def test_missing_physical_evidence_fails_closed_without_commands(self):
        value = self.audit(current_profile={})
        self.assertFalse(value["dry_run_ready"])
        self.assertFalse(value["movement_authorized"])
        self.assertEqual(value["candidate_phases"], [])
        for reason in ("geometric_motion_route_unverified", "vehicle_footprint_unverified",
                       "travel_observation_unverified", "independent_stop_unverified"):
            self.assertIn(reason, value["blocking_reasons"])

    def test_verified_inputs_produce_lateral_then_forward_dry_run_only(self):
        value = self.audit()
        self.assertTrue(value["dry_run_ready"], value)
        self.assertFalse(value["movement_authorized"])
        self.assertEqual([item["command_id"] for item in value["candidate_phases"]],
                         ["strafe_left", "move_forward"])
        self.assertTrue(value["execution_contract"]["open_loop_duration_commands_forbidden"])

    def test_right_target_selects_right_axis_and_close_target_holds(self):
        value = self.audit(current_association=association(y=-.4))
        self.assertEqual(value["candidate_phases"][0]["command_id"], "strafe_right")
        close = self.audit(current_association=association(x=1.1, y=0.))
        self.assertTrue(close["dry_run_ready"])
        self.assertEqual(close["candidate_phases"][0]["kind"], "hold_position")

    def test_charging_or_missing_bound_caller_blocks_route(self):
        unsafe = sensors(); unsafe["business"]["is_charging"] = 1
        value = self.audit(current_sensors=unsafe)
        self.assertIn("charging_or_charger_state_unverified", value["blocking_reasons"])
        unbound = association(); unbound["target_lock_verified"] = False
        value = self.audit(current_association=unbound)
        self.assertIn("geometric_caller_target_unavailable", value["blocking_reasons"])

    def test_fresh_scan_without_same_scan_corridor_proof_still_blocks(self):
        current = sensors(); current.pop("route_corridor_clearance")
        value = self.audit(current_sensors=current)
        self.assertIn("route_corridor_clearance_unavailable", value["blocking_reasons"])
        self.assertFalse(value["dry_run_ready"])

    def test_target_behind_is_not_converted_to_unverified_rotation(self):
        value = self.audit(current_association=association(x=-1.))
        self.assertIn("target_behind_unplannable_without_verified_rotation", value["blocking_reasons"])
        self.assertEqual(value["candidate_phases"], [])

    def test_explicit_call_event_and_matching_utterance_binding_are_required(self):
        value = audit_geometric_route(association(), sensors(), profile())
        self.assertIn("call_event_id_required", value["blocking_reasons"])
        self.assertFalse(value["dry_run_ready"])
        mismatched = association()
        mismatched["lock_context"]["utterance_id"] = "session-a:other-turn"
        value = self.audit(current_association=mismatched)
        self.assertIn("call_event_binding_unverified", value["blocking_reasons"])
        self.assertIn("geometric_caller_target_unavailable", value["blocking_reasons"])


if __name__ == "__main__":
    unittest.main()
