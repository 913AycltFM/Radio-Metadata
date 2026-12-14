# Profile Compatibility Audit

**Release track:** 1.0.0-alpha.3  
**Working branch:** main  
**Initial audit baseline:** main after PR #5 merge (`dc46f96`)

This document tracks profile-by-profile compatibility work. A profile being present in a dropdown or accepted by the API does not, by itself, mean its vendor protocol is implemented or that a real device has been tested.

## Current registry and UI parity

| Area | Backend profiles | UI profiles | Result |
|---|---:|---:|---|
| Input Systems | 58 | 58 | Exact match |
| General Output Systems | 46 | 46 | Exact match |
| RDS Outputs | 21 | Dedicated RDS section | Separate from General Output Systems |

The parity check compared the backend `InputCreate.input_type` literal values and output registry IDs against the corresponding HTML select option values in `static/app.js`. No missing or extra options were found. The RDS IDs were also checked against the General Output selector; none were present there.

## Delivery implementation status

### General Output Systems

The registry currently labels profiles as:

- **14 specialized implementations** — dedicated output adapter or explicit delivery handler.
- **8 generic transports** — use the configurable HTTP, TCP/UDP, file/FTP, Icecast, or SHOUTcast delivery path. These are generic transport capabilities, not native vendor integrations.
- **24 planned integrations** — selectable for configuration visibility, but delivery must fail closed and must not claim success.

### RDS Outputs

- **5 implemented driver registrations:** UECP, 2wcom C02, Audemat FMB50/FMB80, BreakawayOne, and Orban Optimod.
- **16 planned profiles:** these must remain clearly marked as not implemented and must not send data through an unrelated fallback driver.

The five registered RDS drivers have automated coverage, but physical encoder and firmware compatibility remains unverified until tested against hardware.

## Audit gates

A profile is considered verified only after the applicable checks below are complete:

1. **Registry/API:** profile ID, validation, persistence, and section ownership are correct.
2. **UI:** the profile is selectable, its correct fields appear, saved settings reload, and invalid settings show actionable errors.
3. **Runtime:** the correct handler is selected, configuration is validated, and metadata is transformed to the expected vendor format.
4. **Failure behavior:** offline destinations, bad credentials, malformed payloads, timeouts, and unsupported transports report failure without false success.
5. **Automated tests:** unit and integration tests cover success and failure paths.
6. **Live verification:** a real vendor service, automation system, or encoder confirms receipt. This is tracked separately from CI.

## Work status

- [x] Input backend-to-UI profile parity (58/58).
- [x] General output backend-to-UI profile parity (46/46).
- [x] RDS profiles remain separate from General Output Systems (21/21).
- [ ] Audit every input profile's configuration fields, parser/handler, worker lifecycle, and error paths.
- [x] Inventory all 58 input types by ingestion mode: 40 polling and 18 push/listener-based; WideOrbit supports both file polling and TCP push.
- [x] Add a fail-closed guard and regression test for unknown or stale input connector types.
- [x] Add a fail-closed guard and regression test for unknown named General Output profiles while preserving generic transport-only delivery.
- [ ] Audit every general output profile's adapter or generic transport, payload, and failure handling.
- [ ] Audit every RDS driver's protocol, transport restrictions, and failure handling.
- [x] Add regression coverage that all 24 planned general outputs fail closed without sending data.
- [x] Add regression coverage that all 16 planned RDS profiles fail closed without invoking a transport.
- [ ] Add or strengthen automated regression tests for remaining uncovered success, configuration, and failure paths.
- [ ] Perform live integration tests where access to the corresponding system or hardware is available.

## Latest CI result

GitHub Actions Tests workflow for commit `dc3eebb` (run ID `49399237374`) on `main` passed: **801 tests passed**, including the dashboard JavaScript syntax check. Three new RDS regression tests verify that BreakawayOne network connection errors and Audemat UDP transport errors are recorded as failed deliveries, and concurrent UECP dispatches to one encoder are serialized with ordered sequence numbers. The concurrency test passed in workflow run `49399479347`. The preceding RDS regression tests verify BreakawayOne HTTP 503 failure reporting and that failed UECP sends do not advance the sequence number, preserving the same sequence for retry. The preceding API regression tests verify that RDS TCP, UDP, and serial connection checks do not send encoder data, and that a missing RDS output returns HTTP 404. The preceding 792-test run (`49397594547`) passed RDS interface/transport validation: invalid Audemat Ethernet/USB and TCP/UDP pairings, BreakawayOne serial rejection, UECP Ethernet/serial mismatch rejection, and built-in interface endpoint requirements. The dashboard now displays the configured transport accurately and clarifies that “Built-in interface” is a configured transport selection, not automatic hardware detection or a native built-in encoder driver. Earlier regressions verify BreakawayOne FM-core persistence across create, update, list, and reload, including migration defaults for existing records; BreakawayOne HTTP 403 failure reporting; Audemat FMB ASCII metadata dispatch over serial; UECP framing and dispatch; 2wcom UECP dispatch; missing-title rejection; planned profiles failing closed; and TCP/UDP/serial transport behavior. Other regressions cover malformed NPR Cadence episode time objects; invalid and overflowing ports for generic TCP/UDP and specialized FTP, TundraCast, and Pathfinder Core paths; Pathfinder Core SapV2 mocked login and Memory Slot acknowledgment; and Icecast/SHOUTcast delivery-response checks. CI confirms automated behavior only; live vendor services, Pathfinder Core hardware, and physical encoder/firmware compatibility remain outstanding.
## Important reporting rule

Do not describe a selectable or generic profile as a completed native integration. Do not describe CI success as proof of real-world vendor or hardware compatibility. Keep RDS profiles, settings, and drivers exclusively in the dedicated RDS Outputs area.
