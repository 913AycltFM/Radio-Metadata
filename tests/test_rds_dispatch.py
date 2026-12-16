import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app import main
from app.database import get_rds_output, initialize_database, save_rds_output
from app.rds.dispatch import build_now_playing_frame, to_rds_ascii
from app.rds.mec import build_ps_element, build_rt_element
from app.rds.uecp import decode_frame
from app.output_registry import RDS_OUTPUT_PROFILES


class RDSDispatchTests(unittest.IsolatedAsyncioTestCase):
    def test_rds_output_rejects_mismatched_connection_and_transport_pairs(self):
        common = {"name": "Test RDS", "host": "192.0.2.10", "port": 10001}
        with self.assertRaisesRegex(ValueError, "Audemat UDP delivery requires an Ethernet connection"):
            main.RDSOutput(
                **common, encoder_profile="audemat_fmb80_fmb50",
                connection_type="usb", transport="udp",
            )
        with self.assertRaisesRegex(ValueError, "Audemat FMB50/FMB80 ASCII automation"):
            main.RDSOutput(
                **common, encoder_profile="audemat_fmb80_fmb50",
                connection_type="ethernet", transport="tcp",
            )
        with self.assertRaisesRegex(ValueError, "BreakawayOne RDS requires Ethernet HTTP Access"):
            main.RDSOutput(
                **common, encoder_profile="breakawayone_rds",
                connection_type="serial_rs232", transport="serial", serial_port="/dev/ttyUSB0",
            )
        with self.assertRaisesRegex(ValueError, "Ethernet connections require TCP or UDP"):
            main.RDSOutput(
                **common, encoder_profile="uecp_rds_encoders",
                connection_type="ethernet", transport="serial", serial_port="/dev/ttyUSB0",
            )

    def test_builtin_rds_interface_requires_an_explicit_underlying_transport(self):
        with self.assertRaisesRegex(ValueError, "Network connections require a host and port"):
            main.RDSOutput(
                name="Built-in TCP", encoder_profile="uecp_rds_encoders",
                connection_type="builtin", transport="tcp",
            )
        serial_output = main.RDSOutput(
            name="Built-in serial", encoder_profile="uecp_rds_encoders",
            connection_type="builtin", transport="serial", serial_port="/dev/ttyS0",
        )
        self.assertEqual(serial_output.connection_type, "builtin")
        self.assertEqual(serial_output.transport, "serial")

    def test_builds_uecp_frame_with_static_ps_and_dynamic_radio_text(self):
        profile = {"ps_name": "AYCLTFM "}
        metadata = {"artist": "Beyoncé", "title": "Café"}
        frame = decode_frame(build_now_playing_frame(
            profile, metadata, site_address=12, encoder_address=4, sequence=9,
        ))
        self.assertEqual((frame.site_address, frame.encoder_address, frame.sequence), (12, 4, 9))
        self.assertEqual(frame.message, build_ps_element("AYCLTFM ") + build_rt_element("Beyonce - Cafe"))

    def test_ascii_transliteration_is_bounded_and_printable(self):
        self.assertEqual(to_rds_ascii("Beyoncé — Café"), "Beyonce - Cafe")
        self.assertEqual(to_rds_ascii("x" * 80), "x" * 64)

    async def test_dispatch_sends_to_matching_enabled_uecp_output(self):
        output = {
            "id": "encoder-main", "name": "Main encoder", "station_id": "main",
            "transport": "tcp", "host": "127.0.0.1", "port": 10001,
            "enabled": True, "site_address": 0, "encoder_address": 0,
        }
        sender = AsyncMock()
        transport = Mock()
        transport.send = sender
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport", return_value=transport),
            patch.object(main, "record_output_log") as record,
        ):
            main.last_rds_sequence.pop("encoder-main", None)
            await main.dispatch_rds_metadata({"id": "main", "artist": "Test Artist", "title": "Test Song"})
        sender.assert_awaited_once()
        sent_frame = decode_frame(sender.await_args.args[0])
        self.assertEqual(sent_frame.sequence, 0)
        record.assert_called_once()
        self.assertTrue(record.call_args.args[2]["success"])

    async def test_dispatch_sends_orban_optimod_dynamic_ps_and_radio_text(self):
        output = {
            "id": "orban-main", "name": "Main Orban", "station_id": "main",
            "encoder_profile": "orban_optimod", "protocol": "orban_telnet",
            "transport": "tcp", "host": "127.0.0.1", "port": 23, "enabled": True,
        }
        sender = AsyncMock()
        transport = Mock()
        transport.send = sender
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport", return_value=transport),
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Beyoncé", "title": "Café"})
        sender.assert_awaited_once_with(b"DPS=Beyonce - Cafe\r\nRT=Beyonce - Cafe\r\n")
        record.assert_called_once()
        self.assertTrue(record.call_args.args[2]["success"])

    async def test_orban_optimod_tcp_failure_is_logged_as_failed_delivery(self):
        output = {
            "id": "orban-main", "name": "Main Orban", "station_id": "main",
            "encoder_profile": "orban_optimod", "protocol": "orban_telnet",
            "transport": "tcp", "host": "127.0.0.1", "port": 23,
            "enabled": True,
        }
        transport = Mock()
        transport.send = AsyncMock(side_effect=OSError("connection refused"))
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport", return_value=transport),
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Test Artist", "title": "Test Song"})
        transport.send.assert_awaited_once()
        record.assert_called_once()
        result = record.call_args.args[2]
        self.assertFalse(result["success"])
        self.assertIn("connection refused", result["message"])

    async def test_orban_optimod_rejects_missing_title_without_sending(self):
        output = {
            "id": "orban-main", "name": "Main Orban", "station_id": "main",
            "encoder_profile": "orban_optimod", "protocol": "orban_telnet",
            "transport": "tcp", "host": "127.0.0.1", "port": 23, "enabled": True,
        }
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport") as sender,
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": ""})
        sender.assert_not_called()
        self.assertFalse(record.call_args.args[2]["success"])

    async def test_dispatch_sends_2wcom_c02_using_documented_uecp_driver(self):
        output = {
            "id": "c02-main", "name": "2wcom C02", "station_id": "main",
            "encoder_profile": "2wcom_c02_rds", "protocol": "uecp",
            "transport": "tcp", "host": "127.0.0.1", "port": 15000,
            "enabled": True, "site_address": 12, "encoder_address": 4,
        }
        sender = AsyncMock()
        transport = Mock()
        transport.send = sender
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport", return_value=transport),
            patch.object(main, "record_output_log") as record,
        ):
            main.last_rds_sequence.pop("c02-main", None)
            await main.dispatch_rds_metadata({"id": "main", "artist": "Test Artist", "title": "Test Song"})
        sender.assert_awaited_once()
        frame = decode_frame(sender.await_args.args[0])
        self.assertEqual((frame.site_address, frame.encoder_address, frame.sequence), (12, 4, 0))
        self.assertTrue(record.call_args.args[2]["success"])

    async def test_dispatch_sends_audemat_fmb_ascii_metadata_over_udp(self):
        output = {
            "id": "audemat-main", "name": "Audemat FMB80", "station_id": "main",
            "encoder_profile": "audemat_fmb80_fmb50", "protocol": "ascii",
            "transport": "udp", "host": "127.0.0.1", "port": 5001, "enabled": True,
        }
        sender = AsyncMock()
        transport = Mock()
        transport.send = sender
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.UDPTransport", return_value=transport),
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Beyoncé", "title": "Café"})
        sender.assert_awaited_once_with(b"Artistname=Beyonce\r\nSongtitle=Cafe\r\n")
        self.assertTrue(record.call_args.args[2]["success"])

    async def test_dispatch_sends_audemat_fmb_ascii_metadata_over_serial(self):
        output = {
            "id": "audemat-serial", "name": "Audemat FMB50 USB", "station_id": "main",
            "encoder_profile": "audemat_fmb80_fmb50", "protocol": "audemat_ascii",
            "transport": "serial", "serial_port": "/dev/ttyUSB0", "baud_rate": 19200,
            "enabled": True,
        }
        sender = AsyncMock()
        transport = Mock()
        transport.send = sender
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.SerialTransport", return_value=transport) as serial_transport,
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Test Artist", "title": "Test Song"})
        serial_transport.assert_called_once_with("/dev/ttyUSB0", baudrate=19200)
        sender.assert_awaited_once_with(b"Artistname=Test Artist\r\nSongtitle=Test Song\r\n")
        self.assertTrue(record.call_args.args[2]["success"])

    async def test_audemat_fmb_rejects_missing_title_without_sending(self):
        output = {
            "id": "audemat-main", "name": "Audemat FMB80", "station_id": "main",
            "encoder_profile": "audemat_fmb80_fmb50", "protocol": "ascii",
            "transport": "udp", "host": "127.0.0.1", "port": 5001, "enabled": True,
        }
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.UDPTransport") as sender,
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": ""})
        sender.assert_not_called()
        self.assertFalse(record.call_args.args[2]["success"])


    async def test_dispatch_sends_breakawayone_http_radio_text_to_selected_fm_core(self):
        output = {
            "id": "breakaway-main", "name": "BreakawayOne FM", "station_id": "main",
            "encoder_profile": "breakawayone_rds", "protocol": "breakawayone_http",
            "transport": "tcp", "host": "127.0.0.1", "port": 8282,
            "fm_core": "fm2", "enabled": True,
        }
        response = Mock()
        response.status = 200
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read = Mock(return_value=b"")
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.urlopen", return_value=response) as request,
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Beyoncé", "title": "Café"})
        request.assert_called_once()
        url = request.call_args.args[0].full_url
        self.assertIn("/parameter/fm2/misc/rds_rt?", url)
        self.assertIn("set=Beyonce", url)
        self.assertIn("Cafe", url)
        self.assertTrue(record.call_args.args[2]["success"])

    async def test_breakawayone_http_error_is_recorded_as_failed_delivery(self):
        from urllib.error import HTTPError
        output = {
            "id": "breakaway-main", "name": "BreakawayOne FM", "station_id": "main",
            "encoder_profile": "breakawayone_rds", "protocol": "breakawayone_http",
            "transport": "tcp", "host": "127.0.0.1", "port": 8282,
            "fm_core": "fm1", "enabled": True,
        }
        error = HTTPError("http://127.0.0.1:8282/parameter/fm1/misc/rds_rt", 403, "Forbidden", None, None)
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.urlopen", side_effect=error),
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "Song"})
        record.assert_called_once()
        result = record.call_args.args[2]
        self.assertFalse(result["success"])
        self.assertIn("BreakawayOne HTTP Access request failed", result["message"])
        self.assertIn("403", result["message"])


    async def test_breakawayone_rejects_missing_title_without_http_request(self):
        output = {
            "id": "breakaway-main", "name": "BreakawayOne FM", "station_id": "main",
            "encoder_profile": "breakawayone_rds", "protocol": "breakawayone_http",
            "transport": "tcp", "host": "127.0.0.1", "port": 8282,
            "fm_core": "fm1", "enabled": True,
        }
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.urlopen") as request,
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": ""})
        request.assert_not_called()
        self.assertFalse(record.call_args.args[2]["success"])


    async def test_dispatch_fails_closed_for_planned_deva_smartgen_profile(self):
        output = {
            "id": "deva-main", "name": "Deva SmartGen", "station_id": "main",
            "encoder_profile": "deva_smartgen_rds", "protocol": "deva_smartgen_ascii",
            "transport": "tcp", "host": "127.0.0.1", "port": 10001, "enabled": True,
        }
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport") as sender,
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Beyonce", "title": "Cafe"})
        sender.assert_not_called()
        record.assert_called_once()
        result = record.call_args.args[2]
        self.assertFalse(result["success"])
        self.assertIn("no verified vendor-specific driver", result["message"])
        self.assertIn("No data was sent", result["message"])

    async def test_dispatch_fails_closed_for_unverified_vendor_profile(self):
        output = {
            "id": "vendor-encoder", "name": "Vendor encoder", "station_id": "main",
            "encoder_profile": "aev_evo_rds", "transport": "tcp",
            "host": "127.0.0.1", "port": 10001, "enabled": True,
            "site_address": 0, "encoder_address": 0,
        }
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport") as sender,
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "A", "title": "B"})
            sender.assert_not_called()
            record.assert_called_once()
            result = record.call_args.args[2]
            self.assertFalse(result["success"])
            self.assertIn("No data was sent", result["message"])

    async def test_dispatch_skips_other_stations_and_disabled_profiles(self):
        output = {
            "id": "encoder-hd2", "name": "HD2 encoder", "station_id": "hd2",
            "transport": "tcp", "host": "127.0.0.1", "port": 10001,
            "enabled": True, "site_address": 0, "encoder_address": 0,
        }
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport") as sender,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "A", "title": "B"})
            sender.assert_not_called()
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": False, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[dict(output, station_id="main")]),
            patch("app.rds.drivers.TCPTransport") as sender,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "A", "title": "B"})
            sender.assert_not_called()


    async def test_every_planned_rds_profile_fails_closed_without_transport(self):
        planned = {
            profile_id for profile_id, profile in RDS_OUTPUT_PROFILES.items()
            if profile.adapter_status == "planned"
        }
        self.assertEqual(len(planned), 16)
        for profile_id in sorted(planned):
            output = {
                "id": "planned-" + profile_id,
                "name": profile_id,
                "station_id": "main",
                "encoder_profile": profile_id,
                "transport": "tcp",
                "host": "127.0.0.1",
                "port": 10001,
                "enabled": True,
            }
            with (
                self.subTest(profile=profile_id),
                patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
                patch.object(main, "list_rds_outputs", return_value=[output]),
                patch("app.rds.drivers.TCPTransport") as tcp_sender,
                patch("app.rds.drivers.UDPTransport") as udp_sender,
                patch("app.rds.drivers.SerialTransport") as serial_sender,
                patch("app.rds.drivers.urlopen") as http_sender,
                patch.object(main, "record_output_log") as record,
            ):
                await main.dispatch_rds_metadata({"id": "main", "artist": "Test Artist", "title": "Test Track"})
                tcp_sender.assert_not_called()
                udp_sender.assert_not_called()
                serial_sender.assert_not_called()
                http_sender.assert_not_called()
                record.assert_called_once()
                result = record.call_args.args[2]
                self.assertFalse(result["success"])
                self.assertIn("No data was sent", result["message"])


    async def test_dispatch_sends_uecp_frame_over_serial_rs232(self):
        output = {
            "id": "uecp-serial", "name": "UECP RS-232", "station_id": "main",
            "encoder_profile": "uecp_rds_encoders", "protocol": "uecp",
            "transport": "serial", "serial_port": "/dev/ttyUSB1", "baud_rate": 38400,
            "enabled": True, "site_address": 7, "encoder_address": 3,
        }
        sender = AsyncMock()
        transport = Mock()
        transport.send = sender
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.SerialTransport", return_value=transport) as serial_transport,
            patch.object(main, "record_output_log") as record,
        ):
            main.last_rds_sequence.pop("uecp-serial", None)
            await main.dispatch_rds_metadata({"id": "main", "artist": "Test Artist", "title": "Test Song"})
        serial_transport.assert_called_once_with("/dev/ttyUSB1", baudrate=38400)
        sender.assert_awaited_once()
        frame = decode_frame(sender.await_args.args[0])
        self.assertEqual((frame.site_address, frame.encoder_address, frame.sequence), (7, 3, 0))
        self.assertTrue(record.call_args.args[2]["success"])

    async def test_dispatch_sends_uecp_frame_over_udp(self):
        output = {
            "id": "uecp-udp", "name": "UECP UDP", "station_id": "main",
            "encoder_profile": "uecp_rds_encoders", "protocol": "uecp",
            "transport": "udp", "host": "127.0.0.1", "port": 15000,
            "enabled": True, "site_address": 5, "encoder_address": 2,
        }
        sender = AsyncMock()
        transport = Mock()
        transport.send = sender
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.UDPTransport", return_value=transport),
            patch.object(main, "record_output_log") as record,
        ):
            main.last_rds_sequence.pop("uecp-udp", None)
            await main.dispatch_rds_metadata({"id": "main", "artist": "Test Artist", "title": "Test Song"})
        sender.assert_awaited_once()
        frame = decode_frame(sender.await_args.args[0])
        self.assertEqual((frame.site_address, frame.encoder_address, frame.sequence), (5, 2, 0))
        self.assertTrue(record.call_args.args[2]["success"])


    async def test_breakawayone_non_success_http_status_is_logged_as_failure(self):
        output = {
            "id": "breakaway-main", "name": "BreakawayOne FM", "station_id": "main",
            "encoder_profile": "breakawayone_rds", "protocol": "breakawayone_http",
            "transport": "tcp", "host": "127.0.0.1", "port": 8282,
            "fm_core": "fm1", "enabled": True,
        }
        response = Mock()
        response.status = 503
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read = Mock(return_value=b"")
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.urlopen", return_value=response),
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "Song"})
        result = record.call_args.args[2]
        self.assertFalse(result["success"])
        self.assertEqual(result["status_code"], 503)
        self.assertIn("HTTP 503", result["message"])

    async def test_uecp_failed_transport_does_not_advance_sequence(self):
        output = {
            "id": "uecp-failing", "name": "UECP failing encoder", "station_id": "main",
            "encoder_profile": "uecp_rds_encoders", "protocol": "uecp",
            "transport": "tcp", "host": "127.0.0.1", "port": 10001,
            "enabled": True, "site_address": 0, "encoder_address": 0,
        }
        transport = Mock()
        transport.send = AsyncMock(side_effect=OSError("connection refused"))
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.TCPTransport", return_value=transport),
            patch.object(main, "record_output_log") as record,
        ):
            main.last_rds_sequence.pop("uecp-failing", None)
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "Song"})
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "Song"})
        self.assertEqual(transport.send.await_count, 2)
        first = decode_frame(transport.send.await_args_list[0].args[0])
        second = decode_frame(transport.send.await_args_list[1].args[0])
        self.assertEqual((first.sequence, second.sequence), (0, 0))
        self.assertEqual(record.call_count, 2)
        self.assertTrue(all(not call.args[2]["success"] for call in record.call_args_list))


    async def test_breakawayone_url_error_is_logged_as_failed_delivery(self):
        from urllib.error import URLError
        output = {
            "id": "breakaway-offline", "name": "BreakawayOne offline", "station_id": "main",
            "encoder_profile": "breakawayone_rds", "protocol": "breakawayone_http",
            "transport": "tcp", "host": "127.0.0.1", "port": 8282,
            "fm_core": "fm1", "enabled": True,
        }
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.urlopen", side_effect=URLError("connection refused")),
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "Song"})
        result = record.call_args.args[2]
        self.assertFalse(result["success"])
        self.assertIn("BreakawayOne HTTP Access request failed", result["message"])
        self.assertIn("connection refused", result["message"])

    async def test_audemat_udp_transport_error_is_logged_as_failed_delivery(self):
        output = {
            "id": "audemat-udp-offline", "name": "Audemat UDP", "station_id": "main",
            "encoder_profile": "audemat_fmb80_fmb50", "protocol": "audemat_ascii",
            "transport": "udp", "host": "127.0.0.1", "port": 15000, "enabled": True,
        }
        transport = Mock()
        transport.send = AsyncMock(side_effect=OSError("network unreachable"))
        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch("app.rds.drivers.UDPTransport", return_value=transport),
            patch.object(main, "record_output_log") as record,
        ):
            await main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "Song"})
        transport.send.assert_awaited_once()
        result = record.call_args.args[2]
        self.assertFalse(result["success"])
        self.assertIn("network unreachable", result["message"])


    async def test_slow_rds_encoder_does_not_block_other_encoders(self):
        outputs = [
            {
                "id": "slow-encoder", "name": "Slow encoder", "station_id": "main",
                "encoder_profile": "uecp_rds_encoders", "transport": "tcp",
                "host": "127.0.0.1", "port": 10001, "enabled": True,
            },
            {
                "id": "fast-encoder", "name": "Fast encoder", "station_id": "main",
                "encoder_profile": "uecp_rds_encoders", "transport": "tcp",
                "host": "127.0.0.1", "port": 10002, "enabled": True,
            },
        ]
        slow_release = asyncio.Event()
        fast_finished = asyncio.Event()

        async def delayed_driver(destination, profile, metadata, sequence):
            if destination["id"] == "slow-encoder":
                await slow_release.wait()
            else:
                fast_finished.set()
            return {"success": True, "status_code": None, "message": "mock send"}

        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True}),
            patch.object(main, "list_rds_outputs", return_value=outputs),
            patch.object(main, "get_rds_driver", return_value=delayed_driver),
            patch.object(main, "record_output_log"),
        ):
            dispatch_task = asyncio.create_task(
                main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "Song"})
            )
            await asyncio.wait_for(fast_finished.wait(), timeout=0.2)
            self.assertFalse(dispatch_task.done())
            slow_release.set()
            await dispatch_task

    async def test_concurrent_uecp_dispatches_use_distinct_ordered_sequence_numbers(self):
        output = {
            "id": "uecp-concurrent", "name": "UECP concurrent", "station_id": "main",
            "encoder_profile": "uecp_rds_encoders", "protocol": "uecp",
            "transport": "tcp", "host": "127.0.0.1", "port": 10001,
            "enabled": True, "site_address": 0, "encoder_address": 0,
        }
        sequences = []

        async def delayed_driver(destination, profile, metadata, sequence):
            sequences.append(sequence)
            await asyncio.sleep(0.01)
            return {"success": True, "status_code": None, "message": "mock send"}

        with (
            patch.object(main, "get_rds_profile", return_value={"enabled": True, "ps_name": "AYCLTFM "}),
            patch.object(main, "list_rds_outputs", return_value=[output]),
            patch.object(main, "get_rds_driver", return_value=delayed_driver),
            patch.object(main, "record_output_log"),
        ):
            main.last_rds_sequence.pop("uecp-concurrent", None)
            main.rds_output_locks.pop("uecp-concurrent", None)
            await asyncio.gather(
                main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "First"}),
                main.dispatch_rds_metadata({"id": "main", "artist": "Artist", "title": "Second"}),
            )
        self.assertEqual(sequences, [0, 1])
        self.assertEqual(main.last_rds_sequence["uecp-concurrent"], 2)


class RDSOutputDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"RADIO_METADATA_DB": os.path.join(self.temp.name, "rds.sqlite3")})
        self.env.start()
        initialize_database()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_station_protocol_and_addresses_round_trip(self):
        item = {
            "id": "main-uecp", "name": "Main UECP", "station_id": "main", "protocol": "uecp",
            "connection_type": "ethernet", "transport": "tcp", "host": "127.0.0.1",
            "port": 10001, "serial_port": "", "baud_rate": 9600,
            "site_address": 12, "encoder_address": 4, "enabled": True,
        }
        saved = save_rds_output(item)
        self.assertEqual(saved["station_id"], "main")
        self.assertEqual(saved["protocol"], "uecp")
        self.assertEqual(saved["site_address"], 12)
        self.assertEqual(get_rds_output("main-uecp")["encoder_address"], 4)


if __name__ == "__main__":
    unittest.main()
