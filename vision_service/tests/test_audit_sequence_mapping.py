import importlib.util
from pathlib import Path
import sys
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit-sequence-mapping.py"
SPEC = importlib.util.spec_from_file_location("audit_sequence_mapping", SCRIPT)
AUDIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIT)


def line(timestamp, internal, camera):
    return (f"[D][{timestamp}][img_subscription.cpp:188] [ImgSub] "
            f"NV12(shm) #{internal} notify_seq={camera} 640x640 status=Exact\n")


class SequenceMappingAuditTests(unittest.TestCase):
    def test_splits_resets_and_reports_offset_changes_and_stable_tail(self):
        anchors = AUDIT.parse([
            line("2026-11-28 10:00:00.000", 100, 179),
            line("2026-11-28 10:00:10.000", 200, 279),
            line("2026-11-28 10:00:20.000", 300, 379),
            line("2026-11-28 11:00:00.000", 100, 182),
            line("2026-11-28 11:00:10.000", 200, 282),
            line("2026-11-28 11:00:20.000", 300, 379),
            line("2026-11-28 11:00:30.000", 400, 479),
        ])
        result = AUDIT.audit(anchors)
        self.assertEqual(result["anchor_count"], 7)
        self.assertEqual(result["epoch_count"], 2)
        self.assertTrue(result["epochs"][0]["constant_offset_for_entire_epoch"])
        self.assertEqual(result["epochs"][0]["offsets"], [79])
        self.assertFalse(result["epochs"][1]["constant_offset_for_entire_epoch"])
        self.assertEqual(result["epochs"][1]["adjacent_gap_mismatch_count"], 1)
        self.assertEqual(result["epochs"][1]["stable_tail_anchor_count"], 2)
        self.assertFalse(result["non_anchor_extrapolation_authorized"])

    def test_empty_input_is_explicit(self):
        result = AUDIT.audit(AUDIT.parse(["unrelated\n"]))
        self.assertEqual(result["anchor_count"], 0)
        self.assertEqual(result["reason"], "no_anchors")


if __name__ == "__main__":
    unittest.main()

