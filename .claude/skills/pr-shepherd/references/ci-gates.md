# rigtop — CI gates

Workflow: `.github/workflows/ci.yml`. Python 3.14, uv.

| Check (as shown by `gh pr checks`) | What it runs | Runs on |
|---|---|---|
| `Commit messages` | `uv run cz check --rev-range <base>..<head>`: every commit in the PR must be a Conventional Commit | PRs only |
| `Lint` | `uv run ruff check rigtop/` and `uv run ruff format --check rigtop/` | ubuntu |
| `Smoke test (Python 3.14, <os>)` | imports the package, builds a default `Config`, runs `rigtop --version` and `--help` | ubuntu, windows |
| `Tests (Python 3.14, <os>)` | `uv run pytest tests/ -v --tb=short` | ubuntu, windows |
| `Build wheel` | `uv build` and a clean-install check | pushes to `main` only, after lint/smoke/test |
| `Request Copilot review` | `copilot-review.yml`: asks the Copilot reviewer on opened / ready PRs | PRs to `main` |
| `CodeQL` | `codeql.yml` static analysis | per its own triggers |

## Things that are not failures

- **Every job appears twice** in `gh pr checks`: `ci.yml` triggers on `push` to `feat/**`,
  `fix/**`, … **and** on `pull_request`. Two runs per push is expected. Judge the newest run of
  each job.
- **No draft gate.** CI runs on draft PRs and there is no `ready_for_review` trigger in
  `ci.yml`. Do not wait for a ready-time run and do not report a "CI-contract gap" for this
  repo: marking a draft ready adds no CI run here (it only triggers the Copilot review job).
- **No required checks / no branch protection on `main`.** Green is a convention here, not
  enforced by GitHub, so *you* must hold the line: never merge with a red or pending check
  (CLAUDE.md). An active ruleset ("Copilot review for default branch") requests Copilot
  automatically.
- `Build wheel` is skipped on PR runs by design.

## Known flakes

None recorded. Treat a Windows-only failure as real until reproduced otherwise.

## After merge

`release.yml` runs on every push to `main`: it runs `cz bump`, builds, and publishes a release,
and the bump commit (`bump: version a → b`) lands on `main` by itself. That is expected; never
edit the version or `CHANGELOG.md` in a PR.
