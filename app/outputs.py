from __future__ import annotations

import asyncio
import ftplib
import smtplib
from email.message import EmailMessage
import html
import json
import re
import socket
import ssl
import xml.etree.ElementTree as ET
from typing import Any
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import quote, quote_plus, urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx

from app.database import get_song_history
from app.output_adapters import FunctionOutputAdapter, OutputAdapterRegistry
from app.output_registry import OUTPUT_PROFILES

PLACEHOLDER = re.compile(r"\{(artist|title|album|artwork_url|station|duration|played_at)\}")
DEFAULT_TEMPLATE = '{"artist":"{artist}","title":"{title}","album":"{album}","artwork_url":"{artwork_url}","station":"{station}","duration":{duration},"played_at":"{played_at}"}'


def render_template(template: str, metadata: dict[str, Any], *, url: bool = False, json_mode: bool = False, form_mode: bool = False) -> str:
    values = {
        "artist": str(metadata.get("artist") or ""),
        "title": str(metadata.get("title") or ""),
        "album": str(metadata.get("album") or ""),
        "artwork_url": str(metadata.get("artwork_url") or metadata.get("art") or ""),
        "station": str(metadata.get("station") or metadata.get("name") or ""),
        "duration": metadata.get("duration") if metadata.get("duration") is not None else "null",
        "played_at": str(metadata.get("played_at") or metadata.get("received_at") or ""),
    }
    def replace(match: re.Match[str]) -> str:
        value = str(values[match.group(1)])
        if url:
            return quote(value, safe="")
        if form_mode:
            return quote_plus(value, safe="")
        if json_mode and match.group(1) != "duration":
            return json.dumps(value)[1:-1]
        return value
    return PLACEHOLDER.sub(replace, template)


async def check_streaming_server(destination: dict[str, Any]) -> dict[str, Any]:
    """Check the public HTTP listener without authenticating or changing metadata."""
    transport = str(destination.get("transport") or "").lower()
    if transport not in {"icecast", "shoutcast"}:
        return {"success": False, "reachable": False, "status_code": None,
                "message": "Connection checks are available only for Icecast and SHOUTcast outputs."}
    base_url = str(destination.get("url") or "").rstrip("/")
    if not base_url:
        return {"success": False, "reachable": False, "status_code": None,
                "message": "Streaming-server URL is not configured."}
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0), follow_redirects=False
        ) as client:
            response = await client.get(base_url, headers={"Accept": "text/html,application/xml"})
        status = response.status_code
        if status < 500:
            if status in {401, 403}:
                message = (
                    f"Server is reachable (HTTP {status}) and requires authorization. "
                    "This safe check does not verify credentials or send metadata."
                )
            else:
                message = (
                    f"Server responded with HTTP {status}. Network reachability is confirmed; "
                    "admin credentials, mount permissions, and metadata updates are not tested."
                )
            return {"success": True, "reachable": True, "status_code": status, "message": message}
        return {
            "success": False, "reachable": True, "status_code": status,
            "message": f"Server is reachable but returned HTTP {status}; check the streaming service or reverse proxy.",
        }
    except httpx.HTTPError:
        return {
            "success": False, "reachable": False, "status_code": None,
            "message": "Could not reach the streaming server. Check the URL, DNS, firewall, port, and TLS certificate.",
        }


async def check_npr_cadence(destination: dict[str, Any], client: httpx.AsyncClient) -> dict[str, Any]:
    """Verify Cadence credentials without inserting or changing playlist entries."""
    base_url = str(destination.get("cadence_base_url") or "https://cadence.nprstations.org").rstrip("/")
    client_id = str(destination.get("cadence_client_id") or "").strip()
    client_secret = str(destination.get("cadence_client_secret") or "")
    channel_id = str(destination.get("cadence_channel_id") or "").strip()
    if not all((client_id, client_secret, channel_id)):
        return {"success": False, "reachable": False, "status_code": None, "message": "NPR Cadence Channel ID and API credentials are required."}
    try:
        response = await client.post(
            base_url + "/api/cadence/auth/token",
            json={"clientId": client_id, "clientSecret": client_secret},
            headers={"Accept": "application/json"},
        )
        if not response.is_success:
            return {"success": False, "reachable": True, "status_code": response.status_code, "message": f"NPR Cadence authentication returned HTTP {response.status_code}."}
        data = response.json()
        if not isinstance(data, dict) or not data.get("access_token"):
            return {"success": False, "reachable": True, "status_code": response.status_code, "message": "NPR Cadence responded but did not provide an access token."}
        return {"success": True, "reachable": True, "status_code": response.status_code, "message": "NPR Cadence authentication succeeded. No playlist entry was created."}
    except (httpx.HTTPError, ValueError) as exc:
        return {"success": False, "reachable": False, "status_code": None, "message": f"NPR Cadence connection check failed: {str(exc)[:200]}"}


