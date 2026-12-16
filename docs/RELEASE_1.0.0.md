# Radio Metadata 1.0.0 Release Plan

## Release objective

Deliver a dependable, independently implemented radio metadata platform for radio stations using two distinct workflows:

1. **FM broadcast RDS/RBDS** — manage station RDS data and send it to documented, tested FM RDS encoders.
2. **Internet radio metadata** — collect now-playing data and deliver supported metadata to streaming servers and other documented destinations.

Both workflows share a normalized metadata model, but their output protocols, configuration, scheduling, and delivery status remain separate. Radio Metadata does not generate FM audio, replace a transmitter, or schedule audio playout.

The target is a genuinely usable **1.0.0 stable release**, not a feature-list or visual-only release. Until every required gate is passed, the application remains on a pre-release version.

## Release track and version policy

- Development: `1.0.0-alpha.N`
- Feature-complete stabilization: `1.0.0-beta.N`
- Release verification: `1.0.0-rc.N`
- Stable: `1.0.0`, only after all mandatory gates pass.

The current application version is **1.0.0-alpha.4**. Do not bump to beta or stable simply because a roadmap feature has been added. A beta requires feature completeness for the agreed 1.0.0 scope; an RC requires the full release candidate test matrix to pass.

Semantic versioning defines the public API and compatibility expectations after 1.0.0: https://semver.org/spec/v2.0.0.html.

## Alpha.4 development focus

`1.0.0-alpha.4` concentrates on dashboard and input/output reliability before expanding the connector catalogue.

- [ ] Verify configuration create, edit, reload, and delete flows across Inputs and Outputs.
- [ ] Verify per-destination output push intervals (1–300 seconds), including independent intervals for separate destinations.
- [ ] Verify automatic output flushing, cooldown handling, and delivery-log success/failure records.
- [ ] Verify Discord embed fields, website URL, and optional timestamp survive save/reload and are used in webhook delivery.
- [ ] Audit dashboard navigation, route consistency, and actionable validation errors.
- [ ] Add regression tests for persistence, API validation, and automatic output dispatch; keep RDS Outputs isolated from general Output Systems.
- [ ] Run the full CI suite and review the installer/updater compatibility without deploying to a production server.



## Non-negotiable product requirements

- Free to use: no trial period, license key, activation, online license check, expiry, subscription, or license-based feature restriction.
- No station-specific defaults, sample station identities, branded URLs, or hardcoded station assumptions.
- Station owners control their own configuration and credentials.
- FM RDS/RBDS and internet-radio metadata remain distinct output pipelines.
- Implement integrations independently using documented protocols and interfaces. Do not copy MetaRadio or other vendors' proprietary code.
- Never claim universal encoder, playout, server, OS, or hardware compatibility. Publish only verified compatibility.
- No UI control or documentation may imply that a preview, placeholder, or raw transport is a working live integration.

## Current baseline

The repository currently identifies itself as **1.0.0-alpha.2**. The following are present in the alpha baseline:

- FastAPI dashboard and JSON API with SQLite persistence.
- Configurable AzuraCast metadata input and background polling.
- HTTP GET/POST metadata outputs, test sends, and delivery logs.
- Song history and station status.
- RDS/RBDS profile CRUD, validation, and preview. This is configuration groundwork, not live RDS transmission.
- Raw TCP, UDP, and optional serial byte-transport primitives. These are not complete encoder protocols.
- Generic timed metadata override prototype. It currently targets the existing HTTP output path; it is not a complete RDS RadioText/PS scheduler or a complete streaming-server scheduler.
- Per-field metadata merge engine with explicit persisted source groups, per-field priorities, fallbacks, API, dashboard controls, preview, and live dispatch integration. Unavailable-source failover and overlapping-profile behavior still need hardening.
- Data Rules with persistence, API, dashboard create/edit/list/delete, sample-metadata preview, deterministic transformations and filters, and live dispatch application. Advanced mapping/conditional features and broader integration coverage remain outstanding.
- Input Scheduling with persistent weekly windows, IANA time zones, overnight windows, priority-based online-source failover, CRUD/preview API, dashboard controls, and live metadata source selection. Date-specific/holiday exceptions and expanded integration coverage remain future work.
- Linux installer, systemd service, terminal operation scripts, and dashboard updater helper.

Passing unit tests do not establish hardware, installer, platform, or production readiness. See the feature-parity roadmap for the detailed status of each module.

