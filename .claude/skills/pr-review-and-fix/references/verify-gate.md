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
