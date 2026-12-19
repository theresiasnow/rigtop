# Claiming in rigtop

Claim before creating the worktree: `scripts/claim_issue.sh <issue> <type>/<slug>`, where the branch is `feat/`, `fix/` or `chore/` plus a slug (as in CLAUDE.md "PR workflow"). Claim a slice, never a roadmap issue. Work with no issue has nothing to claim.

Repo values: `.claude/claim-issue.conf` is not needed; the defaults (repo from `origin`, label `in progress`, 12 hours) apply. The `in progress` label must exist for the signal label to be set.
