import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze-approach-calibration.py"
SPEC = importlib.util.spec_from_file_location("analyze_approach_calibration", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def sample(phase, role, index=0):
    truth = {"front_near": (0, 1), "left_near": (45, 1.4), "right_near": (-45, 1.4),
             "front_holdout": (10, 1.2), "left_holdout": (30, 1.3), "right_holdout": (-30, 1.3)}
    angle, distance = truth.get(phase, (None, None))
    person = phase != "background"
    return {
        "server_mono": 10 + index, "pcm_recorded": False,
        "local_request_mono": 20 + index, "local_received_mono": 20.1 + index,
        "vision": {"age_seconds": .02, "result": {"source_capture_mono": 9.98 + index,
            "tracks": ([{"label": "person", "track_state": "confirmed", "missed_frames": 0,
                         "track_id": 1}] if person else [])}},
        "sound": ({"valid": True, "azimuth_deg": angle, "analysis_window": {
            "start_mono": 9.7 + index, "end_mono": 10 + index, "centre_mono": 9.85 + index}}
            if angle is not None else {"valid": False}),
        "native_target": ({"valid": True, "distance_m": distance, "age_ms": 10}
                          if distance is not None else {"valid": False}),
    }


class AnalyzeApproachCalibrationTest(unittest.TestCase):
    def build_session(self, root, *, completed=True, corrupt_hash=False, empty_holdout=False,
                      role_leak=False, withdraw_extra=True):
        root.mkdir()
        attempts = []
        for index, phase in enumerate(MODULE.EXPECTED_PHASES):
            role = MODULE.ROLE_BY_PHASE[phase]
            if role_leak and phase == "front_holdout":
                role = "calibration"
            image = root / f"{phase}.jpg"
            image.write_bytes((phase + "-image").encode())
            digest = hashlib.sha256(image.read_bytes()).hexdigest()
            truth = None
            if phase not in ("background", "visible_motion"):
                bearing, distance = {"front_near": (0, 1), "left_near": (45, 1.4),
                    "right_near": (-45, 1.4), "front_holdout": (10, 1.2),
                    "left_holdout": (30, 1.3), "right_holdout": (-30, 1.3)}[phase]
                truth = {"bearing_deg": bearing, "distance_m": distance,
                         "x_forward_m": 1, "y_left_m": 0,
                         "measurement_source": "operator_external_measurement"}
            capture = f"{phase}__attempt01"
            values = [] if empty_holdout and phase.endswith("holdout") else [sample(phase, role, index)]
            (root / f"{capture}.jsonl").write_text("".join(
                json.dumps(value, allow_nan=False) + "\n" for value in values), encoding="utf-8")
            attempts.append({"phase": phase, "capture_phase": capture, "attempt": 1,
                "dataset_role": role, "ground_truth": truth, "status": "confirmed", "included": True,
                "samples": len(values), "images": [{"path": image.name,
                    "sha256": "0" * 64 if corrupt_hash and phase == "background" else digest,
                    "detector_frame_binding_verified": False}]})
        if withdraw_extra:
            attempts.append({"phase": "front_near", "capture_phase": "front_near__attempt02",
                "attempt": 2, "dataset_role": "calibration", "ground_truth": {"bearing_deg": 0,
                "distance_m": 1}, "status": "withdrawn", "included": False, "samples": 0, "images": []})
        manifest = {"schema": MODULE.SCHEMA, "completed": completed, "base_actions_sent": 0,
            "head_actions_sent": 0, "pcm_recorded": False, "calibration_profile_generated": False,
            "attempts": attempts}
        (root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return root

    def test_complete_session_is_role_separated_deterministic_and_never_verified(self):
        with tempfile.TemporaryDirectory() as temp:
            session = self.build_session(Path(temp) / "session-a")
            result, draft = MODULE.analyze_session(session)
            self.assertEqual(result["counts"]["verification_samples"], 3)
            self.assertEqual(result["counts"]["calibration_samples"], 5)
            self.assertEqual(result["counts"]["excluded_attempts"], 1)
            self.assertFalse(result["deployable"])
            self.assertFalse(draft["deployable"])
            self.assertFalse(draft["camera"]["image_mapping"]["verified"])
            first = MODULE.canonical_json(result)
            second = MODULE.canonical_json(MODULE.analyze_session(session)[0])
            self.assertEqual(first, second)

    def test_outputs_include_json_draft_and_markdown(self):
        with tempfile.TemporaryDirectory() as temp:
            session = self.build_session(Path(temp) / "session-a")
            output = Path(temp) / "out"
            MODULE.write_outputs(session, output)
            self.assertTrue((output / "analysis-result.json").is_file())
            self.assertTrue((output / "approach-calibration.draft.json").is_file())
            self.assertIn("verified", (output / "report.md").read_text(encoding="utf-8"))

    def test_incomplete_hash_error_role_leak_and_empty_holdout_fail_closed(self):
        cases = ({"completed": False}, {"corrupt_hash": True}, {"role_leak": True},
                 {"empty_holdout": True})
        for number, kwargs in enumerate(cases):
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as temp:
                session = self.build_session(Path(temp) / f"session-{number}", **kwargs)
                with self.assertRaises(MODULE.AnalysisError):
                    MODULE.analyze_session(session)

    def test_nonfinite_or_pcm_sample_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            session = self.build_session(Path(temp) / "session-a")
            path = session / "front_near__attempt01.jsonl"
            value = json.loads(path.read_text())
            value["pcm_recorded"] = True
            path.write_text(json.dumps(value) + "\n", encoding="utf-8")
            with self.assertRaises(MODULE.AnalysisError):
                MODULE.analyze_session(session)


if __name__ == "__main__":
    unittest.main()
