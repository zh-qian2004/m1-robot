import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "manage-approach-evidence.py"
spec = importlib.util.spec_from_file_location("m1_manage_approach_evidence", SCRIPT)
MODULE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(MODULE)


class EvidenceManagementTests(unittest.TestCase):
    def make_session(self, root, name, *, completed=False, age_days=60, governed=True):
        path = root / name
        path.mkdir()
        manifest = {"schema": "m1-joint-approach-evidence/v1", "completed": completed,
                    "created_at": (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat(),
                    "pcm_recorded": False, "calibration_profile_generated": False, "attempts": []}
        if governed:
            manifest["data_governance"] = {"retention_days": 30 if not completed else 180,
                                           "contains_person_images": True}
        (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (path / "context.jpg").write_bytes(b"image")
        return path

    def test_inventory_counts_bytes_and_never_infers_pcm(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_session(root, "old-failed")
            result = MODULE.inventory(root)
            self.assertEqual(result["totals"]["sessions"], 1)
            self.assertEqual(result["sessions"][0]["file_count"], 2)
            self.assertIs(result["sessions"][0]["pcm_recorded"], False)
            self.assertTrue(result["sessions"][0]["contains_person_images"])

    def test_plan_blocks_unknown_and_within_retention(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_session(root, "recent", age_days=2)
            unknown = root / "unknown"; unknown.mkdir(); (unknown / "x").write_text("x")
            plan = MODULE.cleanup_plan(MODULE.inventory(root))
            entries = {item["session_id"]: item for item in plan["entries"]}
            self.assertFalse(entries["recent"]["eligible"])
            self.assertIn("within_retention_period", entries["recent"]["reasons"])
            self.assertFalse(entries["unknown"]["eligible"])
            self.assertIn("unknown_or_invalid_manifest", entries["unknown"]["reasons"])

    def test_apply_requires_exact_confirmation_and_moves_recoverably(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "sessions"; root.mkdir()
            source = self.make_session(root, "old-failed")
            plan = MODULE.cleanup_plan(MODULE.inventory(root))
            plan_path = Path(directory) / "plan.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "exact"):
                MODULE.apply_plan(plan_path, root, "yes")
            result, result_path = MODULE.apply_plan(
                plan_path, root, "MOVE-ELIGIBLE-SESSIONS-TO-QUARANTINE")
            self.assertFalse(source.exists())
            self.assertTrue(Path(result["moved"][0]["to"]).is_dir())
            self.assertTrue(result["recoverable"])
            self.assertTrue(result_path.is_file())

    def test_apply_rejects_session_changed_after_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "sessions"; root.mkdir()
            source = self.make_session(root, "old-failed")
            plan = MODULE.cleanup_plan(MODULE.inventory(root))
            plan_path = Path(directory) / "plan.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            (source / "manifest.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "changed"):
                MODULE.apply_plan(plan_path, root, "MOVE-ELIGIBLE-SESSIONS-TO-QUARANTINE")


if __name__ == "__main__":
    unittest.main()
