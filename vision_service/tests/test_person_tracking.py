import sys
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from processors.person_tracking import PersonTrackingProcessor, _iou
from result_bus import ResultBus


def frame(sequence, boxes, now):
    detections = []
    for index, (x1, y1, x2, y2) in enumerate(boxes):
        detections.append({
            "id": f"{sequence}:body:{index}",
            "class_id": 0,
            "label": "person",
            "source_label": "body",
            "confidence": 0.9,
            "bbox_normalized": {"x1": x1, "y1": y1, "x2": x2, "y2": y2},
        })
    return {
        "type": "detection_frame",
        "processor": "object_detection",
        "model": "test.hbm",
        "source_frame_sequence": sequence,
        "source_timestamp": None,
        "received_at": 1000 + now,
        "received_monotonic": now,
        "source_width": 960,
        "source_height": 544,
        "detections": detections,
    }


class PersonTrackingTests(unittest.TestCase):
    def config(self, **overrides):
        config = {
            "enabled": True,
            "auto_start": True,
            "iou_threshold": 0.2,
            "center_distance_threshold": 0.18,
            "smoothing_alpha": 0.65,
            "velocity_alpha": 0.5,
            "min_confirmed_hits": 2,
            "max_missed_frames": 2,
        }
        config.update(overrides)
        return config

    def test_iou(self):
        left = {"x1": 0, "y1": 0, "x2": 0.5, "y2": 0.5}
        right = {"x1": 0.25, "y1": 0.25, "x2": 0.75, "y2": 0.75}
        self.assertAlmostEqual(_iou(left, left), 1.0)
        self.assertAlmostEqual(_iou(left, right), 1 / 7)

    def test_moving_person_keeps_id_and_becomes_confirmed(self):
        bus = ResultBus()
        tracker = PersonTrackingProcessor(self.config(), bus)
        tracker.start()
        first = tracker.process_frame(frame(1, [(0.1, 0.1, 0.4, 0.8)], 1.0))
        second = tracker.process_frame(frame(2, [(0.12, 0.1, 0.42, 0.8)], 1.1))
        self.assertEqual(first["tracks"][0]["track_id"], second["tracks"][0]["track_id"])
        self.assertEqual(second["tracks"][0]["track_state"], "confirmed")
        self.assertEqual(second["events"][0]["type"], "person_entered")
        self.assertGreater(second["tracks"][0]["velocity"]["x"], 0)

    def test_two_people_keep_distinct_ids_when_order_changes(self):
        bus = ResultBus()
        tracker = PersonTrackingProcessor(self.config(min_confirmed_hits=1), bus)
        tracker.start()
        first = tracker.process_frame(frame(1, [
            (0.05, 0.1, 0.25, 0.8), (0.65, 0.1, 0.9, 0.8),
        ], 1.0))
        second = tracker.process_frame(frame(2, [
            (0.63, 0.1, 0.88, 0.8), (0.07, 0.1, 0.27, 0.8),
        ], 1.1))
        first_left_id = min(first["tracks"], key=lambda item: item["bbox_normalized"]["x1"])["track_id"]
        second_left_id = min(second["tracks"], key=lambda item: item["bbox_normalized"]["x1"])["track_id"]
        self.assertEqual(first_left_id, second_left_id)
        self.assertEqual(len({item["track_id"] for item in second["tracks"]}), 2)

    def test_lost_track_is_removed_and_emits_left(self):
        tracker = PersonTrackingProcessor(self.config(min_confirmed_hits=1), ResultBus())
        tracker.start()
        tracker.process_frame(frame(1, [(0.1, 0.1, 0.4, 0.8)], 1.0))
        lost = tracker.process_frame(frame(2, [], 1.1))
        self.assertEqual(lost["tracks"][0]["track_state"], "lost")
        tracker.process_frame(frame(3, [], 1.2))
        removed = tracker.process_frame(frame(4, [], 1.3))
        self.assertEqual(removed["track_count"], 0)
        self.assertEqual(removed["events"][0]["type"], "person_left")

    def test_stop_clears_tracks_and_ignores_frames(self):
        tracker = PersonTrackingProcessor(self.config(), ResultBus())
        tracker.start()
        tracker.process_frame(frame(1, [(0.1, 0.1, 0.4, 0.8)], time.monotonic()))
        tracker.stop()
        self.assertEqual(tracker.status()["active_tracks"], 0)
        self.assertIsNone(tracker.process_frame(frame(2, [], time.monotonic())))

    def test_epoch_is_stable_within_tracking_and_changes_on_reset_or_new_instance(self):
        tracker = PersonTrackingProcessor(self.config(min_confirmed_hits=1), ResultBus())
        tracker.start()
        first = tracker.process_frame(frame(1, [(0.1, 0.1, 0.4, 0.8)], 1.0))
        second = tracker.process_frame(frame(2, [(0.1, 0.1, 0.4, 0.8)], 1.1))
        self.assertEqual(first["tracking_epoch"], second["tracking_epoch"])
        self.assertEqual(first["tracks"][0]["tracking_epoch"], first["tracking_epoch"])
        tracker.reset()
        self.assertNotEqual(tracker.status()["tracking_epoch"], first["tracking_epoch"])
        replacement = PersonTrackingProcessor(self.config(), ResultBus())
        self.assertNotEqual(replacement.tracking_epoch, tracker.tracking_epoch)

    def test_capture_time_is_not_fabricated_from_receive_time(self):
        tracker = PersonTrackingProcessor(self.config(), ResultBus())
        tracker.start()
        output = tracker.process_frame(frame(1, [], 1.0))
        self.assertIsNone(output["source_capture_mono"])
        self.assertEqual(output["source_timestamp_kind"], "unavailable")
        source = frame(2, [], 1.1)
        source.update(source_capture_mono=1.05, source_timestamp_kind="capture_monotonic",
                      source_time_uncertainty_ms=3.0)
        output = tracker.process_frame(source)
        self.assertEqual(output["source_capture_mono"], 1.05)
        self.assertEqual(output["source_time_uncertainty_ms"], 3)

    def test_source_restart_or_input_gap_replaces_epoch_and_requires_confirmation(self):
        for sequence, now, expected in [(1, 1.2, "source_sequence_restart"), (12, 3.0, "input_gap")]:
            tracker = PersonTrackingProcessor(self.config(), ResultBus())
            tracker.start()
            tracker.process_frame(frame(10, [(0.1, 0.1, 0.4, 0.8)], 1.0))
            before = tracker.process_frame(frame(11, [(0.1, 0.1, 0.4, 0.8)], 1.1))
            self.assertEqual(before["tracks"][0]["track_state"], "confirmed")
            after = tracker.process_frame(frame(sequence, [(0.1, 0.1, 0.4, 0.8)], now))
            self.assertNotEqual(before["tracking_epoch"], after["tracking_epoch"])
            self.assertEqual(after["tracks"][0]["track_state"], "tentative")
            self.assertEqual(after["events"][0]["reason"], expected)

    def test_repeated_frame_or_nonincreasing_time_cannot_refresh_presence(self):
        tracker = PersonTrackingProcessor(self.config(min_confirmed_hits=1), ResultBus())
        tracker.start()
        before = tracker.process_frame(frame(10, [(0.1, 0.1, 0.4, 0.8)], 1.0))
        self.assertIsNone(tracker.process_frame(frame(10, [(0.6, 0.1, 0.9, 0.8)], 1.1)))
        self.assertIsNone(tracker.process_frame(frame(11, [(0.6, 0.1, 0.9, 0.8)], .9)))
        self.assertIsNone(tracker.process_frame(frame(11, [], float("nan"))))
        self.assertEqual(tracker.last_input_monotonic, 1.0)
        self.assertEqual(tracker.last_source_frame_sequence, 10)
        self.assertEqual(tracker.tracking_epoch, before["tracking_epoch"])
        self.assertEqual(tracker.input_frames, 1)


if __name__ == "__main__":
    unittest.main()
