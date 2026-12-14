import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import database


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "radio-metadata.sqlite3"
        self.path_patch = patch.object(database, "database_path", return_value=self.db_path)
        self.path_patch.start()
        database.initialize_database()

    def tearDown(self):
        self.path_patch.stop()
        self.tempdir.cleanup()

    def station(self, station_id="main", title="Test Track", artist="Test Artist"):
        return {
            "id": station_id, "name": "Test Station", "shortcode": "test_station",
            "title": title, "artist": artist, "album": "Test Album",
            "art": "https://example.invalid/art.jpg",
        }

    def test_records_first_observation(self):
        self.assertTrue(database.record_now_playing(self.station(), "2026-12-10T12:00:00+00:00"))
        self.assertEqual(len(database.get_song_history()), 1)

    def test_does_not_duplicate_same_track(self):
        stamp = "2026-12-10T12:00:00+00:00"
        self.assertTrue(database.record_now_playing(self.station(), stamp))
        self.assertFalse(database.record_now_playing(self.station(), stamp))
        self.assertEqual(len(database.get_song_history()), 1)

    def test_records_track_change(self):
        self.assertTrue(database.record_now_playing(self.station(), "2026-12-10T12:00:00+00:00"))
        self.assertTrue(database.record_now_playing(self.station(title="Another Track"), "2026-12-10T12:04:00+00:00"))
        self.assertEqual(len(database.get_song_history()), 2)

    def test_ignores_unknown_title(self):
        self.assertFalse(database.record_now_playing(self.station(title="Unknown title"), "2026-12-10T12:00:00+00:00"))
        self.assertEqual(len(database.get_song_history()), 0)

    def test_station_filter_and_limit(self):
        database.record_now_playing(self.station(), "2026-12-10T12:00:00+00:00")
        database.record_now_playing(self.station("hd2"), "2026-12-10T12:01:00+00:00")
        self.assertEqual(len(database.get_song_history(limit=1)), 1)
        self.assertEqual(len(database.get_song_history(station_id="hd2")), 1)

    def test_clear_song_history_removes_all_entries(self):
        database.record_now_playing(self.station(), "2026-12-10T12:00:00+00:00")
        database.record_now_playing(self.station("hd2"), "2026-12-10T12:01:00+00:00")
        self.assertEqual(database.clear_song_history(), 2)
        self.assertEqual(database.get_song_history(), [])

    def test_legacy_rds_output_is_moved_to_dedicated_section_disabled_and_archived(self):
        with database.db_connection() as connection:
            connection.execute("""
                INSERT INTO outputs
                    (id, name, method, url, output_type, transport, host, port,
                     append_newline, content_type, payload_template, enabled, server_config)
                VALUES (?, ?, 'POST', '', ?, 'tcp', ?, ?, 1, 'application/json', '', 1, ?)
            """, (
                "old-2wcom", "Legacy 2wcom Encoder", "2wcom_c02_rds",
                "192.0.2.10", 9000, '{"server_password":"preserve-me"}',
            ))
        database.initialize_database()
        self.assertIsNone(database.get_output("old-2wcom"))
        migrated = database.get_rds_output("old-2wcom")
        self.assertIsNotNone(migrated)
        self.assertEqual(migrated["encoder_profile"], "2wcom_c02_rds")
        self.assertEqual(migrated["host"], "192.0.2.10")
        self.assertEqual(migrated["port"], 9000)
        self.assertFalse(migrated["enabled"])
        with database.db_connection() as connection:
            archived = connection.execute(
                "SELECT original_record_json FROM legacy_rds_output_archive WHERE output_id = ?",
                ("old-2wcom",),
            ).fetchone()
        self.assertIn("preserve-me", archived["original_record_json"])
        self.assertEqual(database.list_outputs(), [])

    def test_rds_output_persists_breakawayone_fm_core_across_create_update_and_reload(self):
        item = {
            "id": "breakaway-main", "name": "BreakawayOne Main", "station_id": "main",
            "protocol": "breakawayone_http", "encoder_profile": "breakawayone_rds",
            "fm_core": "fm3", "connection_type": "ethernet", "transport": "tcp",
            "host": "192.0.2.20", "port": 8282, "serial_port": "", "baud_rate": 9600,
            "site_address": 0, "encoder_address": 0, "enabled": True,
        }
        created = database.save_rds_output(item)
        self.assertEqual(created["fm_core"], "fm3")
        self.assertEqual(database.get_rds_output("breakaway-main")["fm_core"], "fm3")
        self.assertEqual(database.list_rds_outputs()[0]["fm_core"], "fm3")

        item["fm_core"] = "fm4"
        updated = database.save_rds_output(item)
        self.assertEqual(updated["fm_core"], "fm4")
        self.assertEqual(database.get_rds_output("breakaway-main")["fm_core"], "fm4")

    def test_rds_output_defaults_fm_core_for_existing_records(self):
        with database.db_connection() as connection:
            connection.execute("""
                INSERT INTO rds_outputs
                    (id, name, station_id, protocol, encoder_profile, connection_type, transport,
                     host, port, serial_port, baud_rate, site_address, encoder_address, enabled)
                VALUES (?, ?, '*', 'uecp', 'uecp_rds_encoders', 'ethernet', 'tcp',
                        '127.0.0.1', 10001, '', 9600, 0, 0, 0)
            """, ("legacy-rds", "Legacy RDS"))
        database.initialize_database()
        self.assertEqual(database.get_rds_output("legacy-rds")["fm_core"], "fm1")

    def test_tunein_partner_key_is_persisted_but_redacted_from_output_list(self):
        item = {
            "id": "tunein-main", "name": "TuneIn Main", "output_type": "tunein_radio",
            "transport": "http", "method": "GET", "url": "", "host": "", "port": None,
            "append_newline": True, "content_type": "application/json",
            "payload_template": "", "enabled": True, "tunein_station_id": "s12345",
            "tunein_partner_id": "partner-id", "tunein_partner_key": "secret-partner-key",
        }
        database.save_output(item)
        listed = database.list_outputs()[0]
        self.assertEqual(listed["tunein_station_id"], "s12345")
        self.assertEqual(listed["tunein_partner_id"], "partner-id")
        self.assertNotIn("tunein_partner_key", listed)
        self.assertTrue(listed["tunein_partner_key_configured"])
        self.assertEqual(database.get_output("tunein-main")["tunein_partner_key"], "secret-partner-key")

    def test_rds_profile_round_trip(self):
        profile = {
            "station_id": "station-a", "station_name": "Example FM", "region": "rbds",
            "pi_code": "AB12", "ps_name": "EXAMPLE ", "pty_code": 10,
            "radio_text": "Artist - Song", "rt_plus_enabled": True, "tp": False,
            "ta": False, "ms": True, "af_frequencies": [98.5, 101.1], "enabled": False,
        }
        saved = database.save_rds_profile(profile)
        self.assertEqual(saved["pi_code"], "AB12")
        self.assertEqual(saved["af_frequencies"], [98.5, 101.1])
        self.assertTrue(saved["rt_plus_enabled"])
        self.assertFalse(saved["enabled"])
        self.assertEqual(database.get_rds_profile("station-a")["station_name"], "Example FM")

    def test_global_artwork_provider_priority_round_trip(self):
        saved = database.save_application_settings({"artwork_provider_order": ["deezer", "itunes"]})
        self.assertEqual(saved["artwork_provider_order"], ["deezer", "itunes"])

    def test_station_artwork_settings_round_trip_and_partial_update(self):
        saved = database.save_station_artwork_settings("main", {
            "fallback_url": "https://cdn.example.com/main.jpg",
            "provider_order": ["deezer", "itunes"],
        })
        self.assertEqual(saved["fallback_url"], "https://cdn.example.com/main.jpg")
        self.assertEqual(saved["provider_order"], ["deezer", "itunes"])
        updated = database.save_station_artwork_settings("main", {"fallback_url": ""})
        self.assertEqual(updated["fallback_url"], "")
        self.assertEqual(updated["provider_order"], ["deezer", "itunes"])
        inherited = database.get_station_artwork_settings("hd2")
        self.assertEqual(inherited["fallback_url"], "")
        self.assertIsNone(inherited["provider_order"])

    def test_seed_inputs_only_populates_empty_table(self):
        defaults = [{
            "id": "main", "name": "91.3 Ayclt FM", "input_type": "azuracast",
            "base_url": "https://radio.913aycltfm.com", "station_shortcode": "91.3_ayclt_fm",
        }]
        database.seed_inputs(defaults)
        database.seed_inputs([dict(defaults[0], name="Changed")])
        values = database.list_inputs()
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0]["name"], "91.3 Ayclt FM")
        self.assertTrue(values[0]["enabled"])

    def test_http_input_configuration_is_persisted_and_secrets_are_masked(self):
        item = {
            "id": "http-source", "name": "HTTP Source", "input_type": "http",
            "base_url": "https://example.com/now-playing", "station_shortcode": "",
            "enabled": True, "poll_interval_seconds": 20,
            "input_config": __import__("json").dumps({
                "request_method": "GET", "auth_type": "bearer",
                "auth_token": "private-token", "field_mapping": {"title": "track.title"},
            }),
        }
        saved = database.save_input(item)
        self.assertEqual(saved["request_method"], "GET")
        self.assertEqual(saved["auth_type"], "bearer")
        self.assertTrue(saved["auth_configured"])
        self.assertNotIn("input_config", saved)
        self.assertNotIn("auth_token", saved)
        raw = database.get_input("http-source")
        self.assertEqual(__import__("json").loads(raw["input_config"])["auth_token"], "private-token")

    def test_create_update_and_delete_input(self):
        item = {
            "id": "main", "name": "91.3 Ayclt FM", "input_type": "azuracast",
            "base_url": "https://radio.913aycltfm.com", "station_shortcode": "91.3_ayclt_fm",
            "enabled": True, "poll_interval_seconds": 15,
        }
        created = database.save_input(item)
        self.assertEqual(created["id"], "main")
        self.assertTrue(created["enabled"])
        updated = database.save_input(dict(item, name="Main Station", enabled=False))
        self.assertEqual(updated["name"], "Main Station")
        self.assertFalse(updated["enabled"])
        self.assertTrue(database.delete_input("main"))
        self.assertFalse(database.delete_input("main"))
        self.assertEqual(database.list_inputs(), [])


if __name__ == "__main__":
    unittest.main()
