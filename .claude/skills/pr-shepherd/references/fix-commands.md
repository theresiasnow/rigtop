# rigtop — fix commands and commit style

## Fix order

Cheapest and most deterministic first, so later checks run on settled code:

1. Format: `uv run ruff format rigtop/`
2. Lint: `uv run ruff check rigtop/ --fix`, then `uv run ruff check rigtop/` must be clean
3. Tests: `uv run pytest tests/ -q` (add `--no-sync` if the exe is locked by a running rigtop)
4. Smoke (if `cli.py`, `config.py` or packaging changed): `uv run rigtop --version`
5. Commit lint: `uv run cz check --rev-range origin/main..HEAD`

Re-run the whole list before each push. A push re-runs CI twice (push + pull_request event), so
batch fixes into one push.

## Commit style

Conventional Commits, enforced by CI: `type(scope)?: short description`.
Types: `build`, `bump`, `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`,
`style`, `test`. CI fixes are `fix:` or `style:` / `test:` / `ci:` as appropriate. `bump:` is
reserved for the release workflow: never author one. End commits with the attribution line your
instructions give.

## Push

Always name the destination ref; a worktree can track `origin/main`:

```bash
git push origin HEAD:refs/heads/$(git branch --show-current)
```

Never push to `main` (hotfix excepted, and only on the user's explicit word). Stage explicit
paths, never `git add -A`. Restore `uv.lock` if `uv run` touched it and the PR did not intend it.

## Reading and answering reviews

```bash
gh api repos/theresiasnow/rigtop/pulls/<PR>/reviews --jq '.[] | {user: .user.login, state, body}'
gh api repos/theresiasnow/rigtop/pulls/<PR>/comments --jq '.[] | {path, line, body}'
gh pr checks <PR>
```

## Merge

Only with every check green (there is no branch protection to stop you), after review comments
are addressed. Squash, merge-commit and rebase are all enabled; `release.yml` reads commit
messages on `main` to pick the bump, so on a squash merge the PR title becomes that commit and
must be a valid Conventional Commit. The head branch is **not** deleted automatically: delete
it after merging. Do not touch the version or `CHANGELOG.md`: `release.yml` bumps on merge.
