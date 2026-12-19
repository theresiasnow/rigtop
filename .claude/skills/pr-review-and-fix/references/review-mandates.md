# rigtop — review mandates

Overlay for the shared `pr-review-and-fix` spine. rigtop is a Python 3.14 ham-radio dashboard
(TUI + sinks) that talks to real radio hardware through `rigctld`. Some code paths key a
transmitter, so "wrong" can mean RF on the air, not only a bad display.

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

## Agent 3 — security (`lens: security`)

Network-facing surface: the NMEA, gpsd and CI-V proxy servers (bind address — default must not
be `0.0.0.0` without an explicit setting), the APRS-IS client (passcode handling, never logged
or echoed), the WSJT-X UDP sink, the KISS/Direwolf client, and `rigctld`/Direwolf launchers
that spawn subprocesses (argument injection, shell=True, paths from config). Secrets in
`rigtop.toml` or example files, untrusted bytes parsed from the network or serial (length,
encoding, malformed frames), and anything that lets a remote peer cause transmission.
Beaconing and any TX must stay opt-in.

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

## Agent 5 — domain risk: RF safety and rig protocol (`lens: domain`)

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
