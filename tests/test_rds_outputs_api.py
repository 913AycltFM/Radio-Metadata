import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from app import database

from fastapi import HTTPException
from app import main
from app.output_registry import RDS_OUTPUT_PROFILE_TYPES, OUTPUT_PROFILE_TYPES


class RDSOutputProfilePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "radio-metadata.sqlite3"
        self.path_patch = patch.object(database, "database_path", return_value=self.db_path)
        self.path_patch.start()
        database.initialize_database()

    def tearDown(self):
        self.path_patch.stop()
        self.tempdir.cleanup()

    def test_all_encoder_configuration_fields_survive_save_update_and_reload(self):
        original = {
            "id": "breakaway-studio", "name": "Breakaway Studio",
            "encoder_profile": "breakawayone_rds", "station_id": "main",
            "protocol": "breakawayone_http", "fm_core": "fm3",
            "connection_type": "ethernet", "transport": "tcp",
            "host": "192.0.2.30", "port": 8282, "serial_port": "",
            "baud_rate": 9600, "site_address": 12, "encoder_address": 7,
            "enabled": True,
        }
        saved = database.save_rds_output(original)
        self.assertEqual(saved["fm_core"], "fm3")
        self.assertEqual(saved["station_id"], "main")
        self.assertTrue(saved["enabled"])

        updated = {
            **original, "name": "Breakaway Studio 2", "fm_core": "fm4",
            "station_id": "hd2", "host": "192.0.2.31",
            "site_address": 21, "encoder_address": 9, "enabled": False,
        }
        database.save_rds_output(updated)
        reloaded = database.get_rds_output("breakaway-studio")
        for field in (
            "name", "encoder_profile", "station_id", "protocol", "fm_core",
            "connection_type", "transport", "host", "port", "serial_port",
            "baud_rate", "site_address", "encoder_address",
        ):
            self.assertEqual(reloaded[field], updated[field], field)
        self.assertFalse(reloaded["enabled"])
        self.assertEqual(database.list_rds_outputs()[0]["fm_core"], "fm4")

    def test_encoder_profile_is_saved_and_returned(self):
        item = database.save_rds_output({
            "id": "main-rds", "name": "Main FM RDS",
            "encoder_profile": "2wcom_c02_rds", "station_id": "main",
            "protocol": "uecp", "connection_type": "ethernet", "transport": "tcp",
            "host": "127.0.0.1", "port": 10001, "serial_port": "",
            "baud_rate": 9600, "site_address": 0, "encoder_address": 0,
            "enabled": True,
        })
        self.assertEqual(item["encoder_profile"], "2wcom_c02_rds")
        self.assertEqual(database.get_rds_output("main-rds")["encoder_profile"], "2wcom_c02_rds")
        self.assertEqual(database.list_rds_outputs()[0]["encoder_profile"], "2wcom_c02_rds")


class RDSOutputAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_host_and_port_for_tcp(self):
        with self.assertRaises(Exception):
            main.RDSOutput(name="Encoder", transport="tcp")

    async def test_serial_requires_device_path(self):
        with self.assertRaises(Exception):
            main.RDSOutput(name="Encoder", transport="serial", connection_type="serial_rs232")

    async def test_encoder_profiles_are_individually_selectable(self):
        expected = ["uecp_rds_encoders", "2wcom_c02_rds", "aev_evo_rds", "audemat_fmb80_fmb50",
            "audessence_rds", "breakawayone_rds", "deva_smartgen_rds", "ecreso_rds",
            "inovonics_rds", "pira_rds", "thimeo_stereotool_rds", "nautel_rds",
            "omnia9sg", "omnia9xe", "omnia7", "omnia9_rds", "omnia_forza",
            "omnia_for_nautel", "orban_optimod", "solidyne", "custom_rds_ascii"]
        self.assertEqual(set(expected), set(RDS_OUTPUT_PROFILE_TYPES))
        self.assertFalse(OUTPUT_PROFILE_TYPES & RDS_OUTPUT_PROFILE_TYPES)
        for profile in expected:
            transport = "udp" if profile == "audemat_fmb80_fmb50" else "tcp"
            item = main.RDSOutput(name="Encoder", encoder_profile=profile, transport=transport,
                host="127.0.0.1", port=10001)
            self.assertEqual(item.encoder_profile, profile)
            if profile == "audemat_fmb80_fmb50":
                self.assertEqual(item.protocol, "audemat_ascii")
            with self.assertRaises(ValueError):
                main.OutputCreate(name="Wrong section", output_type=profile)
        with self.assertRaises(Exception):
            main.RDSOutput(name="Encoder", encoder_profile="unknown_vendor", transport="tcp",
                host="127.0.0.1", port=10001)

    async def test_audemat_defaults_to_udp_ascii_and_rejects_tcp(self):
        item = main.RDSOutput(name="Audemat FMB80", encoder_profile="audemat_fmb80_fmb50", host="127.0.0.1", port=5001)
        self.assertEqual(item.transport, "udp")
        self.assertEqual(item.connection_type, "ethernet")
        self.assertEqual(item.protocol, "audemat_ascii")
        serial = main.RDSOutput(name="Audemat serial", encoder_profile="audemat_fmb80_fmb50",
            transport="serial", serial_port="/dev/ttyS0")
        self.assertEqual(serial.connection_type, "serial_rs232")
        with self.assertRaisesRegex(ValueError, "requires UDP Ethernet or a serial interface"):
            main.RDSOutput(name="Audemat TCP", encoder_profile="audemat_fmb80_fmb50",
                transport="tcp", host="127.0.0.1", port=5001)

    async def test_orban_optimod_requires_tcp_terminal_and_sets_protocol(self):
        item = main.RDSOutput(name="Orban Optimod", encoder_profile="orban_optimod",
            transport="tcp", host="192.0.2.10", port=23)
        self.assertEqual(item.protocol, "orban_telnet")
        with self.assertRaisesRegex(ValueError, "Ethernet TCP"):
            main.RDSOutput(name="Orban Optimod", encoder_profile="orban_optimod",
                transport="udp", host="192.0.2.10", port=23)

    async def test_all_connection_types_validate(self):
        main.RDSOutput(name="Ethernet", connection_type="ethernet", transport="tcp", host="127.0.0.1", port=10001)
        main.RDSOutput(name="RS-232", connection_type="serial_rs232", transport="serial", serial_port="/dev/ttyS0")
        main.RDSOutput(name="USB", connection_type="usb", transport="serial", serial_port="/dev/ttyUSB0")
        main.RDSOutput(name="Built-in", connection_type="builtin", transport="tcp", host="127.0.0.1", port=10001)

    async def test_station_and_uecp_address_fields_are_validated(self):
        item = main.RDSOutput(
            name="Main Encoder", station_id="main-fm", transport="tcp",
            host="127.0.0.1", port=10001, site_address=12, encoder_address=3,
        )
        self.assertEqual(item.station_id, "main-fm")
        self.assertEqual(item.site_address, 12)
        self.assertEqual(item.encoder_address, 3)
        with self.assertRaises(Exception):
            main.RDSOutput(name="Invalid", station_id="../bad", transport="tcp", host="127.0.0.1", port=10001)
        with self.assertRaises(Exception):
            main.RDSOutput(name="Invalid", site_address=1024, transport="tcp", host="127.0.0.1", port=10001)

    async def test_usb_rejects_network_transport(self):
        with self.assertRaises(Exception):
            main.RDSOutput(name="USB", connection_type="usb", transport="tcp", host="127.0.0.1", port=10001)

    async def test_create_generates_unique_id(self):
        item = main.RDSOutput(name="Studio Encoder", transport="tcp", host="127.0.0.1", port=10001)
        with patch.object(main, "get_rds_output", return_value=None), patch.object(main, "save_rds_output", side_effect=lambda p: p):
            result = await main.create_rds_output(item)
        self.assertEqual(result["output"]["id"], "studio-encoder")
        self.assertEqual(result["output"]["transport"], "tcp")

    async def test_tcp_connection_test_reports_transport_only_and_sends_no_command(self):
        writer = unittest.mock.MagicMock()
        writer.close = unittest.mock.Mock()
        writer.wait_closed = unittest.mock.AsyncMock()
        reader = object()
        with patch.object(main, "get_rds_output", return_value={
            "id": "tcp-test", "transport": "tcp", "host": "192.0.2.10", "port": 10001,
        }), patch("asyncio.open_connection", new=unittest.mock.AsyncMock(return_value=(reader, writer))) as connect:
            result = await main.test_rds_output("tcp-test")
        self.assertTrue(result["success"])
        self.assertIn("No encoder command was sent", result["message"])
        connect.assert_awaited_once_with("192.0.2.10", 10001)
        writer.write.assert_not_called()

    async def test_udp_connection_test_only_resolves_target_without_sending_datagram(self):
        with patch.object(main, "get_rds_output", return_value={
            "id": "udp-test", "transport": "udp", "host": "encoder.example", "port": 5001,
        }), patch("socket.getaddrinfo", return_value=[("resolved",)] ) as resolve:
            result = await main.test_rds_output("udp-test")
        self.assertTrue(result["success"])
        self.assertIn("no datagram was sent", result["message"])
        resolve.assert_called_once()

    async def test_serial_connection_test_opens_and_closes_without_writing(self):
        connection = unittest.mock.MagicMock()
        serial_module = unittest.mock.MagicMock()
        serial_module.Serial.return_value = connection
        with patch.object(main, "get_rds_output", return_value={
            "id": "serial-test", "transport": "serial",
            "serial_port": "/dev/ttyUSB0", "baud_rate": 19200,
        }), patch.dict("sys.modules", {"serial": serial_module}):
            result = await main.test_rds_output("serial-test")
        self.assertTrue(result["success"])
        self.assertIn("No encoder command or data was sent", result["message"])
        serial_module.Serial.assert_called_once_with(
            "/dev/ttyUSB0", 19200, timeout=1, write_timeout=1,
        )
        connection.write.assert_not_called()
        connection.close.assert_called_once()

    async def test_connection_test_returns_404_for_missing_rds_output(self):
        with patch.object(main, "get_rds_output", return_value=None):
            with self.assertRaises(HTTPException) as raised:
                await main.test_rds_output("missing")
        self.assertEqual(raised.exception.status_code, 404)

    async def test_delete_missing_output_returns_404(self):
        with patch.object(main, "delete_rds_output", return_value=False):
            with self.assertRaises(HTTPException) as raised:
                await main.remove_rds_output("missing")
        self.assertEqual(raised.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
