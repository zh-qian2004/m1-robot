"""Calibrated pixel-centre aiming and its call-identity boundary; no movement."""
import copy
import json
from pathlib import Path
import unittest
from unittest import mock

import test_approach_perception as fixtures
from person_fusion import _bearing_interval


class VisualAimTest(unittest.TestCase):
    def build(self):
        provider, source, clock, search = fixtures.ApproachPerceptionTest().visual_search_fixture(
            "calibrated_visual_centering")
        return provider, source, clock, search

    def set_box(self, provider, *, center, width=100., source_width=640, source_height=480):
        for row in provider.history:
            frame = row["vision"]["result"]
            frame.update(source_width=source_width, source_height=source_height)
            frame["tracks"][0]["bbox_normalized"].update(
                x1=(center-width/2)/source_width, x2=(center+width/2)/source_width)

    def test_actual_calibration_uses_pixel_midpoint_and_clamps_yaw(self):
        provider, _, _, search = self.build()
        profile = json.loads((Path(__file__).resolve().parents[1]/"data"/"approach-calibration.json").read_text(encoding="utf-8"))
        model = profile["camera"]["horizontal_bearing_model"]
        provider.profile["camera"]["horizontal_bearing_model"] = model
        self.set_box(provider, center=777., width=250., source_width=960, source_height=544)
        search["visual_evidence"]["head_yaw_deg"] = .6
        for row in provider.history:
            row["sensors"]["head"]["yaw_deg"] = .6
        original = copy.deepcopy(provider.history)
        with mock.patch.object(provider, "poll_once", side_effect=AssertionError("not read-only")):
            aim = provider.visual_aim(search["visual_evidence"])
        self.assertTrue(aim["available"], aim)
        self.assertAlmostEqual(aim["bearing_deg"], -41.1768091688765, places=8)
        self.assertAlmostEqual(aim["unclamped_yaw_deg"], .6+aim["bearing_deg"])
        self.assertEqual(aim["target_yaw_deg"], -38.)
        self.assertTrue(aim["clamped"])
        self.assertFalse(aim["within_tolerance"])
        self.assertEqual(aim["tolerance_deg"], 8.)
        self.assertEqual(aim["retry_tolerance_deg"], 12.)
        self.assertNotIn("pitch", aim)
        self.assertEqual(provider.history, original)
        frame = provider.history[-1]["vision"]["result"]
        edges = _bearing_interval(frame["tracks"][0], frame, provider.profile["camera"])
        self.assertGreater(abs(aim["bearing_deg"]-sum(edges)/2), 2.)

    def test_optical_axis_comes_from_calibration_not_image_midpoint(self):
        provider, _, _, search = self.build()
        model = provider.profile["camera"]["horizontal_bearing_model"]
        model.update(tan_slope_per_pixel=.0032121434293421397, tan_intercept=-1.6211163237796318)
        self.set_box(provider, center=-model["tan_intercept"]/model["tan_slope_per_pixel"], width=40.)
        aim = provider.visual_aim(search["visual_evidence"])
        self.assertTrue(aim["available"], aim)
        self.assertAlmostEqual(aim["bearing_deg"], 0.)
        self.assertTrue(aim["within_tolerance"])
        self.assertFalse(aim["clamped"])
        self.set_box(provider, center=320.)
        aim = provider.visual_aim(search["visual_evidence"])
        self.assertGreater(aim["bearing_deg"], 30.)
        self.assertFalse(aim["within_tolerance"])

    def test_head_yaw_sign_is_applied_to_relative_bearing(self):
        provider, _, _, search = self.build()
        provider.profile["transforms"]["head_yaw_compensation"]["yaw_sign"] = -1
        self.set_box(provider, center=240.)
        aim = provider.visual_aim(search["visual_evidence"])
        self.assertTrue(aim["available"], aim)
        self.assertGreater(aim["bearing_deg"], 0.)
        self.assertAlmostEqual(aim["target_yaw_deg"], -aim["bearing_deg"])

    def test_exact_frame_and_actual_head_are_required(self):
        mutations = {
            "track": lambda p, e: e.update(track_id=99),
            "epoch": lambda p, e: e.update(tracking_epoch="other"),
            "sequence": lambda p, e: e.update(source_frame_sequence=99),
            "receipt": lambda p, e: e.update(received_monotonic=9.79),
            "capture": lambda p, e: e.update(source_capture_mono=9.79),
            "settled": lambda p, e: e.update(head_settled_mono=9.9),
            "yaw": lambda p, e: e.update(head_yaw_deg=2.),
            "pitch": lambda p, e: e.update(head_pitch_deg=2.),
            "changed_pose": lambda p, e: p.history[-1]["sensors"]["head"].update(yaw_deg=2.),
            "stale_head": lambda p, e: p.history[-1]["sensors"]["head"].update(received_mono=9.),
            "missing_head": lambda p, e: p.history[-1]["sensors"].pop("head"),
            "changed_target": lambda p, e: p.history[-1]["vision"]["result"]["tracks"][0].update(track_id=2),
            "stale_vision": lambda p, e: p.history[-1]["vision"].update(stale=True),
            "unverified_model": lambda p, e: p.profile["camera"]["horizontal_bearing_model"].update(verified=False),
            "bad_yaw_sign": lambda p, e: p.profile["transforms"]["head_yaw_compensation"].update(yaw_sign=True),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                provider, _, _, search = self.build()
                mutate(provider, search["visual_evidence"])
                aim = provider.visual_aim(search["visual_evidence"])
                self.assertFalse(aim["available"], aim)

    def centered_search(self, commanded=True):
        provider, source, clock, search = self.build()
        search["visual_centering"] = {
            "confirmed": True, "commanded": commanded,
            "profile_id": provider.profile["profile_id"],
            "profile_fingerprint": provider.profile_fingerprint,
            "final_bearing_deg": 0., "limited_by_head_range": False,
            "direction_consistency_error_deg": 0.,
            "direction_consistency_tolerance_deg": 5.,
            "initial_evidence": copy.deepcopy(search["visual_evidence"]),
            "final_evidence": copy.deepcopy(search["visual_evidence"])}
        return provider, source, clock, search

    def test_centered_source_preserves_identity_and_truthful_command_origin(self):
        for commanded in (False, True):
            with self.subTest(commanded=commanded):
                provider, _, _, search = self.centered_search(commanded)
                direction = provider.resolve_sound_direction(fixtures.utterance(), vendor_head_search=search)
                self.assertTrue(direction["available"], direction)
                self.assertEqual(direction["direction_source"], "calibrated_visual_centering")
                self.assertIs(direction["vendor_head_aim"]["commanded_by_repository"], commanded)
                self.assertEqual(direction["search_target_identity"], {"track_id": 1, "tracking_epoch": "epoch-a"})
                self.assertEqual(direction["vendor_head_aim"]["feedback"], 6)
                result = provider.prelock_call(fixtures.utterance(), vendor_head_search=search)
                self.assertTrue(result["available"], result)
                self.assertFalse(result["movement_started"])

    def test_centering_cannot_relabel_unconfirmed_off_axis_or_changed_identity(self):
        mutations = {
            "unconfirmed": lambda p, s: s["visual_centering"].update(confirmed=False),
            "profile": lambda p, s: s["visual_centering"].update(profile_fingerprint="other"),
            "initial_id": lambda p, s: s["visual_centering"]["initial_evidence"].update(track_id=2),
            "initial_epoch": lambda p, s: s["visual_centering"]["initial_evidence"].update(tracking_epoch="other"),
            "final_frame": lambda p, s: s["visual_centering"]["final_evidence"].update(source_frame_sequence=99),
            "off_axis": lambda p, s: self.set_box(p, center=450.),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                provider, _, _, search = self.centered_search()
                mutate(provider, search)
                result = provider.prelock_call(fixtures.utterance(), vendor_head_search=search)
                self.assertFalse(result["available"], result)
        provider, source, _, search = self.centered_search()
        source.set_frame(10.1, sound_valid=False, epoch="epoch-b")
        provider.poll_once()
        self.assertFalse(provider.prelock_call(fixtures.utterance(), vendor_head_search=search)["available"])

    def test_confirmed_search_survives_preparation_delay_but_needs_fresh_same_person(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                provider, source, _, search = self.centered_search()
                for index in range(12):
                    source.set_frame(10.1+index*.1, sound_valid=False, track_id=2 if changed else 1)
                    provider.poll_once()
                # Live aiming must reject the expired original frame. A valid
                # completed search remains an anchor for newer actual geometry.
                self.assertFalse(provider.visual_aim(search["visual_evidence"])["available"])
                result = provider.prelock_call(fixtures.utterance(), vendor_head_search=search)
                self.assertTrue(result["available"], result)
                self.assertTrue(result["native_target_lock_verified"])
                self.assertEqual(result["direction"]["association_anchor_mono"], 9.81)
                if changed:
                    transition = result["direction"]["prelock_identity_transition"]
                    self.assertEqual(transition["from_identity"]["track_id"], 1)
                    self.assertEqual(transition["to_identity"]["track_id"], 2)
                    self.assertGreaterEqual(transition["frame_count"], 3)

    def test_prelock_track_transition_requires_three_stable_direction_consistent_frames(self):
        provider, source, _, search = self.centered_search()
        source.set_frame(10.1, sound_valid=False, track_id=2)
        provider.poll_once()
        one = provider.prelock_call(fixtures.utterance(), vendor_head_search=search)
        self.assertEqual(one["reason"], "head_search_target_changed")
        for now in (10.2, 10.3):
            source.set_frame(now, sound_valid=False, track_id=2)
            provider.poll_once()
        stable = provider.prelock_call(fixtures.utterance(), vendor_head_search=search)
        self.assertTrue(stable["available"], stable)
        source.set_frame(10.4, sound_valid=False, track_id=3)
        source.vision["result"]["tracks"][0]["bbox_normalized"].update(x1=.7, x2=.8)
        provider.poll_once()
        for now in (10.5, 10.6):
            source.set_frame(now, sound_valid=False, track_id=3)
            source.vision["result"]["tracks"][0]["bbox_normalized"].update(x1=.7, x2=.8)
            provider.poll_once()
        changed = provider.prelock_call(fixtures.utterance(), vendor_head_search=search)
        self.assertEqual(changed["reason"], "head_search_target_changed")

    def test_controlled_single_person_track_transition_becomes_the_prelock_identity(self):
        provider, source, _, search = self.centered_search()
        initial = copy.deepcopy(search["visual_evidence"])
        source.set_frame(10.1, sound_valid=False, track_id=2)
        provider.poll_once()
        row = provider.history[-1]
        frame = row["vision"]["result"]
        head = row["sensors"]["head"]
        final = {
            "track_id": 2, "tracking_epoch": frame["tracking_epoch"],
            "source_frame_sequence": frame["source_frame_sequence"],
            "received_monotonic": frame["received_monotonic"],
            "source_capture_mono": frame.get("source_capture_mono"),
            "head_settled_mono": frame["received_monotonic"]-.05,
            "head_yaw_deg": head["yaw_deg"], "head_pitch_deg": head["pitch_deg"],
        }
        search.update(completed_mono=10.1, head_after={"yaw":head["yaw_deg"], "pitch":head["pitch_deg"]},
                      visual_evidence=copy.deepcopy(final))
        search["visual_centering"].update(final_evidence=copy.deepcopy(final),
            identity_transition={"confirmed":True,
                "basis":"controlled_single_person_direction_consistency",
                "tracking_epoch":frame["tracking_epoch"], "from_track_id":initial["track_id"],
                "to_track_id":2, "direction_error_deg":.2, "tolerance_deg":5.})
        source.set_frame(10.2, sound_valid=False, track_id=2)
        provider.poll_once()
        result = provider.prelock_call(fixtures.utterance(), vendor_head_search=search)
        self.assertTrue(result["available"], result)
        self.assertEqual(result["target"]["track_id"], 2)
        search["visual_centering"]["identity_transition"]["direction_error_deg"] = 5.1
        self.assertFalse(provider.prelock_call(fixtures.utterance(), vendor_head_search=search)["available"])


if __name__ == "__main__":
    unittest.main()