## Mandatory 1.0.0 release gates

### 1. Product completeness and user experience

- [ ] Every visible navigation item performs its advertised function or is clearly identified as unavailable; remove dead-end placeholder pages.
- [ ] First-run setup starts empty and explains how to add inputs, stations, and outputs.
- [ ] Multiple stations and multiple independent inputs can be configured without station-specific assumptions.
- [ ] Station identity, source grouping, per-field merge priority, fallback, and provenance are clear and deterministic.
- [x] Data Rules can be created, edited, ordered, preview-tested, enabled/disabled, and scoped to a station or all stations.
- [x] Initial Input Scheduling supports weekly windows, IANA time zones, priority, and online-source failover; date exceptions and broader integration tests remain.
- [x] Input Scheduling supports explicit included/excluded calendar dates, including holiday skips and extra active dates; API failure-path tests and end-to-end verification remain.
- [ ] Manual overrides and scheduled messages work independently for RDS/RBDS and internet metadata, restore live data correctly, and never imply audio playout control.
- [ ] Artwork policies, cache behavior, fallback, and URL validation are implemented or explicitly excluded from 1.0.0 scope.
- [ ] UI state, validation errors, connection state, and delivery failures are understandable and accessible.

### 2. Internet-radio metadata workflow

- [ ] At least one input integration is production-ready and covered by integration tests; AzuraCast is the initial target.
- [ ] At least one output integration is production-ready and covered by integration tests.
- [ ] Define and document supported streaming-server metadata APIs and their version/compatibility constraints.
- [ ] Verify metadata field mapping, artwork, encoding, update timing, duplicate suppression, timeout, retry/backoff, and recovery.
- [ ] Verify output credentials and secrets are stored safely and never exposed in logs or API responses.
- [ ] Verify station-specific delivery routing and per-destination status reporting.
- [ ] Test against a real supported streaming-server instance, not only mocks.

### 3. FM RDS/RBDS workflow

- [ ] Complete RDS/RBDS message builders for the 1.0.0-supported feature set, including regional PI/PTY validation, PS, RadioText, and agreed flags/fields.
- [ ] Implement RT+ only if its tagging and group encoding are complete and independently verified; otherwise clearly defer it.
- [ ] Implement documented encoder protocol framing (including UECP only where supported by the chosen adapter) with published test vectors.
- [ ] Implement configurable encoder adapters over the required transport(s), with connection status, acknowledgements where the protocol provides them, timeout, retry, and error reporting.
- [ ] Keep encoder-specific capabilities explicit; do not send unsupported groups or fields.
- [ ] Test each advertised encoder model and firmware against actual hardware where available.
- [ ] Publish a tested encoder compatibility matrix and setup instructions.
- [ ] Clearly distinguish offline profile preview from live encoder transmission.

### 4. Metadata, scheduling, and automation

- [ ] Define a stable normalized metadata schema and document field meaning, null/empty handling, character encoding, and timestamps.
- [ ] Complete merge grouping and failover semantics, including unavailable sources and overlapping station profiles.
- [ ] Complete Input Scheduling with explicit time-zone and daylight-saving behavior, including overnight schedules.
- [ ] Complete message scheduling and manual override behavior for each output family, with predictable precedence and restoration.
- [ ] Add and test documented playout/automation integrations. StationPlaylist is a target only after its supported interface is verified.
- [ ] Ensure schedule transitions and source changes do not produce duplicate or stale output.

### 5. Reliability, security, and data safety

- [ ] Add explicit database schema migrations and tests for upgrades from every supported alpha/beta database version.
- [ ] Test backup and restore, including configuration, schedules, profiles, history, and logs.
- [ ] Test uninstall data preservation and explicit purge behavior.
- [ ] Add authentication and session/security protections before recommending network exposure; document a trusted-LAN deployment until then.
- [ ] Validate outbound URLs, redirect behavior, private-network access policy, request size, timeouts, and template rendering.
- [ ] Protect credentials/secrets at rest and redact them from logs, errors, and API output.
- [ ] Add safe error handling, bounded retries, and clear health reporting.
- [ ] Review updater privileges, rollback behavior, and update integrity.

### 6. Installation and supported platforms

