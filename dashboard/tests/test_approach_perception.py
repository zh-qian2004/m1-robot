"""Synthetic time/association tests; these do not certify robot calibration."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from approach_perception import (ApproachPerception, CALL_EVENT_SCHEMA, SCHEMA,
                                 bind_vision_capture_header, call_event_id)
from test_person_fusion import fixture
from test_person_fusion import ROBOT_D


class Clock:
    value = 10.
    def __call__(self): return self.value


class Sources:
    def __init__(self, clock):
        self.clock = clock
        self.counter = 0
        self.vision = self.sound = self.sensors = self.native = {}
    def latest_tracks(self): return 200, copy.deepcopy(self.vision)
    def snapshot(self): return copy.deepcopy(self.sound)
    def sensor_snapshot(self, **kwargs):
        self.sensor_snapshot_options = kwargs
        return copy.deepcopy(self.sensors)
    def native_target(self): return copy.deepcopy(self.native)
    def set_frame(self, now, *, sound_valid=True, sound_label="front", sound_angle=0.,
                  epoch="epoch-a", track_id=1, native_angle=0.):
        self.clock.value = now
        self.counter += 1
        config, frame, scan, camera, transforms, sound = fixture()
        frame.update(tracking_epoch=epoch, source_frame_sequence=self.counter,
            source_capture_mono=now-.02, received_monotonic=now)
        frame["tracks"][0].update(track_id=track_id, tracking_epoch=epoch)
        scan.pop("history")
        scan.pop("stamp_mono")
        scan.update(captured_mono=now-.02, received_mono=now, timestamp_valid=True,
            timestamp_source="message_header_ros_clock", sequence=self.counter)
        self.vision = {"available":True, "stale":False, "result":frame}
        self.sensors = {"scan":scan, "camera":{"k":camera["K"], "d":camera["D"],
            **{key:camera[key] for key in ("width", "height", "frame_id", "distortion_model")}},
            "head":{"yaw_deg":0.,"pitch_deg":0.,"received_mono":now,"sequence":self.counter}}
        self.sound = {"valid":sound_valid, "calibrated":True, "calibration":{"calibrated":True},
            "azimuth_deg":sound_angle if sound_valid else None, "label":sound_label if sound_valid else None,
            "frame":"mic_array", "source":"srp_phat_empirical", "candidate_accepted":sound_valid,
            "candidate_label":sound_label if sound_valid else None,
            "analysis_window":{"start_mono":now-.34, "end_mono":now-.02, "timestamp_kind":"capture_end_estimate"},
            "noise_profile_id":"noise-a", "processing_version":"test-v1", "quality_score":.9}
        self.native = {"valid":True, "source":"vendor_visual_person", "age_ms":0.,
            "raw":{"angle":native_angle, "distance":2.0}, "azimuth_deg":native_angle,
            "distance_m":2., "frame":"base_link", "angle_convention":"vendor_unverified"}


def make_profile():
    config, _, _, camera, transforms, _ = fixture()
    profile = {"schema":SCHEMA, "profile_id":"synthetic-only", "camera":camera, "transforms":transforms,
        "fusion_config":config,
        "timing":{name:{"verified":True, "evidence_id":"synthetic-timing-"+name,
                        "time_uncertainty_ms":2., "latency_bound_ms":20.}
                  for name in ("vision", "lidar", "sound")},
        "native_target_mapping":{"verified":True,"evidence_id":"synthetic-native",
            "angle_unit":"degrees", "angle_sign":1, "angle_offset_deg":0., "distance_unit":"m",
            "frame":"base_link", "bearing_tolerance_deg":5., "distance_tolerance_m":.2,
            "timing":{"verified":True,"evidence_id":"synthetic-native-time","latency_bound_ms":20.}}}
    profile["timing"]["sound"].update(upstream_latency_verified=True, bias_ms=0., expected_timestamp_kind="capture_end_estimate")
    profile["timing"]["utterance"]={"verified":True,"evidence_id":"synthetic-ros-aec-timing",
        "upstream_latency_verified":True,"bias_ms":0.,"time_uncertainty_ms":2.,
        "expected_timing_source":"ros_arrival_rechunked"}
    return profile


def utterance(start=9.2,end=9.8):
    return {"session_id":"session-a", "turn_id":"turn-a", "start_captured_mono":start,
        "end_captured_mono":end, "discontinuity":False, "upstream_latency_verified":False,
        "timing_uncertainty_ms":None, "timing_source":"ros_arrival_rechunked", "audio_rechunk_uncertainty_ms":20.}


class ApproachPerceptionTest(unittest.TestCase):
    def build(self, profile=None):
        clock=Clock();source=Sources(clock)
        provider=ApproachPerception(source,source,source,source.native_target,
            config={"profile":make_profile() if profile is None else profile},clock=clock)
        return provider,source,clock

    def populate(self, provider, source, **kwargs):
        for index in range(11):
            source.set_frame(9.+index/10,**kwargs)
            self.assertTrue(provider.poll_once())

    def test_binds_captured_utterance_at_window_centre_then_tracks_same_epoch(self):
        provider,source,clock=self.build()
        self.populate(provider,source)
        result=provider.acquire(utterance())
        self.assertTrue(result["available"],result)
        self.assertTrue(result["target_lock_verified"],result)
        self.assertTrue(result["native_target_lock_verified"],result)
        self.assertFalse(result["identity_verified"])
        self.assertGreaterEqual(result["utterance_binding"]["sound_measurements"],2)
        self.assertEqual(result["target"]["epoch"],"epoch-a")
        self.assertTrue(result["target"]["range_verified"])
        self.assertLess(result["target"]["age_ms"],100)
        source.set_frame(10.1,sound_valid=False)
        provider.poll_once()
        followed=provider.track(result["lock_context"])
        self.assertTrue(followed["available"],followed)
        self.assertEqual(followed["target"]["track_id"],result["target"]["track_id"])
        self.assertNotEqual(followed["target"]["sequence"],result["target"]["sequence"])
        self.assertEqual(followed["lock_context"]["association_evidence_id"],result["lock_context"]["association_evidence_id"])

    def test_static_call_event_resolves_without_requesting_motion(self):
        provider,source,_=self.build()
        self.populate(provider,source)
        captured=utterance()
        captured.update(audio_instance_id="audio-a", speaker_turn_id="speaker-a",
            audio_start_sequence=100, audio_end_sequence=130)
        result=provider.resolve_call(captured)
        self.assertEqual(result["schema"],CALL_EVENT_SCHEMA)
        self.assertEqual(result["status"],"resolved")
        self.assertEqual(result["call_event_id"],call_event_id(captured))
        self.assertTrue(result["target_lock_verified"])
        self.assertTrue(result["native_target_lock_verified"])
        self.assertTrue(result["motion_ready"])
        self.assertFalse(result["movement_requested"])
        self.assertFalse(result["movement_started"])
        self.assertEqual(result["target"]["track_id"],1)
        self.assertEqual(result["utterance"]["audio_start_sequence"],100)

    def test_static_call_event_fails_closed_and_keeps_audit_id(self):
        provider,source,_=self.build()
        self.populate(provider,source,sound_valid=False)
        captured=utterance()
        result=provider.resolve_call(captured)
        self.assertEqual(result["status"],"needs_target")
        self.assertEqual(result["call_event_id"],call_event_id(captured))
        self.assertFalse(result["target_lock_verified"])
        self.assertFalse(result["motion_ready"])
        self.assertFalse(result["movement_requested"])
        self.assertIsNone(result["target"])
        self.assertIn(result["reason"],result["blocking_reasons"])

    def test_call_direction_binds_same_utterance_without_moving_or_needing_vision(self):
        provider,source,_=self.build()
        self.populate(provider,source,sound_angle=35.,sound_label="left")
        captured=utterance()
        result=provider.resolve_sound_direction(captured)
        self.assertTrue(result["available"],result)
        self.assertEqual(result["call_event_id"],call_event_id(captured))
        self.assertAlmostEqual(result["azimuth_deg"],35.)
        self.assertEqual(result["sector"],"left")
        self.assertIsNone(result["vendor_head_aim"]["action"])
        self.assertAlmostEqual(result["vendor_head_aim"]["expected_yaw_deg"],35.)
        self.assertFalse(result["vendor_head_aim"]["commanded_by_repository"])
        self.assertFalse(result["movement_requested"])
        self.assertFalse(result["movement_started"])
        self.assertFalse(result["head_command_requested"])

    def test_vendor_headonly_person_result_is_single_person_direction_fallback(self):
        profile=make_profile()
        profile["transforms"]["head_yaw_compensation"]={
            "enabled":True,"scope":"single_person_development",
            "yaw_sign":1,"max_abs_yaw_deg":45.}
        profile["fusion_config"]["max_post_aim_sound_age_seconds"]=10.
        provider,source,_=self.build(profile)
        self.populate(provider,source,sound_valid=False)
        search={
            "completed":True,"person_observed":True,"stop_confirmed":True,
            "feedback":5,"started_mono":9.79,"completed_mono":9.81,
            "head_after":{"yaw":0.,"pitch":-2.},
        }

        direction=provider.resolve_sound_direction(utterance(),vendor_head_search=search)
        result=provider.prelock_call(utterance(),vendor_head_search=search)

        self.assertTrue(direction["available"],direction)
        self.assertEqual(direction["direction_source"],"vendor_head_person_observed")
        self.assertEqual(direction["association_anchor_mono"],9.81)
        self.assertEqual(direction["sound_measurements"],0)
        self.assertEqual(result["status"],"locked",result)
        self.assertTrue(result["motion_ready"],result)

    def test_vendor_headonly_requires_complete_owned_search_receipt(self):
        provider,source,_=self.build()
        self.populate(provider,source,sound_valid=False)
        base={
            "completed":True,"person_observed":True,"stop_confirmed":True,
            "feedback":5,"started_mono":9.79,"completed_mono":9.81,
            "head_after":{"yaw":0.,"pitch":0.},
        }
        for field,value in (("person_observed",False),("stop_confirmed",False),
                            ("feedback",3),("completed_mono",20.)):
            search={**base,field:value}
            with self.subTest(field=field):
                result=provider.resolve_sound_direction(utterance(),vendor_head_search=search)
                self.assertFalse(result["available"])
                self.assertEqual(result["reason"],"vendor_head_direction_unavailable")

    def visual_search_fixture(self, source_name, *, sound_valid=False, sound_angle=0.):
        profile=make_profile()
        profile["camera"]["horizontal_bearing_model"]={
            "verified":True,"evidence_id":"synthetic-horizontal",
            "kind":"detector_pixel_tangent_affine","source_width":640,"source_height":480,
            "tan_slope_per_pixel":1/400,"tan_intercept":-.8,"robot_bearing_sign":-1}
        profile["transforms"]["head_yaw_compensation"]={
            "enabled":True,"scope":"single_person_development","yaw_sign":1,"max_abs_yaw_deg":45.}
        profile["fusion_config"]["max_post_aim_sound_age_seconds"]=10.
        provider,source,clock=self.build(profile)
        self.populate(provider,source,sound_valid=sound_valid,sound_angle=sound_angle)
        frame=next(item["vision"]["result"] for item in provider.history
                   if abs(item["collected_mono"]-9.8)<1e-6)
        evidence={"track_id":1,"tracking_epoch":"epoch-a",
            "source_frame_sequence":frame["source_frame_sequence"],
            "received_monotonic":frame["received_monotonic"],
            "source_capture_mono":frame.get("source_capture_mono"),
            "head_settled_mono":9.75,"head_yaw_deg":0.,"head_pitch_deg":0.}
        search={"completed":True,"person_observed":True,"stop_confirmed":True,
            "evidence_source":source_name,"visual_evidence":evidence,
            "feedback":None if source_name=="current_view_visual" else 6,
            "started_mono":9.6,"completed_mono":9.81,"head_after":{"yaw":0.,"pitch":0.}}
        return provider,source,clock,search

    def test_local_visual_sources_bind_exact_person_without_fabricating_vendor_feedback(self):
        for source_name in ("current_view_visual","vendor_concurrent_visual"):
            with self.subTest(source=source_name):
                provider,_,_,search=self.visual_search_fixture(source_name)
                direction=provider.resolve_sound_direction(utterance(),vendor_head_search=search)
                self.assertTrue(direction["available"],direction)
                self.assertEqual(direction["direction_source"],source_name)
                self.assertEqual(direction["search_target_identity"],{"track_id":1,"tracking_epoch":"epoch-a"})
                self.assertEqual(direction["vendor_head_aim"]["feedback"],search["feedback"])
                self.assertEqual(direction["vendor_head_aim"]["commanded_by_repository"],
                                 source_name=="vendor_concurrent_visual")
                self.assertEqual(direction["vendor_head_aim"]["action"],
                                 None if source_name=="current_view_visual" else "/start_to_control_head")
                result=provider.prelock_call(utterance(),vendor_head_search=search)
                self.assertEqual(result["status"],"locked",result)
                self.assertTrue(result["native_target_lock_verified"],result)
                self.assertTrue(result["motion_ready"],result)
                self.assertFalse(result["movement_started"])

    def test_visual_direction_uses_person_pixel_offset_and_head_yaw(self):
        provider,_,_,search=self.visual_search_fixture("current_view_visual")
        search["visual_evidence"]["head_yaw_deg"]=20.
        search["head_after"]["yaw"]=20.
        receipt=search["visual_evidence"]["received_monotonic"]
        for row in provider.history:
            if row["vision"]["result"]["received_monotonic"]==receipt:
                row["vision"]["result"]["tracks"][0]["bbox_normalized"].update(x1=.3,x2=.4)
        result=provider.resolve_sound_direction(utterance(),vendor_head_search=search)
        self.assertTrue(result["available"],result)
        # Person left of optical centre adds positive bearing to head yaw.
        self.assertGreater(result["azimuth_deg"],30.)
        self.assertLess(result["azimuth_deg"],40.)

    def test_new_visual_evidence_rejects_missing_stale_mismatched_or_changed_pose(self):
        for source_name in ("current_view_visual","vendor_concurrent_visual"):
            for field,value in (("source_frame_sequence",999),("received_monotonic",9.79),
                    ("received_monotonic",9.7),("tracking_epoch","other"),("track_id",99),
                    ("head_yaw_deg",2.),("head_pitch_deg",2.),("head_settled_mono",9.9),
                    ("source_capture_mono",9.5)):
                with self.subTest(source=source_name,field=field,value=value):
                    provider,_,_,search=self.visual_search_fixture(source_name)
                    search["visual_evidence"][field]=value
                    result=provider.resolve_sound_direction(utterance(),vendor_head_search=search)
                    self.assertFalse(result["available"],result)
            for field,value in (("completed",False),("stop_confirmed",False),("person_observed",False),
                    ("started_mono",9.9),("completed_mono",11.),("head_after",{"yaw":0.})):
                with self.subTest(source=source_name,field=field,value=value):
                    provider,_,_,search=self.visual_search_fixture(source_name)
                    search[field]=value
                    self.assertFalse(provider.resolve_sound_direction(utterance(),vendor_head_search=search)["available"])

    def test_new_visual_evidence_requires_matching_confirmed_history_and_valid_capture(self):
        for mutation in ("missing_history","stale_history","different_track_epoch","unconfirmed",
                         "capture_mismatch","old_receipt"):
            with self.subTest(mutation=mutation):
                provider,_,clock,search=self.visual_search_fixture("current_view_visual")
                receipt=search["visual_evidence"]["received_monotonic"]
                if mutation=="old_receipt":
                    clock.value=10.7
                    search["completed_mono"]=10.7
                for row in provider.history:
                    vision=row["vision"];frame=vision["result"]
                    if frame["received_monotonic"]!=receipt:
                        continue
                    if mutation=="missing_history": frame["source_frame_sequence"]=-1
                    if mutation=="stale_history": vision["stale"]=True
                    if mutation=="different_track_epoch": frame["tracks"][0]["tracking_epoch"]="other"
                    if mutation=="unconfirmed": frame["tracks"][0]["track_state"]="tentative"
                    if mutation=="capture_mismatch": frame["source_capture_mono"]=9.79
                self.assertFalse(provider.resolve_sound_direction(utterance(),vendor_head_search=search)["available"])

    def test_visual_fastpath_cannot_replace_captured_call_or_be_injected_in_utterance(self):
        provider,_,_,search=self.visual_search_fixture("current_view_visual")
        absent=provider.prelock_call({},vendor_head_search=search)
        self.assertEqual(absent["reason"],"captured_utterance_required")
        injected={**utterance(),"vendor_head_search":search,"visual_evidence":search["visual_evidence"]}
        result=provider.prelock_call(injected)
        self.assertEqual(result["reason"],"utterance_sound_measurements_insufficient")
        self.assertFalse(result["motion_ready"])

    def test_current_view_call_uses_internal_visual_evidence_without_audio_capture(self):
        provider, _, _, search = self.visual_search_fixture("current_view_visual")
        command = {"session_id": "session-1", "turn_id": "turn-1", "selection_mode": "current_view"}
        direction = provider.resolve_sound_direction(command, vendor_head_search=search)
        self.assertTrue(direction["available"], direction)
        self.assertEqual(direction["search_target_identity"]["track_id"], 1)
        self.assertEqual(direction["sound_measurements"], 0)
        result = provider.prelock_call(command, vendor_head_search=search)
        self.assertEqual(result["status"], "locked", result)
        self.assertEqual(result["target"]["track_id"], 1)
        self.assertFalse(provider.resolve_sound_direction({**command, "vendor_head_search": search})["available"])
        acoustic = {"session_id": "session-1", "turn_id": "turn-1"}
        self.assertEqual(provider.resolve_sound_direction(acoustic)["reason"], "utterance_capture_interval_invalid")
        search["visual_evidence"]["track_id"] = 99
        self.assertFalse(provider.resolve_sound_direction(command, vendor_head_search=search)["available"])

    def test_visual_fastpath_identity_remains_bound_with_sufficient_sound(self):
        for sound_valid in (False,True):
            for source_name in ("current_view_visual","vendor_concurrent_visual"):
                with self.subTest(sound_valid=sound_valid,source=source_name):
                    provider,source,_,search=self.visual_search_fixture(source_name,sound_valid=sound_valid)
                    direction=provider.resolve_sound_direction(utterance(),vendor_head_search=search)
                    self.assertTrue(direction["available"],direction)
                    self.assertEqual(direction["search_target_identity"]["track_id"],1)
                    self.assertEqual(direction["association_anchor_mono"],9.81)
                    self.assertEqual(direction["direction_source"],source_name)
                    self.assertEqual(direction["sound_measurements"],0)
                    source.set_frame(10.1,sound_valid=sound_valid,track_id=2)
                    provider.poll_once()
                    result=provider.prelock_call(utterance(),vendor_head_search=search)
                    self.assertEqual(result["reason"],"head_search_target_changed")
                    self.assertFalse(result["motion_ready"])

    def test_vendor_head_result_ignores_repository_sound_but_invalid_visual_is_rejected(self):
        provider,_,_,search=self.visual_search_fixture("current_view_visual",sound_valid=True,sound_angle=45.)
        conflict=provider.resolve_sound_direction(utterance(),vendor_head_search=search)
        self.assertTrue(conflict["available"],conflict)
        self.assertEqual(conflict["direction_source"],"current_view_visual")
        self.assertEqual(conflict["sound_measurements"],0)
        provider,_,_,search=self.visual_search_fixture("current_view_visual",sound_valid=True)
        search["visual_evidence"]["track_id"]=99
        invalid=provider.resolve_sound_direction(utterance(),vendor_head_search=search)
        self.assertEqual(invalid["reason"],"vendor_head_direction_unavailable")
        self.assertFalse(invalid["available"])

    def test_current_view_uses_lidar_position_even_when_vendor_polar_is_available(self):
        provider, _, _, search = self.visual_search_fixture("current_view_visual")
        search["visual_evidence"]["person_selection"] = "image_center"
        provider.profile["fusion_config"]["range_association_profile"]["lidar_bearing_sign"] = 1
        provider.config["development_motion"] = {
            "enabled": True, "allow_fullplan_target_acquisition_probe": True,
            "allow_unique_track_reassociation": True,
        }
        provider.config["development_native_target"] = {
            "enabled": True, "evidence_id": "synthetic-polar", "angle_unit": "degrees",
            "angle_sign": 1, "angle_offset_deg": 0., "distance_unit": "m",
            "frame": "base_link", "latency_bound_ms": 100.,
            "bearing_tolerance_deg": 15., "distance_tolerance_m": .5,
        }
        for record in provider.history:
            record["native"]["raw"]["distance"] = 2.05
            people = record["vision"]["result"]["tracks"]
            people.append({**people[0], "track_id": 2,
                           "bbox_normalized": {"x1": .1, "y1": .3, "x2": .2, "y2": .7}})
        direction = provider.resolve_sound_direction(utterance(), vendor_head_search=search)
        self.assertEqual(direction["search_target_identity"]["track_id"], 1)
        polar = provider._fast_vendor_polar_lock(provider.history[-1], direction=direction,
                                                 identity=direction["search_target_identity"])
        self.assertTrue(polar["available"], polar)
        result = provider.prelock_call(utterance(), vendor_head_search=search)
        self.assertTrue(result["motion_ready"], result)
        self.assertEqual(result["target"]["range_scope"], "current_visual_lidar_fullplan_probe")
        self.assertNotEqual(result["target"]["distance_m"], 2.05)
        self.assertEqual(result["target"]["track_id"], 1)
        self.assertEqual(result["lock_context"]["person_selection"], "image_center")
        latest = copy.deepcopy(provider.history[-1])
        latest["vision"]["result"]["tracks"].pop(0)
        lost = provider._fullplan_probe_lock(latest, lock_context=result["lock_context"], now=provider.clock())
        self.assertEqual(lost["reason"], "locked_target_lost")

        for record in provider.history:
            record["native"]["raw"]["distance"] = 3.0
        result = provider.prelock_call(utterance(), vendor_head_search=search)
        self.assertFalse(result["motion_ready"], result)
        self.assertEqual(result["reason"], "native_target_geometric_mismatch")

        for record in provider.history:
            record["sensors"]["scan"]["timestamp_valid"] = False
        result = provider.prelock_call(utterance(), vendor_head_search=search)
        self.assertFalse(result["motion_ready"], result)
        self.assertEqual(result["reason"], "scan_unavailable")

    def test_visual_fastpath_rejects_same_track_id_after_tracker_restart(self):
        for sound_valid in (False,True):
            for source_name in ("current_view_visual","vendor_concurrent_visual"):
                with self.subTest(sound_valid=sound_valid,source=source_name):
                    provider,source,_,search=self.visual_search_fixture(source_name,sound_valid=sound_valid)
                    source.set_frame(10.1,sound_valid=sound_valid,track_id=1,epoch="epoch-b")
                    provider.poll_once()
                    result=provider.prelock_call(utterance(),vendor_head_search=search)
                    self.assertEqual(result["reason"],"head_search_target_changed")
                    self.assertFalse(result["motion_ready"])

    def test_small_pitch_allowance_is_explicit_and_development_only(self):
        profile = make_profile()
        profile["transforms"]["head_reference"]["pitch_tolerance_deg"] = .5
        profile["transforms"]["head_yaw_compensation"] = {
            "enabled":True, "scope":"single_person_development", "yaw_sign":1,
            "max_abs_yaw_deg":45.}
        provider, source, _ = self.build(profile)
        provider.config["development_perception"] = {"head_pitch_tolerance_deg":1.}
        for index in range(11):
            source.set_frame(9.+index/10)
            source.sensors["head"]["pitch_deg"] = .7
            provider.poll_once()
        strict = provider._resolve_record(provider.history[-1], list(provider.history), now=10.)
        self.assertFalse(strict["available"], strict)
        self.assertEqual(strict["reason"], "outside_calibrated_head_pitch")
        result = provider.prelock_call(utterance())
        self.assertEqual(result["status"], "locked", result)
        self.assertEqual(result["head_pose"]["development_pitch_tolerance_deg"], 1.)
        self.assertEqual(provider.profile["transforms"]["head_reference"]["pitch_tolerance_deg"], .5)

    def test_call_direction_rejects_back_hemisphere_and_ambiguous_turn(self):
        provider,source,_=self.build()
        self.populate(provider,source,sound_angle=120.,sound_label="back")
        behind=provider.resolve_sound_direction(utterance())
        self.assertFalse(behind["available"])
        self.assertEqual(behind["reason"],"caller_behind_not_supported")
        provider,source,_=self.build()
        for index in range(11):
            contradictory=index == 7
            source.set_frame(9.+index/10,
                sound_angle=45. if contradictory else 0.,
                sound_label="left" if contradictory else "front")
            provider.poll_once()
        ambiguous=provider.resolve_sound_direction(utterance())
        self.assertFalse(ambiguous["available"])
        self.assertEqual(ambiguous["reason"],"utterance_sound_direction_ambiguous")

    def test_post_vendor_head_aim_prelock_uses_fresh_observation_without_motion(self):
        profile=make_profile()
        profile["transforms"]["head_yaw_compensation"]={
            "enabled":True,"scope":"single_person_development",
            "yaw_sign":1,"max_abs_yaw_deg":45.}
        profile["fusion_config"]["max_post_aim_sound_age_seconds"]=10.
        provider,source,_=self.build(profile)
        self.populate(provider,source)
        result=provider.prelock_call(utterance())
        self.assertEqual(result["status"],"locked",result)
        self.assertTrue(result["target_lock_verified"])
        self.assertTrue(result["native_target_lock_verified"])
        self.assertTrue(result["motion_ready"])
        self.assertEqual(result["target"]["association_scope"],"post_vendor_head_aim_single_person")
        self.assertFalse(result["movement_requested"])
        self.assertFalse(result["movement_started"])

    def test_inputs_pair_vision_with_timestamped_scans_across_poll_records(self):
        provider,source,_=self.build()
        # The detector publishes a delayed frame while LiDAR keeps advancing.
        # The newest HTTP record is deliberately mismatched; two prior scans
        # are valid for the detector capture interval.
        for now in (9.4,9.5,9.6,9.7,9.8,9.9,10.0):
            source.set_frame(now)
            source.vision["result"]["source_capture_mono"]=9.72
            source.sensors["scan"]["captured_mono"]=now
            provider.poll_once()
        records=provider._records(recent_seconds=1.)
        for record in records:
            record["vision"]["result"]["source_capture_mono"]=9.72

        _,scan,_,_=provider._inputs(records[-1],records,development=True)

        self.assertAlmostEqual(scan["stamp_mono"],9.9)
        self.assertTrue(any(abs(old["stamp_mono"]-9.8)<1e-9 for old in scan["history"]))
        self.assertNotAlmostEqual(scan["stamp_mono"],10.0)

    def test_prelock_uses_later_poll_record_for_already_captured_lidar_scan(self):
        profile=make_profile()
        profile["transforms"]["head_yaw_compensation"]={
            "enabled":True,"scope":"single_person_development",
            "yaw_sign":1,"max_abs_yaw_deg":45.}
        profile["fusion_config"]["max_post_aim_sound_age_seconds"]=10.
        provider,source,_=self.build(profile)
        for index in range(11):
            now=9.+index/10
            source.set_frame(now)
            # Match the robot: the scan header is about 320 ms behind its ROS
            # receipt.  A scan captured with an earlier vision frame is first
            # visible to the provider in a later HTTP poll record.
            source.sensors["scan"]["captured_mono"]=now-.32
            provider.poll_once()

        result=provider.prelock_call(utterance())

        self.assertEqual(result["status"],"locked",result)
        self.assertTrue(result["motion_ready"],result)

    def test_inputs_never_borrow_scan_captured_after_vision_record_collection(self):
        provider,source,_=self.build()
        for now in (9.6,9.7,9.8):
            source.set_frame(now)
            provider.poll_once()
        records=provider._records(recent_seconds=1.)
        target=records[0]
        target["vision"]["result"]["source_capture_mono"]=9.58
        records[-1]["sensors"]["scan"]["captured_mono"]=9.9

        _,scan,_,_=provider._inputs(target,records,development=True)

        self.assertLessEqual(scan["stamp_mono"],target["collected_mono"]+.001)
        self.assertNotAlmostEqual(scan["stamp_mono"],9.9)

    def test_development_pairing_uses_common_receipt_clock_when_capture_latency_is_unverified(self):
        profile=make_profile()
        profile["timing"]["vision"]={"verified":False,"reason":"unverified"}
        profile["timing"]["lidar"]={"verified":False,"reason":"unverified"}
        clock=Clock();source=Sources(clock)
        provider=ApproachPerception(source,source,source,source.native_target,
            config={"profile":profile,"development_perception":{
                "allow_receipt_timing":True,"time_uncertainty_ms":80.}},clock=clock)
        source.set_frame(10.)
        source.vision["result"].update(source_capture_mono=9.4,
            source_timestamp_kind="unverified_camera_capture")
        source.sensors["scan"].update(captured_mono=9.5,received_mono=9.99,
            timestamp_source="message_header_ros_clock")
        provider.poll_once()
        records=provider._records(recent_seconds=1.)

        vision,scan,_,_=provider._inputs(records[-1],records,development=True)
        frame=vision["result"]

        self.assertAlmostEqual(frame["stamp_mono"],frame["received_monotonic"])
        self.assertAlmostEqual(scan["stamp_mono"],scan["received_mono"])
        self.assertEqual(frame["timestamp_kind"],"local_receipt_single_person_development")
        self.assertEqual(scan["timestamp_kind"],"local_receipt_single_person_development")

    def test_prelock_does_not_copy_old_lidar_backlog(self):
        provider,source,_=self.build()
        self.populate(provider,source)
        class PoisonOldScan:
            def __deepcopy__(self,memo):raise AssertionError("old scan copied on prelock path")
        provider.history.appendleft({"collected_mono":-15.,"sound":{},
                                     "sensors":{"scan":{"ranges":PoisonOldScan()}}})

        result=provider.prelock_call(utterance())

        self.assertTrue(result["available"],result)

    def test_development_prelock_uses_documented_vendor_polar_contract_without_authorizing_strict_profile(self):
        profile=make_profile()
        profile["native_target_mapping"]={"verified":False,"reason":"strict_mapping_unverified"}
        profile["transforms"]["head_yaw_compensation"]={
            "enabled":True,"scope":"single_person_development",
            "yaw_sign":1,"max_abs_yaw_deg":45.}
        profile["fusion_config"]["max_post_aim_sound_age_seconds"]=10.
        clock=Clock();source=Sources(clock)
        provider=ApproachPerception(source,source,source,source.native_target,config={
            "profile":profile,
            "development_native_target":{
                "enabled":True,"scope":"single_person_front_hemisphere_development",
                "evidence_id":"vendor-fullplan-polar-contract:test",
                "angle_field":"angle","angle_unit":"degrees","angle_sign":1,
                "angle_offset_deg":0.,"distance_field":"distance","distance_unit":"m",
                "frame":"base_link","bearing_tolerance_deg":15.,"distance_tolerance_m":.5,
                "max_time_skew_ms":300.,"latency_bound_ms":120.,
            }},clock=clock)
        self.populate(provider,source)
        # The startup path must not wait for historical LiDAR/head fusion once
        # the unique visual person and the vendor's own polar target agree.
        for record in provider.history:
            record["sensors"]["scan"]={}
            record["sensors"]["scan_history"]=[]
            record["sensors"]["head"]={}
            record["sensors"]["head_history"]=[]
        result=provider.prelock_call(utterance())
        self.assertTrue(result["available"],result)
        self.assertTrue(result["native_target_lock_verified"],result)
        self.assertTrue(result["native_target_evidence"]["fast_start"],result)
        self.assertEqual(result["target"]["range_scope"],"vendor_fullplan_polar_target")
        self.assertEqual(result["native_target_evidence"]["mapping_evidence_id"],
                         "vendor-fullplan-polar-contract:test")
        self.assertEqual(result["native_target_evidence"]["timing_scope"],
                         "single_person_front_hemisphere_development")
        self.assertIsInstance(result["lock_context"],dict)
        self.assertFalse(provider.status()["motion_authorized"])

        source.set_frame(10.1,sound_valid=False)
        source.sensors["scan"]={}
        source.sensors["head"]={}
        provider.poll_once()
        followed=provider.track(result["lock_context"],development=True)
        self.assertTrue(followed["available"],followed)
        self.assertTrue(followed["native_target_lock_verified"],followed)
        self.assertEqual(followed["lock_context"]["association_evidence_id"],
                         result["lock_context"]["association_evidence_id"])

    def test_fast_vendor_polar_lock_rejects_stale_mismatched_or_ambiguous_input(self):
        profile=make_profile()
        config={
            "profile":profile,
            "development_native_target":{
                "enabled":True,"scope":"single_person_front_hemisphere_development",
                "evidence_id":"vendor-fullplan-polar-contract:test",
                "angle_field":"angle","angle_unit":"degrees","angle_sign":1,
                "angle_offset_deg":0.,"distance_field":"distance","distance_unit":"m",
                "frame":"base_link","bearing_tolerance_deg":15.,"distance_tolerance_m":.5,
                "max_time_skew_ms":300.,"latency_bound_ms":120.,
            },
            "development_perception":{"max_observation_age_seconds":1.},
        }
        clock=Clock();source=Sources(clock)
        provider=ApproachPerception(source,source,source,source.native_target,
                                    config=config,clock=clock)
        source.set_frame(10.)
        provider.poll_once()
        record=provider._records()[-1]
        direction={"azimuth_deg":0.,"call_event_id":"call-test","utterance_id":"turn-test"}

        stale=copy.deepcopy(record)
        stale["native"]["age_ms"]=1000.
        self.assertEqual(provider._fast_vendor_polar_lock(
            stale,direction=direction,now=10.)["reason"],"native_target_time_mismatch")

        mismatched=copy.deepcopy(record)
        mismatched["native"]["raw"]["angle"]=30.
        self.assertEqual(provider._fast_vendor_polar_lock(
            mismatched,direction=direction,now=10.)["reason"],"native_target_geometric_mismatch")

        ambiguous=copy.deepcopy(record)
        second=copy.deepcopy(ambiguous["vision"]["result"]["tracks"][0])
        second["track_id"]=2
        ambiguous["vision"]["result"]["tracks"].append(second)
        self.assertEqual(provider._fast_vendor_polar_lock(
            ambiguous,direction=direction,now=10.)["reason"],
            "native_target_visual_selection_ambiguous")

    def test_fullplan_probe_uses_unique_visual_and_current_lidar_without_native_polar(self):
        profile=make_profile()
        profile["camera"]["horizontal_bearing_model"]={
            "verified":True,"evidence_id":"synthetic-horizontal",
            "kind":"detector_pixel_tangent_affine","source_width":640,"source_height":480,
            "tan_slope_per_pixel":1/400,"tan_intercept":-.8,"robot_bearing_sign":-1}
        profile["fusion_config"]["range_association_profile"].update(
            mode="empirical_horizontal_bearing_lidar_2d",lidar_bearing_sign=1)
        profile["native_target_mapping"]={"verified":False,"reason":"unverified"}
        profile["transforms"]["head_yaw_compensation"]={
            "enabled":True,"scope":"single_person_development",
            "yaw_sign":1,"max_abs_yaw_deg":45.}
        profile["fusion_config"]["max_post_aim_sound_age_seconds"]=10.
        clock=Clock();source=Sources(clock)
        provider=ApproachPerception(source,source,source,source.native_target,config={
            "profile":profile,
            "development_native_target":{
                "enabled":True,"scope":"single_person_front_hemisphere_development",
                "evidence_id":"vendor-fullplan-polar-contract:test",
                "angle_field":"angle","angle_unit":"degrees","angle_sign":1,
                "angle_offset_deg":0.,"distance_field":"distance","distance_unit":"m",
                "frame":"base_link","bearing_tolerance_deg":15.,"distance_tolerance_m":.5,
                "max_time_skew_ms":300.,"latency_bound_ms":120.,
            },
            "development_perception":{
                "max_observation_age_seconds":1.,"head_pitch_tolerance_deg":1.},
            "development_motion":{
                "enabled":True,"allow_fullplan_target_acquisition_probe":True,
                "probe_direction_tolerance_deg":15.},
        },clock=clock)
        self.populate(provider,source)
        for record in provider.history:
            record["native"].update(valid=False,reason="target_lost")
            record["native"]["raw"].update(distance=-1.,has_face=False)
            record["sensors"]["scan_history"]=[]
            record["sensors"]["head_history"]=[]

        direction=provider.resolve_sound_direction(utterance())
        direct=provider._fullplan_probe_lock(
            provider._records()[-1],direction=direction,now=clock())
        result=provider.prelock_call(utterance())

        self.assertTrue(direct["available"],direct)
        self.assertEqual(direct["target"]["range_scope"],
                         "current_visual_lidar_fullplan_probe")
        self.assertTrue(result["available"],result)
        self.assertTrue(result["target_lock_verified"],result)
        self.assertFalse(result["native_target_lock_verified"],result)
        self.assertTrue(result["fullplan_probe_start"],result)
        self.assertTrue(result["motion_ready"],result)
        self.assertEqual(result["lock_context"]["mode"],
                         "fullplan_target_acquisition_probe")

        current_call = {"session_id": "session-a", "turn_id": "current", "selection_mode": "current_view"}
        newest = provider.history[-1]
        newest["sensors"]["head"].pop("pitch_deg")
        current = provider.prelock_call(current_call)
        self.assertTrue(current["available"], current)
        self.assertEqual(current["lock_context"]["mode"], "current_view_fullplan")
        self.assertTrue(current["fullplan_probe_start"])

        newest["vision"]["result"]["tracks"][0]["track_id"] = 2
        refreshed = provider.prelock_call(current_call)
        self.assertTrue(refreshed["available"], refreshed)
        self.assertEqual(refreshed["target"]["track_id"], 2)
        self.assertEqual(provider.track(current["lock_context"], development=True)["reason"], "locked_target_lost")
        newest["vision"]["result"]["tracks"][0]["track_id"] = 1

        wall=copy.deepcopy(provider._records()[-1])
        wall["sensors"]["scan"]["ranges"]=[2.]*len(wall["sensors"]["scan"]["ranges"])
        strict_wall=provider._fullplan_probe_lock(
            wall,direction=direction,now=clock())
        self.assertFalse(strict_wall["available"],strict_wall)
        self.assertEqual(strict_wall["reason"],"surface_extends_beyond_person_box")
        provider.config["development_motion"]["allow_relaxed_visual_lidar_probe"]=True
        unconfirmed_wall = provider._fullplan_probe_lock(wall, current_view=True, now=clock())
        self.assertFalse(unconfirmed_wall["available"], unconfirmed_wall)
        self.assertTrue(unconfirmed_wall["person_observed"])
        relaxed_wall=provider._fullplan_probe_lock(
            wall,direction=direction,now=clock())
        self.assertTrue(relaxed_wall["available"],relaxed_wall)
        self.assertEqual(
            relaxed_wall["native_target_evidence"]["local_lidar_selection"],
            "closest_to_unique_visual_bearing")

        changed_track=copy.deepcopy(wall)
        changed_track["vision"]["result"]["tracks"][0]["track_id"]=2
        provider.config["development_motion"]["allow_unique_track_reassociation"]=True
        reassociated=provider._fullplan_probe_lock(
            changed_track,direction=direction,lock_context=direct["lock_context"],
            now=clock())
        self.assertTrue(reassociated["available"],reassociated)
        self.assertTrue(reassociated["reassociated"])
        self.assertEqual(reassociated["target"]["track_id"],2)
        self.assertEqual(reassociated["lock_context"]["association_evidence_id"],
                         direct["lock_context"]["association_evidence_id"])

        duplicate_box=copy.deepcopy(wall)
        extra=copy.deepcopy(duplicate_box["vision"]["result"]["tracks"][0])
        extra["track_id"]=99
        duplicate_box["vision"]["result"]["tracks"].append(extra)
        bound=provider._fullplan_probe_lock(
            duplicate_box,direction=direction,
            identity={"track_id":1,"tracking_epoch":"epoch-a"},now=clock())
        self.assertTrue(bound["available"],bound)
        self.assertEqual(bound["target"]["track_id"],1)

        clock.value=10.8
        stale=provider._fullplan_probe_lock(
            provider._records()[-1],direction=direction,now=clock())
        self.assertFalse(stale["available"],stale)
        self.assertEqual(stale["reason"],"fullplan_probe_observation_stale")

        # A bad newest record must not cause prelock to reuse the older valid
        # target record. The controller will retry after a new poll instead.
        source.set_frame(10.9)
        source.native.update(valid=False,reason="target_lost")
        source.native["raw"].update(distance=-1.,has_face=False)
        source.sensors["scan"]["timestamp_valid"]=False
        self.assertTrue(provider.poll_once())
        no_fallback=provider.prelock_call(utterance())
        self.assertFalse(no_fallback["available"],no_fallback)
        self.assertFalse(no_fallback["motion_ready"],no_fallback)
        self.assertEqual(no_fallback["reason"],"scan_unavailable")

    def test_call_event_id_is_stable_and_requires_bound_turn(self):
        first={**utterance(),"audio_instance_id":"audio-a","audio_start_sequence":100,"audio_end_sequence":130}
        self.assertEqual(call_event_id(first),call_event_id(dict(reversed(list(first.items())))))
        self.assertNotEqual(call_event_id(first),call_event_id({**first,"turn_id":"turn-b"}))
        self.assertIsNone(call_event_id({"turn_id":"turn-a"}))

    def test_proven_vendor_log_anchor_binding_is_preserved(self):
        binding={"verified_exact_sequence_match":True,"geometry_mapping_inferred":False,
            "source_frame_sequence":9001,"vendor_internal_frame_sequence":42,
            "camera_width":640,"camera_sequence_mapping":{
                "kind":"vendor_img_sub_log_exact_anchor",
                "vendor_internal_frame_sequence":42,"camera_notify_sequence":9001}}
        vision={"available":True,"result":{"source_frame_sequence":42,"source_capture_mono":8.75,
            "source_timestamp_kind":"vendor_img_sub_log_anchor_camera_header_ros_clock",
            "source_time_uncertainty_ms":None,"source_capture_binding":binding}}
        bound=bind_vision_capture_header(vision,{"camera_source_headers":[]})
        frame=bound["result"]
        self.assertEqual(frame["source_capture_mono"],8.75)
        self.assertEqual(frame["source_timestamp_kind"],"vendor_img_sub_log_anchor_camera_header_ros_clock")
        self.assertTrue(frame["source_capture_binding"]["verified_exact_sequence_match"])
        self.assertFalse(frame["source_capture_binding"]["geometry_mapping_inferred"])
        self.assertEqual(frame["source_capture_binding"]["camera_width"],640)
        self.assertIsNone(frame["source_time_uncertainty_ms"])
        self.assertEqual(vision["result"]["source_capture_mono"],8.75)

    def test_numeric_equality_between_vendor_and_camera_sequence_fails_closed(self):
        vision={"result":{"source_frame_sequence":42,"source_capture_mono":None}}
        unbound=bind_vision_capture_header(vision,{"camera_source_headers":[
            {"frame_id":"camera_frame seq=42 fid=1","captured_mono":8.,"timestamp_valid":True},
        ]})
        self.assertIsNone(unbound["result"]["source_capture_mono"])
        self.assertIsNone(unbound["result"]["source_capture_binding"])
        self.assertEqual(unbound["result"]["source_timestamp_kind"],
                         "receipt_only_capture_time_unavailable")

    def test_recent_or_outside_utterance_sound_is_never_used(self):
        provider,source,_=self.build()
        for index in range(11):
            now=9.+index/10
            source.set_frame(now,sound_valid=now<9.4)
            source.sound["recent_observation"]={"available":True,"azimuth_deg":0.,"label":"front"}
            provider.poll_once()
        result=provider.acquire(utterance(9.4,9.9))
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"],"utterance_sound_measurements_insufficient")

    def test_poll_omits_large_sensor_histories(self):
        provider,source,_=self.build()
        source.set_frame(9.5)
        provider.poll_once()
        self.assertEqual(source.sensor_snapshot_options, {"include_histories": False,
            "include_geometry_history": True, "include_transforms": False})

    def test_recent_observation_with_original_window_is_used_once_and_reports_history_state(self):
        provider,source,_=self.build()
        recent=[]
        for index in range(11):
            now=9.+index/10
            source.set_frame(now,sound_valid=False)
            if index in (5,6):
                window={"start_mono":now-.34,"end_mono":now-.02,
                        "timestamp_kind":"capture_end_estimate"}
                recent.append({"available":True,"observation_state":"recent","is_current":False,
                    "observation_id":"sound:test-"+str(index),"label":"front","azimuth_deg":0.,
                    "age_ms":20.,"max_age_ms":3000.,"analysis_window":window,
                    "frame":"mic_array","source":"srp_phat_empirical",
                    "noise_profile_id":"noise-a","processing_version":"test-v1"})
                source.sound["recent_observation"]=copy.deepcopy(recent[-1])
            elif recent:
                original=recent[-1]
                source.sound["recent_observation"]={
                    **copy.deepcopy(original),
                    "age_ms":max(0.,(now-original["analysis_window"]["end_mono"])*1000)}
            provider.poll_once()
        result=provider.acquire(utterance(9.1,9.9))
        self.assertTrue(result["available"],result)
        self.assertIn("recent",result["utterance_binding"]["sound_observation_states"])
        self.assertEqual(result["utterance_binding"]["sound_measurements"],2)

    def test_repeated_recent_poll_deduplicates_and_version_or_expiry_is_rejected(self):
        for mode in ("duplicate","version","expired"):
            provider,source,_=self.build()
            source.set_frame(9.5);source.sound["observation_id"]="sound:one"
            base=copy.deepcopy(source.sound);provider.poll_once()
            for index in range(5):
                now=9.6+index/100
                source.set_frame(now,sound_valid=False)
                recent={"available":True,"observation_state":"recent","is_current":False,
                    "observation_id":"sound:one","label":"front","azimuth_deg":0.,"age_ms":100.,
                    "max_age_ms":3000.,"analysis_window":copy.deepcopy(base["analysis_window"]),
                    "noise_profile_id":"noise-a","processing_version":"test-v1"}
                if mode=="version":recent["processing_version"]="other"
                if mode=="expired":recent["age_ms"]=4000.
                source.sound["recent_observation"]=recent
                provider.poll_once()
            result=provider.acquire(utterance(9.1,9.64))
            self.assertFalse(result["available"],(mode,result))
            self.assertEqual(result["reason"],"utterance_sound_measurements_insufficient")

    def test_duplicate_poll_snapshots_do_not_count_as_two_sound_measurements(self):
        provider,source,clock=self.build()
        source.set_frame(9.5);provider.poll_once()
        source.set_frame(9.6);provider.poll_once()
        for _ in range(6): provider.poll_once()
        clock.value=9.7
        result=provider.acquire(utterance(9.2,9.7))
        self.assertFalse(result["available"])
        self.assertEqual(result["utterance_sound_measurements"],1)

    def test_conflicting_qualified_direction_inside_command_is_ambiguous(self):
        provider,source,_=self.build()
        for index in range(11):
            now=9.+index/10
            source.set_frame(now,sound_label="left" if index==7 else "front",sound_angle=45. if index==7 else 0.)
            provider.poll_once()
        result=provider.acquire(utterance())
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"],"utterance_sound_direction_ambiguous")

    def test_native_mapping_or_geometric_match_is_independent_of_target_lock(self):
        profile=make_profile();profile.pop("native_target_mapping")
        provider,source,_=self.build(profile)
        self.populate(provider,source)
        result=provider.acquire(utterance())
        self.assertTrue(result["available"],result)
        self.assertTrue(result["target_lock_verified"])
        self.assertFalse(result["native_target_lock_verified"])
        self.assertEqual(result["reason"],"native_target_mapping_unverified")
        provider,source,_=self.build()
        self.populate(provider,source,native_angle=40.)
        result=provider.acquire(utterance())
        self.assertTrue(result["available"],result)
        self.assertFalse(result["native_target_lock_verified"])
        self.assertEqual(result["reason"],"native_target_geometric_mismatch")

    def test_epoch_change_lost_target_stale_or_calibration_change_cannot_reselect(self):
        for mode,reason in [("epoch","target_lock_epoch_mismatch"),("lost","locked_target_lost"),
                            ("stale","target_lock_stale"),("camera","runtime_camera_calibration_mismatch")]:
            provider,source,clock=self.build();self.populate(provider,source)
            initial=provider.acquire(utterance());self.assertTrue(initial["available"],initial)
            if mode=="stale":
                source.set_frame(10.8)
                provider.poll_once()
                source.set_frame(10.9)
                provider.poll_once()
            source.set_frame(11. if mode=="stale" else 10.1,
                epoch="epoch-b" if mode=="epoch" else "epoch-a",track_id=2 if mode=="lost" else 1)
            if mode=="camera":source.sensors["camera"]["k"][0]+=1
            provider.poll_once()
            result=provider.track(initial["lock_context"])
            self.assertFalse(result["available"],result)
            self.assertEqual(result["reason"],reason)

    def test_missing_evidence_reports_specific_calibration_and_time_problems(self):
        profile=make_profile();profile["timing"].pop("vision")
        provider,source,_=self.build(profile)
        self.populate(provider,source)
        self.assertIn("vision_capture_timing_unverified",provider.status()["missing_calibration"])
        result=provider.acquire(utterance())
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"],"vision_capture_timing_unverified")
        provider,source,_=self.build()
        self.populate(provider,source)
        for invalid in [utterance(9.8,9.2),utterance(9.2,20.),{**utterance(),"discontinuity":True},
                        {**utterance(),"end_captured_mono":float("nan")}]:
            self.assertEqual(provider.acquire(invalid)["reason"],"utterance_capture_interval_invalid")

    def test_profile_motion_authorization_is_explicit_and_independent_of_geometry(self):
        profile=make_profile()
        provider,_,_=self.build(profile)
        self.assertFalse(provider.status()["motion_authorized"])
        profile.update(deployable=True,motion_allowed=True)
        provider,_,_=self.build(profile)
        status=provider.status()
        self.assertTrue(status["deployable"])
        self.assertTrue(status["motion_allowed"])
        self.assertTrue(status["motion_authorized"])

    def test_runtime_camera_stamp_is_not_a_detector_capture_stamp(self):
        profile=make_profile();profile["timing"]["vision"].pop("latency_bound_ms")
        provider,source,_=self.build(profile)
        for index in range(11):
            source.set_frame(9.+index/10)
            source.vision["result"]["source_capture_mono"]=None
            source.vision["result"]["source_timestamp_kind"]="receipt_only_capture_time_unavailable"
            provider.poll_once()
        result=provider.acquire(utterance())
        self.assertFalse(result["available"])
        self.assertIn(result["reason"],["utterance_visual_association_unavailable","vision_capture_time_unavailable"])

    def test_expired_snapshot_or_closed_provider_never_holds_fresh_target(self):
        provider,source,clock=self.build();self.populate(provider,source)
        result=provider.acquire(utterance());self.assertTrue(result["available"],result)
        clock.value=11.
        self.assertEqual(provider.snapshot()["reason"],"target_stale")
        provider.close()
        self.assertFalse(provider.poll_once())
        self.assertEqual(provider.status()["history_records"],0)
        self.assertEqual(provider.acquire(utterance())["reason"],"perception_closed")
        self.assertEqual(provider.track(result["lock_context"])["reason"],"perception_closed")

    def test_native_target_requires_unique_visible_person_even_when_sound_selects_one(self):
        profile=make_profile();profile["fusion_config"]["sound_bearing_tolerance_deg"]=5.
        provider,source,_=self.build(profile)
        for index in range(11):
            source.set_frame(9.+index/10)
            second=copy.deepcopy(source.vision["result"]["tracks"][0])
            second.update(track_id=2)
            second["bbox_normalized"].update(x1=.305,x2=.375)
            source.vision["result"]["tracks"].append(second)
            for ray in range(80,91):source.sensors["scan"]["ranges"][ray]=2.
            provider.poll_once()
        result=provider.acquire(utterance())
        self.assertTrue(result["available"],result)
        self.assertTrue(result["target_lock_verified"])
        self.assertFalse(result["native_target_lock_verified"])
        self.assertEqual(result["reason"],"native_target_visual_selection_ambiguous")

    def test_native_unit_mapping_uses_raw_angle_and_explicit_sign(self):
        profile=make_profile()
        profile["native_target_mapping"].update(angle_unit="radians",angle_sign=-1,angle_offset_deg=10.,distance_unit="cm")
        provider,source,_=self.build(profile)
        for index in range(11):
            source.set_frame(9.+index/10,native_angle=10.*3.141592653589793/180)
            source.native["raw"]["distance"]=200.
            # Parsed azimuth is deliberately wrong: the explicit raw mapping
            # must be used instead of inheriting an unverified parser label.
            source.native["azimuth_deg"]=120.
            provider.poll_once()
        result=provider.acquire(utterance())
        self.assertTrue(result["native_target_lock_verified"],result)
        self.assertAlmostEqual(result["native_target_evidence"]["mapped_bearing_deg"],0.)
        self.assertEqual(result["native_target_evidence"]["mapped_distance_m"],2.)

    def test_head_relative_polar_uses_yaw_at_target_receipt_in_both_paths(self):
        profile = make_profile()
        mapping = profile["native_target_mapping"]
        mapping.update(angle_reference="head", head_yaw_zero_deg=.3)
        provider, source, _ = self.build(profile)
        provider.config["development_native_target"] = {**mapping, "enabled": True,
                                                        "latency_bound_ms": 20.}
        source.set_frame(10., native_angle=5.)
        source.native["age_ms"] = 30.
        source.sensors["head"]["yaw_deg"] = 0.3  # New yaw, after the polar message.
        source.sensors["head_history"] = [{"yaw_deg": 25.3, "received_mono": 9.95}]
        provider.poll_once()
        record = provider.history[-1]
        target = {"track_id": 1, "epoch": "epoch-a", "bearing_deg": 30.,
                  "distance_m": 2., "observation_mono": 9.96}

        matched, evidence = provider._native_match(
            record, target, record["vision"], profile["transforms"], 10.)
        self.assertTrue(matched, evidence)
        self.assertAlmostEqual(evidence["mapped_bearing_deg"], 30.)
        self.assertAlmostEqual(evidence["head_yaw_deg"], 25.)

        lock = provider._fast_vendor_polar_lock(record, direction={"azimuth_deg": 30.})
        self.assertTrue(lock["available"], lock)
        self.assertAlmostEqual(lock["target"]["position_base_m"]["y"], 1.)

        matched, evidence = provider._native_match(
            record, {**target, "bearing_deg": 0.}, record["vision"], profile["transforms"], 10.)
        self.assertFalse(matched)
        self.assertEqual(evidence["reason"], "native_target_geometric_mismatch")

        record["sensors"]["head_history"] = []
        lock = provider._fast_vendor_polar_lock(record, direction={"azimuth_deg": 30.})
        self.assertEqual(lock["reason"], "head_yaw_frame_unavailable")

    def test_non_pcm_history_whitelists_metadata_and_timing_source_binding_is_checked(self):
        provider,source,_=self.build()
        source.set_frame(9.5)
        source.sound.update(pcm=b"secret",samples=[123,456])
        source.vision["result"]["image"]="raw-jpeg"
        source.sensors["pcm"]=[1,2,3]
        source.native["raw"]["image"]="raw-jpeg"
        provider.poll_once()
        record=provider._records()[0]
        self.assertNotIn("pcm",record["sound"])
        self.assertNotIn("samples",record["sound"])
        self.assertNotIn("image",record["vision"]["result"])
        self.assertNotIn("pcm",record["sensors"])
        self.assertNotIn("image",record["native"]["raw"])
        self.assertFalse(provider.status()["retains_pcm"])
        profile=make_profile();profile["timing"]["lidar"]["expected_timestamp_kind"]="different_estimator"
        provider,source,_=self.build(profile);self.populate(provider,source)
        result=provider.acquire(utterance())
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"],"lidar_timestamp_source_mismatch")

    def test_track_copies_only_recent_geometry_and_acquire_history_stays_complete(self):
        provider,source,_=self.build();self.populate(provider,source)
        initial=provider.acquire(utterance());self.assertTrue(initial["available"],initial)
        class PoisonOldScan:
            def __deepcopy__(self,memo):raise AssertionError("old scan copied on tracking path")
        provider.history.appendleft({"collected_mono":-15.,"sensors":{"scan":{"ranges":PoisonOldScan()}}})
        recent=provider._records(recent_seconds=.95)
        self.assertLess(len(recent),len(provider.history))
        self.assertTrue(all(record["collected_mono"]>=9.05 for record in recent))
        result=provider.track(initial["lock_context"])
        self.assertTrue(result["available"],result)
        with self.assertRaises(AssertionError):provider._records()

    def test_head_metadata_is_retained_and_full_pitch_or_yaw_change_invalidates_static_geometry(self):
        for key,value in (("pitch_deg",-25.),("yaw_deg",20.)):
            provider,source,_=self.build();self.populate(provider,source)
            initial=provider.acquire(utterance());self.assertTrue(initial["available"],initial)
            source.set_frame(10.1)
            source.sensors["head"][key]=value
            provider.poll_once()
            self.assertEqual(provider._records(recent_seconds=.95)[-1]["sensors"]["head"][key],value)
            result=provider.track(initial["lock_context"])
            self.assertFalse(result["available"],result)
            self.assertEqual(result["reason"],"outside_calibrated_head_pose")

    def test_profile_static_assertion_without_head_reference_does_not_enable_geometry(self):
        profile=make_profile();profile["transforms"].pop("head_reference")
        provider,source,_=self.build(profile);self.populate(provider,source)
        self.assertIn("head_reference_unverified",provider.status()["missing_calibration"])
        self.assertEqual(provider.acquire(utterance())["reason"],"head_reference_unverified")

    def test_independent_doa_and_ros_bias_selects_this_turn_not_the_next_turn(self):
        profile=make_profile()
        profile["timing"]["sound"]["bias_ms"]=100.
        profile["timing"]["utterance"]["bias_ms"]=700.
        provider,source,_=self.build(profile)
        for index in range(20):
            now=9.+index/10
            # With a 100-ms DOA estimator bias, the actual window is 100 ms
            # earlier than its raw times. A separate later turn is leftward.
            later=now>=10.4
            source.set_frame(now,sound_label="left" if later else "front",sound_angle=45. if later else 0.)
            provider.poll_once()
        # ROS/AEC's +700-ms estimator bias reports true [9.2,9.9] as
        # [9.9,10.6]. Reusing the DOA's +100 ms would include the next turn.
        result=provider.acquire(utterance(9.9,10.6))
        self.assertTrue(result["available"],result)
        binding=result["utterance_binding"]
        self.assertAlmostEqual(binding["start_captured_mono"],9.2)
        self.assertAlmostEqual(binding["end_captured_mono"],9.9)
        self.assertEqual(binding["sound_label"],"front")
        self.assertEqual(binding["sound_timing"]["bias_ms"],100.)
        self.assertEqual(binding["utterance_timing"]["bias_ms"],700.)
        self.assertNotEqual(binding["sound_timing"]["evidence_id"],binding["utterance_timing"]["evidence_id"])
        self.assertGreaterEqual(binding["selected_sound_interval_mono"][0]-.002,
                                binding["certain_interior_mono"][0]-1e-9)
        self.assertLessEqual(binding["selected_sound_interval_mono"][1]+.002,
                             binding["certain_interior_mono"][1]+1e-9)

    def test_doa_and_utterance_uncertainty_shrinks_evidence_never_borrows_adjacent_audio(self):
        profile=make_profile()
        profile["timing"]["sound"]["time_uncertainty_ms"]=100.
        profile["timing"]["utterance"]["time_uncertainty_ms"]=100.
        provider,source,_=self.build(profile);self.populate(provider,source)
        result=provider.acquire(utterance())
        self.assertFalse(result["available"],result)
        self.assertEqual(result["reason"],"utterance_sound_measurements_insufficient")
        self.assertEqual(result["utterance_sound_measurements"],0)
        self.assertEqual(result["containment_policy"],"doa_outer_inside_utterance_inner")

    def test_audio_corrections_need_each_verified_source_bound_profile(self):
        for name,change,expected in (("sound","upstream_latency_verified","sound_upstream_latency_unverified"),
                ("utterance","upstream_latency_verified","utterance_upstream_latency_unverified"),
                ("sound","expected_timestamp_kind","sound_upstream_latency_unverified"),
                ("utterance","evidence_id","utterance_upstream_latency_unverified")):
            profile=make_profile();profile["timing"][name].pop(change)
            provider,source,_=self.build(profile);self.populate(provider,source)
            self.assertIn(expected,provider.status()["missing_calibration"])
            self.assertEqual(provider.acquire(utterance())["reason"],expected)
        profile=make_profile();profile["timing"].pop("utterance")
        provider,source,_=self.build(profile);self.populate(provider,source)
        self.assertEqual(provider.acquire(utterance())["reason"],"utterance_upstream_latency_unverified")

    def test_audio_source_mismatch_or_missing_rechunk_bound_cannot_be_corrected(self):
        provider,source,_=self.build();self.populate(provider,source)
        self.assertEqual(provider.acquire({**utterance(),"timing_source":"read_completed_minus_alsa_available_estimate"})["reason"],
                         "utterance_timestamp_source_mismatch")
        bad=utterance();bad.pop("audio_rechunk_uncertainty_ms")
        self.assertEqual(provider.acquire(bad)["reason"],"utterance_rechunk_uncertainty_unavailable")
        profile=make_profile();profile["timing"]["sound"]["expected_timestamp_kind"]="wrong-raw-capture-estimator"
        provider,source,_=self.build(profile);self.populate(provider,source)
        self.assertEqual(provider.acquire(utterance())["reason"],"sound_timestamp_source_mismatch")

    def test_clock_correction_that_puts_doa_in_future_is_not_used(self):
        profile=make_profile();profile["timing"]["sound"]["bias_ms"]=-100.
        provider,source,_=self.build(profile);self.populate(provider,source)
        result=provider.acquire(utterance())
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"],"sound_corrected_capture_in_future")

    def test_rational_camera_model_is_supported_but_still_requires_real_profile_evidence(self):
        profile=make_profile()
        profile["camera"].update(distortion_model="rational_polynomial",D=list(ROBOT_D))
        provider,source,_=self.build(profile)
        for index in range(11):
            source.set_frame(9.+index/10)
            source.sensors["camera"].update(distortion_model="rational_polynomial",d=list(ROBOT_D))
            provider.poll_once()
        self.assertNotIn("unsupported_camera_distortion",provider.status()["blocking_reasons"])
        self.assertTrue(provider.acquire(utterance())["available"])
        profile["camera"]["D"]=[0.]*5
        provider,source,_=self.build(profile);self.populate(provider,source)
        self.assertIn("invalid_camera_distortion",provider.status()["missing_calibration"])
        self.assertEqual(provider.acquire(utterance())["reason"],"invalid_camera_distortion")
        profile["camera"]["D"]=list(ROBOT_D)
        profile["camera"]["image_mapping"]["verified"]=False
        provider,source,_=self.build(profile)
        self.assertIn("image_mapping_unverified",provider.status()["missing_calibration"])


if __name__ == "__main__":unittest.main()
