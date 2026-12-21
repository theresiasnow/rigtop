# rigtop — stack conventions (injected into every fix agent)

- **Python 3.14**, managed with **uv**. Run Python tools as `uv run <tool>`; never call
  `.venv/Scripts/python.exe` directly. If the exe is locked, add `--no-sync` (`uv run --no-sync pytest tests/`).
- **ruff** is the formatter and linter: line length 100, target `py314`, rules E F W I UP B SIM
  RUF PTH PIE TRY G C4 PERF (see `[tool.ruff]` in `pyproject.toml` for the ignore list). Do not
  hand-wrap or reformat to taste; let `uv run ruff format` decide. Use `pathlib`, not `os.path`.
  Loguru `{}` placeholders for logging.
- **Exceptions:** on Python 3.14 an unparenthesised `except A, B:` is valid (PEP 758) and is
  what `ruff format` produces when there is no `as`; with `as` the tuple needs parentheses.
  Do not "fix" one form into the other by hand.
- **No docstrings or type annotations required** on code you did not write; keep the style of the
  file you are editing. Do not add dependencies or touch `pyproject.toml` / `uv.lock`.
- **Never edit the version or `CHANGELOG.md`**: releases are produced by `release.yml`
  (`cz bump`). Commit messages are Conventional Commits.
- **Project conventions** (from `CLAUDE.md`):
  - every `connections()` dict has `label`, `kind`, `status`, optionally `address` and
    `clients`; `address` is its own field, never part of `label`;
  - zone lookups only via `rigtop.zones.lookup(lat, lon)`;
  - config is loaded once in `cli.main()` and passed down; never re-read TOML at runtime;
  - `TxWatchdog` is defined in `rigtop/watchdog.py`; sinks import it from `rigtop.watchdog`,
    never from `rigtop.app` (cycle hazard). `rigtop/app.py` re-exports it for existing callers
    (`tests/test_app.py`). `resolve_position`, `collect_meters` live in `rigtop/app.py`;
  - multiple rigs: `[[rig]]` + `[rig.rigctld]`, `cfg.select_rig(name)`;
  - service-backed panels (the `[aprsd]` client) are explicitly configured, off by default, never
    block the UI thread, and show an unavailable state when the service is down; no plugin
    framework, dynamic import or new daemon (see radio-ops
    [PLUGINS.md](https://github.com/theresiasnow/radio-ops/blob/main/PLUGINS.md)).
- **Radio safety:** never add code that transmits (PTT, beacons) without an explicit opt-in;
  never report PTT released/RX unless it was read back as RX; do not add blocking I/O to the
  Textual UI thread; one command in flight on the `RigctldSource` socket.
- **Tests:** `tests/` with pytest; fake servers on `127.0.0.1` port 0, no real hardware or
  external hosts; must pass on Linux and Windows. A bug fix gets a test that fails without it.
  A new parser or validator gets a test for each way it rejects input and for both sides of
  each limit.
- **rigctld protocol assumptions:** a test fake is not evidence of what rigctld does. When a
  change depends on how rigctld replies (framing, silence, caching), also drive the code against
  the installed `rigctld` (`rigctld -m 1 -t <port> -T 127.0.0.1`, Hamlib's dummy rig) and report
  that as its own tier.
- **Scope:** touch only your assigned file. Do not run git commands that change shared state.
