# Radio suite architecture

Status: target architecture, 2026-12-19. Implement only the slices tracked in [roadmap](../ROADMAP.md) and [integration epic #43](https://github.com/theresiasnow/rigtop/issues/43). Existing APIs are authoritative until their contracts are updated; examples below describe proposed interfaces, not current runtime configuration.

## 1. Context and ownership

```mermaid
flowchart TD
    UI[Optional unified operator client]
    R[RigTop: station control]
    A[APRSTop: APRS messages and local GPS]
    M[MeshTop: mesh nodes and messaging]
    UI -->|HTTP / SSE| R
    UI -->|HTTP / SSE| A
    UI -->|HTTP / SSE| M
    R -->|APRS client| A
    A -->|trusted local fix / radio status| R
    M -->|explicit gateway adapter| A
    R --> H[Hamlib / wfview]
    H --> I[IC-705 / IC-7300]
    A --> K[Generic KISS transport]
    K --> D[Selected modem: Dire Wolf / Graywolf / external TNC]
    D -->|audio and PTT| I
    A --> S[APRS-IS]
    A --> G[Phone GPS / NMEA]
    M --> L[Meshtastic / additional mesh adapters]
```

| Owner | Owns | Must not own |
|---|---|---|
| RigTop | CAT executor, radio status/capabilities, station profiles, optional SDR and modem lifecycle | APRS or mesh protocol message state |
| APRSTop | APRS packet/message state, RF/IS routes, inbox/outbox, ACK/retries, own GPS selection, optional APRS beacons and observations | physical CAT session, mesh devices |
| MeshTop | Mesh runtime, devices, identities, nodes, telemetry, conversations, opted-in cross-network adapter | duplicated APRS implementation or CAT session |
| Optional suite client | Presentation, contacts/address book, explicit route selection, combined maps | independent modem, protocol state or hardware ownership |

APRSTop is strictly a headless HTTP/SSE service: the aprstop command runs the API, never a TUI; keep its dependency boundary test. RigTop is the initial APRS messaging client. A future unified RadioTop client is a separate app/package (React/TypeScript, optional Tauri, to be evaluated); do not introduce a second APRSTop terminal UI.

Every app works alone. Clients consume owner APIs; no cyclic Python imports or mandatory broker. Local storage stays with each owner. No separate GPSTop application: own-position selection is an APRSTop domain service. CW-Sense is independent.

## 2. Interfaces and runtime boundaries

Layers, inside each app: view/client → application service → domain model → transport/provider interface → adapter. Config is parsed at the edge, validated and injected. Blocking I/O runs off the UI thread; lifecycle is independent of TUI/headless. Adapters are selected by validated configuration, never by hard-coded executable names in domain code.

Use versioned localhost HTTP/JSON and SSE, based on the implemented [APRSTop v1 API](https://github.com/theresiasnow/aprstop/blob/main/docs/api.md). RigTop and MeshTop APIs are planned, not current.

| Interface | Owner | Proposed responsibility |
|---|---|---|
| Rig API | RigTop | discovery, capabilities, snapshot, radio/connection events; optional explicit authorized commands |
| APRS API | APRSTop | existing messages/routes/events; later local fix and beacon controls |
| Mesh API | MeshTop | nodes, telemetry, remote position observations, message history, events, explicit sends |
| Local fix provider | APRSTop | RigTop/rigctld-mediated GPS, iPhone GPS2IP/NMEA, manual fixed fallback |
| KISS endpoint | selected TNC | AX.25 frame receive/submit; separate from modem-specific diagnostics |

Read-only requests/events have no RF side effects. Authenticate API requests, bind loopback by default, keep secrets out of logs/git, and do not enable CORS by default. Remote use requires explicit opt-in and appropriate protected transport. Use bounded connection timeouts and reconnect; stale/unknown data is never displayed as live.

Message identity is namespaced by originating transport, not a bare callsign or node ID. Preserve stable id, source, destination, origin time, route and native delivery status. Events have per-service ids/revisions; snapshots + SSE reconnect/resync recover gaps. Idempotency references survive ambiguous client timeouts; replaying events must not enqueue new messages. No attempt to silently upgrade a protocol's delivery guarantees. Existing APRSTop sent means accepted/written by its transport, not necessarily decoded by the destination; KISS enqueue is not proof of on-air transmission. ACK is matched to the originating peer and message id. API changes are additive within a version or use a new version.

## 3. Modem abstraction and configuration

APRSTop RF uses a generic KISS transport. Dire Wolf and Graywolf are interchangeable **when their configured KISS endpoints support the required behavior**, as are external compatible TNCs. Validate against actual installed endpoints. Separate:

- Generic frame transport: connect/disconnect, receive, submit, health and explicit TX policy.
- Vendor lifecycle/diagnostics: optional RigTop launcher/status adapters (existing Dire Wolf launcher, possible Graywolf REST status adapter).
- Physical audio/PTT ownership: selected modem only; no competing CAT/audio/PTT sessions. A rig profile can associate one or more endpoints but must not assume simultaneous incompatible use.

Illustrative target config (not yet a supported schema, endpoint port is an example):
```toml
[transport.rf]
enabled = true
protocol = "kiss"
backend = "graywolf" # optional diagnostics/lifecycle hint
host = "127.0.0.1"
port = 8001
channel = 0
tx_enabled = false
```

Changing vendor or host/port does not change domain code. No auto-start or silent fallback to another route. RF TX disabled by default; only the selected backend may control PTT. APRS-IS is a separate route with its own enablement.

## 4. Messaging flows

### Direct messaging
Operator selects contact/transport and sends through the appropriate owner API. The owner validates destination and text against native protocol capabilities, records state, submits only to the selected route, reports failure explicitly and tracks acknowledgments where supported. The optional unified view displays the origin, route and actual state. No hidden switching of frequency or modem when a message is composed.

### Cross-network interoperability (later, optional)
MeshTop gateway adapter consumes the APRSTop API; APRSTop itself is unaware of MeshTop. For **RF → mesh** and **mesh → RF**, an explicit configured direct route and recipient mapping plus operator-authorized forwarding scope are required. Track each leg independently; an ACK on one leg does not prove delivery on the other. Preserve origin/event identity, prevent duplicates and loops; never expose private/encrypted mesh content on public amateur radio. Disable forwarding by default. Verify applicable radio obligations and authorization before enabling any real gateway. No automatic rebroadcast of received traffic or arbitrary hop-by-hop gateway chains in the MVP.

HF/JS8Call/Winlink/other modem integrations are optional later adapters, with protocol-specific interfaces and semantics; do not assume they all implement KISS or APRS. Prefer existing modem implementations to custom DSP.

## 5. Position and maps

Own fix: IC-705 GPS via radio owner, phone GPS via configured GPS2IP/NMEA, optional manual fixed position. Select only valid, identified, sufficiently fresh local observations; reject unknown, stale and implausibly future timestamps. Include source, observation time, accuracy if known, validity and optional speed/course/altitude. No GPS is a valid state; messaging works without it. Remote APRS and mesh observations retain separate station identity, time and transport. Remote coordinates never become own position or beacon. Optional shared map reads both owners; local tiles and cached history, no internet required. Beacons off by default.

## 6. Deployment

Portable: MacBook + IC-705 + selected KISS modem + Meshtastic node + optional iPhone GPS. Home: independent IC-705 VHF/UHF and IC-7300 HF sessions; local mesh device. Use distinct configured endpoints and only one owner of each physical session. Headless/remote services may be added without forcing a central daemon. macOS ARM, Windows and Linux remain targets; distinguish CI/simulator results from real hardware.

## 7. Repository strategy (interim and possible monorepo)

Proposal: a thin **radiotop meta-repo** with pinned Git submodules for rigtop, aprstop and meshtop, cross-product architecture/roadmap, example profiles, launcher scripts and end-to-end fixtures. No copied app source or shared runtime in the meta-repo. Submodule references update explicitly after tested compatible app commits; ordinary product releases stay independent. Keep the current architecture canonical here until a meta-repo exists; then move it and update links rather than maintain two copies.

Example layout:
```
radiotop/
  ARCHITECTURE.md
  ROADMAP.md
  apps/{rigtop,aprstop,meshtop}/  # Git submodules
  profiles/
  integration/
  scripts/
```

Later consider a single uv workspace monorepo only if changes frequently span apps atomically and release/tooling friction justifies migration. Preserve independently runnable/installable packages, versioned interfaces and targeted CI; do not couple product domains simply because they share a repo. A meta-repo is optional; no app imports from a sibling submodule.

## 8. Implementation gates

First: generic KISS RF + existing RigTop messaging client + trusted own GPS. Second: APIs/ownership and simulator scenario with independent processes. Third: unified read view + opt-in maps. Later: verified additional transports and explicitly configured gateways. Validate fake endpoints, no RF TX on startup, no duplicate transmit, no stale/remote fix use, honest disconnect/failure status. Actual hardware smoke check is receive-first with operator-controlled transmissions only when requested. See [field scenarios #47](https://github.com/theresiasnow/rigtop/issues/47).
