"""Synthetic geometry, not robot calibration or identity accuracy evidence."""
import copy
from decimal import Decimal, localcontext
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from person_fusion import FusionUnavailable, PersonFusion, _project

try:
    import cv2
    import numpy as np
except Exception as error:
    cv2 = None
    OPENCV_IMPORT_ERROR = str(error)

# Existing robot CameraInfo, artifacts/approach-person-20261114/
# transport-readonly-smoke.json; numeric projection evidence, not a claim that
# the source's physical extrinsic/mapping calibration has been verified.
ROBOT_K = [1210.62855722,0.,1322.01108907,0.,1210.54641084,727.53463809,0.,0.,1.]
ROBOT_D = [.72029869,.08618949,.00011812,-.00001445,.00069521,1.07003633,.25068573,.00906227]


def decimal_rational_projection(point, k, d):
    """Independent high-precision arithmetic oracle for the documented model."""
    with localcontext() as context:
        context.prec = 60
        x,y,z = [Decimal(str(value)) for value in point]
        k = [Decimal(str(value)) for value in k]
        a,b,p,q,c,e,f,g = [Decimal(str(value)) for value in d]
        x,y = x/z,y/z
        r = x*x+y*y
        radial = (1+a*r+b*r**2+c*r**3)/(1+e*r+f*r**2+g*r**3)
        xd = x*radial+2*p*x*y+q*(r+2*x*x)
        yd = y*radial+p*(r+2*y*y)+2*q*x*y
        return float(k[0]*xd+k[2]),float(k[4]*yd+k[5])


def fixture():
    camera = {"calibrated": True, "calibration_id": "synthetic-camera", "frame_id": "optical",
              "width": 640, "height": 480, "K": [400, 0, 320, 0, 400, 240, 0, 0, 1],
              "D": [], "distortion_model": "none",
              "image_mapping": {"verified": True, "evidence_id": "synthetic-pairs", "source_width": 640,
                                "source_height": 480, "camera_width": 640, "camera_height": 480,
                                "camera_calibration_id": "synthetic-camera", "affine": [1, 0, 0, 0, 1, 0]}}
    transforms = {"verified": True, "calibration_id": "synthetic-extrinsics", "base_frame": "base_link",
                  "camera_frame": "optical", "lidar_frame": "laser", "mic_frame": "mic_array",
                  "static_during_window": True,
                  "head_reference":{"verified":True,"evidence_id":"synthetic-fixed-head",
                      "transform_calibration_id":"synthetic-extrinsics","yaw_deg":0.,"pitch_deg":0.,
                      "yaw_tolerance_deg":2.,"pitch_tolerance_deg":2.,"max_age_ms":300.,"max_sample_gap_ms":150.},
                  "head_pose_samples":[{"yaw_deg":0.,"pitch_deg":0.,"received_mono":9.6+index/10,"sequence":index+1}
                                       for index in range(5)],
                  "T_camera_from_base": [[0, -1, 0, 0], [0, 0, -1, 1], [1, 0, 0, 0], [0, 0, 0, 1]],
                  "T_base_from_lidar": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, .4], [0, 0, 0, 1]],
                  "T_base_from_mic": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 1], [0, 0, 0, 1]]}
    frame = {"tracking_epoch": "epoch-a", "source_frame_sequence": 10, "source_width": 640, "source_height": 480,
             "source_capture_mono": 9.9, "source_timestamp_kind": "capture_monotonic", "source_time_uncertainty_ms": 2,
             "tracks": [{"label": "person", "track_id": 1, "tracking_epoch": "epoch-a", "track_state": "confirmed",
                         "missed_frames": 0, "confidence": .9, "bbox_normalized": {"x1": .46, "y1": .2, "x2": .54, "y2": .98}}]}
    scan = {"frame_id": "laser", "stamp_mono": 9.9, "timestamp_kind": "capture_monotonic", "time_uncertainty_ms": 2,
            "angle_min": -.6, "angle_increment": .01, "range_min": .05, "range_max": 10,
            "ranges": [2.0 if 54 <= index <= 66 else 5.0 for index in range(121)]}
    old = copy.deepcopy(scan)
    old["stamp_mono"] = 9.8
    scan["history"] = [old]
    sound = {"valid": True, "calibrated": True, "utterance_id": "utterance-a", "azimuth_deg": 0,
             "frame": "mic_array", "stamp_mono": 9.9, "timestamp_kind": "capture_monotonic", "time_uncertainty_ms": 10}
    config = {"range_association_profile": {"verified": True, "evidence_id": "synthetic-range-validation",
                                            "camera_calibration_id": "synthetic-camera",
                                            "transform_calibration_id": "synthetic-extrinsics"}}
    return [config, frame, scan, camera, transforms, sound]


