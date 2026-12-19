# Claiming in rigtop

Claim before creating the worktree: `scripts/claim_issue.sh <issue> <type>/<slug>`, where the branch is `feat/`, `fix/` or `chore/` plus a slug (as in CLAUDE.md "PR workflow"). Claim a slice, never a roadmap issue. Work with no issue has nothing to claim.

Repo values: `.claude/claim-issue.conf` is not needed; the defaults (repo from `origin`, label `in progress`, 12 hours) apply.

The labels must exist before the first claim: `claim_issue.sh` withdraws its claim and exits 1 when `gh issue edit --add-label "in progress"` fails, so a missing `in progress` label makes every claim fail. Likewise `p0`-`p3` must exist before FILE can label an issue.
