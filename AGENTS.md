# rigtop — agent instructions

RigTop: radio control (CAT through rigctld), meters, station profiles, optional SDR and modem coordination. It runs on its own; the rest of the suite is optional.

- Component docs: [ARCHITECTURE.md](ARCHITECTURE.md), [ROADMAP.md](ROADMAP.md). Tooling and workflow: [CLAUDE.md](CLAUDE.md).
- Shared across products (owned by radio-ops, never copied here): [architecture](https://github.com/theresiasnow/radio-ops/blob/main/ARCHITECTURE.md) · [contracts](https://github.com/theresiasnow/radio-ops/blob/main/integration/CONTRACTS.md) · [suite roadmap](https://github.com/theresiasnow/radio-ops/blob/main/ROADMAP.md). Integration epic: [#43](https://github.com/theresiasnow/rigtop/issues/43).

## Boundaries

- Owns radio state and the serialized CAT command path; does not own APRS or mesh message state. Talks to APRSd only through its local HTTP/SSE API, never by import.
- Stays independently developable, installable and runnable without radio-ops.
- No transmission at startup, no duplicate PTT control, no silent route fallback.