class PersonFusionTest(unittest.TestCase):
    def resolve(self, values=None, **kwargs):
        config, vision, scan, camera, transforms, sound = values or fixture()
        return PersonFusion(config).resolve(vision, scan, camera, transforms, sound_context=sound, now_mono=10, **kwargs)

    def test_calibrated_unique_sound_visual_candidate_has_metric_surface_evidence(self):
        result = self.resolve()
        self.assertTrue(result["available"], result)
        self.assertFalse(result["identity_verified"])
        self.assertEqual(result["association_scope"], "sound_visual_candidate")
        self.assertAlmostEqual(result["target"]["distance_m"], 2, delta=.02)
        self.assertAlmostEqual(result["target"]["bearing_deg"], 0, delta=.1)
        self.assertLess(result["target"]["uncertainty_m"], .1)
        self.assertEqual(result["target"]["evidence"]["foreground_boundaries"], ["depth_jump", "depth_jump"])
        self.assertGreaterEqual(result["target"]["evidence"]["lidar_points"], 3)

    def test_post_aim_static_caller_allows_fresh_prior_scan_outside_current_vision_interval(self):
        values = fixture()
        _, frame, scan, _, _, _ = values
        frame.update(source_capture_mono=9.90, source_time_uncertainty_ms=80)
        scan.update(stamp_mono=9.91, time_uncertainty_ms=80)
        scan["history"][0].update(stamp_mono=9.67, time_uncertainty_ms=80)

        result = self.resolve(values, association_mode="post_vendor_head_aim")

        self.assertTrue(result["available"], result)
        self.assertEqual(result["target"]["association_scope"],
                         "post_vendor_head_aim_single_person")
        self.assertEqual(result["target"]["evidence"]["scan_times_mono"], [9.67, 9.91])

    def test_post_aim_development_history_age_is_explicit_and_bounded(self):
        values = fixture()
        values[2]["history"][0]["stamp_mono"] = 9.49
        values[4]["head_pose_samples"].insert(0,
            {"yaw_deg":0., "pitch_deg":0., "received_mono":9.48, "sequence":0})
        self.assertEqual(self.resolve(values, association_mode="post_vendor_head_aim")["reason"],
                         "range_history_unavailable")
        values[4]["development_range_history_max_age_seconds"] = .6
        result = self.resolve(values, association_mode="post_vendor_head_aim")
        self.assertTrue(result["available"], result)
        values[4]["development_range_history_max_age_seconds"] = 1.01
        self.assertEqual(self.resolve(values, association_mode="post_vendor_head_aim")["reason"],
                         "invalid_development_range_history_age")

    def test_post_aim_development_observation_age_is_explicit_and_bounded(self):
        values = fixture()
        values[1].update(source_capture_mono=9.4, source_time_uncertainty_ms=80)
        values[2].update(stamp_mono=9.41, time_uncertainty_ms=80)
        values[2]["history"][0].update(stamp_mono=9.2, time_uncertainty_ms=80)
        values[5]["stamp_mono"] = 9.2
        values[4]["head_pose_samples"] = [
            {"yaw_deg":0., "pitch_deg":0., "received_mono":9.1+index/10, "sequence":index+1}
            for index in range(10)]
        self.assertEqual(self.resolve(values, association_mode="post_vendor_head_aim")["reason"],
                         "vision_stale")
        values[4]["development_observation_max_age_seconds"] = .7
        values[4]["development_range_history_max_age_seconds"] = 1.0
        result = self.resolve(values, association_mode="post_vendor_head_aim")
        self.assertTrue(result["available"], result)
        values[4]["development_observation_max_age_seconds"] = 1.01
        self.assertEqual(self.resolve(values, association_mode="post_vendor_head_aim")["reason"],
                         "invalid_development_observation_age")

    def test_empirical_horizontal_bearing_path_avoids_unverified_optical_axes(self):
        values = fixture()
        config, frame, scan, camera, transforms, _ = values
        camera.pop("image_mapping")
        camera["horizontal_bearing_model"] = {
            "verified": True, "evidence_id": "synthetic-horizontal-holdout",
            "kind": "detector_pixel_tangent_affine", "source_width": 640, "source_height": 480,
            "tan_slope_per_pixel": 1/400, "tan_intercept": -0.8, "robot_bearing_sign": -1,
        }
        config["range_association_profile"].update(
            mode="empirical_horizontal_bearing_lidar_2d", lidar_bearing_sign=1)
        result = self.resolve(values)
        self.assertTrue(result["available"], result)
        self.assertAlmostEqual(result["target"]["bearing_deg"], 0, delta=.1)
        self.assertIn("bearing_interval_deg", result["candidates"][0])

    def test_near_person_accepts_background_sides_in_the_prior_scan(self):
        values = fixture()
        config, frame, scan, camera, _, _ = values
        camera["horizontal_bearing_model"] = {
            "verified": True, "evidence_id": "synthetic-near-person",
            "kind": "detector_pixel_tangent_affine", "source_width": 640, "source_height": 480,
            "tan_slope_per_pixel": 1/400, "tan_intercept": -.8, "robot_bearing_sign": -1,
        }
        config["range_association_profile"].update(
            mode="empirical_horizontal_bearing_lidar_2d", lidar_bearing_sign=1)
        # The same physical 21 cm foreground widens in view while approaching.
        # The current box consequently includes >=3 wall returns on each side
        # of the older foreground; those wall fragments must not cause ambiguity.
        frame["tracks"][0]["bbox_normalized"].update(
            x1=(320-400*math.tan(.35))/640, x2=(320+400*math.tan(.35))/640)
        for current, distance in ((scan, .3), (scan["history"][0], .38)):
            half_angle = math.atan2(.105, distance)
            current["ranges"] = [distance if abs(-.6+index*.01) <= half_angle else 4.
                                 for index in range(121)]

        result = self.resolve(values)

        self.assertTrue(result["available"], result)
        self.assertAlmostEqual(result["target"]["distance_m"], .3, delta=.01)
        self.assertEqual(result["target"]["evidence"]["foreground_boundaries"], ["depth_jump"]*2)
        self.assertGreater(result["target"]["evidence"]["range_delta_m"], .07)

    def test_bearing_path_keeps_two_valid_foregrounds_ambiguous(self):
        config, _, scan, _, transforms, _ = fixture()
        policy = {**config["range_association_profile"], "lidar_bearing_sign": 1}
        # Both groups have two depth jumps and valid physical widths. They
        # remain ambiguous even though one is closer than the other.
        scan["ranges"] = [4.]*121
        for index in range(32, 53):
            scan["ranges"][index] = .35
        for index in range(68, 89):
            scan["ranges"][index] = .5
        with self.assertRaisesRegex(FusionUnavailable, "^range_clusters_ambiguous$"):
            PersonFusion(config)._range_bearing(scan, [-25., 25.], transforms,
                transforms["T_base_from_lidar"], policy)

    def test_bearing_path_does_not_promote_background_when_no_group_is_foreground(self):
        config, _, scan, _, transforms, _ = fixture()
        policy = {**config["range_association_profile"], "lidar_bearing_sign": 1}
        # A nearer surface covers the entire angular box, with background
        # outside it; no enclosed foreground can be established at either edge.
        for ranges in ([2.]*121, [2. if index < 60 else 4. for index in range(121)]):
            scan["ranges"] = ranges
            with self.subTest(ranges=ranges[:1]), self.assertRaisesRegex(
                    FusionUnavailable, "^surface_extends_beyond_person_box$"):
                PersonFusion(config)._range_bearing(scan, [-20., 20.], transforms,
                    transforms["T_base_from_lidar"], policy)

    def test_development_probe_can_use_visual_interval_without_isolated_surface(self):
        config, _, scan, _, transforms, _ = fixture()
        policy = {**config["range_association_profile"], "lidar_bearing_sign": 1}
        scan["ranges"] = [2.] * len(scan["ranges"])

        candidate = PersonFusion(config)._range_bearing(
            scan, [-20., 20.], transforms, transforms["T_base_from_lidar"], policy,
            allow_unbounded_surface=True, reference_bearing=0.)

        self.assertAlmostEqual(candidate["distance_m"], 2., delta=.05)
        self.assertEqual(candidate["boundaries"], ["visual_interval_only"])
        self.assertEqual(candidate["selection"], "closest_to_unique_visual_bearing")
        self.assertEqual(candidate["candidate_count"], 1)

    def test_stable_head_yaw_rotates_empirical_camera_bearing_into_base_frame(self):
        values = fixture()
        config, frame, scan, camera, transforms, sound = values
        camera.pop("image_mapping")
        camera["horizontal_bearing_model"] = {
            "verified": True, "evidence_id": "synthetic-horizontal-holdout",
            "kind": "detector_pixel_tangent_affine", "source_width": 640, "source_height": 480,
            "tan_slope_per_pixel": 1/400, "tan_intercept": -0.8, "robot_bearing_sign": -1,
        }
        config["range_association_profile"].update(
            mode="empirical_horizontal_bearing_lidar_2d", lidar_bearing_sign=1)
        transforms["head_yaw_compensation"] = {
            "enabled": True, "scope": "single_person_development",
            "yaw_sign": 1, "max_abs_yaw_deg": 45,
        }
        for sample in transforms["head_pose_samples"]:
            sample["yaw_deg"] = 30
        sound["azimuth_deg"] = 30
        for current in (scan, scan["history"][0]):
            current["ranges"] = [5.0] * 121
            for index in range(106, 119):
                current["ranges"][index] = 2.0
        result = self.resolve(values)
        self.assertTrue(result["available"], result)
        self.assertAlmostEqual(result["target"]["bearing_deg"], 30, delta=1)
        head = result["target"]["evidence"]["head_pose"]
        self.assertTrue(head["dynamic_head_extrinsics_supported"])
        self.assertAlmostEqual(head["base_yaw_offset_deg"], 30)

    def test_dynamic_head_yaw_is_bounded_and_must_be_stable(self):
        for yaw, expected in ((50, "head_yaw_outside_development_scope"),
                              (30, "head_pose_changed_during_window")):
            values = fixture()
            values[4]["head_yaw_compensation"] = {
                "enabled": True, "scope": "single_person_development",
                "yaw_sign": 1, "max_abs_yaw_deg": 45,
            }
            for sample in values[4]["head_pose_samples"]:
                sample["yaw_deg"] = yaw
            if expected == "head_pose_changed_during_window":
                values[4]["head_pose_samples"][-1]["yaw_deg"] = 35
            self.assertEqual(self.resolve(values)["reason"], expected)

    def test_missing_calibration_mapping_or_real_capture_time_is_unavailable(self):
        for modification, reason in [("camera", "camera_calibration_unavailable"),
                                     ("mapping", "image_mapping_unverified"),
                                     ("extrinsics", "extrinsics_unavailable"),
                                     ("time", "vision_capture_time_unavailable")]:
            values = fixture()
            if modification == "camera": values[3]["calibrated"] = False
            if modification == "mapping": values[3]["image_mapping"]["verified"] = False
            if modification == "extrinsics": values[4]["verified"] = False
            if modification == "time":
                values[1]["source_capture_mono"] = None
                values[1]["received_monotonic"] = 9.9
            result = self.resolve(values)
            self.assertFalse(result["available"], result)
            self.assertEqual(result["reason"], reason)

    def test_lost_tentative_stale_or_single_person_wrong_direction_cannot_bind(self):
        for state in ["lost", "tentative"]:
            values = fixture();values[1]["tracks"][0]["track_state"] = state
            self.assertEqual(self.resolve(values)["reason"], "no_fresh_confirmed_people")
        values = fixture();values[1]["source_capture_mono"] = 8
        self.assertEqual(self.resolve(values)["reason"], "vision_stale")
        values = fixture();values[5]["azimuth_deg"] = 70
        self.assertEqual(self.resolve(values)["reason"], "sound_visual_mismatch")
        values = fixture();values[5]["stamp_mono"] = 9.5
        self.assertFalse(self.resolve(values)["available"])

    def test_multiple_sound_compatible_people_are_ambiguous(self):
        values = fixture()
        second = copy.deepcopy(values[1]["tracks"][0]);second["track_id"] = 2
        # A separate narrow foreground at +0.25 rad has image centre x=218.
        second["bbox_normalized"].update(x1=.305, x2=.375)
        values[1]["tracks"].append(second)
        for scan in [values[2], values[2]["history"][0]]:
            for index in range(80, 91):scan["ranges"][index] = 2.0
        result = self.resolve(values)
        self.assertFalse(result["available"], result)
        self.assertEqual(result["reason"], "sound_visual_ambiguous")

    def test_track_id_alone_cannot_lock_and_a_lock_cannot_switch_epoch_or_person(self):
        initial = self.resolve()
        self.assertTrue(initial["available"], initial)
        values = fixture();values[5] = None
        self.assertEqual(self.resolve(values, target_track_id=1)["reason"], "target_lock_context_required")
        locked = self.resolve(values, target_track_id=1, lock_context=initial["lock_context"])
        self.assertTrue(locked["available"], locked)
        values[1]["tracking_epoch"] = "epoch-b"
        self.assertEqual(self.resolve(values, target_track_id=1, lock_context=initial["lock_context"])["reason"], "target_lock_epoch_mismatch")
        values = fixture();values[1]["tracks"][0]["track_id"] = 2
        self.assertEqual(self.resolve(values, target_track_id=1, lock_context=initial["lock_context"])["reason"], "locked_target_lost")

    def test_wall_continuing_through_box_edges_is_not_person_range(self):
        values = fixture()
        for scan in [values[2], values[2]["history"][0]]:scan["ranges"] = [2.0]*121
        result = self.resolve(values)
        self.assertFalse(result["available"])
        self.assertEqual(result["candidates"][0]["reason"], "surface_extends_beyond_person_box")

    def test_history_missing_depth_jumps_missing_or_position_unstable_are_unavailable(self):
        values = fixture();values[2]["history"] = []
        self.assertEqual(self.resolve(values)["reason"], "range_history_unavailable")
        values = fixture()
        for index in range(54, 67):values[2]["history"][0]["ranges"][index] = 1.4
        result = self.resolve(values)
        self.assertFalse(result["available"])
        self.assertEqual(result["candidates"][0]["reason"], "range_temporally_inconsistent")
        values = fixture();values[2]["ranges"][53] = float("inf")
        result = self.resolve(values)
        self.assertFalse(result["available"])
        self.assertEqual(result["candidates"][0]["reason"], "foreground_boundary_unavailable")

    def test_nonrigid_extrinsic_and_unverified_range_profile_are_unavailable(self):
        values = fixture();values[4]["T_base_from_lidar"][0][0] = 2
        self.assertEqual(self.resolve(values)["reason"], "nonrigid_transform")
        values = fixture();values[0]["range_association_profile"]["verified"] = False
        self.assertEqual(self.resolve(values)["reason"], "range_association_unverified")

    def test_static_assertion_needs_bound_head_reference_and_actual_fresh_feedback(self):
        values=fixture();values[4].pop("head_reference")
        self.assertEqual(self.resolve(values)["reason"],"head_reference_unverified")
        values=fixture();values[4].pop("head_pose_samples")
        self.assertEqual(self.resolve(values)["reason"],"head_pose_unavailable")
        values=fixture()
        for sample in values[4]["head_pose_samples"]:sample["received_mono"]-=.4
        self.assertEqual(self.resolve(values)["reason"],"head_pose_stale")
        values=fixture();values[4]["head_reference"]["transform_calibration_id"]="other-mounting"
        self.assertEqual(self.resolve(values)["reason"],"head_reference_calibration_mismatch")

    def test_changed_head_or_feedback_gap_cannot_use_fixed_camera_transform(self):
        for key,value in (("pitch_deg",-25.),("yaw_deg",20.)):
            values=fixture();values[4]["head_pose_samples"][-1][key]=value
            self.assertEqual(self.resolve(values)["reason"],"outside_calibrated_head_pose")
        values=fixture();values[4]["head_pose_samples"]=[values[4]["head_pose_samples"][0],values[4]["head_pose_samples"][-1]]
        self.assertEqual(self.resolve(values)["reason"],"head_pose_feedback_gap")
        values=fixture()
        for index,sample in enumerate(values[4]["head_pose_samples"]):sample["yaw_deg"]=-1.5 if index<3 else 1.5
        self.assertEqual(self.resolve(values)["reason"],"head_pose_changed_during_window")
        values=fixture()
        conflicting=copy.deepcopy(values[4]["head_pose_samples"][-1]);conflicting["yaw_deg"]=1.
        values[4]["head_pose_samples"].append(conflicting)
        self.assertEqual(self.resolve(values)["reason"],"head_feedback_sequence_reused")

    def test_development_head_hold_is_bounded_by_verified_feedback_gap(self):
        values=fixture();values[4]["head_pose_samples"].pop()
        self.assertEqual(self.resolve(values)["reason"],"head_pose_window_uncovered")
        values[4]["development_head_pitch_tolerance_deg"]=1.
        result=self.resolve(values)
        self.assertTrue(result["available"],result)
        evidence=result["head_pose_evidence"]
        self.assertEqual(evidence["coverage_kind"],"bounded_development_hold")
        self.assertAlmostEqual(evidence["coverage_extrapolation_ms"],10.,places=6)
        for sample in values[4]["head_pose_samples"]:
            sample["received_mono"]-=.2
        self.assertEqual(self.resolve(values)["reason"],"head_pose_window_uncovered")

    def test_real_eight_coefficient_rational_model_matches_high_precision_oracle(self):
        camera={"K":ROBOT_K,"D":ROBOT_D,"distortion_model":"rational_polynomial"}
        for x in (-.9,-.2,0.,.4,.9):
            for y in (-.6,0.,.6):
                for z in (1.,2.5):
                    point=[x,y,z]
                    expected=decimal_rational_projection(point,ROBOT_K,ROBOT_D)
                    actual=_project(point,camera)
                    self.assertAlmostEqual(actual[0],expected[0],delta=1e-8)
                    self.assertAlmostEqual(actual[1],expected[1],delta=1e-8)

    @unittest.skipIf(cv2 is None,"Existing OpenCV unavailable: "+(OPENCV_IMPORT_ERROR if cv2 is None else ""))
    def test_real_eight_coefficients_match_independent_opencv_project_points(self):
        camera={"K":ROBOT_K,"D":ROBOT_D,"distortion_model":"rational_polynomial"}
        points=np.array([[x,y,z] for x in (-.9,-.2,0.,.4,.9) for y in (-.6,0.,.6) for z in (1.,2.5)],dtype=np.float64)
        expected,_=cv2.projectPoints(points,np.zeros(3),np.zeros(3),np.array(ROBOT_K).reshape(3,3),np.array(ROBOT_D))
        for point,pixel in zip(points.tolist(),expected.reshape(-1,2)):
            actual=_project(point,camera)
            self.assertAlmostEqual(actual[0],pixel[0],delta=1e-8)
            self.assertAlmostEqual(actual[1],pixel[1],delta=1e-8)

    def test_zero_denominator_terms_preserve_legacy_five_coefficient_projection(self):
        d=[.1,-.02,.001,-.002,.003]
        for point in ([.4,.2,1.],[0.,0.,2.],[-.5,.3,1.5]):
            legacy=_project(point,{"K":ROBOT_K,"D":d,"distortion_model":"plumb_bob"})
            rational=_project(point,{"K":ROBOT_K,"D":d+[0.,0.,0.],"distortion_model":"rational_polynomial"})
            self.assertEqual(legacy,rational)
            zero=_project(point,{"K":ROBOT_K,"D":[0.]*8,"distortion_model":"rational_polynomial"})
            none=_project(point,{"K":ROBOT_K,"D":[],"distortion_model":"none"})
            self.assertEqual(zero,none)

    def test_rational_rejects_wrong_length_nonfinite_or_singular_projection(self):
        for d in ([],[0.]*4,[0.]*5,[0.]*7,[0.]*9,[float("nan")]+[0.]*7):
            with self.assertRaisesRegex(FusionUnavailable,"invalid_camera_distortion"):
                _project([.2,.1,1.],{"K":ROBOT_K,"D":d,"distortion_model":"rational_polynomial"})
        for k4 in (-1.,-1.+1e-13):
            with self.assertRaisesRegex(FusionUnavailable,"singular_camera_distortion"):
                _project([1.,0.,1.],{"K":ROBOT_K,"D":[0.,0.,0.,0.,0.,k4,0.,0.],"distortion_model":"rational_polynomial"})
        with self.assertRaisesRegex(FusionUnavailable,"nonfinite_camera_projection"):
            _project([float("inf"),0.,1.],{"K":ROBOT_K,"D":ROBOT_D,"distortion_model":"rational_polynomial"})
        with self.assertRaisesRegex(FusionUnavailable,"nonfinite_camera_projection"):
            _project([1e308,0.,1e-10],{"K":ROBOT_K,"D":ROBOT_D,"distortion_model":"rational_polynomial"})


if __name__ == "__main__":
    unittest.main()
