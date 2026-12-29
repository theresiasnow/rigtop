# Graywolf as an alternative to Direwolf

Status: approved 2026-12-29 and built.

## Why

The operator has both modems installed and wants the config to decide which one rigtop uses, with
Graywolf handled the way Direwolf is today: started on demand, stopped afterwards, shown in the TUI.

## What the operator sees

```toml
[modem]
use = "graywolf"                          # or "direwolf" (default: existing configs do not change)

[graywolf]
host = "127.0.0.1"
port = 8001                               # KISS TCP port set up in Graywolf
install_path = 'C:\Program Files\Graywolf'  # leave out to connect only and never start it
aprs_config = 'C:\ProgramData\Graywolf\graywolf.db'      # Graywolf database for :aprs on
packet_config = 'C:\ProgramData\Graywolf\packet.db'      # optional, for :packet on
receive_config = 'C:\ProgramData\Graywolf\receive.db'    # optional, for ISS packet with :sat
```

- A `[[rig]]` can override the choice with `modem = "graywolf"` and `[rig.graywolf]`, following the same
  rules as `[rig.direwolf]`.
- `:aprs`, `:packet` and `:dw` act on the selected modem. `:modem` is a second name for `:dw`.
- The log pane, title badge and Connections panel name the modem that is in use.
- `--no-direwolf` keeps its meaning for either modem: connect, do not start.

Graywolf is set up once in its own web page. rigtop only picks a database (`graywolf -config`).

## Differences from Direwolf

rigtop can rewrite Direwolf's text config. It cannot do that with Graywolf's database, so:

| Situation | With Graywolf |
|---|---|
| `:beacon off` or `--no-beacon` | Graywolf is not started unless the database is `receive_config`; if it is already running, it is stopped. The reason is shown. `:beacon` still controls APRS-IS. |
| `:sat`, voice/SSTV/CW channel | Graywolf is stopped before tuning and started again once the rig is back. |
| `:sat`, packet channel | Runs `receive_config` during the pass. Without one: stopped, listening without decoding. |
| Graywolf was started outside rigtop | `:sat` refuses to tune, and `:aprs on` does not start a second one. |

`receive_config` is the operator's statement that the database has no PTT. rigtop cannot check it, and
the README will say so.

## Rules

- One modem at a time. rigtop never starts both and never falls back to the other one.
- No Graywolf password or REST calls in rigtop. Its APRS messaging is not used.
- Stopping asks Graywolf to shut down cleanly first, so that it can release PTT, and makes sure its
  `graywolf-modem` child process ends too. On Windows that is Ctrl+Break in rigtop's own console:
  Graywolf 0.14.14 does not react to Ctrl+C from a pseudo console, which is how Direwolf is run.
- Nothing starts when rigtop starts, as today.

## Approaches

- **A. Launcher with a database per purpose (chosen).** Closest to the Direwolf handling, no
  credentials, does not depend on Graywolf's API.
- **B. A plus the REST API** to mute Graywolf during a pass. Nicer for ISS packet, but needs the
  password, and the documented call may only mute the iGate. Can be added later.
- **C. Connect only.** Works today by pointing `[direwolf] port` at Graywolf, but nothing is started,
  stopped or silenced.

## How it is built

`GraywolfLauncher` offers what the TUI and `SatService` already use on `DirewolfLauncher`: `running`,
`active_config`, `source_config`, `switch_config`, `start`, `stop`. Each launcher says whether it can
turn beacons off and how it becomes receive only, so callers do not test for a vendor. The KISS client
is shared. No new dependency.

## Checks

- Tests with a fake Graywolf process for every row in the table above, plus the existing Direwolf tests
  unchanged.
- By hand with the installed Graywolf, using a temporary database without audio or PTT: starts, stops,
  leaves no process behind, and the KISS port answers.
- Left for the operator: decoding with a real radio.

## Not included

Changes to aprsd, transmitting through Graywolf from rigtop, and creating Graywolf databases.
