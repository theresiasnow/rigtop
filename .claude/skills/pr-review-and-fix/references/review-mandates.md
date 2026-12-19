# rigtop — review mandates

Overlay for the shared `pr-review-and-fix` spine. rigtop is a Python 3.14 ham-radio dashboard
(TUI + sinks) that talks to real radio hardware through `rigctld`. Some code paths key a
transmitter, so "wrong" can mean RF on the air, not only a bad display.

## Suite context

RigTop is primarily a TUI on top of Hamlib; services such as APRSd are optional panels around it.
Cross-project rules live in radio-ops, not here: [architecture](https://github.com/theresiasnow/radio-ops/blob/main/ARCHITECTURE.md),
[plugin architecture](https://github.com/theresiasnow/radio-ops/blob/main/PLUGINS.md) and [contracts](https://github.com/theresiasnow/radio-ops/blob/main/integration/CONTRACTS.md). They
describe a target design: do not flag the absence of something that is not built yet; flag a
diff that moves away from the design or contradicts a contract. Cite the document section.

## Reviewer types

No repo-defined reviewer types: use `general-purpose` for all five slots. (`rigtop-dev` in
`.claude/agents/` is an implementation/domain helper, not a reviewer.)

## Shared prompt preamble (give every agent this, plus its mandate below)

> You are reviewing a pull request to rigtop. You are read-only: do not edit files.
> Inputs: the diff, the PR title and the PR body. Read surrounding code when the diff alone is
> not enough, and read `CLAUDE.md` for conventions. Report only defects you can point at
> (file and line) and justify; do not report style that `ruff` already enforces. Return a JSON
> array (empty array if nothing) of
> `{"lens": "<your lens>", "severity": "Critical|Important|Minor", "file": "...", "line": N,
> "description": "...", "suggestion": "..."}`.

## Agent 1 — correctness (`lens: correctness`)

Logic errors, wrong or missing handling of `None`/empty/error returns, off-by-one and unit
errors (Hz vs MHz vs kHz, dB vs 0–1 levels, degrees vs NMEA ddmm.mmmm), exception handling that
swallows or mis-catches (on 3.14 an unparenthesised `except A, B:` without `as` is valid and is
what `ruff` writes; with `as` it needs parentheses; see `stack-conventions.md`), resource
leaks (sockets, serial ports, subprocesses, threads not joined), time handling (use
`time.monotonic()` for durations, never wall-clock), and state that goes stale after a
reconnect. Also: does the code do what the PR body says it does?

## Agent 2 — architecture (`lens: architecture`)

The sources/sinks split (`rigtop/sources/*`, `rigtop/sinks/*`), and the conventions in
`CLAUDE.md`: every `connections()` dict has `label`, `kind`, `status` and optionally `address`
and `clients`, with `address` a separate field and never embedded in `label`; zone lookups only
through `rigtop.zones.lookup(lat, lon)`; config loaded once in `cli.main()` and passed down,
never re-read at runtime; `TxWatchdog` imported from `rigtop.watchdog` (sinks must not import
`rigtop.app`; `app.py` only re-exports it), `resolve_position` and `collect_meters` imported from
`rigtop.app`, none re-implemented. Flag a second implementation of something that already
exists, logic added to `tui.py` (≈2,500 lines) that belongs in a source or helper, and new
coupling between sinks. Circular imports (`rigtop.app` ↔ `rigtop.sinks`) are a known hazard.

Suite boundaries: RigTop stays a focused station UI, and radio control and meters must work with
zero extensions. Flag a plugin framework (dynamic imports, entry points, package discovery,
downloaded or remote code, shell hooks, an RPC bus, a manifest framework); an extension that
imports another product or is imported by one; new APRS message, ACK or route logic in rigtop
(the embedded APRS code is a migration path only: APRSd owns message state and route policy,
rigtop is its client); panel code that owns protocol state instead of rendering snapshots and
events from a client; and backend-specific names, ports or paths leaking into generic transport
or client logic.

## Agent 3 — security (`lens: security`)

Network-facing surface: the NMEA, gpsd and CI-V proxy servers (bind address — default must not
be `0.0.0.0` without an explicit setting), the APRS-IS client (passcode handling, never logged
or echoed), the WSJT-X UDP sink, the KISS/Direwolf client, and `rigctld`/Direwolf launchers
that spawn subprocesses (argument injection, shell=True, paths from config). Secrets in
`rigtop.toml` or example files, untrusted bytes parsed from the network or serial (length,
encoding, malformed frames), and anything that lets a remote peer cause transmission.
Beaconing and any TX must stay opt-in. Extension clients: tokens and passcodes never logged,
echoed or committed (shared profiles carry placeholders only); endpoints default to loopback;
text that came from a service is escaped before it reaches the UI; a disabled extension makes no
network call.

## Agent 4 — tests (`lens: tests`)

Do the tests fail when the behaviour is broken? Look for tests that mock the very thing under
test, assertions that a regression would still satisfy, and fixed `sleep`s instead of
conditions. Tests must not open real sockets to external hosts, touch real serial ports, or
need a radio: fake servers on `127.0.0.1` port 0 are the pattern (see `tests/test_rigctld.py`).
Tests run on Linux and Windows in CI: no hardcoded path separators, no CRLF assumptions, no
POSIX-only calls. New behaviour needs a test; a bug fix needs one that fails without the fix.
A new test for a high-risk invariant must be shown failing against a deliberate break of the
behaviour it names (hand-injected fault, restored afterwards), and a fake peer must model the
real peer's observable behaviour (silence, caching, partial replies), not a convenient one.
Apply the shared `references/test-quality.md` contract.

## Agent 5 — domain risk: RF safety, Hamlib, plugin boundaries and service ownership (`lens: domain`)

This repo's fifth agent. Cover only what the diff touches; return `[]` otherwise.

- **PTT / transmit paths** (`set_ptt`, watchdog, anything that keys the radio): a release or
  "safe state" must be confirmed by reading PTT back, never assumed from a return code;
  UNKNOWN must not be reported as RX; a failure must be visible, not logged-and-forgotten.
  Display-only state (the TUI's TX hold) must never feed safety logic.
- **rigctld protocol** (`rigtop/sources/rigctld.py`): replies are multi-line and end with
  `RPRT n`; one command in flight on the shared socket (poll worker and UI callbacks share
  it); no unbounded waits; a timed-out socket must be dropped so a late reply cannot answer
  the next command; no blocking I/O added to the UI thread.
- **Beacons / APRS**: transmission is opt-in; no automatic TX on startup or reconnect; position
  never replaced by a remote station's observation; ham callsign and SSID formats.
- **Geo/NMEA/Maidenhead**: coordinate sign and hemisphere, checksum, field widths, grid
  precision.
- **Hamlib integration**: only the existing serialized rigctld executor issues set commands or
  keys PTT; an extension, sink or panel must never open a competing CAT/PTT session or a second
  socket that sets state. Capability hints (`att_settable`, modes, VFO) reflect what Hamlib
  actually supports for that rig; do not assume a feature the radio answers `RPRT -9` to.
  rigctld is started only by the launcher on explicit configuration, per rig and port; never
  silently fall back to another rig, port or backend.
- **Plugin boundaries** (a service-backed panel such as the APRSd inbox): configured explicitly
  and never discovered. Disabled means no thread and no network call. A missing, unauthorized,
  slow, disconnected or version-incompatible service shows an unavailable or stale state and must
  never block or crash the TUI, the poll worker or the TX watchdog. Timeouts are bounded,
  reconnects back off, workers stop on shutdown, and all service I/O stays off the UI thread
  (results marshalled with `call_from_thread`). Read-only views never transmit or tune;
  explicit user actions go through the owning service with a selected route.
- **Service ownership and truthful state**: show the state the owning service reports. `sent`
  is not delivered (only `acked` is), and a timeout reads "may have been sent", never "not
  sent". While `[aprsd]` is enabled, rigtop's legacy APRS-IS sink must not also acknowledge,
  retry or transmit messages (no duplicate TX or ACK). Never reroute a failed message to
  another transport. Idempotency (`client_ref`) must survive an ambiguous timeout.
- **RF transport abstraction**: a KISS endpoint (Dire Wolf, Graywolf or an external TNC) is a
  configured host and port. Keep generic frame transport apart from vendor lifecycle and
  diagnostics (the Dire Wolf launcher). The selected modem alone owns audio and PTT. A KISS
  enqueue is not proof of transmission, and RF TX stays disabled until the operator enables it.
- **Interoperability**: consume the APRSd v1 API additively (ignore unknown fields; check
  `api_version` and capabilities when connecting; handle `resync`; resume with `Last-Event-ID`).
  Do not push another product to emulate that API. Message identity stays namespaced by
  transport. A contract change goes through the owning repo's API spec first.
