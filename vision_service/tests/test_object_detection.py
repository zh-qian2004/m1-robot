import json
import sys
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from processors.object_detection import (DEBUG_SOURCE_MAX_BYTES, ObjectDetectionProcessor,
                                        parse_multitask_result, sanitize_source_metadata)
from result_bus import ResultBus
from ros_runtime import VisionRosRuntime


SAMPLE = {
    "frame_seq": 42,
    "model_input_width": 960,
    "model_input_height": 544,
    "body_count": 2,
    "body_boxes": [
        {"confidence": 0.91, "x_offset": 10, "y_offset": 20, "width": 100, "height": 200},
        {"confidence": 0.2, "x_offset": 0, "y_offset": 0, "width": 10, "height": 10},
    ],
    "head_count": 1,
    "head_boxes": [
        {"confidence": 0.8, "x_offset": 930, "y_offset": 500, "width": 80, "height": 80},
    ],
    "face_count": 0,
    "face_boxes": [],
    "hand_count": 0,
    "hand_boxes": [],
    "keypoints_count": 1,
}


class FakeRuntime:
    def __init__(self):
        self.flags = []
        self.bindings = {}

    def set_detection_enabled(self, enabled):
        self.flags.append(enabled)

    def capture_binding(self, sequence):
        return self.bindings.get(sequence)


class FailingRuntime(FakeRuntime):
    def set_detection_enabled(self, enabled):
        raise RuntimeError("publisher unavailable")


class ParserTests(unittest.TestCase):
    def test_normalizes_filters_and_clamps_boxes(self):
        event = parse_multitask_result(json.dumps(SAMPLE), 0.5, received_at=100,
                                       received_monotonic=50, model="test.hbm")
        self.assertEqual(event["source_frame_sequence"], 42)
        self.assertEqual(event["detection_count"], 1)
        self.assertEqual(event["detections"][0]["label"], "person")
        self.assertEqual(event["detections"][0]["bbox_normalized"]["x1"], 0.010417)
        self.assertEqual(event["metadata"]["ignored_source_boxes"], 1)
        self.assertNotIn("head", [item["label"] for item in event["detections"]])
        self.assertIsNone(event["source_capture_mono"])
        self.assertIsNone(event["source_time_uncertainty_ms"])
        self.assertEqual(event["source_timestamp_kind"], "receipt_only_capture_time_unavailable")

    def test_rejects_invalid_payload(self):
        with self.assertRaises(ValueError):
            parse_multitask_result("not-json")
        with self.assertRaises(ValueError):
            parse_multitask_result(json.dumps({"model_input_width": 0, "model_input_height": 1}))

    def test_source_debug_preserves_original_coordinates_and_numeric_keypoints_only(self):
        raw = dict(SAMPLE)
        raw.update(image="secret-jpeg", pcm=[12, 34], timestamp=123.)
        raw["keypoints"] = [{"body_index":0, "points":[{"x":12.5,"y":34.,"score":.95}],
            "image_data":[1]*1000, "payload":"not metadata", "label":"body"}]
        debug = sanitize_source_metadata(json.dumps(raw))
        self.assertFalse(debug["truncated"])
        self.assertEqual(debug["payload"]["head_boxes"][0]["width"],80)
        self.assertEqual(debug["payload"]["head_boxes"][0]["x_offset"],930)
        self.assertEqual(debug["payload"]["keypoints"][0]["points"][0]["x"],12.5)
        self.assertNotIn("image",debug["payload"])
        self.assertNotIn("pcm",debug["payload"])
        self.assertNotIn("timestamp",debug["payload"])
        self.assertNotIn("image_data",debug["payload"]["keypoints"][0])
        self.assertNotIn("payload",debug["payload"]["keypoints"][0])

    def test_source_debug_bounds_nested_arrays_and_reports_truncation(self):
        raw = dict(SAMPLE)
        raw["body_boxes"] = raw["body_boxes"]*1000
        raw["keypoints"] = [{"points":[{"x":float(index),"y":12.123456789,"confidence":.9123456789}
            for index in range(1000)]} for _ in range(1000)]
        debug = sanitize_source_metadata(raw)
        self.assertTrue(debug["truncated"])
        self.assertLessEqual(len(debug["payload"]["body_boxes"]),128)
        self.assertLess(len(json.dumps(debug,ensure_ascii=False).encode()),DEBUG_SOURCE_MAX_BYTES)
        with self.assertRaises(ValueError):sanitize_source_metadata("x"*(2*1024*1024+1))


