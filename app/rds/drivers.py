"""Explicit protocol-driver registry for RDS encoder outputs.

Only profiles with a verified protocol implementation are registered here.
Unknown or planned vendor profiles must fail closed in the dispatcher.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from app.rds.dispatch import build_now_playing_frame, to_rds_ascii
from app.rds.transports import SerialTransport, TCPTransport, UDPTransport


RDSDriver = Callable[
    [dict[str, Any], dict[str, Any], dict[str, Any], int],
    Awaitable[dict[str, Any]],
]


async def deliver_uecp(
    destination: dict[str, Any],
    profile: dict[str, Any],
    metadata: dict[str, Any],
    sequence: int,
) -> dict[str, Any]:
    frame = build_now_playing_frame(
        profile,
        metadata,
        site_address=int(destination.get("site_address") or 0),
        encoder_address=int(destination.get("encoder_address") or 0),
        sequence=sequence,
    )
    transport_name = str(destination.get("transport") or "").lower()
    if transport_name == "tcp":
        transport = TCPTransport(destination["host"], destination["port"])
    elif transport_name == "udp":
        transport = UDPTransport(destination["host"], destination["port"])
    elif transport_name == "serial":
        transport = SerialTransport(
            destination["serial_port"],
            baudrate=int(destination.get("baud_rate") or 9600),
        )
    else:
        raise ValueError("UECP requires TCP, UDP, or serial transport.")
    await transport.send(frame)
    return {
        "success": True,
        "status_code": None,
        "message": f"Sent UECP PS/RadioText frame ({len(frame)} bytes) via {transport_name.upper()}.",
    }


async def deliver_orban_optimod(
    destination: dict[str, Any],
    profile: dict[str, Any],
    metadata: dict[str, Any],
    sequence: int,
) -> dict[str, Any]:
    del profile, sequence
    artist = to_rds_ascii(metadata.get("artist") or "", max_length=256)
    title = to_rds_ascii(metadata.get("title") or "", max_length=256)
    if not title:
        raise ValueError("Now-playing metadata must include a title before RDS transmission.")
    text = to_rds_ascii(f"{artist} - {title}" if artist else title, max_length=256)
    payload = f"DPS={text}\r\nRT={text[:128]}\r\n".encode("ascii")
    await TCPTransport(destination["host"], destination["port"]).send(payload)
    return {
        "success": True,
        "status_code": None,
        "message": "Sent Orban Optimod dynamic Program Service and RadioText commands via TCP.",
    }


async def deliver_audemat_fmb(
    destination: dict[str, Any],
    profile: dict[str, Any],
    metadata: dict[str, Any],
    sequence: int,
) -> dict[str, Any]:
    """Send documented FMB50/FMB80 automation ASCII commands.

    The encoder must first be configured to accept ASCII on the selected UDP
    port or serial input. Its default automation command labels are
    Artistname and Songtitle; the device uses these fields to build its
    configured dynamic PS/RT formats.
    """
    del profile, sequence
    artist = to_rds_ascii(metadata.get("artist") or "", max_length=64)
    title = to_rds_ascii(metadata.get("title") or "", max_length=64)
    if not title:
        raise ValueError("Now-playing metadata must include a title before RDS transmission.")
    commands = []
    if artist:
        commands.append(f"Artistname={artist}")
    commands.append(f"Songtitle={title}")
    payload = ("\\r\\n".join(commands) + "\\r\\n").encode("ascii")

    transport_name = str(destination.get("transport") or "").lower()
    if transport_name == "udp":
        transport = UDPTransport(destination["host"], destination["port"])
    elif transport_name == "serial":
        transport = SerialTransport(
            destination["serial_port"],
            baudrate=int(destination.get("baud_rate") or 9600),
        )
    else:
        raise ValueError("Audemat FMB50/FMB80 automation ASCII requires UDP or serial transport.")
    await transport.send(payload)
    return {
        "success": True,
        "status_code": None,
        "message": f"Sent Audemat Artistname/Songtitle ASCII commands via {transport_name.upper()}.",
    }


RDS_DRIVER_HANDLERS: dict[str, RDSDriver] = {
    "uecp_rds_encoders": deliver_uecp,
    # 2wcom C02 documents UECP over RS-232 and optional TCP/IP (TCP/UDP).
    "2wcom_c02_rds": deliver_uecp,\n    # FMB50/FMB80 manual: Artistname= and Songtitle=, CR/LF terminated.\n    "audemat_fmb80_fmb50": deliver_audemat_fmb,
    "orban_optimod": deliver_orban_optimod,
}


def get_rds_driver(profile_id: str) -> RDSDriver | None:
    """Return a verified protocol handler, or None for an unimplemented profile."""
    return RDS_DRIVER_HANDLERS.get(profile_id)


__all__ = ["RDS_DRIVER_HANDLERS", "RDSDriver", "get_rds_driver"]
