"""Default current-view FullPlan route with simulated vendor hardware."""
import unittest

from approach_replay_bridge import ReplayBridge


class ApproachReplayBridgeTest(unittest.TestCase):
    def run_scenario(self, scenario, **kwargs):
        bridge = ReplayBridge(scenario=scenario, **kwargs)
        self.addCleanup(bridge.close)
        utterance = {"session_id": "integration-session", "turn_id": "integration-turn",
                     "selection_mode": "current_view"}
        status, result = bridge.request("POST", "/api/approach/start", {
            "utterance": utterance, "client_request_id": "integration-call",
            "reason": "offline replay, simulated hardware",
        })
        self.assertEqual(status, 202, result)
        self.assertFalse(result["started"])
        for _ in range(160):
            status, result = bridge.request("GET", "/api/approach/status")
            self.assertEqual(status, 200, result)
            if not result.get("active"):
                break
        self.assertFalse(result.get("active"), result)
        return bridge, result

    def test_shipped_caller_route_uses_native_target_and_native_arrival(self):
        for bearing in (-30., 0., 30.):
            with self.subTest(bearing=bearing):
                bridge, result = self.run_scenario("arrival", bearing_deg=bearing)
                self.assertEqual(result["perception_mode"], "vendor_polar")
                self.assertEqual(result["state"], "arrived", result)
                self.assertEqual(result["target"]["source"], "/audio_track/polar_target")
                self.assertEqual(result["native_feedback"], 11)
                self.assertTrue(result["physical_stop_confirmed"])
                self.assertTrue(result["native_stop_confirmed"])
                self.assertTrue(result["completion_confirmed"])
                self.assertTrue(result["started"])
                self.assertEqual(result["head_search"], {})
                self.assertFalse(bridge.session.active)
                self.assertFalse(bridge.session.prepared)

    def test_missing_target_releases_preparation_without_start(self):
        bridge, result = self.run_scenario("native_missing")
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["reason"], "native_target_unavailable")
        self.assertEqual([c["action"] for c in bridge.session.calls],
                         ["prepare_perception", "release_preparation"])

    def test_fullplan_rejection_never_claims_motion(self):
        bridge, result = self.run_scenario("fullplan_failed")
        self.assertEqual(result["reason"], "native_start_unconfirmed")
        self.assertFalse(result["started"])
        self.assertFalse(result["completion_confirmed"])
        self.assertFalse(bridge.session.prepared)

    def test_target_loss_after_start_stops_without_claiming_arrival(self):
        bridge, result = self.run_scenario("target_lost")
        self.assertEqual(result["state"], "failed", result)
        self.assertTrue(result["native_start_accepted"])
        self.assertFalse(result["started"])
        self.assertFalse(result["completion_confirmed"])
        self.assertTrue(result["physical_stop_confirmed"])
        self.assertTrue(result["native_stop_confirmed"])
        self.assertTrue(any(x["action"] == "MOTION_STOP" for x in bridge.motion.calls))

    def test_unrelated_routes_cannot_reach_real_services(self):
        bridge = ReplayBridge()
        self.addCleanup(bridge.close)
        status, result = bridge.request("POST", "/api/audio/speak", {"text": "must never play"})
        self.assertEqual(status, 403)