- [ ] Verify clean installation, upgrade, restart, status, logs, version, uninstall, and data preservation on a clean Linux system.
- [ ] Verify Ubuntu Server 24.04 x86_64 and ARM64; verify Raspberry Pi 5/ARM64 on actual hardware before listing it as tested.
- [ ] Verify dependency installation, service permissions, persistent paths, and operation after reboot.
- [ ] Verify dashboard updater success and failure/rollback paths.
- [ ] Document minimum requirements, supported platforms, ports, service account, storage locations, and troubleshooting.
- [ ] Keep terminal commands and dashboard operations consistent.

### 7. Quality and release process

- [ ] Automated unit tests pass.
- [ ] API tests cover success, validation, authorization, persistence, and failure cases.
- [ ] Integration tests cover actual supported input/output protocol behavior.
- [ ] RDS protocol tests use independent test vectors; hardware tests are recorded separately.
- [ ] Installer, updater, migration, backup/restore, and uninstall tests pass.
- [ ] JavaScript/UI checks and documentation checks pass.
- [ ] No open release-blocking defects or known data-loss/security issues.
- [ ] Freeze feature scope for RC; fix defects only unless a release blocker requires a documented scope change.
- [ ] Test an RC on clean installations and an upgraded installation.
- [ ] Publish immutable tag `v1.0.0`, release notes, supported compatibility matrices, known limitations, and upgrade instructions.

## Work sequence

1. **Stabilize the current alpha foundation:** reconcile documentation with implemented code, remove dead navigation, and add API tests for merge and Data Rules.
2. **Input Scheduling hardening:** add date/holiday exceptions, API failure-path coverage, and end-to-end testing for schedule transitions and failover.
3. **Complete overrides and message scheduling:** separate RDS text/PS scheduling from internet now-playing overrides and test precedence/restoration.
4. **Internet integrations:** harden AzuraCast input and HTTP output, then add supported streaming-server adapters and real-instance integration tests.
5. **FM RDS/RBDS protocol layer:** implement message builders and protocol framing with test vectors before live encoder adapters.
6. **Encoder adapters and hardware verification:** document supported models/firmware and test actual hardware.
7. **Automation and artwork:** add documented playout integrations, artwork caching/policies, and fallback behavior.
8. **Security and operations:** authentication, migrations, backup/restore, updater hardening, and install/platform matrix.
9. **Feature freeze and release verification:** beta, RC, regression testing, documentation, and stable tag.

## Release status tracking

Update this section whenever a milestone lands. Mark an item complete only when its acceptance tests and documentation are present.

| Area | Current status | 1.0.0 blocker? |
|---|---|---|
| AzuraCast input | Alpha implementation; needs production integration verification | Yes |
| HTTP GET/POST outputs | Alpha implementation; needs real destination integration tests and reliability review | Yes |
| Metadata history and delivery logs | Baseline implemented; needs failure/retention tests | Yes |
| Metadata merge | Explicit source-group persistence/API/UI, field priorities, fallbacks, preview, dispatch, and API/migration tests implemented; failover and overlapping-profile behavior remain | Yes |
| Data Rules | Persistence/API/UI create-edit-delete, sample preview, live transforms/filters, and API tests implemented; advanced conditions and integration coverage remain | Yes |
| Input Scheduling | Weekly recurring schedules, time zones, overnight windows, included/excluded dates, priority failover, API/UI, and live source selection implemented; expanded integration tests remain | Yes |
| Message scheduling | Generic HTTP metadata override prototype only | Yes |
| RDS/RBDS profiles | CRUD, validation, and preview only | Yes |
| RDS transports | Raw TCP/UDP/serial primitives only | Yes |
| RDS message builders and UECP | Not implemented | Yes |
| Live encoder dispatch | Not implemented | Yes |
| Encoder hardware compatibility | Not verified | Yes |
| StationPlaylist/other automation | Not implemented | Yes |
| Artwork library/cache | Not implemented | Scope decision required |
| Authentication | Not implemented | Yes before network exposure |
| Migrations and backup/restore | Incomplete | Yes |
| Installer/updater/platform matrix | Scripts exist; full clean-install/upgrade/rollback matrix not verified | Yes |
| CI | Unit-test workflow has passed for the latest Data Rules baseline; full release matrix is not complete | Yes |

## Stable-release decision

Radio Metadata may be called **1.0.0** only when every mandatory release gate is either completed or explicitly removed from 1.0.0 scope with matching product/UI/documentation changes. Hardware and platform support claims require real verification. A successful CI run alone is not a release certification.
