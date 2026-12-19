# Triage in rigtop

## Query values

```
stale-label: none
stale-days: none
```

## Stale rule

None. Nothing goes stale by age (same choice as surface-ops). The pass finds issues with no priority or two priorities, and open issues that a merged PR already completed.

## Exemptions

- Roadmap or tracking issues (a long-lived "product roadmap" style issue that links child work) are read, not queried; they stay open as trackers.
- An issue waiting on hardware or an owner decision is not wrong for being old.

## Notes

- No bot labels issues on open. Dependabot PRs carry `dependencies`/`github_actions`/`python`; ignore them.
- Open issues #27-#30 use `[P0]`..`[P2]` title prefixes instead of priority labels (#25 and #26 are closed): recommend adding the matching label (the owner decides whether to strip the prefix).
