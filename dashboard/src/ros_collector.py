import json
import logging
import math
import threading
import time


LOG = logging.getLogger("dashboard.ros")


def _finite_float(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _normalize_azimuth(value):
    angle = _finite_float(value)
    if angle is None:
        return None
    normalized = (angle + 180.0) % 360.0 - 180.0
    return round(180.0 if normalized == -180.0 and angle > 0 else normalized, 3)


def parse_keyword_localization(values):
    """Decode media_audio's Int32MultiArray event/angle payload.

    The vendor binary logs the payload as ``event=%d, angle=%d``.  Preserve the
    complete array because the sign convention still needs physical calibration.
    """
    raw = []
    for value in values or []:
        try:
            raw.append(int(value))
        except (TypeError, ValueError):
            return {
                "valid": False,
                "source": "vendor_kw_detect",
                "reason": "invalid_payload",
                "raw": list(values or []),
            }
    event_code = raw[0] if raw else None
    azimuth = _normalize_azimuth(raw[1]) if len(raw) >= 2 else None
    return {
        "valid": azimuth is not None,
        "source": "vendor_kw_detect",
        "event_code": event_code,
        "azimuth_deg": azimuth,
        "distance_m": None,
        "confidence": None,
        "frame": "base_link",
        "angle_convention": "vendor_unverified",
        "schema": "event_angle",
        "raw": raw,
        **({} if azimuth is not None else {"reason": "missing_angle"}),
    }


def parse_polar_localization(payload):
    """Decode vision's person target; this is not microphone sound localization."""
    try:
        value = json.loads(payload) if isinstance(payload, str) else dict(payload)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {
            "valid": False,
            "source": "vendor_visual_person",
            "kind": "visual_person",
            "reason": "invalid_json",
            "raw": payload,
        }
    if not isinstance(value, dict):
        return {
            "valid": False,
            "source": "vendor_visual_person",
            "kind": "visual_person",
            "reason": "invalid_payload",
            "raw": value,
        }
    azimuth = _normalize_azimuth(value.get("angle"))
    distance = _finite_float(value.get("distance"))
    if distance is not None and distance <= 0:
        distance = None
    explicitly_valid = value.get("valid")
    lost = distance is None or value.get("head_buffer") == -1
    valid = azimuth is not None and not lost and explicitly_valid is not False
    return {
        "valid": valid,
        "source": "vendor_visual_person",
        "kind": "visual_person",
        "event_code": None,
        "azimuth_deg": azimuth,
        "distance_m": round(distance, 3) if distance is not None else None,
        "confidence": None,
        "frame": "base_link",
        "angle_convention": "vendor_unverified",
        "has_face": bool(value.get("has_face", False)),
        "face_confidence": _finite_float(value.get("face_confidence")),
        "head_pose_valid": bool(value.get("head_pose_valid", False)),
        "raw": value,
        **({} if valid else {"reason": "target_lost" if lost else "missing_angle"}),
    }


def _euler_from_quaternion(q):
    sinr_cosp = 2.0 * (q.w * q.x + q.y * q.z)
    cosr_cosp = 1.0 - 2.0 * (q.x * q.x + q.y * q.y)
    roll = math.atan2(sinr_cosp, cosr_cosp)
    sinp = 2.0 * (q.w * q.y - q.z * q.x)
    pitch = math.copysign(math.pi / 2.0, sinp) if abs(sinp) >= 1.0 else math.asin(sinp)
    siny_cosp = 2.0 * (q.w * q.z + q.x * q.y)
    cosy_cosp = 1.0 - 2.0 * (q.y * q.y + q.z * q.z)
    yaw = math.atan2(siny_cosp, cosy_cosp)
    return tuple(math.degrees(value) for value in (roll, pitch, yaw))


class ROSCollector:
    def __init__(self, store):
        self.store = store
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name="ros2-readonly", daemon=True)
        self.last_joint_write = 0.0
        self.last_imu_write = 0.0
        self.node = None
        self.business_lock = threading.Lock()
        self.business_publisher = None
        self.business_message_type = None
        self.expression_publisher = None
        self.expression_message_type = None
        self.head_publisher = None
        self.head_message_type = None
        self.expression_observer = lambda _index: None
        self.graph_request = threading.Event()
        self.graph_complete = threading.Event()
        self.graph_refresh_lock = threading.Lock()
        self.graph_error = None
        self.ready_event = threading.Event()
        self.frame_lock = threading.Lock()
        self.camera_demand = threading.Event()
        self.camera_thread = None
        self.latest_jpeg = None
        self.latest_jpeg_mono = None
        self.latest_jpeg_sequence = 0
        self.camera_viewers = 0

    def get_latest_jpeg(self):
        with self.frame_lock:
            return self.latest_jpeg, self.latest_jpeg_mono

    def get_latest_frame(self):
        with self.frame_lock:
            return self.latest_jpeg, self.latest_jpeg_mono, self.latest_jpeg_sequence

    def add_camera_viewer(self):
        with self.frame_lock:
            self.camera_viewers += 1
            sequence = self.latest_jpeg_sequence
        self.camera_demand.set()
        return sequence

    def remove_camera_viewer(self):
        with self.frame_lock:
            self.camera_viewers = max(0, self.camera_viewers - 1)
            if not self.camera_viewers:
                self.latest_jpeg = None
                self.latest_jpeg_mono = None
        self.camera_demand.set()

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.camera_demand.set()
        self.graph_error = "ROS collector stopped"
        self.ready_event.set()
        self.graph_complete.set()
        self.thread.join(timeout=5)

    def _on_camera_frame(self, message):
        now = time.monotonic()
        with self.frame_lock:
            if not self.camera_viewers:
                return
            self.latest_jpeg = bytes(message.data)
            self.latest_jpeg_mono = now
            self.latest_jpeg_sequence += 1

    def _run_camera(self):
        """Keep large JPEG callbacks off the control and sensor ROS executor."""
        node = None
        executor = None
        try:
            import rclpy
            from rclpy.executors import SingleThreadedExecutor
            from rclpy.node import Node
            from rclpy.qos import QoSProfile, ReliabilityPolicy
            from sensor_msgs.msg import CompressedImage

            node = Node("zeroth_dashboard_camera")
            executor = SingleThreadedExecutor()
            executor.add_node(node)
            qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
            subscription = None
            while not self.stop_event.is_set() and rclpy.ok():
                with self.frame_lock:
                    wants_camera = self.camera_viewers > 0
                if wants_camera and subscription is None:
                    subscription = node.create_subscription(
                        CompressedImage, "/camera/image_jpeg", self._on_camera_frame, qos)
                elif not wants_camera and subscription is not None:
                    node.destroy_subscription(subscription)
                    subscription = None
                if subscription is None:
                    self.camera_demand.wait(timeout=0.2)
                    self.camera_demand.clear()
                else:
                    executor.spin_once(timeout_sec=0.1)
        except Exception:
            LOG.exception("ROS camera preview collector stopped")
        finally:
            if executor is not None:
                executor.shutdown()
            if node is not None:
                node.destroy_node()

    def refresh_graph(self, timeout=3.0):
        """Request one full graph scan on the collector's ROS executor thread."""
        with self.graph_refresh_lock:
            deadline = time.monotonic() + timeout
            if not self.ready_event.wait(timeout) or self.stop_event.is_set():
                raise RuntimeError("ROS collector is not ready")
            self.graph_error = None
            self.graph_complete.clear()
            self.graph_request.set()
            remaining = max(0.0, deadline - time.monotonic())
            if not self.graph_complete.wait(remaining):
                self.graph_request.clear()
                raise TimeoutError("ROS graph refresh timed out")
            if self.graph_error is not None:
                raise RuntimeError(f"ROS graph refresh failed: {self.graph_error}")
            return self.store.metadata()["ros"]

    def _collect_graph(self, node):
        nodes = sorted(
            (namespace.rstrip("/") + "/" + name).replace("//", "/")
            for name, namespace in node.get_node_names_and_namespaces()
        )
        topics = {name: types for name, types in node.get_topic_names_and_types()}
        presence_topics = {
            item["presence_topic"] for item in self.store.config["sensors"].values()
        }
        presence_topics.update(
            item["name"] for item in self.store.config["topics"].values()
        )
        publisher_counts = {
            topic: node.count_publishers(topic) for topic in presence_topics
        }
        self.store.update_graph(nodes, topics, publisher_counts)

    def publish_business_request(self, payload):
        """Publish a high-level vendor instruction through the business layer."""
        with self.business_lock:
            publisher = self.business_publisher
            message_type = self.business_message_type
        if publisher is None or message_type is None:
            raise RuntimeError("ROS business publisher is not ready")
        message = message_type()
        message.data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        publisher.publish(message)
        return message.data

    def publish_expression(self, index):
        with self.business_lock:
            publisher = self.expression_publisher
            message_type = self.expression_message_type
            if publisher is None or message_type is None:
                raise RuntimeError("ROS expression publisher is not ready")
            if publisher.get_subscription_count() == 0:
                raise RuntimeError("LCD expression subscriber is unavailable")
            message = message_type()
            message.data = int(index)
            publisher.publish(message)

    def head_command_ready(self):
        with self.business_lock:
            publisher = self.head_publisher
            return publisher is not None and publisher.get_subscription_count() > 0

    def publish_head_command(self, data):
        """Publish through the collector node instead of creating another DDS participant."""
        with self.business_lock:
            publisher = self.head_publisher
            message_type = self.head_message_type
            if publisher is None or message_type is None:
                raise RuntimeError("ROS head publisher is not ready")
            if publisher.get_subscription_count() == 0:
                raise RuntimeError("Vendor head converter has no subscriber")
            message = message_type()
            message.data = list(data)
            publisher.publish(message)

    def run(self):
        rclpy = None
        try:
            import rclpy
            from rclpy.executors import SingleThreadedExecutor
            from rclpy.node import Node
            from rclpy.qos import QoSProfile, ReliabilityPolicy
            from rclpy.signals import SignalHandlerOptions
            from hardware.msg import Bat, HeadPosition, KinematicState, VehicleFeedback
            from plan.msg import BipedMotionCmd
            from sensor_msgs.msg import CameraInfo, CompressedImage, Imu, LaserScan
            from std_msgs.msg import Int16MultiArray, Int32, Int32MultiArray, String, UInt8, UInt8MultiArray, UInt32

            rclpy.init(args=None, signal_handler_options=SignalHandlerOptions.NO)
            self.node = Node("zeroth_dashboard")
            node = self.node
            executor = SingleThreadedExecutor()
            executor.add_node(node)
            best_effort = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
            reliable = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE)
            with self.business_lock:
                self.business_message_type = String
                self.business_publisher = node.create_publisher(
                    String, "/BusinessAppReq_topic", reliable)
                self.expression_message_type = Int32
                self.expression_publisher = node.create_publisher(Int32, "/emoji/index", reliable)
                self.head_message_type = Int16MultiArray
                self.head_publisher = node.create_publisher(
                    Int16MultiArray, "/ControlHeadMotion_topic", reliable)

            def subscribe(message_type, topic, callback, qos=best_effort):
                return node.create_subscription(message_type, topic, callback, qos)

            def on_joints(message):
                self.store.note_topic("joints")
                now = time.monotonic()
                if now - self.last_joint_write >= 0.1:
                    self.last_joint_write = now
                    self.store.update_joints(message.joint_angles.data, message.joint_velocities.data, note=False)

            def on_imu(message):
                self.store.note_topic("imu")
                now = time.monotonic()
                if now - self.last_imu_write < 0.1:
                    return
                self.last_imu_write = now
                roll, pitch, yaw = _euler_from_quaternion(message.orientation)
                vector = lambda value: {"x": float(value.x), "y": float(value.y), "z": float(value.z)}
                self.store.update_imu(
                    roll, pitch, yaw, vector(message.angular_velocity),
                    vector(message.linear_acceleration), message.header.frame_id, note=False,
                )

            def on_battery(message):
                self.store.update_battery({
                    "power": int(message.power),
                    "voltage": float(message.bat_vol) / 1000.0,
                    "current_ma": int(message.bat_cur),
                    "temperature_raw": int(message.bat_temp),
                    "plate_voltage": float(message.plate_vol) / 1000.0,
                    "on_charger_raw": int(message.on_charger),
                    "is_charging": bool(message.is_charging),
                    "charge_full": bool(message.charge_full),
                    "charge_error": bool(message.charge_error),
                })

            def on_motion_feedback(message):
                def pick(*names):
                    for name in names:
                        value = getattr(message, name, None)
                        if value is not None:
                            try:
                                return int(value)
                            except (TypeError, ValueError):
                                return None
                    return None

                self.store.update_motion_feedback({
                    "control_mode": pick("control_mode", "ctrl_mode"),
                    "gait_type": pick("gait_type"),
                    "linear_velocity_x": pick("linear_velocity_x", "vx"),
                    "angular_rate_z": pick("angular_rate_z", "angular_velocity_z"),
                    "one_time_turn_angle": pick("one_time_turn_angle"),
                    "leg_height_setting": pick("leg_height_setting_val", "leg_height_setting"),
                })

            def lidar_summary(message):
                ranges = message.ranges
                valid = sum(1 for value in ranges if math.isfinite(value) and value > 0)
                self.store.update_sensor("lidar", {
                    "frame_id": message.header.frame_id,
                    "points": len(ranges), "valid_points": valid,
                    "range_min": float(message.range_min), "range_max": float(message.range_max),
                })

            def camera_summary(key):
                def callback(message):
                    self.store.update_sensor(key, {
                        "frame_id": message.header.frame_id,
                        "width": int(message.width), "height": int(message.height),
                        "distortion_model": message.distortion_model,
                    })
                return callback

            def on_audio_keyword(message):
                self.store.note_topic("audio_keyword")
                localization = parse_keyword_localization(message.data)
                self.store.update_audio_source_localization(localization)
                self.store.update_sensor(
                    "audio", {"last_event": list(message.data)}, note=False)

            def on_audio_track_polar(message):
                self.store.note_topic("audio_track_polar")
                self.store.update_audio_visual_target(
                    parse_polar_localization(message.data))

            subscriptions = [
                subscribe(Int32, "/emoji/index",
                          lambda message: self.expression_observer(message.data), reliable),
                subscribe(KinematicState, "/HardwareKinematic_topic", on_joints),
                subscribe(Imu, "/HardwareImuStd_topic", on_imu),
                subscribe(Bat, "/HardwareBat_topic", on_battery),
                subscribe(HeadPosition, "/HardwareHeadPosition_topic",
                          lambda message: self.store.update_head(message.data)),
                subscribe(VehicleFeedback, "/HardwareVehicleFeedback_topic",
                          lambda message: self.store.update_vehicle(message.data)),
                subscribe(BipedMotionCmd, "/ControlBipedMotionFeedback_topic", on_motion_feedback),
                subscribe(UInt32, "/HardwareSelfFall_topic",
                          lambda message: self.store.update_fall(message.data)),
                subscribe(Int16MultiArray, "/HardwareMotorCurrent_topic",
                          lambda message: self.store.update_motor_feedback("motor_current", message.data)),
                subscribe(Int16MultiArray, "/HardwareMotorLoad_topic",
                          lambda message: self.store.update_motor_feedback("motor_load", message.data)),
                subscribe(UInt8MultiArray, "/HardwareMotorTemp_topic",
                          lambda message: self.store.update_motor_feedback("motor_temp", message.data)),
                subscribe(UInt8MultiArray, "/HardwareMotorErr_topic",
                          lambda message: self.store.update_motor_feedback("motor_error", message.data)),
                subscribe(LaserScan, "/HardwareLidar_topic", lidar_summary, reliable),
                subscribe(CameraInfo, "/HardwareItof/camera_info", camera_summary("itof"), reliable),
                subscribe(CameraInfo, "/camera/camera_info", camera_summary("camera"), reliable),
                # /audio/capture_pcm 不再由 Dashboard 订阅：统一由 audio_service Gateway 消费
                subscribe(Int32MultiArray, "/audio/kw_detect", on_audio_keyword, reliable),
                # Best-effort accepts either best-effort or reliable vendor publishers.
                subscribe(String, "/audio_track/polar_target", on_audio_track_polar),
                subscribe(String, "/BusinessAppRpt_topic",
                          lambda message: self.store.update_business_report(message.data), reliable),
                subscribe(UInt8, "/ControlGoChargeDone_topic",
                          lambda message: self.store.update_go_charge_result(message.data)),
            ]
            # Keep the subscription handles alive for the lifetime of the node.
            _ = subscriptions
            self.store.set_ros_status("online")
            self.ready_event.set()
            LOG.info("ROS 2 collector started with %d subscriptions", len(subscriptions))
            self.camera_thread = threading.Thread(
                target=self._run_camera, name="ros2-camera", daemon=True)
            self.camera_thread.start()
            while not self.stop_event.is_set() and rclpy.ok():
                executor.spin_once(timeout_sec=0.2)
                if self.graph_request.is_set():
                    self.graph_request.clear()
                    try:
                        self._collect_graph(node)
                        self.graph_error = None
                    except Exception as error:
                        self.graph_error = str(error)
                        LOG.exception("On-demand ROS graph refresh failed")
                    finally:
                        self.graph_complete.set()
            executor.shutdown()
        except Exception as error:
            LOG.exception("ROS 2 collector stopped")
            self.store.set_ros_status("error", str(error))
        finally:
            self.stop_event.set()
            self.camera_demand.set()
            if self.camera_thread is not None:
                self.camera_thread.join(timeout=2)
            with self.business_lock:
                self.business_publisher = None
                self.business_message_type = None
                self.expression_publisher = None
                self.expression_message_type = None
                self.head_publisher = None
                self.head_message_type = None
            if self.graph_request.is_set():
                self.graph_error = "ROS collector stopped"
                self.graph_request.clear()
            self.ready_event.set()
            self.graph_complete.set()
            if self.node is not None:
                try:
                    self.node.destroy_node()
                except Exception:
                    LOG.exception("Failed to destroy ROS node")
            try:
                if rclpy is not None and rclpy.ok():
                    rclpy.shutdown()
            except Exception:
                LOG.exception("Failed to shut down rclpy")
            if self.store.snapshot()["ros"]["status"] != "error":
                self.store.set_ros_status("offline")
