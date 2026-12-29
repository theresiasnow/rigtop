# rigtop — Claude Code instructions

## Product architecture

Read [AGENTS.md](AGENTS.md), then [ARCHITECTURE.md](ARCHITECTURE.md) and [ROADMAP.md](ROADMAP.md), before changing inter-app boundaries, transport selection or runtime ownership. **For cross-product, backend, transport or plugin changes, read the four canonical radio-ops documents linked in AGENTS.md** (architecture, contracts, plugin architecture and suite roadmap), resolving them as described there. They are the target design, not proof that future interfaces exist. Follow the existing implementation contracts until explicitly migrated.

For shared review workflows, use the installed [pr-review-and-fix skill](https://github.com/Anaxiatech-AB/claude-skills/blob/main/pr-review-and-fix/SKILL.md) with this repo's [review mandates](.claude/skills/pr-review-and-fix/references/review-mandates.md) and other local overlays; preserve the repository's existing PR rules.


## Project layout

```
rigtop/
  app.py           # poll loop, resolve_position, collect_meters (re-exports TxWatchdog)
  watchdog.py      # TxWatchdog: TX time-out, PTT release confirmed by read-back, re-key alert
  cli.py           # main() + phase helper functions, AppResources dataclass
  config.py        # Pydantic config models + TOML loader
  geo.py           # maidenhead, NMEA sentence builders, format_position
  rig_clock.py     # compare/set the radio's clock from the PC (waits for a full minute)
  satellites.py    # passes, look angles, Doppler, orbit cache (CelesTrak); no rig, no UI
  sat_tracker.py   # follow one pass with the rig (receive only); owned by one thread
  sat_service.py   # satellite threads, pass list, receive-only Direwolf during a pass
  zones.py         # CQ/IARU zone + country lookup from lat/lon (reverse_geocoder)
  sources/
    rigctld.py     # TCP connection to rigctld
    icom_civ.py    # CI-V frames for send_raw; FIL1-3 and filter width (IC-7300, IC-705)
    icom_gps.py    # decode the IC-705's GPS position (CI-V 23 00)
    gps2ip.py      # iOS GPS fallback over TCP
    direwolf.py    # Direwolf KISS TCP client
  sinks/
    tui.py         # Textual TUI (RigtopApp, StationPanel, RigPanel, ConnectionBar)
    sat_panel.py   # satellite pass panel
    aprsis.py      # APRS-IS TCP sink + beacon
    nmea.py        # NMEA serial / TCP server sink
    gpsd.py        # gpsd JSON TCP server sink
    wsjtx.py       # WSJT-X UDP grid update sink
    civ_proxy.py   # Icom CI-V serial proxy (dedicated rigctld socket)
    console.py     # plain stdout sink
  direwolf_launcher.py  # start/stop Direwolf (ConPTY on Windows, pipe on Linux/Mac)
  graywolf_launcher.py  # start/stop Graywolf ([modem] use); picks a database, never edits it
  rigctld_launcher.py   # start/stop rigctld subprocess
  process_guard.py      # Windows: cleanup on console close; children die with rigtop
  discovery.py          # LAN scan for radio services
tests/
  test_geo.py      # geo functions
  test_config.py   # TOML loading, validation, multi-rig
  test_app.py      # TxWatchdog, resolve_position, collect_meters
  test_buffers.py  # AprsBuffer, MessageBuffer, DirewolfBuffer
```

## Key conventions

- All `connections()` dicts must have: `label`, `kind`, `status`, and optionally `address`, `clients`
- `address` is a separate field (host:port or device path) — do NOT embed it in `label`
- `resolve_position`, `collect_meters` live in `app.py`; `TxWatchdog` lives in `watchdog.py` (re-exported from `app.py`; sinks import it from `rigtop.watchdog`, never from `rigtop.app`) — use these, don't re-implement
- Zone lookups always go through `rigtop.zones.lookup(lat, lon)` (cached, offline)
- Config is loaded once in `cli.main()` — pass values down, don't re-read TOML at runtime
- Multiple rigs: use `[[rig]]` + `[rig.rigctld]` (replaces `[rigctld]`) and `[rig.direwolf]` (overlays `[direwolf]`, profile configs as one unit) in TOML; `cfg.select_rig(name)` switches active rig
- `except A, B:` without `as` is valid on Python 3.14 (PEP 758; this repo requires >=3.14) and catches both; `ruff format` writes it that way, so don't hand-edit it either way. With `as` the tuple needs parentheses: `except (A, B) as e:`
- Type checker: mypy (not yet enforced on all files)

## Running

`make help` lists shortcuts; `make check` runs what CI runs (lint, format check, tests). Plain `uv` commands below work without make.

```
uv run rigtop                    # full TUI (first rig)
uv run rigtop --rig <name>       # select rig by name from [[rig]] config
uv run rigtop --console          # plain console mode
uv run rigtop --scan             # LAN scan
uv run pytest tests/             # unit tests
uv run ruff check rigtop/        # lint
```

## PR workflow

1. **Branch** — `feat/` or `fix/`, never `main` (hotfixes only)
2. **Lint + test** — `uv run ruff check rigtop/` and `uv run pytest tests/`
3. **PR** — `gh pr create` with summary and test plan
4. **Local review** — read the diff yourself (no Copilot or other bot reviewer); address
   anything found, plus any human comments:
   ```bash
   gh api repos/theresiasnow/rigtop/pulls/<number>/reviews --jq '.[] | {user: .user.login, state, body}'
   gh api repos/theresiasnow/rigtop/pulls/<number>/comments --jq '.[] | {path, line, body}'
   ```
5. **Check CI** — fix any failing jobs before merging:
   ```bash
   gh pr checks <number>
   gh run view <run-id> --log-failed
   ```

## Issues

File and triage issues per the overlays in `.claude/skills/github-issues/references/` (search first, one type label plus one priority `p0`-`p3`; write "priority guessed" when you chose it). Claim with `scripts/claim_issue.sh <issue> <type>/<slug>` before creating a worktree. `scripts/claim_issue.sh` is vendored from claude-skills and must stay byte-identical: never edit it here; check with `python3 -I ~/Project/claude-skills/scripts/check-vendored.py <repo>`.
