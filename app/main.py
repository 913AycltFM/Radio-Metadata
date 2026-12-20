from __future__ import annotations

import asyncio
import csv
import codecs
import io
import logging
import os
import re
import json
import xml.etree.ElementTree as ET
import subprocess
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Any, Literal
import hashlib
import hmac
import secrets
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Query, Response, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator
from urllib.parse import parse_qs, urlsplit

from app.output_registry import OUTPUT_PROFILE_TYPES, RDS_OUTPUT_PROFILE_TYPES
from app.outputs import DEFAULT_TEMPLATE, check_streaming_server, check_npr_cadence, check_file_destination, check_ftp_destination, deliver_output
from app.metadata.merge import merge_metadata, MERGE_FIELDS
from app.metadata.rules import apply_data_rules, RULE_FIELDS, RULE_ACTIONS
from app.version import __version__

from app.database import (
    delete_input, get_song_history, search_song_history, clear_song_history, initialize_database, list_inputs, get_input,
    record_now_playing, save_input, get_webhook_input, get_radioboss_input, get_mairlist_input, get_megaseg_input, get_nextkast_input, get_zenon_input,
    delete_output, get_output, list_outputs, save_output,
    get_output_logs, record_output_log, list_rds_profiles, get_rds_profile, save_rds_profile, delete_rds_profile,
    list_scheduled_messages, get_scheduled_message, save_scheduled_message,
    delete_scheduled_message, get_active_scheduled_message,
    list_live_overrides, get_live_override, save_live_override,
    delete_live_override, get_active_live_override,
    list_merge_profiles, get_merge_profile, save_merge_profile,
    list_data_rules, get_data_rule, save_data_rule, delete_data_rule,
    list_input_schedules, get_input_schedule, save_input_schedule, delete_input_schedule,
    get_application_settings, save_application_settings, get_station_artwork_settings, save_station_artwork_settings,
    list_rds_outputs, get_rds_output, save_rds_output, delete_rds_output,
    list_artwork_entries, get_artwork_entry, save_artwork_entry, delete_artwork_entry, database_path,
)
from app.metadata.scheduling import resolve_input_schedule
from app.metadata.artwork import apply_artwork, preview_artwork
from app.metadata.artwork_lookup import lookup_artwork
from app.inputs.acrcloud import recognize_stream
from app.inputs.westwoodone import parse_westwoodone_datagram
from app.auth import admin_exists, create_admin, create_session, delete_session, session_username, verify_admin
from app.rds.drivers import get_rds_driver
from app.rds.rtplus import build_rtplus_preview


ROOT = Path(__file__).resolve().parent.parent
ARTWORK_DIR = database_path().parent / "artwork"
ARTWORK_UPLOAD_MAX_BYTES = 8 * 1024 * 1024
poll_task: asyncio.Task | None = None
poll_lock = asyncio.Lock()
latest_stations: list[dict[str, Any]] = []
last_polled: dict[str, float] = {}
last_scheduled_state: dict[str, str | None] = {}
last_live_override_state: dict[str, str | None] = {}
last_input_schedule_state: dict[str, str | None] = {}
last_rds_sequence: dict[str, int] = {}
rds_output_locks: dict[str, asyncio.Lock] = {}
pending_output_metadata: dict[str, dict[str, Any]] = {}
last_output_push_at: dict[str, float] = {}
background_dispatch_tasks: set[asyncio.Task] = set()
logger = logging.getLogger("radio_metadata.outputs")
UPDATE_STATUS_FILE = Path(os.getenv("RADIO_METADATA_UPDATE_STATUS", "/var/lib/radio-metadata/update-status.json"))
GITHUB_REPO = "913AycltFM/radio-metadata"
update_lock = asyncio.Lock()


class AuthCredentials(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=12, max_length=256)

    @field_validator('username')
    @classmethod
    def validate_username(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r'[A-Za-z0-9_.-]{3,64}', value):
            raise ValueError('Username may contain letters, numbers, dots, underscores, and hyphens.')
        return value

class ApplicationSettingsUpdate(BaseModel):
    default_poll_interval_seconds: int | None = Field(default=None, ge=1, le=300)
    dashboard_refresh_seconds: int | None = Field(default=None, ge=10, le=300)
    artwork_fallback_url: str | None = Field(default=None, max_length=2048)
    artwork_provider_order: list[Literal["itunes", "deezer"]] | None = None

    @field_validator("artwork_fallback_url")
    @classmethod
    def validate_artwork_fallback_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        value = value.strip()
        if not value:
            return ""
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Fallback artwork URL must be a valid HTTPS URL without embedded credentials.")
        return value

    @field_validator("artwork_provider_order")
    @classmethod
    def validate_artwork_provider_order(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        if len(value) != 2 or set(value) != {"itunes", "deezer"}:
            raise ValueError("Choose each artwork provider exactly once.")
        return value


class StationArtworkSettingsUpdate(BaseModel):
    fallback_url: str | None = Field(default=None, max_length=2048)
    provider_order: list[Literal["itunes", "deezer"]] | None = None

    @field_validator("provider_order")
    @classmethod
    def validate_provider_order(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and (len(value) != 2 or set(value) != {"itunes", "deezer"}):
            raise ValueError("Choose each artwork provider exactly once.")
        return value


class LetsEncryptRequest(BaseModel):
    domain: str = Field(min_length=4, max_length=253)
    email: str = Field(min_length=6, max_length=254)

    @field_validator("domain")
    @classmethod
    def validate_domain(cls, value: str) -> str:
        value = value.strip().lower().rstrip(".")
        if not re.fullmatch(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value):
            raise ValueError("Enter a valid public domain name, such as metadata.example.com.")
        return value

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            raise ValueError("Enter a valid email address.")
        return value


class InputCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    input_type: Literal["azuracast", "webhook", "http", "rss", "tcp", "file", "stationplaylist", "aeron", "bsiopx", "acrcloud", "icecast", "radiodj", "radioboss", "mairlist", "megaseg", "myriadocp", "myriadocp_tcp", "nextkast", "nprcomposer", "nprmetapub", "spinitron", "omniplayer", "openweather", "otsav", "playitlive", "playoutone", "skylla", "playoutone_standard", "proppfrexx", "rcszetta", "rcsnexgen", "rivendell", "sambroadcaster", "scottstudio", "simian", "zararadio", "zenon", "zenofm", "wideorbit", "xdevel", "audiovault", "axeltech", "dalet51e", "encodad", "djb", "imediatech", "jazler", "virtualdj", "breakawaycd", "nowplaying2", "westwoodone", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud", "vendor_profile"] = "azuracast"
    base_url: HttpUrl | None = None
    request_method: Literal["GET", "POST"] = "GET"
    response_format: Literal["json", "xml"] = "json"
    auth_type: Literal["none", "bearer", "basic"] = "none"
    auth_token: str = Field(default="", max_length=2048)
    auth_username: str = Field(default="", max_length=300)
    auth_password: str = Field(default="", max_length=2048)
    custom_headers: dict[str, str] = Field(default_factory=dict)
    tcp_host: str = Field(default="", max_length=253)
    tcp_port: int | None = Field(default=None, ge=1, le=65535)
    audiovault_host: str = Field(default="", max_length=253)
    audiovault_port: int = Field(default=4321, ge=1, le=65535)
    audiovault_version: Literal["9.2", "10+"] = "10+"
    file_path: str = Field(default="", max_length=2048)
    sambroadcaster_path: str = Field(default="", max_length=2048)
    simian_path: str = Field(default="", max_length=2048)
    zararadio_path: str = Field(default="", max_length=2048)
    zararadio_format: Literal["id3", "title-artist", "artist-title"] = "id3"
    zararadio_separator: str = Field(default=" - ", min_length=1, max_length=30)
    zenon_item_path: str = Field(default=".", min_length=1, max_length=500)
    zenofm_mount_point: str = Field(default="", max_length=120)
    wideorbit_mode: Literal["file", "tcp"] = "file"
    wideorbit_nowplaying_path: str = Field(default="", max_length=2048)
    wideorbit_upcoming_path: str = Field(default="", max_length=2048)
    wideorbit_nowplaying_port: int = Field(default=12345, ge=1024, le=65535)
    wideorbit_upcoming_port: int | None = Field(default=12346, ge=1024, le=65535)
    scottstudio_port: int = Field(default=5005, ge=1024, le=65535)
    westwoodone_port: int = Field(default=54574, ge=1024, le=65535)
    westwoodone_format: Literal["auto", "dps", "delimited"] = "auto"
    westwoodone_delimiter: Literal[",", ";", "\\t", "|"] = ","
    westwoodone_mapping: dict[str, int] = Field(default_factory=lambda: {"title": 0, "artist": 1, "duration": 2})
    westwoodone_dps_pattern: str = Field(default=r"DPS=\s*(?P<title>.*?)\s+by\s+(?P<artist>.+)", max_length=1000)
    xdevel_protocol: Literal["tcp", "udp"] = "tcp"
    xdevel_port: int = Field(default=3603, ge=1024, le=65535)
    xdevel_separator: str = Field(default=" - ", min_length=1, max_length=30)
    xdevel_framing: Literal["newline", "null", "connection_close"] = "newline"
    djb_format: Literal["titlegyor", "nowplay"] = "titlegyor"
    file_format: Literal["json", "xml"] = "json"
    field_mapping: dict[str, str] = Field(default_factory=lambda: {"artist":"artist","title":"title","album":"album","art":"artwork_url"})
    acrcloud_host: str = Field(default="", max_length=253)
    acrcloud_access_key: str = Field(default="", max_length=512)
    acrcloud_access_secret: str = Field(default="", max_length=512)
    acrcloud_sample_seconds: int = Field(default=10, ge=8, le=15)
    audio_url: HttpUrl | None = None
    icecast_mountpoint: str = Field(default="", max_length=255)
    radiodj_separator: str = Field(default=" - ", min_length=1, max_length=30)
    playitlive_path: str = Field(default="", max_length=2048)
    playitlive_separator: str = Field(default="|||", min_length=1, max_length=30)
    playoutone_port: int = Field(default=3601, ge=1024, le=65535)
    skylla_port: int = Field(default=3605, ge=1024, le=65535)
    skylla_mapping: dict[str, str] = Field(default_factory=lambda: {"artist": "", "title": ""})
    mqtt_host: str = Field(default="", max_length=253)
    mqtt_port: int = Field(default=1883, ge=1, le=65535)
    mqtt_topic: str = Field(default="", min_length=1, max_length=512)
    mqtt_username: str = Field(default="", max_length=300)
    mqtt_password: str = Field(default="", max_length=2048)
    mqtt_tls: bool = False
    mqtt_qos: int = Field(default=0, ge=0, le=2)
    mqtt_mapping: dict[str, str] = Field(default_factory=lambda: {"artist":"artist","title":"title","album":"album","art":"artwork_url","duration":"duration","asset_type":"asset_type","dj":"dj","next_title":"next_title"})
    bsiopx_path: str = Field(default="", max_length=2048)
    bsiopx_mapping: dict[str, str] = Field(default_factory=lambda: {"artist":"artist","title":"title","album":"album","duration":"duration","art":"art","asset_type":"type","dj":"dj","next_title":"next_title"})
    megaseg_tcp_port: int = Field(default=9001, ge=1024, le=65535)
    myriadocp_tcp_port: int = Field(default=3604, ge=1024, le=65535)
    rcszetta_port: int = Field(default=3602, ge=1024, le=65535)
    rcsnexgen_port: int = Field(default=3606, ge=1024, le=65535)
    rcsnexgen_mapping: dict[str, str] = Field(default_factory=lambda: {"title":"Title","artist":"Artist","duration":"LengthInSeconds","asset_type":"SongCategory"})
    rivendell_host: str = Field(default="", max_length=253)
    rivendell_port: int = Field(default=34289, ge=1, le=65535)
    rivendell_extended: bool = False
    playoutone_mapping: dict[str, str] = Field(default_factory=lambda: {"artist":"artist","title":"title","album":"album","duration":"duration","art":"art","asset_type":"type","dj":"dj","next_title":"next_title"})
    playoutone_standard_path: str = Field(default="", max_length=2048)
    playoutone_standard_separator: str = Field(default="|||", min_length=1, max_length=30)
    proppfrexx_path: str = Field(default="", max_length=2048)
    proppfrexx_separator: str = Field(default="|||", min_length=1, max_length=30)
    station_shortcode: str = Field(default="", max_length=120)
    station_id: str = Field(default="", max_length=120)
    metapub_service_id: str = Field(default="streams", max_length=80)
    metapub_api_key: str = Field(default="", max_length=512)
    spinitron_api_key: str = Field(default="", max_length=512)
    metapub_timezone: str = Field(default="America/Chicago", max_length=80)
    weather_api_key: str = Field(default="", max_length=512)
    weather_location: str = Field(default="", max_length=160)
    weather_latitude: float | None = Field(default=None, ge=-90, le=90)
    weather_longitude: float | None = Field(default=None, ge=-180, le=180)
    weather_units: Literal["standard", "metric", "imperial"] = "imperial"
    weather_language: str = Field(default="en", min_length=2, max_length=16)
    otsav_path: str = Field(default="", max_length=2048)
    otsav_format: Literal["auto", "csv", "txt"] = "auto"
    otsav_csv_has_header: bool = True
    otsav_csv_delimiter: Literal[",", ";", "\t", "|"] = ","
    otsav_csv_mapping: dict[str, str] = Field(default_factory=lambda: {"artist":"artist", "title":"title"})
    otsav_text_pattern: str = Field(default="", max_length=1000)
    otsav_timezone: str = Field(default="UTC", min_length=1, max_length=100)
    enabled: bool = True
    vendor_profile: Literal["arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"] | None = None
    vendor_transport: Literal["file", "http", "tcp"] = "file"
    poll_interval_seconds: int = Field(default=15, ge=1, le=300)

    @model_validator(mode="after")
    def validate_connector(self) -> "InputCreate":
        vendor_profile_by_type = {
            "arrakis_apex": "arrakis_apex",
            "dalet_galaxy": "dalet_galaxy",
            "genesys": "genesys",
            "iautomate_radio": "iautomate_radio",
            "live365": "live365",
            "radio_cloud": "radio_cloud",
        }
        if self.input_type in vendor_profile_by_type:
            self.vendor_profile = vendor_profile_by_type[self.input_type]
        if self.input_type == "arrakis_apex":
            # Arrakis documents its Format 4 NowPlaying XML structure for
            # automation streaming metadata. Keep this profile on that
            # documented file format instead of a guessed generic transport.
            self.vendor_transport = "file"
            self.file_format = "xml"
            self.field_mapping = {
                "artist": "NowPlaying/Current/Artist",
                "title": "NowPlaying/Current/Title",
                "album": "NowPlaying/Current/Album",
                "duration": "NowPlaying/Current/Duration",
                "asset_type": "NowPlaying/Current/Category",
            }
        if self.input_type == "vendor_profile" or self.input_type in vendor_profile_by_type:
            if not self.vendor_profile:
                raise ValueError("Choose the vendor system for this configurable integration.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","listeners","next_title"}
            if set(self.field_mapping)-allowed or not self.field_mapping.get("title"):
                raise ValueError("Map a Title field and use only supported metadata fields.")
            if self.vendor_transport == "file":
                if not self.file_path.strip() or not Path(self.file_path).is_absolute():
                    raise ValueError("Enter an absolute path to the vendor-generated JSON or XML metadata file.")
                if self.file_format not in {"json", "xml"}:
                    raise ValueError("Choose JSON or XML for the vendor metadata file.")
            elif self.vendor_transport == "http":
                if self.base_url is None or self.base_url.scheme not in {"http", "https"}:
                    raise ValueError("Enter the vendor's documented HTTP or HTTPS metadata URL.")
            elif self.vendor_transport == "tcp":
                if not self.tcp_host.strip() or self.tcp_port is None:
                    raise ValueError("Enter the host and port of the vendor's documented TCP metadata service.")
        elif self.input_type == "azuracast":
            if self.base_url is None or not self.station_shortcode.strip():
                raise ValueError("AzuraCast inputs require a server URL and station shortcode.")
        elif self.input_type == "virtualdj":
            if not self.file_path.strip() or not Path(self.file_path).is_absolute():
                raise ValueError("VirtualDJ requires an absolute path to its Track History M3U file.")
        elif self.input_type == "nowplaying2":
            if not self.file_path.strip() or not Path(self.file_path).is_absolute():
                raise ValueError("NowPlaying2 requires an absolute path to its now-playing JSON file.")
            if self.file_format != "json":
                raise ValueError("NowPlaying2 requires the JSON File Output format.")
            if self.field_mapping == {"artist":"artist","title":"title","album":"album","art":"artwork_url"}:
                self.field_mapping = {"artist":"artist","title":"title","album":"album","art":"artworkUrl","duration":"duration"}
        elif self.input_type == "spinitron":
            if not self.spinitron_api_key.strip():
                raise ValueError("Spinitron requires the station API key from Admin → Automation & API.")
            if self.poll_interval_seconds < 30:
                raise ValueError("Spinitron polling must be at least 30 seconds; cache spins data between requests.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Spinitron requires a destination station ID using letters, numbers, dots, underscores, or hyphens.")
        elif self.input_type == "nprmetapub":
            fqdn = self.station_shortcode.strip().lower()
            if not re.fullmatch(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", fqdn) or ".." in fqdn:
                raise ValueError("NPR PRSS MetaPub requires the FQDN from the MetaPub Service Information (SI) document.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", self.metapub_service_id.strip()):
                raise ValueError("Enter a valid MetaPub service ID from the Service Information (SI) document.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Enter the destination station ID used by Radio Metadata outputs.")
            if self.base_url is None or self.base_url.scheme != "https" or self.base_url.host not in {"contentdepot.prss.org"}:
                raise ValueError("MetaPub URL must use an approved HTTPS RadioDNS PRSS host.")
            try:
                ZoneInfo(self.metapub_timezone.strip())
            except ZoneInfoNotFoundError as exc:
                raise ValueError("Enter a valid IANA timezone, such as America/Chicago.") from exc
        elif self.input_type == "otsav":
            if not self.otsav_path.strip() or not Path(self.otsav_path).is_absolute():
                raise ValueError("OtsAV requires an absolute path to its play-log file or log directory.")
            if self.otsav_format == "txt":
                if not self.otsav_text_pattern.strip():
                    raise ValueError("OtsAV TXT mode requires a regular expression with named artist and title groups.")
                try:
                    compiled = re.compile(self.otsav_text_pattern)
                except re.error as exc:
                    raise ValueError("OtsAV TXT pattern is not a valid regular expression.") from exc
                if not {"artist", "title"}.issubset(compiled.groupindex):
                    raise ValueError("OtsAV TXT pattern must define named groups (?P<artist>...) and (?P<title>...).")
            try:
                ZoneInfo(self.otsav_timezone.strip())
            except ZoneInfoNotFoundError as exc:
                raise ValueError("Enter a valid IANA timezone for OtsAV log timestamps, such as America/Chicago.") from exc
            if not {"artist", "title"}.issubset(self.otsav_csv_mapping):
                raise ValueError("OtsAV CSV mapping must define artist and title fields.")
            if any(not str(value).strip() for value in self.otsav_csv_mapping.values()):
                raise ValueError("OtsAV CSV mapping values cannot be empty.")
        elif self.input_type == "openweather":
            if not self.weather_location.strip():
                raise ValueError("Enter a station/location name for this weather source.")
            if self.weather_latitude is None or self.weather_longitude is None:
                raise ValueError("OpenWeather requires latitude and longitude coordinates.")
            if self.base_url is not None and (self.base_url.scheme != "https" or self.base_url.host != "api.openweathermap.org"):
                raise ValueError("OpenWeather must use the official HTTPS api.openweathermap.org host.")
            if not re.fullmatch(r"[a-z]{2,3}(?:_[A-Z]{2})?", self.weather_language.strip()):
                raise ValueError("Enter a valid OpenWeather language code, such as en.")
        elif self.input_type == "nprcomposer":
            if not re.fullmatch(r"[A-Fa-f0-9]{24}", self.station_shortcode.strip()):
                raise ValueError("NPR Composer 2 requires the 24-character hexadecimal UCS / widget ID.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("NPR Composer 2 requires a destination station ID using letters, numbers, dots, underscores, or hyphens.")
        elif self.input_type == "acrcloud":
            if self.audio_url is None or self.audio_url.scheme not in {"http", "https"}:
                raise ValueError("ACRCloud inputs require an HTTP or HTTPS audio stream URL.")
            if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", self.acrcloud_host.strip()) or "." not in self.acrcloud_host:
                raise ValueError("Enter the ACRCloud project host name, without https:// or a path.")
            if bool(self.acrcloud_access_key.strip()) != bool(self.acrcloud_access_secret.strip()):
                raise ValueError("Enter both ACRCloud credentials, or leave both blank to keep saved credentials when editing.")
            if self.poll_interval_seconds < 30:
                raise ValueError("ACRCloud polling must be at least 30 seconds to limit recognition requests.")
        elif self.input_type == "radiodj":
            if not self.file_path.strip() or not Path(self.file_path).is_absolute():
                raise ValueError("RadioDJ inputs require an absolute path to the Now Playing Info plugin text-export file.")
            if "\n" in self.radiodj_separator or "\r" in self.radiodj_separator:
                raise ValueError("RadioDJ artist/title separator cannot contain a line break.")
        elif self.input_type == "playitlive":
            if not self.playitlive_path.strip() or not Path(self.playitlive_path).is_absolute():
                raise ValueError("PlayIt Live requires an absolute path to its Now Playing text file.")
            if "\n" in self.playitlive_separator or "\r" in self.playitlive_separator:
                raise ValueError("PlayIt Live field separator cannot contain a line break.")
        elif self.input_type == "playoutone":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("PlayoutONE Pro requires a destination station ID.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","next_title"}
            if set(self.playoutone_mapping)-allowed or not self.playoutone_mapping.get("title"):
                raise ValueError("Map the PlayoutONE XML title element; only supported metadata fields can be mapped.")
        elif self.input_type == "breakawaycd":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("BreakawayCD requires a destination station ID.")
            if not self.mqtt_host.strip() or any(ch.isspace() for ch in self.mqtt_host.strip()):
                raise ValueError("BreakawayCD MQTT requires a broker host name or IP address.")
            if not self.mqtt_topic.strip() or any(ch in self.mqtt_topic for ch in ("+", "#")):
                raise ValueError("Enter the exact MQTT topic to subscribe to; wildcards are not supported for this input.")
            if self.mqtt_password and not self.mqtt_username.strip():
                raise ValueError("Enter an MQTT username when providing a password.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","next_title"}
            if set(self.mqtt_mapping)-allowed or not str(self.mqtt_mapping.get("title") or "").strip():
                raise ValueError("Map the MQTT JSON title field; only supported metadata fields can be mapped.")
        elif self.input_type == "skylla":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Skylla requires a destination station ID.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","next_title"}
            if set(self.skylla_mapping)-allowed or not str(self.skylla_mapping.get("title") or "").strip():
                raise ValueError("Map the Skylla XML title element; only supported metadata fields can be mapped.")
        elif self.input_type == "bsiopx":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("BSI OpX requires a destination station ID.")
            if not self.bsiopx_path.strip() or not Path(self.bsiopx_path).is_absolute():
                raise ValueError("BSI OpX XML file mode requires an absolute path to its metadata export.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","next_title"}
            if set(self.bsiopx_mapping)-allowed or not self.bsiopx_mapping.get("title"):
                raise ValueError("Map the BSI OpX XML title element; only supported metadata fields can be mapped.")
        elif self.input_type == "rcszetta":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("RCS Zetta requires a destination station ID.")
        elif self.input_type == "rcsnexgen":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("RCS NexGen requires a destination station ID.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","next_title"}
            if set(self.rcsnexgen_mapping)-allowed or not self.rcsnexgen_mapping.get("title"):
                raise ValueError("Map the RCS NexGen XML title element; only supported metadata fields can be mapped.")
        elif self.input_type == "rivendell":
            if not self.rivendell_host.strip() or any(c.isspace() for c in self.rivendell_host.strip()):
                raise ValueError("Rivendell requires a valid host name or IP address.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Rivendell requires a destination station ID.")
        elif self.input_type == "westwoodone":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("WestwoodOne Satellite requires a destination station ID.")
            if not {"title", "artist"}.issubset(self.westwoodone_mapping):
                raise ValueError("WestwoodOne delimited mapping must define title and artist column indexes.")
            if any(not isinstance(index, int) or index < 0 or index > 31 for index in self.westwoodone_mapping.values()):
                raise ValueError("WestwoodOne column indexes must be whole numbers from 0 to 31.")
            try:
                compiled = re.compile(self.westwoodone_dps_pattern)
            except re.error as exc:
                raise ValueError("WestwoodOne DPS pattern is not a valid regular expression.") from exc
            if not {"title", "artist"}.issubset(compiled.groupindex):
                raise ValueError("WestwoodOne DPS pattern must define named groups (?P<title>...) and (?P<artist>...).")
        elif self.input_type == "scottstudio":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Scott Studio SS32 requires a destination station ID.")
        elif self.input_type == "myriadocp_tcp":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Myriad OCP Pro requires a destination station ID.")
        elif self.input_type == "simian":
            if not self.simian_path.strip() or not Path(self.simian_path).is_absolute():
                raise ValueError("Simian Pro 2.3 requires an absolute path to its Dynamic HTML XML output file.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Simian Pro 2.3 requires a destination station ID.")
        elif self.input_type == "zararadio":
            if not self.zararadio_path.strip() or not Path(self.zararadio_path).is_absolute():
                raise ValueError("ZaraRadio 1.6.2 requires an absolute path to CurrentSong.txt.")
            if not self.zararadio_separator.strip() or any(ord(character) < 32 or ord(character) == 127 for character in self.zararadio_separator):
                raise ValueError("ZaraRadio filename separator must contain printable, non-whitespace text.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("ZaraRadio 1.6.2 requires a destination station ID.")
        elif self.input_type == "playoutone_standard":
            if not self.playoutone_standard_path.strip() or not Path(self.playoutone_standard_path).is_absolute():
                raise ValueError("PlayoutONE Standard requires an absolute path to the Monitor Text File output.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("PlayoutONE Standard requires a destination station ID.")
            if "\n" in self.playoutone_standard_separator or "\r" in self.playoutone_standard_separator:
                raise ValueError("PlayoutONE Standard field separator cannot contain a line break.")
        elif self.input_type == "proppfrexx":
            if not self.proppfrexx_path.strip() or not Path(self.proppfrexx_path).is_absolute():
                raise ValueError("ProppFrexx OnAir requires an absolute path to the EXEC_WRITE_FILE metadata output.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("ProppFrexx OnAir requires a destination station ID.")
            if "\\n" in self.proppfrexx_separator or "\\r" in self.proppfrexx_separator:
                raise ValueError("ProppFrexx field separator cannot contain a line break.")
        elif self.input_type == "icecast":
            if self.base_url is None or self.base_url.scheme not in {"http", "https"}:
                raise ValueError("Icecast inputs require the HTTP or HTTPS status-json.xsl URL.")
            mount = self.icecast_mountpoint.strip()
            if not mount.startswith("/") or len(mount) > 255 or "?" in mount or "#" in mount:
                raise ValueError("Icecast inputs require a mountpoint beginning with / and without a query or fragment.")
        elif self.input_type == "xdevel":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Xdevel X-Automation requires a destination station ID.")
            if not self.xdevel_separator.strip() or any(ord(character) < 32 or ord(character) == 127 for character in self.xdevel_separator):
                raise ValueError("Xdevel artist/title separator must contain printable, non-whitespace text.")
            if self.xdevel_protocol not in {"tcp", "udp"}:
                raise ValueError("Choose TCP or UDP for the Xdevel listener protocol.")
        elif self.input_type == "wideorbit":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("WideOrbit requires a destination station ID.")
            if self.wideorbit_mode == "file":
                if not self.wideorbit_nowplaying_path.strip() or not Path(self.wideorbit_nowplaying_path).is_absolute():
                    raise ValueError("WideOrbit file mode requires an absolute Now Playing XML file path.")
                if self.wideorbit_upcoming_path.strip() and not Path(self.wideorbit_upcoming_path).is_absolute():
                    raise ValueError("WideOrbit upcoming XML path must be absolute.")
            else:
                if self.wideorbit_nowplaying_port == self.wideorbit_upcoming_port:
                    raise ValueError("WideOrbit Now Playing and Stack Change TCP ports must be different.")
        elif self.input_type == "zenofm":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Zeno.FM requires a destination station ID.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.zenofm_mount_point.strip()):
                raise ValueError("Enter the Zeno.FM mount point from Broadcast Settings, without /source.")
        elif self.input_type == "zenon":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Zenon Media requires a destination station ID.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","listeners","next_title"}
            if set(self.field_mapping)-allowed or not self.field_mapping.get("title"):
                raise ValueError("Zenon XML mapping must map a title and use only supported metadata fields.")
            if not self.zenon_item_path.strip():
                raise ValueError("Zenon Media requires an XML item path; use . for a single-item document.")
        elif self.input_type in {"webhook", "radioboss", "mairlist", "megaseg", "nextkast"}:
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", self.station_id.strip()):
                raise ValueError("Push inputs require a station ID using letters, numbers, dots, underscores, or hyphens.")
        elif self.input_type == "audiovault":
            if not self.audiovault_host.strip():
                raise ValueError("AudioVault requires the AudioVault TCP server hostname or IP address.")
        elif self.input_type == "tcp":
            if not self.tcp_host.strip() or self.tcp_port is None:
                raise ValueError("Generic TCP inputs require a host and port.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","listeners","next_title"}
            if set(self.field_mapping)-allowed or not self.field_mapping.get("title"):
                raise ValueError("Map a JSON field to Title; only supported metadata fields can be mapped.")
        elif self.input_type == "sambroadcaster":
            if not self.sambroadcaster_path.strip() or not Path(self.sambroadcaster_path).is_absolute():
                raise ValueError("SAM Broadcaster requires an absolute Now Playing XML file path.")
        elif self.input_type in {"file", "stationplaylist", "aeron", "myriadocp", "omniplayer", "axeltech", "dalet51e", "encodad", "djb", "imediatech", "jazler", "virtualdj", "nowplaying2"}:
            if not self.file_path.strip() or not Path(self.file_path).is_absolute():
                raise ValueError("File inputs require an absolute path.")
            if self.input_type != "aeron":
                allowed = {"artist","title","album","art","duration","asset_type","dj","listeners","next_title"}
                if set(self.field_mapping)-allowed or not self.field_mapping.get("title"):
                    raise ValueError("Map a JSON or XML file field to Title; only supported metadata fields can be mapped.")
        else:
            if self.base_url is None or self.base_url.scheme not in {"http", "https"}:
                raise ValueError("HTTP and RSS inputs require an HTTP or HTTPS URL.")
            if self.input_type == "http":
                if len(self.custom_headers) > 20 or any(not re.fullmatch(r"[A-Za-z0-9-]{1,100}", k) or len(v)>2000 for k,v in self.custom_headers.items()):
                    raise ValueError("Custom headers are invalid.")
            allowed = {"artist","title","album","art","duration","asset_type","dj","listeners","next_title"}
            if set(self.field_mapping)-allowed or not self.field_mapping.get("title"):
                raise ValueError("Map a JSON or feed field to Title; only supported metadata fields can be mapped.")
        return self


class InputUpdate(InputCreate):
    pass


class WebhookMetadata(BaseModel):
    artist: str = Field(default="", max_length=300)
    title: str = Field(min_length=1, max_length=500)
    album: str = Field(default="", max_length=300)
    artwork_url: str = Field(default="", max_length=2048)
    duration: int | None = Field(default=None, ge=0, le=86400)
    asset_type: str = Field(default="", max_length=80)
    is_live: bool = False
    dj: str | None = Field(default=None, max_length=200)
    listeners: int | None = Field(default=None, ge=0, le=10000000)
    next_title: str = Field(default="", max_length=500)
    played_at: datetime | None = None

    @field_validator("title")
    @classmethod
    def validate_webhook_title(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Title cannot be blank.")
        return value.strip()

    @field_validator("artwork_url")
    @classmethod
    def validate_webhook_artwork(cls, value: str) -> str:
        value = value.strip()
        if value and (urlsplit(value).scheme not in {"http", "https"} or not urlsplit(value).hostname):
            raise ValueError("Artwork URL must use HTTP or HTTPS.")
        return value

    @field_validator("played_at")
    @classmethod
    def validate_webhook_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("played_at must include a timezone.")
        return value


class ArtworkEntry(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    station_id: str = Field(default="*", min_length=1, max_length=120)
    artist_match: str = Field(default="", max_length=300)
    album_match: str = Field(default="", max_length=300)
    match_type: Literal["exact", "contains"] = "exact"
    artwork_url: str = Field(min_length=8, max_length=2048)
    priority: int = Field(default=100, ge=0, le=10000)
    replace_existing: bool = False
    enabled: bool = True

    @field_validator("station_id")
    @classmethod
    def validate_artwork_station(cls, value: str) -> str:
        if value != "*" and not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value):
            raise ValueError("Station ID may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @field_validator("artist_match", "album_match")
    @classmethod
    def normalize_artwork_match(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def validate_artwork_match_fields(self) -> "ArtworkEntry":
        if not self.artist_match and not self.album_match:
            raise ValueError("Enter an artist match, an album match, or both.")
        parsed = urlsplit(self.artwork_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Artwork URL must be an absolute HTTP or HTTPS URL.")
        if parsed.username or parsed.password:
            raise ValueError("Artwork URL cannot contain embedded credentials.")
        self.name = self.name.strip()
        self.artwork_url = self.artwork_url.strip()
        return self


class ArtworkPreview(BaseModel):
    station_id: str = "preview"
    metadata: dict[str, Any]


class RTPlusPreviewRequest(BaseModel):
    metadata: dict[str, Any]


class RDSProfile(BaseModel):
    station_name: str = Field(min_length=1, max_length=100)
    region: Literal["rds", "rbds"] = "rbds"
    pi_code: str = Field(default="0000", pattern=r"^[0-9A-Fa-f]{4}$")
    ps_name: str = Field(default="RADIO", min_length=1, max_length=8)
    pty_code: int = Field(default=0, ge=0, le=31)
    radio_text: str = Field(default="", max_length=64)
    rt_plus_enabled: bool = False
    tp: bool = False
    ta: bool = False
    ms: bool = True
    af_frequencies: list[float] = Field(default_factory=list, max_length=25)
    enabled: bool = False

    @field_validator("ps_name")
    @classmethod
    def normalize_ps(cls, value: str) -> str:
        value = value.upper()
        if not value.isascii() or any(ord(char) < 32 for char in value):
            raise ValueError("PS must contain printable ASCII characters only")
        return value.ljust(8)

    @field_validator("pi_code")
    @classmethod
    def normalize_pi(cls, value: str) -> str:
        return value.upper()

    @field_validator("radio_text")
    @classmethod
    def validate_radio_text(cls, value: str) -> str:
        if not value.isascii() or any(ord(char) < 32 and char not in "\\r\\n\\t" for char in value):
            raise ValueError("RadioText must contain printable ASCII characters")
        return value

    @field_validator("af_frequencies")
    @classmethod
    def validate_af(cls, values: list[float]) -> list[float]:
        if any(not 87.5 <= value <= 108.0 for value in values):
            raise ValueError("AF frequencies must be between 87.5 and 108.0 MHz")
        if len(set(values)) != len(values):
            raise ValueError("AF frequencies must not contain duplicates")
        return values


class RDSOutput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    encoder_profile: Literal["uecp_rds_encoders", "2wcom_c02_rds", "aev_evo_rds", "audemat_fmb80_fmb50", "audessence_rds", "breakawayone_rds", "deva_smartgen_rds", "ecreso_rds", "inovonics_rds", "pira_rds", "thimeo_stereotool_rds", "nautel_rds", "omnia9sg", "omnia9xe", "omnia7", "omnia9_rds", "omnia_forza", "omnia_for_nautel", "orban_optimod", "solidyne", "custom_rds_ascii"] = "uecp_rds_encoders"
    station_id: str = Field(default="*", min_length=1, max_length=120)
    protocol: Literal["uecp", "orban_telnet", "breakawayone_http", "deva_smartgen_ascii", "audemat_ascii"] = "uecp"
    connection_type: Literal["ethernet", "serial_rs232", "usb", "builtin"] | None = None
    transport: Literal["tcp", "udp", "serial"] = "tcp"
    host: str = Field(default="", max_length=253)
    port: int | None = Field(default=None, ge=1, le=65535)
    serial_port: str = Field(default="", max_length=255)
    baud_rate: int = Field(default=9600, ge=300, le=921600)
    fm_core: Literal["fm1", "fm2", "fm3", "fm4"] = "fm1"
    site_address: int = Field(default=0, ge=0, le=1023)
    encoder_address: int = Field(default=0, ge=0, le=63)
    enabled: bool = False

    @field_validator("station_id")
    @classmethod
    def validate_rds_output_station(cls, value: str) -> str:
        if value != "*" and not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value):
            raise ValueError("RDS output station ID may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @model_validator(mode="after")
    def validate_transport(self) -> "RDSOutput":
        if self.encoder_profile == "audemat_fmb80_fmb50":
            if "transport" not in self.model_fields_set:
                self.transport = "udp"
            if self.transport not in {"udp", "serial"}:
                raise ValueError("Audemat FMB50/FMB80 ASCII automation requires UDP Ethernet or a serial interface.")
            if self.connection_type is None:
                self.connection_type = "ethernet" if self.transport == "udp" else "serial_rs232"
            if self.transport == "udp" and self.connection_type != "ethernet":
                raise ValueError("Audemat UDP delivery requires an Ethernet connection.")
            if self.transport == "serial" and self.connection_type not in {"serial_rs232", "usb"}:
                raise ValueError("Audemat serial delivery requires RS-232 or USB.")
            self.protocol = "audemat_ascii"
        elif self.encoder_profile == "breakawayone_rds":
            if self.connection_type is None:
                self.connection_type = "ethernet"
            if self.connection_type != "ethernet" or self.transport != "tcp":
                raise ValueError("BreakawayOne RDS requires Ethernet HTTP Access.")
            self.protocol = "breakawayone_http"
            if self.port is None:
                self.port = 8282
        elif self.encoder_profile == "deva_smartgen_rds":
            if self.connection_type is None:
                self.connection_type = "ethernet"
            if self.connection_type != "ethernet" or self.transport != "tcp":
                raise ValueError("Deva SmartGen ASCII control requires Ethernet TCP.")
            self.protocol = "deva_smartgen_ascii"
        elif self.encoder_profile == "orban_optimod":
            if self.connection_type is None:
                self.connection_type = "ethernet"
            if self.connection_type != "ethernet" or self.transport != "tcp":
                raise ValueError("Orban Optimod RDS requires an Ethernet TCP terminal connection.")
            self.protocol = "orban_telnet"
        elif self.encoder_profile not in {"breakawayone_rds", "deva_smartgen_rds", "audemat_fmb80_fmb50"} and self.protocol != "uecp":
            raise ValueError("The selected RDS encoder profile does not support the configured protocol.")
        if self.connection_type is None:
            self.connection_type = "serial_rs232" if self.transport == "serial" else "ethernet"
        if self.connection_type == "ethernet" and self.transport not in {"tcp", "udp"}:
            raise ValueError("Ethernet connections require TCP or UDP.")
        if self.connection_type in {"serial_rs232", "usb"} and self.transport != "serial":
            raise ValueError("RS-232 and USB connections require a serial interface.")
        if self.transport in {"tcp", "udp"}:
            if not self.host.strip() or self.port is None:
                raise ValueError("Network connections require a host and port.")
        elif not self.serial_port.strip():
            raise ValueError("Serial and USB connections require a device path.")
        return self


class ScheduledMessage(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    station_id: str = Field(default="*", min_length=1, max_length=120)
    artist: str = Field(default="", max_length=300)
    title: str = Field(min_length=1, max_length=500)
    album: str = Field(default="", max_length=300)
    artwork_url: str = Field(default="", max_length=2048)
    starts_at: datetime
    ends_at: datetime
    recurrence_days: list[int] = Field(default_factory=list, max_length=7)
    recurrence_timezone: str = Field(default="UTC", min_length=1, max_length=100)
    enabled: bool = True

    @field_validator("recurrence_days")
    @classmethod
    def validate_recurrence_days(cls, values: list[int]) -> list[int]:
        if any(day < 0 or day > 6 for day in values) or len(set(values)) != len(values):
            raise ValueError("Recurring weekdays must be unique values from 0 (Monday) through 6 (Sunday).")
        return sorted(values)

    @field_validator("recurrence_timezone")
    @classmethod
    def validate_recurrence_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Enter a valid IANA time zone, such as America/Chicago.")
        return value

    @field_validator("station_id")
    @classmethod
    def validate_station_id(cls, value: str) -> str:
        if value != "*" and not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value):
            raise ValueError("Station ID may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @field_validator("starts_at", "ends_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Schedule times must include a timezone.")
        return value.astimezone(timezone.utc)



class LiveOverride(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    station_id: str = Field(default="*", min_length=1, max_length=120)
    artist: str = Field(default="", max_length=300)
    title: str = Field(min_length=1, max_length=500)
    album: str = Field(default="", max_length=300)
    artwork_url: str = Field(default="", max_length=2048)
    expires_at: datetime | None = None
    enabled: bool = True

    @field_validator("station_id")
    @classmethod
    def validate_override_station_id(cls, value: str) -> str:
        if value != "*" and not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value):
            raise ValueError("Station ID may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @field_validator("expires_at")
    @classmethod
    def require_override_expiry_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("Expiry time must include a timezone.")
            return value.astimezone(timezone.utc)
        return value


class MergeProfile(BaseModel):
    station_id: str = Field(min_length=1, max_length=120)
    source_ids: list[str] = Field(default_factory=list, max_length=50)
    priorities: dict[str, list[str]] = Field(default_factory=dict)
    fallback: dict[str, str] = Field(default_factory=dict)

    @field_validator("station_id")
    @classmethod
    def validate_merge_station_id(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value):
            raise ValueError("Station ID may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @field_validator("source_ids")
    @classmethod
    def validate_merge_source_ids(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Merge source IDs must be unique.")
        if any(not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", source_id) for source_id in value):
            raise ValueError("Source IDs may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @field_validator("priorities")
    @classmethod
    def validate_merge_priorities(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        unknown = set(value) - set(MERGE_FIELDS)
        if unknown:
            raise ValueError("Unsupported merge fields: " + ", ".join(sorted(unknown)))
        for field, ids in value.items():
            if len(ids) > 50 or len(set(ids)) != len(ids):
                raise ValueError(f"Priority list for {field} must have unique source IDs.")
            if any(not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", source_id) for source_id in ids):
                raise ValueError("Source IDs may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @field_validator("fallback")
    @classmethod
    def validate_merge_fallback(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = set(value) - set(MERGE_FIELDS)
        if unknown:
            raise ValueError("Unsupported fallback fields: " + ", ".join(sorted(unknown)))
        if any(len(item) > 1000 for item in value.values()):
            raise ValueError("Fallback values cannot exceed 1000 characters.")
        return value


class InputSchedule(BaseModel):
    station_id: str = Field(min_length=1, max_length=120)
    input_id: str = Field(min_length=1, max_length=120)
    days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6], min_length=1, max_length=7)
    included_dates: list[str] = Field(default_factory=list, max_length=366)
    excluded_dates: list[str] = Field(default_factory=list, max_length=366)
    start_time: str
    end_time: str
    timezone: str = Field(default="UTC", min_length=1, max_length=100)
    priority: int = Field(default=100, ge=0, le=10000)
    enabled: bool = True

    @field_validator("station_id", "input_id")
    @classmethod
    def validate_schedule_ids(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value):
            raise ValueError("IDs may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @field_validator("days")
    @classmethod
    def validate_schedule_days(cls, values: list[int]) -> list[int]:
        if len(set(values)) != len(values) or any(day < 0 or day > 6 for day in values):
            raise ValueError("Days must be unique values from 0 (Monday) through 6 (Sunday).")
        return values

    @field_validator("included_dates", "excluded_dates")
    @classmethod
    def validate_schedule_dates(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("Date exceptions must not contain duplicates.")
        normalized = []
        for value in values:
            try:
                parsed = datetime.strptime(value, "%Y-%m-%d")
            except (TypeError, ValueError) as exc:
                raise ValueError("Date exceptions must use YYYY-MM-DD format.") from exc
            normalized.append(parsed.strftime("%Y-%m-%d"))
        return normalized

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_schedule_time(cls, value: str) -> str:
        try:
            parsed = datetime.strptime(value, "%H:%M")
        except ValueError as exc:
            raise ValueError("Times must use 24-hour HH:MM format.") from exc
        return parsed.strftime("%H:%M")

    @field_validator("timezone")
    @classmethod
    def validate_schedule_timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Use a valid IANA time-zone name, such as America/Chicago.") from exc
        return value

class DataRule(BaseModel):
    station_id: str = Field(default="*", min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=100)
    field: str
    action: str
    find_text: str = Field(default="", max_length=500)
    replace_text: str = Field(default="", max_length=500)
    value: str = Field(default="", max_length=1000)
    max_length: int = Field(default=0, ge=0, le=1000)
    priority: int = Field(default=100, ge=0, le=10000)
    enabled: bool = True

    @field_validator("station_id")
    @classmethod
    def validate_rule_station(cls, value: str) -> str:
        if value != "*" and not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value):
            raise ValueError("Station ID may contain only letters, numbers, dots, underscores, and hyphens.")
        return value

    @field_validator("field")
    @classmethod
    def validate_rule_field(cls, value: str) -> str:
        if value not in RULE_FIELDS:
            raise ValueError("Unsupported metadata field.")
        return value

    @field_validator("action")
    @classmethod
    def validate_rule_action(cls, value: str) -> str:
        if value not in RULE_ACTIONS:
            raise ValueError("Unsupported data rule action.")
        return value


class DataRulePreview(BaseModel):
    station_id: str = "preview"
    metadata: dict[str, Any]


class OutputCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)

    @field_validator("output_type")
    @classmethod
    def validate_output_type(cls, value: str) -> str:
        if value in RDS_OUTPUT_PROFILE_TYPES:
            raise ValueError("RDS encoder profiles belong in RDS Outputs, not Output Systems.")
        if value not in OUTPUT_PROFILE_TYPES:
            raise ValueError("Select a supported Output Systems profile.")
        return value

    output_type: str = Field(default="custom_http", min_length=2, max_length=80, pattern=r"^[a-z0-9][a-z0-9_]*$")
    transport: Literal["http", "tcp", "udp", "icecast", "shoutcast", "file", "ftp", "nprcadence", "smtp", "telegram", "groupme"] = "http"
    method: Literal["GET", "POST"] = "POST"
    url: str = Field(default="", max_length=2048)
    server_url: str = Field(default="", max_length=2048)
    file_path: str = Field(default="", max_length=2048)
    ftp_host: str = Field(default="", max_length=253)
    ftp_port: int = Field(default=21, ge=1, le=65535)
    ftp_username: str = Field(default="", max_length=300)
    ftp_password: str = Field(default="", max_length=2048)
    ftp_remote_path: str = Field(default="", max_length=2048)
    ftp_tls: bool = False
    ftp_passive: bool = True
    cadence_base_url: str = Field(default="https://cadence.nprstations.org", max_length=2048)
    cadence_channel_id: str = Field(default="", max_length=80)
    cadence_client_id: str = Field(default="", max_length=500)
    cadence_client_secret: str = Field(default="", max_length=2048)
    cadence_timezone: str = Field(default="America/Chicago", max_length=80)
    wordpress_station: str = Field(default="", max_length=120)
    wordpress_station_key: str = Field(default="", max_length=2048)
    wordpress_timezone: str = Field(default="America/Chicago", max_length=80)
    tunein_station_id: str = Field(default="", max_length=40)
    tunein_partner_id: str = Field(default="", max_length=200)
    tunein_partner_key: str = Field(default="", max_length=2048)
    iono_host: str = Field(default="", max_length=253)
    iono_stream_id: str = Field(default="", max_length=120)
    iono_password: str = Field(default="", max_length=2048)
    aiir_station_id: str = Field(default="", max_length=40)
    aiir_password: str = Field(default="", max_length=2048)
    radioplayer_rpuid: str = Field(default="", max_length=40)
    radioplayer_username: str = Field(default="", max_length=300)
    radioplayer_password: str = Field(default="", max_length=2048)
    tundracast_group: str = Field(default="MUSIC", max_length=100)
    spinitron_api_key: str = Field(default="", max_length=2048)
    spinitron_live: bool = False
    smtp_host: str = Field(default="", max_length=253)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = Field(default="", max_length=300)
    smtp_password: str = Field(default="", max_length=2048)
    telegram_bot_token: str = Field(default="", max_length=2048)
    telegram_chat_id: str = Field(default="", max_length=256)
    telegram_parse_mode: Literal["none", "Markdown", "MarkdownV2", "HTML"] = "none"
    telegram_disable_notification: bool = False
    telegram_message_template: str = Field(default="Now Playing: {artist} - {title}", max_length=4096)
    groupme_bot_id: str = Field(default="", max_length=256)
    groupme_message_template: str = Field(default="Now Playing: {artist} - {title}", max_length=1000)
    mastodon_instance_url: str = Field(default="", max_length=2048)
    mastodon_access_token: str = Field(default="", max_length=2048)
    mastodon_visibility: Literal["public", "unlisted", "private", "direct"] = "public"
    mastodon_message_template: str = Field(default="Now Playing: {artist} - {title}", max_length=5000)
    bluesky_pds_url: str = Field(default="https://bsky.social", max_length=2048)
    bluesky_handle: str = Field(default="", max_length=300)
    bluesky_app_password: str = Field(default="", max_length=2048)
    bluesky_message_template: str = Field(default="Now playing on {{ station.name }}: {{ now_playing.song.title }} by {{ now_playing.song.artist }}! Tune in now:", max_length=300)
    bluesky_live_message_template: str = Field(default="Now playing on {{ station.name }}: {{ now_playing.song.title }} by {{ now_playing.song.artist }} with your host, {{ live.streamer_name }}! Tune in now:", max_length=300)
    radiode_broadcast: str = Field(default="", max_length=120)
    radiode_api_key: str = Field(default="", max_length=2048)
    radioreg_webhook_url: str = Field(default="", max_length=2048)
    radioreg_org_token: str = Field(default="", max_length=2048)
    radioreg_send_cover_art: bool = True
    radioreg_stream_id: str = Field(default="", max_length=120)
    getmeradio_station_id: str = Field(default="", max_length=20)
    getmeradio_token: str = Field(default="", max_length=2048)
    ga4_measurement_id: str = Field(default="", max_length=40)
    ga4_api_secret: str = Field(default="", max_length=2048)
    ga4_client_id: str = Field(default="", max_length=100)
    matomo_url: str = Field(default="", max_length=2048)
    matomo_site_id: str = Field(default="", max_length=20)
    matomo_visitor_id: str = Field(default="", max_length=32)
    matomo_token_auth: str = Field(default="", max_length=2048)
    smtp_from: str = Field(default="", max_length=320)
    smtp_to: str = Field(default="", max_length=2000)
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    email_subject_template: str = Field(default="Now Playing: {artist} - {title}", max_length=500)
    email_body_template: str = Field(default="Now Playing\n{artist} - {title}\nAlbum: {album}\nStation: {station}\nPlayed at: {played_at}", max_length=20000)
    host: str = Field(default="", max_length=253)
    port: int | None = Field(default=None, ge=1, le=65535)
    append_newline: bool = True
    server_username: str = Field(default="admin", max_length=300)
    server_password: str = Field(default="", max_length=2048)
    pathfinder_slot: str = Field(default="", max_length=80)
    pathfinder_tls: bool = True
    mount: str = Field(default="", max_length=255)
    stream_id: int = Field(default=1, ge=1, le=10000)
    content_type: Literal["application/json", "text/plain", "application/x-www-form-urlencoded", "application/xml", "text/xml", "text/html"] = "application/json"
    payload_template: str = Field(default=DEFAULT_TEMPLATE, max_length=20000)
    discord_include_timestamp: bool = True
    discord_message_template: str = Field(default="Now playing on {{ station.name }}:", max_length=2000)
    discord_title_template: str = Field(default="{{ now_playing.song.title }}", max_length=256)
    discord_description_template: str = Field(default="{{ now_playing.song.artist }}", max_length=4096)
    discord_url_template: str = Field(default="", max_length=2048)
    discord_author_template: str = Field(default="{{ live.streamer_name }}", max_length=256)
    discord_thumbnail_template: str = Field(default="{{ now_playing.song.art }}", max_length=2048)
    discord_footer_text: str = Field(default="La Marque Texas #1 Hit Music Station", max_length=2048)
    discord_embed_color: str = Field(default="#e2e2e2", pattern=r"^#[0-9A-Fa-f]{6}$")
    enabled: bool = True
    push_interval_seconds: int = Field(default=1, ge=1, le=300)
    station_id: str = Field(default="*", min_length=1, max_length=120)

    @field_validator("station_id")
    @classmethod
    def validate_output_station_id(cls, value: str) -> str:
        value = value.strip()
        if value != "*" and not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", value):
            raise ValueError("Select a valid station assignment.")
        return value

    @model_validator(mode="after")
    def validate_destination(self) -> "OutputCreate":
        if self.output_type == "send_email":
            if self.transport != "smtp":
                raise ValueError("Send E-mail requires the SMTP transport.")
            if not self.smtp_host.strip() or not self.smtp_from.strip() or not self.smtp_to.strip():
                raise ValueError("Send E-mail requires an SMTP host, sender address, and at least one recipient.")
            from email.utils import parseaddr
            sender = parseaddr(self.smtp_from.strip())[1]
            recipients = [part.strip() for part in re.split(r"[,;]", self.smtp_to) if part.strip()]
            if "@" not in sender or any("@" not in parseaddr(address)[1] for address in recipients):
                raise ValueError("Enter valid sender and recipient e-mail addresses.")
            if self.smtp_security == "ssl" and self.smtp_port == 587:
                raise ValueError("SMTP over SSL normally uses port 465; use port 465 or select STARTTLS.")
        if self.output_type == "telegram_chat_message":
            if self.transport != "telegram":
                raise ValueError("Telegram Chat Message requires the Telegram Bot API transport.")
            if not self.telegram_bot_token.strip() or not self.telegram_chat_id.strip():
                raise ValueError("Telegram Chat Message requires a bot token and destination chat ID.")
        if self.output_type == "groupme_chat_message":
            if self.transport != "groupme":
                raise ValueError("GroupMe Chat Message requires the GroupMe Bot API transport.")
            if not self.groupme_bot_id.strip():
                raise ValueError("GroupMe Chat Message requires a GroupMe bot ID.")
        if self.output_type == "mastodon_post":
            if self.transport != "http":
                raise ValueError("Mastodon requires the HTTP transport.")
            if self.mastodon_instance_url.strip():
                parsed = urlsplit(self.mastodon_instance_url.strip())
                if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                    raise ValueError("Mastodon requires an HTTPS instance origin, such as https://mastodon.social.")
        if self.output_type == "bluesky_post":
            parsed = urlsplit(self.bluesky_pds_url.strip())
            if self.transport != "http" or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise ValueError("Bluesky requires a secure HTTPS PDS origin, such as https://bsky.social.")
        if self.output_type in {"radiode", "radioreg_net", "getmeradio"} and self.transport != "http":
            raise ValueError("Station directory outputs require the HTTP transport.")
        if self.output_type in {"google_analytics_4", "matomo_analytics"} and (self.transport != "http" or self.method != "POST"):
            raise ValueError("Analytics outputs require HTTP POST.")
        if self.output_type == "google_analytics_4":
            if not re.fullmatch(r"G-[A-Z0-9]+", self.ga4_measurement_id.strip()):
                raise ValueError("Enter a valid GA4 Measurement ID beginning with G-")
            if not self.ga4_client_id.strip() or any(ord(c) < 33 for c in self.ga4_client_id):
                raise ValueError("Enter a configured GA4 client ID. Do not use a generated ID to represent listeners.")
        if self.output_type == "matomo_analytics":
            parsed_matomo = urlsplit(self.matomo_url.strip())
            if parsed_matomo.scheme != "https" or not parsed_matomo.hostname or parsed_matomo.username or parsed_matomo.password or parsed_matomo.path not in {"", "/"} or parsed_matomo.query or parsed_matomo.fragment:
                raise ValueError("Matomo requires an HTTPS site origin, such as https://analytics.example.com.")
            if not re.fullmatch(r"[0-9]{1,10}", self.matomo_site_id.strip()):
                raise ValueError("Matomo Site ID must be a positive numeric ID.")
            if not re.fullmatch(r"[A-Fa-f0-9]{16}", self.matomo_visitor_id.strip()):
                raise ValueError("Matomo Visitor ID must be exactly 16 hexadecimal characters.")
        if self.output_type == "radiode" and self.radiode_broadcast.strip() and not re.fullmatch(r"[A-Za-z0-9-]{1,120}", self.radiode_broadcast.strip()):
            raise ValueError("Enter the Radio.de broadcast subdomain only.")
        if self.output_type == "radioreg_net" and self.radioreg_stream_id.strip() and not re.fullmatch(r"[A-Za-z0-9-]{1,120}", self.radioreg_stream_id.strip()):
            raise ValueError("RadioReg Stream ID may contain only letters, numbers, and hyphens.")
        if self.output_type == "getmeradio" and self.getmeradio_station_id.strip() and not re.fullmatch(r"[0-9]{3,5}", self.getmeradio_station_id.strip()):
            raise ValueError("GetMeRadio station ID must be a 3–5 digit number.")
        if self.output_type == "tunein_radio":
            if self.transport != "http":
                raise ValueError("TuneIn Radio requires the HTTP transport.")
            if not re.fullmatch(r"s[0-9]+", self.tunein_station_id.strip()):
                raise ValueError("TuneIn Station ID must start with s and contain its numeric station ID, for example s12345.")
            if not self.tunein_partner_id.strip():
                raise ValueError("TuneIn requires the Partner ID issued by TuneIn.")
        if self.output_type == "spinitron":
            if self.transport != "http" or self.method != "POST":
                raise ValueError("Spinitron requires HTTPS POST.")
        if self.output_type == "tundracast":
            if self.transport != "udp":
                raise ValueError("TundraCast MCS requires UDP delivery.")
            if not self.tundracast_group.strip() or "|" in self.tundracast_group or any(ord(char) < 32 for char in self.tundracast_group):
                raise ValueError("TundraCast group must be non-empty and cannot contain pipes or control characters.")
        if self.output_type == "radioplayer":
            if self.transport != "http" or self.method != "POST":
                raise ValueError("Radioplayer requires HTTPS POST.")
            if not re.fullmatch(r"[0-9]{1,30}", self.radioplayer_rpuid.strip()):
                raise ValueError("Enter the numeric Radioplayer RPUID supplied by Radioplayer.")
            if not self.radioplayer_username.strip():
                raise ValueError("Radioplayer requires the ingest username supplied by Radioplayer.")
        if self.output_type == "aiir_cms":
            if self.transport != "http" or self.method != "POST":
                raise ValueError("Aiir CMS requires HTTPS POST.")
            if not re.fullmatch(r"[0-9]{1,20}", self.aiir_station_id.strip()):
                raise ValueError("Enter the numeric Aiir Station ID from the Stations app.")
        if self.output_type == "iono_fm":
            if self.transport != "http" or self.method != "POST":
                raise ValueError("Iono.fm requires HTTP POST.")
            host = self.iono_host.strip()
            parsed_host = urlsplit("//" + host)
            if not host or not parsed_host.hostname or parsed_host.username or parsed_host.password or parsed_host.path or parsed_host.query or parsed_host.fragment:
                raise ValueError("Enter the Iono.fm stream IP address or hostname only, without a scheme or path.")
            try:
                if parsed_host.port is not None and parsed_host.port != 80:
                    raise ValueError("Iono.fm capture is available on HTTP port 80 only.")
            except ValueError:
                raise ValueError("Iono.fm capture is available on HTTP port 80 only; enter a hostname or IP without another port.")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", self.iono_stream_id.strip()):
                raise ValueError("Enter the Iono.fm stream ID supplied in the publisher dashboard.")
        if self.output_type == "wordpress_plugin":
            if self.transport != "http" or self.method != "POST":
                raise ValueError("Radio Metadata WordPress Plugin requires HTTP POST.")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", self.wordpress_station.strip()):
                raise ValueError("Enter the WordPress station slug (letters, numbers, underscores, and hyphens).")
            try:
                ZoneInfo(self.wordpress_timezone.strip())
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("Enter the WordPress site's IANA timezone, such as America/Chicago.")
        if self.output_type == "npr_composer_playlist" and self.transport != "nprcadence":
            raise ValueError("NPR Composer (Add to Playlist) requires the NPR Cadence API transport.")
        if self.transport == "nprcadence" and self.output_type != "npr_composer_playlist":
            raise ValueError("The NPR Cadence API transport can only be used with the NPR Composer profile.")
        if self.output_type == "track_history_xml_html" and self.content_type not in {"application/xml", "text/xml", "text/html"}:
            raise ValueError("Track History output format must be XML or HTML.")
        if self.transport == "file" and (not self.file_path.strip() or not Path(self.file_path.strip()).is_absolute()):
            raise ValueError("File output requires an absolute metadata file path.")
        if self.transport == "ftp":
            if not self.ftp_host.strip() or not self.ftp_username.strip():
                raise ValueError("FTP requires a host, username, and password.")
            if not self.ftp_remote_path.strip().startswith("/") or any(ord(char) < 32 for char in self.ftp_remote_path):
                raise ValueError("FTP remote file path must be an absolute server path without control characters.")
        if self.transport == "nprcadence":
            parsed = urlsplit(self.cadence_base_url.strip())
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("NPR Cadence requires a secure HTTPS base URL without credentials, query parameters, or a fragment.")
            if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", self.cadence_channel_id.strip()):
                raise ValueError("NPR Cadence requires a valid 36-character Channel ID (UUID).")
            try:
                ZoneInfo(self.cadence_timezone.strip())
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("Enter a valid IANA timezone, such as America/Chicago.")
        if self.transport in {"icecast", "shoutcast"}:
            self.url = self.server_url.strip()
        if self.output_type == "pathfinder_core":
            if self.transport != "tcp":
                raise ValueError("Pathfinder Core requires SapV2 over TCP.")
            if not self.host.strip():
                raise ValueError("Enter the Pathfinder Core host name or IP address.")
            if not self.server_username.strip():
                raise ValueError("Pathfinder Core requires a SapV2 username.")
            if any(char.isspace() for char in self.server_username) or any(char.isspace() for char in self.server_password):
                raise ValueError("SapV2 username and password cannot contain whitespace.")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", self.pathfinder_slot.strip()):
                raise ValueError("Enter the existing Memory Slot name using letters, numbers, underscores, or hyphens.")
            if self.port is None:
                self.port = 9602 if self.pathfinder_tls else 9600
        if self.output_type == "orban_opticodec" and self.transport != "tcp":
            raise ValueError("Orban Opticodec-PC requires TCP/IP delivery. Configure the encoder as a TCP server and allow this server's IP address.")
        if self.output_type == "omnia9_streaming":
            if self.transport != "http" or self.method != "GET":
                raise ValueError("Omnia.9 Streaming requires an HTTP GET request.")
            parsed_omnia = urlsplit(self.url.strip())
            if parsed_omnia.scheme not in {"http", "https"} or not parsed_omnia.hostname or parsed_omnia.username or parsed_omnia.password or parsed_omnia.query or parsed_omnia.fragment:
                raise ValueError("Enter the Omnia.9 metadata parameter URL without credentials, query parameters, or a fragment.")
            if not re.search(r"/parameter/stream[1-3]/strm_new/metadata_strm/?$", parsed_omnia.path):
                raise ValueError("Omnia.9 URL must end with /parameter/stream1/strm_new/metadata_strm (use stream2 or stream3 when appropriate).")
        if self.transport in {"http", "icecast", "shoutcast"} and self.output_type not in {"tunein_radio", "iono_fm", "aiir_cms", "radioplayer", "spinitron", "omnia9_streaming", "mastodon_post", "bluesky_post", "radiode", "radioreg_net", "getmeradio", "google_analytics_4", "matomo_analytics"}:
            parsed = urlsplit(self.url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("HTTP and streaming-server URLs must be absolute HTTP or HTTPS URLs.")
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("Server URL must not contain credentials, query parameters, or a fragment.")
            if self.transport == "icecast" and not self.mount.strip().startswith("/"):
                raise ValueError("Icecast mountpoint must begin with /.")
        elif self.transport in {"tcp", "udp"} and (not self.host.strip() or self.port is None):
            raise ValueError("TCP and UDP outputs require a host and port.")
        return self


def output_payload(item: OutputCreate, output_id: str | None = None) -> dict[str, Any]:
    safe_id = output_id or re.sub(r"[^a-z0-9]+", "-", item.name.lower()).strip("-") or str(uuid4())
    return {
        "id": safe_id, "name": item.name.strip(), "output_type": item.output_type, "transport": item.transport,
        "method": item.method, "url": item.url.strip(), "host": item.host.strip(),
        "file_path": item.file_path.strip(),
        "ftp_host": item.ftp_host.strip(), "ftp_port": item.ftp_port,
        "ftp_username": item.ftp_username.strip(), "ftp_password": item.ftp_password,
        "ftp_remote_path": item.ftp_remote_path.strip(), "ftp_tls": item.ftp_tls,
        "ftp_passive": item.ftp_passive,
        "cadence_base_url": item.cadence_base_url.strip().rstrip("/"),
        "cadence_channel_id": item.cadence_channel_id.strip(),
        "cadence_client_id": item.cadence_client_id.strip(),
        "cadence_client_secret": item.cadence_client_secret,
        "cadence_timezone": item.cadence_timezone.strip(),
        "wordpress_station": item.wordpress_station.strip(),
        "wordpress_station_key": item.wordpress_station_key,
        "wordpress_timezone": item.wordpress_timezone.strip(),
        "tunein_station_id": item.tunein_station_id.strip(),
        "tunein_partner_id": item.tunein_partner_id.strip(),
        "tunein_partner_key": item.tunein_partner_key,
        "iono_host": item.iono_host.strip(),
        "iono_stream_id": item.iono_stream_id.strip(),
        "iono_password": item.iono_password,
        "aiir_station_id": item.aiir_station_id.strip(),
        "aiir_password": item.aiir_password,
        "radioplayer_rpuid": item.radioplayer_rpuid.strip(),
        "radioplayer_username": item.radioplayer_username.strip(),
        "radioplayer_password": item.radioplayer_password,
        "tundracast_group": item.tundracast_group.strip(),
        "spinitron_api_key": item.spinitron_api_key,
        "spinitron_live": item.spinitron_live,
        "smtp_host": item.smtp_host.strip(), "smtp_port": item.smtp_port,
        "smtp_username": item.smtp_username.strip(), "smtp_password": item.smtp_password,
        "smtp_from": item.smtp_from.strip(), "smtp_to": item.smtp_to.strip(),
        "smtp_security": item.smtp_security,
        "email_subject_template": item.email_subject_template,
        "email_body_template": item.email_body_template,
        "telegram_bot_token": item.telegram_bot_token,
        "telegram_chat_id": item.telegram_chat_id.strip(),
        "telegram_parse_mode": item.telegram_parse_mode,
        "telegram_disable_notification": item.telegram_disable_notification,
        "telegram_message_template": item.telegram_message_template,
        "groupme_bot_id": item.groupme_bot_id,
        "groupme_message_template": item.groupme_message_template,
        "mastodon_instance_url": item.mastodon_instance_url.strip().rstrip("/"),
        "mastodon_access_token": item.mastodon_access_token,
        "mastodon_visibility": item.mastodon_visibility,
        "mastodon_message_template": item.mastodon_message_template,
        "bluesky_pds_url": item.bluesky_pds_url.strip().rstrip("/"),
        "bluesky_handle": item.bluesky_handle.strip(),
        "bluesky_app_password": item.bluesky_app_password,
        "bluesky_message_template": item.bluesky_message_template,
        "bluesky_live_message_template": item.bluesky_live_message_template,
        "radiode_broadcast": item.radiode_broadcast.strip(),
        "radiode_api_key": item.radiode_api_key,
        "radioreg_webhook_url": item.radioreg_webhook_url.strip(),
        "radioreg_org_token": item.radioreg_org_token,
        "radioreg_send_cover_art": item.radioreg_send_cover_art,
        "radioreg_stream_id": item.radioreg_stream_id.strip(),
        "getmeradio_station_id": item.getmeradio_station_id.strip(),
        "getmeradio_token": item.getmeradio_token,
        "ga4_measurement_id": item.ga4_measurement_id.strip(), "ga4_api_secret": item.ga4_api_secret,
        "ga4_client_id": item.ga4_client_id.strip(), "matomo_url": item.matomo_url.strip().rstrip("/"),
        "matomo_site_id": item.matomo_site_id.strip(), "matomo_visitor_id": item.matomo_visitor_id.strip().lower(),
        "matomo_token_auth": item.matomo_token_auth,
        "discord_include_timestamp": item.discord_include_timestamp,
        "discord_message_template": item.discord_message_template,
        "discord_title_template": item.discord_title_template,
        "discord_description_template": item.discord_description_template,
        "discord_url_template": item.discord_url_template,
        "discord_author_template": item.discord_author_template,
        "discord_thumbnail_template": item.discord_thumbnail_template,
        "discord_footer_text": item.discord_footer_text,
        "discord_embed_color": item.discord_embed_color,
        "port": item.port, "append_newline": item.append_newline,
        "server_username": item.server_username.strip(), "server_password": item.server_password,
        "pathfinder_slot": item.pathfinder_slot.strip(), "pathfinder_tls": item.pathfinder_tls,
        "mount": item.mount.strip(), "stream_id": item.stream_id,
        "content_type": item.content_type, "payload_template": item.payload_template,
        "discord_include_timestamp": item.discord_include_timestamp,
        "push_interval_seconds": item.push_interval_seconds,
        "station_id": item.station_id,
        "enabled": item.enabled,
    }


def input_payload(
    item: InputCreate, input_id: str | None = None, webhook_secret_hash: str | None = None,
) -> dict[str, Any]:
    safe_id = input_id or re.sub(r"[^a-z0-9]+", "-", item.name.lower()).strip("-") or str(uuid4())
    return {
        "id": safe_id,
        "name": item.name.strip(),
        "input_type": item.input_type,
        "base_url": (str(item.audio_url).rstrip("/") if item.input_type == "acrcloud" and item.audio_url else item.file_path.strip() if item.input_type in {"vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud", "axeltech", "jazler", "zararadio"} and item.vendor_transport == "file" else str(item.base_url).rstrip("/") if item.input_type in {"vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"} and item.vendor_transport == "http" and item.base_url else f"tcp://{item.tcp_host.strip()}:{item.tcp_port}" if item.input_type in {"vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"} and item.vendor_transport == "tcp" else f"udp://0.0.0.0:{item.westwoodone_port}" if item.input_type == "westwoodone" else f"tcp://0.0.0.0:{item.scottstudio_port}" if item.input_type == "scottstudio" else f"tcp://{item.audiovault_host.strip()}:{item.audiovault_port}" if item.input_type == "audiovault" else f"tcp://{item.tcp_host.strip()}:{item.tcp_port}" if item.input_type == "tcp" else item.sambroadcaster_path.strip() if item.input_type == "sambroadcaster" else f"tcp://0.0.0.0:{item.myriadocp_tcp_port}" if item.input_type == "myriadocp_tcp" else item.file_path.strip() if item.input_type in {"file", "stationplaylist", "aeron", "radiodj", "myriadocp", "omniplayer", "axeltech", "dalet51e", "encodad", "djb", "imediatech", "jazler", "virtualdj", "nowplaying2"} else item.playitlive_path.strip() if item.input_type == "playitlive" else item.playoutone_standard_path.strip() if item.input_type == "playoutone_standard" else item.proppfrexx_path.strip() if item.input_type == "proppfrexx" else item.bsiopx_path.strip() if item.input_type == "bsiopx" else f"tcp://0.0.0.0:{item.playoutone_port}" if item.input_type == "playoutone" else f"tcp://0.0.0.0:{item.skylla_port}" if item.input_type == "skylla" else f"tcp://{item.rivendell_host.strip()}:{34290 if item.rivendell_extended else item.rivendell_port}" if item.input_type == "rivendell" else f"tcp://0.0.0.0:{item.rcszetta_port}" if item.input_type == "rcszetta" else item.zararadio_path.strip() if item.input_type == "zararadio" else item.wideorbit_nowplaying_path.strip() if item.input_type == "wideorbit" and item.wideorbit_mode == "file" else f"tcp://0.0.0.0:{item.wideorbit_nowplaying_port}" if item.input_type == "wideorbit" else f"https://api.zeno.fm/mounts/metadata/subscribe/{item.zenofm_mount_point.strip()}" if item.input_type == "zenofm" else f"{item.xdevel_protocol}://0.0.0.0:{item.xdevel_port}" if item.input_type == "xdevel" else f"/api/zenon/{safe_id}" if item.input_type == "zenon" else item.simian_path.strip() if item.input_type == "simian" else item.otsav_path.strip() if item.input_type == "otsav" else str(item.base_url).rstrip("/") if item.base_url else "https://contentdepot.prss.org" if item.input_type == "nprmetapub" else "https://spinitron.com/api" if item.input_type == "spinitron" else "https://api.openweathermap.org/data/2.5/weather" if item.input_type == "openweather" else f"mqtt://{item.mqtt_host.strip()}:{item.mqtt_port}/{item.mqtt_topic.strip()}" if item.input_type == "breakawaycd" else ""),
        "station_shortcode": item.zenofm_mount_point.strip() if item.input_type == "zenofm" else item.station_shortcode.strip(),
        "station_id": item.station_id.strip(),
        "webhook_secret_hash": webhook_secret_hash,
        "input_config": json.dumps({"request_method":item.request_method,"response_format":item.response_format,"auth_type":item.auth_type,"auth_token":item.auth_token,"auth_username":item.auth_username,"auth_password":item.auth_password,"custom_headers":item.custom_headers,"tcp_host":item.tcp_host,"tcp_port":item.tcp_port,"audiovault_host":item.audiovault_host.strip(),"audiovault_port":item.audiovault_port,"audiovault_version":item.audiovault_version,"icecast_mountpoint":item.icecast_mountpoint.strip(),"radiodj_separator":item.radiodj_separator,"playitlive_path":item.playitlive_path.strip(),"playitlive_separator":item.playitlive_separator,"playoutone_standard_path":item.playoutone_standard_path.strip(),"playoutone_standard_separator":item.playoutone_standard_separator,"proppfrexx_path":item.proppfrexx_path.strip(),"proppfrexx_separator":item.proppfrexx_separator,"file_path":item.file_path,"sambroadcaster_path":item.sambroadcaster_path.strip(),"simian_path":item.simian_path.strip(),"zararadio_path":item.zararadio_path.strip(),"zararadio_format":item.zararadio_format,"zararadio_separator":item.zararadio_separator,"zenon_item_path":item.zenon_item_path.strip(),"zenofm_mount_point":item.zenofm_mount_point.strip(),"wideorbit_mode":item.wideorbit_mode,"wideorbit_nowplaying_path":item.wideorbit_nowplaying_path.strip(),"wideorbit_upcoming_path":item.wideorbit_upcoming_path.strip(),"wideorbit_nowplaying_port":item.wideorbit_nowplaying_port,"wideorbit_upcoming_port":item.wideorbit_upcoming_port,"xdevel_protocol":item.xdevel_protocol,"xdevel_port":item.xdevel_port,"xdevel_separator":item.xdevel_separator,"xdevel_framing":item.xdevel_framing,"djb_format":item.djb_format,"file_format":("xml" if item.input_type in {"stationplaylist", "aeron", "myriadocp", "omniplayer", "axeltech", "dalet51e", "encodad", "imediatech"} else item.file_format),"field_mapping":item.field_mapping,"acrcloud_host":item.acrcloud_host.strip(),"acrcloud_access_key":item.acrcloud_access_key.strip(),"acrcloud_access_secret":item.acrcloud_access_secret,"acrcloud_sample_seconds":item.acrcloud_sample_seconds,"metapub_service_id":item.metapub_service_id.strip(),"metapub_api_key":item.metapub_api_key.strip(),"spinitron_api_key":item.spinitron_api_key.strip(),"metapub_timezone":item.metapub_timezone.strip(),"weather_api_key":item.weather_api_key.strip(),"weather_location":item.weather_location.strip(),"weather_latitude":item.weather_latitude,"weather_longitude":item.weather_longitude,"weather_units":item.weather_units,"weather_language":item.weather_language.strip(),"otsav_path":item.otsav_path.strip(),"otsav_format":item.otsav_format,"otsav_csv_has_header":item.otsav_csv_has_header,"otsav_csv_delimiter":item.otsav_csv_delimiter,"otsav_csv_mapping":item.otsav_csv_mapping,"otsav_text_pattern":item.otsav_text_pattern.strip(),"otsav_timezone":item.otsav_timezone.strip(),"playoutone_port":item.playoutone_port,"playoutone_mapping":item.playoutone_mapping,"skylla_port":item.skylla_port,"skylla_mapping":item.skylla_mapping,"rcsnexgen_port":item.rcsnexgen_port,"rcsnexgen_mapping":item.rcsnexgen_mapping,"mqtt_host":item.mqtt_host.strip(),"mqtt_port":item.mqtt_port,"mqtt_topic":item.mqtt_topic.strip(),"mqtt_username":item.mqtt_username.strip(),"mqtt_password":item.mqtt_password,"mqtt_tls":item.mqtt_tls,"mqtt_qos":item.mqtt_qos,"mqtt_mapping":item.mqtt_mapping,"bsiopx_path":item.bsiopx_path.strip(),"bsiopx_mapping":item.bsiopx_mapping,"rcszetta_port":item.rcszetta_port,"rivendell_host":item.rivendell_host.strip(),"rivendell_port":34290 if item.rivendell_extended else item.rivendell_port,"rivendell_extended":item.rivendell_extended,"scottstudio_port":item.scottstudio_port,"westwoodone_port":item.westwoodone_port,"westwoodone_format":item.westwoodone_format,"westwoodone_delimiter":item.westwoodone_delimiter,"westwoodone_mapping":item.westwoodone_mapping,"westwoodone_dps_pattern":item.westwoodone_dps_pattern,"megaseg_tcp_port":item.megaseg_tcp_port,"myriadocp_tcp_port":item.myriadocp_tcp_port,"vendor_profile":item.vendor_profile or (item.input_type if item.input_type in {"arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"} else None),"vendor_transport":item.vendor_transport}),
        "enabled": item.enabled,
        "poll_interval_seconds": item.poll_interval_seconds,
    }


async def dispatch_current_live_override(station_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    for station in latest_stations:
        key = str(station.get("station_id") or station.get("id") or "")
        if station_id != "*" and station_id not in {key, str(station.get("id") or "")}:
            continue
        active = get_active_live_override(key, now)
        state = f"{active['id']}:{active['updated_at']}" if active else None
        last_live_override_state[key] = state
        await dispatch_metadata(station)


async def _dispatch_rds_destination(
    destination: dict[str, Any], profile: dict[str, Any], metadata: dict[str, Any]
) -> None:
    output_id = str(destination["id"])
    # Serialize only this encoder. A slow/offline encoder must not delay another
    # configured RDS destination.
    lock = rds_output_locks.setdefault(output_id, asyncio.Lock())
    async with lock:
        selected_profile = str(destination.get("encoder_profile") or "uecp_rds_encoders")
        driver = get_rds_driver(selected_profile)
        sequence = last_rds_sequence.get(output_id, 0)
        if driver is None:
            result = {
                "success": False,
                "status_code": None,
                "message": (
                    f"Encoder profile '{selected_profile}' is selectable but has no verified "
                    "vendor-specific driver yet. No data was sent; choose UECP RDS Encoders "
                    "only when the target encoder is configured for UECP."
                ),
            }
        else:
            try:
                result = await driver(destination, profile, metadata, sequence)
                if selected_profile in {"uecp_rds_encoders", "2wcom_c02_rds"} and result.get("success"):
                    last_rds_sequence[output_id] = (sequence + 1) % 256
            except Exception as exc:
                result = {"success": False, "status_code": None, "message": str(exc)[:500]}
        record_output_log(
            {"id": "rds-" + output_id, "name": "RDS: " + destination["name"]},
            metadata, result, datetime.now(timezone.utc).isoformat(),
        )
        if result["success"]:
            logger.info("RDS output %s delivered metadata for station %s", destination["name"], metadata.get("station_id") or metadata.get("id"))
        else:
            logger.warning("RDS output %s failed or was skipped for station %s: %s", destination["name"], metadata.get("station_id") or metadata.get("id"), result["message"])


async def dispatch_rds_metadata(metadata: dict[str, Any]) -> None:
    """Dispatch to matching RDS encoders concurrently, serialized per encoder."""
    station_id = str(metadata.get("station_id") or metadata.get("id") or "")
    if not station_id:
        return
    profile = get_rds_profile(station_id)
    if not profile or not profile.get("enabled"):
        return
    destinations = [
        destination for destination in list_rds_outputs()
        if destination.get("enabled") and destination.get("station_id", "*") in {"*", station_id}
    ]
    if not destinations:
        return
    await asyncio.gather(
        *(_dispatch_rds_destination(destination, profile, dict(metadata)) for destination in destinations),
        return_exceptions=False,
    )



def _schedule_background_dispatch(coroutine: Any, task_name: str) -> None:
    """Keep non-critical dispatch work alive without blocking input processing."""
    task = asyncio.create_task(coroutine, name=task_name)
    background_dispatch_tasks.add(task)

    def _finished(completed: asyncio.Task) -> None:
        background_dispatch_tasks.discard(completed)
        if completed.cancelled():
            return
        error = completed.exception()
        if error is not None:
            logger.error("Background task %s failed: %s", task_name, error, exc_info=error)

    task.add_done_callback(_finished)


async def dispatch_metadata(metadata: dict[str, Any]) -> None:
    station_key = str(metadata.get("station_id") or metadata.get("id") or "")
    now = datetime.now(timezone.utc).isoformat()
    override = get_active_live_override(station_key, now)
    if override:
        metadata = {
            **metadata,
            "artist": override["artist"],
            "title": override["title"],
            "album": override["album"],
            "art": override["artwork_url"],
            "live_override_id": override["id"],
            "live_override_name": override["name"],
            "metadata_override": "live",
        }
    else:
        active = get_active_scheduled_message(station_key, now)
        if active:
            metadata = {
                **metadata,
                "artist": active["artist"],
                "title": active["title"],
                "album": active["album"],
                "art": active["artwork_url"],
                "scheduled_message_id": active["id"],
                "scheduled_message_name": active["name"],
                "metadata_override": "scheduled",
            }

    # Apply local artwork and data rules synchronously. Remote artwork providers
    # must never hold up artist/title delivery to configured outputs.
    metadata = apply_artwork(metadata, list_artwork_entries())
    metadata, accepted, applied_rules = apply_data_rules(
        metadata, list_data_rules(station_key or "*"), station_key or "*"
    )
    if not accepted:
        logger.info("Metadata filtered by data rule(s): %s", ", ".join(applied_rules))
        return
    if applied_rules:
        metadata["applied_rule_ids"] = applied_rules

    destinations = [
        item for item in list_outputs(include_secrets=True)
        if item["enabled"] and str(item.get("station_id") or "*") in {"*", station_key}
    ]
    for destination in destinations:
        # Preserve the newest event during an explicitly configured cooldown.
        pending_output_metadata[str(destination["id"])] = dict(metadata)

    # RDS is still managed exclusively through RDS Outputs, but slow encoder
    # I/O no longer blocks general metadata outputs.
    _schedule_background_dispatch(
        dispatch_rds_metadata(dict(metadata)),
        f"radio-metadata-rds-{station_key or 'unknown'}",
    )

    # Warm the artwork cache in the background. Its network latency does not
    # delay this song-change event or create a duplicate now-playing push.
    artwork_settings = get_application_settings()
    station_artwork = get_station_artwork_settings(station_key) if station_key else {}
    fallback_url = station_artwork.get("fallback_url") or artwork_settings.get("artwork_fallback_url", "")
    provider_order = station_artwork.get("provider_order") or artwork_settings.get("artwork_provider_order", ["itunes", "deezer"])
    _schedule_background_dispatch(
        lookup_artwork(dict(metadata), fallback_url=fallback_url, provider_order=provider_order),
        f"radio-metadata-artwork-{station_key or 'unknown'}",
    )

    # Trigger an immediate flush attempt. Each destination's own push interval
    # remains authoritative; the poller retries queued items when they become due.
    if destinations:
        _schedule_background_dispatch(
            flush_pending_output_metadata(),
            f"radio-metadata-output-flush-{station_key or 'unknown'}",
        )



async def flush_pending_output_metadata() -> None:
    destinations = {str(item["id"]): item for item in list_outputs(include_secrets=True) if item.get("enabled")}
    now = asyncio.get_running_loop().time()
    due: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for output_id, metadata in list(pending_output_metadata.items()):
        destination = destinations.get(output_id)
        if destination is None:
            pending_output_metadata.pop(output_id, None)
            last_output_push_at.pop(output_id, None)
            continue
        interval = max(1, min(300, int(destination.get("push_interval_seconds") or 1)))
        previous = last_output_push_at.get(output_id)
        if previous is not None and now - previous < interval:
            continue
        pending_output_metadata.pop(output_id, None)
        last_output_push_at[output_id] = now
        due.append((destination, metadata))
    if not due:
        return
    results = await asyncio.gather(*(deliver_output(destination, metadata) for destination, metadata in due), return_exceptions=True)
    for (destination, metadata), result in zip(due, results):
        if isinstance(result, Exception):
            result = {"success": False, "status_code": None, "message": str(result)[:500]}
        record_output_log(destination, metadata, result, datetime.now(timezone.utc).isoformat())
        if result["success"]:
            logger.info("Output %s delivered metadata via %s: %s", destination["name"], str(destination.get("transport") or "http").upper(), result["message"])
        else:
            # Keep the most recent metadata pending after a failed delivery.
            # setdefault preserves a newer track that arrived while this send
            # was in flight. The per-output interval above provides a retry
            # cooldown, avoiding a tight failure loop.
            pending_output_metadata.setdefault(str(destination["id"]), metadata)
            logger.warning("Output %s failed; metadata retained for retry: %s", destination["name"], result["message"])



def _read_json_path(data: Any, path: str) -> Any:
    value = data
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def _validated_field_mapping(
    config: Any,
    mapping_key: str,
    vendor: str,
) -> dict[str, str]:
    """Validate generic JSON/XML field mappings before reading metadata."""
    if not isinstance(config, dict):
        raise ValueError(f"{vendor} input configuration must be a JSON object.")
    mapping = config.get(mapping_key)
    if mapping is None or mapping == {}:
        return {}
    if not isinstance(mapping, dict):
        raise ValueError(f"{vendor} field mapping must be a JSON object.")
    if "title" not in mapping or not isinstance(mapping["title"], str) or not mapping["title"].strip():
        raise ValueError(f"{vendor} field mapping must include a non-empty title path.")
    if any(not isinstance(field, str) or not field.strip() or not isinstance(path, str)
           for field, path in mapping.items()):
        raise ValueError(f"{vendor} field mapping names must be non-empty and paths must be strings.")
    # Blank optional paths mean "do not map this field". Keep the required
    # title path strict, but let users clear optional fields in the dashboard.
    return {field: path.strip() for field, path in mapping.items() if path.strip()}


def _validated_xml_field_mapping(
    config: Any,
    mapping_key: str,
    vendor: str,
    defaults: dict[str, str],
) -> dict[str, str]:
    """Validate vendor XML mapping configuration before iterating field paths."""
    if not isinstance(config, dict):
        raise ValueError(f"{vendor} input configuration must be a JSON object.")
    mapping = config.get(mapping_key)
    if mapping is None or mapping == {}:
        return defaults
    if not isinstance(mapping, dict):
        raise ValueError(f"{vendor} field mapping must be a JSON object.")
    if not isinstance(mapping.get("title"), str) or not mapping.get("title", "").strip():
        raise ValueError(f"{vendor} title mapping must be a non-empty XML element path.")
    if any(not isinstance(field, str) or not isinstance(path, str) or not path.strip() for field, path in mapping.items()):
        raise ValueError(f"{vendor} field mapping names and paths must be non-empty strings.")
    return mapping


def _read_xml_path(root: ET.Element, path: str) -> str | None:
    """Read a simple, namespace-tolerant XML element path."""
    parts = [part for part in str(path).strip().strip("/").split("/") if part and part != "."]
    if parts and root.tag.rsplit("}", 1)[-1] == parts[0]:
        parts = parts[1:]
    node = root
    for part in parts:
        node = next((child for child in list(node) if child.tag.rsplit("}", 1)[-1] == part), None)
        if node is None:
            return None
    return "".join(node.itertext()).strip() if parts or root is not None else None


async def read_http_input(client: httpx.AsyncClient, source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    result = {"id": source["id"], "name": source["name"], "shortcode": source["id"], "input_type": "http", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("HTTP input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("HTTP input configuration must be a JSON object.")
        response_format = str(config.get("response_format") or "json").lower()
        if response_format not in {"json", "xml"}:
            response_format = "json"
        accept = "application/xml, text/xml" if response_format == "xml" else "application/json"
        custom_headers = config.get("custom_headers")
        if custom_headers is None:
            custom_headers = {}
        if not isinstance(custom_headers, dict):
            raise ValueError("HTTP custom headers must be a JSON object.")
        headers = {"Accept": accept, **custom_headers}
        auth = None
        if config.get("auth_type") == "bearer":
            headers["Authorization"] = "Bearer " + str(config.get("auth_token") or "")
        elif config.get("auth_type") == "basic":
            auth = (str(config.get("auth_username") or ""), str(config.get("auth_password") or ""))
        method = str(config.get("request_method") or "GET").upper()
        if method not in {"GET", "POST"}:
            raise ValueError("HTTP request method must be GET or POST.")
        response_bytes = bytearray()
        async with client.stream(
            method, source["base_url"], headers=headers, auth=auth,
            json={} if method == "POST" else None,
        ) as response:
            response.raise_for_status()
            content_length = response.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > 262144:
                raise ValueError("Metadata response exceeds 256 KiB.")
            async for chunk in response.aiter_bytes():
                if len(response_bytes) + len(chunk) > 262144:
                    raise ValueError("Metadata response exceeds 256 KiB.")
                response_bytes.extend(chunk)
        content = bytes(response_bytes)
        mapping = _validated_field_mapping(config, "field_mapping", "HTTP")
        if response_format == "xml":
            root = ET.fromstring(content)
            values = {key: _read_xml_path(root, path) for key, path in mapping.items()}
        else:
            data = json.loads(content)
            values = {key: _read_json_path(data, path) for key, path in mapping.items()}
        title = str(values.get("title") or "").strip()
        if not title:
            title_path = mapping.get("title", "")
            if response_format == "json":
                available = sorted(data.keys())[:12] if isinstance(data, dict) else []
                detail = f" JSON response root keys: {', '.join(available) or '(none or response is not an object)'}."
            else:
                detail = " Check the configured XML element path against the returned document."
            raise ValueError(
                f"Mapped Title field is empty or missing at path '{title_path}'.{detail}"
            )
        result.update({"online": True, "title": title, "artist": str(values.get("artist") or ""), "album": str(values.get("album") or ""), "art": str(values.get("art") or ""), "duration": _playoutone_duration(values.get("duration")), "dj": values.get("dj"), "listeners": _coerce_optional_int(values.get("listeners")), "next_title": str(values.get("next_title") or ""), "received_at": datetime.now(timezone.utc).isoformat()})
        if record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (httpx.HTTPError, ET.ParseError, ValueError, TypeError) as exc:
        result["error"] = str(exc)
    return result


def _rss_local_name(tag: str) -> str:
    return str(tag).rsplit("}", 1)[-1].split(":")[-1].lower()


def _rss_entry_datetime(entry: ET.Element) -> datetime | None:
    """Return the best available RSS/Atom publication or update timestamp."""
    for node in list(entry):
        if _rss_local_name(node.tag) not in {"updated", "published", "pubdate", "date", "issued"}:
            continue
        raw = "".join(node.itertext()).strip()
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                from email.utils import parsedate_to_datetime
                parsed = parsedate_to_datetime(raw)
            except (TypeError, ValueError, OverflowError):
                continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _rss_entry_fields(entry: ET.Element, feed_root: ET.Element) -> dict[str, str]:
    fields: dict[str, str] = {}
    for node in list(entry):
        name = _rss_local_name(node.tag)
        value = "".join(node.itertext()).strip()
        if value and name not in fields:
            fields[name] = value
        # RSS enclosures, Media RSS thumbnails/content, and Atom enclosure links
        # commonly carry artwork/audio URLs in attributes rather than text.
        url = str(node.attrib.get("url") or node.attrib.get("href") or node.attrib.get("src") or "").strip()
        if url and (name in {"enclosure", "thumbnail", "content", "image"} or (name == "link" and node.attrib.get("rel") == "enclosure")):
            fields.setdefault("image", url)
            fields.setdefault("enclosure", url)
    # Atom permits a feed-level author to apply to entries without their own author.
    if not fields.get("author"):
        for node in list(feed_root):
            if _rss_local_name(node.tag) == "author":
                author = "".join(node.itertext()).strip()
                if author:
                    fields["author"] = author
                    break
    # Common Dublin Core feeds call the author field dc:creator.
    if not fields.get("author") and fields.get("creator"):
        fields["author"] = fields["creator"]
    if not fields.get("summary") and fields.get("description"):
        fields["summary"] = fields["description"]
    if not fields.get("image"):
        fields["image"] = fields.get("thumbnail") or fields.get("enclosure") or ""
    return fields


async def read_rss_input(client: httpx.AsyncClient, source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    result = {"id": source["id"], "name": source["name"], "shortcode": source["id"], "input_type": "rss", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("RSS input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("RSS input configuration must be a JSON object.")
        feed_bytes = bytearray()
        async with client.stream(
            "GET", source["base_url"],
            headers={"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"},
        ) as response:
            response.raise_for_status()
            content_length = response.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > 262144:
                raise ValueError("RSS response exceeds 256 KiB.")
            async for chunk in response.aiter_bytes():
                if len(feed_bytes) + len(chunk) > 262144:
                    raise ValueError("RSS response exceeds 256 KiB.")
                feed_bytes.extend(chunk)
        root = ET.fromstring(bytes(feed_bytes))
        root_name = _rss_local_name(root.tag)
        if root_name == "feed":
            entries = [node for node in list(root) if _rss_local_name(node.tag) == "entry"]
            feed_root = root
        elif root_name == "rss":
            channel = next((node for node in list(root) if _rss_local_name(node.tag) == "channel"), root)
            entries = [node for node in list(channel) if _rss_local_name(node.tag) == "item"]
            feed_root = channel
        else:
            # RSS 1.0/RDF and compatible feeds place item elements below the root.
            entries = [node for node in root.iter() if _rss_local_name(node.tag) in {"item", "entry"}]
            feed_root = root
        if not entries:
            raise ValueError("The feed contains no RSS items or Atom entries.")
        # Atom does not define entry order; use the newest published/updated entry
        # when dates are available. Preserve publisher order if no entry has a date.
        dated_entries = [(stamp, index, node) for index, node in enumerate(entries) if (stamp := _rss_entry_datetime(node)) is not None]
        entry = max(dated_entries, key=lambda item: (item[0], -item[1]))[2] if dated_entries else entries[0]
        fields = _rss_entry_fields(entry, feed_root)
        mapping = config.get("field_mapping")
        if mapping is None or mapping == {}:
            mapping = {"title": "title"}
        if not isinstance(mapping, dict):
            raise ValueError("RSS field mapping must be a JSON object.")
        values = {}
        for key, path in mapping.items():
            field_name = str(path).rsplit(".", 1)[-1].split(":")[-1].lower()
            value = fields.get(field_name, "")
            if not value and field_name == "author":
                value = fields.get("creator", "")
            if not value and field_name in {"art", "artwork", "artwork_url"}:
                value = fields.get("image", "")
            values[key] = value
        title = str(values.get("title") or "").strip()
        if not title:
            raise ValueError("Mapped RSS Title field is empty or missing.")
        result.update({
            "online": True, "title": title, "artist": str(values.get("artist") or ""),
            "album": str(values.get("album") or ""), "art": str(values.get("art") or ""),
            "asset_type": str(values.get("asset_type") or ""),
            "duration": _coerce_optional_int(values.get("duration")), "dj": values.get("dj"),
            "listeners": _coerce_optional_int(values.get("listeners")), "next_title": str(values.get("next_title") or ""),
            "played_at_text": str(values.get("played_at_text") or ""),
            "filename": str(values.get("playout_id") or ""),
            "comment": str(values.get("comment") or ""),
            "category": str(values.get("category") or ""),
            "label": str(values.get("label") or ""),
            "composer": str(values.get("composer") or ""),
            "isrc": str(values.get("isrc") or ""),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (httpx.HTTPError, ET.ParseError, ValueError, TypeError) as exc:
        result["error"] = str(exc)
    return result


async def read_tcp_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    result = {"id": source["id"], "name": source["name"], "shortcode": source["id"], "input_type": "tcp", "online": False}
    writer = None
    try:
        config = json.loads(source.get("input_config") or "{}")
        if not isinstance(config, dict):
            raise ValueError("TCP input configuration must be a JSON object.")
        host = str(config.get("tcp_host") or "")
        port = int(config.get("tcp_port") or 0)
        if not host or not 1 <= port <= 65535:
            raise ValueError("TCP host or port is not configured.")
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, limit=262145), timeout=4.0)
        line = await asyncio.wait_for(reader.readline(), timeout=4.0)
        if not line:
            raise ValueError("TCP peer closed the connection without sending metadata.")
        if len(line) > 262144:
            raise ValueError("TCP metadata line exceeds 256 KiB.")
        data = json.loads(line.decode("utf-8-sig").strip())
        if not isinstance(data, dict):
            raise ValueError("TCP metadata message must be a JSON object.")
        mapping = _validated_field_mapping(config, "field_mapping", "TCP")
        values = {key: _read_json_path(data, path) for key, path in mapping.items()}
        title = str(values.get("title") or "").strip()
        if not title:
            raise ValueError("Mapped TCP Title field is empty or missing.")
        result.update({
            "online": True, "title": title, "artist": str(values.get("artist") or ""),
            "album": str(values.get("album") or ""), "art": str(values.get("art") or ""),
            "asset_type": str(values.get("asset_type") or ""),
            "duration": _coerce_optional_int(values.get("duration")), "dj": values.get("dj"),
            "listeners": _coerce_optional_int(values.get("listeners")), "next_title": str(values.get("next_title") or ""),
            "played_at_text": str(values.get("played_at_text") or ""),
            "filename": str(values.get("playout_id") or ""),
            "comment": str(values.get("comment") or ""),
            "category": str(values.get("category") or ""),
            "label": str(values.get("label") or ""),
            "composer": str(values.get("composer") or ""),
            "isrc": str(values.get("isrc") or ""),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (OSError, asyncio.TimeoutError, ValueError, TypeError, json.JSONDecodeError) as exc:
        result["error"] = str(exc) or "TCP metadata connection failed."
    finally:
        if writer is not None:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
    return result



def _coerce_optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sam_duration_seconds(value: Any) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if ":" in raw:
            parts = [float(part) for part in raw.split(":")]
            if len(parts) == 2:
                seconds = parts[0] * 60 + parts[1]
            elif len(parts) == 3:
                seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
            else:
                return None
            return max(0, min(86400, round(seconds)))
        return max(0, min(86400, int(float(raw))))
    except (TypeError, ValueError, OverflowError):
        return None


def _sam_timestamp(value: Any, fallback: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except ValueError:
        for pattern in ("%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p"):
            try:
                return datetime.strptime(raw, pattern).replace(tzinfo=timezone.utc).isoformat()
            except ValueError:
                continue
    return fallback



def _simian_duration(value: Any) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{1,2}:\d{2}", raw):
        minutes, seconds = (int(part) for part in raw.split(":"))
        total = minutes * 60 + seconds
        return total if seconds < 60 and total <= 86400 else None
    return _playoutone_duration(raw)



def _parse_zararadio_filename(value: str, mode: str, separator: str) -> tuple[str, str]:
    raw = str(value or "").strip().strip('"').strip()
    if not raw:
        raise ValueError("ZaraRadio CurrentSong.txt is empty.")
    if any(ord(character) < 32 or ord(character) == 127 for character in raw):
        raise ValueError("ZaraRadio filename contains an unsupported control character.")
    if not separator or not separator.strip() or any(ord(character) < 32 or ord(character) == 127 for character in separator):
        raise ValueError("ZaraRadio filename separator must contain printable, non-whitespace text.")
    filename = raw.replace("\\", "/").rsplit("/", 1)[-1]
    stem = Path(filename).stem
    if mode == "title-artist":
        if separator not in stem:
            raise ValueError("ZaraRadio filename does not contain the configured title/artist separator.")
        title, artist = (part.strip() for part in stem.split(separator, 1))
    elif mode == "artist-title":
        if separator not in stem:
            raise ValueError("ZaraRadio filename does not contain the configured artist/title separator.")
        artist, title = (part.strip() for part in stem.split(separator, 1))
    else:
        title, artist = stem, ""
    if not title:
        raise ValueError("ZaraRadio filename did not provide a track title.")
    return title, artist


def _read_zararadio_current_song(path: str) -> bytes:
    """Read at most one byte beyond the 64 KiB CurrentSong.txt limit."""
    with Path(path).open("rb") as handle:
        content = handle.read(65537)
    if len(content) > 65536:
        raise ValueError("ZaraRadio CurrentSong.txt exceeds 64 KiB.")
    return content


def _read_zararadio_id3(media_path: str) -> dict[str, str]:
    from mutagen import File as MutagenFile
    path = Path(media_path)
    if not path.is_file():
        raise ValueError(
            "ZaraRadio ID3 mode requires the media file path in CurrentSong.txt to be accessible "
            "to the Radio Metadata server. Mount the shared media folder or choose a filename format."
        )
    audio = MutagenFile(str(path), easy=True)
    if audio is None or not audio.tags:
        raise ValueError("No readable ID3-style metadata tags were found in the current ZaraRadio media file.")
    def first_tag(*keys: str) -> str:
        for key in keys:
            values = audio.tags.get(key)
            if values:
                return str(values[0]).strip()
        return ""
    title = first_tag("title")
    artist = first_tag("artist", "albumartist")
    album = first_tag("album")
    if not title:
        raise ValueError("The current ZaraRadio media file has no ID3 title tag.")
    return {"title": title, "artist": artist, "album": album}


async def read_zararadio_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read ZaraRadio 1.6.2 CurrentSong.txt and optionally extract media ID3 tags."""
    station_id = str(source.get("station_id") or source.get("station_shortcode") or source["id"])
    result: dict[str, Any] = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "zararadio", "online": False,
    }
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("ZaraRadio input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("ZaraRadio input configuration must be a JSON object.")
        path = str(config.get("zararadio_path") or source.get("base_url") or "").strip()
        mode = str(config.get("zararadio_format") or "id3")
        separator = str(config.get("zararadio_separator") or " - ")
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute ZaraRadio CurrentSong.txt path is required.")
        current_file = Path(path)
        if not current_file.is_file():
            raise ValueError(f"ZaraRadio CurrentSong.txt was not found: {path}")
        content = await asyncio.to_thread(_read_zararadio_current_song, str(current_file))
        lines = content.decode("utf-8-sig").strip().splitlines()
        if not lines or not lines[0].strip():
            raise ValueError("ZaraRadio CurrentSong.txt is empty or has no current item.")
        current_item = lines[0].strip().strip('"')
        if mode == "id3":
            tags = await asyncio.to_thread(_read_zararadio_id3, current_item)
            title, artist = tags["title"], tags["artist"]
            album = tags["album"]
        elif mode in {"title-artist", "artist-title"}:
            title, artist = _parse_zararadio_filename(current_item, mode, separator)
            album = ""
        else:
            raise ValueError("ZaraRadio text format must be ID3, title-artist, or artist-title.")
        received_at = datetime.now(timezone.utc).isoformat()
        result.update({
            "online": True, "title": title, "artist": artist, "album": album,
            "filename": current_item, "received_at": received_at,
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, received_at)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ImportError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result


async def read_simian_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read BSI Simian Pro 2.3's documented Dynamic HTML XML export."""
    station_id = str(source.get("station_id") or source["id"])
    result: dict[str, Any] = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "simian", "online": False,
    }
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("Simian input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("Simian input configuration must be a JSON object.")
        path = str(config.get("simian_path") or source.get("base_url") or "").strip()
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute Simian Dynamic HTML XML output path is required.")

        def read_limited_file() -> bytes:
            with Path(path).open("rb") as handle:
                return handle.read(262145)

        content = await asyncio.to_thread(read_limited_file)
        if len(content) > 262144:
            raise ValueError("Simian Dynamic HTML XML file exceeds 256 KiB.")
        root = ET.fromstring(content.decode("utf-8-sig"))
        if root.tag.rsplit("}", 1)[-1].casefold() != "metanow":
            raise ValueError('Expected Simian XML root element "MetaNow".')
        values = {
            key: next(
                ("".join(node.itertext()).strip() for node in root.iter()
                 if node is not root and node.tag.rsplit("}", 1)[-1].casefold() == key.casefold()),
                "",
            )
            for key in ("Type", "StartTimestamp", "Duration", "Title", "Artist", "Album", "Filename")
        }
        title = str(values.get("Title") or "").strip()
        if not title:
            raise ValueError("Simian XML Title is empty; check the Dynamic HTML template.")
        received_at = datetime.now(timezone.utc).isoformat()
        metadata = {
            **result, "online": True,
            "title": title, "artist": str(values.get("Artist") or "").strip(),
            "album": str(values.get("Album") or "").strip(),
            "duration": _simian_duration(values.get("Duration")),
            "asset_type": str(values.get("Type") or "").strip() or "Music",
            "filename": str(values.get("Filename") or "").strip(),
            "played_at_text": str(values.get("StartTimestamp") or "").strip(),
            "received_at": received_at,
        }
        if record_history:
            metadata["metadata_changed"] = record_now_playing(metadata, received_at)
        result.update(metadata)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result


async def read_sambroadcaster_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read SAM Broadcaster PRO's documented SAMBroadcaster XML HTML Output file."""
    result = {"id": source["id"], "name": source["name"], "shortcode": source.get("station_shortcode") or source["id"], "input_type": "sambroadcaster", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("SAM Broadcaster input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("SAM Broadcaster input configuration must be a JSON object.")
        path = str(config.get("sambroadcaster_path") or source.get("base_url") or "")
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute SAM Broadcaster Now Playing XML path is required.")
        def read_limited_file() -> bytes:
            # Read at most one byte beyond the limit so a large or growing
            # output file cannot be loaded fully into memory.
            with Path(path).open("rb") as handle:
                return handle.read(262145)

        content = await asyncio.to_thread(read_limited_file)
        if len(content) > 262144:
            raise ValueError("SAM Broadcaster XML file exceeds 256 KiB.")
        try:
            root = ET.fromstring(content.decode("utf-8-sig"))
        except ET.ParseError:
            # SAM rewrites its HTML Output file on track changes. A poll can
            # land between truncate and write; retry once after the writer settles.
            await asyncio.sleep(0.1)
            content = await asyncio.to_thread(read_limited_file)
            if len(content) > 262144:
                raise ValueError("SAM Broadcaster XML file exceeds 256 KiB.")
            root = ET.fromstring(content.decode("utf-8-sig"))
        if root.tag.rsplit("}", 1)[-1].casefold() != "sambroadcaster":
            raise ValueError("Expected a SAMBroadcaster XML root element.")
        values = {
            key: _read_xml_path(root, key)
            for key in ("title", "artist", "duration", "startTime", "assetType", "playoutId")
        }
        title = str(values.get("title") or "").strip()
        if not title:
            raise ValueError("SAM Broadcaster XML title is empty; check the HTML Output template.")
        received_at = datetime.now(timezone.utc).isoformat()
        played_at = _sam_timestamp(values.get("startTime"), received_at)
        result.update({
            "online": True,
            "title": title,
            "artist": str(values.get("artist") or "").strip(),
            "duration": _sam_duration_seconds(values.get("duration")),
            "asset_type": str(values.get("assetType") or "").strip(),
            "playout_id": str(values.get("playoutId") or "").strip(),
            "received_at": played_at,
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, played_at)
    except json.JSONDecodeError:
        result["error"] = "SAM Broadcaster input configuration is invalid JSON."
    except (OSError, UnicodeDecodeError, ValueError, ET.ParseError) as exc:
        result["error"] = str(exc)
    return result


def _read_imediatech_xml(root: ET.Element) -> dict[str, Any]:
    """Extract current and next entries from the documented iMediaTouch PlayList XML."""
    entries = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "entry"]
    if not entries:
        raise ValueError("iMediaTouch XML contains no PlayList Entry records.")

    def field(entry: ET.Element, name: str) -> str:
        value = next((v for k, v in entry.attrib.items() if k.rsplit("}", 1)[-1].lower() == name.lower()), None)
        if value is None:
            child = next((node for node in list(entry) if node.tag.rsplit("}", 1)[-1].lower() == name.lower()), None)
            value = "".join(child.itertext()).strip() if child is not None else ""
        return str(value or "").strip()

    current = next((entry for entry in entries if field(entry, "Type").lower() == "playing"), None)
    if current is None:
        current = next((entry for entry in entries if field(entry, "Event") == "00"), None)
    if current is None and len(entries) == 1:
        current = entries[0]
    if current is None:
        raise ValueError("iMediaTouch XML has no entry marked as currently Playing (Type=Playing or Event=00).")

    next_entry = next((entry for entry in entries if entry is not current and field(entry, "Type").lower() == "not played"), None)
    if next_entry is None:
        current_index = entries.index(current)
        next_entry = next((entry for entry in entries[current_index + 1:] if entry is not current), None)

    duration_ms = _coerce_optional_int(field(current, "Duration"))
    return {
        "artist": field(current, "Artist"),
        "title": field(current, "Title"),
        "album": field(current, "Album"),
        "asset_type": field(current, "Category"),
        "duration": round(duration_ms / 1000) if duration_ms is not None else None,
        "next_title": field(next_entry, "Title") if next_entry is not None else "",
    }


def _read_jazler_xml(root: ET.Element) -> dict[str, Any]:
    """Read the current Event/Song record from Jazler RadioStar 2 or SOHO NowOnAir.xml."""
    def local_name(node: ET.Element) -> str:
        return node.tag.rsplit("}", 1)[-1].lower()

    events = [node for node in root.iter() if local_name(node) == "event"]
    event = next((node for node in events if (node.attrib.get("status") or "").strip().lower() == "happening"), events[0] if events else None)
    if event is None:
        raise ValueError("Jazler NowOnAir.xml does not contain a current Event element.")
    song = next((node for node in event.iter() if local_name(node) == "song"), None)
    if song is None:
        raise ValueError("Jazler current Event does not contain a Song element.")
    def child(parent: ET.Element, name: str) -> ET.Element | None:
        return next((node for node in list(parent) if local_name(node) == name.lower()), None)
    def value(node: ET.Element | None, *attributes: str) -> str:
        if node is None:
            return ""
        for attribute in attributes:
            candidate = node.attrib.get(attribute)
            if candidate is not None and candidate.strip():
                return candidate.strip()
        return "".join(node.itertext()).strip()
    artist_node = child(song, "Artist")
    album_node = child(song, "Album")
    media_node = next((node for node in song.iter() if local_name(node) == "media"), None)
    title = value(song, "title") or value(child(song, "Title"))
    artist = value(artist_node, "name", "artist")
    album = value(album_node, "name", "title")
    runtime = media_node.attrib.get("runTime", "") if media_node is not None else ""
    duration = None
    if runtime:
        try:
            if ":" in runtime:
                minutes, seconds = runtime.split(":", 1)
                duration = int(float(minutes) * 60 + float(seconds))
            else:
                duration = round(float(runtime))
        except (TypeError, ValueError):
            duration = None
    if not title:
        title = value(child(event, "Announcement"), "Display")
    if not title:
        raise ValueError("Jazler current Song does not contain a title.")
    return {"artist": artist, "title": title, "album": album, "duration": duration, "asset_type": (event.attrib.get("eventType") or "").strip()}

def _read_aeron_xml(root: ET.Element) -> dict[str, Any]:
    """Read AerOn Studio's documented ExchangeFormat XML on-air export."""
    def local_name(node: ET.Element) -> str:
        return node.tag.rsplit("}", 1)[-1].casefold()

    def field(node: ET.Element | None, name: str) -> str:
        if node is None:
            return ""
        for key, value in node.attrib.items():
            if key.rsplit("}", 1)[-1].casefold() == name.casefold() and str(value).strip():
                return str(value).strip()
        child = next((item for item in list(node) if local_name(item) == name.casefold()), None)
        return "".join(child.itertext()).strip() if child is not None else ""

    # AerOn's XML on-air template emits the active item as TrackInfo.
    current = next((node for node in root.iter() if local_name(node) == "trackinfo"), None)
    if current is None:
        raise ValueError("AerOn Studio XML does not contain the active TrackInfo item. Enable the XML OnAir export template.")
    title = field(current, "Title")
    if not title:
        raise ValueError("AerOn Studio active TrackInfo item does not contain a Title attribute or element.")

    raw_duration = field(current, "TrackLength") or field(current, "Duration")
    duration = None
    if raw_duration:
        try:
            if ":" in raw_duration:
                parts = raw_duration.split(":")
                if len(parts) == 2:
                    minutes, seconds = parts
                    duration = round(float(minutes) * 60 + float(seconds))
                elif len(parts) == 3:
                    hours, minutes, seconds = parts
                    duration = round(float(hours) * 3600 + float(minutes) * 60 + float(seconds))
            else:
                duration = max(0, round(float(raw_duration)))
        except (TypeError, ValueError):
            duration = None

    next_item = next((node for node in root.iter() if local_name(node) == "trackinfonext"), None)
    return {
        "artist": field(current, "Artist"),
        "title": title,
        "album": field(current, "Album"),
        "duration": duration,
        "asset_type": field(current, "SongType") or field(current, "Type"),
        "next_title": field(next_item, "Title"),
        "playout_id": field(current, "AudioID") or field(current, "Filename"),
    }


def _read_stationplaylist_xml(root: ET.Element, mapping: dict[str, Any]) -> dict[str, Any]:
    """Extract the current item from a StationPlaylist Studio Now Playing XML template."""
    allowed = {"artist", "title", "album", "duration", "asset_type", "dj", "listeners", "next_title", "art", "playout_id"}
    paths = {
        "artist": "StationPlaylist/artist",
        "title": "StationPlaylist/title",
        "album": "StationPlaylist/album",
        "duration": "StationPlaylist/duration",
        "asset_type": "StationPlaylist/type",
        "playout_id": "StationPlaylist/filename",
    }
    # Honor user-supplied XML paths while retaining the StationPlaylist template defaults.
    values = {
        key: _read_xml_path(root, str(mapping.get(key) or paths.get(key) or ""))
        for key in allowed
        if mapping.get(key) or key in paths
    }
    title = str(values.get("title") or "").strip()
    if not title:
        raise ValueError("StationPlaylist XML Title is empty or missing. Check the Now Playing XML template and Title field mapping.")

    raw_type = str(values.get("asset_type") or "").strip()
    type_names = {
        "0": "Song", "1": "Spot", "2": "Jingle", "3": "Break Note",
        "4": "Live DJ", "5": "Stream", "7": "Voice Intro", "8": "Voice Outro",
        "9": "Voice Track", "10": "Commercial Intro", "11": "Commercial",
    }
    start_text = _read_xml_path(root, "StationPlaylist/starttime") or _read_xml_path(root, "starttime") or ""
    filename = _read_xml_path(root, "StationPlaylist/filename") or _read_xml_path(root, "filename") or ""
    values.update({
        "title": title,
        "artist": str(values.get("artist") or "").strip(),
        "album": str(values.get("album") or "").strip(),
        "duration": _playoutone_duration(values.get("duration")),
        "asset_type": type_names.get(raw_type, raw_type),
        "playout_id": str(values.get("playout_id") or filename).strip(),
        "played_at_text": str(start_text).strip(),
        "comment": _read_xml_path(root, "StationPlaylist/comment") or "",
        "category": _read_xml_path(root, "StationPlaylist/category") or "",
        "label": _read_xml_path(root, "StationPlaylist/label") or "",
        "composer": _read_xml_path(root, "StationPlaylist/composer") or "",
        "isrc": _read_xml_path(root, "StationPlaylist/isrc") or "",
    })
    return values


async def read_file_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    result = {"id": source["id"], "name": source["name"], "shortcode": source["id"], "input_type": source.get("input_type", "file"), "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("Metadata file input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("Metadata file input configuration must be a JSON object.")
        path = str(config.get("file_path") or source.get("base_url") or "").strip()
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute metadata file path is required.")
        def read_limited_file() -> bytes:
            with Path(path).open("rb") as handle:
                return handle.read(262145)

        content = await asyncio.to_thread(read_limited_file)
        if len(content) > 262144:
            raise ValueError("Metadata file exceeds 256 KiB.")
        text_content = content.decode("utf-8-sig")
        file_format = str(config.get("file_format") or "json").lower()
        if source.get("input_type") == "virtualdj":
            lines = [line.strip() for line in text_content.splitlines() if line.strip()]
            entries = []
            pending_extinf = ""
            pending_duration = None
            for line in lines:
                if line.upper().startswith("#EXTINF:"):
                    info = line.split(",", 1)
                    pending_extinf = info[1].strip() if len(info) > 1 else ""
                    try:
                        parsed_duration = int(info[0].split(":", 1)[1].strip())
                        pending_duration = parsed_duration if parsed_duration >= 0 else None
                    except (ValueError, IndexError):
                        pending_duration = None
                elif line.startswith("#"):
                    continue
                else:
                    entries.append((line, pending_extinf, pending_duration))
                    pending_extinf = ""
                    pending_duration = None
            if not entries:
                raise ValueError("VirtualDJ history M3U contains no played-track entries.")
            media_path, extinf, duration = entries[-1]
            normalized_path = media_path.replace("\\\\", "/").replace("\\", "/")
            filename = Path(normalized_path).stem
            label = extinf or filename
            artist, title = "", label
            if " - " in label:
                artist, title = (part.strip() for part in label.split(" - ", 1))
            elif " - " in filename:
                artist, title = (part.strip() for part in filename.split(" - ", 1))
            else:
                title = filename or label
            if not title:
                raise ValueError("VirtualDJ history entry does not contain a track title.")
            values = {"artist": artist, "title": title, "duration": duration, "playout_id": media_path}
        elif source.get("input_type") == "djb":
            djb_format = str(config.get("djb_format") or "titlegyor").lower()
            lines = [line.strip() for line in text_content.splitlines() if line.strip()]
            if not lines:
                raise ValueError("DJB now-playing file is empty.")
            if djb_format == "nowplay":
                if len(lines) < 2:
                    raise ValueError("DJB nowplay.txt must contain Artist on the first line and Title on the second line.")
                artist, title = lines[0], lines[1]
                duration = None
            elif djb_format == "titlegyor":
                line = lines[0]
                if " - " not in line:
                    raise ValueError("DJB titlegyor.txt must use the format Artist - Title (M:SS).")
                artist, track = (part.strip() for part in line.split(" - ", 1))
                duration = None
                if track.endswith(")") and " (" in track:
                    possible_title, possible_time = track.rsplit(" (", 1)
                    clock = possible_time[:-1]
                    if ":" in clock:
                        minutes, seconds = clock.split(":", 1)
                        if minutes.isdigit() and seconds.isdigit() and 0 <= int(seconds) < 60:
                            track = possible_title.strip()
                            duration = int(minutes) * 60 + int(seconds)
                title = track
            else:
                raise ValueError("DJB format must be titlegyor or nowplay.")
            values = {"artist": artist, "title": title, "duration": duration}
        elif file_format == "xml":
            root = ET.fromstring(text_content)
            if source.get("input_type") == "aeron":
                values = _read_aeron_xml(root)
            elif source.get("input_type") == "imediatech":
                values = _read_imediatech_xml(root)
            elif source.get("input_type") == "jazler":
                values = _read_jazler_xml(root)
            elif source.get("input_type") == "stationplaylist":
                mapping = _validated_field_mapping(config, "field_mapping", "StationPlaylist")
                values = _read_stationplaylist_xml(root, mapping)
            else:
                mapping = _validated_field_mapping(config, "field_mapping", "Metadata file")
                values = {key: _read_xml_path(root, field_path) for key, field_path in mapping.items()}
        elif file_format == "json":
            data = json.loads(text_content)
            if not isinstance(data, dict):
                raise ValueError("Metadata file must contain a JSON object.")
            mapping = _validated_field_mapping(config, "field_mapping", "Metadata file")
            values = {key: _read_json_path(data, field_path) for key, field_path in mapping.items()}
        else:
            raise ValueError("Metadata file format must be JSON or XML.")
        title = str(values.get("title") or "").strip()
        if not title:
            raise ValueError("Mapped file Title field is empty or missing.")
        result.update({
            "online": True, "title": title, "artist": str(values.get("artist") or ""),
            "album": str(values.get("album") or ""), "art": str(values.get("art") or ""),
            "asset_type": str(values.get("asset_type") or ""),
            "playout_id": str(values.get("playout_id") or ""),
            "duration": _playoutone_duration(values.get("duration")), "dj": values.get("dj"),
            "listeners": _coerce_optional_int(values.get("listeners")), "next_title": str(values.get("next_title") or ""),
            "played_at_text": str(values.get("played_at_text") or ""),
            "filename": str(values.get("filename") or values.get("playout_id") or ""),
            "comment": str(values.get("comment") or ""),
            "category": str(values.get("category") or ""),
            "label": str(values.get("label") or ""),
            "composer": str(values.get("composer") or ""),
            "isrc": str(values.get("isrc") or ""),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result


async def read_radiodj_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read the plain-text file exported by RadioDJ's Now Playing Info plugin."""
    result = {"id": source["id"], "name": source["name"], "shortcode": source["id"], "input_type": "radiodj", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("RadioDJ input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("RadioDJ input configuration must be a JSON object.")
        path = str(config.get("file_path") or source.get("base_url") or "")
        separator = str(config.get("radiodj_separator") or " - ")
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute RadioDJ now-playing text file path is required.")
        def read_limited_file() -> bytes:
            with Path(path).open("rb") as handle:
                return handle.read(65537)

        content = await asyncio.to_thread(read_limited_file)
        if len(content) > 65536:
            raise ValueError("RadioDJ now-playing text file exceeds 64 KiB.")
        exported_title = content.decode("utf-8-sig").strip().splitlines()
        if not exported_title or not exported_title[0].strip():
            raise ValueError("RadioDJ now-playing text file is empty.")
        line = exported_title[0].strip()
        artist, title = "", line
        if separator and separator in line:
            artist, title = (part.strip() for part in line.split(separator, 1))
        if not title:
            raise ValueError("RadioDJ export did not contain a track title.")
        result.update({
            "online": True, "title": title, "artist": artist,
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (OSError, UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result


async def read_playitlive_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read a PlayIt Live Tools > Now Playing text-file target."""
    result = {"id": source["id"], "name": source["name"], "shortcode": source.get("station_id") or source["id"], "station_id": source.get("station_id") or source["id"], "input_type": "playitlive", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("PlayIt Live input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("PlayIt Live input configuration must be a JSON object.")
        path = str(config.get("playitlive_path") or source.get("base_url") or "").strip()
        separator = str(config.get("playitlive_separator") or "|||")
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute PlayIt Live Now Playing text-file path is required.")
        source_file = Path(path)
        if not source_file.is_file():
            raise ValueError(f"PlayIt Live Now Playing file was not found: {path}")
        def read_limited_file() -> bytes:
            with source_file.open("rb") as handle:
                return handle.read(65537)

        content = await asyncio.to_thread(read_limited_file)
        if len(content) > 65536:
            raise ValueError("PlayIt Live Now Playing file exceeds 64 KiB.")
        lines = content.decode("utf-8-sig").strip().splitlines()
        if not lines or not lines[0].strip():
            raise ValueError("PlayIt Live Now Playing file is empty or has no active track.")
        fields = [part.strip() for part in lines[0].split(separator)]
        if len(fields) < 2:
            raise ValueError("PlayIt Live file does not match the configured template. Set the Text File template to {{artist}}|||{{title}}|||{{genre}}|||{{duration}}|||{{type}}|||{{startedUtc}}.")
        artist, title = fields[0], fields[1]
        if not title:
            raise ValueError("PlayIt Live template did not provide a track title.")
        duration = None
        if len(fields) > 3 and fields[3]:
            try:
                duration = max(0, int(float(fields[3])))
            except ValueError:
                pass
        received_at = datetime.now(timezone.utc).isoformat()
        if len(fields) > 5 and fields[5]:
            try:
                stamp = datetime.fromisoformat(fields[5].replace("Z", "+00:00"))
                if stamp.tzinfo is not None:
                    received_at = stamp.astimezone(timezone.utc).isoformat()
            except ValueError:
                pass
        result.update({"online": True, "artist": artist, "title": title, "genre": fields[2] if len(fields) > 2 else "", "duration": duration, "asset_type": fields[4] if len(fields) > 4 else "Music", "received_at": received_at})
        if record_history:
            result["metadata_changed"] = record_now_playing(result, received_at)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result


async def read_playoutone_standard_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read a PlayoutONE Monitor Text File output using Standard-compatible tags."""
    result = {"id": source["id"], "name": source["name"], "shortcode": source.get("station_id") or source["id"], "station_id": source.get("station_id") or source["id"], "input_type": "playoutone_standard", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("PlayoutONE Standard input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("PlayoutONE Standard input configuration must be a JSON object.")
        path = str(config.get("playoutone_standard_path") or source.get("base_url") or "").strip()
        separator = str(config.get("playoutone_standard_separator") or "|||")
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute PlayoutONE Standard Monitor Text File path is required.")
        source_file = Path(path)
        if not source_file.is_file():
            raise ValueError(f"PlayoutONE Standard metadata file was not found: {path}")
        def read_limited_file() -> bytes:
            with source_file.open("rb") as handle:
                return handle.read(65537)

        content = await asyncio.to_thread(read_limited_file)
        if len(content) > 65536:
            raise ValueError("PlayoutONE Standard metadata file exceeds 64 KiB.")
        lines = content.decode("utf-8-sig").strip().splitlines()
        if not lines or not lines[0].strip():
            raise ValueError("PlayoutONE Standard metadata file is empty or has no active track.")
        fields = [part.strip() for part in lines[0].split(separator)]
        if len(fields) < 2:
            raise ValueError("PlayoutONE Standard file does not match the configured Monitor Text File format. Use %%Artist%%|||%%Title%%|||%%Album%%|||%%AirtimeUTC%%.")
        artist, title = fields[0], fields[1]
        if not title:
            raise ValueError("PlayoutONE Standard metadata did not provide a track title.")
        received_at = datetime.now(timezone.utc).isoformat()
        if len(fields) > 3 and fields[3]:
            try:
                stamp = datetime.fromisoformat(fields[3].replace("Z", "+00:00"))
                if stamp.tzinfo is not None:
                    received_at = stamp.astimezone(timezone.utc).isoformat()
            except ValueError:
                pass
        result.update({"online": True, "artist": artist, "title": title, "album": fields[2] if len(fields) > 2 else "", "received_at": received_at, "asset_type": "Music"})
        if record_history:
            result["metadata_changed"] = record_now_playing(result, received_at)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result

async def read_proppfrexx_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read a ProppFrexx OnAir EXEC_WRITE_FILE now-playing export."""
    result = {"id": source["id"], "name": source["name"], "shortcode": source.get("station_id") or source["id"], "station_id": source.get("station_id") or source["id"], "input_type": "proppfrexx", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("ProppFrexx input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("ProppFrexx input configuration must be a JSON object.")
        path = str(config.get("proppfrexx_path") or source.get("base_url") or "").strip()
        separator = str(config.get("proppfrexx_separator") or "|||")
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute ProppFrexx OnAir metadata file path is required.")
        source_file = Path(path)
        if not source_file.is_file():
            raise ValueError(f"ProppFrexx OnAir metadata file was not found: {path}")
        def read_limited_file() -> bytes:
            with source_file.open("rb") as handle:
                return handle.read(65537)

        content = await asyncio.to_thread(read_limited_file)
        if len(content) > 65536:
            raise ValueError("ProppFrexx OnAir metadata file exceeds 64 KiB.")
        lines = content.decode("utf-8-sig").strip().splitlines()
        if not lines or not lines[0].strip():
            raise ValueError("ProppFrexx OnAir metadata file is empty; no current track was exported.")
        fields = [part.strip() for part in lines[0].split(separator)]
        if len(fields) < 2:
            raise ValueError("ProppFrexx OnAir file does not match the configured template. Use ${plstrackartistcurrent}|||${plstracktitlecurrent}|||${plstrackalbumcurrent}|||${effectivestart}.")
        artist, title = fields[0], fields[1]
        if not title:
            raise ValueError("ProppFrexx OnAir metadata did not provide a track title.")
        received_at = datetime.now(timezone.utc).isoformat()
        if len(fields) > 3 and fields[3]:
            try:
                stamp = datetime.fromisoformat(fields[3].replace("Z", "+00:00"))
                if stamp.tzinfo is not None:
                    received_at = stamp.astimezone(timezone.utc).isoformat()
            except ValueError:
                pass
        result.update({"online": True, "artist": artist, "title": title, "album": fields[2] if len(fields) > 2 else "", "received_at": received_at, "asset_type": "Music"})
        if record_history:
            result["metadata_changed"] = record_now_playing(result, received_at)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result

async def read_icecast_input(client: httpx.AsyncClient, source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    result = {"id": source["id"], "name": source["name"], "shortcode": source["id"], "input_type": "icecast", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("Icecast input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("Icecast input configuration must be a JSON object.")
        mountpoint = str(config.get("icecast_mountpoint") or "").strip()
        if not mountpoint.startswith("/"):
            raise ValueError("An Icecast mountpoint beginning with / is required.")
        chunks: list[bytes] = []
        response_size = 0
        async with client.stream("GET", source["base_url"], headers={"Accept": "application/json"}) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                response_size += len(chunk)
                if response_size > 262144:
                    raise ValueError("Icecast status response exceeds 256 KiB.")
                chunks.append(chunk)
        data = json.loads(b"".join(chunks))
        if not isinstance(data, dict):
            raise ValueError("Icecast status response must be a JSON object.")
        stats = data.get("icestats") or data
        raw_sources = stats.get("source") if isinstance(stats, dict) else None
        if isinstance(raw_sources, dict):
            source_list = [raw_sources]
        elif isinstance(raw_sources, list):
            source_list = raw_sources
        else:
            source_list = []
        selected = None
        for candidate in source_list:
            if not isinstance(candidate, dict):
                continue
            listen_url = str(candidate.get("listenurl") or "")
            listen_path = urlsplit(listen_url).path if listen_url else ""
            candidate_mount = str(candidate.get("mount") or candidate.get("mountpoint") or listen_path).strip()
            if candidate_mount == mountpoint:
                selected = candidate
                break
        if selected is None:
            raise ValueError(f"Icecast mountpoint {mountpoint} is not currently active.")
        title_value = str(selected.get("title") or "").strip()
        artist = str(selected.get("artist") or "").strip()
        title = title_value
        if title_value and not artist and " - " in title_value:
            artist, title = title_value.split(" - ", 1)
            artist, title = artist.strip(), title.strip()
        if not title:
            raise ValueError("The selected Icecast mountpoint has no current song title metadata.")
        result.update({
            "online": True, "title": title, "artist": artist,
            "album": str(selected.get("album") or ""),
            "art": str(selected.get("artwork") or selected.get("art") or ""),
            "listeners": _coerce_optional_int(selected.get("listeners")),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (httpx.HTTPError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result



async def read_npr_composer_input(client: httpx.AsyncClient, source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read the legacy NPR Composer 2 public widget API for a configured UCS ID."""
    ucs = str(source.get("station_shortcode") or "").strip()
    station_id = str(source.get("station_id") or source["id"])
    result: dict[str, Any] = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "nprcomposer", "online": False,
    }
    try:
        if not re.fullmatch(r"[A-Fa-f0-9]{24}", ucs):
            raise ValueError("NPR Composer 2 UCS / widget ID must be 24 hexadecimal characters.")
        endpoint = f"https://api.composer.nprstations.org/v1/widget/{ucs}/now"
        async with client.stream(
            "GET",
            endpoint,
            params={"format": "json", "style": "v2", "show_song": "true"},
            headers={"Accept": "application/json"},
        ) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > 524288:
                    raise ValueError("NPR Composer response exceeds 512 KiB.")
                chunks.append(chunk)
            bounded_response = httpx.Response(
                response.status_code,
                headers=response.headers,
                content=b"".join(chunks),
                request=response.request,
            )
        data = bounded_response.json()
        if not isinstance(data, dict):
            raise ValueError("NPR Composer response must be a JSON object.")
        on_now = data.get("onNow") or data.get("on_now") or {}
        if not isinstance(on_now, dict):
            on_now = {}
        song = on_now.get("song") or data.get("song") or data.get("Track") or {}
        if not isinstance(song, dict):
            song = {}
        program = on_now.get("program") or data.get("program") or {}
        if not isinstance(program, dict):
            program = {}
        title = str(song.get("trackName") or song.get("title") or song.get("name") or "").strip()
        artist = str(song.get("artistName") or song.get("artist") or song.get("composerName") or "").strip()
        album = str(song.get("collectionName") or song.get("album") or "").strip()
        artwork = str(
            song.get("artworkUrl600") or song.get("artworkUrl100")
            or song.get("AlbumArt") or song.get("artwork_url") or ""
        ).strip()
        raw_duration = song.get("_duration", song.get("duration"))
        duration = _coerce_optional_int(raw_duration)
        if duration is not None and "_duration" in song and duration > 86400:
            duration = round(duration / 1000)
        if duration is not None and not 0 <= duration <= 86400:
            duration = None
        program_name = str(program.get("name") or program.get("program_name") or "").strip()
        program_format = str(program.get("program_format") or program.get("format") or "").strip()
        program_id = str(program.get("program_id") or program.get("id") or "").strip()
        if not title and program_name:
            title = program_name
            asset_type = "Program"
        else:
            asset_type = "Song" if title else ""
        if not title:
            raise ValueError("NPR Composer returned no current song or program title.")
        result.update({
            "online": True, "title": title, "artist": artist, "album": album,
            "art": artwork, "duration": duration, "asset_type": asset_type,
            "dj": str(program.get("host") or program.get("presenter") or "").strip() or None,
            "program_name": program_name, "program_format": program_format,
            "program_id": program_id,
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        result["error"] = str(exc)
    return result


def _spi_local_name(tag: str) -> str:
    return tag.rsplit('}', 1)[-1].split(':')[-1]


def _spi_child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in list(element) if _spi_local_name(child.tag) == name), None)


def _spi_text(element: ET.Element | None, *names: str) -> str:
    if element is None:
        return ''
    for name in names:
        child = _spi_child(element, name)
        if child is not None and (child.text or '').strip():
            return child.text.strip()
    return ''


def _spi_duration_seconds(value: str) -> int | None:
    value = (value or '').strip()
    match = re.fullmatch(r'P(?:(?P<days>\d+(?:\.\d+)?)D)?(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?', value)
    if not match:
        return None
    parts = {key: float(raw or 0) for key, raw in match.groupdict().items()}
    seconds = parts['days'] * 86400 + parts['hours'] * 3600 + parts['minutes'] * 60 + parts['seconds']
    return max(0, round(seconds)) if seconds <= 86400 * 14 else None


def _spi_datetime(value: str) -> datetime | None:
    value = (value or '').strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _spi_media_url(element: ET.Element | None) -> str:
    if element is None:
        return ''
    for node in element.iter():
        if _spi_local_name(node.tag) == 'multimedia':
            value = str(node.attrib.get('url') or node.attrib.get('uri') or (node.text or '')).strip()
            if value.startswith(('https://', 'http://')):
                return value
    return ''


def _spi_contributor(element: ET.Element | None) -> str:
    if element is None:
        return ''
    for node in element.iter():
        if _spi_local_name(node.tag) == 'credit' and node.attrib.get('role', '').lower() in {'contributor', 'presenter', 'host'}:
            person = next((child for child in node.iter() if _spi_local_name(child.tag) in {'person', 'organization'} and (child.text or '').strip()), None)
            if person is not None:
                return person.text.strip()
    return ''


def _spi_programme_window(programme: ET.Element) -> tuple[datetime | None, int | None]:
    for node in programme.iter():
        if _spi_local_name(node.tag) == 'time':
            start = _spi_datetime(node.attrib.get('time', ''))
            duration = _spi_duration_seconds(node.attrib.get('duration', ''))
            if start:
                return start, duration
    return None, None


def _spi_event_window(event: ET.Element, programme_start: datetime) -> tuple[datetime | None, int | None]:
    for node in event.iter():
        if _spi_local_name(node.tag) == 'relativeTime':
            offset = _spi_duration_seconds(node.attrib.get('time', ''))
            duration = _spi_duration_seconds(node.attrib.get('duration', ''))
            if offset is not None:
                return programme_start + timedelta(seconds=offset), duration
        if _spi_local_name(node.tag) == 'time':
            start = _spi_datetime(node.attrib.get('time', ''))
            duration = _spi_duration_seconds(node.attrib.get('duration', ''))
            if start:
                return start, duration
    return None, None


async def read_spinitron_input(client: httpx.AsyncClient, source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read the latest station spin from the Spinitron v2 API."""
    station_id = str(source.get("station_id") or source["id"])
    result: dict[str, Any] = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "spinitron", "online": False,
    }
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("Spinitron input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("Spinitron input configuration must be a JSON object.")
        api_key = str(config.get("spinitron_api_key") or "").strip()
        if not api_key:
            raise ValueError("Spinitron station API key is missing. Add it from Admin → Automation & API.")
        base_url = str(source.get("base_url") or "https://spinitron.com/api").rstrip("/")
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or parsed.hostname != "spinitron.com" or parsed.path not in {"", "/api"} or parsed.query or parsed.fragment:
            raise ValueError("Spinitron API URL must be https://spinitron.com/api.")
        async with client.stream(
            "GET",
            f"{base_url}/spins",
            params={"count": 1},
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        ) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > 524288:
                    raise ValueError("Spinitron response exceeds 512 KiB.")
                chunks.append(chunk)
            bounded_response = httpx.Response(
                response.status_code,
                headers=response.headers,
                content=b"".join(chunks),
                request=response.request,
            )
        data = bounded_response.json()
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("Spinitron response did not contain the expected spins items list.")
        if not data["items"]:
            raise ValueError("Spinitron returned no recent spins for this station.")
        spin = data["items"][0]
        if not isinstance(spin, dict):
            raise ValueError("Spinitron returned an invalid spin record.")
        title, artist = str(spin.get("song") or "").strip(), str(spin.get("artist") or "").strip()
        if not title or not artist:
            raise ValueError("The latest Spinitron spin is missing its song title or artist.")
        started = _spi_datetime(str(spin.get("start") or ""))
        timezone_name = str(spin.get("timezone") or "America/New_York")
        try:
            zone = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            zone = ZoneInfo("America/New_York")
        result.update({"online": True, "title": title, "artist": artist,
            "album": str(spin.get("release") or "").strip(),
            "genre": str(spin.get("genre") or "").strip(),
            "label": str(spin.get("label") or "").strip(),
            "composer": str(spin.get("composer") or "").strip(),
            "played_at": started.isoformat() if started else None,
            "spin_id": spin.get("id"), "spin_timezone": timezone_name,
            "received_at": datetime.now(timezone.utc).isoformat()})
        if started:
            result["spin_start_local"] = started.astimezone(zone).isoformat()
        if record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        result["error"] = str(exc)
    return result


async def read_npr_metapub_input(client: httpx.AsyncClient, source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    '''Read NPR PRSS National MetaPub RadioDNS Program Information (PI).'''
    fqdn = str(source.get('station_shortcode') or '').strip().lower()
    destination_id = str(source.get('station_id') or source['id'])
    result: dict[str, Any] = {'id': source['id'], 'name': source['name'], 'shortcode': destination_id, 'station_id': destination_id, 'input_type': 'nprmetapub', 'online': False}
    try:
        try:
            config = json.loads(source.get('input_config') or '{}')
        except json.JSONDecodeError as exc:
            raise ValueError('NPR MetaPub input configuration is invalid JSON.') from exc
        if not isinstance(config, dict):
            raise ValueError('NPR MetaPub input configuration must be a JSON object.')
        service_id = str(config.get('metapub_service_id') or 'streams').strip()
        api_key = str(config.get('metapub_api_key') or '').strip()
        timezone_name = str(config.get('metapub_timezone') or 'America/Chicago').strip()
        if not api_key:
            raise ValueError('NPR MetaPub National PI requires the API client ID issued by NPR Distribution.')
        if not re.fullmatch(r'(?=.{1,253}$)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', fqdn) or '..' in fqdn:
            raise ValueError('A valid MetaPub FQDN from the Service Information document is required.')
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', service_id):
            raise ValueError('Invalid MetaPub service ID.')
        zone = ZoneInfo(timezone_name)
        now = datetime.now(timezone.utc)
        guide_date = now.astimezone(zone).strftime('%Y%m%d')
        base_url = str(source.get('base_url') or 'https://contentdepot.prss.org').rstrip('/')
        endpoint = f'{base_url}/radiodns/spi/3.1/id/{fqdn}/{service_id}/{guide_date}_PI.xml'
        async with client.stream(
            'GET',
            endpoint,
            headers={'Accept': 'application/xml', 'x-radiodnsspi-api-key': api_key},
        ) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > 2097152:
                    raise ValueError('NPR MetaPub PI document exceeds 2 MiB.')
                chunks.append(chunk)
            document = b''.join(chunks)
        root = ET.fromstring(document)
        programmes = [node for node in root.iter() if _spi_local_name(node.tag) == 'programme']
        active = []
        for programme in programmes:
            start, duration = _spi_programme_window(programme)
            if not start or not duration:
                continue
            end = start + timedelta(seconds=duration)
            if start <= now < end:
                active.append((programme, start, duration, end))
        if not active:
            raise ValueError('The NPR MetaPub PI document contains no programme active at the current time.')
        programme, programme_start, programme_duration, programme_end = active[0]
        programme_name = _spi_text(programme, 'longName', 'mediumName', 'shortName') or 'NPR PRSS Program'
        programme_description = _spi_text(_spi_child(programme, 'mediaDescription'), 'longDescription', 'shortDescription')
        programme_art = _spi_media_url(_spi_child(programme, 'mediaDescription'))
        events = [node for node in list(programme) if _spi_local_name(node.tag) == 'programmeEvent']
        active_events = []
        future_events = []
        for event in events:
            event_start, event_duration = _spi_event_window(event, programme_start)
            if not event_start or not event_duration:
                continue
            event_end = event_start + timedelta(seconds=event_duration)
            if event_start <= now < event_end:
                active_events.append((event, event_start, event_duration, event_end))
            elif event_start > now:
                future_events.append((event, event_start, event_duration, event_end))
        if active_events:
            event = active_events[0][0]
            duration = active_events[0][2]
            title = _spi_text(event, 'longName', 'mediumName', 'shortName') or programme_name
            description_node = _spi_child(event, 'mediaDescription')
            description = _spi_text(description_node, 'longDescription', 'shortDescription') or programme_description
            artwork = _spi_media_url(description_node) or programme_art
            artist = _spi_contributor(event) or _spi_contributor(programme)
            asset_type = 'Story'
        else:
            title, duration, description, artwork = programme_name, programme_duration, programme_description, programme_art
            artist = _spi_contributor(programme)
            asset_type = 'Program'
        future_events.sort(key=lambda value: value[1])
        next_title = _spi_text(future_events[0][0], 'longName', 'mediumName', 'shortName') if future_events else ''
        program_id = str(programme.attrib.get('id') or programme.attrib.get('shortId') or '')
        result.update({'online': True, 'title': title, 'artist': artist, 'album': '', 'art': artwork, 'duration': duration, 'asset_type': asset_type, 'dj': artist or None, 'program_name': programme_name, 'program_id': program_id, 'description': description, 'program_format': _spi_text(_spi_child(programme, 'genre')), 'next_title': next_title, 'received_at': datetime.now(timezone.utc).isoformat(), 'program_start': programme_start.isoformat(), 'program_end': programme_end.isoformat()})
        if record_history:
            result['metadata_changed'] = record_now_playing(result, result['received_at'])
    except (httpx.HTTPError, ValueError, TypeError, KeyError, ET.ParseError, ZoneInfoNotFoundError) as exc:
        result['error'] = str(exc)
    return result

async def read_openweather_input(client: httpx.AsyncClient, source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read current conditions from the OpenWeather Current Weather API."""
    result: dict[str, Any] = {
        "id": source["id"], "name": source["name"],
        "shortcode": source.get("station_id") or source["id"],
        "station_id": source.get("station_id") or source["id"],
        "input_type": "openweather", "online": False,
    }
    api_key = ""
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("OpenWeather input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("OpenWeather input configuration must be a JSON object.")
        api_key = str(config.get("weather_api_key") or "").strip()
        latitude = float(config["weather_latitude"])
        longitude = float(config["weather_longitude"])
        location = str(config.get("weather_location") or "").strip()
        units = str(config.get("weather_units") or "imperial")
        language = str(config.get("weather_language") or "en")
        if not api_key:
            raise ValueError("OpenWeather requires an API key from your OpenWeather account.")
        if not location or not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
            raise ValueError("OpenWeather requires a location name and valid latitude/longitude coordinates.")
        if units not in {"standard", "metric", "imperial"}:
            raise ValueError("Invalid OpenWeather units setting.")
        async with client.stream(
            "GET",
            str(source.get("base_url") or "https://api.openweathermap.org/data/2.5/weather"),
            params={"lat": latitude, "lon": longitude, "appid": api_key, "units": units, "lang": language},
            headers={"Accept": "application/json"},
        ) as response:
            if response.status_code == 401:
                raise ValueError("OpenWeather rejected the API key. Check that it is correct and activated.")
            if response.status_code == 429:
                raise ValueError("OpenWeather rate limit reached. Check your plan and polling interval.")
            response.raise_for_status()
            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > 262144:
                    raise ValueError("OpenWeather response exceeds 256 KiB.")
                chunks.append(chunk)
            bounded_response = httpx.Response(
                response.status_code,
                headers=response.headers,
                content=b"".join(chunks),
                request=response.request,
            )
        payload = bounded_response.json()
        if not isinstance(payload, dict):
            raise ValueError("OpenWeather returned an invalid JSON response.")
        weather_items = payload.get("weather") or []
        if not weather_items or not isinstance(weather_items[0], dict):
            raise ValueError("OpenWeather returned no current weather condition.")
        condition = str(weather_items[0].get("description") or weather_items[0].get("main") or "").strip()
        if not condition:
            raise ValueError("OpenWeather response is missing the weather description.")
        main_data = payload.get("main") or {}
        if not isinstance(main_data, dict) or main_data.get("temp") is None:
            raise ValueError("OpenWeather response is missing the current temperature.")
        temperature = float(main_data["temp"])
        feels_like = main_data.get("feels_like")
        symbol = "°F" if units == "imperial" else "°C" if units == "metric" else " K"
        title = f"{condition[:1].upper() + condition[1:]} · {temperature:g}{symbol}"
        place = str(payload.get("name") or location)
        system_data = payload.get("sys") or {}
        if not isinstance(system_data, dict):
            raise ValueError("OpenWeather returned an invalid system/location object.")
        country = str(system_data.get("country") or "")
        place_label = f"{place}, {country}" if country else place
        humidity = main_data.get("humidity")
        wind = payload.get("wind") or {}
        wind_speed = wind.get("speed") if isinstance(wind, dict) else None
        wind_unit = "mph" if units == "imperial" else "m/s"
        details = []
        if feels_like is not None:
            details.append(f"Feels like {float(feels_like):g}{symbol.strip()}")
        if humidity is not None:
            details.append(f"Humidity {humidity}%")
        if wind_speed is not None:
            details.append(f"Wind {float(wind_speed):g} {wind_unit}")
        description = " · ".join(details)
        icon_code = str(weather_items[0].get("icon") or "").strip()
        artwork = f"https://openweathermap.org/img/wn/{icon_code}@2x.png" if re.fullmatch(r"[0-9]{2}[dn]", icon_code) else ""
        observed = payload.get("dt")
        received_at = datetime.fromtimestamp(int(observed), timezone.utc).isoformat() if observed else datetime.now(timezone.utc).isoformat()
        result.update({
            "online": True, "title": title, "artist": place_label,
            "album": description, "art": artwork, "asset_type": "Weather",
            "program_name": f"Weather — {place_label}", "program_format": str((weather_items[0].get("main") or "Weather")),
            "description": description, "temperature": temperature, "weather_condition": condition,
            "humidity": humidity, "wind_speed": wind_speed, "weather_location": place_label,
            "received_at": received_at,
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, received_at)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        error = str(exc)
        if api_key:
            error = error.replace(api_key, "[redacted]")
        result["error"] = error
    return result


async def read_otsav_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Read the latest on-air item from an OtsAV daily CSV or TXT play log.

    OtsAV's published documentation does not define a stable public column/line
    schema, so CSV columns and TXT named capture groups are configured by users.
    """
    result: dict[str, Any] = {
        "id": source["id"], "name": source["name"],
        "shortcode": source.get("station_id") or source["id"],
        "station_id": source.get("station_id") or source["id"],
        "input_type": "otsav", "online": False,
    }
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("OtsAV input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("OtsAV input configuration must be a JSON object.")
        configured_path = str(config.get("otsav_path") or source.get("base_url") or "").strip()
        file_format = str(config.get("otsav_format") or "auto").lower()
        if not configured_path or not Path(configured_path).is_absolute():
            raise ValueError("An absolute OtsAV play-log file path or log directory is required.")
        today = datetime.now().strftime("%Y-%m-%d")
        path = Path(configured_path.replace("{date}", today))
        if path.is_dir():
            formats = ("csv", "txt") if file_format == "auto" else (file_format,)
            candidates = [path / f"{today}-playlog.{suffix}" for suffix in formats]
            path = next((candidate for candidate in candidates if candidate.is_file()), candidates[0])
        elif file_format == "auto":
            file_format = path.suffix.lower().lstrip(".")
        if file_format == "auto":
            file_format = path.suffix.lower().lstrip(".")
        if file_format not in {"csv", "txt"}:
            raise ValueError("OtsAV play-log format must be CSV or TXT.")
        if not path.is_file():
            raise ValueError(f"OtsAV play log was not found: {path}. Enable logging in OtsAV and check today's YYYY-MM-DD-playlog.{file_format} file.")
        size = path.stat().st_size
        if size <= 0:
            raise ValueError("OtsAV play log is empty; wait for an item to play to air.")
        tail_size = 262144
        def read_tail() -> str:
            with path.open("rb") as handle:
                handle.seek(max(0, size - tail_size))
                raw = handle.read(tail_size)
            decoded = raw.decode("utf-8-sig")
            if size > tail_size:
                first_newline = decoded.find("\n")
                decoded = decoded[first_newline + 1:] if first_newline >= 0 else decoded
            return decoded
        content = await asyncio.to_thread(read_tail)
        values: dict[str, Any] = {}
        if file_format == "csv":
            delimiter = str(config.get("otsav_csv_delimiter") or ",")
            mapping = config.get("otsav_csv_mapping")
            if mapping is None or mapping == {}:
                mapping = {}
            if not isinstance(mapping, dict):
                raise ValueError("OtsAV CSV field mapping must be a JSON object.")
            allowed_mapping_fields = {"artist", "title", "album", "duration", "timestamp", "art", "asset_type"}
            if set(mapping) - allowed_mapping_fields:
                raise ValueError("OtsAV CSV field mapping contains an unsupported metadata field.")
            if any(not isinstance(column, str) or not column.strip() for column in mapping.values()):
                raise ValueError("OtsAV CSV column mappings must be non-empty text values.")
            if not isinstance(mapping.get("artist"), str) or not mapping["artist"].strip():
                raise ValueError("OtsAV CSV mapping must include a non-empty Artist column.")
            if not isinstance(mapping.get("title"), str) or not mapping["title"].strip():
                raise ValueError("OtsAV CSV mapping must include a non-empty Title column.")
            has_header = bool(config.get("otsav_csv_has_header", True))
            rows = list(csv.reader(io.StringIO(content), delimiter=delimiter))
            if not rows:
                raise ValueError("OtsAV CSV play log contains no records.")
            if has_header:
                header = [cell.strip().lstrip("\ufeff") for cell in rows[0]]
                if not header:
                    raise ValueError("OtsAV CSV header is empty.")
                indexes = {name.casefold(): index for index, name in enumerate(header)}
                data_rows = rows[1:]
                def get_csv_value(row: list[str], field: str) -> str:
                    key = str(mapping.get(field) or "").strip()
                    index = indexes.get(key.casefold())
                    return row[index].strip() if index is not None and index < len(row) else ""
            else:
                data_rows = rows
                def get_csv_value(row: list[str], field: str) -> str:
                    key = str(mapping.get(field) or "").strip()
                    if not key:
                        return ""
                    if not key.isdigit():
                        raise ValueError(f"OtsAV CSV mapping for {field} must be a zero-based column number when header mode is disabled.")
                    index = int(key)
                    return row[index].strip() if index < len(row) else ""
            row = next((candidate for candidate in reversed(data_rows) if any(cell.strip() for cell in candidate)), None)
            if row is None:
                raise ValueError("OtsAV CSV play log has no played-item rows yet.")
            values = {field: get_csv_value(row, field) for field in ("artist", "title", "album", "duration", "timestamp", "art", "asset_type")}
        else:
            pattern = str(config.get("otsav_text_pattern") or "")
            if not pattern:
                raise ValueError("Configure the OtsAV TXT line pattern with named artist and title groups.")
            compiled = re.compile(pattern)
            match = next((match for line in reversed(content.splitlines()) if (match := compiled.search(line))), None)
            if match is None:
                raise ValueError("No OtsAV TXT play-log line matched the configured pattern. Check the named groups and actual log format.")
            values = match.groupdict()
        title = str(values.get("title") or "").strip()
        artist = str(values.get("artist") or "").strip()
        if not title:
            raise ValueError("The latest OtsAV play-log record has no mapped title. Check your CSV columns or TXT pattern.")
        if not artist:
            raise ValueError("The latest OtsAV play-log record has no mapped artist. Check your CSV columns or TXT pattern.")
        timestamp_value = str(values.get("timestamp") or "").strip()
        timestamp = None
        if timestamp_value:
            try:
                timestamp = datetime.fromisoformat(timestamp_value.replace("Z", "+00:00"))
                if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                    timestamp = timestamp.replace(tzinfo=ZoneInfo(str(config.get("otsav_timezone") or "UTC")))
            except ValueError:
                timestamp = None
        received_at = timestamp.isoformat() if timestamp else datetime.now(timezone.utc).isoformat()
        duration_value = values.get("duration")
        duration = None
        if duration_value not in (None, ""):
            try:
                duration_float = float(str(duration_value).strip())
                if 0 <= duration_float <= 86400:
                    duration = int(duration_float)
            except (TypeError, ValueError):
                duration = None
        result.update({
            "online": True, "artist": artist, "title": title,
            "album": str(values.get("album") or "").strip(),
            "duration": duration, "art": str(values.get("art") or "").strip(),
            "asset_type": str(values.get("asset_type") or "Music").strip() or "Music",
            "received_at": received_at,
        })
        if record_history:
            result["metadata_changed"] = record_now_playing(result, received_at)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, csv.Error, re.error) as exc:
        result["error"] = str(exc)
    return result


async def read_bsiopx_file_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    """Poll a BSI OpX XML metadata export file using configurable element paths."""
    result = {"id": source["id"], "name": source["name"], "shortcode": source.get("station_id") or source["id"], "station_id": source.get("station_id") or source["id"], "input_type": "bsiopx", "online": False}
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("BSI OpX input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("BSI OpX input configuration must be a JSON object.")
        path = str(config.get("bsiopx_path") or source.get("base_url") or "").strip()
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute BSI OpX XML metadata file path is required.")
        source_file = Path(path)
        if not source_file.is_file():
            raise ValueError(f"BSI OpX XML metadata file was not found: {path}")
        def read_limited_file() -> bytes:
            with source_file.open("rb") as handle:
                return handle.read(65537)

        content = await asyncio.to_thread(read_limited_file)
        if len(content) > 65536:
            raise ValueError("BSI OpX XML metadata file exceeds 64 KiB.")
        root = ET.fromstring(content)
        mapping = _validated_field_mapping(config, "bsiopx_mapping", "BSI OpX")
        if not mapping:
            mapping = {"artist": "artist", "title": "title"}
        values = {field: _read_xml_path(root, element_path) for field, element_path in mapping.items()}
        title = str(values.get("title") or "").strip()
        if not title:
            raise ValueError("The configured BSI OpX XML title element is empty or missing. Check the XML field mapping.")
        received_at = datetime.now(timezone.utc).isoformat()
        result.update({"online": True, "artist": str(values.get("artist") or "").strip(), "title": title,
            "album": str(values.get("album") or "").strip(), "art": str(values.get("art") or "").strip(),
            "duration": _playoutone_duration(values.get("duration")),
            "asset_type": str(values.get("asset_type") or "Music").strip() or "Music",
            "dj": str(values.get("dj") or "").strip() or None,
            "next_title": str(values.get("next_title") or "").strip(), "received_at": received_at})
        if record_history:
            result["metadata_changed"] = record_now_playing(result, received_at)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result


async def read_station(client: httpx.AsyncClient, source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    input_type = str(source.get("input_type") or "")
    config: dict[str, Any] = {}
    if input_type in {"wideorbit", "skylla", "rcsnexgen", "westwoodone", "myriadocp_tcp", "vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"}:
        try:
            config = json.loads(source.get("input_config") or "{}")
            if not isinstance(config, dict):
                raise ValueError("configuration must be a JSON object")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return {
                "id": source["id"], "name": source["name"],
                "station_id": source.get("station_id") or source["id"],
                "input_type": input_type, "online": False,
                "error": f"{input_type} input configuration is invalid: {exc}",
            }
    if source.get("input_type") == "audiovault":
        return {"id": source["id"], "name": source["name"], "input_type": "audiovault", "online": False, "error": "AudioVault uses a persistent TCP metadata feed; the live worker manages this connection."}
    if source.get("input_type") == "wideorbit":
        if config.get("wideorbit_mode", "file") == "tcp":
            return {"id": source["id"], "name": source["name"], "station_id": source.get("station_id") or source["id"], "input_type": "wideorbit", "online": False, "error": "WideOrbit is configured for TCP/XML push. Send a Start Play event to the configured Now Playing port."}
        return await read_wideorbit_file_input(source, record_history=record_history)
    if source.get("input_type") == "zenofm":
        return {"id": source["id"], "name": source["name"], "station_id": source.get("station_id") or source["id"], "shortcode": source.get("station_shortcode") or "", "input_type": "zenofm", "online": False, "error": "Zeno.FM uses a persistent Server-Sent Events metadata subscription; the live worker manages this connection."}
    if source.get("input_type") == "zararadio":
        return await read_zararadio_input(source, record_history=record_history)
    if source.get("input_type") == "simian":
        return await read_simian_input(source, record_history=record_history)
    if source.get("input_type") == "otsav":
        return await read_otsav_input(source, record_history=record_history)
    if source.get("input_type") == "playitlive":
        return await read_playitlive_input(source, record_history=record_history)
    if source.get("input_type") == "playoutone_standard":
        return await read_playoutone_standard_input(source, record_history=record_history)
    if source.get("input_type") == "proppfrexx":
        return await read_proppfrexx_input(source, record_history=record_history)
    if source.get("input_type") == "bsiopx":
        return await read_bsiopx_file_input(source, record_history=record_history)
    if source.get("input_type") == "playoutone":
        return {"id": source["id"], "name": source["name"], "input_type": "playoutone", "online": False, "error": "PlayoutONE Pro is a TCP push input. Send a metadata update from PlayoutONE Monitor to verify it."}
    if source.get("input_type") == "skylla":
        port = int(config.get("skylla_port") or 3605)
        return {"id": source["id"], "name": source["name"], "station_id": source.get("station_id") or source["id"], "input_type": "skylla", "online": False, "error": f"Skylla is a TCP/XML push input. The Smarts external program sends XML to TCP port {port}; wait for a current-track update to verify it."}
    if source.get("input_type") == "rcszetta":
        return {"id": source["id"], "name": source["name"], "input_type": "rcszetta", "online": False, "error": "RCS Zetta is a TCP push input. Send a Zetta Lite Now Playing Export message to verify it."}
    if source.get("input_type") == "rcsnexgen":
        port = int(config.get("rcsnexgen_port") or 3606)
        return {"id": source["id"], "name": source["name"], "station_id": source.get("station_id") or source["id"], "input_type": "rcsnexgen", "online": False, "error": f"RCS NexGen is a TCP/XML push input. Send a configured NexGen XML export to TCP port {port}; wait for a current-track update to verify it."}
    if source.get("input_type") == "rivendell":
        return {"id": source["id"], "name": source["name"], "input_type": "rivendell", "online": False, "error": "Rivendell PAD is a persistent TCP feed. It reconnects automatically and reports online after receiving a valid padUpdate."}
    if source.get("input_type") == "westwoodone":
        port = int(config.get("westwoodone_port") or 54574)
        return {"id": source["id"], "name": source["name"], "station_id": source.get("station_id") or source["id"], "input_type": "westwoodone", "online": False, "error": f"WestwoodOne Satellite is a UDP push input. Send a configured DPS= or delimited now-playing datagram to UDP port {port} to verify it."}
    if source.get("input_type") == "scottstudio":
        return {"id": source["id"], "name": source["name"], "input_type": "scottstudio", "online": False, "error": "Scott Studio SS32 is a TCP push input. Configure SS32 Now Playing with Host Mode Off and IP routing Format E to this server and port."}
    if source.get("input_type") == "myriadocp_tcp":
        port = int(config.get("myriadocp_tcp_port") or 3604)
        return {"id": source["id"], "name": source["name"], "station_id": source.get("station_id") or source["id"], "input_type": "myriadocp_tcp", "online": False, "error": f"Myriad OCP Pro is a TCP/XML push input. Send the MetaRadioNow template to TCP port {port} to verify it."}
    if source.get("input_type") == "openweather":
        return await read_openweather_input(client, source, record_history=record_history)
    if source.get("input_type") == "nprmetapub":
        return await read_npr_metapub_input(client, source, record_history=record_history)
    if source.get("input_type") == "spinitron":
        return await read_spinitron_input(client, source, record_history=record_history)
    if source.get("input_type") == "nprcomposer":
        return await read_npr_composer_input(client, source, record_history=record_history)
    if source.get("input_type") == "radiodj":
        return await read_radiodj_input(source, record_history=record_history)
    if source.get("input_type") == "icecast":
        return await read_icecast_input(client, source, record_history=record_history)
    if source.get("input_type") == "acrcloud":
        return await recognize_stream(client, source, record_history=record_history)
    if source.get("input_type") in {"vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"}:
        transport = config.get("vendor_transport", "file")
        if transport == "file":
            adapter = {**source, "input_type": "file"}
            result = await read_file_input(adapter, record_history=record_history)
        elif transport == "http":
            adapter = {**source, "input_type": "http"}
            result = await read_http_input(client, adapter, record_history=record_history)
        elif transport == "tcp":
            adapter = {**source, "input_type": "tcp"}
            result = await read_tcp_input(adapter, record_history=record_history)
        else:
            return {"id": source["id"], "name": source["name"], "input_type": source.get("input_type"), "online": False, "error": "Choose a supported vendor transport."}
        result["input_type"] = source.get("input_type")
        result["vendor_profile"] = config.get("vendor_profile") or source.get("input_type")
        result["vendor_transport"] = transport
        return result
    if source.get("input_type") == "http":
        return await read_http_input(client, source, record_history=record_history)
    if source.get("input_type") == "rss":
        return await read_rss_input(client, source, record_history=record_history)
    if source.get("input_type") == "tcp":
        return await read_tcp_input(source, record_history=record_history)
    if source.get("input_type") == "sambroadcaster":
        return await read_sambroadcaster_input(source, record_history=record_history)
    if source.get("input_type") in {"file", "stationplaylist", "aeron", "myriadocp", "omniplayer", "axeltech", "dalet51e", "encodad", "djb", "imediatech", "jazler", "virtualdj", "nowplaying2"}:
        return await read_file_input(source, record_history=record_history)
    if input_type != "azuracast":
        return {
            "id": source.get("id", "unknown-input"),
            "name": source.get("name", "Unknown input"),
            "station_id": source.get("station_id") or source.get("id", "unknown-input"),
            "input_type": input_type,
            "online": False,
            "error": f"No input handler is registered for connector type '{input_type or 'unknown'}'.",
        }

    endpoint = f"{source['base_url'].rstrip('/')}/api/nowplaying/{source['station_shortcode']}"
    result: dict[str, Any] = {
        "id": source["id"], "name": source["name"],
        "shortcode": source["station_shortcode"], "input_type": source["input_type"],
        "online": False,
    }
    try:
        async with client.stream("GET", endpoint, headers={"Accept-Encoding": "identity"}) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > 1048576:
                    raise ValueError("AzuraCast now-playing response exceeds 1 MiB.")
                chunks.append(chunk)
            bounded_response = httpx.Response(
                response.status_code,
                headers=response.headers,
                content=b"".join(chunks),
                request=response.request,
            )
        data = bounded_response.json()
        if not isinstance(data, dict):
            raise ValueError("AzuraCast now-playing response must be a JSON object.")
        current = data.get("now_playing") or {}
        if not isinstance(current, dict):
            raise ValueError("AzuraCast now_playing data must be a JSON object.")
        song = current.get("song") or {}
        if not isinstance(song, dict):
            raise ValueError("AzuraCast current song data must be a JSON object.")
        live = data.get("live") or {}
        if not isinstance(live, dict):
            raise ValueError("AzuraCast live data must be a JSON object.")
        listeners = data.get("listeners") or {}
        if not isinstance(listeners, dict):
            raise ValueError("AzuraCast listeners data must be a JSON object.")
        playing_next = data.get("playing_next") or {}
        if not isinstance(playing_next, dict):
            raise ValueError("AzuraCast playing_next data must be a JSON object.")
        upcoming = playing_next.get("song") or {}
        if not isinstance(upcoming, dict):
            raise ValueError("AzuraCast upcoming song data must be a JSON object.")
        result.update({
            "online": bool(data.get("is_online", True)),
            "title": song.get("title") or "Unknown title",
            "artist": song.get("artist") or "Unknown artist",
            "album": song.get("album") or "",
            "art": song.get("art") or "",
            "duration": song.get("duration"),
            "elapsed": current.get("elapsed"),
            "remaining": current.get("remaining"),
            "next_title": upcoming.get("title"),
            "is_live": bool(live.get("is_live")),
            "dj": live.get("streamer_name") if live.get("is_live") else None,
            "listeners": listeners.get("current"),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        if result["online"] and record_history:
            result["metadata_changed"] = record_now_playing(result, result["received_at"])
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        result["error"] = str(exc)
    return result


async def poll_sources(due_only: bool = False) -> list[dict[str, Any]]:
    global latest_stations, last_polled
    async with poll_lock:
        all_enabled_inputs = [item for item in list_inputs() if item["enabled"]]
        sources = [item for item in all_enabled_inputs if item["input_type"] in {"azuracast", "http", "rss", "tcp", "file", "stationplaylist", "aeron", "bsiopx", "myriadocp", "omniplayer", "virtualdj", "sambroadcaster", "icecast", "radiodj", "nprcomposer", "nprmetapub", "spinitron", "openweather", "otsav", "playitlive", "playoutone_standard", "proppfrexx", "simian", "dalet51e", "encodad", "djb", "imediatech", "nowplaying2", "vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud", "acrcloud", "axeltech", "jazler", "zararadio"} or (item["input_type"] == "wideorbit" and item.get("wideorbit_mode", "file") == "file")]
        active_ids = {item["id"] for item in all_enabled_inputs}
        latest_by_id = {item["id"]: item for item in latest_stations if item["id"] in active_ids}
        now = asyncio.get_running_loop().time()
        if due_only:
            sources_to_read = [item for item in sources if now - last_polled.get(item["id"], 0) >= item["poll_interval_seconds"]]
        else:
            sources_to_read = sources
        changed_ids: set[str] = set()
        if sources_to_read:
            timeout = httpx.Timeout(25.0, connect=8.0) if any(item["input_type"] == "acrcloud" for item in sources_to_read) else httpx.Timeout(8.0, connect=4.0)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                # Public input listings deliberately omit connector secrets. Load the
                # private configuration only for the internal polling operation.
                configured_sources = [
                    {**item, **(get_input(item["id"]) or {})}
                    for item in sources_to_read
                ]
                values = await asyncio.gather(*(read_station(client, item) for item in configured_sources))
            for item, value in zip(sources_to_read, values):
                if value.get("error"):
                    logger.warning(
                        "Input %s (%s) polling failed: %s",
                        item.get("name") or item["id"], item.get("input_type"), value["error"],
                    )
                if value.get("metadata_changed") and value.get("online"):
                    changed_ids.add(value["id"])
                    logger.info(
                        "Input %s detected a track change: %s - %s",
                        item.get("name") or item["id"], value.get("artist") or "Unknown artist",
                        value.get("title") or "Unknown title",
                    )
                latest_by_id[item["id"]] = value
                last_polled[item["id"]] = now
        latest_stations = [latest_by_id[item["id"]] for item in all_enabled_inputs if item["id"] in latest_by_id]
        if changed_ids:
            all_schedules = list_input_schedules()
            scheduled_source_ids = {item["input_id"] for item in all_schedules if item["enabled"]}
            scheduled_station_ids = {item["station_id"] for item in all_schedules if item["enabled"]}
            handled_sources: set[str] = set(scheduled_source_ids)
            profiles = list_merge_profiles()
            for profile in profiles:
                priorities = profile.get("priorities") or {}
                configured_ids = set(profile.get("source_ids") or [])
                if not configured_ids:
                    configured_ids = {source_id for ids in priorities.values() for source_id in ids}
                if not configured_ids:
                    configured_ids = {item["id"] for item in sources}
                affected = changed_ids & configured_ids
                if not affected:
                    continue
                merge_sources = [item for item in latest_stations if item["id"] in configured_ids]
                if not merge_sources:
                    continue
                merged = merge_metadata(merge_sources, priorities, profile.get("fallback") or {})
                merged["id"] = profile["station_id"]
                merged["name"] = next((item["name"] for item in merge_sources if item["id"] == profile["station_id"]), profile["station_id"])
                merged["shortcode"] = next((item["shortcode"] for item in merge_sources if item["id"] == profile["station_id"]), profile["station_id"])
                merged["online"] = any(item.get("online") for item in merge_sources)
                await dispatch_metadata(merged)
                handled_sources.update(affected)
            for source_id in changed_ids - handled_sources:
                source = next((item for item in latest_stations if item["id"] == source_id), None)
                if source:
                    await dispatch_metadata(source)
        return latest_stations


async def poll_once() -> list[dict[str, Any]]:
    return await poll_sources(due_only=False)


wideorbit_servers: dict[str, asyncio.AbstractServer] = {}
xdevel_servers: dict[str, asyncio.AbstractServer] = {}
xdevel_server_configs: dict[str, str] = {}
xdevel_udp_transports: dict[str, asyncio.DatagramTransport] = {}
xdevel_udp_configs: dict[str, str] = {}
wideorbit_server_configs: dict[str, str] = {}
rivendell_tasks: dict[str, asyncio.Task] = {}
rivendell_task_configs: dict[str, str] = {}
zenofm_tasks: dict[str, asyncio.Task] = {}
zenofm_task_configs: dict[str, str] = {}
audiovault_tasks: dict[str, asyncio.Task] = {}
audiovault_task_configs: dict[str, str] = {}
megaseg_servers: dict[str, asyncio.AbstractServer] = {}
megaseg_server_configs: dict[str, str] = {}
myriadocp_tcp_servers: dict[str, asyncio.AbstractServer] = {}
myriadocp_tcp_server_configs: dict[str, str] = {}

playoutone_servers: dict[str, asyncio.AbstractServer] = {}
playoutone_server_configs: dict[str, str] = {}
skylla_servers: dict[str, asyncio.AbstractServer] = {}
skylla_server_configs: dict[str, str] = {}
rcszetta_servers: dict[str, asyncio.AbstractServer] = {}
rcszetta_server_configs: dict[str, str] = {}
scottstudio_servers: dict[str, asyncio.AbstractServer] = {}
scottstudio_server_configs: dict[str, str] = {}
westwoodone_transports: dict[str, asyncio.DatagramTransport] = {}
westwoodone_transport_configs: dict[str, str] = {}

def _playoutone_duration(value: Any) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if re.fullmatch(r"\d{1,3}:\d{2}:\d{2}", raw):
            hours, minutes, seconds = (int(part) for part in raw.split(":"))
            if minutes >= 60 or seconds >= 60:
                return None
            total = hours * 3600 + minutes * 60 + seconds
        elif re.fullmatch(r"\d{1,4}:\d{2}", raw):
            minutes, seconds = (int(part) for part in raw.split(":"))
            if seconds >= 60:
                return None
            total = minutes * 60 + seconds
        else:
            total = int(float(raw))
            if total > 86400:
                total = round(total / 1000)
        return total if 0 <= total <= 86400 else None
    except (TypeError, ValueError):
        return None


async def handle_playoutone_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source: dict[str, Any]) -> None:
    """Receive one bounded PlayoutONE Pro or Skylla XML metadata message over TCP."""
    input_type = str(source.get("input_type") or "playoutone")
    vendor = "Skylla" if input_type == "skylla" else "PlayoutONE"
    raw = bytearray()
    try:
        while len(raw) <= 65536:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=5.0)
            except asyncio.TimeoutError:
                if raw:
                    break
                raise ValueError(f"No XML data received before the {vendor} TCP timeout.")
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > 65536:
                raise ValueError(f"{vendor} XML message exceeds 64 KiB.")
        if not raw:
            raise ValueError(f"{vendor} sent an empty metadata message.")
        root = ET.fromstring(bytes(raw))
        config = json.loads(source.get("input_config") or "{}")
        mapping_key = "skylla_mapping" if input_type == "skylla" else "playoutone_mapping"
        mapping = _validated_xml_field_mapping(
            config, mapping_key, vendor, {"artist": "artist", "title": "title"}
        )
        values = {field: _read_xml_path(root, path) for field, path in mapping.items()}
        title = str(values.get("title") or "").strip()
        if not title:
            raise ValueError(f"The configured {vendor} XML title element is empty or missing.")
        station_id = str(source.get("station_id") or source["id"])
        received_at = datetime.now(timezone.utc).isoformat()
        metadata = {
            "id": source["id"], "name": source["name"], "shortcode": station_id,
            "station_id": station_id, "input_type": input_type, "online": True,
            "artist": str(values.get("artist") or "").strip(),
            "title": title, "album": str(values.get("album") or "").strip(),
            "art": str(values.get("art") or "").strip(),
            "duration": _playoutone_duration(values.get("duration")),
            "asset_type": str(values.get("asset_type") or "Music").strip(),
            "dj": str(values.get("dj") or "").strip() or None,
            "next_title": str(values.get("next_title") or "").strip(),
            "received_at": received_at,
        }
        metadata["metadata_changed"] = record_now_playing(metadata, received_at)
        latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
        latest_stations.append(metadata)
        if metadata["metadata_changed"]:
            await dispatch_metadata(metadata)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError, json.JSONDecodeError) as exc:
        logger.warning("%s input %s rejected a metadata message: %s", vendor, source.get("id"), exc)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


def _zetta_timestamp(value: Any, fallback: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return fallback
        return stamp.astimezone(timezone.utc).isoformat()
    except ValueError:
        return fallback


def _zetta_duration(value: Any) -> int | None:
    raw = str(value or "").strip()
    if re.fullmatch(r"\d{1,2}:\d{2}", raw):
        minutes, seconds = (int(part) for part in raw.split(":"))
        total = minutes * 60 + seconds
        return total if seconds < 60 and total <= 86400 else None
    return _playoutone_duration(raw)


def _zetta_current_event(root: ET.Element) -> ET.Element:
    events = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "LogEvent"]
    current = next((node for node in events if (node.get("Status") or "").upper() == "CURRENT"), None)
    if current is None:
        raise ValueError('RCS Zetta XML contains no LogEvent marked Status="CURRENT".')
    return current


async def handle_rcszetta_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source: dict[str, Any]) -> None:
    """Receive one RCS Zetta Lite XML Now Playing export over TCP."""
    raw = bytearray()
    try:
        while len(raw) <= 65536:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=5.0)
            except asyncio.TimeoutError:
                if raw:
                    break
                raise ValueError("No XML data received before the RCS Zetta TCP timeout.")
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > 65536:
                raise ValueError("RCS Zetta XML message exceeds 64 KiB.")
        if not raw:
            raise ValueError("RCS Zetta sent an empty metadata message.")
        root = ET.fromstring(bytes(raw))
        event = _zetta_current_event(root)
        asset = next((node for node in event.iter() if node.tag.rsplit("}", 1)[-1] == "Asset"), None)
        if asset is None:
            raise ValueError("The current RCS Zetta LogEvent has no Asset element.")
        title = str(asset.get("Title") or "").strip()
        if not title:
            raise ValueError("The current RCS Zetta Asset does not contain a Title.")
        artist_items = sorted(
            ((int(key[6:]), str(value).strip()) for key, value in asset.attrib.items()
             if re.fullmatch(r"Artist\d+", key) and str(value).strip()),
            key=lambda item: item[0],
        )
        album_items = sorted(
            ((int(key[5:]), str(value).strip()) for key, value in asset.attrib.items()
             if re.fullmatch(r"Album\d+", key) and str(value).strip()),
            key=lambda item: item[0],
        )
        fallback = datetime.now(timezone.utc).isoformat()
        received_at = _zetta_timestamp(event.get("StartTime") or event.get("ScheduledTime"), fallback)
        duration = _zetta_duration(asset.get("TotalLength") or event.get("Duration"))
        station_id = str(source.get("station_id") or source["id"])
        metadata = {
            "id": source["id"], "name": source["name"], "shortcode": station_id,
            "station_id": station_id, "input_type": "rcszetta", "online": True,
            "artist": " & ".join(value for _, value in artist_items), "title": title,
            "album": " & ".join(value for _, value in album_items), "duration": duration,
            "asset_type": str(asset.get("AssetTypeName") or asset.get("Type") or "Music").strip(),
            "received_at": received_at,
        }
        metadata["metadata_changed"] = record_now_playing(metadata, received_at)
        latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
        latest_stations.append(metadata)
        if metadata["metadata_changed"]:
            await dispatch_metadata(metadata)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError, json.JSONDecodeError) as exc:
        logger.warning("RCS Zetta input %s rejected a metadata message: %s", source.get("id"), exc)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


async def handle_rcsnexgen_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source: dict[str, Any]) -> None:
    """Receive one NexGen XML export over TCP and map configured XML element paths."""
    raw = bytearray()
    try:
        while len(raw) <= 65536:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=5.0)
            except asyncio.TimeoutError:
                if raw:
                    break
                raise ValueError("No XML data received before the RCS NexGen TCP timeout.")
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > 65536:
                raise ValueError("RCS NexGen XML message exceeds 64 KiB.")
        if not raw:
            raise ValueError("RCS NexGen sent an empty metadata message.")
        root = ET.fromstring(bytes(raw))
        config = json.loads(source.get("input_config") or "{}")
        mapping = _validated_xml_field_mapping(
            config, "rcsnexgen_mapping", "RCS NexGen", {"title": "Title", "artist": "Artist"}
        )
        values = {field: _read_xml_path(root, path) for field, path in mapping.items()}
        title = str(values.get("title") or "").strip()
        if not title:
            raise ValueError("The configured RCS NexGen XML title element is empty or missing; check the XML field mapping.")
        station_id = str(source.get("station_id") or source["id"])
        received_at = datetime.now(timezone.utc).isoformat()
        metadata = {
            "id": source["id"], "name": source["name"], "shortcode": station_id,
            "station_id": station_id, "input_type": "rcsnexgen", "online": True,
            "artist": str(values.get("artist") or "").strip(), "title": title,
            "album": str(values.get("album") or "").strip(),
            "art": str(values.get("art") or "").strip(),
            "duration": _playoutone_duration(values.get("duration")),
            "asset_type": str(values.get("asset_type") or "Music").strip(),
            "dj": str(values.get("dj") or "").strip() or None,
            "next_title": str(values.get("next_title") or "").strip(),
            "received_at": received_at,
        }
        metadata["metadata_changed"] = record_now_playing(metadata, received_at)
        latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
        latest_stations.append(metadata)
        if metadata["metadata_changed"]:
            await dispatch_metadata(metadata)
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError, json.JSONDecodeError) as exc:
        logger.warning("RCS NexGen input %s rejected a metadata message: %s", source.get("id"), exc)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


rcsnexgen_servers: dict[str, asyncio.AbstractServer] = {}
rcsnexgen_server_configs: dict[str, str] = {}


async def rcsnexgen_listener_loop() -> None:
    """Keep one TCP listener active for each enabled RCS NexGen input."""
    while True:
        try:
            configured = _configured_tcp_listener_inputs("rcsnexgen", "rcsnexgen_port", 3606)
            desired = {str(item["id"]): item for item in configured}
            for input_id, server in list(rcsnexgen_servers.items()):
                source = desired.get(input_id)
                config = json.loads(source.get("input_config") or "{}") if source else {}
                port = int(config.get("rcsnexgen_port") or 3606) if source else None
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or rcsnexgen_server_configs.get(input_id) != signature or (server.sockets and server.sockets[0].getsockname()[1] != port):
                    server.close()
                    await server.wait_closed()
                    rcsnexgen_servers.pop(input_id, None)
                    rcsnexgen_server_configs.pop(input_id, None)
            occupied = _occupied_tcp_listener_ports()
            for input_id, source in desired.items():
                if input_id in rcsnexgen_servers:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("rcsnexgen_port") or 3606)
                if port in occupied:
                    logger.error("RCS NexGen input %s cannot bind TCP port %s because it is already in use by another configured input.", input_id, port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source: handle_rcsnexgen_client(reader, writer, current),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"),
                        port=port,
                        limit=65536,
                    )
                    rcsnexgen_servers[input_id] = server
                    rcsnexgen_server_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
                    occupied.add(port)
                    logger.info("RCS NexGen input %s listening on TCP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to start RCS NexGen input %s on TCP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("RCS NexGen TCP listener manager failed")
        await asyncio.sleep(5)


async def rcszetta_listener_loop() -> None:
    """Keep one TCP listener active for each enabled RCS Zetta input."""
    while True:
        try:
            configured = _configured_tcp_listener_inputs("rcszetta", "rcszetta_port", 3602)
            desired = {str(item["id"]): item for item in configured}
            for input_id, server in list(rcszetta_servers.items()):
                source = desired.get(input_id)
                config = json.loads(source.get("input_config") or "{}") if source else {}
                port = int(config.get("rcszetta_port") or 3602) if source else None
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or rcszetta_server_configs.get(input_id) != signature or (server.sockets and server.sockets[0].getsockname()[1] != port):
                    server.close()
                    await server.wait_closed()
                    rcszetta_servers.pop(input_id, None)
                    rcszetta_server_configs.pop(input_id, None)
            occupied = _occupied_tcp_listener_ports()
            for input_id, source in desired.items():
                if input_id in rcszetta_servers:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("rcszetta_port") or 3602)
                if port in occupied:
                    logger.error("RCS Zetta input %s cannot bind TCP port %s because it is already in use by another configured input.", input_id, port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source: handle_rcszetta_client(reader, writer, current),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"),
                        port=port,
                        limit=65536,
                    )
                    rcszetta_servers[input_id] = server
                    rcszetta_server_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
                    occupied.add(port)
                    logger.info("RCS Zetta input %s listening on TCP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to start RCS Zetta input %s on TCP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("RCS Zetta TCP listener manager failed")
        await asyncio.sleep(5)





def _scottstudio_duration(value: Any) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{1,2}:\d{2}", raw):
        minutes, seconds = (int(part) for part in raw.split(":"))
        total = minutes * 60 + seconds
        return total if seconds < 60 and total <= 86400 else None
    return _playoutone_duration(raw)


async def process_scottstudio_xml(source: dict[str, Any], document: bytes | str) -> bool:
    """Map one documented Scott Studio SS32 NowPlaying XML document."""
    root = ET.fromstring(document)
    if root.tag.rsplit("}", 1)[-1].lower() != "nowplaying":
        raise ValueError('Scott Studio XML root must be "NowPlaying".')
    events = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "SS32Event"]
    if not events:
        raise ValueError("Scott Studio NowPlaying XML contains no SS32Event.")
    valid_events = [node for node in events if (node.get("valid") or "true").strip().lower() == "true"]
    if not valid_events:
        raise ValueError("Scott Studio NowPlaying XML contains no valid SS32Event; current metadata was not updated.")
    current = next((node for node in valid_events if (node.get("pos") or "").strip() == "0"), valid_events[0])
    def field(name: str) -> str:
        node = next((child for child in current if child.tag.rsplit("}", 1)[-1].lower() == name.lower()), None)
        return (node.text or "").strip() if node is not None else ""
    title = field("Title")
    if not title:
        raise ValueError("Scott Studio current SS32Event title is empty.")
    station_id = str(source.get("station_id") or source["id"])
    received_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "scottstudio", "online": True,
        "artist": field("Artist"), "title": title, "album": "",
        "duration": _scottstudio_duration(field("Len")),
        "asset_type": field("Type") or "Music", "dj": "", "next_title": "",
        "category_id": field("CatId"), "cart_id": field("CutId"),
        "intro": field("Intro"), "trivia": field("Trivia"),
        "seconds_remaining": field("SecondsRemaining"), "received_at": received_at,
    }
    metadata["metadata_changed"] = record_now_playing(metadata, received_at)
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if metadata["metadata_changed"]:
        await dispatch_metadata(metadata)
    return True


def _myriadocp_duration(value: Any) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if re.fullmatch(r"\d{1,2}:\d{2}:\d{2}(?:\.\d+)?", raw):
            hours, minutes, seconds = raw.split(":")
            total = float(hours) * 3600 + float(minutes) * 60 + float(seconds)
        elif re.fullmatch(r"\d{1,2}:\d{2}(?:\.\d+)?", raw):
            minutes, seconds = raw.split(":")
            total = float(minutes) * 60 + float(seconds)
        else:
            total = float(raw)
        return round(total) if 0 <= total <= 86400 else None
    except (TypeError, ValueError, OverflowError):
        return None


def parse_myriadocp_tcp_xml(document: bytes | str) -> dict[str, Any]:
    """Parse the MetaRadio-compatible XML template populated by Myriad OCP tags."""
    root = ET.fromstring(document)
    if root.tag.rsplit("}", 1)[-1].lower() != "metaradionow":
        raise ValueError('Myriad OCP XML root must be "MetaRadioNow".')

    def field(name: str) -> str:
        node = next((child for child in root if child.tag.rsplit("}", 1)[-1].lower() == name.lower()), None)
        return "".join(node.itertext()).strip() if node is not None else ""

    title = field("Title")
    if not title:
        raise ValueError("Myriad OCP MetaRadioNow XML does not contain a current Title.")
    return {
        "title": title[:500],
        "artist": field("Artist")[:300],
        "album": field("Album")[:300],
        "duration": _myriadocp_duration(field("Duration")),
        "start_timestamp": field("StartTimestamp")[:80],
        "asset_type": field("Type")[:80] or "Music",
        "record_id": field("PlayoutId")[:160],
    }


async def process_myriadocp_tcp_xml(source: dict[str, Any], document: bytes | str) -> bool:
    values = parse_myriadocp_tcp_xml(document)
    station_id = str(source.get("station_id") or source["id"])
    received_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "myriadocp_tcp", "online": True,
        "artist": values["artist"], "title": values["title"], "album": values["album"],
        "duration": values["duration"], "asset_type": values["asset_type"],
        "record_id": values["record_id"], "start_timestamp": values["start_timestamp"],
        "received_at": received_at,
    }
    metadata["metadata_changed"] = record_now_playing(metadata, received_at)
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if metadata["metadata_changed"]:
        await dispatch_metadata(metadata)
    return True


async def handle_myriadocp_tcp_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source: dict[str, Any]) -> None:
    """Receive bounded MetaRadioNow XML messages from Myriad OCP Pro over TCP."""
    buffer = bytearray()
    marker = b"</MetaRadioNow>"
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=90.0)
            except asyncio.TimeoutError:
                if not buffer:
                    break
                raise ValueError("Myriad OCP XML message timed out before its closing MetaRadioNow element.")
            if not chunk:
                break
            buffer.extend(chunk)
            if len(buffer) > 262144:
                raise ValueError("Myriad OCP TCP buffer exceeded 256 KiB.")
            while True:
                end = bytes(buffer).lower().find(marker.lower())
                if end < 0:
                    if len(buffer) > 65536:
                        raise ValueError("Myriad OCP XML document exceeds 64 KiB.")
                    break
                end += len(marker)
                document = bytes(buffer[:end]).strip()
                del buffer[:end]
                if len(document) > 65536:
                    raise ValueError("Myriad OCP XML document exceeds 64 KiB.")
                await process_myriadocp_tcp_xml(source, document)
        if buffer.strip():
            if len(buffer) > 65536:
                raise ValueError("Myriad OCP XML document exceeds 64 KiB.")
            await process_myriadocp_tcp_xml(source, bytes(buffer).strip())
    except asyncio.CancelledError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError) as exc:
        logger.warning("Myriad OCP TCP input %s rejected an XML message: %s", source.get("id"), exc)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


async def myriadocp_tcp_listener_loop() -> None:
    """Maintain one TCP XML listener for each enabled Myriad OCP Pro input."""
    while True:
        try:
            configured = _configured_tcp_listener_inputs("myriadocp_tcp", "myriadocp_tcp_port", 3604)
            desired = {str(item["id"]): item for item in configured}
            for input_id, server in list(myriadocp_tcp_servers.items()):
                source = desired.get(input_id)
                config = json.loads(source.get("input_config") or "{}") if source else {}
                port = int(config.get("myriadocp_tcp_port") or 3604) if source else None
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or myriadocp_tcp_server_configs.get(input_id) != signature or (server.sockets and server.sockets[0].getsockname()[1] != port):
                    server.close()
                    await server.wait_closed()
                    myriadocp_tcp_servers.pop(input_id, None)
                    myriadocp_tcp_server_configs.pop(input_id, None)
            occupied = _occupied_tcp_listener_ports()
            for input_id, source in desired.items():
                if input_id in myriadocp_tcp_servers:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("myriadocp_tcp_port") or 3604)
                if port in occupied:
                    logger.error("Myriad OCP TCP input %s cannot bind TCP port %s because it is already in use by another configured input.", input_id, port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source: handle_myriadocp_tcp_client(reader, writer, current),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"),
                        port=port, limit=65536,
                    )
                    myriadocp_tcp_servers[input_id] = server
                    myriadocp_tcp_server_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
                    occupied.add(port)
                    logger.info("Myriad OCP TCP input %s listening on TCP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to start Myriad OCP TCP input %s on TCP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Myriad OCP TCP listener manager failed")
        await asyncio.sleep(5)


async def handle_scottstudio_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source: dict[str, Any]) -> None:
    """Receive bounded, potentially repeated SS32 NowPlaying XML messages on TCP."""
    buffer = bytearray()
    marker = b"</NowPlaying>"
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=90.0)
            except asyncio.TimeoutError:
                if not buffer:
                    break
                raise ValueError("Scott Studio XML message timed out before its closing NowPlaying element.")
            if not chunk:
                break
            buffer.extend(chunk)
            if len(buffer) > 262144:
                raise ValueError("Scott Studio TCP buffer exceeded 256 KiB.")
            while True:
                end = bytes(buffer).lower().find(marker.lower())
                if end < 0:
                    if len(buffer) > 65536:
                        raise ValueError("Scott Studio XML document exceeds 64 KiB.")
                    break
                end += len(marker)
                document = bytes(buffer[:end]).strip()
                del buffer[:end]
                if len(document) > 65536:
                    raise ValueError("Scott Studio XML document exceeds 64 KiB.")
                await process_scottstudio_xml(source, document)
    except asyncio.CancelledError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError) as exc:
        logger.warning("Scott Studio SS32 input %s rejected a TCP message: %s", source.get("id"), exc)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


async def scottstudio_listener_loop() -> None:
    """Keep one TCP listener active for each enabled Scott Studio SS32 input."""
    while True:
        try:
            configured = _configured_tcp_listener_inputs("scottstudio", "scottstudio_port", 5005)
            desired = {str(item["id"]): item for item in configured}
            for input_id, server in list(scottstudio_servers.items()):
                source = desired.get(input_id)
                config = json.loads(source.get("input_config") or "{}") if source else {}
                port = int(config.get("scottstudio_port") or 5005) if source else None
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or scottstudio_server_configs.get(input_id) != signature or (server.sockets and server.sockets[0].getsockname()[1] != port):
                    server.close()
                    await server.wait_closed()
                    scottstudio_servers.pop(input_id, None)
                    scottstudio_server_configs.pop(input_id, None)
            occupied = {
                sock.getsockname()[1]
                for server in [*playoutone_servers.values(), *skylla_servers.values(), *rcszetta_servers.values(), *rcsnexgen_servers.values(), *scottstudio_servers.values()]
                for sock in (server.sockets or [])
            }
            for input_id, source in desired.items():
                if input_id in scottstudio_servers:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("scottstudio_port") or 5005)
                if port in occupied:
                    logger.error("Scott Studio SS32 input %s cannot bind TCP port %s because it is already in use by another configured input.", input_id, port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source: handle_scottstudio_client(reader, writer, current),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"),
                        port=port, limit=65536,
                    )
                    scottstudio_servers[input_id] = server
                    scottstudio_server_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
                    occupied.add(port)
                    logger.info("Scott Studio SS32 input %s listening on TCP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to start Scott Studio SS32 input %s on TCP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scott Studio SS32 TCP listener manager failed")
        await asyncio.sleep(5)



def _wideorbit_duration(value: Any) -> int | None:
    """Convert WideOrbit's integer millisecond duration without accepting lossy values."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if not re.fullmatch(r"\d{1,12}", raw):
        return None
    milliseconds = int(raw)
    if milliseconds > 86_400_000:
        return None
    return (milliseconds + 500) // 1000


def _read_wideorbit_xml_file(path: str, label: str) -> bytes:
    """Read at most one byte beyond the documented 64 KiB XML limit."""
    with open(path, "rb") as handle:
        content = handle.read(65537)
    if len(content) > 65536:
        raise ValueError(f"WideOrbit {label} XML file exceeds 64 KiB.")
    return content


def parse_wideorbit_xml(document: bytes | str) -> dict[str, Any]:
    """Parse WideOrbit's documented <nowplaying> XML event."""
    root = ET.fromstring(document)
    if root.tag.rsplit("}", 1)[-1].lower() != "nowplaying":
        raise ValueError('WideOrbit XML root must be "nowplaying".')
    values: dict[str, str] = {}
    for child in root:
        key = child.tag.rsplit("}", 1)[-1].lower()
        values[key] = (child.text or "").strip()
    title = values.get("title", "")
    if not title:
        raise ValueError("WideOrbit nowplaying XML does not contain a title.")
    return {
        "title": title[:500], "artist": values.get("artist", "")[:300],
        "duration": _wideorbit_duration(values.get("duration")),
        "asset_type": values.get("media_type") or values.get("category", ""),
        "category": values.get("category", ""), "cart": values.get("cart", ""),
        "station": values.get("station", ""), "sched_time": values.get("sched_time", ""),
        "air_time": values.get("air_time", ""), "intro": values.get("intro", ""),
        "trivia": values.get("trivia", ""), "milliseconds_left": values.get("milliseconds_left", ""),
    }


async def process_wideorbit_xml(source: dict[str, Any], document: bytes | str, event_kind: str = "nowplaying") -> bool:
    """Process one WideOrbit Start Play or Stack Change XML event."""
    parsed = parse_wideorbit_xml(document)
    if event_kind == "upcoming":
        current = next((item for item in latest_stations if item.get("id") == source["id"]), None)
        if not current:
            return False
        if current.get("next_title") == parsed["title"]:
            return True
        updated = dict(current)
        updated["next_title"] = parsed["title"]
        updated["received_at"] = datetime.now(timezone.utc).isoformat()
        latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
        latest_stations.append(updated)
        await dispatch_metadata(updated)
        return True
    if event_kind != "nowplaying":
        raise ValueError("WideOrbit event kind must be nowplaying or upcoming.")
    station_id = str(source.get("station_id") or source["id"])
    received_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "wideorbit", "online": True,
        "artist": parsed["artist"], "title": parsed["title"], "album": "", "art": "",
        "duration": parsed["duration"], "asset_type": parsed["asset_type"],
        "category": parsed["category"], "cart": parsed["cart"], "dj": None,
        "listeners": None, "next_title": "", "received_at": received_at,
    }
    metadata["metadata_changed"] = record_now_playing(metadata, received_at)
    existing = next((item for item in latest_stations if item.get("id") == source["id"]), None)
    if existing and existing.get("next_title"):
        metadata["next_title"] = existing["next_title"]
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if metadata["metadata_changed"]:
        await dispatch_metadata(metadata)
    return True


async def read_wideorbit_file_input(source: dict[str, Any], *, record_history: bool = True) -> dict[str, Any]:
    station_id = str(source.get("station_id") or source["id"])
    result: dict[str, Any] = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "wideorbit", "online": False,
    }
    try:
        try:
            config = json.loads(source.get("input_config") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("WideOrbit input configuration is invalid JSON.") from exc
        if not isinstance(config, dict):
            raise ValueError("WideOrbit input configuration must be a JSON object.")
        path = str(config.get("wideorbit_nowplaying_path") or source.get("base_url") or "").strip()
        if not path or not Path(path).is_absolute():
            raise ValueError("An absolute WideOrbit Now Playing XML file path is required.")
        content = await asyncio.to_thread(_read_wideorbit_xml_file, path, "Now Playing")
        parsed = parse_wideorbit_xml(content)
        next_title = ""
        upcoming_path = str(config.get("wideorbit_upcoming_path") or "").strip()
        if upcoming_path:
            try:
                upcoming_content = await asyncio.to_thread(_read_wideorbit_xml_file, upcoming_path, "Stack Change")
                next_title = parse_wideorbit_xml(upcoming_content)["title"]
            except FileNotFoundError:
                next_title = ""
        received_at = datetime.now(timezone.utc).isoformat()
        result.update({
            "online": True, "artist": parsed["artist"], "title": parsed["title"],
            "album": "", "art": "", "duration": parsed["duration"],
            "asset_type": parsed["asset_type"], "category": parsed["category"],
            "cart": parsed["cart"], "next_title": next_title, "received_at": received_at,
        })
        previous = next((item for item in latest_stations if item.get("id") == source["id"]), None)
        track_changed = record_now_playing(result, received_at) if record_history else False
        upcoming_changed = bool(previous is not None and previous.get("next_title", "") != next_title)
        result["metadata_changed"] = track_changed or upcoming_changed
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError) as exc:
        result["error"] = str(exc)
    return result


async def handle_wideorbit_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source: dict[str, Any], event_kind: str) -> None:
    """Receive bounded, potentially repeated WideOrbit nowplaying XML messages over TCP."""
    buffer = bytearray()
    marker = b"</nowplaying>"
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=90.0)
            except asyncio.TimeoutError:
                if not buffer:
                    break
                raise ValueError("WideOrbit XML message timed out before its closing nowplaying element.")
            if not chunk:
                break
            buffer.extend(chunk)
            if len(buffer) > 262144:
                raise ValueError("WideOrbit TCP buffer exceeded 256 KiB.")
            while True:
                end = bytes(buffer).lower().find(marker)
                if end < 0:
                    if len(buffer) > 65536:
                        raise ValueError("WideOrbit XML document exceeds 64 KiB.")
                    break
                end += len(marker)
                document = bytes(buffer[:end]).strip()
                del buffer[:end]
                if len(document) > 65536:
                    raise ValueError("WideOrbit XML document exceeds 64 KiB.")
                await process_wideorbit_xml(source, document, event_kind)
    except asyncio.CancelledError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, TypeError, ET.ParseError) as exc:
        logger.warning("WideOrbit input %s (%s) rejected a TCP message: %s", source.get("id"), event_kind, exc)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


def parse_xdevel_line(payload: bytes | str, separator: str = " - ") -> dict[str, str]:
    """Parse the documented Xdevel Artist - Title text representation."""
    if isinstance(payload, bytes):
        if len(payload) > 65536:
            raise ValueError("Xdevel metadata record exceeds 64 KiB.")
        text_value = payload.decode("utf-8-sig")
    else:
        text_value = str(payload)
        if len(text_value.encode("utf-8")) > 65536:
            raise ValueError("Xdevel metadata record exceeds 64 KiB.")
    text_value = text_value.strip("\x00\r\n ")
    if not text_value:
        raise ValueError("Xdevel metadata record is empty.")
    if any(ord(character) < 32 or ord(character) == 127 for character in text_value):
        raise ValueError("Xdevel metadata record contains an unsupported control character.")
    if not separator or not separator.strip() or any(ord(character) < 32 or ord(character) == 127 for character in separator):
        raise ValueError("Xdevel artist/title separator must contain printable, non-whitespace text.")
    if separator not in text_value:
        raise ValueError("Xdevel metadata must contain the configured Artist / Title separator.")
    artist, title = text_value.split(separator, 1)
    artist, title = artist.strip(), title.strip()
    if not artist or not title:
        raise ValueError("Xdevel Artist - Title record must include both artist and title.")
    return {"artist": artist, "title": title}


async def process_xdevel_record(source: dict[str, Any], payload: bytes | str) -> bool:
    try:
        config = json.loads(source.get("input_config") or "{}")
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Xdevel input configuration is invalid JSON.") from exc
    if not isinstance(config, dict):
        raise ValueError("Xdevel input configuration must be a JSON object.")
    separator_value = config.get("xdevel_separator") or " - "
    if not isinstance(separator_value, str):
        raise ValueError("Xdevel artist/title separator must be text.")
    parsed = parse_xdevel_line(payload, separator_value)
    station_id = str(source.get("station_id") or source["id"])
    received_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "xdevel", "online": True,
        "artist": parsed["artist"], "title": parsed["title"], "album": "",
        "art": "", "duration": None, "asset_type": "Music", "dj": "",
        "next_title": "", "received_at": received_at,
    }
    metadata["metadata_changed"] = record_now_playing(metadata, received_at)
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if metadata["metadata_changed"]:
        await dispatch_metadata(metadata)
    return True


async def handle_xdevel_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source: dict[str, Any]) -> None:
    """Receive Artist - Title records with a configurable TCP frame boundary."""
    buffer = bytearray()
    try:
        config = json.loads(source.get("input_config") or "{}")
        if not isinstance(config, dict):
            raise ValueError("Xdevel input configuration must be a JSON object.")
        framing = str(config.get("xdevel_framing") or "newline")
        if framing not in {"newline", "null", "connection_close"}:
            raise ValueError("Xdevel framing must be newline, null, or connection_close.")
        while True:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=90.0)
            except asyncio.TimeoutError:
                if framing == "connection_close" and buffer:
                    await process_xdevel_record(source, bytes(buffer))
                    buffer.clear()
                    break
                if buffer:
                    raise ValueError("Xdevel connection timed out before a complete record boundary.")
                break
            if not chunk:
                if buffer:
                    await process_xdevel_record(source, bytes(buffer))
                break
            buffer.extend(chunk)
            if len(buffer) > 262144:
                raise ValueError("Xdevel TCP buffer exceeded 256 KiB.")
            if framing == "newline":
                while b"\n" in buffer:
                    record, _, remainder = buffer.partition(b"\n")
                    buffer = bytearray(remainder)
                    await process_xdevel_record(source, record)
            elif framing == "null":
                while b"\x00" in buffer:
                    record, _, remainder = buffer.partition(b"\x00")
                    buffer = bytearray(remainder)
                    await process_xdevel_record(source, record)
            if len(buffer) > 65536:
                raise ValueError("Xdevel metadata record exceeds 64 KiB.")
    except asyncio.CancelledError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
        logger.warning("Xdevel input %s rejected a TCP record: %s", source.get("id"), exc)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


def _occupied_tcp_listener_ports() -> set[int]:
    """Return ports held by every active TCP input listener manager."""
    server_maps = (
        megaseg_servers, myriadocp_tcp_servers, playoutone_servers, skylla_servers,
        rcszetta_servers, rcsnexgen_servers, scottstudio_servers, xdevel_servers,
        wideorbit_servers,
    )
    return {
        sock.getsockname()[1]
        for servers in server_maps
        for server in servers.values()
        for sock in (server.sockets or [])
    }


def _configured_tcp_listener_inputs(input_type: str, port_key: str, default_port: int) -> list[dict[str, Any]]:
    """Validate TCP listener settings per input so one bad source cannot block peers."""
    configured: list[dict[str, Any]] = []
    for item in list_inputs():
        if item.get("input_type") != input_type or not item.get("enabled"):
            continue
        input_id = item.get("id", "unknown")
        try:
            config = json.loads(item.get("input_config") or "{}")
            if not isinstance(config, dict):
                raise ValueError("configuration must be a JSON object")
            port = int(config.get(port_key) or default_port)
            if not 1 <= port <= 65535:
                raise ValueError(f"{port_key} must be between 1 and 65535")
            configured.append(item)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("%s input %s has invalid listener configuration and was skipped: %s", input_type, input_id, exc)
    return configured


def _configured_tcp_client_inputs(input_type: str, host_key: str, port_key: str, default_port: int) -> list[tuple[dict[str, Any], str, int]]:
    """Validate outbound TCP feed settings independently so bad sources do not spawn dead workers."""
    configured: list[tuple[dict[str, Any], str, int]] = []
    for item in list_inputs():
        if item.get("input_type") != input_type or not item.get("enabled"):
            continue
        input_id = item.get("id", "unknown")
        try:
            config = json.loads(item.get("input_config") or "{}")
            if not isinstance(config, dict):
                raise ValueError("configuration must be a JSON object")
            host = str(config.get(host_key) or "").strip()
            if not host:
                raise ValueError(f"{host_key} is required")
            port = int(config.get(port_key) or default_port)
            if not 1 <= port <= 65535:
                raise ValueError(f"{port_key} must be between 1 and 65535")
            configured.append((item, host, port))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("%s input %s has invalid TCP client configuration and was skipped: %s", input_type, input_id, exc)
    return configured


def _configured_westwoodone_inputs() -> list[tuple[dict[str, Any], int]]:
    """Return valid enabled WestwoodOne UDP inputs without blocking healthy peers."""
    configured: list[tuple[dict[str, Any], int]] = []
    for item in list_inputs():
        if item.get("input_type") != "westwoodone" or not item.get("enabled"):
            continue
        input_id = item.get("id", "unknown")
        try:
            config = json.loads(item.get("input_config") or "{}")
            if not isinstance(config, dict):
                raise ValueError("configuration must be a JSON object")
            port = int(config.get("westwoodone_port") or 54574)
            if not 1024 <= port <= 65535:
                raise ValueError("westwoodone_port must be between 1024 and 65535")
            configured.append((item, port))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("WestwoodOne input %s has invalid listener configuration and was skipped: %s", input_id, exc)
    return configured


def _configured_wideorbit_inputs() -> list[tuple[dict[str, Any], int, int | None]]:
    """Return valid TCP-mode WideOrbit inputs with their configured listener ports."""
    configured: list[tuple[dict[str, Any], int, int | None]] = []
    for item in list_inputs():
        if item.get("input_type") != "wideorbit" or not item.get("enabled"):
            continue
        input_id = item.get("id", "unknown")
        try:
            config = json.loads(item.get("input_config") or "{}")
            if not isinstance(config, dict):
                raise ValueError("configuration must be a JSON object")
            if config.get("wideorbit_mode", "file") != "tcp":
                continue
            now_port = int(config.get("wideorbit_nowplaying_port") or 12345)
            upcoming_value = config.get("wideorbit_upcoming_port", 12346)
            upcoming_port = int(upcoming_value) if upcoming_value not in (None, "", 0, "0") else None
            for label, port in (("wideorbit_nowplaying_port", now_port), ("wideorbit_upcoming_port", upcoming_port)):
                if port is not None and not 1024 <= port <= 65535:
                    raise ValueError(f"{label} must be between 1024 and 65535")
            if upcoming_port == now_port:
                raise ValueError("WideOrbit now-playing and upcoming ports must be different")
            configured.append((item, now_port, upcoming_port))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("WideOrbit input %s has invalid listener configuration and was skipped: %s", input_id, exc)
    return configured


def _configured_xdevel_inputs(protocol: str) -> list[dict[str, Any]]:
    """Return valid enabled Xdevel inputs for one transport without blocking peers."""
    configured: list[dict[str, Any]] = []
    for item in list_inputs():
        if item.get("input_type") != "xdevel" or not item.get("enabled"):
            continue
        input_id = item.get("id", "unknown")
        try:
            config = json.loads(item.get("input_config") or "{}")
            if not isinstance(config, dict):
                raise ValueError("configuration must be a JSON object")
            configured_protocol = config.get("xdevel_protocol", "tcp")
            if configured_protocol not in {"tcp", "udp"}:
                raise ValueError("xdevel_protocol must be tcp or udp")
            port = int(config.get("xdevel_port") or 3603)
            if not 1 <= port <= 65535:
                raise ValueError("xdevel_port must be between 1 and 65535")
            if configured_protocol == protocol:
                configured.append(item)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Xdevel input %s has invalid listener configuration and was skipped: %s", input_id, exc)
    return configured


async def xdevel_listener_loop() -> None:
    """Maintain TCP listeners for configured Xdevel X-Automation inputs."""
    while True:
        try:
            configured = _configured_xdevel_inputs("tcp")
            desired = {item["id"]: item for item in configured}
            for input_id, server in list(xdevel_servers.items()):
                source = desired.get(input_id)
                signature = json.dumps({"input_config": source.get("input_config"), "station_id": source.get("station_id")}, sort_keys=True) if source else ""
                if not source or xdevel_server_configs.get(input_id) != signature:
                    server.close()
                    await server.wait_closed()
                    xdevel_servers.pop(input_id, None)
                    xdevel_server_configs.pop(input_id, None)
            occupied = _occupied_tcp_listener_ports()
            for input_id, source in desired.items():
                if input_id in xdevel_servers:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("xdevel_port") or 3603)
                if port in occupied:
                    logger.error("Xdevel input %s cannot bind TCP port %s because it is already in use.", input_id, port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source: handle_xdevel_client(reader, writer, current),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"), port=port, limit=65536,
                    )
                    xdevel_servers[input_id] = server
                    xdevel_server_configs[input_id] = json.dumps({"input_config": source.get("input_config"), "station_id": source.get("station_id")}, sort_keys=True)
                    occupied.add(port)
                    logger.info("Xdevel input %s listening on TCP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to start Xdevel input %s on TCP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Xdevel TCP listener manager failed")
        await asyncio.sleep(5)


class XdevelUDPReceiver(asyncio.DatagramProtocol):
    """Queue UDP packets in arrival order and bound work under burst traffic."""

    def __init__(self, source: dict[str, Any], queue_limit: int = 128):
        self.source = source
        self.queue: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue(maxsize=queue_limit)
        self.worker: asyncio.Task | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.worker = asyncio.create_task(self._process_queue())

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) > 65507:
            logger.warning("Xdevel input %s dropped oversized UDP datagram from %s", self.source.get("id"), addr[0])
            return
        try:
            self.queue.put_nowait((bytes(data), addr))
        except asyncio.QueueFull:
            logger.warning("Xdevel input %s dropped UDP datagram from %s because its processing queue is full", self.source.get("id"), addr[0])

    async def _process_queue(self) -> None:
        while True:
            data, addr = await self.queue.get()
            try:
                await process_xdevel_record(self.source, data)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Xdevel input %s rejected/failed UDP datagram from %s: %s", self.source.get("id"), addr[0], exc)
            finally:
                self.queue.task_done()

    def error_received(self, exc: Exception) -> None:
        logger.warning("Xdevel UDP input %s socket error: %s", self.source.get("id"), exc)

    def connection_lost(self, exc: Exception | None) -> None:
        if self.worker and not self.worker.done():
            self.worker.cancel()


async def xdevel_udp_listener_loop() -> None:
    """Maintain UDP listeners for Xdevel/Xuploader configurations selecting UDP."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            configured = _configured_xdevel_inputs("udp")
            desired = {str(item["id"]): item for item in configured}
            for input_id, transport in list(xdevel_udp_transports.items()):
                source = desired.get(input_id)
                signature = json.dumps({"input_config": source.get("input_config"), "station_id": source.get("station_id")}, sort_keys=True) if source else ""
                if not source or xdevel_udp_configs.get(input_id) != signature:
                    transport.close()
                    xdevel_udp_transports.pop(input_id, None)
                    xdevel_udp_configs.pop(input_id, None)
            occupied = {sock[1] for transport in xdevel_udp_transports.values()
                        if (sock := transport.get_extra_info("sockname"))}
            for input_id, source in desired.items():
                if input_id in xdevel_udp_transports:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("xdevel_port") or 3603)
                if port in occupied:
                    logger.error("Xdevel UDP input %s cannot bind port %s because it is already in use.", input_id, port)
                    continue
                try:
                    transport, _ = await loop.create_datagram_endpoint(
                        lambda current=source: XdevelUDPReceiver(current),
                        local_addr=(os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"), port))
                    xdevel_udp_transports[input_id] = transport
                    xdevel_udp_configs[input_id] = json.dumps({"input_config": source.get("input_config"), "station_id": source.get("station_id")}, sort_keys=True)
                    occupied.add(port)
                    logger.info("Xdevel X-Automation input %s listening on UDP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to bind Xdevel UDP input %s to port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Xdevel UDP listener manager failed")
        await asyncio.sleep(5)


async def wideorbit_listener_loop() -> None:
    """Maintain current and optional upcoming TCP listeners for WideOrbit inputs."""
    while True:
        try:
            configured = _configured_wideorbit_inputs()
            desired: dict[str, tuple[dict[str, Any], str, int]] = {}
            for source, now_port, upcoming_port in configured:
                desired[f'{source["id"]}:now'] = (source, "nowplaying", now_port)
                if upcoming_port is not None:
                    desired[f'{source["id"]}:upcoming'] = (source, "upcoming", upcoming_port)
            for key, server in list(wideorbit_servers.items()):
                entry = desired.get(key)
                signature = json.dumps({
                    "input_config": entry[0].get("input_config"), "station_id": entry[0].get("station_id"),
                    "event_kind": entry[1], "port": entry[2],
                }, sort_keys=True) if entry else ""
                if not entry or wideorbit_server_configs.get(key) != signature:
                    server.close()
                    await server.wait_closed()
                    wideorbit_servers.pop(key, None)
                    wideorbit_server_configs.pop(key, None)
            occupied = _occupied_tcp_listener_ports()
            for key, (source, event_kind, port) in desired.items():
                if key in wideorbit_servers:
                    continue
                if port in occupied:
                    logger.error("WideOrbit input %s cannot bind TCP port %s because it is already in use.", source["id"], port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source, kind=event_kind: handle_wideorbit_client(reader, writer, current, kind),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"), port=port, limit=65536,
                    )
                    wideorbit_servers[key] = server
                    wideorbit_server_configs[key] = json.dumps({
                        "input_config": source.get("input_config"), "station_id": source.get("station_id"),
                        "event_kind": event_kind, "port": port,
                    }, sort_keys=True)
                    occupied.add(port)
                    logger.info("WideOrbit input %s listening for %s XML on TCP port %s.", source["id"], event_kind, port)
                except OSError as exc:
                    logger.error("Unable to start WideOrbit input %s on TCP port %s: %s", source["id"], port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("WideOrbit TCP listener manager failed")
        await asyncio.sleep(5)



def _rivendell_duration(value: Any) -> int | None:
    try:
        milliseconds = int(float(value))
        if milliseconds < 0 or milliseconds > 86_400_000:
            return None
        return round(milliseconds / 1000)
    except (TypeError, ValueError, OverflowError):
        return None


def _rivendell_timestamp(value: Any, fallback: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return fallback
        return stamp.astimezone(timezone.utc).isoformat()
    except ValueError:
        return fallback


async def process_rivendell_pad(source: dict[str, Any], document: dict[str, Any]) -> bool:
    """Map one Rivendell padUpdate JSON document into Radio Metadata."""
    update = document.get("padUpdate") if isinstance(document, dict) else None
    if not isinstance(update, dict):
        raise ValueError('Rivendell JSON must contain an object named "padUpdate".')
    now = update.get("now")
    if not isinstance(now, dict):
        raise ValueError('Rivendell padUpdate must contain a "now" object.')
    title = str(now.get("title") or "").strip()
    if not title:
        raise ValueError('Rivendell padUpdate.now.title is empty; no current item is available.')
    fallback = datetime.now(timezone.utc).isoformat()
    played_at = _rivendell_timestamp(now.get("startDateTime") or update.get("dateTime"), fallback)
    station_id = str(source.get("station_id") or source["id"])
    next_item = update.get("next") if isinstance(update.get("next"), dict) else {}
    metadata = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "rivendell", "online": True,
        "artist": str(now.get("artist") or "").strip(), "title": title,
        "album": str(now.get("album") or "").strip(), "duration": _rivendell_duration(now.get("length")),
        "asset_type": str(now.get("cartType") or now.get("groupName") or "Audio").strip(),
        "dj": str(now.get("userDefined") or "").strip(),
        "next_title": str(next_item.get("title") or "").strip(),
        "on_air": bool(update.get("onAirFlag", update.get("onairFlag", False))),
        "group": str(now.get("groupName") or "").strip(),
        "cart_number": now.get("cartNumber"), "cut_number": now.get("cutNumber"),
        "received_at": played_at,
    }
    metadata["metadata_changed"] = record_now_playing(metadata, played_at)
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if metadata["metadata_changed"]:
        await dispatch_metadata(metadata)
    return True


async def _rivendell_feed_worker(source: dict[str, Any]) -> None:
    """Maintain a reconnecting client connection to a Rivendell PAD JSON feed."""
    config = json.loads(source.get("input_config") or "{}")
    host = str(config.get("rivendell_host") or "").strip()
    port = int(config.get("rivendell_port") or 34289)
    decoder = json.JSONDecoder()
    while True:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=8)
            logger.info("Connected Rivendell PAD input %s to %s:%s.", source["id"], host, port)
            buffer = ""
            utf8_decoder = codecs.getincrementaldecoder("utf-8")()
            while True:
                chunk = await asyncio.wait_for(reader.read(8192), timeout=90)
                if not chunk:
                    raise ConnectionError("Rivendell PAD connection closed.")
                buffer += utf8_decoder.decode(chunk)
                if len(buffer.encode("utf-8")) > 262144:
                    raise ValueError("Rivendell PAD buffer exceeded 256 KiB without a complete JSON document.")
                while buffer.strip():
                    stripped = buffer.lstrip()
                    try:
                        document, end = decoder.raw_decode(stripped)
                    except json.JSONDecodeError:
                        if len(buffer.encode("utf-8")) > 65536:
                            raise ValueError("Rivendell PAD JSON document exceeds 64 KiB.")
                        break
                    document_text = stripped[:end]
                    if len(document_text.encode("utf-8")) > 65536:
                        raise ValueError("Rivendell PAD JSON document exceeds 64 KiB.")
                    buffer = stripped[end:]
                    if not isinstance(document, dict):
                        raise ValueError("Rivendell PAD message must be a JSON object.")
                    await process_rivendell_pad(source, document)
        except asyncio.CancelledError:
            raise
        except (OSError, UnicodeDecodeError, asyncio.TimeoutError, ConnectionError, ValueError) as exc:
            logger.warning("Rivendell PAD input %s disconnected or rejected data: %s", source.get("id"), exc)
            await asyncio.sleep(5)
        finally:
            if writer is not None:
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()


async def rivendell_connection_manager() -> None:
    """Start, refresh and stop configured Rivendell PAD TCP feed clients."""
    while True:
        try:
            configured = _configured_tcp_client_inputs("rivendell", "rivendell_host", "rivendell_port", 34289)
            desired = {str(item["id"]): item for item, _host, _port in configured}
            for input_id, task in list(rivendell_tasks.items()):
                source = desired.get(input_id)
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or rivendell_task_configs.get(input_id) != signature:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                    rivendell_tasks.pop(input_id, None)
                    rivendell_task_configs.pop(input_id, None)
            for input_id, source in desired.items():
                if input_id not in rivendell_tasks:
                    rivendell_tasks[input_id] = asyncio.create_task(
                        _rivendell_feed_worker(source), name=f"radio-metadata-rivendell-{input_id}"
                    )
                    rivendell_task_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Rivendell PAD connection manager failed")
        await asyncio.sleep(5)






def parse_audiovault_event(payload: str) -> dict[str, Any]:
    """Parse AudioVault CurrentEvent key/value fields."""
    values: dict[str, str] = {}
    for part in payload.strip().strip(";").split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        values[key.strip().strip('"').lower()] = value.strip().strip('"')
    artist = values.get("artistname") or values.get("artist") or ""
    title = values.get("songtitle") or values.get("title") or ""
    if not title.strip():
        raise ValueError("AudioVault CurrentEvent did not contain SongTitle or Title.")
    raw_duration = values.get("duration") or ""
    duration = _playoutone_duration(raw_duration)
    if duration is None and raw_duration:
        duration = _sam_duration_seconds(raw_duration)
    return {
        "artist": artist.strip()[:300], "title": title.strip()[:500],
        "duration": duration,
        "asset_type": (values.get("type") or values.get("category") or "").strip()[:100],
        "cut_id": (values.get("cutid") or values.get("name") or "").strip()[:120],
    }


async def process_audiovault_event(source: dict[str, Any], payload: str) -> bool:
    parsed = parse_audiovault_event(payload)
    received_at = datetime.now(timezone.utc).isoformat()
    station_id = str(source.get("station_id") or source["id"])
    metadata = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "audiovault", "online": True,
        "artist": parsed["artist"], "title": parsed["title"], "album": "",
        "duration": parsed["duration"], "art": "", "asset_type": parsed["asset_type"],
        "cut_id": parsed["cut_id"], "dj": None, "listeners": None,
        "received_at": received_at,
    }
    metadata["metadata_changed"] = record_now_playing(metadata, received_at)
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if metadata["metadata_changed"]:
        await dispatch_metadata(metadata)
    return True


async def _audiovault_feed_worker(source: dict[str, Any]) -> None:
    """Connect as a TCP client to AudioVault's CurrentEvent TCP server."""
    config = json.loads(source.get("input_config") or "{}")
    host = str(config.get("audiovault_host") or "").strip()
    port = int(config.get("audiovault_port") or 4321)
    version = str(config.get("audiovault_version") or "10+")
    start_marker = "+CurrentEvent:" if version == "9.2" else "+CurrentEvent="
    end_marker = "-\n\r" if version == "9.2" else "-\r\n"
    while True:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, limit=262145), timeout=8
            )
            logger.info("Connected AudioVault input %s to %s:%s (v%s).", source["id"], host, port, version)
            buffer = ""
            while True:
                chunk = await asyncio.wait_for(reader.read(8192), timeout=90)
                if not chunk:
                    raise ConnectionError("AudioVault TCP server closed the connection.")
                buffer += chunk.decode("utf-8", errors="replace")
                if len(buffer.encode("utf-8")) > 262144:
                    raise ValueError("AudioVault TCP buffer exceeded 256 KiB.")
                while True:
                    start = buffer.find(start_marker)
                    if start < 0:
                        buffer = buffer[-len(start_marker):]
                        break
                    if start:
                        buffer = buffer[start:]
                    end = buffer.find(end_marker, len(start_marker))
                    if end < 0:
                        if len(buffer.encode("utf-8")) > 65536:
                            raise ValueError("AudioVault CurrentEvent exceeded 64 KiB.")
                        break
                    payload = buffer[len(start_marker):end].strip()
                    buffer = buffer[end + len(end_marker):]
                    if payload:
                        try:
                            await process_audiovault_event(source, payload)
                        except ValueError as exc:
                            logger.warning("AudioVault input %s ignored malformed metadata: %s", source["id"], exc)
        except asyncio.CancelledError:
            raise
        except (OSError, asyncio.TimeoutError, ConnectionError, ValueError) as exc:
            logger.warning("AudioVault input %s disconnected: %s", source.get("id"), exc)
            await asyncio.sleep(5)
        finally:
            if writer is not None:
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()


async def audiovault_connection_manager() -> None:
    """Maintain reconnecting TCP clients for enabled AudioVault inputs."""
    while True:
        try:
            configured = _configured_tcp_client_inputs("audiovault", "audiovault_host", "audiovault_port", 4321)
            desired = {str(item["id"]): item for item, _host, _port in configured}
            for input_id, task in list(audiovault_tasks.items()):
                source = desired.get(input_id)
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or audiovault_task_configs.get(input_id) != signature:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                    audiovault_tasks.pop(input_id, None)
                    audiovault_task_configs.pop(input_id, None)
            for input_id, source in desired.items():
                if input_id not in audiovault_tasks:
                    audiovault_tasks[input_id] = asyncio.create_task(
                        _audiovault_feed_worker(source), name=f"radio-metadata-audiovault-{input_id}"
                    )
                    audiovault_task_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("AudioVault connection manager failed")
        await asyncio.sleep(5)



def parse_zenofm_event(data: str) -> dict[str, str] | None:
    """Parse a Zeno.FM SSE JSON message using the public streamTitle field."""
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ValueError("Zeno.FM metadata event was not valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Zeno.FM metadata event must be a JSON object.")
    stream_title = str(payload.get("streamTitle") or "").strip()
    if not stream_title:
        return None
    if " - " in stream_title:
        artist, title = stream_title.split(" - ", 1)
    else:
        artist, title = "", stream_title
    title = title.strip()
    if not title:
        return None
    return {"artist": artist.strip()[:300], "title": title[:500]}


async def process_zenofm_event(source: dict[str, Any], payload: dict[str, str]) -> bool:
    """Record one Zeno.FM now-playing update and dispatch changed metadata."""
    title = str(payload.get("title") or "").strip()
    if not title:
        return False
    station_id = str(source.get("station_id") or source["id"])
    received_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        "id": source["id"], "name": source["name"], "shortcode": station_id,
        "station_id": station_id, "input_type": "zenofm", "online": True,
        "artist": str(payload.get("artist") or "").strip()[:300],
        "title": title[:500], "album": "", "art": "", "duration": None,
        "asset_type": "", "dj": None, "listeners": None, "next_title": "",
        "received_at": received_at,
    }
    metadata["metadata_changed"] = record_now_playing(metadata, received_at)
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if metadata["metadata_changed"]:
        await dispatch_metadata(metadata)
    return True


async def _zenofm_feed_worker(source: dict[str, Any]) -> None:
    """Subscribe to Zeno.FM's live SSE metadata endpoint and reconnect on failure."""
    config = json.loads(source.get("input_config") or "{}")
    mount_point = str(source.get("zenofm_mount_point") or config.get("zenofm_mount_point") or "").strip()
    endpoint = f"https://api.zeno.fm/mounts/metadata/subscribe/{mount_point}"
    timeout = httpx.Timeout(connect=8.0, read=None, write=8.0, pool=8.0)
    while True:
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                async with client.stream(
                    "GET", endpoint,
                    headers={"Accept": "text/event-stream", "Cache-Control": "no-cache"},
                ) as response:
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").lower()
                    if "text/event-stream" not in content_type:
                        raise ValueError("Zeno.FM metadata endpoint did not return a Server-Sent Events stream.")
                    logger.info("Connected Zeno.FM metadata input %s to mount %s.", source["id"], mount_point)
                    data_lines: list[str] = []
                    event_size = 0
                    async for line in response.aiter_lines():
                        if line == "":
                            if data_lines:
                                raw_event = "\n".join(data_lines)
                                data_lines.clear()
                                event_size = 0
                                try:
                                    parsed = parse_zenofm_event(raw_event)
                                    if parsed:
                                        await process_zenofm_event(source, parsed)
                                except ValueError as exc:
                                    logger.warning("Zeno.FM input %s ignored an invalid event: %s", source["id"], exc)
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("data:"):
                            value = line[5:].lstrip()
                            event_size += len(value.encode("utf-8"))
                            if event_size > 65536:
                                raise ValueError("Zeno.FM SSE event exceeded 64 KiB.")
                            data_lines.append(value)
                    raise ConnectionError("Zeno.FM metadata stream closed.")
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, OSError, ValueError, ConnectionError) as exc:
            logger.warning("Zeno.FM metadata input %s disconnected or rejected data: %s", source.get("id"), exc)
            await asyncio.sleep(5)


def _configured_zenofm_inputs() -> list[tuple[dict[str, Any], str]]:
    """Validate Zeno.FM mount settings independently so one bad station cannot block peers."""
    configured: list[tuple[dict[str, Any], str]] = []
    for item in list_inputs():
        if item.get("input_type") != "zenofm" or not item.get("enabled"):
            continue
        input_id = item.get("id", "unknown")
        try:
            config = json.loads(item.get("input_config") or "{}")
            if not isinstance(config, dict):
                raise ValueError("configuration must be a JSON object")
            mount_point = str(item.get("zenofm_mount_point") or config.get("zenofm_mount_point") or "").strip()
            if not mount_point or not re.fullmatch(r"[A-Za-z0-9_-]{3,128}", mount_point):
                raise ValueError("zenofm_mount_point must be a valid mount-point identifier")
            configured.append((item, mount_point))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Zeno.FM input %s has invalid configuration and was skipped: %s", input_id, exc)
    return configured


async def zenofm_connection_manager() -> None:
    """Maintain one reconnecting Zeno.FM SSE subscription for each enabled input."""
    while True:
        try:
            configured = _configured_zenofm_inputs()
            desired = {
                str(item["id"]): ({**item, "zenofm_mount_point": mount_point}, mount_point)
                for item, mount_point in configured
            }
            for input_id, task in list(zenofm_tasks.items()):
                entry = desired.get(input_id)
                source = entry[0] if entry else None
                signature = json.dumps(
                    {"input_config": source.get("input_config"), "zenofm_mount_point": source.get("zenofm_mount_point"), "station_id": source.get("station_id")},
                    sort_keys=True,
                ) if source else ""
                if not source or zenofm_task_configs.get(input_id) != signature:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                    zenofm_tasks.pop(input_id, None)
                    zenofm_task_configs.pop(input_id, None)
                    latest_stations[:] = [item for item in latest_stations if item.get("id") != input_id]
            for input_id, (source, mount_point) in desired.items():
                if input_id not in zenofm_tasks:
                    station_id = source.get("station_id") or input_id
                    if not any(item.get("id") == input_id for item in latest_stations):
                        latest_stations.append({
                            "id": input_id, "name": source["name"], "shortcode": station_id,
                            "station_id": station_id, "input_type": "zenofm", "online": False,
                            "error": "Connecting to Zeno.FM metadata stream.",
                        })
                    zenofm_tasks[input_id] = asyncio.create_task(
                        _zenofm_feed_worker(source), name=f"radio-metadata-zenofm-{input_id}"
                    )
                    zenofm_task_configs[input_id] = json.dumps(
                        {"input_config": source.get("input_config"), "zenofm_mount_point": mount_point, "station_id": source.get("station_id")},
                        sort_keys=True,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Zeno.FM connection manager failed")
        await asyncio.sleep(5)


async def playoutone_listener_loop() -> None:
    """Keep one TCP listener active for each enabled PlayoutONE input."""
    while True:
        try:
            configured = _configured_tcp_listener_inputs("playoutone", "playoutone_port", 3601)
            desired = {str(item["id"]): item for item in configured}
            for input_id, server in list(playoutone_servers.items()):
                source = desired.get(input_id)
                config = json.loads(source.get("input_config") or "{}") if source else {}
                port = int(config.get("playoutone_port") or 3601) if source else None
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or playoutone_server_configs.get(input_id) != signature or (server.sockets and server.sockets[0].getsockname()[1] != port):
                    server.close()
                    await server.wait_closed()
                    playoutone_servers.pop(input_id, None)
                    playoutone_server_configs.pop(input_id, None)
            occupied = _occupied_tcp_listener_ports()
            for input_id, source in desired.items():
                if input_id in playoutone_servers:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("playoutone_port") or 3601)
                if port in occupied:
                    logger.error("PlayoutONE input %s cannot bind TCP port %s because it is already in use by another configured input.", input_id, port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source: handle_playoutone_client(reader, writer, current),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"),
                        port=port,
                        limit=65536,
                    )
                    playoutone_servers[input_id] = server
                    playoutone_server_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
                    occupied.add(port)
                    logger.info("PlayoutONE Pro input %s listening on TCP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to start PlayoutONE input %s on TCP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("PlayoutONE TCP listener manager failed")
        await asyncio.sleep(5)


async def _process_breakawaycd_message(source: dict[str, Any], payload: bytes) -> None:
    """Parse one configurable JSON MQTT message into station metadata."""
    try:
        data = json.loads(payload.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("MQTT payload must be a JSON object.")
        config = json.loads(source.get("input_config") or "{}")
        if not isinstance(config, dict):
            raise ValueError("MQTT input configuration must be a JSON object.")
        mapping = config.get("mqtt_mapping")
        if mapping is None:
            mapping = {"title": "title"}
        if not isinstance(mapping, dict):
            raise ValueError("MQTT field mapping must be a JSON object.")
        allowed_fields = {"artist", "title", "album", "art", "duration", "asset_type", "dj", "next_title"}
        if set(mapping) - allowed_fields:
            raise ValueError("MQTT field mapping contains an unsupported metadata field.")
        if not isinstance(mapping.get("title"), str) or not mapping["title"].strip():
            raise ValueError("MQTT field mapping must include a non-empty title path.")
        if any(not isinstance(path, str) or not path.strip() for path in mapping.values()):
            raise ValueError("MQTT field paths must be non-empty strings.")
        def lookup(path: str) -> Any:
            value: Any = data
            for part in path.split("."):
                if not isinstance(value, dict) or part not in value:
                    return None
                value = value[part]
            return value
        values = {field: lookup(path) for field, path in mapping.items()}
        title = str(values.get("title") or "").strip()
        if not title:
            raise ValueError("Configured MQTT JSON title field is missing or blank.")
        station_id = str(source.get("station_id") or source["id"])
        received_at = datetime.now(timezone.utc).isoformat()
        metadata = {
            "id": source["id"], "name": source["name"], "shortcode": station_id,
            "station_id": station_id, "input_type": "breakawaycd", "online": True,
            "artist": str(values.get("artist") or "").strip(),
            "title": title, "album": str(values.get("album") or "").strip(),
            "art": str(values.get("art") or "").strip(),
            "duration": _playoutone_duration(values.get("duration")),
            "asset_type": str(values.get("asset_type") or "Music").strip(),
            "dj": str(values.get("dj") or "").strip() or None,
            "next_title": str(values.get("next_title") or "").strip(),
            "received_at": received_at,
        }
        metadata["metadata_changed"] = record_now_playing(metadata, received_at)
        latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
        latest_stations.append(metadata)
        if metadata["metadata_changed"]:
            await dispatch_metadata(metadata)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.warning("BreakawayCD MQTT input %s rejected a message: %s", source.get("id"), exc)


def _configured_breakawaycd_inputs() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Validate each BreakawayCD MQTT source independently before connecting."""
    configured: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for item in list_inputs():
        if item.get("input_type") != "breakawaycd" or not item.get("enabled"):
            continue
        input_id = item.get("id", "unknown")
        try:
            config = json.loads(item.get("input_config") or "{}")
            if not isinstance(config, dict):
                raise ValueError("configuration must be a JSON object")
            host = str(config.get("mqtt_host") or "").strip()
            topic = str(config.get("mqtt_topic") or "").strip()
            if not host or not topic:
                raise ValueError("mqtt_host and mqtt_topic are required")
            port = int(config.get("mqtt_port") or 1883)
            if not 1 <= port <= 65535:
                raise ValueError("mqtt_port must be between 1 and 65535")
            qos = int(config.get("mqtt_qos") or 0)
            if qos not in {0, 1, 2}:
                raise ValueError("mqtt_qos must be 0, 1, or 2")
            configured.append((item, config))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("BreakawayCD input %s has invalid MQTT configuration and was skipped: %s", input_id, exc)
    return configured


async def breakawaycd_mqtt_manager() -> None:
    """Maintain MQTT subscriptions for configured BreakawayCD inputs."""
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        logger.error("BreakawayCD MQTT inputs require paho-mqtt; install application requirements.")
        while True:
            await asyncio.sleep(30)
    clients: dict[str, tuple[Any, str]] = {}
    while True:
        try:
            configured = [
                ({**item, **(get_input(item["id"]) or {})}, config)
                for item, config in _configured_breakawaycd_inputs()
            ]
            desired = {str(item["id"]): (item, config) for item, config in configured}
            for input_id, (client, signature) in list(clients.items()):
                entry = desired.get(input_id)
                source = entry[0] if entry else None
                current = str(source.get("input_config") or "") if source else ""
                if not source or current != signature:
                    client.disconnect()
                    client.loop_stop()
                    clients.pop(input_id, None)
            for input_id, (source, config) in desired.items():
                if input_id in clients:
                    continue
                host = str(config.get("mqtt_host") or "").strip()
                port = int(config.get("mqtt_port") or 1883)
                topic = str(config.get("mqtt_topic") or "").strip()
                loop = asyncio.get_running_loop()
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"radio-metadata-{input_id}"[:64])
                username = str(config.get("mqtt_username") or "")
                if username:
                    client.username_pw_set(username, str(config.get("mqtt_password") or ""))
                if config.get("mqtt_tls"):
                    client.tls_set()
                def on_connect(client_obj, userdata, flags, reason_code, properties, current_topic=topic, qos=int(config.get("mqtt_qos") or 0), current_id=input_id):
                    if int(reason_code) == 0:
                        client_obj.subscribe(current_topic, qos=qos)
                        logger.info("BreakawayCD MQTT input %s subscribed to %s.", current_id, current_topic)
                    else:
                        logger.error("BreakawayCD MQTT input %s connection failed: %s", current_id, reason_code)
                def on_message(client_obj, userdata, message, current_source=source):
                    loop.call_soon_threadsafe(lambda: asyncio.create_task(_process_breakawaycd_message(current_source, bytes(message.payload))))
                client.on_connect = on_connect
                client.on_message = on_message
                try:
                    client.connect_async(host, port, keepalive=60)
                    client.loop_start()
                    clients[input_id] = (client, str(source.get("input_config") or ""))
                    logger.info("BreakawayCD MQTT input %s connecting to %s:%s.", input_id, host, port)
                except Exception as exc:
                    logger.error("BreakawayCD MQTT input %s could not connect: %s", input_id, exc)
        except asyncio.CancelledError:
            for client, _ in clients.values():
                client.disconnect()
                client.loop_stop()
            raise
        except Exception:
            logger.exception("BreakawayCD MQTT manager failed")
        await asyncio.sleep(5)


async def skylla_listener_loop() -> None:
    """Keep one TCP listener active for each enabled Skylla input."""
    while True:
        try:
            configured = _configured_tcp_listener_inputs("skylla", "skylla_port", 3605)
            desired = {str(item["id"]): item for item in configured}
            for input_id, server in list(skylla_servers.items()):
                source = desired.get(input_id)
                config = json.loads(source.get("input_config") or "{}") if source else {}
                port = int(config.get("skylla_port") or 3605) if source else None
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or skylla_server_configs.get(input_id) != signature or (server.sockets and server.sockets[0].getsockname()[1] != port):
                    server.close()
                    await server.wait_closed()
                    skylla_servers.pop(input_id, None)
                    skylla_server_configs.pop(input_id, None)
            occupied = _occupied_tcp_listener_ports()
            for input_id, source in desired.items():
                if input_id in skylla_servers:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("skylla_port") or 3605)
                if port in occupied:
                    logger.error("Skylla input %s cannot bind TCP port %s because it is already in use by another configured input.", input_id, port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source: handle_playoutone_client(reader, writer, current),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"),
                        port=port,
                        limit=65536,
                    )
                    skylla_servers[input_id] = server
                    skylla_server_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
                    occupied.add(port)
                    logger.info("Skylla input %s listening on TCP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to start Skylla input %s on TCP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Skylla TCP listener manager failed")
        await asyncio.sleep(5)



async def polling_loop() -> None:
    while True:
        try:
            await poll_sources(due_only=True)
            await flush_pending_output_metadata()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep the service alive, but never hide why automatic dispatch stopped.
            logger.exception("Automatic input polling/dispatch cycle failed")
        await asyncio.sleep(1)


def resolve_scheduled_station(station_id: str, now: datetime | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    configured = list_input_schedules(station_id)
    source_map = {item["id"]: item for item in latest_stations}
    resolution = resolve_input_schedule(configured, source_map, now)
    selected = source_map.get(str(resolution.get("selected_input_id") or ""))
    if not selected:
        return resolution, {}
    station = {
        **selected,
        "id": station_id,
        "name": station_id,
        "shortcode": station_id,
        "scheduled_input_id": selected["id"],
        "scheduled_input_name": selected.get("name", selected["id"]),
    }
    return resolution, station


async def input_schedule_loop() -> None:
    global last_input_schedule_state
    while True:
        try:
            station_ids = sorted({item["station_id"] for item in list_input_schedules()})
            current_ids: set[str] = set()
            now = datetime.now(timezone.utc)
            for station_id in station_ids:
                resolution, station = resolve_scheduled_station(station_id, now)
                selected_id = resolution.get("selected_input_id")
                signature = "|".join(str(station.get(key) or "") for key in ("artist", "title", "album", "art")) if station else ""
                state = f"{resolution.get('selected_schedule_id')}:{selected_id}:{signature}" if selected_id else None
                previous = last_input_schedule_state.get(station_id)
                last_input_schedule_state[station_id] = state
                current_ids.add(station_id)
                if state != previous and station:
                    await dispatch_metadata(station)
            for station_id in set(last_input_schedule_state) - current_ids:
                last_input_schedule_state.pop(station_id, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Input scheduling loop failed")
        await asyncio.sleep(1)


async def scheduled_message_loop() -> None:
    global last_scheduled_state
    while True:
        try:
            now = datetime.now(timezone.utc).isoformat()
            active_ids: set[str] = set()
            for station in latest_stations:
                station_id = str(station.get("station_id") or station.get("id") or "")
                if not station_id:
                    continue
                live_override = get_active_live_override(station_id, now)
                live_state = f"{live_override['id']}:{live_override['updated_at']}" if live_override else None
                previous_live_state = last_live_override_state.get(station_id)
                last_live_override_state[station_id] = live_state
                if live_state != previous_live_state and (live_state is not None or previous_live_state is not None):
                    await dispatch_metadata(station)
                active = get_active_scheduled_message(station_id, now)
                state = f"{active['id']}:{active['updated_at']}" if active else None
                previous = last_scheduled_state.get(station_id)
                last_scheduled_state[station_id] = state
                active_ids.add(station_id)
                if state != previous and (state is not None or previous is not None):
                    await dispatch_metadata(station)
            for station_id in set(last_scheduled_state) - active_ids:
                last_scheduled_state.pop(station_id, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled message processing failed")
        await asyncio.sleep(1)


async def process_westwoodone_datagram(source: dict[str, Any], payload: bytes) -> bool:
    config = json.loads(source.get("input_config") or "{}")
    if not isinstance(config, dict):
        raise ValueError("WestwoodOne input configuration must be a JSON object.")
    mapping = config.get("westwoodone_mapping")
    if mapping is not None and not isinstance(mapping, dict):
        raise ValueError("WestwoodOne field mapping must be a JSON object.")
    parsed = parse_westwoodone_datagram(
        payload,
        format_mode=config.get("westwoodone_format", "auto"),
        delimiter=config.get("westwoodone_delimiter", ","),
        mapping=mapping or {"title": 0, "artist": 1, "duration": 2},
        dps_pattern=config.get("westwoodone_dps_pattern") or r"DPS=\s*(?P<title>.*?)\s+by\s+(?P<artist>.+)",
    )
    received_at = datetime.now(timezone.utc).isoformat()
    station_id = str(source.get("station_id") or source["id"])
    metadata = {"id": source["id"], "name": source["name"], "shortcode": station_id, "station_id": station_id,
        "input_type": "westwoodone", "online": True, "artist": parsed["artist"], "title": parsed["title"],
        "album": "", "duration": parsed.get("duration"), "art": "", "asset_type": "Music",
        "dj": None, "listeners": None, "received_at": received_at}
    metadata["metadata_changed"] = record_now_playing(metadata, received_at)
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if metadata["metadata_changed"]:
        await dispatch_metadata(metadata)
    return True


async def westwoodone_listener_loop() -> None:
    """Bind one UDP socket per configured WestwoodOne Satellite input."""
    loop = asyncio.get_running_loop()
    class Receiver(asyncio.DatagramProtocol):
        def __init__(self, source: dict[str, Any]):
            self.source = source
        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            if len(data) > 8192:
                logger.warning("WestwoodOne input %s dropped oversized UDP datagram from %s", self.source.get("id"), addr[0])
                return
            asyncio.create_task(self.process(data, addr))
        async def process(self, data: bytes, addr: tuple[str, int]) -> None:
            try:
                await process_westwoodone_datagram(self.source, data)
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                logger.warning("WestwoodOne input %s rejected UDP datagram from %s: %s", self.source.get("id"), addr[0], exc)
        def error_received(self, exc: Exception) -> None:
            logger.warning("WestwoodOne UDP input %s socket error: %s", self.source.get("id"), exc)
    while True:
        try:
            configured = _configured_westwoodone_inputs()
            desired = {str(item["id"]): (item, port) for item, port in configured}
            for input_id, transport in list(westwoodone_transports.items()):
                desired_entry = desired.get(input_id)
                signature = json.dumps({
                    "input_config": desired_entry[0].get("input_config"),
                    "station_id": desired_entry[0].get("station_id"),
                    "port": desired_entry[1],
                }, sort_keys=True) if desired_entry else ""
                if not desired_entry or westwoodone_transport_configs.get(input_id) != signature:
                    transport.close()
                    westwoodone_transports.pop(input_id, None)
                    westwoodone_transport_configs.pop(input_id, None)
            occupied = {sock[1] for transport in westwoodone_transports.values()
                        if (sock := transport.get_extra_info("sockname"))}
            for input_id, (source, port) in desired.items():
                if input_id in westwoodone_transports:
                    continue
                if port in occupied:
                    logger.error("WestwoodOne input %s cannot bind UDP port %s because it is already in use.", input_id, port)
                    continue
                try:
                    transport, _ = await loop.create_datagram_endpoint(
                        lambda current=source: Receiver(current),
                        local_addr=(os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"), port))
                    westwoodone_transports[input_id] = transport
                    westwoodone_transport_configs[input_id] = json.dumps({
                        "input_config": source.get("input_config"), "station_id": source.get("station_id"), "port": port,
                    }, sort_keys=True)
                    occupied.add(port)
                    logger.info("WestwoodOne Satellite input %s listening on UDP port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to bind WestwoodOne input %s to UDP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("WestwoodOne UDP listener manager failed")
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global poll_task
    initialize_database()
    poll_task = asyncio.create_task(polling_loop(), name="radio-metadata-poller")
    schedule_task = asyncio.create_task(scheduled_message_loop(), name="radio-metadata-scheduler")
    input_schedule_task = asyncio.create_task(input_schedule_loop(), name="radio-metadata-input-scheduler")
    playoutone_task = asyncio.create_task(playoutone_listener_loop(), name="radio-metadata-playoutone-listeners")
    skylla_task = asyncio.create_task(skylla_listener_loop(), name="radio-metadata-skylla-listeners")
    breakawaycd_task = asyncio.create_task(breakawaycd_mqtt_manager(), name="radio-metadata-breakawaycd-mqtt")
    rcszetta_task = asyncio.create_task(rcszetta_listener_loop(), name="radio-metadata-rcszetta-listeners")
    rcsnexgen_task = asyncio.create_task(rcsnexgen_listener_loop(), name="radio-metadata-rcsnexgen-listeners")
    rivendell_task = asyncio.create_task(rivendell_connection_manager(), name="radio-metadata-rivendell-pad")
    scottstudio_task = asyncio.create_task(scottstudio_listener_loop(), name="radio-metadata-scottstudio-listeners")
    wideorbit_task = asyncio.create_task(wideorbit_listener_loop(), name="radio-metadata-wideorbit-listeners")
    xdevel_task = asyncio.create_task(xdevel_listener_loop(), name="radio-metadata-xdevel-tcp-listeners")
    xdevel_udp_task = asyncio.create_task(xdevel_udp_listener_loop(), name="radio-metadata-xdevel-udp-listeners")
    zenofm_task = asyncio.create_task(zenofm_connection_manager(), name="radio-metadata-zenofm-sse")
    audiovault_task = asyncio.create_task(audiovault_connection_manager(), name="radio-metadata-audiovault-tcp")
    megaseg_task = asyncio.create_task(megaseg_listener_loop(), name="radio-metadata-megaseg-tcp-json")
    myriadocp_tcp_task = asyncio.create_task(myriadocp_tcp_listener_loop(), name="radio-metadata-myriadocp-tcp-xml")
    westwoodone_task = asyncio.create_task(westwoodone_listener_loop(), name="radio-metadata-westwoodone-udp")
    yield
    for task in list(background_dispatch_tasks):
        task.cancel()
    if background_dispatch_tasks:
        await asyncio.gather(*background_dispatch_tasks, return_exceptions=True)
    background_dispatch_tasks.clear()
    westwoodone_task.cancel()
    with suppress(asyncio.CancelledError):
        await westwoodone_task
    for transport in list(westwoodone_transports.values()):
        transport.close()
    westwoodone_transports.clear()
    westwoodone_transport_configs.clear()
    schedule_task.cancel()
    with suppress(asyncio.CancelledError):
        await schedule_task
    input_schedule_task.cancel()
    with suppress(asyncio.CancelledError):
        await input_schedule_task
    playoutone_task.cancel()
    with suppress(asyncio.CancelledError):
        await playoutone_task
    breakawaycd_task.cancel()
    with suppress(asyncio.CancelledError):
        await breakawaycd_task
    skylla_task.cancel()
    with suppress(asyncio.CancelledError):
        await skylla_task
    rcszetta_task.cancel()
    with suppress(asyncio.CancelledError):
        await rcszetta_task
    rcsnexgen_task.cancel()
    with suppress(asyncio.CancelledError):
        await rcsnexgen_task
    for server in list(rcsnexgen_servers.values()):
        server.close()
        await server.wait_closed()
    rcsnexgen_servers.clear()
    rcsnexgen_server_configs.clear()
    myriadocp_tcp_task.cancel()
    with suppress(asyncio.CancelledError):
        await myriadocp_tcp_task
    for server in list(myriadocp_tcp_servers.values()):
        server.close()
        await server.wait_closed()
    myriadocp_tcp_servers.clear()
    myriadocp_tcp_server_configs.clear()
    megaseg_task.cancel()
    with suppress(asyncio.CancelledError):
        await megaseg_task
    for server in list(megaseg_servers.values()):
        server.close()
        await server.wait_closed()
    megaseg_servers.clear()
    megaseg_server_configs.clear()
    audiovault_task.cancel()
    with suppress(asyncio.CancelledError):
        await audiovault_task
    for task in list(audiovault_tasks.values()):
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    audiovault_tasks.clear()
    audiovault_task_configs.clear()
    zenofm_task.cancel()
    with suppress(asyncio.CancelledError):
        await zenofm_task
    for task in list(zenofm_tasks.values()):
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    zenofm_tasks.clear()
    zenofm_task_configs.clear()
    xdevel_task.cancel()
    with suppress(asyncio.CancelledError):
        await xdevel_task
    xdevel_udp_task.cancel()
    with suppress(asyncio.CancelledError):
        await xdevel_udp_task
    for transport in list(xdevel_udp_transports.values()):
        transport.close()
    xdevel_udp_transports.clear()
    xdevel_udp_configs.clear()
    for server in list(xdevel_servers.values()):
        server.close()
        await server.wait_closed()
    xdevel_servers.clear()
    xdevel_server_configs.clear()
    wideorbit_task.cancel()
    with suppress(asyncio.CancelledError):
        await wideorbit_task
    for server in list(wideorbit_servers.values()):
        server.close()
        await server.wait_closed()
    wideorbit_servers.clear()
    wideorbit_server_configs.clear()
    scottstudio_task.cancel()
    with suppress(asyncio.CancelledError):
        await scottstudio_task
    for server in list(scottstudio_servers.values()):
        server.close()
        await server.wait_closed()
    scottstudio_servers.clear()
    scottstudio_server_configs.clear()
    rivendell_task.cancel()
    with suppress(asyncio.CancelledError):
        await rivendell_task
    for task in list(rivendell_tasks.values()):
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    rivendell_tasks.clear()
    rivendell_task_configs.clear()
    for server in list(playoutone_servers.values()):
        server.close()
        await server.wait_closed()
    playoutone_servers.clear()
    playoutone_server_configs.clear()
    for server in list(skylla_servers.values()):
        server.close()
        await server.wait_closed()
    skylla_servers.clear()
    skylla_server_configs.clear()
    for server in list(rcszetta_servers.values()):
        server.close()
        await server.wait_closed()
    rcszetta_servers.clear()
    rcszetta_server_configs.clear()
    if poll_task:
        poll_task.cancel()
        with suppress(asyncio.CancelledError):
            await poll_task


app = FastAPI(
    title="Radio Metadata",
    description="Radio metadata management and integration API.",
    version=__version__,
    lifespan=lifespan,
)

_auth_attempts: dict[str, list[float]] = {}

@app.middleware('http')
async def require_dashboard_login(request: Request, call_next):
    path = request.url.path
    public = path == '/login' or path in {'/api/auth/status', '/api/auth/setup', '/api/auth/login'} or path.startswith('/static/') or path.startswith('/api/webhooks/') or path.startswith('/artwork/')
    if os.getenv('RADIO_METADATA_TESTING') == '1' or public:
        return await call_next(request)
    username = session_username(request.cookies.get('radio_metadata_session'))
    if username:
        request.state.auth_username = username
        return await call_next(request)
    if path == '/' or not path.startswith('/api/'):
        return RedirectResponse('/login', status_code=303)
    return Response(json.dumps({'detail': 'Sign in to continue.'}), status_code=401, media_type='application/json')

@app.get('/login')
async def login_page() -> FileResponse:
    return FileResponse(ROOT / 'static' / 'login.html')

@app.get('/api/auth/status')
async def auth_status(request: Request) -> dict[str, Any]:
    username = session_username(request.cookies.get('radio_metadata_session'))
    return {'setup_required': not admin_exists(), 'authenticated': bool(username), 'username': username}

def set_auth_cookie(response: Response, request: Request, token: str) -> None:
    secure = request.url.scheme == 'https' or request.headers.get('x-forwarded-proto', '').lower() == 'https'
    response.set_cookie('radio_metadata_session', token, max_age=43200, httponly=True, secure=secure, samesite='strict', path='/')

@app.post('/api/auth/setup')
async def setup_admin(item: AuthCredentials, request: Request) -> Response:
    if admin_exists():
        raise HTTPException(status_code=409, detail='Administrator setup has already been completed.')
    if not create_admin(item.username, item.password):
        raise HTTPException(status_code=409, detail='Administrator setup has already been completed.')
    token = create_session(item.username)
    response = Response(json.dumps({'authenticated': True, 'username': item.username.lower()}), media_type='application/json')
    set_auth_cookie(response, request, token)
    return response

@app.post('/api/auth/login')
async def login(item: AuthCredentials, request: Request) -> Response:
    ip = request.client.host if request.client else 'unknown'
    now = asyncio.get_running_loop().time()
    recent = [stamp for stamp in _auth_attempts.get(ip, []) if now - stamp < 600]
    if len(recent) >= 10:
        raise HTTPException(status_code=429, detail='Too many sign-in attempts. Wait ten minutes and try again.')
    if not verify_admin(item.username, item.password):
        recent.append(now)
        _auth_attempts[ip] = recent
        raise HTTPException(status_code=401, detail='Incorrect username or password.')
    _auth_attempts.pop(ip, None)
    token = create_session(item.username)
    response = Response(json.dumps({'authenticated': True, 'username': item.username.lower()}), media_type='application/json')
    set_auth_cookie(response, request, token)
    return response

@app.post('/api/auth/logout')
async def logout(request: Request) -> Response:
    delete_session(request.cookies.get('radio_metadata_session'))
    response = Response(json.dumps({'logged_out': True}), media_type='application/json')
    response.delete_cookie('radio_metadata_session', path='/', httponly=True, samesite='strict')
    return response



@app.get("/api/settings")
async def application_settings() -> dict[str, Any]:
    return {"settings": get_application_settings()}


@app.put("/api/settings")
async def update_application_settings(item: ApplicationSettingsUpdate) -> dict[str, Any]:
    payload = item.model_dump(exclude_unset=True, exclude_none=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No settings were provided.")
    settings = save_application_settings(payload)
    return {"settings": settings, "message": "Application settings saved."}


@app.get("/api/artwork/settings/{station_id}")
async def get_station_artwork_configuration(station_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", station_id):
        raise HTTPException(status_code=400, detail="Invalid station ID.")
    settings = get_station_artwork_settings(station_id)
    return {"settings": settings, "defaults": get_application_settings()}


@app.put("/api/artwork/settings/{station_id}")
async def update_station_artwork_configuration(station_id: str, item: StationArtworkSettingsUpdate) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", station_id):
        raise HTTPException(status_code=400, detail="Invalid station ID.")
    payload = item.model_dump(exclude_unset=True)
    if not payload:
        raise HTTPException(status_code=400, detail="No station artwork settings were provided.")
    if "fallback_url" in payload:
        value = str(payload["fallback_url"] or "").strip()
        if value:
            parsed = urlsplit(value)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise HTTPException(status_code=422, detail="Station fallback artwork URL must be a valid HTTPS URL without embedded credentials.")
        payload["fallback_url"] = value
    settings = save_station_artwork_settings(station_id, payload)
    return {"settings": settings, "message": "Station artwork settings saved."}


HTTPS_HELPER = Path(os.getenv("RADIO_METADATA_HTTPS_HELPER", "/usr/local/sbin/radio-metadata-https"))


@app.get("/api/settings/https/status")
async def https_status(domain: str = Query(min_length=4, max_length=253)) -> dict[str, Any]:
    normalized = LetsEncryptRequest(domain=domain, email="admin@example.com").domain
    if not HTTPS_HELPER.is_file():
        return {"available": False, "configured": False, "message": "HTTPS management helper is not installed. Run the latest installer to enable this feature."}
    try:
        result = subprocess.run(
            ["sudo", "-n", str(HTTPS_HELPER), "status", normalized],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45, check=False,
        )
        if result.returncode != 0:
            return {"available": True, "configured": False, "message": (result.stderr or result.stdout or "Unable to read certificate status.").strip()[-500:]}
        data = json.loads(result.stdout)
        return {"available": True, **data}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {"available": True, "configured": False, "message": f"Unable to read HTTPS status: {exc}"}


@app.post("/api/settings/https/enable")
async def enable_https(item: LetsEncryptRequest) -> dict[str, Any]:
    if not HTTPS_HELPER.is_file():
        raise HTTPException(status_code=503, detail="HTTPS management helper is not installed. Run the latest installer to enable this feature.")
    try:
        result = subprocess.run(
            ["sudo", "-n", str(HTTPS_HELPER), "enable", item.domain, item.email],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=720, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="Let's Encrypt setup timed out. Check the server logs and certificate status before retrying.") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"Unable to start HTTPS setup: {exc}") from exc
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError:
        data = {"message": (result.stderr or result.stdout or "HTTPS setup failed.").strip()[-1000:]}
    if result.returncode != 0 or not data.get("success"):
        raise HTTPException(status_code=400, detail=data.get("message", "Let's Encrypt could not issue the certificate."))
    return data


@app.get("/api/update")
async def check_update() -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=15.0, headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}) as client:
                response = await client.get(f"https://api.github.com/repos/{GITHUB_REPO}/commits/main")
                response.raise_for_status()
                latest = response.json()
            local = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5, check=True).stdout.strip()
            latest_sha = latest["sha"]
            return {"current_version": app.version, "current_commit": local[:7], "latest_commit": latest_sha[:7], "update_available": local != latest_sha, "checked_at": datetime.now(timezone.utc).isoformat()}
        except (httpx.HTTPError, KeyError, OSError, subprocess.SubprocessError) as exc:
            last_error = exc
            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))
    raise HTTPException(status_code=503, detail=f"Unable to check GitHub after 3 attempts: {last_error}") from last_error


def write_update_status(state: str, message: str) -> None:
    UPDATE_STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"state": state, "message": message, "updated_at": datetime.now(timezone.utc).isoformat()}
    temporary = UPDATE_STATUS_FILE.with_name(UPDATE_STATUS_FILE.name + ".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temporary, UPDATE_STATUS_FILE)


@app.get("/api/update/status")
async def update_status() -> dict[str, Any]:
    if not UPDATE_STATUS_FILE.exists():
        return {"state": "idle", "message": "No update has been run yet."}
    try:
        result = json.loads(UPDATE_STATUS_FILE.read_text(encoding="utf-8"))
        if result.get("state") not in {"idle", "starting", "running", "success", "failed"}:
            return {"state": "unknown", "message": "The updater returned an unrecognized status."}

        # A crashed or never-started transient systemd job must not leave the
        # dashboard's Update button disabled forever. Give systemd a short
        # launch window, then reconcile a busy status against the real unit.
        if result.get("state") in {"starting", "running"}:
            updated_at = result.get("updated_at")
            stale = True
            if isinstance(updated_at, str):
                try:
                    stamp = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    stale = (datetime.now(timezone.utc) - stamp).total_seconds() > 20
                except ValueError:
                    stale = True
            if stale:
                try:
                    worker = subprocess.run(
                        ["systemctl", "is-active", "radio-metadata-update.service"],
                        stdin=subprocess.DEVNULL, capture_output=True, text=True,
                        timeout=3, check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    worker = None
                if worker is not None and worker.stdout.strip() not in {"active", "activating", "reloading"}:
                    result = {
                        "state": "failed",
                        "message": "The updater is no longer running and did not report completion. Check the updater log before trying again.",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                    write_update_status(result["state"], result["message"])
                    result = json.loads(UPDATE_STATUS_FILE.read_text(encoding="utf-8"))
        return result
    except (OSError, ValueError):
        return {"state": "unknown", "message": "Update status is temporarily unavailable."}


@app.post("/api/update")
async def start_update() -> dict[str, str]:
    async with update_lock:
        status = await update_status()
        if status.get("state") in {"starting", "running"}:
            raise HTTPException(status_code=409, detail="An update is already running.")
        helper = "/usr/local/sbin/radio-metadata-update"
        if not Path(helper).is_file():
            raise HTTPException(status_code=503, detail="Updater is not installed. Re-run the latest installer first.")
        write_update_status("starting", "Preparing the update service.")
        try:
            result = subprocess.run(
                ["sudo", "-n", helper],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=12, check=False,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "The updater could not be launched.").strip()[-1000:]
                write_update_status("failed", f"Unable to launch updater: {detail}")
                raise HTTPException(status_code=503, detail=f"Unable to launch updater: {detail}")
        except subprocess.TimeoutExpired as exc:
            write_update_status("failed", "The updater launch command timed out. No update was confirmed.")
            raise HTTPException(status_code=503, detail="The updater launch command timed out.") from exc
        except OSError as exc:
            write_update_status("failed", f"Unable to launch updater: {exc}")
            raise HTTPException(status_code=503, detail=f"Unable to launch updater: {exc}") from exc
        return {"status": "started", "message": "Update service accepted the job. Monitoring will continue through the restart."}


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "application": "radio-metadata", "version": app.version}


@app.get("/api/inputs")
async def inputs() -> dict[str, Any]:
    items = list_inputs()
    for item in items:
        config = json.loads(item.get("input_config") or "{}")
        if item.get("input_type") == "megaseg":
            item["megaseg_tcp_port"] = int(config.get("megaseg_tcp_port") or 9001)
        elif item.get("input_type") == "bsiopx":
            item.update({key: config.get(key) for key in ("bsiopx_path", "bsiopx_mapping")})
        elif item.get("input_type") == "skylla":
            item.update({"skylla_port": int(config.get("skylla_port") or 3605), "skylla_mapping": config.get("skylla_mapping") or {}})
        elif item.get("input_type") == "rcsnexgen":
            item.update({"rcsnexgen_port": int(config.get("rcsnexgen_port") or 3606), "rcsnexgen_mapping": config.get("rcsnexgen_mapping") or {}})
        elif item.get("input_type") in {"vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"}:
            item.update({key: config.get(key) for key in ("vendor_profile", "vendor_transport", "file_path", "file_format", "field_mapping", "response_format", "auth_type", "tcp_host", "tcp_port")})
            item["vendor_profile"] = item.get("vendor_profile") or item.get("input_type")

    return {"count": len(items), "inputs": items}


async def run_input_connection_test(source: dict[str, Any]) -> dict[str, Any]:
    """Test an input without saving it or adding a song-history entry."""
    timeout = httpx.Timeout(25.0, connect=8.0) if source["input_type"] == "acrcloud" else httpx.Timeout(8.0, connect=4.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        result = await read_station(client, source, record_history=False)
    summary = {"name": source["name"], "base_url": source["base_url"], "station_shortcode": source["station_shortcode"], "input_type": source["input_type"]}
    if result.get("error"):
        return {"success": False, "online": False, "input": summary, "error": result["error"]}
    return {
        "success": bool(result.get("online")),
        "online": bool(result.get("online")),
        "input": summary,
        "metadata": {key: result.get(key) for key in ("artist", "title", "album", "art", "is_live", "dj", "listeners", "next_title", "program_name", "program_format", "program_id", "description", "genre", "asset_type", "duration", "temperature", "weather_condition", "humidity", "wind_speed", "weather_location")},
        "checked_at": result.get("received_at"),
        "message": "Connection successful; station metadata was received." if result.get("online") else "The API responded, but the station reports that it is offline.",
    }


@app.post("/api/inputs/test")
async def test_input_connection(item: InputCreate) -> dict[str, Any]:
    if item.input_type in {"http", "vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"}:
        if item.auth_type == "bearer" and not item.auth_token.strip():
            raise HTTPException(status_code=422, detail="Enter a bearer token.")
        if item.auth_type == "basic" and not item.auth_username.strip():
            raise HTTPException(status_code=422, detail="Enter a basic-auth username.")
    source = input_payload(item)
    source["id"] = "connection-test"
    return await run_input_connection_test(source)


@app.post("/api/inputs/{input_id}/test")
async def test_saved_input_connection(input_id: str) -> dict[str, Any]:
    from app.database import get_input
    source = get_input(input_id)
    if not source:
        raise HTTPException(status_code=404, detail="Input not found")
    return await run_input_connection_test(source)


@app.post("/api/inputs", status_code=201)
async def create_input(item: InputCreate) -> dict[str, Any]:
    if item.input_type in {"http", "vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"}:
        if item.auth_type == "bearer" and not item.auth_token.strip():
            raise HTTPException(status_code=422, detail="Enter a bearer token.")
        if item.auth_type == "basic" and not item.auth_username.strip():
            raise HTTPException(status_code=422, detail="Enter a basic-auth username.")
    if item.input_type == "breakawaycd" and bool(item.mqtt_username.strip()) != bool(item.mqtt_password):
        raise HTTPException(status_code=422, detail="Enter both MQTT username and password, or leave both blank.")
    if item.input_type == "acrcloud" and (not item.acrcloud_access_key.strip() or not item.acrcloud_access_secret.strip()):
        raise HTTPException(status_code=422, detail="ACRCloud access key and access secret are required.")
    if item.input_type == "spinitron" and not item.spinitron_api_key.strip():
        raise HTTPException(status_code=422, detail="Spinitron station API key is required.")
    if item.input_type == "nprmetapub" and not item.metapub_api_key.strip():
        raise HTTPException(status_code=422, detail="NPR PRSS MetaPub National PI requires the API client ID supplied by NPR Distribution.")
    if item.input_type == "openweather" and not item.weather_api_key.strip():
        raise HTTPException(status_code=422, detail="OpenWeather requires an API key from your OpenWeather account.")
    payload = input_payload(item)
    if any(existing["id"] == payload["id"] for existing in list_inputs()):
        payload["id"] = f"{payload['id']}-{uuid4().hex[:6]}"
    response: dict[str, Any] = {"input": None}
    if item.input_type in {"webhook", "radioboss", "mairlist", "megaseg", "nextkast", "zenon"}:
        token = secrets.token_urlsafe(32)
        payload["webhook_secret_hash"] = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if item.input_type == "webhook":
            response["webhook_token"] = token
            response["webhook_url"] = f"/api/webhooks/{payload['id']}"
        elif item.input_type == "radioboss":
            response["radioboss_token"] = token
            response["radioboss_url"] = f"/api/radioboss/{payload['id']}"
        elif item.input_type == "mairlist":
            response["mairlist_token"] = token
            response["mairlist_url"] = f"/api/mairlist/{payload['id']}"
        elif item.input_type == "megaseg":
            response["megaseg_token"] = token
            response["megaseg_url"] = f"/api/megaseg/{payload['id']}"
        elif item.input_type == "nextkast":
            response["nextkast_token"] = token
            response["nextkast_url"] = f"/api/nextkast/{payload['id']}"
        else:
            response["zenon_token"] = token
            response["zenon_url"] = f"/api/zenon/{payload['id']}"
    response["input"] = save_input(payload)
    return response


@app.put("/api/inputs/{input_id}")
async def update_input(input_id: str, item: InputUpdate) -> dict[str, Any]:
    from app.database import get_input
    existing = get_input(input_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Input not found")
    payload = input_payload(item, input_id)
    token_input_types = {"webhook", "radioboss", "mairlist", "megaseg", "nextkast", "zenon"}
    if item.input_type in token_input_types and existing.get("input_type") == item.input_type:
        # Keep the existing token hash when editing connector settings.
        # The raw token is intentionally not stored or returned here.
        payload["webhook_secret_hash"] = existing.get("webhook_secret_hash")
    elif existing.get("input_type") != item.input_type:
        # Revoke credentials tied to the previous connector type. An empty
        # string intentionally clears the database's COALESCE-preserved hash.
        payload["webhook_secret_hash"] = ""
    if item.input_type in {"http", "vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud", "acrcloud", "nprmetapub", "spinitron", "openweather", "breakawaycd"} and existing.get("input_config"):
        previous_config = json.loads(existing["input_config"] or "{}")
        next_config = json.loads(payload["input_config"])
        if item.input_type in {"http", "vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"} and item.auth_type == previous_config.get("auth_type") and item.auth_type in {"bearer", "basic"}:
            secrets_to_keep = ("auth_token", "auth_username", "auth_password")
        elif item.input_type == "acrcloud":
            secrets_to_keep = ("acrcloud_access_key", "acrcloud_access_secret")
        elif item.input_type == "nprmetapub":
            secrets_to_keep = ("metapub_api_key",)
        elif item.input_type == "spinitron":
            secrets_to_keep = ("spinitron_api_key",)
        elif item.input_type == "openweather":
            secrets_to_keep = ("weather_api_key",)
        elif item.input_type == "breakawaycd":
            secrets_to_keep = ("mqtt_username", "mqtt_password")
        else:
            secrets_to_keep = ()
        for secret in secrets_to_keep:
            if not next_config.get(secret) and previous_config.get(secret):
                next_config[secret] = previous_config[secret]
        payload["input_config"] = json.dumps(next_config)
        if item.input_type in {"http", "vendor_profile", "arrakis_apex", "dalet_galaxy", "genesys", "iautomate_radio", "live365", "radio_cloud"}:
            if item.auth_type == "bearer" and not next_config.get("auth_token"):
                raise HTTPException(status_code=422, detail="Enter a bearer token or keep the saved credential.")
            if item.auth_type == "basic" and not next_config.get("auth_username"):
                raise HTTPException(status_code=422, detail="Enter a basic-auth username or keep the saved credential.")
        if item.input_type == "acrcloud" and (not next_config.get("acrcloud_access_key") or not next_config.get("acrcloud_access_secret")):
            raise HTTPException(status_code=422, detail="ACRCloud access key and access secret are required.")
    if item.input_type == "spinitron":
        saved_config = json.loads(payload.get("input_config") or "{}")
        if not saved_config.get("spinitron_api_key"):
            raise HTTPException(status_code=422, detail="Spinitron station API key is required.")
    if item.input_type == "nprmetapub":
        saved_config = json.loads(payload.get("input_config") or "{}")
        if not saved_config.get("metapub_api_key"):
            raise HTTPException(status_code=422, detail="NPR PRSS MetaPub API client ID is required.")
    if item.input_type == "openweather":
        saved_config = json.loads(payload.get("input_config") or "{}")
        if not saved_config.get("weather_api_key"):
            raise HTTPException(status_code=422, detail="OpenWeather API key is required.")
    return {"input": save_input(payload)}


@app.post("/api/inputs/{input_id}/rotate-secret")
async def rotate_webhook_secret(input_id: str) -> dict[str, Any]:
    source = get_webhook_input(input_id)
    if not source:
        raise HTTPException(status_code=404, detail="Webhook input not found")
    token = secrets.token_urlsafe(32)
    from app.database import save_input as persist_input
    existing = next((item for item in list_inputs() if item["id"] == input_id), None)
    if not existing:
        raise HTTPException(status_code=404, detail="Input not found")
    payload = {**existing, "webhook_secret_hash": hashlib.sha256(token.encode("utf-8")).hexdigest()}
    saved = persist_input(payload)
    return {"input": saved, "webhook_token": token, "webhook_url": f"/api/webhooks/{input_id}"}


async def _read_limited_request_body(request: Request, max_bytes: int, description: str) -> bytes:
    """Read a request body incrementally and stop as soon as its size limit is exceeded."""
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
        if declared_length < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
        if declared_length > max_bytes:
            raise HTTPException(status_code=413, detail=f"{description} exceeds {max_bytes // 1024} KiB")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise HTTPException(status_code=413, detail=f"{description} exceeds {max_bytes // 1024} KiB")
        body.extend(chunk)
    raw = bytes(body)
    # Preserve the bounded bytes for Starlette's multipart/form parser and later body reads.
    request._body = raw
    return raw


@app.post("/api/webhooks/{input_id}")
async def receive_webhook(input_id: str, request: Request) -> dict[str, Any]:
    source = get_webhook_input(input_id)
    if not source or not source["enabled"]:
        raise HTTPException(status_code=404, detail="Webhook input not found or disabled")
    supplied = request.headers.get("x-radio-metadata-token", "")
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    expected = source.get("webhook_secret_hash") or ""
    actual = hashlib.sha256(supplied.encode("utf-8")).hexdigest() if supplied else ""
    if not supplied or not hmac.compare_digest(actual, expected):
        raise HTTPException(status_code=401, detail="Invalid webhook token")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="Content-Type must be application/json")
    raw = await _read_limited_request_body(request, 65536, "Webhook payload")
    try:
        item = WebhookMetadata.model_validate_json(raw)
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Invalid metadata payload") from exc
    received_at = datetime.now(timezone.utc)
    played_at = item.played_at or received_at
    metadata = {
        "id": source["id"], "station_id": source.get("station_id") or source["id"], "name": source["name"],
        "shortcode": source.get("station_id") or source["id"],
        "input_type": "webhook", "online": True,
        "artist": item.artist.strip(), "title": item.title.strip(),
        "album": item.album.strip(), "art": item.artwork_url.strip(),
        "duration": item.duration, "asset_type": item.asset_type.strip(), "is_live": item.is_live,
        "dj": item.dj, "listeners": item.listeners,
        "next_title": item.next_title.strip(),
        "received_at": received_at.isoformat(),
        "played_at": played_at.astimezone(timezone.utc).isoformat(),
    }
    changed = record_now_playing(metadata, metadata["received_at"])
    metadata["metadata_changed"] = changed
    latest_stations[:] = [value for value in latest_stations if value.get("id") != source["id"]]
    latest_stations.append(metadata)
    if changed:
        await dispatch_metadata(metadata)
    return {"accepted": True, "metadata_changed": changed, "station_id": metadata["shortcode"]}


@app.post("/api/inputs/{input_id}/rotate-zenon-token")
async def rotate_zenon_token(input_id: str) -> dict[str, Any]:
    source = get_zenon_input(input_id)
    if not source:
        raise HTTPException(status_code=404, detail="Zenon Media input not found")
    existing = get_input(input_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Input not found")
    token = secrets.token_urlsafe(32)
    from app.database import save_input as persist_input
    payload = {**existing, "webhook_secret_hash": hashlib.sha256(token.encode("utf-8")).hexdigest()}
    saved = persist_input(payload)
    return {"input": saved, "zenon_token": token, "zenon_url": f"/api/zenon/{input_id}"}


@app.post("/api/zenon/{input_id}")
async def receive_zenon_metadata(input_id: str, request: Request) -> dict[str, Any]:
    source = get_zenon_input(input_id)
    if not source or not source["enabled"]:
        raise HTTPException(status_code=404, detail="Zenon Media input not found or disabled")
    supplied = request.headers.get("x-radio-metadata-token", "")
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not supplied:
        supplied = request.query_params.get("token", "")
    expected = source.get("webhook_secret_hash") or ""
    actual = hashlib.sha256(supplied.encode("utf-8")).hexdigest() if supplied else ""
    if not supplied or not hmac.compare_digest(actual, expected):
        raise HTTPException(status_code=401, detail="Invalid Zenon Media token")
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > 65536:
                raise HTTPException(status_code=413, detail="Zenon XML payload exceeds 64 KiB")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(status_code=413, detail="Zenon XML payload exceeds 64 KiB")
    raw = bytes(body)
    # Starlette's form parser can now consume the already-bounded multipart body.
    request._body = raw
    if content_type == "multipart/form-data":
        try:
            form = await request.form()
            candidates = [str(value) for _, value in form.multi_items() if isinstance(value, str)]
            xml_text = next((value for value in candidates if value.lstrip().startswith("<")), "")
        except Exception as exc:
            raise HTTPException(status_code=422, detail="Invalid Zenon multipart XML payload") from exc
        if not xml_text:
            raise HTTPException(status_code=422, detail="Zenon multipart request did not contain an XML field")
        raw = xml_text.encode("utf-8")
    elif content_type not in {"application/xml", "text/xml", ""}:
        raise HTTPException(status_code=415, detail="Zenon input requires application/xml, text/xml, or multipart/form-data")
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", raw, re.IGNORECASE):
        raise HTTPException(status_code=422, detail="Zenon XML document types and entity declarations are not accepted")
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid Zenon XML document") from exc
    try:
        config = json.loads(source.get("input_config") or "{}")
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="Zenon input configuration is invalid; review the XML item path and field mapping") from exc
    if not isinstance(config, dict):
        raise HTTPException(status_code=422, detail="Zenon input configuration must be a JSON object")
    raw_item_path = config.get("zenon_item_path") or "."
    if not isinstance(raw_item_path, str) or not raw_item_path.strip():
        raise HTTPException(status_code=422, detail="Zenon XML item path must be a non-empty string")
    item_path = raw_item_path.strip()
    try:
        item = root if item_path == "." else root.find(item_path)
    except SyntaxError as exc:
        raise HTTPException(status_code=422, detail="Invalid Zenon XML item path") from exc
    if item is None:
        raise HTTPException(status_code=422, detail="Zenon XML item path did not match an element")
    mapping = config.get("field_mapping")
    if mapping is not None and not isinstance(mapping, dict):
        raise HTTPException(status_code=422, detail="Zenon field mapping must be a JSON object")
    mapping = mapping or {"artist":"./Artist","title":"./Title"}
    if not isinstance(mapping.get("title"), str) or not mapping.get("title", "").strip():
        raise HTTPException(status_code=422, detail="Zenon title mapping must be a non-empty XML element path")
    if any(not isinstance(path, str) for path in mapping.values()):
        raise HTTPException(status_code=422, detail="Zenon field mapping paths must be strings")
    def mapped(field: str) -> str:
        path = mapping.get(field)
        if not path:
            return ""
        try:
            node = item.find(path)
        except SyntaxError:
            return ""
        return (node.text or "").strip() if node is not None else ""
    title = mapped("title")
    if not title:
        raise HTTPException(status_code=422, detail="Zenon XML mapping did not produce a title; check the item path and title mapping")
    duration_raw = mapped("duration")
    duration = None
    if duration_raw:
        try:
            if ":" in duration_raw:
                parts = [int(part) for part in duration_raw.split(":")]
                duration = parts[-1] + parts[-2] * 60 + (parts[-3] * 3600 if len(parts) >= 3 else 0)
            else:
                duration = int(float(duration_raw))
            if duration < 0 or duration > 86400:
                duration = None
        except (ValueError, OverflowError):
            duration = None
    received_at = datetime.now(timezone.utc)
    station_id = source.get("station_id") or source["id"]
    metadata = {
        "id": source["id"], "station_id": station_id, "name": source["name"],
        "shortcode": station_id, "input_type": "zenon", "online": True,
        "artist": mapped("artist")[:300], "title": title[:500],
        "album": mapped("album")[:300], "art": mapped("art")[:2048],
        "duration": duration, "asset_type": mapped("asset_type")[:80],
        "dj": mapped("dj")[:200] or None, "listeners": None,
        "next_title": mapped("next_title")[:500],
        "received_at": received_at.isoformat(), "played_at": received_at.isoformat(),
    }
    changed = record_now_playing(metadata, metadata["received_at"])
    metadata["metadata_changed"] = changed
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if changed:
        await dispatch_metadata(metadata)
    return {"accepted": True, "metadata_changed": changed, "station_id": station_id}


@app.post("/api/inputs/{input_id}/rotate-nextkast-token")
async def rotate_nextkast_token(input_id: str) -> dict[str, Any]:
    source = get_nextkast_input(input_id)
    if not source:
        raise HTTPException(status_code=404, detail="NextKast input not found")
    existing = get_input(input_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Input not found")
    token = secrets.token_urlsafe(32)
    from app.database import save_input as persist_input
    payload = {**existing, "webhook_secret_hash": hashlib.sha256(token.encode("utf-8")).hexdigest()}
    saved = persist_input(payload)
    return {"input": saved, "nextkast_token": token, "nextkast_url": f"/api/nextkast/{input_id}"}


@app.api_route("/api/nextkast/{input_id}", methods=["GET", "POST"])
async def receive_nextkast_metadata(input_id: str, request: Request) -> dict[str, Any]:
    source = get_nextkast_input(input_id)
    if not source or not source["enabled"]:
        raise HTTPException(status_code=404, detail="NextKast input not found or disabled")
    values = {str(key): str(value) for key, value in request.query_params.items()}
    if request.method == "POST":
        raw = await _read_limited_request_body(request, 65536, "NextKast notification")
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        try:
            if content_type == "application/json":
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("JSON body must be an object")
                values.update({str(key): str(value) for key, value in body.items() if value is not None})
            elif content_type == "multipart/form-data":
                form = await request.form()
                values.update({str(key): str(value) for key, value in form.multi_items() if isinstance(value, str)})
            elif content_type in {"application/x-www-form-urlencoded", "text/plain", ""}:
                parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
                values.update({key: entries[-1] for key, entries in parsed.items() if entries})
            else:
                raise HTTPException(status_code=415, detail="Use GET parameters, JSON, or URL-encoded form data")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Invalid NextKast notification payload") from exc
    normalized = {key.strip().lower(): value.strip() for key, value in values.items()}
    supplied = request.query_params.get("token", "") or normalized.pop("token", "")
    expected = source.get("webhook_secret_hash") or ""
    actual = hashlib.sha256(supplied.encode("utf-8")).hexdigest() if supplied else ""
    if not supplied or not hmac.compare_digest(actual, expected):
        raise HTTPException(status_code=401, detail="Invalid NextKast token")

    def value(*keys: str) -> str:
        for key in keys:
            found = normalized.get(key.lower())
            if found:
                return found
        return ""

    artist = value("artist", "@a")
    title = value("title", "@t")
    song = value("song", "nowplaying", "@s")
    if not title and song:
        if " - " in song:
            artist, title = (part.strip() for part in song.split(" - ", 1))
        else:
            title = song
    if not title:
        raise HTTPException(status_code=422, detail="NextKast notification is missing title. Configure @T or @S.")
    duration = None
    duration_raw = value("duration", "length", "@d")
    if duration_raw:
        try:
            if ":" in duration_raw:
                parts = [int(part) for part in duration_raw.split(":")]
                duration = parts[-1] + parts[-2] * 60 + (parts[-3] * 3600 if len(parts) >= 3 else 0)
            else:
                duration = int(float(duration_raw))
            if duration < 0 or duration > 86400:
                duration = None
        except (TypeError, ValueError, OverflowError):
            duration = None
    received_at = datetime.now(timezone.utc)
    station_id = source.get("station_id") or source["id"]
    metadata = {
        "id": source["id"], "station_id": station_id, "name": source["name"],
        "shortcode": station_id, "input_type": "nextkast", "online": True,
        "artist": artist[:300], "title": title[:500],
        "album": value("album", "@l")[:300], "art": value("art", "artwork_url")[:2048],
        "duration": duration, "asset_type": value("type", "item_type", "@p")[:80],
        "dj": value("dj", "show", "show_name")[:200] or None,
        "listeners": None, "next_title": value("next_title", "nexttitle")[:500],
        "year": value("year", "@y")[:20], "notes": value("comments", "comment", "notes", "@c")[:1000],
        "record_id": value("cart", "cart_number", "record_id", "@f")[:300],
        "sequence": value("sequence", "@q")[:100],
        "received_at": received_at.isoformat(), "played_at": received_at.isoformat(),
    }
    changed = record_now_playing(metadata, metadata["received_at"])
    metadata["metadata_changed"] = changed
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if changed:
        await dispatch_metadata(metadata)
    return {"accepted": True, "metadata_changed": changed, "station_id": station_id}


@app.api_route("/api/radioboss/{input_id}", methods=["GET", "POST"])
async def receive_radioboss_notification(input_id: str, request: Request) -> dict[str, Any]:
    source = get_radioboss_input(input_id)
    if not source or not source["enabled"]:
        raise HTTPException(status_code=404, detail="RadioBOSS input not found or disabled")
    supplied = request.query_params.get("token", "")
    expected = source.get("webhook_secret_hash") or ""
    actual = hashlib.sha256(supplied.encode("utf-8")).hexdigest() if supplied else ""
    if not supplied or not hmac.compare_digest(actual, expected):
        raise HTTPException(status_code=401, detail="Invalid RadioBOSS token")
    values = dict(request.query_params)
    if request.method == "POST":
        raw = await _read_limited_request_body(request, 65536, "RadioBOSS notification")
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        try:
            if content_type == "application/json":
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("JSON body must be an object")
                values.update({str(key): str(value) for key, value in body.items() if value is not None})
            elif content_type in {"application/x-www-form-urlencoded", "text/plain", ""}:
                parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
                values.update({key: entries[-1] for key, entries in parsed.items() if entries})
            else:
                raise HTTPException(status_code=415, detail="Use GET parameters, JSON, or URL-encoded form data")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Invalid RadioBOSS notification payload") from exc
    def value(*keys: str) -> str:
        for key in keys:
            found = values.get(key)
            if found is not None and str(found).strip():
                return str(found).strip()
        return ""
    artist = value("artist", "%artist")
    title = value("title", "%title", "casttitle", "%casttitle")
    if not title:
        raise HTTPException(status_code=422, detail="RadioBOSS notification is missing the track title")
    duration_raw = value("seconds", "%seconds", "duration", "len", "%len")
    duration = None
    if duration_raw:
        try:
            if ":" in duration_raw:
                parts = [int(part) for part in duration_raw.split(":")]
                duration = parts[-1] + parts[-2] * 60 + (parts[-3] * 3600 if len(parts) >= 3 else 0)
            else:
                duration = int(float(duration_raw))
            if duration < 0 or duration > 86400:
                duration = None
        except (TypeError, ValueError, OverflowError):
            duration = None
    received_at = datetime.now(timezone.utc)
    station_id = source.get("station_id") or source["id"]
    metadata = {
        "id": source["id"], "station_id": station_id, "name": source["name"],
        "shortcode": station_id, "input_type": "radioboss", "online": True,
        "artist": artist[:300], "title": title[:500], "album": value("album", "%album")[:300],
        "art": value("art", "artwork_url")[:2048], "duration": duration,
        "asset_type": value("genre", "%genre")[:80], "dj": value("showname", "%showname")[:200] or None,
        "listeners": None, "next_title": value("nextsong", "%nextsong")[:500],
        "received_at": received_at.isoformat(), "played_at": received_at.isoformat(),
    }
    changed = record_now_playing(metadata, metadata["received_at"])
    metadata["metadata_changed"] = changed
    latest_stations[:] = [value for value in latest_stations if value.get("id") != source["id"]]
    latest_stations.append(metadata)
    if changed:
        await dispatch_metadata(metadata)
    return {"accepted": True, "metadata_changed": changed, "station_id": station_id}


@app.post("/api/inputs/{input_id}/rotate-mairlist-token")
async def rotate_mairlist_token(input_id: str) -> dict[str, Any]:
    source = get_mairlist_input(input_id)
    if not source:
        raise HTTPException(status_code=404, detail="mAirList input not found")
    existing = get_input(input_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Input not found")
    token = secrets.token_urlsafe(32)
    from app.database import save_input as persist_input
    payload = {**existing, "webhook_secret_hash": hashlib.sha256(token.encode("utf-8")).hexdigest()}
    saved = persist_input(payload)
    return {"input": saved, "mairlist_token": token, "mairlist_url": f"/api/mairlist/{input_id}"}


@app.api_route("/api/mairlist/{input_id}", methods=["POST"])
async def receive_mairlist_log(input_id: str, request: Request) -> dict[str, Any]:
    source = get_mairlist_input(input_id)
    if not source or not source["enabled"]:
        raise HTTPException(status_code=404, detail="mAirList input not found or disabled")
    authorization = request.headers.get("authorization", "")
    bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    raw = await _read_limited_request_body(request, 65536, "mAirList log entry")
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    values: dict[str, str] = {}
    try:
        if content_type == "application/json":
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
            values = {str(key): str(value) for key, value in body.items() if value is not None}
        elif content_type == "multipart/form-data":
            form = await request.form()
            values = {str(key): str(value) for key, value in form.multi_items() if isinstance(value, str)}
        elif content_type in {"application/x-www-form-urlencoded", "text/plain", ""}:
            parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            values = {key: entries[-1] for key, entries in parsed.items() if entries}
        else:
            raise HTTPException(status_code=415, detail="Use JSON, URL-encoded, or multipart form data")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid mAirList log payload") from exc
    normalized = {key.strip().lower(): value.strip() for key, value in values.items()}
    supplied = request.query_params.get("token", "") or bearer or normalized.pop("token", "")
    expected = source.get("webhook_secret_hash") or ""
    actual = hashlib.sha256(supplied.encode("utf-8")).hexdigest() if supplied else ""
    if not supplied or not hmac.compare_digest(actual, expected):
        raise HTTPException(status_code=401, detail="Invalid mAirList token")
    def value(*keys: str) -> str:
        for key in keys:
            found = normalized.get(key.lower())
            if found:
                return found
        return ""
    artist = value("artist", "%a")
    title = value("title", "%b", "current_title")
    if not title:
        raise HTTPException(status_code=422, detail="mAirList log entry is missing title (%b)")
    duration = None
    duration_raw = value("duration", "%l", "length", "%L")
    if duration_raw:
        try:
            duration = int(float(duration_raw))
            if duration < 0 or duration > 86400:
                duration = None
        except (TypeError, ValueError, OverflowError):
            duration = None
    listeners = None
    listeners_raw = value("listeners", "%#")
    if listeners_raw:
        try:
            listeners = max(0, min(10000000, int(listeners_raw)))
        except (TypeError, ValueError, OverflowError):
            listeners = None
    received_at = datetime.now(timezone.utc)
    station_id = source.get("station_id") or source["id"]
    metadata = {
        "id": source["id"], "station_id": station_id, "name": source["name"],
        "shortcode": station_id, "input_type": "mairlist", "online": True,
        "artist": artist[:300], "title": title[:500],
        "album": value("album", "%u{album}")[:300],
        "art": value("art", "artwork_url")[:2048],
        "duration": duration,
        "asset_type": value("item_type", "type", "%i")[:80],
        "dj": value("dj", "show", "show_name")[:200] or None,
        "listeners": listeners,
        "next_title": value("next_title", "nexttitle", "%+b")[:500],
        "received_at": received_at.isoformat(), "played_at": received_at.isoformat(),
    }
    next_artist = value("next_artist", "%+a")
    if next_artist:
        metadata["next_artist"] = next_artist[:300]
    changed = record_now_playing(metadata, metadata["received_at"])
    metadata["metadata_changed"] = changed
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if changed:
        await dispatch_metadata(metadata)
    return {"accepted": True, "metadata_changed": changed, "station_id": station_id}


@app.post("/api/inputs/{input_id}/rotate-megaseg-token")
async def rotate_megaseg_token(input_id: str) -> dict[str, Any]:
    source = get_megaseg_input(input_id)
    if not source:
        raise HTTPException(status_code=404, detail="MegaSeg input not found")
    existing = get_input(input_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Input not found")
    token = secrets.token_urlsafe(32)
    from app.database import save_input as persist_input
    payload = {**existing, "webhook_secret_hash": hashlib.sha256(token.encode("utf-8")).hexdigest()}
    saved = persist_input(payload)
    return {"input": saved, "megaseg_token": token, "megaseg_url": f"/api/megaseg/{input_id}"}


async def process_megaseg_values(source: dict[str, Any], values: dict[str, Any], supplied_token: str = "") -> dict[str, Any]:
    """Authenticate and dispatch one MegaSeg metadata object from HTTP or TCP."""
    normalized = {str(key).strip().lower(): str(value).strip() for key, value in values.items() if value is not None}
    supplied = supplied_token or normalized.pop("token", "")
    expected = source.get("webhook_secret_hash") or ""
    actual = hashlib.sha256(supplied.encode("utf-8")).hexdigest() if supplied else ""
    if not supplied or not hmac.compare_digest(actual, expected):
        raise HTTPException(status_code=401, detail="Invalid MegaSeg token")

    def value(*keys: str) -> str:
        for key in keys:
            found = normalized.get(key.lower())
            if found:
                return found
        return ""

    artist = value("artist", "%artist", "%artist%")
    title = value("title", "%title", "%title%")
    album = value("album", "%album", "%album%")
    now_playing = value("nowplaying", "now_playing", "%nowplaying", "%nowplaying%")
    if not title and now_playing:
        if " - " in now_playing:
            artist, title = (part.strip() for part in now_playing.split(" - ", 1))
        else:
            title = now_playing
    if not title:
        raise HTTPException(status_code=422, detail="MegaSeg notification is missing title (%Title%)")
    duration = None
    duration_raw = value("duration", "lengthseconds", "%lengthseconds", "%lengthseconds%", "seconds")
    if duration_raw:
        try:
            duration = int(float(duration_raw))
            if duration < 0 or duration > 86400:
                duration = None
        except (TypeError, ValueError, OverflowError):
            duration = None
    listeners = None
    listeners_raw = value("listeners", "listener_count")
    if listeners_raw:
        try:
            listeners = max(0, min(10000000, int(listeners_raw)))
        except (TypeError, ValueError, OverflowError):
            listeners = None
    received_at = datetime.now(timezone.utc)
    station_id = source.get("station_id") or source["id"]
    metadata = {
        "id": source["id"], "station_id": station_id, "name": source["name"],
        "shortcode": station_id, "input_type": "megaseg", "online": True,
        "artist": artist[:300], "title": title[:500], "album": album[:300],
        "art": value("art", "artwork_url")[:2048], "duration": duration,
        "asset_type": value("asset_type", "item_type")[:80],
        "dj": value("dj", "show", "show_name")[:200] or None,
        "listeners": listeners, "next_title": value("next_title", "nexttitle")[:500],
        "record_id": value("recordid", "%recordid", "%recordid%")[:300],
        "notes": value("notes", "%notes", "%notes%")[:1000], "genre": value("genre", "%genre", "%genre%")[:120],
        "received_at": received_at.isoformat(), "played_at": received_at.isoformat(),
    }
    changed = record_now_playing(metadata, metadata["received_at"])
    metadata["metadata_changed"] = changed
    latest_stations[:] = [item for item in latest_stations if item.get("id") != source["id"]]
    latest_stations.append(metadata)
    if changed:
        await dispatch_metadata(metadata)
    return {"accepted": True, "metadata_changed": changed, "station_id": station_id}


async def handle_megaseg_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, source: dict[str, Any]) -> None:
    """Receive one MegaSeg 6.3+ JSON-over-TCP metadata object."""
    raw = bytearray()
    try:
        while len(raw) <= 65536:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=3.0)
            except asyncio.TimeoutError:
                if raw:
                    break
                raise ValueError("No MegaSeg JSON data received before timeout.")
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > 65536:
                raise ValueError("MegaSeg TCP JSON message exceeds 64 KiB.")
        if not raw:
            raise ValueError("MegaSeg sent an empty TCP metadata message.")
        payload = json.loads(bytes(raw).decode("utf-8").strip())
        if not isinstance(payload, dict):
            raise ValueError("MegaSeg TCP payload must be a JSON object.")
        await process_megaseg_values(source, payload)
    except asyncio.CancelledError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError, HTTPException) as exc:
        logger.warning("MegaSeg TCP input %s rejected a metadata message: %s", source.get("id"), exc)
    finally:
        writer.close()
        with suppress(Exception):
            await writer.wait_closed()


async def megaseg_listener_loop() -> None:
    """Maintain one TCP JSON listener per enabled MegaSeg input."""
    while True:
        try:
            configured = _configured_tcp_listener_inputs("megaseg", "megaseg_tcp_port", 9001)
            desired = {str(item["id"]): item for item in configured}
            for input_id, server in list(megaseg_servers.items()):
                source = desired.get(input_id)
                config = json.loads(source.get("input_config") or "{}") if source else {}
                port = int(config.get("megaseg_tcp_port") or 9001) if source else None
                signature = json.dumps(source.get("input_config") or "{}", sort_keys=True) if source else ""
                if not source or megaseg_server_configs.get(input_id) != signature or (server.sockets and server.sockets[0].getsockname()[1] != port):
                    server.close()
                    await server.wait_closed()
                    megaseg_servers.pop(input_id, None)
                    megaseg_server_configs.pop(input_id, None)
            occupied = _occupied_tcp_listener_ports()
            for input_id, source in desired.items():
                if input_id in megaseg_servers:
                    continue
                config = json.loads(source.get("input_config") or "{}")
                port = int(config.get("megaseg_tcp_port") or 9001)
                if port in occupied:
                    logger.error("MegaSeg input %s cannot bind TCP port %s because it is already in use.", input_id, port)
                    continue
                try:
                    server = await asyncio.start_server(
                        lambda reader, writer, current=source: handle_megaseg_client(reader, writer, current),
                        host=os.getenv("RADIO_METADATA_BIND_HOST", "0.0.0.0"),
                        port=port,
                        limit=65536,
                    )
                    megaseg_servers[input_id] = server
                    megaseg_server_configs[input_id] = json.dumps(source.get("input_config") or "{}", sort_keys=True)
                    occupied.add(port)
                    logger.info("MegaSeg JSON TCP input %s listening on port %s.", input_id, port)
                except OSError as exc:
                    logger.error("Unable to start MegaSeg input %s on TCP port %s: %s", input_id, port, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("MegaSeg TCP listener manager failed")
        await asyncio.sleep(5)


@app.api_route("/api/megaseg/{input_id}", methods=["GET", "POST"])
async def receive_megaseg_now_playing(input_id: str, request: Request) -> dict[str, Any]:
    source = get_megaseg_input(input_id)
    if not source or not source["enabled"]:
        raise HTTPException(status_code=404, detail="MegaSeg input not found or disabled")
    values = {str(key): str(value) for key, value in request.query_params.items()}
    authorization = request.headers.get("authorization", "")
    bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    if request.method == "POST":
        raw = await _read_limited_request_body(request, 65536, "MegaSeg notification")
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        try:
            if content_type == "application/json":
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("JSON body must be an object")
                values.update({str(key): str(value) for key, value in body.items() if value is not None})
            elif content_type == "multipart/form-data":
                form = await request.form()
                values.update({str(key): str(value) for key, value in form.multi_items() if isinstance(value, str)})
            elif content_type in {"application/x-www-form-urlencoded", "text/plain", ""}:
                parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
                values.update({key: entries[-1] for key, entries in parsed.items() if entries})
            else:
                raise HTTPException(status_code=415, detail="Unsupported MegaSeg notification content type")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Invalid MegaSeg notification payload") from exc
    return await process_megaseg_values(source, values, request.query_params.get("token", "") or bearer)


@app.delete("/api/inputs/{input_id}", status_code=204)
async def remove_input(input_id: str) -> Response:
    if not delete_input(input_id):
        raise HTTPException(status_code=404, detail="Input not found")
    return Response(status_code=204)


@app.get("/api/merge")
async def merge_profiles() -> dict[str, Any]:
    profiles = list_merge_profiles()
    return {"count": len(profiles), "profiles": profiles, "fields": list(MERGE_FIELDS)}


@app.get("/api/merge/{station_id}")
async def get_station_merge_profile(station_id: str) -> dict[str, Any]:
    profile = get_merge_profile(station_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Merge profile not found")
    return {"profile": profile}


@app.put("/api/merge/{station_id}")
async def put_station_merge_profile(station_id: str, item: MergeProfile) -> dict[str, Any]:
    if station_id != item.station_id:
        raise HTTPException(status_code=400, detail="Station ID in URL and request body must match.")
    known_sources = {source["id"] for source in list_inputs()}
    priority_sources = {source_id for ids in item.priorities.values() for source_id in ids}
    referenced_sources = set(item.source_ids) | priority_sources
    unknown_sources = referenced_sources - known_sources
    if unknown_sources:
        raise HTTPException(status_code=422, detail="Unknown input source IDs: " + ", ".join(sorted(unknown_sources)))
    if item.source_ids:
        outside_group = priority_sources - set(item.source_ids)
        if outside_group:
            raise HTTPException(
                status_code=422,
                detail="Field-priority sources must be members of the configured source group: " + ", ".join(sorted(outside_group)),
            )
    saved = save_merge_profile(item.model_dump())
    return {"profile": saved}


@app.post("/api/merge/{station_id}/preview")
async def preview_station_merge(station_id: str) -> dict[str, Any]:
    profile = get_merge_profile(station_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Merge profile not found")
    source_ids = set(profile.get("source_ids") or [])
    if not source_ids:
        source_ids = {source_id for ids in profile["priorities"].values() for source_id in ids}
    sources = [
        source for source in latest_stations
        if not source_ids or source["id"] in source_ids
    ]
    return {"station_id": station_id, "merged": merge_metadata(
        sources, profile["priorities"], profile["fallback"]
    ), "source_count": len(sources), "preview_only": True}


def input_schedule_payload(item: InputSchedule, schedule_id: str | None = None) -> dict[str, Any]:
    if item.start_time == item.end_time:
        raise HTTPException(status_code=422, detail="Start and end times must be different.")
    if not any(source["id"] == item.input_id for source in list_inputs()):
        raise HTTPException(status_code=422, detail="Input source does not exist.")
    return {
        "id": schedule_id or str(uuid4()),
        "station_id": item.station_id,
        "input_id": item.input_id,
        "days": item.days,
        "included_dates": item.included_dates,
        "excluded_dates": item.excluded_dates,
        "start_time": item.start_time,
        "end_time": item.end_time,
        "timezone": item.timezone,
        "priority": item.priority,
        "enabled": item.enabled,
    }


@app.get("/api/input-schedules")
async def input_schedules(station_id: str | None = None) -> dict[str, Any]:
    values = list_input_schedules(station_id)
    return {"count": len(values), "schedules": values, "weekdays": [
        {"value": 0, "label": "Monday"}, {"value": 1, "label": "Tuesday"},
        {"value": 2, "label": "Wednesday"}, {"value": 3, "label": "Thursday"},
        {"value": 4, "label": "Friday"}, {"value": 5, "label": "Saturday"},
        {"value": 6, "label": "Sunday"},
    ]}


@app.post("/api/input-schedules", status_code=201)
async def create_input_schedule(item: InputSchedule) -> dict[str, Any]:
    payload = input_schedule_payload(item)
    return {"schedule": save_input_schedule(payload)}


@app.put("/api/input-schedules/{schedule_id}")
async def update_input_schedule(schedule_id: str, item: InputSchedule) -> dict[str, Any]:
    if not get_input_schedule(schedule_id):
        raise HTTPException(status_code=404, detail="Input schedule not found.")
    return {"schedule": save_input_schedule(input_schedule_payload(item, schedule_id))}


@app.delete("/api/input-schedules/{schedule_id}", status_code=204)
async def remove_input_schedule(schedule_id: str) -> Response:
    if not delete_input_schedule(schedule_id):
        raise HTTPException(status_code=404, detail="Input schedule not found.")
    return Response(status_code=204)


@app.get("/api/input-schedules/resolve/{station_id}")
async def resolve_station_input_schedule(station_id: str) -> dict[str, Any]:
    configured = list_input_schedules(station_id)
    current_inputs = {item["id"]: item for item in latest_stations}
    if not latest_stations:
        await poll_once()
        current_inputs = {item["id"]: item for item in latest_stations}
    result = resolve_input_schedule(configured, current_inputs)
    return {"station_id": station_id, "resolution": result, "checked_at": datetime.now(timezone.utc).isoformat()}


@app.get("/api/rules")
async def data_rules(station_id: str | None = None) -> dict[str, Any]:
    rules = list_data_rules(station_id)
    return {"count": len(rules), "rules": rules, "fields": list(RULE_FIELDS), "actions": list(RULE_ACTIONS)}


@app.post("/api/rules")
async def create_data_rule(item: DataRule) -> dict[str, Any]:
    payload = item.model_dump()
    payload["id"] = str(uuid4())
    return {"rule": save_data_rule(payload)}


@app.put("/api/rules/{rule_id}")
async def update_data_rule(rule_id: str, item: DataRule) -> dict[str, Any]:
    if not get_data_rule(rule_id):
        raise HTTPException(status_code=404, detail="Data rule not found")
    return {"rule": save_data_rule({**item.model_dump(), "id": rule_id})}


@app.delete("/api/rules/{rule_id}")
async def remove_data_rule(rule_id: str) -> Response:
    if not delete_data_rule(rule_id):
        raise HTTPException(status_code=404, detail="Data rule not found")
    return Response(status_code=204)


@app.post("/api/rules/preview")
async def preview_data_rules(item: DataRulePreview) -> dict[str, Any]:
    rules = list_data_rules(item.station_id)
    transformed, accepted, applied = apply_data_rules(item.metadata, rules, item.station_id)
    return {"metadata": transformed, "accepted": accepted, "applied_rule_ids": applied, "preview_only": True}




@app.get("/api/artwork")
async def artwork_library(
    q: str = Query(default="", max_length=200),
    station_id: str | None = Query(default=None, max_length=120),
    enabled: bool | None = None,
) -> dict[str, Any]:
    entries = list_artwork_entries()
    if q.strip():
        needle = q.casefold().strip()
        entries = [entry for entry in entries if needle in " ".join(str(entry.get(key) or "") for key in ("name", "artist_match", "album_match", "station_id")).casefold()]
    if station_id:
        entries = [entry for entry in entries if entry.get("station_id") in {station_id, "*"}]
    if enabled is not None:
        entries = [entry for entry in entries if bool(entry.get("enabled")) is enabled]
    return {"count": len(entries), "entries": entries}


def _artwork_match_key(entry: dict[str, Any]) -> tuple[str, str, str, str]:
    def normalize(value: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())
    return (
        str(entry.get("station_id") or "*"),
        str(entry.get("match_type") or "exact"),
        normalize(entry.get("artist_match")),
        normalize(entry.get("album_match")),
    )


@app.get("/api/artwork/duplicates")
async def artwork_duplicates() -> dict[str, Any]:
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for entry in list_artwork_entries():
        grouped.setdefault(_artwork_match_key(entry), []).append(entry)
    duplicates = [
        {"match": {"station_id": key[0], "match_type": key[1], "artist_match": key[2], "album_match": key[3]}, "entries": values}
        for key, values in grouped.items() if len(values) > 1
    ]
    return {"count": len(duplicates), "groups": duplicates}


@app.get("/api/artwork/export")
async def export_artwork_library() -> dict[str, Any]:
    return {"format": "radio-metadata-artwork-library", "version": 1, "entries": list_artwork_entries()}


@app.post("/api/artwork/import")
async def import_artwork_library(request: Request) -> dict[str, Any]:
    try:
        raw = await _read_limited_request_body(request, 2097152, "Artwork Library import")
        payload = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="Import must be valid JSON.") from exc
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Import must be valid JSON.") from exc
    raw_entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(raw_entries, list) or len(raw_entries) > 500:
        raise HTTPException(status_code=422, detail="Import must contain an entries array with no more than 500 items.")
    created, skipped, errors = 0, 0, []
    for index, raw in enumerate(raw_entries):
        try:
            item = ArtworkEntry.model_validate(raw)
            data = item.model_dump()
            entry_id = re.sub(r"[^a-z0-9]+", "-", item.name.lower()).strip("-") or str(uuid4())
            if get_artwork_entry(entry_id):
                skipped += 1
                continue
            data["id"] = entry_id
            save_artwork_entry(data)
            created += 1
        except Exception as exc:
            errors.append({"index": index, "error": str(exc)})
    return {"created": created, "skipped": skipped, "errors": errors, "total": len(raw_entries)}


def _uploaded_artwork_path(filename: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|png|gif|webp)", filename):
        raise HTTPException(status_code=404, detail="Artwork file not found.")
    return ARTWORK_DIR / filename


def _cleanup_unreferenced_artwork(url: str) -> None:
    path = urlsplit(str(url or "")).path
    match = re.fullmatch(r"/artwork/([0-9a-f]{32}\.(?:jpg|png|gif|webp))", path)
    if not match:
        return
    filename = match.group(1)
    if any(urlsplit(str(item.get("artwork_url") or "")).path == path for item in list_artwork_entries()):
        return
    try:
        _uploaded_artwork_path(filename).unlink(missing_ok=True)
    except OSError:
        logger.warning("Unable to remove unreferenced artwork file %s", filename)


@app.post("/api/artwork/upload")
async def upload_artwork_file(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    allowed_types = {"image/jpeg", "image/png", "image/gif", "image/webp"}
    if content_type not in allowed_types:
        raise HTTPException(status_code=415, detail="Upload a JPEG, PNG, GIF, or WebP image.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > ARTWORK_UPLOAD_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Artwork images must be 8 MB or smaller.")
        data.extend(chunk)
    raw = bytes(data)
    signatures = {
        "image/jpeg": (raw.startswith(b"\xff\xd8\xff"), "jpg"),
        "image/png": (raw.startswith(b"\x89PNG\r\n\x1a\n"), "png"),
        "image/gif": (raw.startswith((b"GIF87a", b"GIF89a")), "gif"),
        "image/webp": (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP", "webp"),
    }
    valid, extension = signatures[content_type]
    if not valid:
        raise HTTPException(status_code=422, detail="The uploaded file does not match its declared image type.")
    filename = f"{uuid4().hex}.{extension}"
    try:
        ARTWORK_DIR.mkdir(parents=True, exist_ok=True)
        target = _uploaded_artwork_path(filename)
        target.write_bytes(raw)
    except OSError as exc:
        logger.exception("Unable to store uploaded artwork")
        raise HTTPException(status_code=500, detail="Unable to store the artwork image.") from exc
    image_url = str(request.base_url).rstrip("/") + f"/artwork/{filename}"
    return {"filename": filename, "artwork_url": image_url, "content_type": content_type, "size": len(raw)}


@app.get("/artwork/{filename}")
async def serve_artwork_file(filename: str) -> Response:
    path = _uploaded_artwork_path(filename)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Artwork file not found.")
    media_type = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}[path.suffix[1:]]
    return FileResponse(path, media_type=media_type, headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
    })


@app.post("/api/artwork", status_code=201)
async def create_artwork_entry(item: ArtworkEntry) -> dict[str, Any]:
    payload = item.model_dump()
    payload["id"] = re.sub(r"[^a-z0-9]+", "-", item.name.lower()).strip("-") or str(uuid4())
    if get_artwork_entry(payload["id"]):
        payload["id"] = f"{payload['id']}-{uuid4().hex[:6]}"
    return {"entry": save_artwork_entry(payload)}


@app.put("/api/artwork/{entry_id}")
async def update_artwork_entry(entry_id: str, item: ArtworkEntry) -> dict[str, Any]:
    existing = get_artwork_entry(entry_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Artwork entry not found.")
    saved = save_artwork_entry({**item.model_dump(), "id": entry_id})
    if existing.get("artwork_url") != saved.get("artwork_url"):
        _cleanup_unreferenced_artwork(existing.get("artwork_url", ""))
    return {"entry": saved}


@app.delete("/api/artwork/{entry_id}")
async def remove_artwork_entry(entry_id: str) -> dict[str, Any]:
    existing = get_artwork_entry(entry_id)
    if not existing or not delete_artwork_entry(entry_id):
        raise HTTPException(status_code=404, detail="Artwork entry not found.")
    _cleanup_unreferenced_artwork(existing.get("artwork_url", ""))
    return {"deleted": True, "entry_id": entry_id}


@app.post("/api/artwork/preview")
async def preview_artwork_match(item: ArtworkPreview) -> dict[str, Any]:
    metadata = dict(item.metadata)
    metadata.setdefault("station_id", item.station_id)
    return preview_artwork(metadata, list_artwork_entries())

@app.get("/api/rds")
async def rds_profiles() -> dict[str, Any]:
    profiles = list_rds_profiles()
    return {"count": len(profiles), "profiles": profiles}


@app.put("/api/rds/{station_id}")
async def update_rds_profile(station_id: str, item: RDSProfile) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", station_id):
        raise HTTPException(status_code=400, detail="Station ID may contain only letters, numbers, dots, underscores, and hyphens.")
    payload = item.model_dump()
    payload["station_id"] = station_id
    saved = save_rds_profile(payload)
    return {"profile": saved}


@app.delete("/api/rds/{station_id}")
async def remove_rds_profile(station_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", station_id):
        raise HTTPException(status_code=400, detail="Invalid station ID.")
    if not delete_rds_profile(station_id):
        raise HTTPException(status_code=404, detail="RDS profile not found.")
    return {"deleted": True, "station_id": station_id}


@app.get("/api/rds/outputs")
async def rds_output_list() -> dict[str, Any]:
    items = list_rds_outputs()
    return {"count": len(items), "outputs": items}


@app.post("/api/rds/outputs", status_code=201)
async def create_rds_output(item: RDSOutput) -> dict[str, Any]:
    payload = item.model_dump()
    payload["id"] = re.sub(r"[^a-z0-9]+", "-", item.name.lower()).strip("-") or str(uuid4())
    if get_rds_output(payload["id"]):
        payload["id"] = f"{payload['id']}-{uuid4().hex[:6]}"
    return {"output": save_rds_output(payload)}


@app.put("/api/rds/outputs/{output_id}")
async def update_rds_output(output_id: str, item: RDSOutput) -> dict[str, Any]:
    if not get_rds_output(output_id):
        raise HTTPException(status_code=404, detail="RDS output not found.")
    payload = item.model_dump()
    payload["id"] = output_id
    return {"output": save_rds_output(payload)}


@app.delete("/api/rds/outputs/{output_id}")
async def remove_rds_output(output_id: str) -> dict[str, Any]:
    if not delete_rds_output(output_id):
        raise HTTPException(status_code=404, detail="RDS output not found.")
    return {"deleted": True, "output_id": output_id}


@app.post("/api/rds/outputs/{output_id}/test")
async def test_rds_output(output_id: str) -> dict[str, Any]:
    import socket
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    item = get_rds_output(output_id)
    if not item:
        raise HTTPException(status_code=404, detail="RDS output not found.")
    if item["transport"] == "tcp":
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(item["host"], item["port"]), timeout=5.0
            )
            writer.close()
            await writer.wait_closed()
            return {"success": True, "transport": "tcp", "message": "TCP connection established. No encoder command was sent."}
        except (OSError, asyncio.TimeoutError) as exc:
            return {"success": False, "transport": "tcp", "message": str(exc)[:300]}
    if item["transport"] == "udp":
        try:
            loop = asyncio.get_running_loop()
            def resolve_target():
                return socket.getaddrinfo(item["host"], item["port"], type=socket.SOCK_DGRAM)
            await asyncio.wait_for(loop.run_in_executor(None, resolve_target), timeout=5.0)
            return {"success": True, "transport": "udp", "message": "Host and port resolved. UDP has no connection handshake, so receiver availability is not verified; no datagram was sent."}
        except (OSError, asyncio.TimeoutError) as exc:
            return {"success": False, "transport": "udp", "message": str(exc)[:300]}
    try:
        import serial
        def open_serial():
            connection = serial.Serial(item["serial_port"], item["baud_rate"], timeout=1, write_timeout=1)
            connection.close()
        await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, open_serial), timeout=5.0)
        return {"success": True, "transport": "serial", "message": "Serial port opened successfully. No encoder command or data was sent."}
    except ImportError:
        return {"success": False, "transport": "serial", "message": "USB/Serial support is unavailable because pyserial is not installed."}
    except Exception as exc:
        return {"success": False, "transport": "serial", "message": str(exc)[:300]}


@app.post("/api/rds/{station_id}/rtplus/preview")
async def preview_rds_rtplus(station_id: str, item: RTPlusPreviewRequest) -> dict[str, Any]:
    profile = get_rds_profile(station_id)
    if not profile:
        raise HTTPException(status_code=404, detail="RDS profile not found")
    try:
        preview = build_rtplus_preview(item.metadata)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "station_id": station_id,
        "enabled": bool(profile.get("rt_plus_enabled")),
        "preview": preview,
    }


@app.get("/api/rds/{station_id}/preview")
async def preview_rds_profile(station_id: str) -> dict[str, Any]:
    profile = get_rds_profile(station_id)
    if not profile:
        raise HTTPException(status_code=404, detail="RDS profile not found")
    return {"station_id": station_id, "preview": {
        "region": profile["region"], "pi": profile["pi_code"],
        "ps": profile["ps_name"], "pty": profile["pty_code"],
        "radio_text": profile["radio_text"], "rt_plus_enabled": profile["rt_plus_enabled"],
        "tp": profile["tp"], "ta": profile["ta"], "ms": profile["ms"],
        "af_frequencies": profile["af_frequencies"],
        "transmission": "Preview only — no encoder is connected."
    }}


def scheduled_message_payload(item: ScheduledMessage, message_id: str | None = None) -> dict[str, Any]:
    return {
        "id": message_id or str(uuid4()),
        "name": item.name.strip(),
        "station_id": item.station_id,
        "artist": item.artist.strip(),
        "title": item.title.strip(),
        "album": item.album.strip(),
        "artwork_url": item.artwork_url.strip(),
        "starts_at": item.starts_at.isoformat(),
        "ends_at": item.ends_at.isoformat(),
        "recurrence_days": item.recurrence_days,
        "recurrence_timezone": item.recurrence_timezone,
        "enabled": item.enabled,
    }


@app.get("/api/messages")
async def messages() -> dict[str, Any]:
    values = list_scheduled_messages()
    return {"count": len(values), "messages": values}


@app.post("/api/messages", status_code=201)
async def create_message(item: ScheduledMessage) -> dict[str, Any]:
    if item.ends_at <= item.starts_at:
        raise HTTPException(status_code=422, detail="End time must be later than start time.")
    return {"message": save_scheduled_message(scheduled_message_payload(item))}


@app.put("/api/messages/{message_id}")
async def update_message(message_id: str, item: ScheduledMessage) -> dict[str, Any]:
    if not get_scheduled_message(message_id):
        raise HTTPException(status_code=404, detail="Scheduled message not found")
    if item.ends_at <= item.starts_at:
        raise HTTPException(status_code=422, detail="End time must be later than start time.")
    return {"message": save_scheduled_message(scheduled_message_payload(item, message_id))}


@app.delete("/api/messages/{message_id}", status_code=204)
async def remove_message(message_id: str) -> Response:
    if not delete_scheduled_message(message_id):
        raise HTTPException(status_code=404, detail="Scheduled message not found")
    return Response(status_code=204)


def live_override_payload(item: LiveOverride, override_id: str | None = None) -> dict[str, Any]:
    return {
        "id": override_id or str(uuid4()),
        "name": item.name.strip(),
        "station_id": item.station_id,
        "artist": item.artist.strip(),
        "title": item.title.strip(),
        "album": item.album.strip(),
        "artwork_url": item.artwork_url.strip(),
        "expires_at": item.expires_at.isoformat() if item.expires_at else None,
        "enabled": item.enabled,
    }


@app.get("/api/live-overrides")
async def live_overrides() -> dict[str, Any]:
    values = list_live_overrides()
    return {"count": len(values), "overrides": values}


@app.post("/api/live-overrides", status_code=201)
async def create_live_override(item: LiveOverride) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    if item.expires_at and item.expires_at <= now:
        raise HTTPException(status_code=422, detail="Expiry time must be in the future.")
    saved = save_live_override(live_override_payload(item))
    await dispatch_current_live_override(item.station_id)
    return {"override": saved}


@app.put("/api/live-overrides/{override_id}")
async def update_live_override(override_id: str, item: LiveOverride) -> dict[str, Any]:
    if not get_live_override(override_id):
        raise HTTPException(status_code=404, detail="Live override not found")
    if item.expires_at and item.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="Expiry time must be in the future.")
    saved = save_live_override(live_override_payload(item, override_id))
    return {"override": saved}


@app.delete("/api/live-overrides/{override_id}", status_code=204)
async def remove_live_override(override_id: str) -> Response:
    existing = get_live_override(override_id)
    if not existing or not delete_live_override(override_id):
        raise HTTPException(status_code=404, detail="Live override not found")
    await dispatch_current_live_override(existing["station_id"])
    return Response(status_code=204)


@app.get("/api/outputs")
async def outputs() -> dict[str, Any]:
    items = list_outputs()
    for item in items:
        if item.get("output_type") == "pathfinder_core":
            # list_outputs() redacts secrets and exposes only the configured flag.
            item["pathfinder_password_configured"] = bool(item.get("password_configured"))
            item.pop("server_password", None)
    return {"count": len(items), "outputs": items}


@app.post("/api/outputs", status_code=201)
async def create_output(item: OutputCreate) -> dict[str, Any]:
    if item.transport in {"icecast", "shoutcast"} and not item.server_password:
        raise HTTPException(status_code=422, detail="A streaming-server password is required.")
    if item.transport == "ftp" and not item.ftp_password:
        raise HTTPException(status_code=422, detail="An FTP password is required.")
    if item.output_type == "telegram_chat_message" and not item.telegram_bot_token.strip():
        raise HTTPException(status_code=422, detail="A Telegram Bot API token is required.")
    if item.output_type == "groupme_chat_message" and not item.groupme_bot_id.strip():
        raise HTTPException(status_code=422, detail="A GroupMe bot ID is required.")
    if item.output_type == "mastodon_post":
        if not item.mastodon_instance_url.strip():
            raise HTTPException(status_code=422, detail="A Mastodon HTTPS instance URL is required.")
        if not item.mastodon_access_token.strip():
            raise HTTPException(status_code=422, detail="A Mastodon access token is required.")
    if item.output_type == "bluesky_post":
        if not item.bluesky_handle.strip():
            raise HTTPException(status_code=422, detail="A Bluesky account handle is required.")
        if not item.bluesky_app_password.strip():
            raise HTTPException(status_code=422, detail="A Bluesky app password is required.")
    if item.output_type == "radiode" and (not item.radiode_broadcast.strip() or not item.radiode_api_key.strip()):
        raise HTTPException(status_code=422, detail="Radio.de requires the broadcast subdomain and API key issued by Radio.de.")
    if item.output_type == "radioreg_net" and (not item.radioreg_stream_id.strip() or not item.radioreg_org_token.strip()):
        raise HTTPException(status_code=422, detail="RadioReg.net requires the stream ID and organization API token.")
    if item.output_type == "getmeradio" and (not item.getmeradio_station_id.strip() or not item.getmeradio_token.strip()):
        raise HTTPException(status_code=422, detail="GetMeRadio requires the station ID and API token.")
    if item.output_type == "google_analytics_4" and not item.ga4_api_secret.strip():
        raise HTTPException(status_code=422, detail="A GA4 Measurement Protocol API secret is required.")
    if item.output_type == "google_analytics_4" and not item.ga4_api_secret.strip():
        raise HTTPException(status_code=422, detail="A GA4 Measurement Protocol API secret is required.")
    if item.output_type == "send_email" and item.smtp_username.strip() and not item.smtp_password:
        raise HTTPException(status_code=422, detail="An SMTP password is required when SMTP authentication is enabled.")
    if item.output_type == "send_email" and not item.smtp_username.strip() and item.smtp_password:
        raise HTTPException(status_code=422, detail="Enter an SMTP username when providing an SMTP password.")
    if item.transport == "nprcadence" and (not item.cadence_client_id.strip() or not item.cadence_client_secret):
        raise HTTPException(status_code=422, detail="NPR Cadence Client ID and Client Secret are required.")
    if item.output_type == "wordpress_plugin" and not item.wordpress_station_key:
        raise HTTPException(status_code=422, detail="A WordPress station key is required.")
    if item.output_type == "tunein_radio" and not item.tunein_partner_key:
        raise HTTPException(status_code=422, detail="A TuneIn Partner Key is required.")
    if item.output_type == "iono_fm" and not item.iono_password:
        raise HTTPException(status_code=422, detail="An Iono.fm stream password is required.")
    if item.output_type == "aiir_cms" and not item.aiir_password:
        raise HTTPException(status_code=422, detail="An Aiir CMS station password is required.")
    if item.output_type == "radioplayer" and not item.radioplayer_password:
        raise HTTPException(status_code=422, detail="A Radioplayer ingest password is required.")
    if item.output_type == "spinitron" and not item.spinitron_api_key:
        raise HTTPException(status_code=422, detail="A Spinitron station API key is required.")
    if item.output_type == "pathfinder_core" and not item.server_password:
        raise HTTPException(status_code=422, detail="A Pathfinder SapV2 password is required.")
    payload = output_payload(item)
    if any(existing["id"] == payload["id"] for existing in list_outputs()):
        payload["id"] = f"{payload['id']}-{uuid4().hex[:6]}"
    saved = save_output(payload)
    saved.pop("server_password", None)
    saved["pathfinder_password_configured"] = bool(payload.get("server_password"))
    saved.pop("cadence_client_secret", None)
    saved.pop("ga4_api_secret", None)
    saved["ga4_api_secret_configured"] = bool(payload.get("ga4_api_secret"))
    saved.pop("matomo_token_auth", None)
    saved["matomo_token_auth_configured"] = bool(payload.get("matomo_token_auth"))
    saved.pop("smtp_password", None)
    saved["smtp_password_configured"] = bool(payload.get("smtp_password"))
    saved.pop("telegram_bot_token", None)
    saved["telegram_bot_token_configured"] = bool(payload.get("telegram_bot_token"))
    saved.pop("groupme_bot_id", None)
    saved["groupme_bot_id_configured"] = bool(payload.get("groupme_bot_id"))
    saved.pop("mastodon_access_token", None)
    saved["mastodon_access_token_configured"] = bool(payload.get("mastodon_access_token"))
    saved.pop("bluesky_app_password", None)
    saved["bluesky_app_password_configured"] = bool(payload.get("bluesky_app_password"))
    saved.pop("radiode_api_key", None)
    saved["radiode_api_key_configured"] = bool(payload.get("radiode_api_key"))
    saved.pop("radioreg_org_token", None)
    saved["radioreg_org_token_configured"] = bool(payload.get("radioreg_org_token"))
    saved.pop("getmeradio_token", None)
    saved["getmeradio_token_configured"] = bool(payload.get("getmeradio_token"))
    saved.pop("radiode_api_key", None)
    saved["radiode_api_key_configured"] = bool(payload.get("radiode_api_key"))
    saved.pop("radioreg_org_token", None)
    saved["radioreg_org_token_configured"] = bool(payload.get("radioreg_org_token"))
    saved.pop("getmeradio_token", None)
    saved["getmeradio_token_configured"] = bool(payload.get("getmeradio_token"))
    saved.pop("ftp_password", None)
    saved["ftp_password_configured"] = bool(payload.get("ftp_password"))
    saved.pop("wordpress_station_key", None)
    saved["wordpress_key_configured"] = bool(payload.get("wordpress_station_key"))
    saved.pop("tunein_partner_key", None)
    saved["tunein_partner_key_configured"] = bool(payload.get("tunein_partner_key"))
    saved.pop("iono_password", None)
    saved["iono_password_configured"] = bool(payload.get("iono_password"))
    saved.pop("aiir_password", None)
    saved["aiir_password_configured"] = bool(payload.get("aiir_password"))
    saved.pop("radioplayer_password", None)
    saved["radioplayer_password_configured"] = bool(payload.get("radioplayer_password"))
    saved.pop("spinitron_api_key", None)
    saved["spinitron_api_key_configured"] = bool(payload.get("spinitron_api_key"))
    saved["password_configured"] = bool(payload.get("server_password"))
    saved["cadence_secret_configured"] = bool(payload.get("cadence_client_secret"))
    return {"output": saved}


@app.put("/api/outputs/{output_id}")
async def update_output(output_id: str, item: OutputCreate) -> dict[str, Any]:
    if not get_output(output_id):
        raise HTTPException(status_code=404, detail="Output not found")
    payload = output_payload(item, output_id)
    existing = get_output(output_id) or {}
    if item.transport in {"icecast", "shoutcast"} and not payload.get("server_password"):
        payload["server_password"] = existing.get("server_password", "")
    if item.transport in {"icecast", "shoutcast"} and not payload.get("server_password"):
        raise HTTPException(status_code=422, detail="A streaming-server password is required.")
    if item.transport == "ftp":
        payload["ftp_password"] = payload.get("ftp_password") or existing.get("ftp_password", "")
        if not payload["ftp_password"]:
            raise HTTPException(status_code=422, detail="An FTP password is required.")
    if item.output_type == "radioreg_net":
        payload["radioreg_org_token"] = payload.get("radioreg_org_token") or existing.get("radioreg_org_token", "")
        if not item.radioreg_stream_id.strip() or not payload["radioreg_org_token"]:
            raise HTTPException(status_code=422, detail="RadioReg.net requires the stream ID and organization API token.")
    if item.output_type == "groupme_chat_message":
        payload["groupme_bot_id"] = payload.get("groupme_bot_id") or existing.get("groupme_bot_id", "")
        if not payload["groupme_bot_id"]:
            raise HTTPException(status_code=422, detail="A GroupMe bot ID is required.")
    if item.output_type == "mastodon_post" and not item.mastodon_instance_url.strip():
        raise HTTPException(status_code=422, detail="A Mastodon HTTPS instance URL is required.")
    if item.output_type == "bluesky_post" and not item.bluesky_handle.strip():
        raise HTTPException(status_code=422, detail="A Bluesky account handle is required.")
    if item.output_type == "mastodon_post":
        payload["mastodon_access_token"] = payload.get("mastodon_access_token") or existing.get("mastodon_access_token", "")
        if not payload["mastodon_access_token"]:
            raise HTTPException(status_code=422, detail="A Mastodon access token is required.")
    if item.output_type == "bluesky_post":
        payload["bluesky_app_password"] = payload.get("bluesky_app_password") or existing.get("bluesky_app_password", "")
        if not payload["bluesky_app_password"]:
            raise HTTPException(status_code=422, detail="A Bluesky app password is required.")
    if item.output_type == "radiode":
        payload["radiode_api_key"] = payload.get("radiode_api_key") or existing.get("radiode_api_key", "")
        if not item.radiode_broadcast.strip() or not payload["radiode_api_key"]:
            raise HTTPException(status_code=422, detail="Radio.de requires the broadcast subdomain and API key.")
    if item.output_type == "radioreg_net":
        payload["radioreg_org_token"] = payload.get("radioreg_org_token") or existing.get("radioreg_org_token", "")
        if not item.radioreg_stream_id.strip() or not payload["radioreg_org_token"]:
            raise HTTPException(status_code=422, detail="RadioReg.net requires the stream ID and organization API token.")
    if item.output_type == "getmeradio":
        payload["getmeradio_token"] = payload.get("getmeradio_token") or existing.get("getmeradio_token", "")
        if not item.getmeradio_station_id.strip() or not payload["getmeradio_token"]:
            raise HTTPException(status_code=422, detail="GetMeRadio requires the station ID and API token.")
    if item.output_type == "google_analytics_4":
        payload["ga4_api_secret"] = payload.get("ga4_api_secret") or existing.get("ga4_api_secret", "")
        if not payload["ga4_api_secret"]:
            raise HTTPException(status_code=422, detail="A GA4 Measurement Protocol API secret is required.")
    if item.output_type == "matomo_analytics":
        payload["matomo_token_auth"] = payload.get("matomo_token_auth") or existing.get("matomo_token_auth", "")
    if item.output_type == "telegram_chat_message":
        payload["telegram_bot_token"] = payload.get("telegram_bot_token") or existing.get("telegram_bot_token", "")
        if not payload["telegram_bot_token"]:
            raise HTTPException(status_code=422, detail="A Telegram Bot API token is required.")
    if item.output_type == "send_email":
        payload["smtp_password"] = payload.get("smtp_password") or existing.get("smtp_password", "")
        if payload.get("smtp_username") and not payload["smtp_password"]:
            raise HTTPException(status_code=422, detail="An SMTP password is required when SMTP authentication is enabled.")
    if item.transport == "nprcadence":
        payload["cadence_client_id"] = payload.get("cadence_client_id") or existing.get("cadence_client_id", "")
        payload["cadence_client_secret"] = payload.get("cadence_client_secret") or existing.get("cadence_client_secret", "")
        if not payload["cadence_client_id"] or not payload["cadence_client_secret"]:
            raise HTTPException(status_code=422, detail="NPR Cadence Client ID and Client Secret are required.")
    if item.output_type == "wordpress_plugin":
        payload["wordpress_station_key"] = payload.get("wordpress_station_key") or existing.get("wordpress_station_key", "")
        if not payload["wordpress_station_key"]:
            raise HTTPException(status_code=422, detail="A WordPress station key is required.")
    if item.output_type == "tunein_radio":
        payload["tunein_partner_key"] = payload.get("tunein_partner_key") or existing.get("tunein_partner_key", "")
        if not payload["tunein_partner_key"]:
            raise HTTPException(status_code=422, detail="A TuneIn Partner Key is required.")
    if item.output_type == "iono_fm":
        payload["iono_password"] = payload.get("iono_password") or existing.get("iono_password", "")
        if not payload["iono_password"]:
            raise HTTPException(status_code=422, detail="An Iono.fm stream password is required.")
    if item.output_type == "aiir_cms":
        payload["aiir_password"] = payload.get("aiir_password") or existing.get("aiir_password", "")
        if not payload["aiir_password"]:
            raise HTTPException(status_code=422, detail="An Aiir CMS station password is required.")
    if item.output_type == "radioplayer":
        payload["radioplayer_password"] = payload.get("radioplayer_password") or existing.get("radioplayer_password", "")
        if not payload["radioplayer_password"]:
            raise HTTPException(status_code=422, detail="A Radioplayer ingest password is required.")
    if item.output_type == "spinitron":
        payload["spinitron_api_key"] = payload.get("spinitron_api_key") or existing.get("spinitron_api_key", "")
        if not payload["spinitron_api_key"]:
            raise HTTPException(status_code=422, detail="A Spinitron station API key is required.")
    if item.output_type == "pathfinder_core":
        payload["server_password"] = payload.get("server_password") or existing.get("server_password", "")
        if not payload["server_password"]:
            raise HTTPException(status_code=422, detail="A Pathfinder SapV2 password is required.")
    saved = save_output(payload)
    saved.pop("server_password", None)
    saved["pathfinder_password_configured"] = bool(payload.get("server_password"))
    saved.pop("ftp_password", None)
    saved["ftp_password_configured"] = bool(payload.get("ftp_password"))
    saved.pop("cadence_client_secret", None)
    saved.pop("ga4_api_secret", None)
    saved["ga4_api_secret_configured"] = bool(payload.get("ga4_api_secret"))
    saved.pop("matomo_token_auth", None)
    saved["matomo_token_auth_configured"] = bool(payload.get("matomo_token_auth"))
    saved.pop("smtp_password", None)
    saved["smtp_password_configured"] = bool(payload.get("smtp_password"))
    saved.pop("telegram_bot_token", None)
    saved["telegram_bot_token_configured"] = bool(payload.get("telegram_bot_token"))
    saved.pop("groupme_bot_id", None)
    saved["groupme_bot_id_configured"] = bool(payload.get("groupme_bot_id"))
    saved.pop("mastodon_access_token", None)
    saved["mastodon_access_token_configured"] = bool(payload.get("mastodon_access_token"))
    saved.pop("bluesky_app_password", None)
    saved["bluesky_app_password_configured"] = bool(payload.get("bluesky_app_password"))
    saved.pop("wordpress_station_key", None)
    saved.pop("tunein_partner_key", None)
    saved["tunein_partner_key_configured"] = bool(payload.get("tunein_partner_key"))
    saved.pop("iono_password", None)
    saved["iono_password_configured"] = bool(payload.get("iono_password"))
    saved.pop("aiir_password", None)
    saved["aiir_password_configured"] = bool(payload.get("aiir_password"))
    saved.pop("radioplayer_password", None)
    saved["radioplayer_password_configured"] = bool(payload.get("radioplayer_password"))
    saved.pop("spinitron_api_key", None)
    saved["spinitron_api_key_configured"] = bool(payload.get("spinitron_api_key"))
    saved["password_configured"] = bool(payload.get("server_password"))
    saved["cadence_secret_configured"] = bool(payload.get("cadence_client_secret"))
    saved["wordpress_key_configured"] = bool(payload.get("wordpress_station_key"))
    return {"output": saved}


@app.delete("/api/outputs/{output_id}", status_code=204)
async def remove_output(output_id: str) -> Response:
    if not delete_output(output_id):
        raise HTTPException(status_code=404, detail="Output not found")
    return Response(status_code=204)


@app.post("/api/outputs/{output_id}/check")
async def check_output_connection(output_id: str) -> dict[str, Any]:
    destination = get_output(output_id)
    if not destination:
        raise HTTPException(status_code=404, detail="Output not found")
    transport = destination.get("transport")
    if transport == "nprcadence":
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
            result = await check_npr_cadence(destination, client)
        return {"output_id": output_id, **result}
    if transport == "ftp":
        result = await check_ftp_destination(destination)
        return {"output_id": output_id, **result}
    if transport == "file":
        result = await check_file_destination(destination)
        return {"output_id": output_id, **result}
    if transport not in {"icecast", "shoutcast"}:
        raise HTTPException(status_code=400, detail="Connection checks are available for local files, FTP/FTPS, Icecast, SHOUTcast, and NPR Cadence outputs.")
    result = await check_streaming_server(destination)
    return {"output_id": output_id, **result}


@app.post("/api/outputs/{output_id}/test")
async def test_output(output_id: str) -> dict[str, Any]:
    destination = get_output(output_id)
    if not destination:
        raise HTTPException(status_code=404, detail="Output not found")
    if destination.get("transport") in {"file", "ftp"}:
        checker = check_file_destination if destination.get("transport") == "file" else check_ftp_destination
        result = await checker(destination)
        sample = {"artist": "", "title": "Destination check"}
        record_output_log(destination, sample, result, datetime.now(timezone.utc).isoformat())
        return {"output_id": output_id, **result}
    sample = next((item for item in latest_stations if item.get("online")), None) or {
        "name": "Radio Metadata", "artist": "Test Artist", "title": "Radio Metadata Test",
        "album": "Test", "art": "", "duration": 180,
        "received_at": datetime.now(timezone.utc).isoformat(),
    }
    if destination.get("output_type") == "wordpress_plugin":
        sample = dict(sample)
        if not sample.get("duration"):
            sample["duration"] = 180
        if not (sample.get("played_at") or sample.get("start_time") or sample.get("received_at")):
            sample["received_at"] = datetime.now(timezone.utc).isoformat()
    result = await deliver_output(destination, sample)
    record_output_log(destination, sample, result, datetime.now(timezone.utc).isoformat())
    return {"output_id": output_id, **result}


@app.get("/api/logs")
async def output_logs(
    limit: int = Query(default=100, ge=1, le=500),
    output_id: str | None = Query(default=None, max_length=120),
) -> dict[str, Any]:
    entries = get_output_logs(limit=limit, output_id=output_id)
    return {"count": len(entries), "logs": entries}


@app.get("/api/stations")
async def get_stations(refresh: bool = False) -> dict[str, Any]:
    values = await poll_once() if refresh or not latest_stations else latest_stations
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "station_count": len(values),
        "stations": values,
    }


@app.get("/api/history")
async def history(
    limit: int = Query(default=50, ge=1, le=100),
    station_id: str | None = Query(default=None, max_length=120),
    q: str = Query(default="", max_length=120),
    offset: int = Query(default=0, ge=0, le=1000000),
) -> dict[str, Any]:
    entries, total = search_song_history(query=q, station_id=station_id, limit=limit, offset=offset)
    return {"count": len(entries), "total": total, "limit": limit, "offset": offset, "query": q, "history": entries}


@app.get("/api/public/history/{station_id}")
async def public_song_history(
    station_id: str,
    q: str = Query(default="", max_length=120),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000000),
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", station_id):
        raise HTTPException(status_code=400, detail="Invalid station ID.")
    entries, total = search_song_history(query=q, station_id=station_id, limit=limit, offset=offset)
    return {"station_id": station_id, "count": len(entries), "total": total, "limit": limit, "offset": offset, "query": q, "history": entries}


@app.delete("/api/history")
async def clear_history() -> dict[str, int]:
    deleted = clear_song_history()
    return {"deleted": deleted}


@app.get("/")
async def dashboard_root() -> RedirectResponse:
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/dashboard")
async def dashboard() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


DASHBOARD_SECTION_PATHS = {
    "Input_Systems", "Output_Systems", "Merge_Data", "Message_Scheduler",
    "Input_Scheduling", "Data_Rules", "Artwork_Library", "Song_History",
    "Live_Overrides", "RadioText", "RDS", "RDS_Outputs", "System_Logs", "Settings",
}
DASHBOARD_SECTION_REDIRECTS = {
    "InputSystems": "Input_Systems", "OutputSystems": "Output_Systems",
    "MergeData": "Merge_Data", "MessageScheduler": "Message_Scheduler",
    "InputScheduling": "Input_Scheduling", "DataRules": "Data_Rules",
    "ArtworkLibrary": "Artwork_Library", "SongHistory": "Song_History",
    "LiveOverrides": "Live_Overrides", "RDSOutputs": "RDS_Outputs",
    "SystemLogs": "System_Logs",
}


@app.get("/{section_path:path}")
async def dashboard_section(section_path: str) -> Response:
    if section_path in DASHBOARD_SECTION_REDIRECTS:
        return RedirectResponse(f"/{DASHBOARD_SECTION_REDIRECTS[section_path]}", status_code=308)
    if section_path not in DASHBOARD_SECTION_PATHS:
        raise HTTPException(status_code=404, detail="Page not found.")
    return FileResponse(ROOT / "static" / "index.html")
