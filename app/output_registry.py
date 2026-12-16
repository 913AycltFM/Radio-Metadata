"""Central registry for General Output Systems and dedicated RDS Outputs.

The registry describes selectable profiles and their default transport. It does
not imply that a vendor-specific protocol is implemented: delivery adapters
remain explicitly tracked as implemented, generic, or planned.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


AdapterStatus = Literal["implemented", "generic", "planned"]


@dataclass(frozen=True, slots=True)
class OutputProfile:
    profile_id: str
    label: str
    default_transport: str
    adapter_status: AdapterStatus
    section: Literal["outputs", "rds_outputs"] = "outputs"


# IDs are stable storage/API values. Labels are presentation-only.
_GENERAL_PROFILES = (
    ("aiir_cms", "Aiir CMS", "http", "implemented"),
    ("all_in_media_radio_app_api", "All In Media Radio App API", "http", "planned"),
    ("breakawayone_hd_cores", "BreakawayOne HD Cores", "tcp", "planned"),
    ("butt_streaming_encoder", "BUTT Streaming Encoder", "http", "planned"),
    ("cbaa_community_radio_plus", "CBAA Community Radio Plus App", "http", "planned"),
    ("cbaa_digital_radio", "CBAA Digital Radio Project", "http", "planned"),
    ("cirrus_streaming", "Cirrus Streaming", "http", "planned"),
    ("custom_http", "Custom HTTP", "http", "generic"),
    ("custom_tcp_udp", "Custom TCP & UDP Output", "tcp", "generic"),
    ("custom_text_files_ftp", "Custom Text Files (+ FTP Upload)", "ftp", "generic"),
    ("dreamencoder", "DreamEncoder", "http", "planned"),
    ("dts_autostage", "DTS AutoStage", "http", "planned"),
    ("fraunhofer_dab_drm", "Fraunhofer DAB/DRM ContentServer", "http", "planned"),
    ("futuri_streaming", "Futuri Streaming", "http", "planned"),
    ("discord_webhook", "Discord Webhook", "http", "generic"),
    ("generic_webhook", "Generic Web Hook", "http", "generic"),
    ("send_email", "Send E-mail", "smtp", "implemented"),
    ("telegram_chat_message", "Telegram Chat Message", "telegram", "implemented"),
    ("groupme_chat_message", "GroupMe Chat Message", "groupme", "implemented"),
    ("mastodon_post", "Mastodon Post", "http", "implemented"),
    ("radiode", "Radio.de Metadata Push", "http", "implemented"),
    ("radioreg_net", "RadioReg.net", "http", "implemented"),
    ("getmeradio", "GetMeRadio", "http", "implemented"),
    ("google_analytics_4", "Google Analytics 4 (Song Change Events)", "http", "implemented"),
    ("matomo_analytics", "Matomo Analytics (Song Change Events)", "http", "implemented"),
    ("bluesky_post", "Bluesky Post", "http", "implemented"),
    ("http_get_post", "HTTP GET & POST Endpoints", "http", "generic"),
    ("icecast", "Icecast", "icecast", "generic"),
    ("iono_fm", "Iono.fm", "http", "implemented"),
    ("json_files_ftp", "JSON Files (+ FTP Upload)", "ftp", "generic"),
    ("wordpress_plugin", "Radio Metadata WordPress Plugin", "http", "implemented"),
    ("npr_composer_playlist", "NPR Composer (Add to Playlist)", "nprcadence", "implemented"),
    ("odr_padenc_itel", "ODR-PadEnc & ITEL DAB/DAB+ Encoders", "file", "implemented"),
    ("omnia9_streaming", "Omnia.9 Streaming", "http", "implemented"),
    ("omnia9s_streaming", "Omnia.9s Streaming", "http", "planned"),
    ("orban_opticodec", "Orban Opticodec", "tcp", "implemented"),
    ("paneda_dab", "Paneda DAB", "http", "planned"),
    ("pathfinder_core", "Pathfinder Core (Memory Slots)", "tcp", "implemented"),
    ("radioplayer", "Radioplayer", "http", "implemented"),
    ("secure_net_dcs", "SecureNet DCS", "http", "planned"),
    ("shoutcast", "SHOUTcast", "shoutcast", "generic"),
    ("siriusxm", "SiriusXM", "http", "planned"),
    ("spinitron", "Spinitron", "http", "implemented"),
    ("stereotool_streaming", "StereoTool Streaming", "http", "planned"),
    ("streamguys_icecast", "Streamguys Icecast", "icecast", "generic"),
    ("streams", "StreamS", "tcp", "implemented"),
    ("studiio", "Studiio", "http", "planned"),
    ("telos_zip_stream", "Telos Z/IP Stream", "http", "planned"),
    ("thimeo_stereotool_streaming", "Thimeo StereoTool Streaming", "http", "planned"),
    ("track_history_xml_html", "Track History XML & HTML Song History", "file", "implemented"),
    ("triton_digital_icecast", "Triton Digital Icecast", "icecast", "planned"),
    ("triton_digital_station_manager", "Triton Digital Station Manager", "http", "planned"),
    ("tundracast", "TundraCast", "udp", "implemented"),
    ("tunein_radio", "TuneIn Radio", "http", "implemented"),
    ("xdevel_casterx", "Xdevel CasterX", "http", "planned"),
    ("xperi_hd_radio_artist_experience", "Xperi HD Radio Artist Experience", "http", "planned"),
    ("xperi_hd_radio_psd", "Xperi HD Radio PSD", "http", "planned"),
    ("xperi_ibiquity_hd_radio", "Xperi/iBiquity HD Radio", "http", "planned"),
)

_RDS_PROFILES = (
    ("2wcom_c02_rds", "2wcom C02 RDS Encoder", "tcp", "implemented"),
    ("aev_evo_rds", "AEV Evo RDS Encoder (SNMP)", "tcp", "planned"),
    ("audemat_fmb80_fmb50", "Audemat FMB80 & FMB50", "udp", "implemented"),
    ("audessence_rds", "Audessence RDS Encoder", "tcp", "planned"),
    ("breakawayone_rds", "BreakawayOne RDS Encoder", "tcp", "implemented"),
    ("custom_rds_ascii", "Custom RDS ASCII Output", "tcp", "planned"),
    ("deva_smartgen_rds", "Deva SmartGen RDS Encoders", "tcp", "planned"),
    ("ecreso_rds", "Ecreso RDS Encoder", "tcp", "planned"),
    ("inovonics_rds", "Inovonics RDS Encoder", "tcp", "planned"),
    ("nautel_rds", "Nautel RDS Encoder", "tcp", "planned"),
    ("orban_optimod", "Orban Optimod", "tcp", "implemented"),
    ("omnia9_rds", "Omnia 9 RDS", "tcp", "planned"),
    ("omnia9sg", "Omnia 9sg RDS", "tcp", "planned"),
    ("omnia9xe", "Omnia 9XE RDS", "tcp", "planned"),
    ("omnia7", "Omnia 7 RDS", "tcp", "planned"),
    ("omnia_forza", "Omnia Forza RDS", "tcp", "planned"),
    ("omnia_for_nautel", "Omnia for Nautel RDS", "tcp", "planned"),
    ("solidyne", "Solidyne RDS", "tcp", "planned"),
    ("pira_rds", "Pira RDS Encoders", "tcp", "planned"),
    ("thimeo_stereotool_rds", "Thimeo StereoTool RDS Encoder", "tcp", "planned"),
    ("uecp_rds_encoders", "UECP RDS Encoders", "tcp", "implemented"),
)

def _build_profiles(rows: tuple[tuple[str, str, str, AdapterStatus], ...], section: Literal["outputs", "rds_outputs"]) -> dict[str, OutputProfile]:
    return {
        profile_id: OutputProfile(profile_id, label, transport, status, section)
        for profile_id, label, transport, status in rows
    }

OUTPUT_PROFILES = _build_profiles(_GENERAL_PROFILES, "outputs")
RDS_OUTPUT_PROFILES = _build_profiles(_RDS_PROFILES, "rds_outputs")

OUTPUT_PROFILE_TYPES = frozenset(OUTPUT_PROFILES)
RDS_OUTPUT_PROFILE_TYPES = frozenset(RDS_OUTPUT_PROFILES)

# Guard the section boundary at import time: an RDS profile can never become
# a general output by accident through a future registry edit.
if OUTPUT_PROFILE_TYPES & RDS_OUTPUT_PROFILE_TYPES:
    raise RuntimeError("RDS output profiles must remain separate from Output Systems.")
