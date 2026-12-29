## v0.26.1 (2026-12-29)

### Fix

- **rig**: read Icom answers with CI-V echo on, restart a crashed rigctld (#100)

## v0.26.0 (2026-12-29)

### Feat

- **modem**: Graywolf as an alternative to Direwolf (#99)

## v0.25.0 (2026-12-29)

### Feat

- **rig**: choose FIL1-3 and set the filter width (#98)

## v0.24.1 (2026-12-29)

### Fix

- **tui**: show [set] and [aprs] in the help popup (#97)

## v0.24.0 (2026-12-28)

### Feat

- **rig**: check the radio's clock at startup and set it from the PC (#96)

## v0.23.0 (2026-12-28)

### Feat

- **rigctld**: read the IC-705's own GPS with CI-V 23 00 (#95)

## v0.22.0 (2026-12-28)

### Feat

- **sat**: show satellite passes and follow them with the rig (receive only) (#94)

## v0.21.0 (2026-12-28)

### Feat

- **config**: add [aprs] qsy_on_start to leave the rig alone at startup (#93)

## v0.20.3 (2026-12-28)

### Fix

- **rig**: keep the mode when the rig rejects the APRS or packet frequency (#91)

## v0.20.2 (2026-12-28)

### Fix

- **tui**: quit promptly instead of waiting for the propagation thread (#89)

## v0.20.1 (2026-12-28)

### Fix

- **shutdown**: release PTT and stop rigctld when the terminal is closed or rigtop is killed (#87)

## v0.20.0 (2026-12-21)

### Feat

- **aprsd**: read the bearer token from token_file (#83)

## v0.19.1 (2026-12-21)

### Fix

- **tui**: dock the command line; clearer no-GPS-source hint (#81)

## v0.19.0 (2026-12-20)

### Feat

- **aprsd**: post the rig's own fix to aprsd POST /v1/position (#79)

## v0.18.0 (2026-12-20)

### Feat

- **aprsd**: GPS source picker backed by aprsd own-position selection (#73)

## v0.17.0 (2026-12-20)

### Feat

- **tui**: ':' jumps to the command line and a leading ':' is accepted (#74)

## v0.16.0 (2026-12-20)

### Feat

- **aprsd**: follow the event stream after the snapshot, resume and resync (#67)

## v0.15.1 (2026-12-20)

### Fix

- **aprsis**: stop the receiver spinning when the server closes the connection (#65)

## v0.15.0 (2026-12-20)

### Feat

- **config**: per-rig [rig.direwolf] overlay on the global [direwolf] (#62)

## v0.14.0 (2026-12-20)

### Feat

- **config**: support radios without CAT control with has_cat = false (#61)
- **zones**: look up the country from the city data without importing scipy (#59)

### Fix

- **shutdown**: close the APRS-IS socket before joining and reap a killed rigctld (#60)

## v0.13.0 (2026-12-19)

### Feat

- **aprsd**: read GET /v1 for version and capabilities, isolate failures (#57)

## v0.12.3 (2026-12-19)

### Fix

- **aprsis**: stop the legacy sink acking or retrying while aprsd owns messaging (#56)

## v0.12.2 (2026-12-19)

### Fix

- **cli**: write UTF-8 to stdout and stderr so the banner survives redirects (#52)

## v0.12.1 (2026-12-19)

### Refactor

- **aprsd**: rename the aprstop integration to aprsd (#49)

## v0.12.0 (2026-12-19)

### Feat

- **aprstop**: send :msg through aprstop when [aprstop] is enabled (#42)

## v0.11.0 (2026-12-19)

### Feat

- **aprstop**: show the aprstop inbox in the Messages panel (read-only) (#41)

## v0.10.3 (2026-12-19)

### Fix

- **aprs**: make outgoing messaging truthful and thread-safe (#40)

## v0.10.2 (2026-12-19)

### Fix

- **civ_proxy**: use RigctldSource so set commands are ACKed only on RPRT 0 (#37)
- **tui**: add --no-mouse / general.mouse so terminal text selection works (#36)

## v0.10.1 (2026-12-19)

### Fix

- serialize rigctld requests and verify PTT release (#31)

## v0.10.0 (2026-03-26)

### Feat

- **tui**: add VHF/UHF band conditions and aurora column to propagation panel (#19)

## v0.9.0 (2026-03-26)

### Feat

- **tui**: add propagation panel with solar indices and band conditions (#18)

## v0.8.0 (2026-03-26)

### Feat

- **app**: add CQ zone to console output and :info command (#16)

## v0.7.3 (2026-03-24)

## v0.7.2 (2026-03-24)

### Fix

- **build**: add freeze_support() and limit OpenBLAS threads for PyInstaller

## v0.7.1 (2026-03-24)

## v0.7.0 (2026-03-24)

### Feat

- **build**: PyInstaller + Inno Setup Windows installer
- **gps**: auto-reconnect GPS2IP fallback every 30s
- **rigctld**: show connected CAT client names in connection bar
- **config**: per-rig rigctld config and --rig startup selection

### Fix

- **except**: correct bare except clauses to tuple form

## v0.6.1 (2026-03-22)

## v0.6.0 (2026-03-22)

### Feat

- **config**: per-rig capability hints for multi-radio support

## v0.5.0 (2026-03-22)

### Feat

- **direwolf**: control TBEACON via rigtop-owned derived config

## v0.4.1 (2026-03-22)

### Fix

- **tui**: make :beacon work without APRS-IS sink (Direwolf TBEACON)

## v0.4.0 (2026-03-21)

### Feat

- **tui**: rig control pane with waterfall and DSP controls
- name field for sinks; nmea label + toggle all instances
- add gpsd toggle command; clarify nmea vs gpsd in help/placeholder
- beacon respects rigtop.toml setting
- show beacon on/off indicator in station panel
- print shutdown progress to console on quit
- add :beacon [on|off] runtime toggle for APRS-IS position beaconing
- show traffic/messages panes in packet mode
- move rigctld to ConnectionBar; add :send alias; reorder panes
- restore APRS traffic and message panes (shown only in APRS mode)
- add CQ/IARU zones, country from GPS; align ConnectionBar columns
- Textual TUI with full command system, sink toggles, and badge fixes
- static GPS fallback + enabled flag for GPS sources\n\nAdd [gps_static] config section with lat/lon/alt for fixed stations\nwhen neither rig GPS nor gps2ip fallback have a fix.\n\nBoth [gps_fallback] and [gps_static] now support an `enabled` field\n(default true) to toggle without removing the config section."
- Direwolf KISS client, TUI layout overhaul, ruff linting\n\nNew features:\n- Direwolf KISS TCP client for local RF APRS decodes (3-color scheme:\n  yellow=RF-local, green=RF-gated, cyan=internet-only)\n- TUI Station pane: radio name, altitude, uptime counter\n- Position dataclass now includes optional altitude\n- Altitude parsed from rigctld and gps2ip (GGA) responses\n\nTUI improvements:\n- Symmetric layout: Rig/Meters | Station side-by-side\n- Connections panel now full-width row below top panels\n- Removed log pane (TuiLogBuffer, :log/:clear commands)\n- Renamed GPS pane to Station\n\nCode quality:\n- Added ruff linter (E/F/W/I/UP/B/SIM/RUF rules)\n- StrEnum for all enum classes (Python 3.14)\n- Sorted imports, datetime.UTC, collections.abc.Callable\n- Added *.log to .gitignore"
- add GPS sinks (direwolf, gpsd) and TUI connections pane\n\n- Add direwolf NMEA sink with TCP and serial port modes\n- Add gpsd-compatible JSON protocol sink (v3.14)\n- Add pyserial as regular dependency for Windows COM port output\n- Add connections() method to PositionSink for status reporting\n- Add Connections pane to TUI showing COM/TCP/UDP client status\n- Add CLI flags for --direwolf, --gpsd and their options\n- Add atexit handler for rigctld cleanup\n- Configure sinks: direwolf COM10/COM12, gpsd :2947, wsjtx :2237"
- k9s-style command bar, rigctld stderr capture, new commands
- dynamic log panel that fills remaining terminal height
- add serial port and PTT config support for rigctld

### Fix

- **tui**: gate :packet on behind bbs.enabled; fix misleading docs
- **tui**: prevent ATT/Pre/NB/NR from resetting after button press (#11)
- **tui**: restore beacon indicator for disabled AprsIS sinks
- show all sink toggles in command bar placeholder
- restore packet on/off in command bar placeholder
- beacon indicator requires sink connected AND enabled
- beacon defaults to false — opt-in, not opt-out
- station panel — tab-stop columns, split Grid/Zones/Country, add Pos label
- clean up station panel — remove duplicate coords, align labels
- add beacon to command bar placeholder
- show "(no packets received)" in packet mode instead of "(no APRS traffic)"
- add :send tooltip — placeholder, help text, and suggester hint
- give CI-V proxy its own rigctld connection to prevent HRD lockups

### Refactor

- move name + enabled to PositionSink base class
- remove beacon field — sink enabled controls beacon state
- extract classes/functions from app.py and cli.py, expand linting
- move main.py into package, add :data and :aprs QSY commands
- package structure with source/sink abstractions and CLI
