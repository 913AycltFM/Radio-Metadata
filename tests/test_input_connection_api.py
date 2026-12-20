import asyncio
import unittest
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app import main


class InputConnectionTestApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def payload(self):
        return {
            "name": "Test station",
            "input_type": "azuracast",
            "base_url": "https://radio.example.com",
            "station_shortcode": "example_fm",
            "station_id": "test-station",
            "enabled": True,
            "poll_interval_seconds": 15,
        }

    def test_live365_http_profile_can_be_saved_without_connection_test(self):
        payload = {
            "name": "TexRedMusic.com",
            "input_type": "live365",
            "vendor_profile": "live365",
            "vendor_transport": "http",
            "base_url": "https://api.live365.com/station/a70687",
            "response_format": "json",
            "auth_type": "none",
            "custom_headers": {},
            "field_mapping": {
                "artist": "artist",
                "title": "title",
                "album": "album",
                "art": "artwork_url",
                "duration": "duration",
            },
            "poll_interval_seconds": 1,
            "enabled": True,
        }
        with patch.object(main, "list_inputs", return_value=[]), \
             patch.object(main, "save_input", side_effect=lambda value: value) as save:
            response = self.client.post("/api/inputs", json=payload)

        self.assertEqual(response.status_code, 201, response.text)
        saved = save.call_args.args[0]
        self.assertEqual(saved["input_type"], "live365")
        self.assertEqual(saved["base_url"], "https://api.live365.com/station/a70687")
        config = __import__("json").loads(saved["input_config"])
        self.assertEqual(config["vendor_transport"], "http")
        self.assertEqual(config["vendor_profile"], "live365")
        self.assertEqual(config["response_format"], "json")

    def test_input_form_save_button_calls_save_handler_directly(self):
        source = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn('id="save-input-button"', source)
        self.assertIn('saveButton.onclick=async()=>{', source)
        self.assertIn('await saveInput({preventDefault(){},target:form})', source)
        self.assertIn('form.elements.vendor_http_url.required=vendor&&vendorTransport==="http"', source)

    def test_all_edit_buttons_have_guarded_edit_handlers_and_correct_rds_panel(self):
        source = Path("static/app.js").read_text(encoding="utf-8")
        edit_attributes = (
            "data-edit-input", "data-edit-output", "data-edit-message",
            "data-artwork-edit", "data-merge-edit", "data-rule-edit",
            "data-rds-edit", "data-rds-output-edit", "data-input-schedule-edit",
        )
        for attribute in edit_attributes:
            with self.subTest(attribute=attribute):
                self.assertIn(attribute, source)
        self.assertIn('function findRecord(records,id,key="id")', source)
        self.assertIn('findRecord(outputs,oe.dataset.editOutput)', source)
        self.assertIn('findRecord(inputSchedules,id)', source)
        self.assertIn('findRecord(dataRules,id)', source)
        self.assertIn('findRecord(artworkEntries,id)', source)
        self.assertIn('document.getElementById(currentPage==="radiotext"?"radiotext-list":"rds-list")', source)
        self.assertIn('if(id!==null&&!item)', source)
        self.assertIn('if(existing&&!found)', source)

    def test_editing_push_inputs_preserves_existing_token_hash(self):
        token_types = ("webhook", "radioboss", "mairlist", "megaseg", "nextkast", "zenon")
        for input_type in token_types:
            with self.subTest(input_type=input_type):
                existing = {
                    "id": "saved-input",
                    "input_type": input_type,
                    "webhook_secret_hash": "existing-sha256-hash",
                }
                payload = self.payload()
                payload["input_type"] = input_type
                with patch("app.database.get_input", return_value=existing), \
                     patch.object(main, "input_payload", return_value={
                         "id": "saved-input", "input_type": input_type,
                         "webhook_secret_hash": None,
                     }), \
                     patch.object(main, "save_input", side_effect=lambda value: value) as save:
                    response = self.client.put("/api/inputs/saved-input", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(
                    save.call_args.args[0]["webhook_secret_hash"],
                    "existing-sha256-hash",
                )

    def test_hidden_connector_required_fields_do_not_block_other_input_types(self):
        source = Path("static/app.js").read_text(encoding="utf-8")
        start = source.index("function inputForm")
        end = source.index("function closeInputForm", start)
        form_source = source[start:end]

        conditional_fields = (
            "playoutone_standard_separator",
            "proppfrexx_separator",
            "westwoodone_station_id",
            "westwoodone_port",
        )
        for field in conditional_fields:
            with self.subTest(field=field):
                self.assertIn(f'name="{field}"', form_source)
                self.assertIn(f"form.elements.{field}.required=", form_source)

        self.assertIn(
            "form.elements.playoutone_standard_separator.required=t===\"playoutone_standard\"",
            form_source,
        )
        self.assertIn("form.elements.proppfrexx_separator.required=pf", form_source)
        self.assertIn("form.elements.westwoodone_station_id.required=wwo", form_source)
        self.assertIn("form.elements.westwoodone_port.required=wwo", form_source)
        self.assertIn(
            "form.elements.poll_interval_seconds.required=!(hook||rb||ml||ms||nk||po||sk||rz||rn||rv||ss||zf||xd||wotcp||myt)",
            form_source,
        )
        self.assertIn('<form id="input-form" class="config-form" novalidate>', form_source)
        self.assertIn('querySelectorAll("[required]")', source)
        self.assertIn('!field.closest(".hidden")', source)

    def test_tcp_listener_port_registry_includes_every_active_manager(self):
        maps = (
            main.megaseg_servers, main.myriadocp_tcp_servers, main.playoutone_servers,
            main.skylla_servers, main.rcszetta_servers, main.rcsnexgen_servers,
            main.scottstudio_servers, main.xdevel_servers, main.wideorbit_servers,
        )
        sentinels = []
        try:
            for index, mapping in enumerate(maps):
                port = 31000 + index
                server = type("FakeServer", (), {"sockets": [type("FakeSocket", (), {"getsockname": lambda self, p=port: ("127.0.0.1", p)})()]})()
                key = f"port-audit-{index}"
                mapping[key] = server
                sentinels.append((mapping, key))
            self.assertEqual(main._occupied_tcp_listener_ports(), set(range(31000, 31000 + len(maps))))
        finally:
            for mapping, key in sentinels:
                mapping.pop(key, None)

    def test_openweather_blank_coordinates_remain_unset_in_form_payload(self):
        source = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn(
            'payload.weather_latitude=String(f.get("weather_latitude")||"").trim()?Number(f.get("weather_latitude")):null;',
            source,
        )
        self.assertIn(
            'payload.weather_longitude=String(f.get("weather_longitude")||"").trim()?Number(f.get("weather_longitude")):null;',
            source,
        )

    def test_audiovault_form_payload_includes_all_connection_settings(self):
        source = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn(
            'if(type==="audiovault"){payload.audiovault_host=String(f.get("audiovault_host")||"").trim();payload.audiovault_port=Number(f.get("audiovault_port")||4321);payload.audiovault_version=String(f.get("audiovault_version")||"10+");}',
            source,
        )

    def test_vendor_http_edit_form_restores_response_format_and_secret_hints(self):
        source = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn('response_format||"json"', source)
        self.assertIn('item?.response_format==="xml"', source)
        self.assertIn("Leave blank to keep saved token", source)
        self.assertIn("Leave blank to keep saved username", source)
        self.assertIn("Leave blank to keep saved password", source)
        self.assertNotIn('${(item?.response_format', source)
        self.assertNotIn('${(item?.auth_configured', source)

    def test_editing_vendor_http_profiles_preserves_saved_authentication(self):
        vendor_types = ("vendor_profile", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud")
        for input_type in vendor_types:
            with self.subTest(input_type=input_type):
                existing_config = {
                    "auth_type": "basic",
                    "auth_token": "saved-bearer-token",
                    "auth_username": "saved-user",
                    "auth_password": "saved-password",
                }
                existing = {
                    "id": "saved-input",
                    "input_type": input_type,
                    "input_config": __import__("json").dumps(existing_config),
                }
                payload = self.payload()
                payload.update({
                    "input_type": input_type,
                    "auth_type": "basic",
                    "vendor_profile": "live365" if input_type == "vendor_profile" else input_type,
                    "vendor_transport": "http",
                    "base_url": "https://vendor.example.com/metadata",
                    "field_mapping": {"title": "title"},
                })
                with patch("app.database.get_input", return_value=existing), \
                     patch.object(main, "input_payload", return_value={
                         "id": "saved-input", "input_type": input_type,
                         "input_config": __import__("json").dumps({
                             "auth_type": "basic",
                             "auth_token": "",
                             "auth_username": "",
                             "auth_password": "",
                         }),
                     }), \
                     patch.object(main, "save_input", side_effect=lambda value: value) as save:
                    response = self.client.put("/api/inputs/saved-input", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
                saved_config = __import__("json").loads(save.call_args.args[0]["input_config"])
                self.assertEqual(saved_config["auth_token"], "saved-bearer-token")
                self.assertEqual(saved_config["auth_username"], "saved-user")
                self.assertEqual(saved_config["auth_password"], "saved-password")

    def test_changing_input_type_clears_previous_push_token_hash(self):
        existing = {
            "id": "saved-input",
            "input_type": "webhook",
            "webhook_secret_hash": "old-sha256-hash",
        }
        payload = self.payload()
        payload["input_type"] = "azuracast"
        with patch("app.database.get_input", return_value=existing), \
             patch.object(main, "input_payload", return_value={
                 "id": "saved-input", "input_type": "azuracast",
                 "webhook_secret_hash": None,
             }), \
             patch.object(main, "save_input", side_effect=lambda value: value) as save:
            response = self.client.put("/api/inputs/saved-input", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(save.call_args.args[0]["webhook_secret_hash"], "")

    def test_connection_test_returns_metadata_without_saving_input(self):
        received_at = datetime.now(timezone.utc).isoformat()
        fake_result = {
            "id": "connection-test",
            "name": "Test station",
            "shortcode": "example_fm",
            "input_type": "azuracast",
            "online": True,
            "artist": "Example Artist",
            "title": "Example Track",
            "album": "Example Album",
            "art": "https://radio.example.com/art.jpg",
            "is_live": False,
            "dj": None,
            "listeners": 12,
            "next_title": "Next Track",
            "received_at": received_at,
        }
        with patch.object(main, "read_station", new=AsyncMock(return_value=fake_result)) as read:
            response = self.client.post("/api/inputs/test", json=self.payload())

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertTrue(result["success"])
        self.assertEqual(result["metadata"]["artist"], "Example Artist")
        self.assertEqual(result["metadata"]["title"], "Example Track")
        self.assertEqual(result["metadata"]["listeners"], 12)
        read.assert_awaited_once()
        self.assertFalse(read.await_args.kwargs["record_history"])
        with patch("app.main.list_inputs", return_value=[]):
            self.assertEqual(asyncio.run(main.inputs())["count"], 0)

    def test_connection_test_reports_api_errors(self):
        fake_result = {
            "id": "connection-test",
            "name": "Test station",
            "shortcode": "example_fm",
            "input_type": "azuracast",
            "online": False,
            "error": "connection refused",
        }
        with patch.object(main, "read_station", new=AsyncMock(return_value=fake_result)):
            response = self.client.post("/api/inputs/test", json=self.payload())

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["success"])
        self.assertIn("connection refused", response.json()["error"])

    def test_connection_test_reports_station_offline(self):
        fake_result = {
            "id": "connection-test",
            "name": "Test station",
            "shortcode": "example_fm",
            "input_type": "azuracast",
            "online": False,
            "received_at": datetime.now(timezone.utc).isoformat(),
        }
        with patch.object(main, "read_station", new=AsyncMock(return_value=fake_result)):
            response = self.client.post("/api/inputs/test", json=self.payload())

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["success"])
        self.assertEqual(response.json()["message"], "The API responded, but the station reports that it is offline.")

    def test_connection_test_accepts_one_second_poll_interval(self):
        payload = self.payload()
        payload["poll_interval_seconds"] = 1
        fake_result = {
            "id": "connection-test",
            "name": "Test station",
            "shortcode": "example_fm",
            "input_type": "azuracast",
            "online": True,
            "artist": "Example Artist",
            "title": "Example Track",
            "received_at": datetime.now(timezone.utc).isoformat(),
        }
        with patch.object(main, "read_station", new=AsyncMock(return_value=fake_result)):
            response = self.client.post("/api/inputs/test", json=payload)
        self.assertEqual(response.status_code, 200, response.text)

    def test_connection_test_rejects_poll_interval_below_one_second(self):
        payload = self.payload()
        payload["poll_interval_seconds"] = 0
        response = self.client.post("/api/inputs/test", json=payload)
        self.assertEqual(response.status_code, 422)

    def test_connection_test_validates_input_configuration(self):
        payload = self.payload()
        payload["base_url"] = "not-a-url"
        response = self.client.post("/api/inputs/test", json=payload)
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
