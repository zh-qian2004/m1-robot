import importlib.util
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit-approach-timing.py"
SPEC = importlib.util.spec_from_file_location("audit_approach_timing", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ApproachTimingAuditTest(unittest.TestCase):
    def test_summary_deduplicates_scan_sequences_and_never_verifies_profile(self):
        rows = []
        for index in range(60):
            rows.append({"scan": {"sequence": index, "timestamp_valid": True,
                "captured_mono": index, "received_mono": index + .1}})
        rows.append({"scan": {"sequence": 59, "timestamp_valid": True,
            "captured_mono": 59, "received_mono": 59.2}})
        vision = {"ros": {"capture_to_detector_result_latency": {
            "sample_count": 100, "min_ms": 80., "median_ms": 100., "max_ms": 220.}}}
        result = MODULE.summarize(rows, vision, vision, [])
        self.assertEqual(result["lidar"]["unique_sequences"], 60)
        self.assertAlmostEqual(result["lidar"]["header_to_dashboard_receipt_ms"]["max_ms"], 200.)
        self.assertTrue(result["quality_gate"]["passed_for_development"])
        self.assertFalse(result["quality_gate"]["passed_for_profile_activation"])
        self.assertFalse(result["timing_verified"])

    def test_invalid_timestamps_and_http_errors_fail_development_gate(self):
        rows = [{"scan": {"sequence": 1, "timestamp_valid": False,
                           "captured_mono": 2., "received_mono": 1.}}]
        result = MODULE.summarize(rows, {}, {}, [{"message": "offline"}])
        self.assertEqual(result["lidar"]["unique_sequences"], 0)
        self.assertFalse(result["quality_gate"]["passed_for_development"])


if __name__ == "__main__":
    unittest.main()
