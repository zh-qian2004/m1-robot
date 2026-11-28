"""State routes keep the live and historical payloads separate."""

import sys
import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

try:
    import fcntl  # noqa: F401
    import httpx  # noqa: F401
    import uvicorn  # noqa: F401
    from fastapi.testclient import TestClient

    import main

    AVAILABLE = True
except ImportError as error:  # pragma: no cover - development host
    AVAILABLE = False
    SKIP_REASON = str(error)


class StateRoutesTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def test_current_state_excludes_history(self):
        with patch.object(main, "_state_payload", return_value={"battery": {"power": 80}}) as payload:
            response = self.client.get("/api/state/current")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"battery": {"power": 80}})
        payload.assert_called_once_with(include_history=False)

    def test_legacy_state_keeps_history(self):
        expected = {"history": {"battery": []}}
        with patch.object(main, "_state_payload", return_value=expected) as payload:
            response = self.client.get("/api/state")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), expected)
        payload.assert_called_once_with(include_history=True)

    def test_live_state_clients_read_the_shared_encoded_snapshot(self):
        old_version = main.STATE_BROADCAST_VERSION
        old_payload = main.STATE_BROADCAST_JSON
        try:
            main.STATE_BROADCAST_VERSION = 17
            main.STATE_BROADCAST_JSON = '{"battery":{"power":80}}'
            version, payload = asyncio.run(main._next_live_state(16))
        finally:
            main.STATE_BROADCAST_VERSION = old_version
            main.STATE_BROADCAST_JSON = old_payload

        self.assertEqual(version, 17)
        self.assertEqual(payload, '{"battery":{"power":80}}')

    def test_websocket_counts_only_connected_state_consumers(self):
        class Socket:
            accepted = False
            async def accept(self):
                self.accepted = True
            async def send_text(self, _payload):
                raise RuntimeError("closed")

        socket = Socket()
        old_count = main.STATE_CLIENT_COUNT
        old_version = main.STATE_BROADCAST_VERSION
        try:
            main.STATE_CLIENT_COUNT = 0
            main.STATE_BROADCAST_VERSION = 41
            with patch.object(main, "_next_live_state", new=AsyncMock(return_value=(42, "{}"))) as next_state:
                asyncio.run(main.websocket_state(socket))
            self.assertTrue(socket.accepted)
            next_state.assert_awaited_once_with(41)
            self.assertEqual(main.STATE_CLIENT_COUNT, 0)
        finally:
            main.STATE_CLIENT_COUNT = old_count
            main.STATE_BROADCAST_VERSION = old_version


if not AVAILABLE:
    StateRoutesTest = unittest.skip(SKIP_REASON)(StateRoutesTest)


if __name__ == "__main__":
    unittest.main()
