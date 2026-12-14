import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.outputs import deliver_pathfinder_core


class FakeSapV2Reader:
    def __init__(self, lines):
        self.lines = list(lines)

    async def readline(self):
        if not self.lines:
            return b""
        return self.lines.pop(0)


class FakeSapV2Writer:
    def __init__(self):
        self.writes = []
        self.closed = False

    def write(self, data):
        self.writes.append(data)

    async def drain(self):
        return None

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class PathfinderOutputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.destination = {
            "host": "pathfinder.example.invalid",
            "server_username": "radio-metadata",
            "server_password": "private-password",
            "pathfinder_slot": "NowPlaying",
            "pathfinder_tls": True,
            "port": 9602,
        }
        self.metadata = {"artist": "Test Artist", "title": "Test Track"}


    async def test_output_list_uses_redacted_password_configured_flag(self):
        from app.main import outputs as outputs_endpoint

        listed = [{
            "id": "pathfinder", "output_type": "pathfinder_core",
            "password_configured": True,
        }]
        with patch("app.main.list_outputs", return_value=listed):
            result = await outputs_endpoint()

        output = result["outputs"][0]
        self.assertTrue(output["pathfinder_password_configured"])
        self.assertNotIn("server_password", output)

    async def test_sapv2_login_and_acknowledged_memory_slot_update(self):
        reader = FakeSapV2Reader([
            b"LOGIN successful\r\n",
            b"ACK 1\r\n",
        ])
        writer = FakeSapV2Writer()
        with patch("app.outputs.asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))) as connect:
            result = await deliver_pathfinder_core(self.destination, self.metadata)

        self.assertTrue(result["success"], result["message"])
        self.assertIn("acknowledged", result["message"].lower())
        self.assertTrue(writer.closed)
        self.assertIn(b"LOGIN radio-metadata private-password\r\n", writer.writes[0])
        self.assertIn(b"SET MemorySlots#0.MemorySlot#NowPlaying", writer.writes[1])
        self.assertIn(b"$ACK\r\n", writer.writes[1])
        self.assertEqual(connect.await_args.kwargs["ssl"].check_hostname, True)

    async def test_sapv2_login_rejection_fails_without_sending_set(self):
        reader = FakeSapV2Reader([b"LOGIN failed\r\n"])
        writer = FakeSapV2Writer()
        with patch("app.outputs.asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))):
            result = await deliver_pathfinder_core(self.destination, self.metadata)

        self.assertFalse(result["success"])
        self.assertIn("login was not accepted", result["message"].lower())
        self.assertEqual(len(writer.writes), 1)
        self.assertTrue(writer.closed)

    async def test_sapv2_missing_ack_fails_instead_of_reporting_success(self):
        reader = FakeSapV2Reader([
            b"LOGIN successful\r\n",
            b"NOTICE command received\r\n",
            b"",
        ])
        writer = FakeSapV2Writer()
        with patch("app.outputs.asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))):
            result = await deliver_pathfinder_core(self.destination, self.metadata)

        self.assertFalse(result["success"])
        self.assertIn("did not acknowledge", result["message"].lower())
        self.assertTrue(writer.closed)


if __name__ == "__main__":
    unittest.main()