async def deliver_npr_cadence(
    destination: dict[str, Any],
    metadata: dict[str, Any],
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    """Append one play to the matching on-air NPR Cadence episode."""
    base_url = str(destination.get("cadence_base_url") or "https://cadence.nprstations.org").rstrip("/")
    channel_id = str(destination.get("cadence_channel_id") or "").strip()
    client_id = str(destination.get("cadence_client_id") or "").strip()
    client_secret = str(destination.get("cadence_client_secret") or "")
    timezone_name = str(destination.get("cadence_timezone") or "America/Chicago").strip()
    title = str(metadata.get("title") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    if not all((channel_id, client_id, client_secret, title, artist)):
        return {"success": False, "status_code": None, "message": "NPR Cadence requires Channel ID, API credentials, artist, and title."}
    try:
        zone = ZoneInfo(timezone_name)
        played_value = metadata.get("played_at") or metadata.get("received_at")
        played_at = datetime.fromisoformat(str(played_value).replace("Z", "+00:00"))
        if played_at.tzinfo is None:
            played_at = played_at.replace(tzinfo=timezone.utc)
        local_start = played_at.astimezone(zone)
        duration_seconds = float(metadata.get("duration") or 0)
        if not 0 < duration_seconds <= 86400:
            return {"success": False, "status_code": None, "message": "NPR Cadence requires a valid track duration in seconds; no metadata was sent."}
    except (ValueError, TypeError, KeyError) as exc:
        return {"success": False, "status_code": None, "message": f"Invalid NPR Cadence time, duration, or timezone: {str(exc)[:180]}"}

    async def request(method: str, path: str, *, token: str | None = None, body: dict[str, Any] | None = None) -> httpx.Response:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = await client.request(method, base_url + path, headers=headers, json=body)
        if not response.is_success:
            raise _CadenceRequestError(response.status_code, path)
        return response

    try:
        token_response = await request(
            "POST", "/api/cadence/auth/token",
            body={"clientId": client_id, "clientSecret": client_secret},
        )
        token_data = token_response.json()
        token = str(token_data.get("access_token") or "") if isinstance(token_data, dict) else ""
        if not token:
            return {"success": False, "status_code": token_response.status_code, "message": "NPR Cadence authentication response did not contain an access token."}

        date_key = local_start.date().isoformat()
        episode_response = await request(
            "POST", "/api/cadence/episode", token=token,
            body={"channelId": channel_id, "startDate": date_key, "endDate": date_key, "size": 100, "sort": "start:asc"},
        )
        episode_data = episode_response.json()
        rows = episode_data.get("episodes", []) if isinstance(episode_data, dict) else []
        selected = None
        for row in rows if isinstance(rows, list) else []:
            episode = row.get("episode") if isinstance(row, dict) else None
            if not isinstance(episode, dict):
                continue
            start_value = episode.get("start")
            end_value = episode.get("end")
            if not isinstance(start_value, dict) or not isinstance(end_value, dict):
                continue
            start_utc = start_value.get("utc")
            end_utc = end_value.get("utc")
            if not episode.get("episodeId") or not start_utc or not end_utc:
                continue
            start_dt = datetime.fromisoformat(str(start_utc).replace("Z", "+00:00"))
            end_dt = datetime.fromisoformat(str(end_utc).replace("Z", "+00:00"))
            if start_dt <= played_at.astimezone(timezone.utc) < end_dt:
                selected = str(episode["episodeId"])
                break
        if not selected:
            return {"success": False, "status_code": episode_response.status_code, "message": "NPR Cadence returned no on-air episode covering the track start time."}

        song: dict[str, Any] = {
            "title": title,
            "artist": [artist],
            "start": local_start.isoformat(timespec="seconds"),
            "duration": round(duration_seconds * 1000),
        }
        album = str(metadata.get("album") or "").strip()
        label = str(metadata.get("label") or "").strip()
        artwork = str(metadata.get("artwork_url") or metadata.get("art") or "").strip()
        if album:
            song["album"] = album
        if label:
            song["label"] = label
        if artwork:
            song["artworkUrl"] = artwork
        sent = await request("PUT", f"/api/cadence/episode/{quote(selected, safe='')}/add-now", token=token, body=song)
        return {"success": True, "status_code": sent.status_code, "message": f"NPR Cadence accepted '{title}' into episode {selected}."}
    except _CadenceRequestError as exc:
        return {"success": False, "status_code": exc.status_code, "message": f"NPR Cadence returned HTTP {exc.status_code} for {exc.path}."}
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        return {"success": False, "status_code": None, "message": f"NPR Cadence request failed: {str(exc)[:250]}"}


class _CadenceRequestError(Exception):
    def __init__(self, status_code: int, path: str):
        self.status_code = status_code
        self.path = path
        super().__init__(f"Cadence HTTP {status_code}")


def render_song_history_export(records: list[dict[str, Any]], export_format: str) -> str:
    """Render a bounded snapshot of recorded plays as XML or a standalone HTML table."""
    if export_format == "xml":
        root = ET.Element("SongHistory", generated_at=datetime.now(timezone.utc).isoformat(), count=str(len(records)))
        for record in records:
            play = ET.SubElement(root, "Play")
            for key, tag in (
                ("station_id", "StationId"), ("station_name", "StationName"),
                ("shortcode", "Shortcode"), ("artist", "Artist"), ("title", "Title"),
                ("album", "Album"), ("artwork_url", "ArtworkUrl"), ("recorded_at", "PlayedAt"),
            ):
                ET.SubElement(play, tag).text = str(record.get(key) or "")
        return ET.tostring(root, encoding="unicode", xml_declaration=True)
    if export_format == "html":
        columns = (
            ("recorded_at", "Played at"), ("station_name", "Station"),
            ("artist", "Artist"), ("title", "Title"), ("album", "Album"),
        )
        head = "".join(f"<th>{label}</th>" for _, label in columns)
        rows = []
        for record in records:
            cells = "".join(f"<td>{html.escape(str(record.get(key) or ''))}</td>" for key, _ in columns)
            rows.append(f"<tr>{cells}</tr>")
        return (
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<title>Radio Metadata Song History</title>"
            "<style>body{font:16px system-ui,sans-serif;margin:2rem}table{border-collapse:collapse;width:100%}"
            "th,td{padding:.55rem;border-bottom:1px solid #ccc;text-align:left}th{background:#eee}</style>"
            "</head><body><h1>Song History</h1><table><thead><tr>" + head +
            "</tr></thead><tbody>" + "".join(rows) +
            "</tbody></table></body></html>"
        )
    raise ValueError("Song history export format must be xml or html.")


async def check_file_destination(destination: dict[str, Any]) -> dict[str, Any]:
    """Verify local output directory access without touching the configured metadata file."""
    file_path = str(destination.get("file_path") or "").strip()
    path = Path(file_path)
    if not path.is_absolute():
        return {"success": False, "reachable": False, "status_code": None, "message": "File output requires an absolute metadata file path."}
    parent = path.parent
    if not parent.is_dir():
        return {"success": False, "reachable": False, "status_code": None, "message": "The destination directory does not exist or is not a directory."}
    import tempfile
    probe_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".radio-metadata-check-", dir=parent, delete=False) as probe:
            probe.write(b"Radio Metadata destination check")
            probe_path = Path(probe.name)
        probe_path.unlink()
        return {"success": True, "reachable": True, "status_code": None, "message": "Destination directory is writable. The configured metadata file was not changed."}
    except OSError as exc:
        if probe_path is not None:
            try:
                probe_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {"success": False, "reachable": False, "status_code": None, "message": f"File destination check failed: {str(exc)[:250]}"}


async def check_ftp_destination(destination: dict[str, Any]) -> dict[str, Any]:
    """Verify FTP credentials and remote write/delete access using a temporary probe file."""
    host = str(destination.get("ftp_host") or "").strip()
    username = str(destination.get("ftp_username") or "").strip()
    password = str(destination.get("ftp_password") or "")
    remote_path = str(destination.get("ftp_remote_path") or "").strip()
    try:
        port = int(destination.get("ftp_port") or 21)
    except (TypeError, ValueError, OverflowError):
        port = 0
    if not host or not username or not password or not remote_path.startswith("/") or not 1 <= port <= 65535:
        return {"success": False, "reachable": False, "status_code": None, "message": "FTP requires a host, username, password, valid port, and absolute remote file path."}
    if any(ord(char) < 32 for char in remote_path):
        return {"success": False, "reachable": False, "status_code": None, "message": "FTP remote path contains unsupported control characters."}
    secure = bool(destination.get("ftp_tls", False))
    passive = bool(destination.get("ftp_passive", True))
    from uuid import uuid4
    from io import BytesIO
    parent = str(Path(remote_path).parent).replace("\\\\", "/")
    probe_path = parent.rstrip("/") + "/.radio-metadata-check-" + uuid4().hex + ".tmp"
    def probe() -> None:
        client = ftplib.FTP_TLS(timeout=10) if secure else ftplib.FTP(timeout=10)
        uploaded = False
        try:
            client.connect(host, port, timeout=10)
            client.login(username, password)
            if secure:
                client.prot_p()
            client.set_pasv(passive)
            client.storbinary("STOR " + probe_path, BytesIO(b"Radio Metadata destination check"))
            uploaded = True
            client.delete(probe_path)
            uploaded = False
        finally:
            if uploaded:
                try:
                    client.delete(probe_path)
                except ftplib.Error:
                    pass
            try:
                client.quit()
            except (OSError, ftplib.Error):
                client.close()
    try:
        await asyncio.wait_for(asyncio.to_thread(probe), timeout=15.0)
        protocol = "explicit FTPS" if secure else "FTP"
        return {"success": True, "reachable": True, "status_code": None, "message": f"{protocol} login and temporary write/delete test succeeded for the destination directory. The configured metadata file was not changed."}
    except (OSError, ftplib.Error, asyncio.TimeoutError) as exc:
        return {"success": False, "reachable": False, "status_code": None, "message": f"FTP destination check failed: {str(exc)[:250]}"}


async def deliver_tunein_radio(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send one song-start update to TuneIn's documented AIR broadcaster endpoint."""
    station_id = str(destination.get("tunein_station_id") or "").strip()
    partner_id = str(destination.get("tunein_partner_id") or "").strip()
    partner_key = str(destination.get("tunein_partner_key") or "")
    title = str(metadata.get("title") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    if not re.fullmatch(r"s[0-9]+", station_id):
        return {"success": False, "status_code": None, "message": "TuneIn Station ID must start with s and contain its numeric station ID."}
    if not partner_id or not partner_key:
        return {"success": False, "status_code": None, "message": "TuneIn Partner ID and Partner Key are required."}
    if not title or not artist:
        return {"success": False, "status_code": None, "message": "TuneIn requires both artist and title for a song update; no request was sent."}
    params = {"partnerId": partner_id, "partnerKey": partner_key, "id": station_id, "title": title, "artist": artist}
    album = str(metadata.get("album") or "").strip()
    if album:
        params["album"] = album
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
            response = await client.get("http://air.radiotime.com/Playing.ashx", params=params)
        # Keep the vendor's response body in the output log: HTTP 200 only proves
        # that the AIR endpoint replied, not that the track is already visible in TuneIn.
        response_text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", str(response.text or ""))
        response_text = re.sub(r"\s+", " ", response_text).strip()
        if partner_key:
            response_text = response_text.replace(partner_key, "[redacted]")
        response_detail = f" AIR response: {response_text[:250]}" if response_text else " AIR response body was empty."
        if response.status_code == 200:
            message = (
                "TuneIn AIR returned HTTP 200. The endpoint responded, but this does not verify "
                "that the track is visible in TuneIn." + response_detail
            )
        else:
            message = (
                f"TuneIn AIR returned HTTP {response.status_code}. Check the station ID and "
                "TuneIn-issued credentials." + response_detail
            )
        return {
            "success": response.status_code == 200,
            "status_code": response.status_code,
            "message": message[:500],
        }
    except httpx.HTTPError as exc:
        return {"success": False, "status_code": None, "message": "TuneIn AIR request failed due to a network or HTTP transport error."}


async def deliver_spinitron(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Log a played track as a spin using Spinitron's v2 API."""
    api_key = str(destination.get("spinitron_api_key") or "")
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not api_key:
        return {"success": False, "status_code": None, "message": "A Spinitron station API key is required."}
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "Spinitron requires both artist and song title; no spin was submitted."}
    payload: dict[str, Any] = {
        "artist": artist,
        "song": title,
        "live": bool(destination.get("spinitron_live", False)),
    }
    start = str(metadata.get("played_at") or metadata.get("start_time") or metadata.get("received_at") or "").strip()
    if start:
        try:
            datetime.fromisoformat(start.replace("Z", "+00:00"))
            payload["start"] = start
        except ValueError:
            pass
    duration = metadata.get("duration")
    if duration is not None:
        try:
            seconds = int(float(duration))
            if 0 <= seconds <= 86400:
                payload["duration"] = seconds
        except (TypeError, ValueError, OverflowError):
            pass
    optional_fields = {
        "release": metadata.get("album"),
        "label": metadata.get("label"),
        "genre": metadata.get("genre"),
        "composer": metadata.get("composer"),
        "isrc": metadata.get("isrc"),
    }
    for key, value in optional_fields.items():
        text_value = str(value or "").strip()
        if text_value:
            payload[key] = text_value[:300]
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post(
                "https://spinitron.com/api/spins", json=payload,
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            )
        return {
            "success": response.status_code in {200, 201, 202},
            "status_code": response.status_code,
            "message": "Spinitron accepted the spin." if response.status_code in {200, 201, 202} else f"Spinitron returned HTTP {response.status_code}. Check the station API key and spin data.",
        }
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Spinitron delivery failed due to a network or HTTP transport error."}


async def deliver_tundracast(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send the documented pipe-delimited UDP message to a local TundraCast MCS."""
    host = str(destination.get("host") or "").strip()
    try:
        port = int(destination.get("port") or 2082)
    except (TypeError, ValueError, OverflowError):
        port = 0
    group = str(destination.get("tundracast_group") or "MUSIC").strip()
    cut_id = str(metadata.get("playout_id") or metadata.get("record_id") or metadata.get("external_id") or "").strip()
    title = str(metadata.get("title") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    album = str(metadata.get("album") or "").strip()
    if not host or not 1 <= port <= 65535:
        return {"success": False, "status_code": None, "message": "TundraCast requires the MCS host and UDP metadata port."}
    if not group or not cut_id or not title:
        return {"success": False, "status_code": None, "message": "TundraCast requires a group, track CUTID (playout ID), and title; no datagram was sent."}
    fields = [group, cut_id[:120], title[:500], artist[:300], album[:300]]
    if any("|" in value or any(ord(char) < 32 for char in value) for value in fields):
        return {"success": False, "status_code": None, "message": "TundraCast pipe-delimited fields cannot contain pipe or control characters; no datagram was sent."}
    payload = "|".join(fields).encode("utf-8")
    try:
        loop = asyncio.get_running_loop()
        addresses = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_DGRAM), timeout=5.0
        )
        if not addresses:
            raise OSError("Destination host did not resolve.")
        family, socktype, proto, _, address = addresses[0]
        sock = socket.socket(family, socktype, proto)
        try:
            sock.setblocking(False)
            await asyncio.wait_for(
                loop.run_in_executor(None, sock.sendto, payload, address), timeout=5.0
            )
        finally:
            sock.close()
        return {
            "success": True, "status_code": None,
            "message": f"Sent TundraCast MCS metadata datagram to {host}:{port}. UDP send confirms local delivery only; verify receipt in the MCS service.",
        }
    except (OSError, asyncio.TimeoutError) as exc:
        return {"success": False, "status_code": None, "message": str(exc)[:350] or "TundraCast MCS UDP delivery failed."}


async def deliver_radioplayer(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Submit one now-playing event to Radioplayer's V2 ingest endpoint."""
    rpuid = str(destination.get("radioplayer_rpuid") or "").strip()
    username = str(destination.get("radioplayer_username") or "").strip()
    password = str(destination.get("radioplayer_password") or "")
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not re.fullmatch(r"[0-9]{1,30}", rpuid) or not username or not password:
        return {"success": False, "status_code": None, "message": "Radioplayer requires the numeric RPUID, ingest username, and ingest password."}
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "Radioplayer requires both artist and title; no request was sent."}
    params: dict[str, Any] = {
        "rpuid": rpuid,
        "artist": artist[:128],
        "title": title[:128],
    }
    start_time = str(metadata.get("played_at") or metadata.get("start_time") or metadata.get("received_at") or "").strip()
    if start_time:
        try:
            datetime.fromisoformat(start_time.replace("Z", "+00:00"))
            params["startTime"] = start_time
        except ValueError:
            pass
    duration = metadata.get("duration")
    if duration is not None:
        try:
            seconds = int(float(duration))
            if 0 <= seconds <= 86400:
                params["duration"] = seconds
        except (TypeError, ValueError, OverflowError):
            pass
    description = str(metadata.get("description") or "").strip()
    image_url = str(metadata.get("artwork_url") or metadata.get("art") or "").strip()
    if description:
        params["description"] = description[:180]
    if image_url.startswith(("http://", "https://")):
        params["imageUrl"] = image_url[:2048]
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post(
                "https://np-ingest.radioplayer.cloud", params=params,
                auth=(username, password),
            )
        return {
            "success": response.status_code in {200, 202},
            "status_code": response.status_code,
            "message": "Radioplayer accepted the now-playing update." if response.status_code in {200, 202} else f"Radioplayer returned HTTP {response.status_code}. Check the RPUID and ingest credentials.",
        }
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Radioplayer delivery failed due to a network or HTTP transport error."}


async def deliver_aiir_cms(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send now-playing metadata to the official Aiir CMS station endpoint."""
    station_id = str(destination.get("aiir_station_id") or "").strip()
    password = str(destination.get("aiir_password") or "")
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not re.fullmatch(r"[0-9]{1,20}", station_id) or not password:
        return {"success": False, "status_code": None, "message": "Aiir CMS requires a numeric Station ID and its station password."}
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "Aiir CMS requires both artist and title; no request was sent."}
    if artist.casefold() == "unknown" or title.casefold().endswith(".mp3"):
        return {"success": False, "status_code": None, "message": "Aiir CMS filters placeholder artists and filename-style titles; no request was sent."}
    fields: dict[str, str] = {"artist": artist, "title": title}
    artwork = str(metadata.get("artwork_url") or metadata.get("art") or "").strip()
    if artwork.startswith(("http://", "https://")):
        fields["artwork_url"] = artwork[:2048]
    asset_type = str(metadata.get("asset_type") or "Music").strip().casefold()
    if asset_type not in {"music", "song", "track"}:
        fields["type"] = "misc"
    endpoint = f"https://api.aiir.net/v1/services/{station_id}/now-playing"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post(
                endpoint, data=fields, auth=(station_id, password),
                headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
            )
        return {
            "success": response.status_code == 200,
            "status_code": response.status_code,
            "message": "Aiir CMS accepted the now-playing update." if response.status_code == 200 else f"Aiir CMS returned HTTP {response.status_code}. Check the Station ID and station password.",
        }
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Aiir CMS delivery failed due to a network or HTTP transport error."}


async def deliver_iono_fm(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send now-playing metadata to the publisher's Iono.fm capture endpoint."""
    host = str(destination.get("iono_host") or "").strip()
    stream_id = str(destination.get("iono_stream_id") or "").strip()
    password = str(destination.get("iono_password") or "")
    if not host or not stream_id or not password:
        return {"success": False, "status_code": None, "message": "Iono.fm requires the stream host, stream ID, and stream password."}
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", stream_id):
        return {"success": False, "status_code": None, "message": "Iono.fm stream ID contains unsupported characters."}
    try:
        parsed = urlsplit("//" + host)
        if not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            raise ValueError("invalid host")
        if parsed.port is not None and parsed.port != 80:
            raise ValueError("Iono.fm capture is available on HTTP port 80 only")
    except ValueError:
        return {"success": False, "status_code": None, "message": "Iono.fm host must be a hostname or IP address with an optional port, not a URL."}
    title = str(metadata.get("title") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    if not title or not artist:
        return {"success": False, "status_code": None, "message": "Iono.fm song updates require both artist and title; no request was sent."}
    fields: dict[str, Any] = {
        "event": "song",
        "artist": artist[:50],
        "title": title[:50],
    }
    album = str(metadata.get("album") or "").strip()
    genre = str(metadata.get("genre") or "").strip()
    artwork = str(metadata.get("artwork_url") or metadata.get("art") or "").strip()
    link = str(metadata.get("link") or "").strip()
    if album:
        fields["album"] = album[:50]
    if genre:
        fields["genre"] = genre[:120]
    duration = metadata.get("duration")
    if duration is not None:
        try:
            seconds = int(float(duration))
            if 0 <= seconds <= 86400:
                fields["duration"] = seconds
        except (TypeError, ValueError, OverflowError):
            pass
    if artwork.startswith(("http://", "https://")):
        fields["artwork"] = artwork[:2048]
    if link.startswith(("http://", "https://")):
        fields["link"] = link[:2048]
    endpoint = f"http://{host}/metadata/capture/{stream_id}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post(
                endpoint, data=fields, auth=("source", password),
                headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
            )
        return {
            "success": response.status_code == 200,
            "status_code": response.status_code,
            "message": "Iono.fm accepted the now-playing update." if response.status_code == 200 else f"Iono.fm returned HTTP {response.status_code}. Check the stream host, ID, and publisher password.",
        }
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Iono.fm delivery failed due to a network or HTTP transport error."}


async def deliver_wordpress_plugin(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send a Radio Metadata WordPress trackinput form using the plugin REST route and documented fields."""
    endpoint = str(destination.get("url") or "").strip()
    # Accept either the WordPress site URL or its REST receiver URL. Also
    # correct the earlier MetaRadio namespace used by the first integration draft.
    parsed_endpoint = urlsplit(endpoint)
    endpoint_path = parsed_endpoint.path.rstrip("/")
    if endpoint_path in {"", "/"}:
        endpoint = f"{parsed_endpoint.scheme}://{parsed_endpoint.netloc}/wp-json/radio-metadata/v1/trackinput/"
    elif endpoint_path == "/wp-json/metaradio/v1/trackinput":
        endpoint = f"{parsed_endpoint.scheme}://{parsed_endpoint.netloc}/wp-json/radio-metadata/v1/trackinput/"
    station = str(destination.get("wordpress_station") or "").strip()
    station_key = str(destination.get("wordpress_station_key") or "")
    timezone_name = str(destination.get("wordpress_timezone") or "America/Chicago").strip()
    title = str(metadata.get("title") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    if not endpoint or not station or not station_key:
        return {"success": False, "status_code": None, "message": "WordPress endpoint, station slug, and station key are required."}
    if not title:
        return {"success": False, "status_code": None, "message": "A track title is required for the WordPress metadata update."}
    try:
        local_zone = ZoneInfo(timezone_name)
    except Exception:
        return {"success": False, "status_code": None, "message": "WordPress timezone must be a valid IANA timezone."}
    try:
        raw_start = metadata.get("played_at") or metadata.get("start_time") or metadata.get("received_at")
        if not raw_start:
            raise ValueError("Track start time is missing.")
        played_at = datetime.fromisoformat(str(raw_start).replace("Z", "+00:00"))
        if played_at.tzinfo is None:
            played_at = played_at.replace(tzinfo=timezone.utc)
        starttime = played_at.astimezone(local_zone).strftime("%Y-%m-%d %H:%M:%S")
        duration = float(metadata.get("duration"))
        if duration <= 0 or duration > 86400:
            raise ValueError("Track duration must be between 1 and 86400 seconds.")
    except (TypeError, ValueError, OverflowError) as exc:
        return {"success": False, "status_code": None, "message": f"WordPress requires a valid track start time and duration in seconds: {str(exc)[:180]}"}
    playout_id = str(metadata.get("playout_id") or metadata.get("playoutid") or metadata.get("external_id") or "").strip()
    if not playout_id:
        unique_source = "|".join((station, starttime, artist, title))
        playout_id = str(uuid5(NAMESPACE_URL, "radio-metadata-wordpress:" + unique_source))
    fields = {
        "station": station,
        "stationkey": station_key,
        "title": title,
        "artist": artist,
        "playoutid": playout_id,
        "duration": str(int(round(duration))),
        "starttime": starttime,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post(
                endpoint,
                content=urlencode(fields),
                headers={"Accept": "application/json, text/plain, */*", "Content-Type": "application/x-www-form-urlencoded"},
            )
        return {
            "success": response.is_success,
            "status_code": response.status_code,
            "message": "MetaRadio WordPress accepted the track update." if response.is_success else f"WordPress returned HTTP {response.status_code}. Check the endpoint, station slug, and station key.",
        }
    except httpx.HTTPError as exc:
        return {"success": False, "status_code": None, "message": f"WordPress delivery failed: {str(exc)[:350]}"}


async def deliver_omnia9_streaming(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Push formatted now-playing text to the Omnia.9 HTTP metadata parameter."""
    endpoint = str(destination.get("url") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not endpoint:
        return {"success": False, "status_code": None, "message": "Omnia.9 metadata parameter URL is required."}
    if not title:
        return {"success": False, "status_code": None, "message": "Omnia.9 requires a track title; no request was sent."}
    if not re.fullmatch(r"https?://[^/?#]+/parameter/stream[1-3]/strm_new/metadata_strm/?", endpoint, re.IGNORECASE):
        return {"success": False, "status_code": None, "message": "Omnia.9 URL must be its HTTP metadata parameter endpoint for stream 1, 2, or 3."}
    song = f"{artist} - {title}" if artist else title
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
            response = await client.get(endpoint, params={"set": song}, headers={"Accept": "text/plain, */*"})
        return {
            "success": response.is_success,
            "status_code": response.status_code,
            "message": "Omnia.9 accepted the now-playing update." if response.is_success else f"Omnia.9 returned HTTP {response.status_code}; check the processor address, HTTP access, and selected stream.",
        }
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Omnia.9 delivery failed due to a network or HTTP transport error."}


async def deliver_odr_padenc(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Write a DLS label for ODR-PadEnc and request an immediate file reread."""
    file_path = str(destination.get("file_path") or "").strip()
    path = Path(file_path)
    if not path.is_absolute():
        return {"success": False, "status_code": None, "message": "ODR-PadEnc requires an absolute path to its configured DLS text file."}
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "ODR-PadEnc requires both artist and title metadata; no file was changed."}
    label = f"{artist} - {title}"
    if len(label.encode("utf-8")) > 128:
        return {"success": False, "status_code": None, "message": "ODR-PadEnc DLS text exceeds the documented 128-byte limit; shorten the artist or title."}
    reread_request = Path(str(path) + ".REQUEST_DLS_REREAD")

    def write_dls_and_request_reread() -> None:
        path.write_text(label, encoding="utf-8", newline="\n")
        reread_request.write_text("", encoding="ascii")

    try:
        await asyncio.to_thread(write_dls_and_request_reread)
        return {
            "success": True, "status_code": None,
            "message": f"Wrote {len(label.encode('utf-8'))} UTF-8 bytes to the ODR-PadEnc DLS file and created its reread request marker.",
        }
    except OSError as exc:
        return {"success": False, "status_code": None, "message": f"ODR-PadEnc DLS file delivery failed: {str(exc)[:350]}"}


async def deliver_pathfinder_core(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    host = str(destination.get("host") or "").strip()
    username = str(destination.get("server_username") or "").strip()
    password = str(destination.get("server_password") or "")
    slot = str(destination.get("pathfinder_slot") or "").strip()
    use_tls = destination.get("pathfinder_tls", True) is not False
    try:
        port = int(destination.get("port") or (9602 if use_tls else 9600))
    except (TypeError, ValueError, OverflowError):
        port = 0
    if (not host or not username or not password or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", slot)
            or any(char.isspace() for char in username) or any(char.isspace() for char in password)
            or not 1 <= port <= 65535):
        return {"success": False, "status_code": None, "message": "Pathfinder requires a valid host, SapV2 credentials, port, and existing Memory Slot name."}
    title = str(metadata.get("title") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    if not title:
        return {"success": False, "status_code": None, "message": "Pathfinder Memory Slot update requires a track title."}
    value = " ".join((f"{artist} - {title}" if artist else title).replace("\r", " ").replace("\n", " ").split())
    if any(ord(char) < 32 for char in value):
        return {"success": False, "status_code": None, "message": "Pathfinder metadata contains unsupported control characters."}
    escaped = value.replace("\\\\", "\\\\\\\\").replace('"', '\\\"')
    login = f"LOGIN {username} {password}\r\n".encode("utf-8")
    command = f'SET MemorySlots#0.MemorySlot#{slot} SlotValue="{escaped}" $ACK\r\n'.encode("utf-8")
    writer = None
    try:
        context = ssl.create_default_context() if use_tls else None
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=context, server_hostname=host if context else None),
            timeout=8.0,
        )
        writer.write(login)
        await asyncio.wait_for(writer.drain(), timeout=5.0)
        login_response = await asyncio.wait_for(reader.readline(), timeout=5.0)
        if b"login successful" not in login_response.lower():
            raise ValueError("SapV2 login was not accepted. Check the credentials and the user's Allowed APIs permissions.")
        writer.write(command)
        await asyncio.wait_for(writer.drain(), timeout=5.0)
        deadline = asyncio.get_running_loop().time() + 5.0
        ack = b""
        while asyncio.get_running_loop().time() < deadline:
            line = await asyncio.wait_for(reader.readline(), timeout=max(0.1, deadline - asyncio.get_running_loop().time()))
            if not line:
                break
            if line.lstrip().upper().startswith(b"ACK "):
                ack = line
                break
        if not ack:
            raise ValueError("Pathfinder did not acknowledge the SapV2 SET request. Confirm the slot exists and the user can write Memory Slots.")
        return {"success": True, "status_code": None, "message": f"Pathfinder acknowledged the update to existing Memory Slot '{slot}' via SapV2 {'TLS' if use_tls else 'unencrypted TCP'}."}
    except (OSError, asyncio.TimeoutError, ssl.SSLError, ValueError) as exc:
        return {"success": False, "status_code": None, "message": f"Pathfinder SapV2 delivery failed: {str(exc)[:350]}"}
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


async def deliver_mastodon_post(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Publish a now-playing status to a Mastodon-compatible instance."""
    base_url = str(destination.get("mastodon_instance_url") or "").strip().rstrip("/")
    token = str(destination.get("mastodon_access_token") or "").strip()
    visibility = str(destination.get("mastodon_visibility") or "public")
    message_text = render_template(
        str(destination.get("mastodon_message_template") or "Now Playing: {artist} - {title}"),
        metadata,
    )
    if not base_url or not token:
        return {"success": False, "status_code": None, "message": "Mastodon instance URL and access token are required."}
    if not message_text.strip() or len(message_text) > 5000:
        return {"success": False, "status_code": None, "message": "Mastodon post must contain text and be no longer than 5,000 characters."}
    if visibility not in {"public", "unlisted", "private", "direct"}:
        return {"success": False, "status_code": None, "message": "Choose a valid Mastodon post visibility."}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post(
                base_url + "/api/v1/statuses",
                data={"status": message_text, "visibility": visibility},
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
        if response.is_success:
            try:
                data = response.json()
            except (ValueError, TypeError):
                data = {}
            if isinstance(data, dict) and data.get("id"):
                return {"success": True, "status_code": response.status_code, "message": "Mastodon accepted the now-playing post."}
        return {"success": False, "status_code": response.status_code, "message": f"Mastodon did not accept the post (HTTP {response.status_code}). Check the instance URL, token scope (write:statuses), and post content."}
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Mastodon request failed due to a network or HTTP transport error."}


def render_bluesky_template(template: str, metadata: dict[str, Any]) -> str:
    """Render standard metadata tokens and AzuraCast-style nested live/song tokens."""
    rendered = render_template(template, metadata)
    station_data = metadata.get("station") if isinstance(metadata.get("station"), dict) else {}
    live_data = metadata.get("live") if isinstance(metadata.get("live"), dict) else {}
    now_playing = metadata.get("now_playing") if isinstance(metadata.get("now_playing"), dict) else {}
    song_data = now_playing.get("song") if isinstance(now_playing.get("song"), dict) else {}
    context = dict(metadata)
    context["station"] = {**station_data, "name": str(station_data.get("name") or metadata.get("station_name") or metadata.get("station") or metadata.get("name") or "")}
    context["live"] = {**live_data, "streamer_name": str(live_data.get("streamer_name") or metadata.get("streamer_name") or metadata.get("dj") or "")}
    context["now_playing"] = {**now_playing, "song": {**song_data, "artist": str(song_data.get("artist") or metadata.get("artist") or ""), "title": str(song_data.get("title") or metadata.get("title") or "")}}
    def replace(match: re.Match[str]) -> str:
        value: Any = context
        for part in match.group(1).strip().split("."):
            value = value.get(part, "") if isinstance(value, dict) else ""
        return "" if value is None else str(value)
    return re.sub(r"\{\{\s*([A-Za-z0-9_.]+)\s*\}\}", replace, rendered)


async def deliver_bluesky_post(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Create a Bluesky feed post using a PDS app password."""
    pds_url = str(destination.get("bluesky_pds_url") or "https://bsky.social").strip().rstrip("/")
    handle = str(destination.get("bluesky_handle") or "").strip()
    app_password = str(destination.get("bluesky_app_password") or "").strip()
    live_data = metadata.get("live") if isinstance(metadata.get("live"), dict) else {}
    streamer_name = str(live_data.get("streamer_name") or metadata.get("streamer_name") or metadata.get("dj") or "").strip()
    standard_template = str(destination.get("bluesky_message_template") or "Now Playing: {artist} - {title}")
    live_template = str(destination.get("bluesky_live_message_template") or "")
    selected_template = live_template if streamer_name and live_template.strip() else standard_template
    message_text = render_bluesky_template(selected_template, metadata)
    if not handle or not app_password:
        return {"success": False, "status_code": None, "message": "Bluesky handle and app password are required."}
    if not message_text.strip() or len(message_text) > 300:
        return {"success": False, "status_code": None, "message": "Bluesky post must contain text and be no longer than 300 characters."}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False) as client:
            session = await client.post(
                pds_url + "/xrpc/com.atproto.server.createSession",
                json={"identifier": handle, "password": app_password},
                headers={"Accept": "application/json"},
            )
            if not session.is_success:
                return {"success": False, "status_code": session.status_code, "message": f"Bluesky sign-in failed (HTTP {session.status_code}). Check the handle, app password, and PDS URL."}
            try:
                session_data = session.json()
            except (ValueError, TypeError):
                session_data = {}
            access_jwt = str(session_data.get("accessJwt") or "") if isinstance(session_data, dict) else ""
            did = str(session_data.get("did") or "") if isinstance(session_data, dict) else ""
            if not access_jwt or not did:
                return {"success": False, "status_code": session.status_code, "message": "Bluesky sign-in response did not include a usable session."}
            record = {
                "$type": "app.bsky.feed.post",
                "text": message_text,
                "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            response = await client.post(
                pds_url + "/xrpc/com.atproto.repo.createRecord",
                json={"repo": did, "collection": "app.bsky.feed.post", "record": record},
                headers={"Authorization": f"Bearer {access_jwt}", "Accept": "application/json"},
            )
        if response.is_success:
            try:
                result = response.json()
            except (ValueError, TypeError):
                result = {}
            if isinstance(result, dict) and result.get("uri") and result.get("cid"):
                return {"success": True, "status_code": response.status_code, "message": "Bluesky accepted the now-playing post."}
        return {"success": False, "status_code": response.status_code, "message": f"Bluesky did not accept the post (HTTP {response.status_code}). Check the account permissions and post content."}
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Bluesky request failed due to a network or HTTP transport error."}


async def deliver_radiode(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Push current artist/title to Radio.de's broadcaster Metadata Push API."""
    broadcast = str(destination.get("radiode_broadcast") or "").strip()
    api_key = str(destination.get("radiode_api_key") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not broadcast or not api_key:
        return {"success": False, "status_code": None, "message": "Radio.de broadcast subdomain and API key are required."}
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "Radio.de requires both artist and title; no request was sent."}
    params = {"broadcast": broadcast, "artist": artist, "title": title, "apikey": api_key}
    album = str(metadata.get("album") or "").strip()
    if album:
        params["album"] = album
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False) as client:
            response = await client.get("https://api.radio.net/info/v2/pushmetadata/playingsong", params=params)
        if not response.is_success:
            return {"success": False, "status_code": response.status_code, "message": f"Radio.de metadata push failed (HTTP {response.status_code}). Check the broadcast subdomain and API key."}
        body = str(response.text or "").strip()
        if body and re.search(r'"?errorCode"?\\s*[:=]\\s*["\']?(?!0\\b)[1-9][0-9]*', body, re.IGNORECASE):
            return {"success": False, "status_code": response.status_code, "message": "Radio.de returned a non-zero error code; check the broadcast and API key."}
        return {"success": True, "status_code": response.status_code, "message": "Radio.de metadata endpoint accepted the request. Confirm visibility in the directory."}
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Radio.de request failed due to a network or HTTP transport error."}


async def deliver_radioreg_net(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send now-playing metadata to the RadioReg stream update API."""
    stream_id = str(destination.get("radioreg_stream_id") or "").strip()
    api_token = str(destination.get("radioreg_org_token") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not stream_id or not api_token:
        return {"success": False, "status_code": None, "message": "RadioReg stream ID and organization API token are required."}
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "RadioReg requires both artist and title; no request was sent."}
    payload = {
        "title": title,
        "artist": artist,
        "nextTitle": str(metadata.get("next_title") or ""),
        "nextArtist": str(metadata.get("next_artist") or ""),
        "songDuration": metadata.get("duration"),
        "songStartedAt": metadata.get("played_at"),
    }
    if destination.get("radioreg_send_cover_art", True):
        payload["art"] = str(metadata.get("art") or metadata.get("artwork_url") or "")
        payload["nextArt"] = str(metadata.get("next_art") or metadata.get("next_artwork_url") or "")
    endpoint = f"https://api.radioreg.net/stream/update/{stream_id}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post(
                endpoint,
                json=payload,
                headers={"X-API-KEY": api_token, "Accept": "application/json", "Content-Type": "application/json"},
            )
        if response.is_success:
            return {"success": True, "status_code": response.status_code, "message": "RadioReg accepted the stream metadata update."}
        return {"success": False, "status_code": response.status_code, "message": f"RadioReg stream update failed (HTTP {response.status_code}). Check the stream ID and organization API token."}
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "RadioReg stream update failed due to a network or HTTP transport error."}


async def deliver_getmeradio(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send song metadata to GetMeRadio's song_update API."""
    station_id = str(destination.get("getmeradio_station_id") or "").strip()
    token = str(destination.get("getmeradio_token") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not station_id or not token:
        return {"success": False, "status_code": None, "message": "GetMeRadio station ID and API token are required."}
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "GetMeRadio requires both artist and title; no request was sent."}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False) as client:
            response = await client.get(
                "https://services.getmeradio.com/api/song_update/",
                params={"token": token, "station_id": station_id, "artist": artist, "title": title},
            )
        if response.is_success:
            return {"success": True, "status_code": response.status_code, "message": "GetMeRadio song-update endpoint accepted the request. Confirm the station metadata source is set to API."}
        return {"success": False, "status_code": response.status_code, "message": f"GetMeRadio metadata update failed (HTTP {response.status_code}). Check the station ID and API token."}
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "GetMeRadio request failed due to a network or HTTP transport error."}


async def deliver_google_analytics_4(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send an explicitly labelled song-change event to GA4 Measurement Protocol."""
    measurement_id = str(destination.get("ga4_measurement_id") or "").strip()
    api_secret = str(destination.get("ga4_api_secret") or "").strip()
    client_id = str(destination.get("ga4_client_id") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not all((measurement_id, api_secret, client_id)):
        return {"success": False, "status_code": None, "message": "GA4 Measurement ID, API secret, and configured client ID are required."}
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "GA4 song-change event requires artist and title; no request was sent."}
    body = {"client_id": client_id, "events": [{"name": "radio_song_change", "params": {
        "artist": artist, "track_title": title, "album": str(metadata.get("album") or ""),
        "station": str(metadata.get("station") or metadata.get("name") or ""),
        "engagement_time_msec": 1,
    }}]}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post("https://www.google-analytics.com/mp/collect",
                params={"measurement_id": measurement_id, "api_secret": api_secret}, json=body)
        if response.is_success:
            return {"success": True, "status_code": response.status_code,
                "message": "GA4 accepted the Measurement Protocol request. This is a song-change event, not a listener or stream measurement; HTTP success does not confirm GA4 processing."}
        return {"success": False, "status_code": response.status_code, "message": f"GA4 Measurement Protocol returned HTTP {response.status_code}."}
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "GA4 request failed due to a network or HTTP transport error."}


async def deliver_matomo_analytics(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Send a song-change event to a user-configured Matomo HTTPS instance."""
    base_url = str(destination.get("matomo_url") or "").strip().rstrip("/")
    site_id = str(destination.get("matomo_site_id") or "").strip()
    visitor_id = str(destination.get("matomo_visitor_id") or "").strip()
    token_auth = str(destination.get("matomo_token_auth") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    title = str(metadata.get("title") or "").strip()
    if not all((base_url, site_id, visitor_id)):
        return {"success": False, "status_code": None, "message": "Matomo HTTPS URL, Site ID, and configured visitor ID are required."}
    parsed = urlsplit(base_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        return {"success": False, "status_code": None, "message": "Matomo requires an HTTPS site origin only, without credentials, paths, query parameters, or fragments."}
    if not artist or not title:
        return {"success": False, "status_code": None, "message": "Matomo song-change event requires artist and title; no request was sent."}
    params = {"idsite": site_id, "rec": "1", "apiv": "1", "rand": str(int(datetime.now(timezone.utc).timestamp() * 1000)),
        "cid": visitor_id, "e_c": "Radio Metadata", "e_a": "Song Change", "e_n": f"{artist} - {title}",
        "send_image": "0"}
    if token_auth:
        params["token_auth"] = token_auth
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False) as client:
            response = await client.post(base_url + "/matomo.php", data=params)
        if response.is_success:
            return {"success": True, "status_code": response.status_code,
                "message": "Matomo accepted the tracking request. This is a song-change event, not a listener or stream measurement."}
        return {"success": False, "status_code": response.status_code, "message": f"Matomo tracking request returned HTTP {response.status_code}."}
    except httpx.HTTPError:
        return {"success": False, "status_code": None, "message": "Matomo request failed due to a network or HTTP transport error."}


OUTPUT_ADAPTERS = OutputAdapterRegistry()
for _profile_id, _handler in (
    ("tunein_radio", deliver_tunein_radio),
    ("mastodon_post", deliver_mastodon_post),
    ("bluesky_post", deliver_bluesky_post),
    ("radiode", deliver_radiode),
    ("radioreg_net", deliver_radioreg_net),
    ("getmeradio", deliver_getmeradio),
    ("google_analytics_4", deliver_google_analytics_4),
    ("matomo_analytics", deliver_matomo_analytics),
    ("spinitron", deliver_spinitron),
    ("tundracast", deliver_tundracast),
    ("radioplayer", deliver_radioplayer),
    ("aiir_cms", deliver_aiir_cms),
    ("iono_fm", deliver_iono_fm),
    ("wordpress_plugin", deliver_wordpress_plugin),
    ("omnia9_streaming", deliver_omnia9_streaming),
    ("pathfinder_core", deliver_pathfinder_core),
):
    OUTPUT_ADAPTERS.register(FunctionOutputAdapter(_profile_id, _handler))


async def deliver_output(destination: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(destination.get("output_type") or "")
    profile = OUTPUT_PROFILES.get(profile_id)
    if profile_id and profile is None:
        return {
            "success": False,
            "status_code": None,
            "message": f"Unknown output profile '{profile_id or 'empty'}'. No data was sent.",
        }
    if profile is not None and profile.adapter_status == "planned":
        return {
            "success": False,
            "status_code": None,
            "message": (
                f"Output profile '{profile.label}' is selectable but its vendor-specific "
                "delivery integration is not implemented yet. No data was sent."
            ),
        }
    transport = str(destination.get("transport") or "http").lower()
    if transport == "groupme":
        if profile_id != "groupme_chat_message":
            return {"success": False, "status_code": None, "message": "GroupMe transport is reserved for the GroupMe Chat Message output profile."}
        bot_id = str(destination.get("groupme_bot_id") or "").strip()
        if not bot_id:
            return {"success": False, "status_code": None, "message": "A GroupMe bot ID is required."}
        message_text = render_template(str(destination.get("groupme_message_template") or "Now Playing: {artist} - {title}"), metadata)
        if not message_text.strip() or len(message_text) > 1000:
            return {"success": False, "status_code": None, "message": "GroupMe message must contain text and be no longer than 1,000 characters."}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0), follow_redirects=False) as client:
                response = await client.post(
                    "https://api.groupme.com/v3/bots/post",
                    json={"bot_id": bot_id, "text": message_text},
                )
            if response.status_code == 202:
                return {"success": True, "status_code": response.status_code, "message": "GroupMe accepted the now-playing message."}
            return {"success": False, "status_code": response.status_code, "message": "GroupMe did not accept the message. Verify the bot ID and try again."}
        except (httpx.HTTPError, asyncio.TimeoutError):
            return {"success": False, "status_code": None, "message": "GroupMe Bot API request failed or timed out. Check the bot ID and network connection."}
    if transport == "telegram":
        if profile_id != "telegram_chat_message":
            return {"success": False, "status_code": None, "message": "Telegram transport is reserved for the Telegram Chat Message output profile."}
        token = str(destination.get("telegram_bot_token") or "").strip()
        chat_id = str(destination.get("telegram_chat_id") or "").strip()
        if not token or not chat_id:
            return {"success": False, "status_code": None, "message": "Telegram requires a bot token and destination chat ID."}
        message_text = render_template(str(destination.get("telegram_message_template") or "Now Playing: {artist} - {title}"), metadata)
        if not message_text.strip() or len(message_text) > 4096:
            return {"success": False, "status_code": None, "message": "Telegram message must contain text and be no longer than 4,096 characters."}
        body = {"chat_id": chat_id, "text": message_text, "disable_notification": bool(destination.get("telegram_disable_notification", False))}
        parse_mode = str(destination.get("telegram_parse_mode") or "none")
        if parse_mode != "none":
            body["parse_mode"] = parse_mode
        endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0), follow_redirects=False) as client:
                response = await client.post(endpoint, json=body)
            try:
                result_data = response.json()
            except (ValueError, TypeError):
                result_data = {}
            if response.is_success and isinstance(result_data, dict) and result_data.get("ok") is True:
                return {"success": True, "status_code": response.status_code, "message": "Telegram accepted the now-playing message."}
            description = str(result_data.get("description") or "").strip() if isinstance(result_data, dict) else ""
            safe_description = description.replace(token, "[redacted]")[:250]
            detail = f": {safe_description}" if safe_description else "."
            return {"success": False, "status_code": response.status_code, "message": "Telegram did not accept the message" + detail}
        except (httpx.HTTPError, asyncio.TimeoutError):
            return {"success": False, "status_code": None, "message": "Telegram Bot API request failed or timed out. Check the bot token, network connection, and chat ID."}
    if transport == "smtp":
        if profile_id != "send_email":
            return {"success": False, "status_code": None, "message": "SMTP transport is reserved for the Send E-mail output profile."}
        host = str(destination.get("smtp_host") or "").strip()
        sender = str(destination.get("smtp_from") or "").strip()
        recipients = [part.strip() for part in re.split(r"[,;]", str(destination.get("smtp_to") or "")) if part.strip()]
        username = str(destination.get("smtp_username") or "").strip()
        password = str(destination.get("smtp_password") or "")
        security = str(destination.get("smtp_security") or "starttls").lower()
        try:
            port = int(destination.get("smtp_port") or (465 if security == "ssl" else 587))
        except (TypeError, ValueError, OverflowError):
            port = 0
        if not host or not sender or not recipients or not 1 <= port <= 65535:
            return {"success": False, "status_code": None, "message": "Send E-mail requires a valid SMTP host, port, sender, and recipient list."}
        if security not in {"starttls", "ssl", "none"}:
            return {"success": False, "status_code": None, "message": "Choose SMTP security: STARTTLS, SSL/TLS, or none."}
        if username and not password:
            return {"success": False, "status_code": None, "message": "SMTP password is required when authentication is enabled."}
        subject = render_template(str(destination.get("email_subject_template") or "Now Playing: {artist} - {title}"), metadata).replace("\\r", " ").replace("\\n", " ").strip()[:500]
        body = render_template(str(destination.get("email_body_template") or "{artist} - {title}"), metadata)
        if not subject:
            return {"success": False, "status_code": None, "message": "E-mail subject cannot be empty."}
        message = EmailMessage()
        message["From"] = sender
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject
        message.set_content(body)
        def send_mail() -> None:
            client = smtplib.SMTP_SSL(host, port, timeout=12) if security == "ssl" else smtplib.SMTP(host, port, timeout=12)
            try:
                client.ehlo()
                if security == "starttls":
                    client.starttls()
                    client.ehlo()
                if username:
                    client.login(username, password)
                client.send_message(message)
            finally:
                try:
                    client.quit()
                except (OSError, smtplib.SMTPException):
                    client.close()
        try:
            await asyncio.wait_for(asyncio.to_thread(send_mail), timeout=18.0)
            return {"success": True, "status_code": None, "message": f"Sent now-playing e-mail to {len(recipients)} recipient(s) via {host}:{port} ({security.upper()})."}
        except (OSError, smtplib.SMTPException, asyncio.TimeoutError) as exc:
            return {"success": False, "status_code": None, "message": f"SMTP e-mail delivery failed: {str(exc)[:350]}"}
    if transport == "nprcadence":
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False) as client:
            return await deliver_npr_cadence(destination, metadata, client)
    adapter = OUTPUT_ADAPTERS.get(str(destination.get("output_type") or ""))
    if adapter is not None:
        return await adapter.deliver(destination, metadata)
    if destination.get("output_type") == "odr_padenc_itel":
        if transport != "file":
            return {"success": False, "status_code": None, "message": "ODR-PadEnc currently requires local file delivery to its DLS text file; the ITEL network protocol is not implemented."}
        return await deliver_odr_padenc(destination, metadata)
    body_template = destination.get("payload_template") or DEFAULT_TEMPLATE
    content_type = destination.get("content_type") or "application/json"
    if destination.get("output_type") == "discord_webhook":
        station_data = metadata.get("station") if isinstance(metadata.get("station"), dict) else {}
        live_data = metadata.get("live") if isinstance(metadata.get("live"), dict) else {}
        now_playing_data = metadata.get("now_playing") if isinstance(metadata.get("now_playing"), dict) else {}
        song_data = now_playing_data.get("song") if isinstance(now_playing_data.get("song"), dict) else {}
        station_name = str(station_data.get("name") or metadata.get("station_name") or (metadata.get("station") if isinstance(metadata.get("station"), str) else "") or metadata.get("name") or "91.3 Ayclt FM").strip()
        artist = str(metadata.get("artist") or song_data.get("artist") or "").strip()
        title = str(metadata.get("title") or song_data.get("title") or "").strip()
        artwork = str(metadata.get("artwork_url") or metadata.get("art") or song_data.get("art") or "").strip()
        streamer = str(live_data.get("streamer_name") or metadata.get("streamer_name") or metadata.get("dj") or "").strip()
        context = dict(metadata)
        context["station"] = {**station_data, "name": station_name}
        context["live"] = {**live_data, "streamer_name": streamer}
        context["now_playing"] = {**now_playing_data, "song": {**song_data, "artist": artist, "title": title, "art": artwork}}
        def render_discord_template(template: str) -> str:
            def replace(match: re.Match[str]) -> str:
                value: Any = context
                for part in match.group(1).strip().split("."):
                    if isinstance(value, dict):
                        value = value.get(part, "")
                    else:
                        value = ""
                        break
                return "" if value is None else str(value)
            return re.sub(r"\{\{\s*([A-Za-z0-9_.]+)\s*\}\}", replace, str(template or ""))
        content_template = destination.get("discord_message_template") or "Now playing on {{ station.name }}:"
        title_template = destination.get("discord_title_template") or "{{ now_playing.song.title }}"
        description_template = destination.get("discord_description_template") or "{{ now_playing.song.artist }}"
        author_template = destination.get("discord_author_template") or "{{ live.streamer_name }}"
        thumbnail_template = destination.get("discord_thumbnail_template") or "{{ now_playing.song.art }}"
        embed = {}
        embed_title = render_discord_template(title_template).strip()
        embed_description = render_discord_template(description_template).strip()
        embed_url = render_discord_template(destination.get("discord_url_template") or "").strip()
        author = render_discord_template(author_template).strip()
        thumbnail = render_discord_template(thumbnail_template).strip()
        footer = str(destination.get("discord_footer_text") or "La Marque Texas #1 Hit Music Station").strip()
        color_text = str(destination.get("discord_embed_color") or "#e2e2e2").strip()
        if embed_title:
            embed["title"] = embed_title[:256]
        if embed_description:
            embed["description"] = embed_description[:4096]
        if embed_url:
            if not embed_url.startswith(("https://", "http://")):
                return {"success": False, "status_code": None, "message": "Discord embed URL must render to an absolute HTTP or HTTPS URL."}
            embed["url"] = embed_url[:2048]
        if author:
            embed["author"] = {"name": author[:256]}
        if thumbnail.startswith(("https://", "http://")):
            embed["thumbnail"] = {"url": thumbnail[:2048]}
        if footer:
            embed["footer"] = {"text": footer[:2048]}
        try:
            embed["color"] = int(color_text.lstrip("#"), 16)
        except ValueError:
            return {"success": False, "status_code": None, "message": "Discord embed color must be a six-digit hexadecimal color such as #e2e2e2."}
        if destination.get("discord_include_timestamp", True):
            embed["timestamp"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        content = render_discord_template(content_template).strip()
        body = json.dumps({
            "content": content[:2000],
            "embeds": [embed],
            "allowed_mentions": {"parse": []},
        }, ensure_ascii=False)
    if destination.get("output_type") == "track_history_xml_html":
        export_format = str(destination.get("history_format") or content_type).lower()
        export_format = "xml" if export_format in {"application/xml", "text/xml", "xml"} else "html" if export_format in {"text/html", "html"} else ""
        if not export_format:
            return {"success": False, "status_code": None, "message": "Choose XML or HTML as the song-history export format."}
        try:
            records = await asyncio.to_thread(get_song_history, 500)
            body = render_song_history_export(records, export_format)
            content_type = "application/xml" if export_format == "xml" else "text/html"
        except (OSError, ValueError) as exc:
            return {"success": False, "status_code": None, "message": f"Song-history export failed: {str(exc)[:250]}"}
    elif destination.get("output_type") == "streams":
        if transport != "tcp":
            return {"success": False, "status_code": None, "message": "StreamS requires TCP delivery to its Live PAD listener."}
        artist = str(metadata.get("artist") or "").strip()
        title = str(metadata.get("title") or "").strip()
        if not artist or not title:
            return {"success": False, "status_code": None, "message": "StreamS requires both artist and title; no TCP data was sent."}
        event = ET.Element("Event")
        ET.SubElement(event, "artist").text = artist
        ET.SubElement(event, "title").text = title
        artwork = str(metadata.get("artwork_url") or metadata.get("art") or "").strip()
        if artwork:
            ET.SubElement(event, "image1").text = artwork
        body = ET.tostring(event, encoding="unicode")
        content_type = "application/xml"
    elif destination.get("output_type") == "orban_opticodec":
        if transport != "tcp":
            return {"success": False, "status_code": None, "message": "Orban Opticodec-PC requires TCP/IP delivery."}
        artist = str(metadata.get("artist") or "").strip()
        title = str(metadata.get("title") or "").strip()
        if not artist or not title:
            return {"success": False, "status_code": None, "message": "Orban Opticodec-PC requires both artist and title; no TCP data was sent."}
        event = ET.Element("event")
        ET.SubElement(event, "artist").text = artist
        ET.SubElement(event, "title").text = title
        artwork = str(metadata.get("artwork_url") or metadata.get("art") or "").strip()
        if artwork:
            ET.SubElement(event, "image").text = artwork
        body = ET.tostring(event, encoding="unicode")
        content_type = "application/xml"
    elif destination.get("output_type") != "discord_webhook":
        body = render_template(
            body_template, metadata,
            json_mode=content_type == "application/json",
            form_mode=content_type == "application/x-www-form-urlencoded",
        )
    payload = body.encode("utf-8")
    if transport == "ftp":
        host = str(destination.get("ftp_host") or "").strip()
        username = str(destination.get("ftp_username") or "").strip()
        password = str(destination.get("ftp_password") or "")
        remote_path = str(destination.get("ftp_remote_path") or "").strip()
        try:
            port = int(destination.get("ftp_port") or 21)
        except (TypeError, ValueError, OverflowError):
            port = 0
        if not host or not username or not password or not remote_path.startswith("/") or not 1 <= port <= 65535:
            return {"success": False, "status_code": None, "message": "FTP requires a host, username, password, valid port, and absolute remote file path."}
        if any(ord(char) < 32 for char in remote_path):
            return {"success": False, "status_code": None, "message": "FTP remote path contains unsupported control characters."}
        secure = bool(destination.get("ftp_tls", False))
        passive = bool(destination.get("ftp_passive", True))
        def upload() -> None:
            client = ftplib.FTP_TLS(timeout=10) if secure else ftplib.FTP(timeout=10)
            try:
                client.connect(host, port, timeout=10)
                client.login(username, password)
                if secure:
                    client.prot_p()
                client.set_pasv(passive)
                from io import BytesIO
                client.storbinary("STOR " + remote_path, BytesIO(payload))
            finally:
                try:
                    client.quit()
                except (OSError, ftplib.Error):
                    client.close()
        try:
            await asyncio.wait_for(asyncio.to_thread(upload), timeout=15.0)
            protocol = "FTPS" if secure else "FTP"
            return {"success": True, "status_code": None, "message": f"Uploaded {len(payload)} bytes to {host}:{port}{remote_path} using {protocol}."}
        except (OSError, ftplib.Error, asyncio.TimeoutError) as exc:
            return {"success": False, "status_code": None, "message": f"FTP upload failed: {str(exc)[:350]}"}
    if transport == "file":
        file_path = str(destination.get("file_path") or "").strip()
        path = Path(file_path)
        if not path.is_absolute():
            return {"success": False, "status_code": None, "message": "File output requires an absolute metadata file path."}
        if destination.get("output_type") != "track_history_xml_html" and not str(metadata.get("title") or "").strip():
            return {"success": False, "status_code": None, "message": "A track title is required for Live365 metadata."}
        try:
            await asyncio.to_thread(path.write_text, body, encoding="utf-8")
            return {"success": True, "status_code": None, "message": f"Wrote {len(payload)} bytes of metadata to {path}."}
        except OSError as exc:
            return {"success": False, "status_code": None, "message": str(exc)[:500] or "Metadata file write failed."}

    if transport in {"tcp", "udp"}:
        host = str(destination.get("host") or "").strip()
        try:
            port = int(destination.get("port") or 0)
        except (TypeError, ValueError, OverflowError):
            return {"success": False, "status_code": None, "message": "TCP/UDP port must be an integer between 1 and 65535."}
        if not host or not 1 <= port <= 65535:
            return {"success": False, "status_code": None, "message": "TCP/UDP host or port is not configured."}
        if transport == "tcp":
            writer = None
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)
                writer.write(payload + (b"\n" if destination.get("output_type") != "orban_opticodec" and destination.get("append_newline", True) else b""))
                await asyncio.wait_for(writer.drain(), timeout=5.0)
                return {"success": True, "status_code": None, "message": f"Sent {len(payload)} bytes over TCP to {host}:{port}."}
            except (OSError, asyncio.TimeoutError) as exc:
                return {"success": False, "status_code": None, "message": str(exc)[:500] or "TCP delivery failed."}
            finally:
                if writer is not None:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except OSError:
                        pass
        try:
            loop = asyncio.get_running_loop()
            addresses = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_DGRAM), timeout=5.0
            )
            if not addresses:
                raise OSError("Destination host did not resolve.")
            family, socktype, proto, _, address = addresses[0]
            sock = socket.socket(family, socktype, proto)
            try:
                sock.setblocking(False)
                await asyncio.wait_for(
                    loop.run_in_executor(None, sock.sendto, payload, address), timeout=5.0
                )
            finally:
                sock.close()
            return {"success": True, "status_code": None, "message": f"Sent {len(payload)} bytes over UDP to {host}:{port}."}
        except (OSError, asyncio.TimeoutError) as exc:
            return {"success": False, "status_code": None, "message": str(exc)[:500] or "UDP delivery failed."}

    if transport in {"icecast", "shoutcast"}:
        base_url = str(destination.get("url") or "").rstrip("/")
        username = str(destination.get("server_username") or "admin")
        password = str(destination.get("server_password") or "")
        artist = str(metadata.get("artist") or "").strip()
        title = str(metadata.get("title") or "").strip()
        song = f"{artist} - {title}" if artist and title else artist or title
        if not base_url or not password or not song:
            return {"success": False, "status_code": None, "message": "Streaming-server URL, password, and track title are required."}
        if transport == "icecast":
            mount = str(destination.get("mount") or "").strip()
            if not mount.startswith("/") or any(ord(c) < 32 for c in mount):
                return {"success": False, "status_code": None, "message": "Icecast mountpoint must start with /."}
            endpoint = base_url + "/admin/metadata"
            params = {"mount": mount, "mode": "updinfo", "song": song, "charset": "UTF-8"}
            auth = (username or "admin", password)
        else:
            try:
                stream_id = int(destination.get("stream_id") or 1)
                if stream_id < 1:
                    raise ValueError
            except (TypeError, ValueError):
                return {"success": False, "status_code": None, "message": "SHOUTcast stream ID must be a positive integer."}
            endpoint = base_url + "/admin.cgi"
            params = {"sid": str(stream_id), "mode": "updinfo", "song": song, "pass": password}
            auth = None
        retryable_statuses = {429, 500, 502, 503, 504}
        response = None
        last_error = None
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False) as client:
                    response = await client.get(endpoint, params=params, auth=auth)
                if response.status_code not in retryable_statuses or attempt == 2:
                    break
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == 2:
                    break
            await asyncio.sleep(0.25 * (2 ** attempt))
        if response is None:
            if transport == "shoutcast":
                message = "SHOUTcast metadata request failed after 3 attempts; check server reachability and DNAS credentials."
            else:
                message = "Icecast metadata request failed after 3 attempts; check server reachability and mount credentials."
            return {"success": False, "status_code": None, "message": message}
        if not response.is_success:
            return {"success": False, "status_code": response.status_code, "message": f"Streaming server returned HTTP {response.status_code} after retry policy."}
        response_text = response.text.strip()
        if transport == "icecast":
            try:
                root = ET.fromstring(response_text)
                returned = (root.findtext("return") or "").strip()
                server_message = (root.findtext("message") or "").strip()
                success = returned == "1" and "metadata update successful" in server_message.lower()
            except ET.ParseError:
                success = "metadata update successful" in response_text.lower()
            message = "Icecast confirmed the metadata update." if success else "Icecast returned HTTP success but did not confirm the metadata update; verify mountpoint, authentication, and source codec."
        else:
            lowered = response_text.lower()
            rejected = any(term in lowered for term in ("invalid password", "access denied", "not authorized", "not valid", "failed", "error"))
            success = not rejected
            message = "SHOUTcast accepted the metadata update request." if success else "SHOUTcast rejected the metadata update; check the DNAS admin password and stream ID."
        return {"success": success, "status_code": response.status_code, "message": message}

    method = destination["method"].upper()
    url = render_template(destination["url"], metadata, url=True)
    headers = {"Accept": "application/json, text/plain, */*"}
    timeout = httpx.Timeout(10.0, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            if method == "GET":
                response = await client.get(url, headers=headers)
            elif method == "POST":
                headers["Content-Type"] = content_type
                if content_type == "application/json":
                    json.loads(body)
                response = await client.post(url, content=payload, headers=headers)
            else:
                return {"success": False, "status_code": None, "message": "Unsupported HTTP method"}
        return {
            "success": response.is_success,
            "status_code": response.status_code,
            "message": "Request delivered" if response.is_success else f"Destination returned HTTP {response.status_code}",
        }
    except (httpx.HTTPError, ValueError) as exc:
        return {"success": False, "status_code": None, "message": str(exc)[:500]}
