# Radio Metadata

**by 91.3 Ayclt FM**

## Project website

A public-facing project website is available in the `website/` directory and is deployed through GitHub Pages by the `.github/workflows/deploy-website.yml` workflow. To enable publishing, open **Repository Settings → Pages → Build and deployment → Source** and select **GitHub Actions**. The deployment workflow then publishes the site at:

- https://913aycltfm.github.io/Radio-Metadata/

The website is a public project overview and does not expose or replace the private Radio Metadata management dashboard.


An independent, open-source radio metadata platform supporting **FM broadcast RDS/RBDS and internet radio metadata**. It receives now-playing information from playout, automation, and streaming systems; manages FM RDS data for compatible encoders; and distributes internet-radio metadata through supported streaming APIs and integrations. It does not generate FM audio or replace transmitter hardware.

**No licensing system:** no trials, license keys, activation, expiration, or license-based feature restrictions.

## Release status

**Development track: `1.0.0-alpha.4`**. This is a pre-release build, not the stable 1.0.0 release. See [the 1.0.0 release plan](docs/RELEASE_1.0.0.md) for required functionality, testing, and release gates.

## Product scope

Radio Metadata supports two distinct metadata delivery paths:

1. **FM broadcast RDS/RBDS:** manages station identity and RDS/RBDS profile data. The current alpha includes profile configuration, validation, preview, and an initial UECP PS/RadioText transmission path over TCP, UDP, and serial. Encoder-specific behavior and physical hardware verification remain outstanding.
2. **Internet radio:** manages now-playing metadata for online streams. The alpha includes configurable HTTP GET/POST, TCP/UDP, Icecast mount metadata, and SHOUTcast DNAS metadata outputs.

Playout and automation systems can provide metadata to either workflow. FM encoders and internet streaming servers use different protocols, so their output pipelines remain separate.

## Current capabilities

- FastAPI dashboard and JSON API.
- 51 input connector choices, with connector-specific setup and parsing documented below; configurations are stored persistently in SQLite.
- Configurable vendor integration profiles for Arrakis APEX, Dalet Galaxy, Genesys, iAutomate Radio, Live365, and Radio.Cloud using station-configured JSON/XML files, documented HTTP/HTTPS endpoints, or newline-delimited TCP JSON feeds; these are transport adapters and are not represented as verified native vendor protocols. See [vendor integration profiles](docs/VENDOR_PROFILES.md).
- Configurable BreakawayCD MQTT JSON subscription with broker, exact topic, TLS, QoS, optional credentials, and nested JSON field mapping; the vendor's exact topic/payload schema remains station-configured until verified against a real installation.
- Dedicated PlayoutONE Pro MetaRadio TCP/XML push listener with configurable port and XML field mapping; see [PlayoutONE Pro integration](docs/PLAYOUTONE_PRO.md).
- Dedicated Spinitron v2 API polling input for recent spins using station-scoped Bearer authentication; see [Spinitron integration](docs/SPINITRON.md).
- Dedicated MegaSeg JSON-over-TCP metadata listener for MegaSeg 6.3+ with a configurable port and authenticated payloads; see [MegaSeg integration](docs/MEGASEG.md).
- Dedicated Myriad OCP Pro TCP/IP XML receiver using the MetaRadioNow OCP template, alongside Myriad Playout Billboard XML file polling; see [Myriad OCP integration](docs/MYRIAD_OCP.md).
- Background polling, current now-playing metadata, DJ status, listener count, and next track.
- Automatic SQLite song-history capture when an observed track changes.
- Input enable/disable, edit, and delete controls.
- Test an AzuraCast connection from the input form before saving; the test does not create an input or add a song-history entry.
- Configurable HTTP GET/POST, TCP socket, UDP datagram, Icecast, SHOUTcast DNAS, Live365 text-file, and NPR Cadence Add to Playlist output destinations, persisted in SQLite.
- Icecast metadata updates through `/admin/metadata` with HTTP authentication and a selected mountpoint.
- SHOUTcast metadata updates through `admin.cgi` with a selected stream ID; the DNAS API requires the admin password as a query parameter.
- Automatic output delivery on observed track changes and manual test sends.
- Persistent output delivery logs.
- Metadata placeholders for artist, title, album, artwork, station, duration, and observed time.
- Automatic missing-artwork lookup through the public iTunes Search API, with exact-match validation and persistent positive/negative caching; see [automatic artwork lookup](docs/AUTOMATIC_ARTWORK.md).
- Linux systemd installer and persistent database storage.
- RDS/RBDS profile CRUD, validation, and preview, plus initial UECP PS/RadioText transmission over TCP, UDP, and optional serial transport; this is not yet a claim of support for every encoder or firmware.
- Raw TCP, UDP, and optional serial byte-transport primitives, with initial UECP framing and dispatch; model-specific hardware verification remains outstanding.
- Generic timed metadata override prototype for the current HTTP output path.
- Initial metadata merge profiles, per-field source priorities, preview, and live dispatch integration.
- Data Rules with persistence, API, baseline dashboard create/list/delete, deterministic transformations/filters, and live dispatch application.
- Weekly Input Scheduling with IANA time zones, overnight windows, included/excluded calendar dates, priority ordering, online-source failover, and live metadata source selection.
- Terminal operation commands and a dashboard updater workflow.

