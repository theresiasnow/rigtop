# rigtop — test plan checklist

Paste into the PR body and tick honestly. Use the states `passed` / `failed` / `not run` /
`blocked` (shared `references/verify-states.md`); "not run" is a valid, visible answer.

```
## Test plan
- [ ] `uv run ruff check rigtop/` — <state>
- [ ] `uv run ruff format --check rigtop/` — <state>
- [ ] `uv run pytest tests/ -q` — <state, count>
- [ ] New/changed behaviour has a test that fails without the change — <test names>
- [ ] Tests do not need a radio, serial port or external host (fake server on 127.0.0.1:0) — <state>
- [ ] Windows-safe: no hardcoded separators, CRLF assumptions or POSIX-only calls — <state>
- [ ] `uv run rigtop --version` (only if cli/config/packaging changed) — <state>
- [ ] Commit messages are Conventional Commits (`uv run cz check --rev-range origin/main..HEAD`) — <state>
- [ ] Not run against a real radio / rigctld — <say so, or what was done>
```

Add when relevant:

- **Touches PTT, the watchdog, or beacons:** a simulator test covering sustained TX, normal RX,
  unknown state, and a rejected/unconfirmed release; TUI and console paths behave the same;
  transmission still opt-in.
- **Touches `rigctld.py`:** fragmented replies, overlapping poll + control calls, timeout and
  mid-reply disconnect against the fake server in `tests/test_rigctld.py`.
- **Touches config:** `tests/test_config.py` and `rigtop.example.toml` updated together;
  existing configs still load (migration path stated if not).
- **Touches the TUI:** state which panels/commands were exercised; if only unit-level, say the
  interactive TUI was not run.