class ProcessorTests(unittest.TestCase):
    def config(self, **overrides):
        config = {
            "enabled": True,
            "auto_start": False,
            "manage_source_enable": True,
            "probe_existing_stream_seconds": 0,
            "source_stale_after_seconds": 1,
            "warmup_seconds": 0.01,
            "confidence_threshold": 0.5,
            "result_topic": "/result",
            "enable_topic": "/flag",
            "model": "test.hbm",
        }
        config.update(overrides)
        return config

    def test_start_enables_owned_source_and_stop_disables_it(self):
        runtime = FakeRuntime()
        processor = ObjectDetectionProcessor(self.config(), ResultBus(), runtime)
        processor.start()
        self.assertEqual(runtime.flags, [True])
        self.assertTrue(processor.status()["owns_source_enable"])
        processor.stop()
        self.assertEqual(runtime.flags, [True, False])

    def test_existing_stream_is_not_disabled_on_stop(self):
        runtime = FakeRuntime()
        processor = ObjectDetectionProcessor(self.config(), ResultBus(), runtime)
        processor.handle_raw_result(json.dumps(SAMPLE), time.time(), time.monotonic())
        processor.start()
        processor.stop()
        self.assertEqual(runtime.flags, [])

    def test_active_processor_publishes_normalized_result(self):
        runtime = FakeRuntime()
        bus = ResultBus()
        processor = ObjectDetectionProcessor(self.config(manage_source_enable=False), bus, runtime)
        processor.start()
        processor.handle_raw_result(json.dumps(SAMPLE), 100, time.monotonic())
        self.assertEqual(bus.latest_result()["detection_count"], 1)
        self.assertEqual(processor.status()["output_frames"], 1)

    def test_exact_camera_header_binding_is_published_without_geometry_claim(self):
        runtime = FakeRuntime()
        runtime.bindings[42] = {
            "verified_exact_sequence_match": True,
            "source_frame_sequence": 42,
            "source_capture_mono": 48.5,
            "source_timestamp_kind": "camera_header_sequence_match_ros_clock",
            "source_time_uncertainty_ms": None,
            "camera_frame_id": "camera_frame seq=42 fid=126",
            "camera_width": 640,
            "camera_height": 640,
            "geometry_mapping_inferred": False,
            "image_data_accessed": False,
        }
        bus = ResultBus()
        processor = ObjectDetectionProcessor(self.config(manage_source_enable=False), bus, runtime)
        processor.start()
        processor.handle_raw_result(json.dumps(SAMPLE), 100, 52.)
        event = bus.latest_result()
        self.assertEqual(event["source_capture_mono"], 48.5)
        self.assertEqual(event["source_timestamp_kind"], "camera_header_sequence_match_ros_clock")
        self.assertFalse(event["source_capture_binding"]["geometry_mapping_inferred"])
        debug = processor.source_debug_snapshot(now_monotonic=52.1)
        self.assertEqual(debug["source_capture_mono"], 48.5)
        self.assertFalse(debug["source_capture_binding"]["image_data_accessed"])

    def test_stopped_processor_observes_source_without_publishing(self):
        bus = ResultBus()
        processor = ObjectDetectionProcessor(self.config(), bus, FakeRuntime())
        processor.handle_raw_result(json.dumps(SAMPLE), time.time(), time.monotonic())
        self.assertIsNone(bus.latest_result())
        self.assertTrue(processor.status()["source_online"])

    def test_start_failure_is_reported(self):
        processor = ObjectDetectionProcessor(self.config(), ResultBus(), FailingRuntime())
        with self.assertRaises(RuntimeError):
            processor.start()
        self.assertEqual(processor.status()["state"], "failed")
        self.assertEqual(processor.status()["last_error"]["code"], "start_failed")

    def test_debug_source_is_read_only_bounded_and_receipt_aged_even_while_stopped(self):
        bus=ResultBus()
        processor=ObjectDetectionProcessor(self.config(),bus,FakeRuntime())
        processor.handle_raw_result(json.dumps(SAMPLE),100.,50.)
        debug=processor.source_debug_snapshot(now_monotonic=50.1)
        self.assertTrue(debug["available"])
        self.assertTrue(debug["diagnostic_only"])
        self.assertFalse(debug["geometry_validated"])
        self.assertIsNone(debug["source_capture_mono"])
        self.assertAlmostEqual(debug["age_ms"],100.)
        self.assertIsNone(bus.latest_result())
        debug["payload"]["body_boxes"][0]["x_offset"]=999
        self.assertEqual(processor.source_debug_snapshot(now_monotonic=50.2)["payload"]["body_boxes"][0]["x_offset"],10)
        stale=processor.source_debug_snapshot(now_monotonic=52.)
        self.assertFalse(stale["available"])
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["reason"],"stale")
        self.assertLess(len(json.dumps(stale,ensure_ascii=False).encode()),DEBUG_SOURCE_MAX_BYTES)

    def test_invalid_new_debug_source_cannot_refresh_the_old_metadata(self):
        processor=ObjectDetectionProcessor(self.config(),ResultBus(),FakeRuntime())
        processor.handle_raw_result(json.dumps(SAMPLE),100.,50.)
        processor.handle_raw_result("not-json",101.,51.)
        debug=processor.source_debug_snapshot(now_monotonic=51.1)
        self.assertFalse(debug["available"])
        self.assertNotIn("payload",debug)
        self.assertEqual(debug["reason"],"invalid_source_metadata")


