import logging
import math
import os
import re
import threading
import time
from collections import deque
import copy


LOG = logging.getLogger("vision_service.ros")
CAMERA_SEQUENCE_PATTERN = re.compile(r"(?:^|\s)seq=(\d+)(?=\s|$)")
IMG_SUB_SEQUENCE_PATTERN = re.compile(
    r"\[ImgSub\] NV12\(shm\) #(\d+) notify_seq=(\d+).*status=Exact"
)


class VisionRosRuntime:
    def __init__(self, ros_config, processor_config, on_result):
        self.ros_config = dict(ros_config)
        self.processor_config = dict(processor_config)
        self.on_result = on_result
        self.available = False
        self.last_error = None
        self.node = None
        self.executor = None
        self.publisher = None
        self.subscription = None
        self.camera_subscription = None
        # The deployed service also owns the emoji topic. Keep this surface
        # intact while extending the runtime with camera Header binding.
        self.expression_observer = lambda _index: None
        self.expression_publisher = None
        self.expression_subscription = None
        self.thread = None
        self.rclpy = None
        self.context = None
        history_size = self.ros_config.get("camera_header_history_size", 300)
        if not isinstance(history_size, int) or isinstance(history_size, bool):
            history_size = 300
        self.camera_headers = deque(maxlen=max(100, min(1200, history_size)))
        self.camera_lock = threading.RLock()
        self.camera_headers_received = 0
        self.camera_sequence_matches = 0
        self.camera_sequence_misses = 0
        self.sequence_mapping_anchors = {}
        self.sequence_mapping_last_refresh_mono = 0.0
        self.sequence_mapping_log_signature = None
        self.sequence_mapping_last_error = None
        self.last_successful_capture_binding = None
        self.capture_latency_samples = deque(maxlen=100)
        self.capture_latency_sample_keys = set()

    def start(self):
        try:
            import rclpy
            from rclpy.context import Context
            from rclpy.executors import MultiThreadedExecutor
            from rclpy.node import Node
            from rclpy.qos import qos_profile_sensor_data
            from sensor_msgs.msg import Image
            from std_msgs.msg import Int32, String

            self.rclpy = rclpy
            self.context = Context()
            rclpy.init(args=None, context=self.context,
                       domain_id=int(self.ros_config.get("domain_id", 0)))
            self.node = Node(self.ros_config.get("node_name", "vision_service"),
                             context=self.context)
            self.publisher = self.node.create_publisher(
                Int32, self.processor_config["enable_topic"], 10
            )

            def callback(message):
                now_wall = time.time()
                now_mono = time.monotonic()
                self.on_result(message.data, now_wall, now_mono)

            self.subscription = self.node.create_subscription(
                # Perception is latest-state data.  A reliable queue can replay
                # stale detector results after this service reconnects and can
                # then remain permanently behind a same-rate publisher.
                String, self.processor_config["result_topic"], callback,
                qos_profile_sensor_data,
            )
            self.expression_publisher = self.node.create_publisher(Int32, "/emoji/index", 10)
            self.expression_subscription = self.node.create_subscription(
                Int32, "/emoji/index", lambda msg: self.expression_observer(msg.data), 10)

            def camera_header_callback(message):
                # Do not inspect or copy message.data. Only retain the bounded
                # source identity and ROS capture Header needed for an exact
                # frame_seq match.
                now_mono = time.monotonic()
                ros_now = self.node.get_clock().now().nanoseconds / 1e9
                stamp = message.header.stamp.sec + message.header.stamp.nanosec / 1e9
                match = CAMERA_SEQUENCE_PATTERN.search(str(message.header.frame_id))
                if (not match or not math.isfinite(stamp) or stamp <= 0
                        or not math.isfinite(ros_now) or not 0 <= ros_now-stamp <= 30):
                    return
                item = {
                    "source_frame_sequence": int(match.group(1)),
                    "source_capture_mono": now_mono-(ros_now-stamp),
                    "camera_header_received_mono": now_mono,
                    "camera_header_receive_latency_ms": (ros_now-stamp)*1000,
                    "header_stamp_seconds": stamp,
                    "camera_frame_id": str(message.header.frame_id),
                    "camera_topic": self.ros_config.get("camera_source_topic", "/camera/image_nv12"),
                    "camera_encoding": str(message.encoding),
                    "camera_width": int(message.width),
                    "camera_height": int(message.height),
                }
                with self.camera_lock:
                    self.camera_headers.append(item)
                    self.camera_headers_received += 1

            self.camera_subscription = self.node.create_subscription(
                Image,
                self.ros_config.get("camera_source_topic", "/camera/image_nv12"),
                camera_header_callback,
                qos_profile_sensor_data,
            )
            threads = max(1, int(self.ros_config.get("executor_threads", 2)))
            self.executor = MultiThreadedExecutor(num_threads=threads, context=self.context)
            self.executor.add_node(self.node)
            self.thread = threading.Thread(
                target=self.executor.spin, name="vision-ros", daemon=True
            )
            self.thread.start()
            self.available = True
            self.last_error = None
            LOG.info("ROS runtime started: result=%s enable=%s",
                     self.processor_config["result_topic"],
                     self.processor_config["enable_topic"])
        except Exception as error:
            self.last_error = str(error)
            LOG.exception("ROS runtime failed to start")
            self.stop()
            raise

    def publish_expression(self, index):
        if not self.available or self.expression_publisher is None:
            raise RuntimeError("Vision ROS unavailable")
        from std_msgs.msg import Int32

        message = Int32()
        message.data = int(index)
        self.expression_publisher.publish(message)

    def set_detection_enabled(self, enabled):
        if not self.available or self.publisher is None:
            raise RuntimeError("ROS runtime is unavailable")
        from std_msgs.msg import Int32

        message = Int32()
        message.data = 1 if enabled else 0
        repeats = max(1, int(self.processor_config.get("enable_publish_repeats", 3)))
        interval = max(0.0, float(
            self.processor_config.get("enable_publish_interval_seconds", 0.1)
        ))
        for index in range(repeats):
            self.publisher.publish(message)
            if index + 1 < repeats and interval:
                time.sleep(interval)
        LOG.info("vendor multitask detection flag=%d repeats=%d", message.data, repeats)

    def capture_binding(self, source_frame_sequence):
        """Return a camera Header only when the vendor log proves the mapping.

        The multitask JSON ``frame_seq`` is ImgSubscription's private callback
        counter, not the camera Header ``seq``.  They can differ by a stable
        offset and may coincidentally have the same value after boot.  The
        vendor ImgSub log periodically records the authoritative pair.  Never
        join the two sequence domains by numeric equality alone.
        """
        if (not isinstance(source_frame_sequence, int) or isinstance(source_frame_sequence, bool)
                or source_frame_sequence < 0):
            return None
        self._refresh_sequence_mapping_anchors()
        anchor_interval = max(1, int(self.ros_config.get("img_subscription_anchor_interval", 100)))
        wait_seconds = max(0.0, min(0.5, float(
            self.ros_config.get("img_subscription_anchor_wait_seconds", 0.25)
        )))
        if (source_frame_sequence % anchor_interval == 0
                and source_frame_sequence not in self.sequence_mapping_anchors
                and wait_seconds):
            # Vendor logging is asynchronous.  At the sparse anchor frames,
            # allow its authoritative pair a short time to reach disk.  This
            # blocks one detector callback per ~10 seconds, and best-effort QoS
            # prevents stale results accumulating behind it.
            deadline = time.monotonic()+wait_seconds
            while (source_frame_sequence not in self.sequence_mapping_anchors
                   and time.monotonic() < deadline):
                time.sleep(0.01)
                self._refresh_sequence_mapping_anchors()
        with self.camera_lock:
            camera_sequence = self.sequence_mapping_anchors.get(source_frame_sequence)
            if camera_sequence is None:
                self.camera_sequence_misses += 1
                return None
            matches = [item for item in self.camera_headers
                       if item["source_frame_sequence"] == camera_sequence]
            if not matches:
                self.camera_sequence_misses += 1
                return None
            identity = {(item["camera_frame_id"], item["source_capture_mono"], item["header_stamp_seconds"])
                        for item in matches}
            if len(identity) != 1:
                self.camera_sequence_misses += 1
                return None
            self.camera_sequence_matches += 1
            item = copy.deepcopy(matches[-1])
        item.update({
            "verified_exact_sequence_match": True,
            "vendor_internal_frame_sequence": source_frame_sequence,
            "source_timestamp_kind": "vendor_img_sub_log_anchor_camera_header_ros_clock",
            "source_time_uncertainty_ms": None,
            "camera_sequence_mapping": {
                "kind": "vendor_img_sub_log_exact_anchor",
                "vendor_internal_frame_sequence": source_frame_sequence,
                "camera_notify_sequence": camera_sequence,
            },
            "geometry_mapping_inferred": False,
            "image_data_accessed": False,
        })
        return item

    def _refresh_sequence_mapping_anchors(self, now_mono=None):
        now_mono = time.monotonic() if now_mono is None else now_mono
        self.sequence_mapping_last_refresh_mono = now_mono
        path = self.ros_config.get(
            "img_subscription_log_path", "/userdata/log/vision/img_sub.log"
        )
        try:
            stat = os.stat(path)
            size = stat.st_size
            signature = (size, stat.st_mtime_ns)
            if signature == self.sequence_mapping_log_signature:
                return
            with open(path, "rb") as stream:
                stream.seek(max(0, size-128*1024))
                if stream.tell():
                    stream.readline()
                text = stream.read().decode("utf-8", errors="replace")
            pairs = [(int(match.group(1)), int(match.group(2)))
                     for match in IMG_SUB_SEQUENCE_PATTERN.finditer(text)]
            latest_epoch = {}
            previous_internal = None
            for internal_sequence, camera_sequence in pairs:
                if previous_internal is not None and internal_sequence <= previous_internal:
                    latest_epoch = {}
                latest_epoch[internal_sequence] = camera_sequence
                previous_internal = internal_sequence
            with self.camera_lock:
                self.sequence_mapping_anchors = latest_epoch
            self.sequence_mapping_log_signature = signature
            self.sequence_mapping_last_error = None
        except (OSError, ValueError) as error:
            self.sequence_mapping_last_error = str(error)

    def note_capture_binding(self, binding):
        if not isinstance(binding, dict):
            return
        with self.camera_lock:
            self.last_successful_capture_binding = copy.deepcopy(binding)
            mapping = binding.get("camera_sequence_mapping") or {}
            key = (mapping.get("vendor_internal_frame_sequence"),
                   mapping.get("camera_notify_sequence"))
            if (all(isinstance(value, int) and not isinstance(value, bool) for value in key)
                    and key not in self.capture_latency_sample_keys):
                if len(self.capture_latency_samples) == self.capture_latency_samples.maxlen:
                    oldest = self.capture_latency_samples[0]
                    self.capture_latency_sample_keys.discard(tuple(oldest["key"]))
                sample = {
                    "key": list(key),
                    "detector_result_after_camera_header_ms": binding.get(
                        "detector_result_after_camera_header_ms"
                    ),
                    "capture_to_detector_result_ms": binding.get(
                        "capture_to_detector_result_ms"
                    ),
                    "recorded_mono": time.monotonic(),
                }
                self.capture_latency_samples.append(sample)
                self.capture_latency_sample_keys.add(key)

    @staticmethod
    def _latency_distribution(samples, key):
        values = sorted(sample.get(key) for sample in samples
                        if isinstance(sample.get(key), (int, float))
                        and not isinstance(sample.get(key), bool)
                        and math.isfinite(sample.get(key)) and sample.get(key) >= 0)
        if not values:
            return None
        middle = len(values)//2
        median = (values[middle] if len(values) % 2
                  else (values[middle-1]+values[middle])/2)
        return {
            "sample_count": len(values),
            "min_ms": values[0],
            "median_ms": median,
            "max_ms": values[-1],
        }

    def status(self):
        publishers = None
        subscribers = None
        if self.node is not None:
            try:
                publishers = self.node.count_publishers(self.processor_config["result_topic"])
                subscribers = self.node.count_subscribers(self.processor_config["enable_topic"])
            except Exception:
                pass
        with self.camera_lock:
            header_latencies = [item.get("camera_header_receive_latency_ms")
                                for item in self.camera_headers]
            header_latencies = sorted(value for value in header_latencies
                                      if isinstance(value, (int, float))
                                      and not isinstance(value, bool) and math.isfinite(value))
            latest_header = copy.deepcopy(self.camera_headers[-1]) if self.camera_headers else None
            capture_latency_samples = copy.deepcopy(list(self.capture_latency_samples))
            mapping_anchors = sorted(self.sequence_mapping_anchors.items())
        header_latency = None
        if header_latencies:
            middle = len(header_latencies)//2
            median = (header_latencies[middle] if len(header_latencies) % 2
                      else (header_latencies[middle-1]+header_latencies[middle])/2)
            header_latency = {
                "sample_count": len(header_latencies),
                "latest_ms": latest_header.get("camera_header_receive_latency_ms"),
                "min_ms": header_latencies[0],
                "median_ms": median,
                "max_ms": header_latencies[-1],
            }
        offsets = [camera-internal for internal, camera in mapping_anchors]
        gap_pairs = [
            {
                "internal_gap": mapping_anchors[index][0]-mapping_anchors[index-1][0],
                "camera_gap": mapping_anchors[index][1]-mapping_anchors[index-1][1],
            }
            for index in range(1, len(mapping_anchors))
        ]
        unique_offsets = sorted(set(offsets))
        constant_offset_candidate = (
            len(mapping_anchors) >= 3 and len(unique_offsets) == 1
            and all(item["internal_gap"] > 0
                    and item["internal_gap"] == item["camera_gap"] for item in gap_pairs)
        )
        mapping_diagnostics = {
            "anchor_count": len(mapping_anchors),
            "offset_candidates": unique_offsets,
            "constant_offset_candidate": constant_offset_candidate,
            "candidate_offset": unique_offsets[0] if constant_offset_candidate else None,
            "all_adjacent_gaps_match": bool(gap_pairs) and all(
                item["internal_gap"] > 0 and item["internal_gap"] == item["camera_gap"]
                for item in gap_pairs
            ),
            "recent_anchors": [
                {"vendor_internal_frame_sequence": internal,
                 "camera_notify_sequence": camera,
                 "offset": camera-internal}
                for internal, camera in mapping_anchors[-20:]
            ],
            "extrapolation_authorized": False,
            "note": "Anchor consistency is diagnostic evidence only; non-anchor capture binding remains disabled.",
        }
        return {
            "available": self.available,
            "node": self.ros_config.get("node_name", "vision_service"),
            "result_topic": self.processor_config.get("result_topic"),
            "enable_topic": self.processor_config.get("enable_topic"),
            "result_publishers": publishers,
            "enable_subscribers": subscribers,
            "camera_source_topic": self.ros_config.get("camera_source_topic", "/camera/image_nv12"),
            "camera_headers_received": self.camera_headers_received,
            "camera_header_history_size": len(self.camera_headers),
            "camera_sequence_matches": self.camera_sequence_matches,
            "camera_sequence_misses": self.camera_sequence_misses,
            "camera_sequence_mapping_anchor_count": len(self.sequence_mapping_anchors),
            "latest_camera_sequence_mapping_anchor": (
                {"vendor_internal_frame_sequence": max(self.sequence_mapping_anchors),
                 "camera_notify_sequence": self.sequence_mapping_anchors[
                     max(self.sequence_mapping_anchors)
                 ]}
                if self.sequence_mapping_anchors else None
            ),
            "camera_sequence_mapping_diagnostics": mapping_diagnostics,
            "camera_sequence_mapping_last_error": self.sequence_mapping_last_error,
            "last_successful_capture_binding": copy.deepcopy(
                self.last_successful_capture_binding
            ),
            "capture_to_detector_result_latency": self._latency_distribution(
                capture_latency_samples, "capture_to_detector_result_ms"
            ),
            "camera_header_to_detector_result_latency": self._latency_distribution(
                capture_latency_samples, "detector_result_after_camera_header_ms"
            ),
            "camera_header_receive_latency": header_latency,
            "latest_camera_header_sequence": (
                latest_header.get("source_frame_sequence") if latest_header else None
            ),
            "last_error": self.last_error,
        }

    def stop(self):
        self.available = False
        try:
            if self.executor is not None:
                self.executor.shutdown(timeout_sec=2.0)
        except Exception:
            LOG.exception("executor shutdown failed")
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=2.0)
        try:
            if self.node is not None:
                self.node.destroy_node()
        except Exception:
            LOG.exception("node shutdown failed")
        try:
            if self.rclpy is not None and self.context is not None and self.context.ok():
                self.rclpy.shutdown(context=self.context)
        except Exception:
            LOG.exception("rclpy shutdown failed")
        self.node = None
        self.context = None
        self.executor = None
        self.publisher = None
        self.subscription = None
        self.camera_subscription = None
        self.expression_publisher = None
        self.expression_subscription = None
        with self.camera_lock:
            self.camera_headers.clear()
        self.thread = None
