import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import wave


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COLLECT = load("m1_test_independent_collect", "collect-localization-verification.py")
EVALUATE = load("m1_test_independent_evaluate", "evaluate-localization-verification.py")


class IndependentVerificationTests(unittest.TestCase):
    def test_default_plan_uses_multiple_non_anchor_angles_distances_and_repeats(self):
        args = COLLECT.parse_args(["--room-label", "lab-a", "--source-height-m", "1.2"])
        self.assertGreaterEqual(len(args.angles), 4)
        self.assertGreaterEqual(len(args.distances), 2)
        self.assertEqual(args.repeats, 2)
        self.assertTrue(all(abs(angle) % 30 != 0 for angle in args.angles))

    def test_resume_arguments_do_not_require_retyping_physical_plan(self):
        args = COLLECT.parse_args(["--resume", "existing-session"])
        self.assertEqual(args.resume, "existing-session")
        self.assertIsNone(args.room_label)
        self.assertIsNone(args.source_height_m)

    def test_resume_restores_confirmed_files_and_rejects_changed_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav = root / "ambient_pre.wav"
            signal = root / "verification-noise.wav"
            for path, channels, seconds in ((wav, 6, 3), (signal, 1, 8)):
                with wave.open(str(path), "wb") as output:
                    output.setnchannels(channels); output.setsampwidth(2); output.setframerate(16000)
                    output.writeframes(b"\0" * channels * 2 * 16000 * seconds)
            config = {"mode": "independent_localization_verification", "host": "robot",
                "room_label": "lab-a", "source_height_m": 1.2, "angles": [15., -45., 75., -105.],
                "distances": [.75, 2.5], "repeats": 2, "duration_seconds": 5.,
                "signal_file": str(signal), "dataset_role": "verification_only", "training_allowed": False}
            (root / "manifest.json").write_text(json.dumps({"schema": "m1-localization-session/v1",
                "mode": "independent_localization_verification", "status": "draft_saved", "config": config}), encoding="utf-8")
            recording = {"kind": "negative", "condition": "ambient", "negative_phase": "ambient_pre", "included": True,
                "wav_path": wav.name, "sha256": COLLECT.sha256(wav)}
            dataset = COLLECT.document(type("Session", (), {"path": root})(), {"identity": {}}, [recording],
                room="lab-a", source_height=1.2, angles=config["angles"], distances=config["distances"],
                repeats=2, completed=False)
            (root / "verification-dataset.json").write_text(json.dumps(dataset), encoding="utf-8")
            args = COLLECT.parse_args(["--resume", str(root)])
            session, frozen, accepted, restored_signal = COLLECT.resume_session(root, args)
            self.assertEqual(session.path, root.resolve())
            self.assertEqual(len(accepted), 1)
            self.assertEqual(restored_signal, signal.resolve())
            wav.write_bytes(wav.read_bytes() + b"changed")
            with self.assertRaisesRegex(Exception, "哈希"):
                COLLECT.resume_session(root, COLLECT.parse_args(["--resume", str(root)]))

    def test_document_is_verification_only_and_never_deployable(self):
        class Session:
            path = Path(".")
        result = COLLECT.document(Session(), {"identity": {}}, [], room="lab-a",
                                  source_height=1.2, angles=[15, -45, 75, -105],
                                  distances=[.75, 2.5], repeats=2, completed=False)
        self.assertEqual(result["dataset_role"], "verification_only")
        self.assertIs(result["training_allowed"], False)
        self.assertNotIn("activation_allowed", result)

    def test_aggregate_reports_trials_false_outputs_and_width_coverage(self):
        trials = [
            {"kind": "positive", "total_frames": 4, "valid_frames": 3,
             "expected_azimuth_deg": 15.0, "distance_m": .75,
             "errors_deg": [5.0, 10.0, 40.0], "error_width_pairs": [(5.0, 8.0), (10.0, 8.0), (40.0, 50.0)],
             "trial_within_30_deg": True},
            {"kind": "positive", "total_frames": 4, "valid_frames": 0,
             "expected_azimuth_deg": -45.0, "distance_m": 2.5,
             "errors_deg": [], "error_width_pairs": [], "trial_within_30_deg": False},
            {"kind": "negative", "condition": "ambient", "total_frames": 5, "valid_frames": 1},
        ]
        result = EVALUATE.aggregate_trials(trials)
        self.assertEqual(result["positive_trials"], 2)
        self.assertEqual(result["negative_trials"], 1)
        self.assertEqual(result["trial_within_30_deg_rate"], .5)
        self.assertEqual(result["negative_false_output_rate"], .2)
        self.assertEqual(result["score_peak_width_coverage"], 2 / 3)

    def test_validation_rejects_incomplete_or_training_dataset(self):
        with self.assertRaisesRegex(ValueError, "incomplete"):
            EVALUATE.validate_dataset(Path("."), {
                "schema": "m1-localization-independent-verification/v1", "completed": False}, {})
        with self.assertRaisesRegex(ValueError, "isolated"):
            EVALUATE.validate_dataset(Path("."), {
                "schema": "m1-localization-independent-verification/v1", "completed": True,
                "dataset_role": "training", "training_allowed": True}, {})

    def test_validation_checks_wav_hash_and_ground_truth(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav = root / "positive.wav"
            with wave.open(str(wav), "wb") as output:
                output.setnchannels(6); output.setsampwidth(2); output.setframerate(16000)
                output.writeframes(b"\0" * 6 * 2 * 1024)
            model = {"templates": [{"azimuth_deg": 0}]}
            dataset = {"schema": "m1-localization-independent-verification/v1", "completed": True,
                "dataset_role": "verification_only", "training_allowed": False,
                "sample_rate": 16000, "channels": 6, "channel_indices": [0, 2, 3],
                "fixed_version": {"identity": {"model_sha256": EVALUATE.canonical_sha256(model)}},
                "recordings": [
                    {"wav_path": "positive.wav", "sha256": EVALUATE.file_sha256(wav), "included": True,
                     "kind": "positive", "expected_azimuth_deg": 15, "distance_m": 1,
                     "source_height_m": 1.2},
                    {"wav_path": "positive.wav", "sha256": EVALUATE.file_sha256(wav), "included": True,
                     "kind": "negative", "condition": "ambient"},
                ]}
            self.assertEqual(len(EVALUATE.validate_dataset(root, dataset, model)), 2)
            dataset["recordings"][0]["sha256"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "hash changed"):
                EVALUATE.validate_dataset(root, dataset, model)


if __name__ == "__main__":
    unittest.main()