class CameraHeaderBindingTests(unittest.TestCase):
    def runtime(self):
        return VisionRosRuntime(
            {"camera_header_history_size": 300},
            {"result_topic": "/result", "enable_topic": "/flag"},
            lambda *_args: None,
        )

    def test_exact_sequence_match_is_detached_and_counted(self):
        runtime = self.runtime()
        runtime.camera_headers.append({
            "source_frame_sequence": 42,
            "source_capture_mono": 10.5,
            "camera_header_received_mono": 10.51,
            "camera_header_receive_latency_ms": 10.0,
            "header_stamp_seconds": 1010.5,
            "camera_frame_id": "camera_frame seq=42 fid=126",
            "camera_topic": "/camera/image_nv12",
            "camera_encoding": "nv12_shm",
            "camera_width": 640,
            "camera_height": 640,
        })
        runtime.sequence_mapping_anchors[7] = 42
        runtime.sequence_mapping_last_refresh_mono = time.monotonic()
        binding = runtime.capture_binding(7)
        self.assertTrue(binding["verified_exact_sequence_match"])
        self.assertFalse(binding["geometry_mapping_inferred"])
        self.assertEqual(binding["camera_header_receive_latency_ms"], 10.0)
        self.assertEqual(binding["vendor_internal_frame_sequence"], 7)
        self.assertEqual(binding["camera_sequence_mapping"]["camera_notify_sequence"], 42)
        self.assertEqual(runtime.camera_sequence_matches, 1)
        binding["camera_frame_id"] = "changed"
        self.assertNotEqual(runtime.camera_headers[0]["camera_frame_id"], "changed")
        self.assertIsNone(runtime.capture_binding(8))
        self.assertEqual(runtime.camera_sequence_misses, 1)

    def test_numeric_equality_without_vendor_anchor_fails_closed(self):
        runtime = self.runtime()
        runtime.camera_headers.append({
            "source_frame_sequence": 42,
            "source_capture_mono": 10.5,
            "header_stamp_seconds": 1010.5,
            "camera_frame_id": "camera_frame seq=42 fid=126",
        })
        runtime.sequence_mapping_last_refresh_mono = time.monotonic()
        self.assertIsNone(runtime.capture_binding(42))
        self.assertEqual(runtime.camera_sequence_misses, 1)

    def test_status_reports_camera_header_receive_latency_distribution(self):
        runtime = self.runtime()
        for sequence, latency in ((40, 8.0), (41, 12.0), (42, 10.0), (43, 14.0)):
            runtime.camera_headers.append({
                "source_frame_sequence": sequence,
                "source_capture_mono": float(sequence),
                "camera_header_received_mono": float(sequence)+latency/1000,
                "camera_header_receive_latency_ms": latency,
                "header_stamp_seconds": 1000.+sequence,
                "camera_frame_id": f"camera_frame seq={sequence} fid={sequence*3}",
            })
        status = runtime.status()
        self.assertEqual(status["latest_camera_header_sequence"], 43)
        self.assertEqual(status["camera_header_receive_latency"], {
            "sample_count": 4,
            "latest_ms": 14.0,
            "min_ms": 8.0,
            "median_ms": 11.0,
            "max_ms": 14.0,
        })

    def test_status_reports_anchor_offset_candidate_without_authorizing_extrapolation(self):
        runtime = self.runtime()
        runtime.sequence_mapping_anchors.update({100: 179, 200: 279, 300: 379})
        diagnostic = runtime.status()["camera_sequence_mapping_diagnostics"]
        self.assertTrue(diagnostic["constant_offset_candidate"])
        self.assertEqual(diagnostic["candidate_offset"], 79)
        self.assertEqual(diagnostic["offset_candidates"], [79])
        self.assertTrue(diagnostic["all_adjacent_gaps_match"])
        self.assertFalse(diagnostic["extrapolation_authorized"])
        self.assertEqual(len(diagnostic["recent_anchors"]), 3)

        runtime.sequence_mapping_anchors[300] = 380
        diagnostic = runtime.status()["camera_sequence_mapping_diagnostics"]
        self.assertFalse(diagnostic["constant_offset_candidate"])
        self.assertIsNone(diagnostic["candidate_offset"])
        self.assertEqual(diagnostic["offset_candidates"], [79, 80])

    def test_status_reports_deduplicated_exact_binding_latency_distribution(self):
        runtime = self.runtime()
        for internal, camera, latency in ((100, 200, 160.0), (200, 300, 180.0),
                                           (200, 300, 999.0)):
            runtime.note_capture_binding({
                "camera_sequence_mapping": {
                    "vendor_internal_frame_sequence": internal,
                    "camera_notify_sequence": camera,
                },
                "detector_result_after_camera_header_ms": latency-60.0,
                "capture_to_detector_result_ms": latency,
            })
        status = runtime.status()
        self.assertEqual(status["capture_to_detector_result_latency"], {
            "sample_count": 2, "min_ms": 160.0, "median_ms": 170.0, "max_ms": 180.0,
        })
        self.assertEqual(status["camera_header_to_detector_result_latency"], {
            "sample_count": 2, "min_ms": 100.0, "median_ms": 110.0, "max_ms": 120.0,
        })
        self.assertEqual(status["last_successful_capture_binding"]
                         ["capture_to_detector_result_ms"], 999.0)

    def test_conflicting_duplicate_sequence_fails_closed(self):
        runtime = self.runtime()
        base = {"source_frame_sequence": 42, "header_stamp_seconds": 1000.,
                "camera_topic": "/camera/image_nv12", "camera_encoding": "nv12_shm",
                "camera_width": 640, "camera_height": 640}
        runtime.camera_headers.extend([
            {**base, "source_capture_mono": 10., "camera_frame_id": "camera_frame seq=42 fid=1"},
            {**base, "source_capture_mono": 11., "camera_frame_id": "camera_frame seq=42 fid=2"},
        ])
        runtime.sequence_mapping_anchors[7] = 42
        runtime.sequence_mapping_last_refresh_mono = time.monotonic()
        self.assertIsNone(runtime.capture_binding(7))
        self.assertEqual(runtime.camera_sequence_misses, 1)


if __name__ == "__main__":
    unittest.main()
