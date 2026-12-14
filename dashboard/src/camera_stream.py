"""On-demand multipart JPEG preview with bounded sends per viewer."""

import asyncio
import time
from contextlib import suppress

from starlette.responses import Response


class CameraStream(Response):
    media_type = "multipart/x-mixed-replace; boundary=frame"

    def __init__(self, camera, send_timeout=1.0):
        super().__init__(headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self.raw_headers = [(key, value) for key, value in self.raw_headers
                            if key.lower() != b"content-length"]
        self.camera = camera
        self.send_timeout = send_timeout

    async def __call__(self, scope, receive, send):
        async def watch_disconnect():
            while True:
                if (await receive())["type"] == "http.disconnect":
                    return

        self.camera.add_camera_viewer()
        disconnect = asyncio.create_task(watch_disconnect())
        last_sequence = 0
        try:
            await asyncio.wait_for(send({
                "type": "http.response.start", "status": 200,
                "headers": self.raw_headers,
            }), self.send_timeout)
            while not disconnect.done():
                jpeg, received_at, sequence = self.camera.get_latest_frame()
                if jpeg is None or sequence == last_sequence:
                    await asyncio.sleep(0.04)
                    continue
                age = max(0.0, time.monotonic() - received_at)
                part = (b"--frame\r\nContent-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(jpeg)}\r\nX-Frame-Sequence: {sequence}\r\n"
                          f"X-Frame-Age-Seconds: {age:.3f}\r\n\r\n".encode("ascii")
                        + jpeg + b"\r\n")
                await asyncio.wait_for(send({
                    "type": "http.response.body", "body": part, "more_body": True,
                }), self.send_timeout)
                last_sequence = sequence
        except (asyncio.TimeoutError, ConnectionError, OSError):
            # A blocked or disconnected viewer must never hold up the camera source.
            pass
        finally:
            disconnect.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect
            self.camera.remove_camera_viewer()
