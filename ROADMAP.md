# RigTop roadmap

Shared direction: [architecture](https://github.com/theresiasnow/radio-ops/blob/main/ARCHITECTURE.md) · [contracts](https://github.com/theresiasnow/radio-ops/blob/main/integration/CONTRACTS.md) · [suite roadmap](https://github.com/theresiasnow/radio-ops/blob/main/ROADMAP.md) · [Integration epic #43](https://github.com/theresiasnow/rigtop/issues/43).

**Purpose:** radio control and station management: CAT through rigctld, meters, rig profiles, optional SDR and modem coordination. Useful alone; no requirement for APRSd or MeshTop. Owns radio state and hardware sessions, not APRS or mesh message state.

## Now: station control and messaging client
- [#28](https://github.com/theresiasnow/rigtop/issues/28): finish the APRS extraction. RigTop is already an APRSd client (inbox and `:msg`); retire the embedded APRS-IS messaging once the real-login path is verified.
- [#27](https://github.com/theresiasnow/rigtop/issues/27): expose the IC-705 GPS fix to APRSd through the existing radio interface, without a competing CAT session.
- [#29](https://github.com/theresiasnow/rigtop/issues/29): first-class IC-705 and IC-7300 control: capability discovery, multi-rig, VFO, split, filter, memory.

## Next: integrate
- [#44](https://github.com/theresiasnow/rigtop/issues/44): local station API for radio state, capabilities and events (read-only first).
- [#45](https://github.com/theresiasnow/rigtop/issues/45): radio and modem ownership for multi-app operation.
- [#47](https://github.com/theresiasnow/rigtop/issues/47): end-to-end field use cases and MVP verification.

## Later
- [#30](https://github.com/theresiasnow/rigtop/issues/30): real SDR spectrum and waterfall, separate from signal history.
- [#46](https://github.com/theresiasnow/rigtop/issues/46): evaluate HF messaging adapters.
- Logging/ADIF, DX spots, WSJT-X awareness, rotor control; installation on macOS ARM, Windows, Linux and Raspberry Pi.

Real transmission stays operator-enabled. GitHub issues are the live backlog.
