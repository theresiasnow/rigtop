# Triage in rigtop

## Query values

```
stale-label: none
stale-days: none
```

## Stale rule

None. Nothing goes stale by age (same choice as surface-ops). The pass finds issues with no priority or two priorities, and open issues that a merged PR already completed.

## Exemptions

- Roadmap and planning issues (for example #3 "create product roadmap") are read, not queried; they stay open as trackers.
- An issue waiting on hardware or an owner decision is not wrong for being old.

## Notes

- No bot labels issues on open. Dependabot PRs carry `dependencies`/`github_actions`/`python`; ignore them.
- Issues #25-#30 use `[P0]`..`[P2]` title prefixes instead of priority labels: recommend adding the matching label (the owner decides whether to strip the prefix).
