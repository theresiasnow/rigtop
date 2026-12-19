# Radio suite roadmap

Updated 2026-12-19. This is the shared product roadmap for **RigTop, APRSTop and MeshTop**. GitHub issues are the live implementation backlog; the roadmap describes product outcomes and dependencies, not a second issue tracker.

- [Integration epic](https://github.com/theresiasnow/rigtop/issues/43)
- [Field use cases](https://github.com/theresiasnow/rigtop/issues/47)
- [APRSTop roadmap](https://github.com/theresiasnow/aprstop/blob/main/ROADMAP.md)
- [MeshTop roadmap](https://github.com/theresiasnow/meshtop/blob/main/ROADMAP.md)

## Product boundaries

| Product | Owns | Does not own |
|---|---|---|
| RigTop | CAT, radio state, VFO, meters, rig profiles, SDR, modem/rig coordination | APRS or mesh messaging state |
| APRSTop | APRS RF/IS messaging, ACK/retry, local position selection, optional APRS beacons and station observations | Rig drivers, LoRa device management |
| MeshTop | Mesh transports, node state, telemetries, conversations and optional explicit forwarding | APRS implementation or CAT ownership |
| Optional suite client | Unified operator view over the APIs | Hardware, modem or persistent protocol state |

No separate GPSTop app: IC-705 and phone GPS are providers for APRSTop; RigTop exposes the radio fix without competing CAT sessions. CW-Sense is independent.

## Use cases

| Use case | Outcome |
|---|---|
| Portable offline station | MacBook + IC-705 + Direwolf + Meshtastic node; direct messaging and local GPS without internet. |
| Home station | IC-705 for VHF/UHF, IC-7300 available for HF, mesh node, independent rig/modem ownership. |
| Voluntary field exercise | Check-ins, shared positions, transport/link status and locally retained observations. |
| Network outage | Continue using local RF and mesh; explicitly choose a bearer and display real delivery state. |
| Cross-network messaging | User-authorized direct messages between mapped APRS and mesh identities; no automatic public rebroadcast. |
| Offline situational view | Local maps, position freshness, conversation history and node telemetry. |
| HF extension | User-initiated communications through verified existing JS8Call or Winlink/modem integrations. |
| Later analysis | Replay recorded observations, link quality/coverage, node battery and environmental telemetry. |

## Delivery roadmap

| Phase | Deliverable | Tracking |
|---|---|---|
| 1 — Standalone MVP | APRS RF/IS messaging, RigTop messaging client and trusted local GPS; independent RigTop and MeshTop operation | [APRS #11](https://github.com/theresiasnow/aprstop/issues/11), [#12](https://github.com/theresiasnow/aprstop/issues/12), [#13](https://github.com/theresiasnow/aprstop/issues/13), [Rig #27](https://github.com/theresiasnow/rigtop/issues/27), [#28](https://github.com/theresiasnow/rigtop/issues/28), [Mesh #22](https://github.com/theresiasnow/meshtop/issues/22) |
| 2 — Integrate | Versioned local APIs, events, rig/modem coordination, simulated and real-device operator checks | [Rig #44](https://github.com/theresiasnow/rigtop/issues/44), [#45](https://github.com/theresiasnow/rigtop/issues/45), [#47](https://github.com/theresiasnow/rigtop/issues/47), [APRS #15](https://github.com/theresiasnow/aprstop/issues/15), [Mesh #40](https://github.com/theresiasnow/meshtop/issues/40) |
| 3 — Unified client | Separate RadioTop client (APRSTop stays headless), offline map, contact/address directory, conversations, station history | [APRS #14](https://github.com/theresiasnow/aprstop/issues/14), [#16](https://github.com/theresiasnow/aprstop/issues/16), [Mesh #24](https://github.com/theresiasnow/meshtop/issues/24) |
| 4 — Extend bearers | Verified MeshCore/Reticulum adapters, HF adapter evaluation, explicit opt-in gateway routing | [Mesh #25](https://github.com/theresiasnow/meshtop/issues/25), [#41](https://github.com/theresiasnow/meshtop/issues/41), [Rig #46](https://github.com/theresiasnow/rigtop/issues/46) |
| 5 — Explore | Durable queues, per-leg delivery, gateway health, replay, coverage visualization and telemetry, as real use cases justify | Prioritize after field MVP |

Independent RigTop product work (can run alongside the suite): [#29](https://github.com/theresiasnow/rigtop/issues/29) capability discovery, multi-rig/VFO/split/filter/memory; [#30](https://github.com/theresiasnow/rigtop/issues/30) true SDR spectrum and waterfall. Later: logging/ADIF, DX spots, WSJT-X awareness, rotor control, installation on macOS ARM/Windows/Linux and Raspberry Pi.

## Integration rules

Versioned local HTTP/JSON and SSE, using APRSTop v1 as a starting point. Each app owns its own storage and hardware sessions. Loopback and opt-in network services; authenticated state-changing requests. No mandatory broker, cloud, shared database or Kubernetes. Keep explicit transport selection and truthful per-leg delivery states. Never silently reroute, key a radio, re-transmit private mesh messages onto public radio, or confuse remote positions with the local fix. Check operator authorization and applicable rules before enabling actual cross-network forwarding. An RF gateway is not a guaranteed emergency communication service.

## Repository strategy

Keep separate repos and independent releases for now. They already have independent runtimes and public API boundaries; a move would interrupt active work and offer little immediate value. Share a small versioned API contract and integration fixtures; avoid a shared utility package until there is genuine duplication. Add an optional workspace/launcher if installation becomes cumbersome. Reconsider a monorepo (e.g. uv workspace with separate packages and targeted CI) only if cross-repo atomic changes are frequent, release cadence converges, and independent packaging can be preserved. Do not merge unrelated CW-Sense or radio firmware projects.

One implementation issue per actionable slice; keep CI focused, use simulated hardware and small operator-led real-device checks. No documentation-only process expansion.
