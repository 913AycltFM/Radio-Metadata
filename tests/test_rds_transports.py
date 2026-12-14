import asyncio
import sys
import types
import unittest
from unittest.mock import Mock, patch

from app.rds.transports import SerialTransport, TCPTransport, TransportError, UDPTransport


class RdsTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_tcp_sends_payload(self):
        received = bytearray()
        received_event = asyncio.Event()

        async def handle(reader, writer):
            received.extend(await reader.readexactly(len(b"UECP-frame")))
            received_event.set()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            await TCPTransport("127.0.0.1", port).send(b"UECP-frame")
            await asyncio.wait_for(received_event.wait(), 1)
            self.assertEqual(received, b"UECP-frame")
        finally:
            server.close()
            await server.wait_closed()

    async def test_udp_sends_one_datagram(self):
        received = asyncio.get_running_loop().create_future()

        class Receiver(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                if not received.done():
                    received.set_result(data)

        transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            Receiver, local_addr=("127.0.0.1", 0)
        )
        address = transport.get_extra_info("sockname")
        try:
            await UDPTransport("127.0.0.1", address[1]).send(b"RDS-data")
            self.assertEqual(await asyncio.wait_for(received, 1), b"RDS-data")
        finally:
            transport.close()

    async def test_serial_writes_payload(self):
        connection = Mock()
        connection.__enter__ = Mock(return_value=connection)
        connection.__exit__ = Mock(return_value=False)
        connection.write.return_value = len(b"serial-data")
        serial_module = types.SimpleNamespace(
            Serial=Mock(return_value=connection),
            EIGHTBITS=8, PARITY_NONE="N", STOPBITS_ONE=1,
        )
        with patch.dict(sys.modules, {"serial": serial_module}):
            await SerialTransport("/dev/ttyUSB0").send(b"serial-data")
        serial_module.Serial.assert_called_once()
        connection.write.assert_called_once_with(b"serial-data")
        connection.flush.assert_called_once()

    async def test_rejects_empty_payload(self):
        with self.assertRaises(ValueError):
            await TCPTransport("localhost", 1234).send(b"")

    async def test_tcp_connection_failure_is_reported(self):
        with self.assertRaises(TransportError):
            await TCPTransport("127.0.0.1", 1, timeout=0.2).send(b"frame")


    async def test_serial_short_write_is_reported_as_transport_error(self):
        connection = Mock()
        connection.__enter__ = Mock(return_value=connection)
        connection.__exit__ = Mock(return_value=False)
        connection.write.return_value = 2
        serial_module = types.SimpleNamespace(
            Serial=Mock(return_value=connection),
            EIGHTBITS=8, PARITY_NONE="N", STOPBITS_ONE=1,
        )
        with patch.dict(sys.modules, {"serial": serial_module}):
            with self.assertRaisesRegex(TransportError, "Short serial write"):
                await SerialTransport("/dev/ttyUSB0").send(b"serial-data")

    async def test_udp_rejects_payload_larger_than_datagram_limit(self):
        with self.assertRaisesRegex(ValueError, "maximum supported datagram"):
            await UDPTransport("127.0.0.1", 1234).send(b"x" * 65508)

    async def test_tcp_rejects_invalid_port_before_connecting(self):
        with self.assertRaisesRegex(ValueError, "valid TCP port"):
            TCPTransport("127.0.0.1", 0)


if __name__ == "__main__":
    unittest.main()
