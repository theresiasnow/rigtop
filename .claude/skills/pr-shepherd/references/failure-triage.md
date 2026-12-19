# rigtop — failure triage

Read the log first (`gh run view <run-id> --log-failed`); this table maps the usual shapes to a
fix. Reproduce locally with the same command before changing code.

| Failing check | Typical log line | Cause → fix |
|---|---|---|
| `Lint` (ruff check) | `rigtop/x.py:12:5: F401 …` | real rule hit → fix the code; `uv run ruff check rigtop/ --fix` for safe autofixes, then review the diff |
| `Lint` (format) | `Would reformat: rigtop/x.py` | run `uv run ruff format rigtop/` and commit only formatting of files you changed |
| `Commit messages` | `commit validation: failed!` / `does not match` | a commit in the PR is not Conventional (`type(scope)?: description`). Allowed types: build bump chore ci docs feat fix perf refactor revert style test. Fix by amending/rewording the offending commit; only force-push a branch you own, with `--force-with-lease`, and say so |
| `Tests (…windows-latest)` only | passes on ubuntu, fails on windows | path separators, CRLF, `\r\n` in socket/serial fixtures, POSIX-only call (`os.fork`, `signal.SIGKILL`, `/tmp`), file still open while deleting |
| `Tests (…ubuntu-latest)` only | passes on windows | case-sensitive path, missing `$HOME`, locale |
| `Tests` flaky, timing | `TimeoutError` / assertion on elapsed time | replace sleeps with a condition or an injectable clock (see `TxWatchdog(clock=…)`); do not just raise the timeout |
| `Tests` socket tests | `Address already in use` / `Connection refused` | fake servers must bind `127.0.0.1` port 0 and read the assigned port; close in a fixture |
| `Smoke test` | `ImportError` / `ModuleNotFoundError` | new import not in `pyproject.toml` dependencies, or a circular import (`rigtop.app` ↔ `rigtop.sinks`) |
| `Smoke test` | `rigtop --version` fails | `rigtop/__init__.py` version wiring or entry point changed |
| any | `uv sync` / lock errors | `uv.lock` out of date with `pyproject.toml`: `uv lock`, commit both |
| `Build wheel` (main only) | build/install check fails | packaging change; reproduce with `uv build` |
| `Request Copilot review` | API reviewer request failed | Copilot not enabled for the repo; non-blocking, falls back to a comment |

Copilot review comments are advisory: address the valid ones, answer the rest in the thread.
