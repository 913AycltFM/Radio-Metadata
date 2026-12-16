from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent


def database_path() -> Path:
    configured = os.getenv("RADIO_METADATA_DB", "").strip()
    return Path(configured).expanduser() if configured else ROOT / "data" / "radio-metadata.sqlite3"


def connect() -> sqlite3.Connection:
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=10000")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


@contextmanager
def db_connection() -> Iterator[sqlite3.Connection]:
    connection = connect()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database() -> None:
    with db_connection() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS application_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS admin_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                iterations INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions(expires_at)")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS song_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                station_id TEXT NOT NULL,
                station_name TEXT NOT NULL,
                shortcode TEXT NOT NULL,
                artist TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                album TEXT NOT NULL DEFAULT '',
                artwork_url TEXT NOT NULL DEFAULT '',
                recorded_at TEXT NOT NULL
            )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_song_history_station_recorded "
            "ON song_history(station_id, recorded_at DESC)"
        )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS inputs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                input_type TEXT NOT NULL,
                base_url TEXT NOT NULL,
                station_shortcode TEXT NOT NULL DEFAULT '',
                station_id TEXT NOT NULL DEFAULT '',
                webhook_secret_hash TEXT,
                input_config TEXT NOT NULL DEFAULT '{}',
                enabled INTEGER NOT NULL DEFAULT 1,
                poll_interval_seconds INTEGER NOT NULL DEFAULT 15,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        input_columns = {row["name"] for row in connection.execute("PRAGMA table_info(inputs)").fetchall()}
        if "station_id" not in input_columns:
            connection.execute("ALTER TABLE inputs ADD COLUMN station_id TEXT NOT NULL DEFAULT ''")
        if "webhook_secret_hash" not in input_columns:
            connection.execute("ALTER TABLE inputs ADD COLUMN webhook_secret_hash TEXT")
        if "input_config" not in input_columns:
            connection.execute("ALTER TABLE inputs ADD COLUMN input_config TEXT NOT NULL DEFAULT '{}'")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_inputs_enabled ON inputs(enabled)"
        )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS outputs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                method TEXT NOT NULL DEFAULT 'POST',
                url TEXT NOT NULL,
                content_type TEXT NOT NULL DEFAULT 'application/json',
                payload_template TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        output_columns = {row["name"] for row in connection.execute("PRAGMA table_info(outputs)").fetchall()}
        output_migrations = {
            "transport": "ALTER TABLE outputs ADD COLUMN transport TEXT NOT NULL DEFAULT 'http'",
            "output_type": "ALTER TABLE outputs ADD COLUMN output_type TEXT NOT NULL DEFAULT 'custom_http'",
            "host": "ALTER TABLE outputs ADD COLUMN host TEXT NOT NULL DEFAULT ''",
            "port": "ALTER TABLE outputs ADD COLUMN port INTEGER",
            "append_newline": "ALTER TABLE outputs ADD COLUMN append_newline INTEGER NOT NULL DEFAULT 1",
            "server_config": "ALTER TABLE outputs ADD COLUMN server_config TEXT NOT NULL DEFAULT '{}'",
        }
        for column, statement in output_migrations.items():
            if column not in output_columns:
                connection.execute(statement)
                if column == "output_type":
                    connection.execute("""
                        UPDATE outputs SET output_type = CASE transport
                            WHEN 'http' THEN 'http_get_post'
                            WHEN 'tcp' THEN 'custom_tcp_udp'
                            WHEN 'udp' THEN 'custom_tcp_udp'
                            WHEN 'icecast' THEN 'icecast'
                            WHEN 'shoutcast' THEN 'shoutcast'
                            WHEN 'file' THEN 'custom_text_files_ftp'
                            WHEN 'nprcadence' THEN 'npr_composer_playlist'
                            ELSE 'custom_http'
                        END
                    """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_outputs_enabled ON outputs(enabled)"
        )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS artwork_library (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                station_id TEXT NOT NULL DEFAULT '*',
                artist_match TEXT NOT NULL DEFAULT '',
                album_match TEXT NOT NULL DEFAULT '',
                match_type TEXT NOT NULL DEFAULT 'exact',
                artwork_url TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 100,
                replace_existing INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_artwork_library_match ON artwork_library(enabled, station_id, priority)")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS station_artwork_settings (
                station_id TEXT PRIMARY KEY,
                fallback_url TEXT NOT NULL DEFAULT '',
                provider_order TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS artwork_lookup_cache (
                cache_key TEXT PRIMARY KEY,
                artist TEXT NOT NULL,
                title TEXT NOT NULL,
                artwork_url TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_artwork_lookup_expiry ON artwork_lookup_cache(expires_at)")
        artwork_cache_columns = {row["name"] for row in connection.execute("PRAGMA table_info(artwork_lookup_cache)").fetchall()}
        if "source" not in artwork_cache_columns:
            connection.execute("ALTER TABLE artwork_lookup_cache ADD COLUMN source TEXT NOT NULL DEFAULT 'iTunes Search'")

        connection.execute("""
            CREATE TABLE IF NOT EXISTS rds_profiles (
                station_id TEXT PRIMARY KEY,
                station_name TEXT NOT NULL,
                region TEXT NOT NULL DEFAULT 'rbds',
                pi_code TEXT NOT NULL DEFAULT '0000',
                ps_name TEXT NOT NULL DEFAULT 'RADIO',
                pty_code INTEGER NOT NULL DEFAULT 0,
                radio_text TEXT NOT NULL DEFAULT '',
                rt_plus_enabled INTEGER NOT NULL DEFAULT 0,
                tp INTEGER NOT NULL DEFAULT 0,
                ta INTEGER NOT NULL DEFAULT 0,
                ms INTEGER NOT NULL DEFAULT 1,
                af_frequencies TEXT NOT NULL DEFAULT '[]',
                enabled INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS rds_outputs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                connection_type TEXT NOT NULL DEFAULT 'ethernet',
                transport TEXT NOT NULL,
                host TEXT NOT NULL DEFAULT '',
                port INTEGER,
                serial_port TEXT NOT NULL DEFAULT '',
                baud_rate INTEGER NOT NULL DEFAULT 9600,
                enabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        rds_output_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(rds_outputs)").fetchall()
        }
        if "connection_type" not in rds_output_columns:
            connection.execute(
                "ALTER TABLE rds_outputs ADD COLUMN connection_type TEXT NOT NULL DEFAULT 'ethernet'"
            )
            connection.execute(
                "UPDATE rds_outputs SET connection_type = CASE "
                "WHEN transport = 'serial' THEN 'serial_rs232' ELSE 'ethernet' END"
            )
        for column, statement in {
            "station_id": "ALTER TABLE rds_outputs ADD COLUMN station_id TEXT NOT NULL DEFAULT '*'",
            "protocol": "ALTER TABLE rds_outputs ADD COLUMN protocol TEXT NOT NULL DEFAULT 'uecp'",
            "site_address": "ALTER TABLE rds_outputs ADD COLUMN site_address INTEGER NOT NULL DEFAULT 0",
            "encoder_address": "ALTER TABLE rds_outputs ADD COLUMN encoder_address INTEGER NOT NULL DEFAULT 0",
            "encoder_profile": "ALTER TABLE rds_outputs ADD COLUMN encoder_profile TEXT NOT NULL DEFAULT 'uecp_rds_encoders'",
            "fm_core": "ALTER TABLE rds_outputs ADD COLUMN fm_core TEXT NOT NULL DEFAULT 'fm1'",
        }.items():
            if column not in rds_output_columns:
                connection.execute(statement)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_rds_outputs_enabled ON rds_outputs(enabled, station_id)")

        # Move legacy RDS encoder profiles out of general outputs. Keep a full
        # internal copy for recovery, and leave migrated devices disabled until
        # their dedicated RDS configuration has been reviewed.
        legacy_rds_profiles = {
            "2wcom_c02_rds", "aev_evo_rds", "audemat_fmb80_fmb50",
            "audessence_rds", "breakawayone_rds", "custom_rds_ascii",
            "deva_smartgen_rds", "ecreso_rds", "inovonics_rds", "nautel_rds", "orban_optimod",
            "omnia9_rds", "pira_rds", "thimeo_stereotool_rds", "uecp_rds_encoders",
        }
        connection.execute("""
            CREATE TABLE IF NOT EXISTS legacy_rds_output_archive (
                output_id TEXT PRIMARY KEY,
                original_record_json TEXT NOT NULL,
                migrated_to TEXT NOT NULL,
                archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        placeholders = ",".join("?" for _ in legacy_rds_profiles)
        legacy_rows = connection.execute(
            f"SELECT * FROM outputs WHERE output_type IN ({placeholders})",
            tuple(sorted(legacy_rds_profiles)),
        ).fetchall()
        for legacy_row in legacy_rows:
            legacy = dict(legacy_row)
            config = json.loads(legacy.get("server_config") or "{}")
            original_id = str(legacy["id"])
            migrated_id = original_id
            if connection.execute("SELECT 1 FROM rds_outputs WHERE id = ?", (migrated_id,)).fetchone():
                migrated_id = "legacy-" + original_id
                suffix = 2
                while connection.execute("SELECT 1 FROM rds_outputs WHERE id = ?", (migrated_id,)).fetchone():
                    migrated_id = f"legacy-{original_id}-{suffix}"
                    suffix += 1
            old_transport = str(legacy.get("transport") or "").lower()
            transport = old_transport if old_transport in {"tcp", "udp", "serial"} else "tcp"
            connection_type = "serial_rs232" if transport == "serial" else "ethernet"
            profile = str(legacy["output_type"])
            connection.execute("""
                INSERT INTO rds_outputs
                    (id, name, station_id, protocol, encoder_profile, connection_type,
                     transport, host, port, serial_port, baud_rate, site_address,
                     encoder_address, enabled)
                VALUES (?, ?, '*', 'uecp', ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
            """, (
                migrated_id, legacy["name"], profile, connection_type, transport,
                legacy.get("host") or "", legacy.get("port"),
                str(config.get("serial_port") or ""),
                int(config.get("baud_rate") or 9600),
            ))
            connection.execute("""
                INSERT INTO legacy_rds_output_archive
                    (output_id, original_record_json, migrated_to)
                VALUES (?, ?, ?)
            """, (original_id, json.dumps(legacy, sort_keys=True), migrated_id))
            connection.execute("DELETE FROM outputs WHERE id = ?", (original_id,))


        connection.execute("""
            CREATE TABLE IF NOT EXISTS output_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                output_id TEXT NOT NULL,
                output_name TEXT NOT NULL,
                success INTEGER NOT NULL,
                status_code INTEGER,
                message TEXT NOT NULL,
                artist TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                attempted_at TEXT NOT NULL
            )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_output_logs_attempted "
            "ON output_logs(attempted_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_output_logs_output "
            "ON output_logs(output_id, attempted_at DESC)"
        )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS merge_profiles (
                station_id TEXT PRIMARY KEY,
                source_ids_json TEXT NOT NULL DEFAULT '[]',
                priorities_json TEXT NOT NULL DEFAULT '{}',
                fallback_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        merge_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(merge_profiles)").fetchall()
        }
        if "source_ids_json" not in merge_columns:
            connection.execute(
                "ALTER TABLE merge_profiles ADD COLUMN source_ids_json TEXT NOT NULL DEFAULT '[]'"
            )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS data_rules (
                id TEXT PRIMARY KEY,
                station_id TEXT NOT NULL DEFAULT '*',
                name TEXT NOT NULL,
                field TEXT NOT NULL,
                action TEXT NOT NULL,
                find_text TEXT NOT NULL DEFAULT '',
                replace_text TEXT NOT NULL DEFAULT '',
                value TEXT NOT NULL DEFAULT '',
                max_length INTEGER NOT NULL DEFAULT 0,
                priority INTEGER NOT NULL DEFAULT 100,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_data_rules_order ON data_rules(station_id, enabled, priority)")

        connection.execute("""
            CREATE TABLE IF NOT EXISTS input_schedules (
                id TEXT PRIMARY KEY,
                station_id TEXT NOT NULL,
                input_id TEXT NOT NULL,
                days_json TEXT NOT NULL DEFAULT '[0,1,2,3,4,5,6]',
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                timezone TEXT NOT NULL DEFAULT 'UTC',
                priority INTEGER NOT NULL DEFAULT 100,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        input_schedule_columns = {row["name"] for row in connection.execute("PRAGMA table_info(input_schedules)").fetchall()}
        for column, statement in {
            "included_dates_json": "ALTER TABLE input_schedules ADD COLUMN included_dates_json TEXT NOT NULL DEFAULT '[]'",
            "excluded_dates_json": "ALTER TABLE input_schedules ADD COLUMN excluded_dates_json TEXT NOT NULL DEFAULT '[]'",
        }.items():
            if column not in input_schedule_columns:
                connection.execute(statement)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_input_schedules_station ON input_schedules(station_id, enabled, priority)")

        connection.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_messages (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                station_id TEXT NOT NULL DEFAULT '*',
                artist TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                album TEXT NOT NULL DEFAULT '',
                artwork_url TEXT NOT NULL DEFAULT '',
                starts_at TEXT NOT NULL,
                ends_at TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        scheduled_message_columns = {row["name"] for row in connection.execute("PRAGMA table_info(scheduled_messages)").fetchall()}
        for column, statement in {
            "recurrence_days_json": "ALTER TABLE scheduled_messages ADD COLUMN recurrence_days_json TEXT NOT NULL DEFAULT '[]'",
            "recurrence_timezone": "ALTER TABLE scheduled_messages ADD COLUMN recurrence_timezone TEXT NOT NULL DEFAULT 'UTC'",
        }.items():
            if column not in scheduled_message_columns:
                connection.execute(statement)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_scheduled_messages_window "
            "ON scheduled_messages(enabled, starts_at, ends_at)"
        )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS live_overrides (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                station_id TEXT NOT NULL UNIQUE,
                artist TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                album TEXT NOT NULL DEFAULT '',
                artwork_url TEXT NOT NULL DEFAULT '',
                expires_at TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_live_overrides_enabled "
            "ON live_overrides(enabled, station_id, expires_at)"
        )



def _parse_artwork_provider_order(value: Any, default: list[str] | None = None) -> list[str]:
    fallback = default or ["itunes", "deezer"]
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return list(fallback)
    if isinstance(parsed, list) and len(parsed) == 2 and set(parsed) == {"itunes", "deezer"}:
        return list(parsed)
    return list(fallback)


def get_station_artwork_settings(station_id: str) -> dict[str, Any]:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT station_id, fallback_url, provider_order, updated_at FROM station_artwork_settings WHERE station_id=?",
            (station_id,),
        ).fetchone()
    if not row:
        return {"station_id": station_id, "fallback_url": "", "provider_order": None, "updated_at": None}
    return {
        "station_id": row["station_id"],
        "fallback_url": row["fallback_url"],
        "provider_order": _parse_artwork_provider_order(row["provider_order"]) if row["provider_order"] else None,
        "updated_at": row["updated_at"],
    }


def save_station_artwork_settings(station_id: str, item: dict[str, Any]) -> dict[str, Any]:
    existing = get_station_artwork_settings(station_id)
    fallback_url = str(item.get("fallback_url", existing.get("fallback_url")) or "").strip()
    provider_order = item.get("provider_order", existing.get("provider_order"))
    encoded_order = json.dumps(provider_order) if provider_order else ""
    with db_connection() as connection:
        connection.execute(
            """
            INSERT INTO station_artwork_settings (station_id, fallback_url, provider_order)
            VALUES (?, ?, ?)
            ON CONFLICT(station_id) DO UPDATE SET
                fallback_url=excluded.fallback_url,
                provider_order=excluded.provider_order,
                updated_at=CURRENT_TIMESTAMP
            """,
            (station_id, fallback_url, encoded_order),
        )
    return get_station_artwork_settings(station_id)


def get_application_settings() -> dict[str, Any]:
    defaults = {
        "default_poll_interval_seconds": 15,
        "dashboard_refresh_seconds": 30,
        "artwork_fallback_url": "",
        "artwork_provider_order": ["itunes", "deezer"],
    }
    with db_connection() as connection:
        rows = connection.execute(
            "SELECT setting_key, setting_value FROM application_settings"
        ).fetchall()
    values = {row["setting_key"]: row["setting_value"] for row in rows}
    return {
        "application_name": "Radio Metadata",
        "default_poll_interval_seconds": int(values.get("default_poll_interval_seconds", defaults["default_poll_interval_seconds"])),
        "dashboard_refresh_seconds": int(values.get("dashboard_refresh_seconds", defaults["dashboard_refresh_seconds"])),
        "artwork_fallback_url": values.get("artwork_fallback_url", defaults["artwork_fallback_url"]),
        "artwork_provider_order": _parse_artwork_provider_order(values.get("artwork_provider_order"), defaults["artwork_provider_order"]),
    }


def save_application_settings(item: dict[str, Any]) -> dict[str, Any]:
    with db_connection() as connection:
        connection.executemany(
            """
            INSERT INTO application_settings (setting_key, setting_value)
            VALUES (?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET
                setting_value=excluded.setting_value,
                updated_at=CURRENT_TIMESTAMP
            """,
            [(key, json.dumps(value) if isinstance(value, (list, dict)) else str(value)) for key, value in item.items()],
        )
    return get_application_settings()


def list_inputs() -> list[dict[str, Any]]:
    with db_connection() as connection:
        rows = connection.execute(
            "SELECT id, name, input_type, base_url, station_shortcode, station_id, input_config, enabled, "
            "poll_interval_seconds, created_at, updated_at FROM inputs ORDER BY name COLLATE NOCASE"
        ).fetchall()
    items = []
    for row in rows:
        item = {**dict(row), "enabled": bool(row["enabled"])}
        config = json.loads(item.pop("input_config", "{}") or "{}")
        for secret in ("auth_token", "auth_password", "acrcloud_access_key", "acrcloud_access_secret", "metapub_api_key", "spinitron_api_key", "weather_api_key", "mqtt_password"):
            if config.get(secret):
                config[secret] = "********"
        item.update({k: v for k, v in config.items() if k not in {"auth_token", "auth_password", "auth_username", "acrcloud_access_key", "acrcloud_access_secret", "spinitron_api_key", "weather_api_key", "mqtt_username", "mqtt_password"}})
        item["auth_configured"] = bool(config.get("auth_token") or config.get("auth_password") or config.get("auth_username"))
        item["acrcloud_configured"] = bool(config.get("acrcloud_access_key") or config.get("acrcloud_access_secret"))
        item["radioboss_token_configured"] = item["input_type"] == "radioboss" and bool(row["id"])
        item["mairlist_token_configured"] = item["input_type"] == "mairlist" and bool(row["id"])
        item["nextkast_token_configured"] = item["input_type"] == "nextkast" and bool(row["id"])
        item["metapub_api_key_configured"] = item["input_type"] == "nprmetapub" and bool(config.get("metapub_api_key"))
        item["spinitron_api_key_configured"] = item["input_type"] == "spinitron" and bool(config.get("spinitron_api_key"))
        item["weather_api_key_configured"] = item["input_type"] == "openweather" and bool(config.get("weather_api_key"))
        item["mqtt_configured"] = item["input_type"] == "breakawaycd" and bool(config.get("mqtt_host") and config.get("mqtt_topic"))
        items.append(item)
    return items


def get_input(input_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT id, name, input_type, base_url, station_shortcode, station_id, input_config, enabled, "
            "poll_interval_seconds, created_at, updated_at FROM inputs WHERE id = ?",
            (input_id,),
        ).fetchone()
    if not row:
        return None
    return {**dict(row), "enabled": bool(row["enabled"])}


def get_radioboss_input(input_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT id, name, input_type, station_id, webhook_secret_hash, enabled "
            "FROM inputs WHERE id = ? AND input_type = 'radioboss'",
            (input_id,),
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["enabled"] = bool(item["enabled"])
    return item


def get_zenon_input(input_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT id, name, input_type, station_id, webhook_secret_hash, input_config, enabled "
            "FROM inputs WHERE id = ? AND input_type = 'zenon'",
            (input_id,),
        ).fetchone()
    if not row:
        return None
    return {**dict(row), "enabled": bool(row["enabled"])}


def get_nextkast_input(input_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT id, name, input_type, station_id, webhook_secret_hash, enabled "
            "FROM inputs WHERE id = ? AND input_type = 'nextkast'",
            (input_id,),
        ).fetchone()
    if not row:
        return None
    return {**dict(row), "enabled": bool(row["enabled"])}


def get_megaseg_input(input_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT id, name, input_type, station_id, webhook_secret_hash, enabled "
            "FROM inputs WHERE id = ? AND input_type = 'megaseg'",
            (input_id,),
        ).fetchone()
    if not row:
        return None
    return {**dict(row), "enabled": bool(row["enabled"])}


def get_mairlist_input(input_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT id, name, input_type, station_id, webhook_secret_hash, enabled "
            "FROM inputs WHERE id = ? AND input_type = 'mairlist'",
            (input_id,),
        ).fetchone()
    if not row:
        return None
    return {**dict(row), "enabled": bool(row["enabled"])}


def get_webhook_input(input_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT id, name, input_type, station_id, webhook_secret_hash, enabled "
            "FROM inputs WHERE id = ? AND input_type = 'webhook'",
            (input_id,),
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    config = json.loads(item.pop("server_config") or "{}")
    item.update(config)
    item["enabled"] = bool(item["enabled"])
    item["append_newline"] = bool(item["append_newline"])
    return item


def save_input(item: dict[str, Any]) -> dict[str, Any]:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO inputs (id, name, input_type, base_url, station_shortcode, station_id, webhook_secret_hash, input_config, enabled, poll_interval_seconds)
            VALUES (:id, :name, :input_type, :base_url, :station_shortcode, :station_id, :webhook_secret_hash, :input_config, :enabled, :poll_interval_seconds)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                input_type=excluded.input_type,
                base_url=excluded.base_url,
                station_shortcode=excluded.station_shortcode,
                station_id=excluded.station_id,
                webhook_secret_hash=COALESCE(excluded.webhook_secret_hash, inputs.webhook_secret_hash),
                input_config=CASE WHEN excluded.input_config = '{}' THEN inputs.input_config ELSE excluded.input_config END,
                enabled=excluded.enabled,
                poll_interval_seconds=excluded.poll_interval_seconds,
                updated_at=CURRENT_TIMESTAMP
        """, {**item, "station_id": item.get("station_id", ""), "input_config": item.get("input_config", "{}"), "webhook_secret_hash": item.get("webhook_secret_hash"), "enabled": int(bool(item["enabled"]))})
    return next((value for value in list_inputs() if value["id"] == item["id"]), item)


def delete_input(input_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute("DELETE FROM inputs WHERE id = ?", (input_id,))
    return cursor.rowcount > 0


def seed_inputs(defaults: list[dict[str, Any]]) -> None:
    with db_connection() as connection:
        count = connection.execute("SELECT COUNT(*) FROM inputs").fetchone()[0]
        if count:
            return
        values = [
            {**item, "poll_interval_seconds": item.get("poll_interval_seconds", 15)}
            for item in defaults
        ]
        connection.executemany("""
            INSERT INTO inputs (id, name, input_type, base_url, station_shortcode, enabled, poll_interval_seconds)
            VALUES (:id, :name, :input_type, :base_url, :station_shortcode, 1, :poll_interval_seconds)
        """, values)


def record_now_playing(station: dict[str, Any], recorded_at: str) -> bool:
    artist = str(station.get("artist") or "").strip()
    title = str(station.get("title") or "").strip()
    if not title or title == "Unknown title":
        return False
    with db_connection() as connection:
        previous = connection.execute(
            "SELECT artist, title FROM song_history WHERE station_id = ? ORDER BY id DESC LIMIT 1",
            (station["id"],),
        ).fetchone()
        if previous and previous["artist"] == artist and previous["title"] == title:
            return False
        connection.execute("""
            INSERT INTO song_history
                (station_id, station_name, shortcode, artist, title, album, artwork_url, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            station["id"], station["name"], station["shortcode"], artist, title,
            str(station.get("album") or ""), str(station.get("art") or ""), recorded_at,
        ))
    return True


def get_song_history(limit: int = 50, station_id: str | None = None) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    with db_connection() as connection:
        if station_id:
            rows = connection.execute(
                "SELECT * FROM song_history WHERE station_id = ? ORDER BY id DESC LIMIT ?",
                (station_id, limit),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM song_history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(row) for row in rows]


def search_song_history(*, query: str = "", station_id: str | None = None, limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    query = query.strip()
    where = []
    params: list[Any] = []
    if station_id:
        where.append("station_id = ?")
        params.append(station_id)
    if query:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("(artist LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\' OR album LIKE ? ESCAPE '\\')")
        pattern = f"%{escaped}%"
        params.extend([pattern, pattern, pattern])
    clause = " WHERE " + " AND ".join(where) if where else ""
    with db_connection() as connection:
        total = connection.execute("SELECT COUNT(*) AS total FROM song_history" + clause, params).fetchone()["total"]
        rows = connection.execute(
            "SELECT * FROM song_history" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return [dict(row) for row in rows], int(total)


def clear_song_history() -> int:
    with db_connection() as connection:
        cursor = connection.execute("DELETE FROM song_history")
    return cursor.rowcount



def list_outputs(*, include_secrets: bool = False) -> list[dict[str, Any]]:
    with db_connection() as connection:
        rows = connection.execute(
            "SELECT id, name, method, url, output_type, transport, host, port, append_newline, content_type, payload_template, enabled, created_at, updated_at, server_config "
            "FROM outputs ORDER BY name COLLATE NOCASE"
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        config = json.loads(item.pop("server_config") or "{}")
        item.update(config if include_secrets else {k: v for k, v in config.items() if k not in {"server_password", "cadence_client_secret", "ftp_password", "wordpress_station_key", "tunein_partner_key", "iono_password", "aiir_password", "radioplayer_password", "spinitron_api_key", "smtp_password", "telegram_bot_token", "groupme_bot_id", "mastodon_access_token", "bluesky_app_password", "radiode_api_key", "radioreg_org_token", "getmeradio_token", "ga4_api_secret", "matomo_token_auth"}})
        item["password_configured"] = bool(config.get("server_password"))
        item["cadence_secret_configured"] = bool(config.get("cadence_client_secret"))
        item["ftp_password_configured"] = bool(config.get("ftp_password"))
        item["wordpress_key_configured"] = bool(config.get("wordpress_station_key"))
        item["tunein_partner_key_configured"] = bool(config.get("tunein_partner_key"))
        item["iono_password_configured"] = bool(config.get("iono_password"))
        item["aiir_password_configured"] = bool(config.get("aiir_password"))
        item["radioplayer_password_configured"] = bool(config.get("radioplayer_password"))
        item["spinitron_api_key_configured"] = bool(config.get("spinitron_api_key"))
        item["smtp_password_configured"] = bool(config.get("smtp_password"))
        item["telegram_bot_token_configured"] = bool(config.get("telegram_bot_token"))
        item["groupme_bot_id_configured"] = bool(config.get("groupme_bot_id"))
        item["mastodon_access_token_configured"] = bool(config.get("mastodon_access_token"))
        item["bluesky_app_password_configured"] = bool(config.get("bluesky_app_password"))
        item["radiode_api_key_configured"] = bool(config.get("radiode_api_key"))
        item["radioreg_org_token_configured"] = bool(config.get("radioreg_org_token"))
        item["getmeradio_token_configured"] = bool(config.get("getmeradio_token"))
        item["ga4_api_secret_configured"] = bool(config.get("ga4_api_secret"))
        item["matomo_token_auth_configured"] = bool(config.get("matomo_token_auth"))
        item["enabled"] = bool(item["enabled"])
        item["append_newline"] = bool(item["append_newline"])
        result.append(item)
    return result


def get_output(output_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT id, name, method, url, output_type, transport, host, port, append_newline, content_type, payload_template, enabled, created_at, updated_at, server_config "
            "FROM outputs WHERE id = ?", (output_id,)
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    config = json.loads(item.pop("server_config") or "{}")
    item.update(config)
    item["enabled"] = bool(item["enabled"])
    item["append_newline"] = bool(item["append_newline"])
    return item


def save_output(item: dict[str, Any]) -> dict[str, Any]:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO outputs (id, name, method, url, output_type, transport, host, port, append_newline, content_type, payload_template, enabled, server_config)
            VALUES (:id, :name, :method, :url, :output_type, :transport, :host, :port, :append_newline, :content_type, :payload_template, :enabled, :server_config)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, method=excluded.method, url=excluded.url,
                output_type=excluded.output_type, transport=excluded.transport, host=excluded.host, port=excluded.port,
                append_newline=excluded.append_newline,
                content_type=excluded.content_type, payload_template=excluded.payload_template,
                server_config=excluded.server_config,
                enabled=excluded.enabled, updated_at=CURRENT_TIMESTAMP
        """, {**item, "output_type": item.get("output_type", "custom_http"), "transport": item.get("transport", "http"), "host": item.get("host", ""), "port": item.get("port"), "append_newline": int(bool(item.get("append_newline", True))), "server_config": json.dumps({k:item.get(k) for k in ("server_username","server_password","mount","stream_id","file_path","ftp_host","ftp_port","ftp_username","ftp_password","ftp_remote_path","ftp_tls","ftp_passive","cadence_base_url","cadence_channel_id","cadence_client_id","cadence_client_secret","cadence_timezone","wordpress_station","wordpress_station_key","wordpress_timezone","tunein_station_id","tunein_partner_id","tunein_partner_key","iono_host","iono_stream_id","iono_password","aiir_station_id","aiir_password","radioplayer_rpuid","radioplayer_username","radioplayer_password","tundracast_group","spinitron_api_key","spinitron_live","smtp_host","smtp_port","smtp_username","smtp_password","smtp_from","smtp_to","smtp_security","email_subject_template","email_body_template","telegram_bot_token","telegram_chat_id","telegram_parse_mode","telegram_disable_notification","telegram_message_template","groupme_bot_id","mastodon_instance_url","mastodon_access_token","mastodon_visibility","mastodon_message_template","bluesky_pds_url","bluesky_handle","bluesky_app_password","bluesky_message_template","radiode_broadcast","radiode_api_key","radioreg_stream_id","radioreg_org_token","getmeradio_station_id","getmeradio_token","ga4_measurement_id","ga4_api_secret","ga4_client_id","matomo_url","matomo_site_id","matomo_visitor_id","matomo_token_auth","discord_include_timestamp","discord_message_template","discord_title_template","discord_description_template","discord_url_template","discord_author_template","discord_thumbnail_template","discord_footer_text","discord_embed_color","push_interval_seconds","station_id")}), "enabled": int(bool(item["enabled"]))})
    return get_output(item["id"]) or item


def delete_output(output_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute("DELETE FROM outputs WHERE id = ?", (output_id,))
    return cursor.rowcount > 0


def record_output_log(
    destination: dict[str, Any], metadata: dict[str, Any], result: dict[str, Any],
    attempted_at: str,
) -> None:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO output_logs
                (output_id, output_name, success, status_code, message, artist, title, attempted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            destination["id"], destination["name"], int(bool(result.get("success"))),
            result.get("status_code"), str(result.get("message") or "")[:500],
            str(metadata.get("artist") or "")[:300], str(metadata.get("title") or "")[:500],
            attempted_at,
        ))


def get_output_logs(limit: int = 100, output_id: str | None = None) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    with db_connection() as connection:
        if output_id:
            rows = connection.execute(
                "SELECT * FROM output_logs WHERE output_id = ? ORDER BY id DESC LIMIT ?",
                (output_id, limit),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM output_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [{**dict(row), "success": bool(row["success"])} for row in rows]


def list_rds_profiles() -> list[dict[str, Any]]:
    import json
    with db_connection() as connection:
        rows = connection.execute("SELECT * FROM rds_profiles ORDER BY station_name COLLATE NOCASE").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        item["rt_plus_enabled"] = bool(item["rt_plus_enabled"])
        item["tp"] = bool(item["tp"])
        item["ta"] = bool(item["ta"])
        item["ms"] = bool(item["ms"])
        try:
            item["af_frequencies"] = json.loads(item["af_frequencies"])
        except (TypeError, ValueError):
            item["af_frequencies"] = []
        result.append(item)
    return result


def get_rds_profile(station_id: str) -> dict[str, Any] | None:
    return next((item for item in list_rds_profiles() if item["station_id"] == station_id), None)


def save_rds_profile(item: dict[str, Any]) -> dict[str, Any]:
    import json
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO rds_profiles
                (station_id, station_name, region, pi_code, ps_name, pty_code, radio_text,
                 rt_plus_enabled, tp, ta, ms, af_frequencies, enabled)
            VALUES
                (:station_id, :station_name, :region, :pi_code, :ps_name, :pty_code, :radio_text,
                 :rt_plus_enabled, :tp, :ta, :ms, :af_frequencies, :enabled)
            ON CONFLICT(station_id) DO UPDATE SET
                station_name=excluded.station_name, region=excluded.region,
                pi_code=excluded.pi_code, ps_name=excluded.ps_name, pty_code=excluded.pty_code,
                radio_text=excluded.radio_text, rt_plus_enabled=excluded.rt_plus_enabled,
                tp=excluded.tp, ta=excluded.ta, ms=excluded.ms,
                af_frequencies=excluded.af_frequencies, enabled=excluded.enabled,
                updated_at=CURRENT_TIMESTAMP
        """, {**item, "af_frequencies": json.dumps(item.get("af_frequencies", [])),
              "enabled": int(bool(item["enabled"])), "rt_plus_enabled": int(bool(item["rt_plus_enabled"])),
              "tp": int(bool(item["tp"])), "ta": int(bool(item["ta"])), "ms": int(bool(item["ms"]))})
    return get_rds_profile(item["station_id"]) or item


def delete_rds_profile(station_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute("DELETE FROM rds_profiles WHERE station_id = ?", (station_id,))
    return cursor.rowcount > 0


def list_scheduled_messages() -> list[dict[str, Any]]:
    with db_connection() as connection:
        rows = connection.execute(
            "SELECT * FROM scheduled_messages ORDER BY starts_at ASC, name COLLATE NOCASE"
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["recurrence_days"] = json.loads(item.pop("recurrence_days_json", "[]") or "[]")
        item["enabled"] = bool(item["enabled"])
        result.append(item)
    return result


def get_scheduled_message(message_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT * FROM scheduled_messages WHERE id = ?", (message_id,)
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["recurrence_days"] = json.loads(item.pop("recurrence_days_json", "[]") or "[]")
    item["enabled"] = bool(item["enabled"])
    return item


def save_scheduled_message(item: dict[str, Any]) -> dict[str, Any]:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO scheduled_messages
                (id, name, station_id, artist, title, album, artwork_url,
                 starts_at, ends_at, recurrence_days_json, recurrence_timezone, enabled)
            VALUES
                (:id, :name, :station_id, :artist, :title, :album, :artwork_url,
                 :starts_at, :ends_at, :recurrence_days_json, :recurrence_timezone, :enabled)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, station_id=excluded.station_id,
                artist=excluded.artist, title=excluded.title, album=excluded.album,
                artwork_url=excluded.artwork_url, starts_at=excluded.starts_at,
                ends_at=excluded.ends_at, recurrence_days_json=excluded.recurrence_days_json,
                recurrence_timezone=excluded.recurrence_timezone, enabled=excluded.enabled,
                updated_at=CURRENT_TIMESTAMP
        """, {**item, "recurrence_days_json": json.dumps(sorted(set(item.get("recurrence_days", [])))),
              "recurrence_timezone": item.get("recurrence_timezone", "UTC"),
              "enabled": int(bool(item["enabled"]))})
    return get_scheduled_message(item["id"]) or item


def delete_scheduled_message(message_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute(
            "DELETE FROM scheduled_messages WHERE id = ?", (message_id,)
        )
    return cursor.rowcount > 0


def _scheduled_message_is_active(item: dict[str, Any], now_utc: Any) -> bool:
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        zone = ZoneInfo(item.get("recurrence_timezone") or "UTC")
        starts = datetime.fromisoformat(item["starts_at"]).astimezone(zone)
        ends = datetime.fromisoformat(item["ends_at"]).astimezone(zone)
        current = now_utc.astimezone(zone)
        if not starts.date() <= current.date() <= ends.date():
            return False
        days = item.get("recurrence_days") or []
        if not days:
            return starts <= current < ends
        start_time = starts.timetz().replace(tzinfo=None)
        end_time = ends.timetz().replace(tzinfo=None)
        current_time = current.timetz().replace(tzinfo=None)
        if end_time > start_time:
            return current.weekday() in days and start_time <= current_time < end_time
        if current_time >= start_time:
            return current.weekday() in days
        previous_day = (current.weekday() - 1) % 7
        return current_time < end_time and previous_day in days
    except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
        return False


def get_active_scheduled_message(station_id: str, now: str) -> dict[str, Any] | None:
    from datetime import datetime, timezone
    try:
        now_utc = datetime.fromisoformat(now)
        if now_utc.tzinfo is None or now_utc.utcoffset() is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now_utc = now_utc.astimezone(timezone.utc)
    except ValueError:
        return None
    with db_connection() as connection:
        rows = connection.execute("""
            SELECT * FROM scheduled_messages
            WHERE enabled = 1 AND station_id IN (?, '*')
            ORDER BY CASE WHEN station_id = ? THEN 0 ELSE 1 END, starts_at DESC
        """, (station_id, station_id)).fetchall()
    for row in rows:
        item = dict(row)
        item["recurrence_days"] = json.loads(item.pop("recurrence_days_json", "[]") or "[]")
        item["enabled"] = bool(item["enabled"])
        if _scheduled_message_is_active(item, now_utc):
            return item
    return None


def list_live_overrides() -> list[dict[str, Any]]:
    with db_connection() as connection:
        rows = connection.execute(
            "SELECT * FROM live_overrides ORDER BY station_id COLLATE NOCASE"
        ).fetchall()
    return [{**dict(row), "enabled": bool(row["enabled"])} for row in rows]


def get_live_override(override_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT * FROM live_overrides WHERE id = ?", (override_id,)
        ).fetchone()
    return {**dict(row), "enabled": bool(row["enabled"])} if row else None


def save_live_override(item: dict[str, Any]) -> dict[str, Any]:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO live_overrides
                (id, name, station_id, artist, title, album, artwork_url, expires_at, enabled)
            VALUES
                (:id, :name, :station_id, :artist, :title, :album, :artwork_url, :expires_at, :enabled)
            ON CONFLICT(station_id) DO UPDATE SET
                id=excluded.id, name=excluded.name, artist=excluded.artist,
                title=excluded.title, album=excluded.album, artwork_url=excluded.artwork_url,
                expires_at=excluded.expires_at, enabled=excluded.enabled,
                updated_at=CURRENT_TIMESTAMP
        """, {**item, "enabled": int(bool(item["enabled"]))})
    return get_live_override(item["id"]) or item


def delete_live_override(override_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute(
            "DELETE FROM live_overrides WHERE id = ?", (override_id,)
        )
    return cursor.rowcount > 0


def get_active_live_override(station_id: str, now: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute("""
            SELECT * FROM live_overrides
            WHERE enabled = 1 AND station_id IN (?, '*')
              AND (expires_at IS NULL OR expires_at = '' OR expires_at > ?)
            ORDER BY CASE WHEN station_id = ? THEN 0 ELSE 1 END
            LIMIT 1
        """, (station_id, now, station_id)).fetchone()
    return {**dict(row), "enabled": bool(row["enabled"])} if row else None



def list_merge_profiles() -> list[dict[str, Any]]:
    import json
    with db_connection() as connection:
        rows = connection.execute(
            "SELECT station_id, source_ids_json, priorities_json, fallback_json, updated_at FROM merge_profiles ORDER BY station_id"
        ).fetchall()
    return [{
        "station_id": row["station_id"],
        "source_ids": json.loads(row["source_ids_json"]),
        "priorities": json.loads(row["priorities_json"]),
        "fallback": json.loads(row["fallback_json"]),
        "updated_at": row["updated_at"],
    } for row in rows]


def get_merge_profile(station_id: str) -> dict[str, Any] | None:
    import json
    with db_connection() as connection:
        row = connection.execute(
            "SELECT station_id, source_ids_json, priorities_json, fallback_json, updated_at FROM merge_profiles WHERE station_id = ?",
            (station_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "station_id": row["station_id"],
        "source_ids": json.loads(row["source_ids_json"]),
        "priorities": json.loads(row["priorities_json"]),
        "fallback": json.loads(row["fallback_json"]),
        "updated_at": row["updated_at"],
    }


def save_merge_profile(item: dict[str, Any]) -> dict[str, Any]:
    import json
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO merge_profiles (station_id, source_ids_json, priorities_json, fallback_json)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(station_id) DO UPDATE SET
                source_ids_json=excluded.source_ids_json,
                priorities_json=excluded.priorities_json,
                fallback_json=excluded.fallback_json,
                updated_at=CURRENT_TIMESTAMP
        """, (
            item["station_id"],
            json.dumps(item.get("source_ids", []), separators=(",", ":")),
            json.dumps(item.get("priorities", {}), separators=(",", ":")),
            json.dumps(item.get("fallback", {}), separators=(",", ":")),
        ))
    return get_merge_profile(item["station_id"]) or item


def list_data_rules(station_id: str | None = None) -> list[dict[str, Any]]:
    with db_connection() as connection:
        if station_id is None:
            rows = connection.execute("SELECT * FROM data_rules ORDER BY priority, name COLLATE NOCASE").fetchall()
        else:
            rows = connection.execute("SELECT * FROM data_rules WHERE station_id IN (?, '*') ORDER BY priority, name COLLATE NOCASE", (station_id,)).fetchall()
    return [{**dict(row), "enabled": bool(row["enabled"])} for row in rows]


def get_data_rule(rule_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute("SELECT * FROM data_rules WHERE id = ?", (rule_id,)).fetchone()
    return {**dict(row), "enabled": bool(row["enabled"])} if row else None


def save_data_rule(item: dict[str, Any]) -> dict[str, Any]:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO data_rules (id, station_id, name, field, action, find_text, replace_text, value, max_length, priority, enabled)
            VALUES (:id, :station_id, :name, :field, :action, :find_text, :replace_text, :value, :max_length, :priority, :enabled)
            ON CONFLICT(id) DO UPDATE SET station_id=excluded.station_id, name=excluded.name,
                field=excluded.field, action=excluded.action, find_text=excluded.find_text,
                replace_text=excluded.replace_text, value=excluded.value, max_length=excluded.max_length,
                priority=excluded.priority, enabled=excluded.enabled, updated_at=CURRENT_TIMESTAMP
        """, {**item, "enabled": int(bool(item["enabled"]))})
    return get_data_rule(item["id"]) or item


def delete_data_rule(rule_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute("DELETE FROM data_rules WHERE id = ?", (rule_id,))
    return cursor.rowcount > 0



def list_input_schedules(station_id: str | None = None) -> list[dict[str, Any]]:
    import json
    with db_connection() as connection:
        if station_id:
            rows = connection.execute(
                "SELECT * FROM input_schedules WHERE station_id = ? ORDER BY priority, id",
                (station_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT * FROM input_schedules ORDER BY station_id, priority, id"
            ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["days"] = json.loads(item.pop("days_json"))
        item["included_dates"] = json.loads(item.pop("included_dates_json", "[]"))
        item["excluded_dates"] = json.loads(item.pop("excluded_dates_json", "[]"))
        item["enabled"] = bool(item["enabled"])
        result.append(item)
    return result


def get_input_schedule(schedule_id: str) -> dict[str, Any] | None:
    return next((item for item in list_input_schedules() if item["id"] == schedule_id), None)


def save_input_schedule(item: dict[str, Any]) -> dict[str, Any]:
    import json
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO input_schedules
                (id, station_id, input_id, days_json, included_dates_json, excluded_dates_json,
                 start_time, end_time, timezone, priority, enabled)
            VALUES
                (:id, :station_id, :input_id, :days_json, :included_dates_json, :excluded_dates_json,
                 :start_time, :end_time, :timezone, :priority, :enabled)
            ON CONFLICT(id) DO UPDATE SET
                station_id=excluded.station_id, input_id=excluded.input_id,
                days_json=excluded.days_json, included_dates_json=excluded.included_dates_json,
                excluded_dates_json=excluded.excluded_dates_json, start_time=excluded.start_time,
                end_time=excluded.end_time, timezone=excluded.timezone,
                priority=excluded.priority, enabled=excluded.enabled,
                updated_at=CURRENT_TIMESTAMP
        """, {
            **item,
            "days_json": json.dumps(sorted(set(item.get("days", [])))),
            "included_dates_json": json.dumps(sorted(set(item.get("included_dates", [])))),
            "excluded_dates_json": json.dumps(sorted(set(item.get("excluded_dates", [])))),
            "enabled": int(bool(item["enabled"])),
        })
    return get_input_schedule(item["id"]) or item


def delete_input_schedule(schedule_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute("DELETE FROM input_schedules WHERE id = ?", (schedule_id,))
    return cursor.rowcount > 0


def list_rds_outputs() -> list[dict[str, Any]]:
    with db_connection() as connection:
        rows = connection.execute("SELECT * FROM rds_outputs ORDER BY name COLLATE NOCASE").fetchall()
    return [{**dict(row), "enabled": bool(row["enabled"])} for row in rows]


def get_rds_output(output_id: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute("SELECT * FROM rds_outputs WHERE id = ?", (output_id,)).fetchone()
    return {**dict(row), "enabled": bool(row["enabled"])} if row else None


def save_rds_output(item: dict[str, Any]) -> dict[str, Any]:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO rds_outputs
                (id, name, station_id, protocol, encoder_profile, fm_core, connection_type, transport, host, port,
                 serial_port, baud_rate, site_address, encoder_address, enabled)
            VALUES
                (:id, :name, :station_id, :protocol, :encoder_profile, :fm_core, :connection_type, :transport, :host, :port,
                 :serial_port, :baud_rate, :site_address, :encoder_address, :enabled)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, station_id=excluded.station_id, protocol=excluded.protocol,
                encoder_profile=excluded.encoder_profile, fm_core=excluded.fm_core,
                connection_type=excluded.connection_type, transport=excluded.transport,
                host=excluded.host, port=excluded.port, serial_port=excluded.serial_port,
                baud_rate=excluded.baud_rate, site_address=excluded.site_address,
                encoder_address=excluded.encoder_address, enabled=excluded.enabled,
                updated_at=CURRENT_TIMESTAMP
        """, {**item, "encoder_profile": item.get("encoder_profile", "uecp_rds_encoders"), "fm_core": item.get("fm_core", "fm1"), "enabled": int(bool(item["enabled"]))})
    return get_rds_output(item["id"]) or item


def delete_rds_output(output_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute("DELETE FROM rds_outputs WHERE id = ?", (output_id,))
    return cursor.rowcount > 0



def list_artwork_entries() -> list[dict[str, Any]]:
    with db_connection() as connection:
        rows = connection.execute(
            "SELECT * FROM artwork_library ORDER BY priority, name COLLATE NOCASE"
        ).fetchall()
    return [{
        **dict(row),
        "enabled": bool(row["enabled"]),
        "replace_existing": bool(row["replace_existing"]),
    } for row in rows]


def get_artwork_entry(entry_id: str) -> dict[str, Any] | None:
    return next((item for item in list_artwork_entries() if item["id"] == entry_id), None)


def save_artwork_entry(item: dict[str, Any]) -> dict[str, Any]:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO artwork_library
                (id, name, station_id, artist_match, album_match, match_type,
                 artwork_url, priority, replace_existing, enabled)
            VALUES
                (:id, :name, :station_id, :artist_match, :album_match, :match_type,
                 :artwork_url, :priority, :replace_existing, :enabled)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, station_id=excluded.station_id,
                artist_match=excluded.artist_match, album_match=excluded.album_match,
                match_type=excluded.match_type, artwork_url=excluded.artwork_url,
                priority=excluded.priority, replace_existing=excluded.replace_existing,
                enabled=excluded.enabled, updated_at=CURRENT_TIMESTAMP
        """, {
            **item,
            "replace_existing": int(bool(item.get("replace_existing"))),
            "enabled": int(bool(item["enabled"])),
        })
    return get_artwork_entry(item["id"]) or item


def delete_artwork_entry(entry_id: str) -> bool:
    with db_connection() as connection:
        cursor = connection.execute("DELETE FROM artwork_library WHERE id = ?", (entry_id,))
    return cursor.rowcount > 0



def get_artwork_cache(cache_key: str) -> dict[str, Any] | None:
    with db_connection() as connection:
        row = connection.execute(
            "SELECT cache_key, artist, title, artwork_url, expires_at, source FROM artwork_lookup_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    return dict(row) if row else None


def save_artwork_cache(item: dict[str, Any]) -> None:
    with db_connection() as connection:
        connection.execute("""
            INSERT INTO artwork_lookup_cache (cache_key, artist, title, artwork_url, expires_at, source)
            VALUES (:cache_key, :artist, :title, :artwork_url, :expires_at, :source)
            ON CONFLICT(cache_key) DO UPDATE SET
                artist=excluded.artist, title=excluded.title,
                artwork_url=excluded.artwork_url, expires_at=excluded.expires_at,
                source=excluded.source, updated_at=CURRENT_TIMESTAMP
        """, item)