These are alpha capabilities. See the release plan for the verification still required before 1.0.0.

## Requirements

- Ubuntu Server 24.04 or another modern Linux distribution.
- Python 3.12 recommended.
- Git.
- Network access to whichever metadata source you configure.

## Install on Linux

Clone the [radio-metadata GitHub repository](https://github.com/913AycltFM/radio-metadata.git), then run these commands:

```bash
git clone https://github.com/913AycltFM/radio-metadata.git
cd radio-metadata
sudo bash install.sh
```

The installer creates the `radiometa` service account, Python virtual environment, systemd service, and persistent database directory at `/var/lib/radio-metadata`.

**Fresh-install note:** the installer keeps the `radiometa` account's home directory separate from `/opt/radio-metadata`. It also recognizes and removes only the three default shell startup files left in the application directory by older versions of the installer. If other unexpected files are present, it stops rather than overwriting them.
The installer configures Nginx to serve the dashboard at `http://SERVER-IP` on standard port **80**. The FastAPI/Uvicorn process listens only on `127.0.0.1` at its internal application port; users do not need to enter `:8000`.

### Optional free HTTPS (Let's Encrypt)

Nginx is installed and configured automatically as the public reverse proxy on port **80**. To enable port **443** with a free Let's Encrypt certificate, during an interactive install answer **yes** when asked to configure HTTPS, then enter a public DNS name (for example, `metadata.example.com`) and an email address.

For an unattended install, provide the domain and email as environment variables:

```bash
sudo env RADIO_METADATA_DOMAIN=metadata.example.com LETSENCRYPT_EMAIL=admin@example.com bash install.sh
```

The domain must already resolve to this server, and inbound TCP ports **80 and 443** must be reachable. The installer configures Uvicorn to listen only on localhost behind Nginx, obtains the certificate, redirects HTTP to HTTPS, enables Certbot's renewal timer, and reloads Nginx after certificate renewal. If certificate issuance fails, check DNS/firewall settings and retry:

```bash
sudo certbot --nginx -d metadata.example.com
```

HTTPS requires a public DNS domain name; do not enter a bare IP address. If HTTPS is not enabled, the dashboard remains available over HTTP on port 80. Uvicorn remains bound to localhost behind Nginx in either case. Radio Metadata includes a one-time administrator setup flow and private administrator sign-in for the dashboard and management API. HTTPS encrypts the connection in transit; use it whenever credentials or station configuration cross an untrusted network. Configured incoming webhook routes are integration endpoints and should be protected by network controls or an authenticated reverse proxy when exposed beyond a trusted network.

## Input connectors

The dashboard accepts **58 input profile types**: 51 dedicated connector choices listed below, plus six configurable vendor-profile types and one legacy generic vendor-profile selector.

1. **ACRCloud** — music fingerprinting from captured audio.
2. **AerOn Studio** — configurable XML OnAir export file.
3. **AxelTech DJ Pro** — configurable XML OnAir metadata file; see [AxelTech DJ Pro setup](docs/AXELTECH_DJ_PRO.md).
4. **AzuraCast** — API polling.
5. **BE AudioVault** — CurrentEvent TCP receiver.
6. **BreakawayCD** — configurable MQTT JSON subscription; exact vendor topic and payload mapping remain installation-specific. See [BreakawayCD integration](docs/BREAKAWAYCD.md).
7. **BSI OpX** — XML PAD file export; direct IP push remains pending protocol verification.
8. **BSI Simian Pro 2.3** — Dynamic HTML `MetaNow` XML file.
9. **Dalet 5.1e (Update 22)** — configurable XML file input.
10. **DJB Radio** — `nowplay` or `titlegyor` text-file input.
11. **ENCO DAD / PADapult** — Playback State XML file.
12. **Generic TCP JSON** — newline-delimited JSON polling.
13. **Generic HTTP/HTTPS** — configurable JSON/XML API polling, authentication, headers, and field mapping.
14. **HTTP webhook** — incoming metadata push.
15. **Icecast** — status JSON polling.
16. **iMediaTouch (OMT)** — PlayList XML file.
17. **Jazler RadioStar 2 / SOHO** — `NowOnAir.xml` file.
18. **Local JSON / XML file** — generic file polling.
19. **mAirList** — authenticated HTTP logging push; see [mAirList setup](docs/MAIRLIST_HTTP_LOGGING.md).
20. **MegaSeg** — authenticated HTTP GET/POST and JSON-over-TCP metadata input (MegaSeg 6.3+).
21. **Myriad OCP Pro** — MetaRadioNow XML over TCP push.
22. **Myriad Playout Billboard** — XML file polling.
23. **NextKast OnAir** — HTTP metadata receiver.
24. **NowPlaying2** — current-track JSON file from the Now Playing desktop app; editable JSON field mapping. See [NowPlaying2 integration](docs/NOWPLAYING2.md).
25. **NPR Composer 2 (retired)** — legacy widget API retained for existing station widgets only; not a current NPR service or a Cadence integration.
26. **NPR PRSS MetaPub** — National RadioDNS Program Information XML feed.
27. **OmniPlayer** — configurable Now Playing XML file.
28. **OpenWeather** — current weather API.
29. **OtsAV Radio** — daily CSV/TXT play logs.
30. **PlayIt Live** — Now Playing text file.
31. **PlayoutONE Pro** — MetaRadio TCP/XML push.
32. **PlayoutONE Standard (free)** — Monitor Text File output.
33. **ProppFrexx OnAir** — event-driven text-file export using EXEC_WRITE_FILE.
34. **RadioBOSS** — authenticated HTTP metadata notifications.
35. **RadioDJ** — Now Playing Info plugin text-file export; Web Export and TCP/XML modes are documented as future compatibility extensions. See [RadioDJ setup](docs/RADIODJ.md).
36. **RCS NexGen** — configurable XML over a dedicated TCP listener, plus Generic File XML fallback; HTTP Export and Standard TCP modes remain future work. See [RCS NexGen setup](docs/RCS_NEXGEN.md).
37. **RCS Zetta Lite** — XML over a dedicated TCP listener.
38. **Rivendell** — native Program Associated Data (PAD) JSON feed over TCP, with automatic reconnection.
39. **RSS / Atom** — RSS 2.0, RSS 1.0/RDF, and Atom feed polling; newest dated entry selection, author fallback, and enclosure/media artwork extraction. See [RSS / Atom setup](docs/RSS_ATOM.md).
40. **SAM Broadcaster PRO** — XML file from SAM's HTML Output / Now Playing. See [SAM Broadcaster setup](docs/SAM_BROADCASTER.md).
41. **Scott Studio SS32** — Type-E XML now-playing over a dedicated TCP listener.
42. **Smarts Broadcast Systems Skylla** — XML now-playing push over TCP; field paths require a real sample. See [Skylla integration](docs/SKYLLA.md).
43. **Spinitron v2** — API polling for recent spins using station-scoped Bearer authentication.
44. **StationPlaylist Studio** — XML file input.
45. **VirtualDJ** — latest played-track entry from Track History M3U; history-delay based, not deck-aware live output.
46. **WideOrbit Radio Automation** — Start Play XML via file polling or TCP push, with optional Stack Change upcoming-track data.
47. **WestwoodOne Satellite** — configurable UDP listener supporting DPS= text with a station-defined regex or delimited/CSV packets with configurable separator and column mapping; live receiver packet verification remains outstanding. See [WestwoodOne integration](docs/WESTWOODONE.md).
48. **Xdevel X-Automation** — configurable Xuploader TCP/UDP text input; TCP supports selectable framing and UDP accepts one record per datagram, with configurable Artist–Title separator. Live transport/framing verification remains outstanding. See [Xdevel integration](docs/XDEVEL_XAUTOMATION.md).
49. **ZaraRadio 1.6.2** — `CurrentSong.txt` polling with ID3 or filename-based artist/title parsing.
50. **Zeno.FM** — live now-playing metadata through Zeno's Server-Sent Events subscription API.
51. **Zenon Media** — Nowplaying Playlist Export using authenticated XML Web POST with configurable item and field paths.

The six configurable vendor-profile types are **Arrakis APEX, Dalet Galaxy, Genesys, iAutomate Radio, Live365, and Radio.Cloud**. They use station-configured file, HTTP/HTTPS, or TCP transports with field mapping; they are not native vendor-specific protocol implementations. The dashboard also retains a **Legacy vendor profile** selector for existing configurations. These seven profile types bring the accepted total to 58.

Connector availability means the application contains an input implementation; it does **not** imply vendor certification or live interoperability testing. Where live vendor testing has not been performed, automated tests use representative fixtures and the setup guide describes the expected input format. File-based inputs must be readable by the Radio Metadata service account; for Windows playout systems feeding a Linux server, this commonly requires a shared folder mounted on the server.

Dedicated setup guides:

- [BreakawayCD](docs/BREAKAWAYCD.md) — configurable MQTT JSON subscription; vendor topic/payload mapping requires installation-specific values.
- [Dalet Galaxy](docs/DALET_GALAXY.md) — WebService3 research; waiting for a documented current-on-air interface.
- [BSI OpX](docs/BSI_OPX.md) — XML PAD file export, with configurable XML field mapping; direct IP push is pending protocol verification.
- [Smarts Broadcast Systems Skylla](docs/SKYLLA.md) — native XML now-playing over TCP; field paths must be mapped from a real sample.
- [ACRCloud](docs/ACRCLOUD.md)
- [Icecast metadata input](docs/ICECAST_METADATA_INPUT.md) — status JSON polling for a selected active mountpoint.
- [iMediaTouch (OMT)](docs/IMEDIATOUCH_OMT.md) — On-Air PlayList XML file input and field reference.
- [Jazler RadioStar 2 and SOHO](docs/JAZLER_RADIOSTAR_SOHO.md) — NowOnAir.xml file input, setup, and category handling.
- [Local JSON / XML File](docs/LOCAL_JSON_XML_FILE_INPUT.md) — generic file polling, field mapping, permissions, and troubleshooting.
- [NPR Composer 2](docs/NPR_COMPOSER_2.md) — retired legacy input, retained for existing widgets only.\n- [NPR Cadence](docs/NPR_CADENCE.md) — initial Add to Playlist output; read-side input remains pending protocol verification.
- [MegaSeg](docs/MEGASEG.md) — authenticated HTTP and JSON-over-TCP input.
- [Myriad OCP](docs/MYRIAD_OCP.md) — OCP Pro TCP/IP XML template and Myriad Playout Billboard file input.
- [NPR PRSS MetaPub](docs/NPR_PRSS_METAPUB.md)
- [OmniPlayer](docs/OMNIPLAYER.md)
- [OpenWeather](docs/OPENWEATHER.md)
- [OtsAV Radio](docs/OTSAV_RADIO.md)
- [PlayIt Live](docs/PLAYIT_LIVE.md)
- [PlayoutONE Pro](docs/PLAYOUTONE_PRO.md)
- [PlayoutONE Standard](docs/PLAYOUTONE_STANDARD.md)
- [ProppFrexx OnAir](docs/PROPPFREXX_ONAIR.md)
- [RCS NexGen](docs/RCS_NEXGEN.md) — Generic File XML integration using NexGen's documented XML export.
- [RCS Zetta](docs/RCS_ZETTA.md) — dedicated Zetta Lite XML TCP push
- [Zeno.FM](docs/ZENO_FM.md) — live now-playing metadata through the Zeno.FM Server-Sent Events endpoint.
- [Zenon Media](docs/ZENON_MEDIA.md) — Nowplaying Playlist Export XML over authenticated Web POST receiver.
- [WestwoodOne Satellite](docs/WESTWOODONE.md) — UDP DPS= and delimited input with configurable packet parsing.
- [WideOrbit Radio Automation](docs/WIDEORBIT_RADIO_AUTOMATION.md) — Start Play XML file or TCP input, with optional Stack Change upcoming-track data.
- [Xdevel X-Automation](docs/XDEVEL_XAUTOMATION.md) — Xuploader TCP/UDP text input, configurable separator and TCP framing; live transport verification pending.
- [RadioBOSS](docs/RADIOBOSS.md) — authenticated HTTP now-playing notifications; Remote Control API polling is documented but not yet implemented.
- [Rivendell](docs/RIVENDELL.md) — native PAD JSON TCP feed, including standard and extended feed ports.
- [SAM Broadcaster PRO](docs/SAM_BROADCASTER.md) — SAM HTML Output XML template and file-based now-playing reader.
- [Scott Studio SS32](docs/SCOTT_STUDIO_SS32.md) — Type-E XML now-playing over TCP; SS32 connects to Radio Metadata.
- [BSI Simian Pro 2.3](docs/SIMIAN_PRO_23.md) — Dynamic HTML `MetaNow` XML file polling.
- [ZaraRadio 1.6.2](docs/ZARARADIO_1_6_2.md) — `CurrentSong.txt` file input, ID3 tags, and filename formats.
- [StationPlaylist Studio](docs/STATIONPLAYLIST_STUDIO.md)
- [VirtualDJ](docs/VIRTUALDJ.md) — Track History M3U file input and timing limitations.
- [AerOn Studio](docs/AERON_STUDIO.md) — native parser for AerOn's XML OnAir file export.

Generic HTTP, file, TCP, RSS/Atom, and Icecast inputs are configured directly in the dashboard.

**Genesys compatibility research:** Genesys appears in the MetaRadio and legacy CSRDS compatibility lists, but no Genesys radio-automation export specification or payload has been located. Do not confuse it with Genesys contact-center products. See [Genesys research](docs/GENESYS.md); a vendor setup guide or captured metadata sample is required before adding a native connector.

**Arrakis APEX compatibility research:** MetaRadio lists APEX as a supported input, but neither its March 2026 release note nor Arrakis's public APEX manual describes the external now-playing transport or payload. Arrakis's documented legacy XML/text formats apply to New~Wave, Digilink-Xtreme, and Digilink-HD; they must not be assumed to work with APEX. See [Arrakis APEX research](docs/ARRAKIS_APEX.md). APEX-specific instructions or a real output sample are required before adding a native connector.

**iAutomate Radio compatibility research:** MetaRadio's January 2019 release note confirms historical support for iAutomate Radio, but does not describe its transport, file format, API, authentication, or payload. Do not confuse this radio-automation product with unrelated IT-operations products also named iAutomate. See [iAutomate Radio research](docs/IAUTOMATE_RADIO.md); vendor setup instructions or a real sample/export are required before adding a native connector.\n\n**Radio.Cloud compatibility research:** Radio.Cloud is available in Radio Metadata through the configurable vendor-profile transport (file, HTTP/HTTPS, or TCP with field mapping). The publicly accessible vendor material located so far does not document a vendor-native metadata interface for a third-party receiver, so this profile must not be described as a native Radio.Cloud integration. A vendor setup guide or real sample feed is still required before adding a dedicated native connector; we will not guess at a private API.

**Xdevel X-Automation research:** Xdevel documents an Xautomation-to-Xuploader IP/port connection that sends Artist - Title metadata, but does not publish the TCP framing or raw payload format. The candidate TCP input is available, but vendor-specific framing and payload compatibility remain unverified until a representative capture or vendor specification is available. See [Xdevel X-Automation research](docs/XDEVEL_XAUTOMATION.md).

The input list is a subset of the broader MetaRadio compatibility catalogue supplied as the project's feature-parity reference. Other automation systems and syndication sources remain on the roadmap until their protocols are researched, implemented, and tested. Radio Metadata does not transmit RF or playout audio; metadata input compatibility is separate from encoder and streaming-output compatibility.

## Configure

The first-run configuration is station-neutral; no station is preconfigured. Sign in to the dashboard and add an input connector for each station or metadata source. Configure one or more destinations separately under **Outputs**. See [Input connectors](#input-connectors) for the current connector list and setup guides. A connector's presence in the application is not a claim of vendor certification or successful live testing. RDS/RBDS profiles can be configured and previewed; an initial UECP PS/RadioText transmission path is implemented, but physical encoder compatibility remains unverified.

- `GET /api/health` — application health and version.
- `GET /api/inputs` — list configured inputs.
- `POST /api/inputs` — create a supported input connector; connector-specific fields and modes are validated by the selected input type.
- `POST /api/inputs/test` — test a polling input without saving it.
- `PUT /api/inputs/{input_id}` — update an input.
- `DELETE /api/inputs/{input_id}` — delete an input.
- `GET /api/input-schedules` — list weekly input schedules.
- `POST /api/input-schedules` — create an input schedule.
- `PUT /api/input-schedules/{schedule_id}` — update an input schedule.
- `DELETE /api/input-schedules/{schedule_id}` — delete an input schedule.
- `GET /api/input-schedules/resolve/{station_id}` — preview the currently selected source and failover candidates.
- `GET /api/messages` — list scheduled station messages.
- `POST /api/messages` — create a scheduled metadata message.
- `PUT /api/messages/{message_id}` — update a scheduled message.
- `DELETE /api/messages/{message_id}` — remove a scheduled message.
- `GET /api/outputs` — list configured HTTP, TCP, UDP, Icecast, and SHOUTcast destinations (passwords are never returned).
- `POST /api/outputs` — add an HTTP, TCP, UDP, Icecast, or SHOUTcast destination.
- `PUT /api/outputs/{output_id}` — update a destination.
- `DELETE /api/outputs/{output_id}` — delete a destination.
- `POST /api/outputs/{output_id}/test` — send a test using current metadata or sample data.
- `GET /api/stations` — latest station metadata and connection status.
- `GET /api/logs` — recent output delivery attempts, filterable by output ID.
- `GET /api/history` — recent song history.

The API is evolving during alpha. Consult the source and release notes for the current schemas.

## Scheduled messages

The current Message Scheduler is an alpha prototype for timed metadata overrides on the HTTP output path. It is not audio playout scheduling and is not yet a complete RDS RadioText/PS or streaming-server scheduling implementation.

## Output compatibility

### Currently implemented output paths

Radio Metadata currently provides these output capabilities:

- **Generic HTTP GET/POST** — configurable URL, method, headers, authentication, and metadata payload templates.
- **Generic TCP** — sends a UTF-8 metadata payload over a TCP connection.
- **Generic UDP** — sends a UTF-8 metadata datagram.
- **Icecast** — mount-specific metadata updates through the Icecast `/admin/metadata` endpoint, subject to server and codec support.
- **SHOUTcast DNAS** — stream-specific metadata updates through the DNAS admin API.
- **FM RDS/RBDS via UECP** — initial station-bound PS and dynamic RadioText delivery over TCP, UDP, and serial transports. This is an initial implementation; broader RDS groups, encoder-specific behavior, and physical encoder/firmware verification remain outstanding.

The generic HTTP, TCP, UDP, Icecast, and SHOUTcast destinations can be configured in **Outputs**. Initial UECP RDS/RBDS PS and dynamic RadioText delivery is available through the station-bound encoder output path using TCP, UDP, or serial transport. Delivery attempts are logged. A successful local socket write or UDP handoff does not prove that a remote receiver processed the metadata. Icecast and SHOUTcast real-server interoperability testing remains part of release verification; UECP protocol tests do not constitute hardware certification.

### MetaRadio output compatibility targets

The following catalogue is preserved as the project's output feature-parity reference. **It is not a claim that every listed destination or device is currently implemented.** Each integration must be researched against a documented interface, implemented, and tested before it is advertised as supported.

**Web, CMS, and metadata services**
- MetaRadio WordPress Plugin
- Aiir CMS
- All In Media
- CBAA
- Cirrus
- DTS AutoStage
- Futuri
- Iono
- NPR Composer
- Pathfinder
- Radioplayer
- SecureNet
- Spinitron
- Streamguys
- Studiio
- Triton
- TundraCast
- TuneIn
- Xdevel

**RDS/RBDS encoders and broadcast metadata**
- UECP-compatible RDS encoders
- 2wcom
- AEV
- Audemat
- Audessence
- BreakawayOne
- Deva
- Ecreso
- Inovonics
- Pira
- Thimeo
- Nautel
- Omnia
- Orban
- Solidyne
- Custom ASCII encoder protocols
- Xperi / iBiquity HD Radio, Artist Experience, and PSD
- Fraunhofer DAB/DRM
- ODR-PadEnc / ITEL DAB
- Paneda DAB

**Streaming, network, and playout-facing outputs**
- BUTT
- Custom TCP/UDP
- Custom text files and FTP
- DreamEncoder
- HTTP GET/POST
- Icecast
- JSON/FTP
- Shoutcast
- SiriusXM
- StereoTool
- StreamS
- Telos
- Track History

This reference list is a development target, not a vendor certification statement. FM RDS/RBDS, HD Radio, DAB/DRM, streaming-server metadata, and third-party web services use different interfaces and must be implemented and verified separately. Radio Metadata does not transmit audio or RF.

## Metadata outputs

Open **Outputs** in the dashboard to add a destination. HTTP supports GET or POST; TCP writes one UTF-8 payload per connection; UDP sends one UTF-8 datagram. Icecast uses `/admin/metadata` with `mount`, `mode=updinfo`, and `song`, authenticated with HTTP Basic authentication; Radio Metadata parses the Icecast response and requires a positive metadata-update confirmation rather than treating every HTTP 200 as success. SHOUTcast uses `/admin.cgi?sid=...&mode=updinfo&song=...&pass=...`. Both server outputs retry transient connection failures and HTTP 429/5xx responses up to three attempts, while authentication/client errors are not retried. Keep server URLs and credentials private; SHOUTcast DNAS requires its password in the query string, so prefer HTTPS and review proxy/server access-log policies. Icecast metadata updating is mount-specific and is only supported by Icecast for legacy ICY codecs such as MP3 and AAC; Vorbis/Opus and other codecs may not accept this update method. Enabled destinations receive metadata automatically when the background poller observes a track change. Use **Send test** to send the current online track (or a sample payload if no station is online). TCP delivery confirms that the local socket write completed; UDP delivery confirms that the datagram was handed to the operating system, not that the receiver processed it.

Available template placeholders:

- `{artist}`, `{title}`, `{album}`
- `{artwork_url}`, `{station}`, `{duration}`, `{played_at}`

For HTTP GET requests, placeholders in the URL are URL-encoded. HTTP POST, TCP, and UDP support JSON, plain text, and form URL-encoded payload templates. JSON placeholders are escaped. Only configure destinations you trust; network outputs may point to private LAN services.

## Terminal commands

Run these commands from the repository directory:

```bash
./install
./update
./status
./restart
./logs
./version
./uninstall
```

- `./install` installs or refreshes the Linux service.
- `./update` updates the application using the installed updater helper.
- `./status` displays systemd service status.
- `./restart` restarts the service.
- `./logs` follows the service journal.
- `./version` displays the installed commit and application version.
- `./uninstall` removes the application but preserves the database and saved environment. `./uninstall --purge` explicitly deletes persistent data too.

The commands use `/opt/radio-metadata` for the installed application and `/var/lib/radio-metadata` for persistent data.

## Updating from the dashboard

Open **Settings → Application updates**, check for a newer commit, then select **Update now**. Existing installations must run the current installer once to install the restricted updater helper.

## Service operations

```bash
sudo systemctl status radio-metadata
sudo journalctl -u radio-metadata -f
sudo systemctl restart radio-metadata
```

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
python -m unittest discover -s tests -v
```

The SQLite database defaults to `data/radio-metadata.sqlite3` for development. Set `RADIO_METADATA_DB` to change its location.

## Documentation

- [1.0.0 Release Plan](docs/RELEASE_1.0.0.md)
- [Feature-parity implementation roadmap](docs/FEATURE_PARITY_ROADMAP.md)
- [RDS/RBDS support status](docs/RDS_RBDS_SUPPORT.md)
- [HTTP webhook input integration](docs/WEBHOOK_INPUTS.md)
- [Input Scheduling and date exceptions](docs/INPUT_SCHEDULING.md)

## Security

The dashboard and management API require the private administrator session created during one-time first-run setup. There is no public registration or general user-account system. Use HTTPS for remote access, restrict network exposure with firewall or reverse-proxy controls, and protect configured incoming webhook endpoints separately because they are integration routes rather than administrator-login pages. Keep credentials and destination URLs private.


## Sign-in and first-run setup

On first launch, open the application URL. Radio MetaData displays a one-time administrator setup page. Create the administrator username and a strong password (at least 12 characters). After setup, the dashboard and management API require a signed-in administrator session. Sessions use an HTTP-only, SameSite cookie and expire after 12 hours. Passwords are stored as salted PBKDF2-HMAC-SHA256 hashes. Incoming webhook endpoints remain accessible for configured integrations. Serve the application over HTTPS in production. The automated test workflow sets `RADIO_METADATA_TESTING=1` to exercise API tests without interactive sign-in; do not set this variable on a production server.


## Managing HTTPS from Settings

On Ubuntu/Debian installations, the **Settings → Let's Encrypt SSL** panel can request a free TLS certificate after the latest installer has been run. Enter the public domain name and a valid email address. The installer installs a root-owned HTTPS helper and grants the application account permission to run only that helper; the dashboard does not receive unrestricted root access.

Before enabling HTTPS:
- Create an A/AAAA DNS record pointing the chosen domain to this server.
- Allow inbound TCP ports 80 and 443 through the server firewall and cloud firewall.
- If a DNS proxy is enabled (for example, Cloudflare), temporarily use DNS-only mode while Let's Encrypt performs HTTP validation.
- The feature currently supports Ubuntu/Debian systems using apt, Nginx, and Certbot.

Certificate renewal is handled by the Certbot systemd timer. The Settings panel verifies the certificate and domain, displays expiry and renewal-timer status, and can configure or renew the certificate. Enabling HTTPS changes the app listener to localhost behind Nginx. The Nginx site is dedicated to Radio Metadata and removes any separate Nginx Basic Authentication prompt; the application's own private administrator login remains in place. Do not run the setup against a domain already serving another website on the same Nginx virtual host.
