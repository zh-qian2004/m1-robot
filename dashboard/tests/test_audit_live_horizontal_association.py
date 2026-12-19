import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dashboard/scripts/audit-live-horizontal-association.py"
SPEC = importlib.util.spec_from_file_location("audit_live_horizontal_association", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
PROFILE = {
    "schema": "m1-horizontal-bearing-profile/v1", "profile_id": "test",
    "component_verified": True,
    "model": {"verified": True, "source_width": 960, "source_height": 544,
              "tan_slope_per_pixel": 1 / 480, "tan_intercept": -1,
              "robot_bearing_sign": 1},
    "head_reference": {"yaw_deg_median": 0, "pitch_deg_median": -28},
    "lidar_mount_observation": {"observed_consistent": True, "yaw_deg": 0,
                                "translation": [0, 0, 0]},
}


def snapshot(sequence, person=False):
    tracks = []
    if person:
        tracks = [{"label": "person", "track_state": "confirmed", "missed_frames": 0,
                   "track_id": 7, "bbox": {"x1": 432, "x2": 528, "y1": 20, "y2": 500}}]
    ranges = [5.0] * 121
    for index in range(57, 64):
        ranges[index] = 2.0
    return {"server_mono": 10 + sequence,
        "vision": {"age_seconds": 0.05, "result": {"source_width": 960, "source_height": 544,
            "source_frame_sequence": sequence, "tracks": tracks}},
        "sensors": {"head": {"yaw_deg": 0, "pitch_deg": -28},
            "scan": {"sequence": sequence, "age_ms": 100, "valid_count": 121,
                "angle_min": -0.6, "angle_increment": 0.01, "range_min": 0.05,
                "range_max": 10, "ranges": ranges}}}


class AuditLiveHorizontalAssociationTest(unittest.TestCase):
    def run_audit(self, values):
        iterator = iter(copy.deepcopy(values))
        with mock.patch.object(MODULE, "_get", side_effect=lambda *_: next(iterator)), \
                mock.patch.object(MODULE.time, "sleep", return_value=None):
            return MODULE.audit("http://robot", copy.deepcopy(PROFILE), count=len(values), interval_seconds=0)

    def test_no_person_keeps_range_unverified(self):
        result = self.run_audit([snapshot(1), snapshot(2)])
        self.assertTrue(result["checks"]["fresh_advancing_lidar"])
        self.assertFalse(result["checks"]["visible_person_observed"])
        self.assertFalse(result["checks"]["range_association_verified"])
        self.assertEqual(result["decision"], "no_visible_person_for_live_association")

    def test_person_produces_diagnostic_cluster_without_promoting_verification(self):
        result = self.run_audit([snapshot(1, True), snapshot(2, True)])
        self.assertTrue(result["checks"]["candidate_lidar_cluster_observed"])
        self.assertFalse(result["checks"]["range_association_verified"])
        self.assertIn("requires_known-position_validation", result["decision"])


class ProductionGeometryAuditTest(unittest.TestCase):
    def setUp(self):
        from approach_replay_bridge import Clock
        from experimental_approach_replay import ExternalSources
        self.clock = Clock()
        self.clock.value = 100.
        self.profile = json.loads((ROOT/"dashboard/data/approach-calibration.json").read_text(encoding="utf-8"))
        self.config = json.loads((ROOT/"dashboard/config/dashboard.json").read_text(encoding="utf-8"))["person_approach"]
        self.bridge = SimpleNamespace(clock=self.clock, profile=self.profile, config=self.config, bearing=25.,
            scenario="arrival", person_visible_at=0., pending_head_pose=None,
            head_yaw_override=None, head_pitch_override=None, change_target_during_recovery=False)
        self.sources = ExternalSources(self.bridge)
        self.calls, self.token = [], None
        self.fault = None
        self.provider = MODULE.ApproachPerception(None,None,None,None,config={**self.config,"profile":self.profile})
        self.records, self.next_frame = [], 100.
        self.snapshot_count = 0

    def produce_records(self):
        """Synthetic continuously sampled production history, not extra HTTP head feedback."""
        current = self.clock()
        while self.next_frame <= current:
            self.clock.value = self.next_frame
            self.next_frame = round(self.next_frame+.05,9)
            if self.fault == "pre_enable_only" and self.snapshot_count > 0:
                continue
            if self.fault == "producer_stopped" and self.clock() > 100.8:
                continue
            self.sources.frame()
            if self.fault=="target_changed" and self.sources.sequence > 15:
                self.sources.vision["result"]["tracks"][0]["track_id"] = 9
            if self.fault=="epoch_changed" and self.sources.sequence > 15:
                self.sources.vision["result"]["tracking_epoch"] = "new-epoch"
                self.sources.vision["result"]["tracks"][0]["tracking_epoch"] = "new-epoch"
            if self.fault=="polar_mismatch": self.sources.native["raw"]["angle"] += 60.
            if self.fault=="late_polar_loss" and self.sources.sequence > 15: self.sources.native["valid"] = False
            if self.fault=="head_pitch": self.sources.sensors["head"]["pitch_deg"] = 0.
            if self.fault=="stale_scan": self.sources.sensors["scan"]["received_mono"] -= 5.
            if self.fault=="stale_vision": self.sources.vision["result"]["received_monotonic"] -= 1.
            if self.fault=="two_people": self.sources.vision["result"]["tracks"] *= 2
            if self.fault=="sparse_head" and self.records and self.sources.sequence % 8:
                self.sources.sensors["head"] = copy.deepcopy(self.records[-1]["sensors"]["head"])
            if self.fault=="frame_restart" and self.sources.sequence > 15:
                self.sources.vision["result"]["source_frame_sequence"] -= 15
            self.records.append({"collected_mono":self.clock(),"errors":{},
                "vision":self.provider._metadata_only("vision",self.sources.vision),
                "sensors":self.provider._metadata_only("sensors",self.sources.sensors),
                "native":self.provider._metadata_only("native",self.sources.native)})
        self.clock.value = current

    def request(self, path, payload=None, timeout=3):
        self.calls.append((path,copy.deepcopy(payload)))
        self.clock.value += .035
        self.produce_records()
        if path == "/api/approach/preflight":
            active = self.fault == "foreign_fullplan"
            return {"controller":{"active":False}, "perception":{"profile_id":self.profile["profile_id"]},
                "motion":{"robot":{"is_on_car":0 if self.fault=="not_mounted" else 1,
                    "is_on_charger":0,"is_charging":False,"left_wheel_speed":0,"right_wheel_speed":0}},
                "native_session":{"ready":True,"active":active,"preparation_owned":bool(self.token),
                    "preparation_id":self.token,"preparation":{"pending":False}}}
        if path == "/api/audio/head-tracking":
            return {"enabled":False,"vendor":{"ready":True,"active":False}}
        if path == "/api/approach/calibration/preparation":
            if payload["enabled"]:
                self.token = None if self.fault=="borrowed" else "our-token"
            else:
                assert payload["preparation_id"] == self.token
                self.token = None
            return {"preparation_id":self.token,"preparation_owned":bool(self.token),
                "preparation":{"ready":True,"pending":False,"borrowed":self.fault=="borrowed"}}
        if path != MODULE.OBSERVATIONS_PATH:
            raise AssertionError("Unexpected endpoint: "+path)
        if self.fault == "sample_error":
            raise RuntimeError("sample connection interrupted")
        self.snapshot_count += 1
        rows = copy.deepcopy([row for row in self.records if self.clock()-2 <= row["collected_mono"] <= self.clock()])
        value = {"schema":"m1-perception-observations/v1","server_mono":self.clock(),
            "profile_id":self.profile["profile_id"],"profile_fingerprint":self.provider.profile_fingerprint,
            "records":rows,"sound":{"fake_secret":"must not be retained"},"image":"must not be retained"}
        if self.fault=="invalid_schema": value["schema"]="unknown/v1"
        if self.fault=="profile_changed": value["profile_fingerprint"]="other-profile"
        if self.fault=="future_record": rows[-1]["collected_mono"]=self.clock()+.1
        if self.fault=="reordered_records": rows.reverse()
        if self.fault=="clock_restart" and self.snapshot_count>2: value["server_mono"]=100.
        return value

    def run_audit(self, **kwargs):
        return MODULE.production_audit("http://not-called",self.profile,self.config,
            request=self.request,clock=self.clock,sleep=lambda n:setattr(self.clock,"value",self.clock()+n),
            **kwargs)

    def test_default_plan_does_not_call_robot(self):
        result = self.run_audit()
        self.assertFalse(result["executed"])
        self.assertEqual(self.calls,[])

    def test_real_fusion_at_three_yaws_without_fabricated_call_or_motion_lock(self):
        for bearing in (-25.,0.,25.):
            with self.subTest(bearing=bearing):
                self.setUp(); self.bridge.bearing=bearing
                result=self.run_audit(execute=True,seconds=2.)
                self.assertTrue(result["passed"],{k:v for k,v in result.items() if k not in ("samples","head_samples")})
                self.assertGreater(result["matching_observations"],1)
                last=result["observations"][-1]
                self.assertAlmostEqual(last["candidate"]["bearing_deg"],bearing,delta=.5)
                self.assertEqual(last["expected_call_gate"],"current_utterance_sound_unavailable")
                self.assertFalse(result["caller_binding_verified"] or result["movement_requested"] or result["motion_ready"])
                self.assertTrue(result["cleanup_confirmed"])
                self.assertNotIn("lock_context",json.dumps(result))
                self.assertNotIn("must not be retained",json.dumps(result))
                self.assertFalse(hasattr(MODULE,"HeadMonitor"))
                self.assertNotIn("/api/approach/calibration/sample",[path for path,_ in self.calls])
                self.assertNotIn("/api/approach/sensors",[path for path,_ in self.calls])
                self.assertTrue(all(row["collected_mono"] > result["post_preparation_anchor_mono"]
                                    for row in result["samples"]))
                self.assertLess(result["samples"][-1]["collected_mono"],last["evaluated_robot_mono"])
                writes=[row for row in self.calls if row[1] is not None]
                self.assertEqual(writes,[("/api/approach/calibration/preparation",{"enabled":True}),
                    ("/api/approach/calibration/preparation",{"enabled":False,"preparation_id":"our-token"})])

    def test_changed_identity_or_invalid_geometry_cannot_pass(self):
        for fault in ("target_changed","epoch_changed","polar_mismatch","late_polar_loss",
                      "head_pitch","stale_scan","stale_vision","two_people","sparse_head"):
            with self.subTest(fault=fault):
                self.setUp(); self.fault=fault
                result=self.run_audit(execute=True,seconds=2.)
                self.assertFalse(result["passed"],result)
                self.assertTrue(result["cleanup_confirmed"])
                self.assertIsNone(self.token)

    def test_guard_blocks_before_preparation(self):
        for fault in ("not_mounted","foreign_fullplan"):
            with self.subTest(fault=fault):
                self.setUp();self.fault=fault
                result=self.run_audit(execute=True)
                self.assertFalse(result["passed"])
                self.assertFalse(any(payload for _,payload in self.calls))

    def test_request_error_releases_only_owned_preparation(self):
        self.fault="sample_error"
        result=self.run_audit(execute=True,seconds=2.)
        self.assertIn("sample connection interrupted",result["error"])
        self.assertTrue(result["cleanup_confirmed"])
        self.assertIsNone(self.token)

    def test_final_normal_response_can_finish_after_sampling_deadline(self):
        original = self.request
        def ordinary_latency(path,payload=None,timeout=3):
            if path == MODULE.OBSERVATIONS_PATH:
                latency = .15
                if timeout < latency:
                    self.clock.value += timeout
                    raise TimeoutError("healthy response exceeded artificially shortened timeout")
                self.clock.value += latency-.035
            return original(path,payload,timeout)
        self.request = ordinary_latency
        result = self.run_audit(execute=True,seconds=2.)
        self.assertTrue(result["passed"],result.get("error"))
        self.assertGreater(result["matching_observations"],0)
        self.assertGreater(result["sampling_elapsed_seconds"],2.)
        self.assertLessEqual(result["sampling_elapsed_seconds"],2.15)
        self.assertGreater(result["elapsed_seconds"],result["sampling_elapsed_seconds"])
        self.assertTrue(result["cleanup_confirmed"])

    def test_invalid_cache_contract_rejected_and_own_preparation_released(self):
        for fault in ("invalid_schema","profile_changed","future_record","reordered_records",
                      "clock_restart","frame_restart"):
            with self.subTest(fault=fault):
                self.setUp(); self.fault=fault
                result=self.run_audit(execute=True,seconds=2.)
                self.assertFalse(result["passed"])
                self.assertIn("error",result)
                self.assertTrue(result["cleanup_confirmed"])
                self.assertIsNone(self.token)

    def test_pre_enable_records_are_not_used_as_fresh_prepared_polar(self):
        self.fault="pre_enable_only"
        result=self.run_audit(execute=True,seconds=1.)
        self.assertFalse(result["passed"])
        self.assertEqual(result["samples"],[])
        self.assertTrue(result["observations"])
        self.assertTrue(all(row["reason"]=="no_post_preparation_records" for row in result["observations"]))
        self.assertTrue(result["cleanup_confirmed"])

    def test_stopped_producer_is_evaluated_at_server_time_without_restamping(self):
        self.fault="producer_stopped"
        result=self.run_audit(execute=True,seconds=2.)
        self.assertGreater(result["matching_observations"],0)
        self.assertFalse(result["passed"])
        self.assertIn("vision_stale",result["observations"][-1]["blocking_reasons"])
        self.assertGreater(result["observations"][-1]["evaluated_robot_mono"]-
                           result["samples"][-1]["collected_mono"],1.)
        self.assertTrue(result["cleanup_confirmed"])

    def test_lost_enable_reply_cannot_claim_cleanup_or_guess_owner(self):
        original = self.request
        def reply_lost(path,payload=None,timeout=3):
            value = original(path,payload,timeout)
            if path == "/api/approach/calibration/preparation" and payload.get("enabled"):
                raise TimeoutError("enable reply lost after acceptance")
            return value
        self.request = reply_lost
        result = self.run_audit(execute=True,seconds=2.)
        self.assertFalse(result["passed"])
        self.assertTrue(result["preparation_attempted"])
        self.assertFalse(result["cleanup_confirmed"])
        self.assertIn("enable reply lost",result["error"])
        self.assertEqual(self.token,"our-token")
        self.assertIsNone(result["sampling_elapsed_seconds"])
        self.assertEqual([payload for _,payload in self.calls if payload],[{"enabled":True}])

    def test_borrowed_producer_is_never_disabled(self):
        self.fault="borrowed"
        result=self.run_audit(execute=True,seconds=2.)
        self.assertTrue(result["passed"],{k:v for k,v in result.items() if k not in ("samples","head_samples")})
        writes=[payload for _,payload in self.calls if payload]
        self.assertEqual(writes,[{"enabled":True}])


if __name__ == "__main__":
    unittest.main()
