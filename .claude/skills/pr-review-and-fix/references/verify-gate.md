# rigtop — local verify gate

Run before committing review fixes, from the repo root (or the worktree being reviewed). Mirrors
the CI jobs in `.github/workflows/ci.yml`. Report each as `passed` / `failed` / `not run` /
`blocked` (shared `references/verify-states.md`).

| # | Check | Command | Applies when |
|---|---|---|---|
| 1 | Lint | `uv run ruff check rigtop/` | any `rigtop/**/*.py` changed |
| 2 | Format | `uv run ruff format --check rigtop/` | any `rigtop/**/*.py` changed (CI fails on this) |
| 3 | Tests | `uv run pytest tests/ -q` | any `.py` changed, or `pyproject.toml` / `uv.lock` |
| 4 | Smoke | `uv run rigtop --version` and `uv run rigtop --help` | `cli.py`, `config.py`, packaging, entry points, or imports changed |
| 5 | Commit messages | `uv run cz check --rev-range origin/main..HEAD` | before pushing (CI `Commit messages` job) |

Notes:
- If `uv run` fails because the exe is locked (rigtop running), add `--no-sync`:
  `uv run --no-sync pytest tests/ -q`.
- `uv run` can rewrite `uv.lock`; if `git status` shows `uv.lock` modified and the PR did not
  intend that, restore it (`git checkout -- uv.lock`) before staging.
- CI runs lint on Ubuntu and smoke + tests on Ubuntu **and Windows**. A test that depends on
  path separators, CRLF, or POSIX-only calls can pass locally and fail the other OS: judge new
  tests for that.
- mypy is not enforced; do not add it to the gate.
- A gate that did not run (tool missing, no network) is `blocked`, not clean.

## Test quality (shared `references/test-quality.md`)

The shared contract asks each repo to name these three things.

- **Fault-probe method.** No mutation tool is configured and none is required. For a
  high-risk invariant (PTT/transmit safety, rigctld framing and serialization, the TX
  watchdog) inject one representative fault by hand and watch the named test go RED, then
  restore and watch it go GREEN. Typical probes here: replace the `RigctldSource` lock with
  a no-op, read PTT back before the verify delay, or stop reading at the first newline.
  Do the injection in a throwaway process or a scratch copy, never by leaving the source
  edited. Report the probe and its RED/GREEN result; trivial changes need none.
- **PR gate that enforces test quality.** None. CI (`ci.yml`) runs lint, format, smoke and
  `pytest`; there is no coverage or mutation gate, so falsifiability rests on the review.
- **Testing authority.** `CLAUDE.md` (conventions) and `tests/` (existing patterns: fake
  servers on `127.0.0.1` port 0, injectable clocks and sleeps, a `FakeRig` that models
  Hamlib's 1 s PTT cache). There is no separate testing document.

Evidence tiers stay apart: unit and simulator tests (fake rigctld, `FakeRig`) support no claim
about real hardware. A real-protocol check is available without a radio: run Hamlib's dummy
rig (`rigctld -m 1 -t <port> -T 127.0.0.1`) and drive `RigctldSource` against it. Report that
as its own tier, and report anything involving a real radio as `not run` unless it was.
