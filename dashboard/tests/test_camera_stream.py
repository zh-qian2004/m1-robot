import asyncio
import sys
import time
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from camera_stream import CameraStream  # noqa: E402
from ros_collector import ROSCollector  # noqa: E402


class CameraStreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_sends_newest_frame_and_releases_viewer_on_disconnect(self):
        camera = ROSCollector(None)
        disconnected = asyncio.Event()
        parts = []
        response_headers = []

        async def receive():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_headers.extend(message["headers"])
            if message["type"] == "http.response.body":
                parts.append(message["body"])

        task = asyncio.create_task(CameraStream(camera)({}, receive, send))
        await asyncio.sleep(0.02)
        self.assertEqual(camera.camera_viewers, 1)
        with camera.frame_lock:
            camera.latest_jpeg = b"newest"
            camera.latest_jpeg_mono = time.monotonic()
            camera.latest_jpeg_sequence = 3
        await asyncio.sleep(0.08)
        disconnected.set()
        await asyncio.wait_for(task, 1)
        self.assertEqual(len(parts), 1)
        self.assertFalse(any(key == b"content-length" for key, _ in response_headers))
        self.assertTrue(any(key == b"content-type" and b"multipart/x-mixed-replace" in value
                            for key, value in response_headers))
        self.assertIn(b"X-Frame-Sequence: 3", parts[0])
        self.assertTrue(parts[0].endswith(b"newest\r\n"))
        self.assertEqual(camera.camera_viewers, 0)
        self.assertIsNone(camera.get_latest_jpeg()[0])

    async def test_slow_send_times_out_and_releases_viewer(self):
        camera = ROSCollector(None)

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            if message["type"] == "http.response.body":
                await asyncio.Event().wait()

        with camera.frame_lock:
            camera.latest_jpeg = b"jpeg"
            camera.latest_jpeg_mono = time.monotonic()
            camera.latest_jpeg_sequence = 1
        await asyncio.wait_for(CameraStream(camera, send_timeout=0.05)({}, receive, send), 1)
        self.assertEqual(camera.camera_viewers, 0)

    async def test_slow_viewer_skips_intermediate_frames(self):
        camera = ROSCollector(None)
        disconnected = asyncio.Event()
        parts = []

        async def receive():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] != "http.response.body":
                return
            parts.append(message["body"])
            if len(parts) == 1:
                with camera.frame_lock:
                    camera.latest_jpeg = b"fourth"
                    camera.latest_jpeg_mono = time.monotonic()
                    camera.latest_jpeg_sequence = 4
            else:
                disconnected.set()

        with camera.frame_lock:
            camera.latest_jpeg = b"first"
            camera.latest_jpeg_mono = time.monotonic()
            camera.latest_jpeg_sequence = 1
        await asyncio.wait_for(CameraStream(camera)({}, receive, send), 1)
        self.assertEqual(len(parts), 2)
        self.assertIn(b"X-Frame-Sequence: 1", parts[0])
        self.assertIn(b"X-Frame-Sequence: 4", parts[1])

    def test_camera_subscription_demand_clears_only_after_last_viewer(self):
        camera = ROSCollector(None)
        camera.add_camera_viewer()
        camera.add_camera_viewer()
        with camera.frame_lock:
            camera.latest_jpeg = b"frame"
            camera.latest_jpeg_mono = time.monotonic()
        camera.remove_camera_viewer()
        self.assertEqual(camera.get_latest_jpeg()[0], b"frame")
        camera.remove_camera_viewer()
        self.assertIsNone(camera.get_latest_jpeg()[0])
