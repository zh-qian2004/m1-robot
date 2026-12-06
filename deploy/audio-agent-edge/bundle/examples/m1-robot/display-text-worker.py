"""Persistent ROS display worker for low-latency M1 text frames."""
import json
import os
import select
import signal
import subprocess
import sys
import time
import urllib.request

import rclpy
from rclpy.signals import SignalHandlerOptions
from sensor_msgs.msg import Image as RosImage
from std_msgs.msg import Int32
from std_srvs.srv import Trigger

running = True
displaying = False
display_stopped = False
other_video = False
last_index = None


def stop(*_):
    global running, display_stopped
    running = False
    display_stopped = True


def observed(message):
    global last_index, display_stopped
    last_index = message.data
    if displaying and message.data in {53, 54, 56, 57, 60, 61, 63, 64}:
        display_stopped = True


def video_frame(message):
    global other_video, display_stopped
    if displaying and message.header.frame_id != 'm1_generated_image':
        other_video = True
        display_stopped = True


def current_index():
    try:
        with urllib.request.urlopen('http://127.0.0.1:8092/api/expression', timeout=1) as response:
            data = json.load(response)
        value = data.get('system_expression')
        return int(value if value is not None else data.get('requested_index', 0) or 0)
    except Exception:
        return last_index if last_index is not None else 0


def call(node, client):
    if not client.wait_for_service(timeout_sec=3):
        raise RuntimeError('LCD mode service unavailable')
    future = client.call_async(Trigger.Request())
    rclpy.spin_until_future_complete(node, future, timeout_sec=3)
    if not future.done() or future.result() is None or not future.result().success:
        raise RuntimeError('LCD mode switch failed')


def emit(request_id, event, **fields):
    print('DISPLAY_EVENT ' + json.dumps({
        'id': request_id,
        'event': event,
        **fields,
    }, ensure_ascii=False), flush=True)


def convert(file_path):
    env = dict(os.environ)
    env.pop('LD_LIBRARY_PATH', None)
    env.pop('LD_PRELOAD', None)
    frame = subprocess.run([
        'ffmpeg', '-v', 'error', '-i', file_path,
        '-vf', 'scale=296:240:force_original_aspect_ratio=decrease:force_divisible_by=2,'
               'pad=296:240:(ow-iw)/2:(oh-ih)/2,transpose=cclock',
        '-frames:v', '1', '-pix_fmt', 'nv12', '-f', 'rawvideo', 'pipe:1',
    ], capture_output=True, check=True, env=env, timeout=10).stdout
    if len(frame) != 240 * 296 * 3 // 2:
        raise RuntimeError('Invalid converted NV12 frame size')
    return frame


def show(node, publisher, emoji, enable, disable, command):
    global displaying, display_stopped, other_video
    request_id = str(command.get('id') or '')
    entered = False
    displaying = True
    display_stopped = False
    other_video = False
    try:
        seconds = int(command['seconds'])
        if not 5 <= seconds <= 120:
            raise ValueError('Display duration must be 5–120 seconds')
        frame = convert(str(command['file']))
        deadline = time.monotonic() + 3
        while publisher.get_subscription_count() == 0 and time.monotonic() < deadline:
            rclpy.spin_once(node, timeout_sec=.1)
        if publisher.get_subscription_count() == 0:
            raise RuntimeError('LCD image subscriber unavailable')
        if node.count_publishers('/lcd/video/nv12') > 1:
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and not other_video:
                rclpy.spin_once(node, timeout_sec=.1)
            if other_video:
                raise RuntimeError('LCD is in use by an active video stream')
        with urllib.request.urlopen('http://127.0.0.1:8092/api/expression', timeout=2) as response:
            status = json.load(response)
        if status.get('vendor_override'):
            raise RuntimeError('LCD currently owned by vendor status')
        call(node, disable)
        entered = True
        message = RosImage()
        message.width = 240
        message.height = 296
        message.encoding = 'nv12'
        message.step = 240
        message.data = frame
        message.header.frame_id = 'm1_generated_image'
        until = time.monotonic() + seconds
        submitted = False
        while running and not display_stopped and time.monotonic() < until:
            message.header.stamp = node.get_clock().now().to_msg()
            publisher.publish(message)
            if not submitted:
                emit(request_id, 'submitted')
                submitted = True
            rclpy.spin_once(node, timeout_sec=0)
            time.sleep(.5)
    except Exception as error:
        emit(request_id, 'error', message=str(error))
    finally:
        if entered:
            try:
                index = current_index()
                call(node, enable)
                message = Int32()
                message.data = index
                emoji.publish(message)
                rclpy.spin_once(node, timeout_sec=.1)
                emit(request_id, 'restored')
            except Exception as error:
                emit(request_id, 'error', message=str(error))
        displaying = False
        display_stopped = False


def main():
    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    node = rclpy.create_node('m1_text_display_worker')
    publisher = node.create_publisher(RosImage, '/lcd/video/nv12', 1)
    emoji = node.create_publisher(Int32, '/emoji/index', 10)
    node.create_subscription(Int32, '/emoji/index', observed, 10)
    node.create_subscription(RosImage, '/lcd/video/nv12', video_frame, 1)
    enable = node.create_client(Trigger, '/lcd_enable')
    disable = node.create_client(Trigger, '/lcd_disable')
    print('DISPLAY_WORKER_READY', flush=True)
    try:
        while running:
            rclpy.spin_once(node, timeout_sec=0)
            readable, _, _ = select.select([sys.stdin], [], [], .1)
            if not readable:
                continue
            line = sys.stdin.readline()
            if not line:
                break
            try:
                show(node, publisher, emoji, enable, disable, json.loads(line))
            except Exception as error:
                emit('', 'error', message=str(error))
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
