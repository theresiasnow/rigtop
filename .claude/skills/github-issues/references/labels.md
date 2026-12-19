# rigtop label scale

## Query values

```
priority-labels: p0 p1 p2 p3
parked-labels: none
needs-triage-label: none
```

## Priority

Exactly one per issue, by consequence if left alone (not effort).

| Label | Meaning |
|---|---|
| `p0` | The transmitter is keyed when it should not be, or stays keyed; the rig is sent CAT commands that transmit off-band or with a wrong frequency, mode, power, callsign or SSID; a credential or APRS-IS passcode leaks; a false position is published to APRS-IS. Fix first. |
| `p1` | The app does not start (it fails safe), or a core source or sink (rigctld, GPS, APRS-IS, Direwolf, NMEA, gpsd) is wrong or drops data with no workaround. |
| `p2` | A feature, improvement or a bug with a workaround. The default for enhancements. |
| `p3` | Cleanup, docs, hardening, nice-to-have. |

Existing issues carry the priority only in a `[P0]`..`[P2]` title prefix. A new issue uses the label and no prefix.

## Type labels

Exactly one: `bug`, `enhancement`, `documentation`, `question`. These exist today. `duplicate`, `invalid` and `wontfix` are close reasons, not types. `dependencies`, `github_actions` and `python` are bot labels (Dependabot); leave them.

## Area labels

None yet. Do not invent any; a sink or source name goes in the title.

## Other labels

- `in progress`: set by `scripts/claim_issue.sh` as a signal only (the comment marker is the lock). Not a type or priority.
