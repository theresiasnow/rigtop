# rigtop

Ham radio rig dashboard — GPS, frequency, mode, and meters via Hamlib rigctld.

Full-screen TUI with rig control, meter bars, GPS position, Maidenhead grid,
APRS (RF + internet), and GPS forwarding to external apps.
Auto-starts `rigctld`, auto-falls back to GPS2IP when the rig has no GPS fix.

## Features

- **TUI dashboard** — full-screen rich terminal UI with GPS, rig meters, APRS traffic, and connection status
- **Rig control** — frequency, mode, passband, PTT, and meter readings (ALC, SWR, S-meter, power, etc.) via rigctld
- **GPS** — position from rig via rigctld, with iOS GPS2IP fallback
- **APRS-IS** — beacon live GPS to APRS-IS (aprs.fi), receive nearby traffic with server-side filter
- **Direwolf RF** — receive local APRS RF decodes from Direwolf via KISS TCP
- **NMEA output** — feed GGA+RMC sentences to Direwolf, PinPoint, or any NMEA consumer via serial or TCP
- **gpsd server** — gpsd-compatible JSON server (protocol 3.x) for Xastir, YAAC, cgps, gpspipe, etc.
- **WSJT-X** — sends Maidenhead grid locator via UDP
- **Console** — plain text output mode with optional NMEA sentences
- **rigctld launcher** — auto-starts rigctld from config (model, serial port, baud, PTT)
- **CI-V proxy** — Icom CI-V serial proxy so HRD/other CAT software shares the rig via rigctld
- **TUI commands** — vim-style `:command` interface for rig control, APRS toggling, log filtering
- **Satellites** — next passes of the ISS and FM satellites, with receive-only tuning and Doppler correction (`:sat`)
- **TX watchdog** — forces PTT off if the radio transmits continuously beyond a timeout (protects against stuck TX)

## Terminal

The TUI requires a terminal with **24-bit colour (truecolor)** and **UTF-8** support.
A minimum width of **120 columns** is recommended for the full layout.

| Platform | Recommended | Notes |
|----------|-------------|-------|
| Windows | [Windows Terminal](https://aka.ms/terminal) | Ships with Windows 11; free from Microsoft Store. Required — old `cmd.exe` and the default PowerShell window do not support truecolor. |
| macOS | [iTerm2](https://iterm2.com/) | Terminal.app works from macOS Mojave (10.14). |
| Linux | Any modern terminal | Gnome Terminal, Konsole, Kitty, Alacritty, xterm-256color all work. |
| SSH | Any of the above | Truecolor follows the *client* terminal — set `TERM=xterm-256color` or `COLORTERM=truecolor` if colours look wrong. |

**Windows note:** If you installed rigtop via the `.exe` installer, launch it from **Windows Terminal**
(`wt rigtop`) for the best experience. Right-click the Start menu shortcut → *Open file location*,
then drag the shortcut onto a Windows Terminal tab.

## Prerequisites

- Python 3.14+, [uv](https://docs.astral.sh/uv/)
- [Hamlib](https://hamlib.github.io/) with `rigctld` on PATH
- (Optional) [GPS2IP](https://apps.apple.com/app/gps-2-ip/id408625926) iOS app for fallback GPS
- (Optional) [Direwolf](https://github.com/wb2osz/direwolf) for APRS RF
- (Optional) [VSPD](https://www.eltima.com/products/vspdxp/) or com0com for virtual serial port pairs (Windows)

## Setup

```bash
uv sync
```

This also installs the Python packages rigtop needs (listed in `pyproject.toml`). One of them does
the orbit math for `:sat`: [sgp4](https://pypi.org/project/sgp4/) (MIT), which computes satellite
positions locally from the CelesTrak orbits. It needs no other packages and no network access. After
updating from a version without satellites, run `uv sync` again to get it.

## Quick start

```bash
# Just run it — TUI + meters + all sinks from rigtop.toml
uv run rigtop

# Plain console output instead of TUI
uv run rigtop --console

# Skip auto-starting rigctld (already running externally)
uv run rigtop --no-rigctld

# Disable GPS fallback
uv run rigtop --no-gps

# Disable rig meters
uv run rigtop --no-meters

# Verbose logging (DEBUG also sets rigctld -vvvvv)
uv run rigtop --log-level DEBUG

# Read once and exit
uv run rigtop --once --console

# Explicit config file
uv run rigtop -c /path/to/rigtop.toml
```

## Configuration

Copy `rigtop.example.toml` to `rigtop.toml` and edit. The file is auto-discovered
in the current directory. CLI flags override config values.

See [rigtop.example.toml](rigtop.example.toml) for a fully commented reference.

### General settings

```toml
[general]
interval = 2.0        # poll interval in seconds
once = false          # read once and exit
meters = true         # show rig meters
log_level = "WARNING"  # DEBUG, INFO, WARNING, ERROR
```

### Rig connection

```toml
[rig]
name = "default"
host = "127.0.0.1"
port = 4532
```

### rigctld launcher

Auto-starts `rigctld` as a subprocess. Remove this section or use `--no-rigctld` to skip.

```toml
[rigctld]
model = 3085           # Hamlib model (3085 = IC-705)
serial_port = "COM9"   # COM port or /dev/ttyUSB0
baud_rate = 19200
data_bits = 8
stop_bits = 1
serial_parity = "None"    # None, Odd, Even, Mark, Space
serial_handshake = "None" # None, XONXOFF, Hardware
dtr_state = "Unset"       # Unset, ON, OFF
rts_state = "Unset"       # Unset, ON, OFF
ptt_type = "RIG"          # RIG, RIGMICDATA, DTR, RTS, Parallel, CM108, GPIO, GPION, None
ptt_pathname = ""          # PTT device path (blank = same as rig)
ptt_share = false          # share PTT port with other apps
```

### GPS fallback

Falls back to iOS GPS2IP when the rig has no GPS fix. Remove this section or use `--no-gps` to disable.

```toml
[gps_fallback]
host = "192.168.1.100"
port = 11123
```

### APRS settings

QSY rig to the APRS frequency and mode when `:aprs on` is used and, with `enabled = true`, when
rigtop starts. Set `qsy_on_start = false` to leave the rig alone at startup. Optional.

```toml
[aprs]
enabled = false       # true: also QSY when rigtop starts
freq = 144.800        # MHz (EU: 144.800, NA: 144.390)
qsy_mode = "FM"
qsy_on_start = true   # false: QSY only on :aprs on, even when enabled
```

### Packet BBS

Quick QSY to a packet BBS frequency via `:packet on`. Saves and restores previous freq/mode. Optional.

```toml
[bbs]
enabled = true        # set false to disable :packet on
freq = 144.675        # packet frequency in MHz
mode = "PKTFM"        # rig mode (PKTFM = 1200 baud FM)
```

### Static GPS position

Hard-coded position used when neither rig GPS nor fallback have a fix. Useful for fixed/home stations.

```toml
[gps_static]
enabled = true
lat = 59.329          # latitude (decimal degrees)
lon = 18.069          # longitude (decimal degrees)
alt = 28.0            # altitude in metres (optional)
```

### Direwolf

Receive local RF APRS decodes from Direwolf. Packets decoded by your radio appear
in the APRS pane in yellow. Optional — remove this section if you don't run Direwolf.
Set `install_path` to let rigtop start/stop Direwolf on demand (:aprs on / :bbs on).

```toml
[direwolf]
host = "127.0.0.1"
port = 8001           # Direwolf KISS TCP port
install_path = "c:\\direwolf"  # set to enable launcher
```

### Graywolf instead of Direwolf

`[modem] use` decides which modem rigtop uses. Without it that is Direwolf, as before.

```toml
[modem]
use = "graywolf"      # or "direwolf"

[graywolf]
host = "127.0.0.1"
port = 8001           # the KISS TCP port set up in Graywolf
install_path = 'C:\Program Files\Graywolf'            # leave out to connect only, never start it
aprs_config = 'C:\ProgramData\Graywolf\graywolf.db'  # for :aprs on
# packet_config  = 'C:\ProgramData\Graywolf\packet.db'   # for :packet on
# receive_config = 'C:\ProgramData\Graywolf\receive.db'  # cannot transmit; for :sat iss
# extra_args = ["-http", "127.0.0.1:8081"]
```

One radio can differ from the others: set `modem = "graywolf"` in its `[[rig]]` block. A
`[rig.graywolf]` block is laid over `[graywolf]` in the same way as `[rig.direwolf]`.

Set Graywolf up once in its own web page: sound card, PTT, and a KISS interface of type TCP on
`port`. After that `:aprs`, `:packet` and `:dw` (or `:modem`) work as with Direwolf: Graywolf is
started when needed and stopped afterwards. Rigtop runs one modem at a time and never falls back to
the other one.

Rigtop cannot change Graywolf's settings, only choose a database (`*_config`). Therefore:

- **Beacons off** (`:beacon off`, `--no-beacon`): Graywolf is not run, because it could still send
  the beacons set up in it. Only `receive_config` is allowed then.
- **Satellites:** Graywolf is stopped during a pass and started again afterwards. For ISS packet it
  runs `receive_config`; without one rigtop listens but nothing is decoded.
- **`receive_config` is your word that it cannot transmit.** Make a second database, set PTT to
  `none` on every channel and turn beacons, digipeater and iGate transmit off. Rigtop cannot check it.
- **A Graywolf started outside rigtop** cannot be silenced, so `:sat` does not tune while one runs,
  and rigtop does not start a second one.

### TX watchdog

Forces PTT off if the radio transmits continuously for longer than `tx_timeout` seconds.
Protects against stuck TX from VOX loops, stuck PTT buttons, or software bugs.
After forcing PTT off it waits ~1.2 s (Hamlib caches PTT for 1 s) and only counts the release
if PTT reads back as RX. A failed release is retried every poll and shown in the TUI as
**⚠ PTT RELEASE FAILED** (with a 30 s error notification). If the radio keys up again right
after releases, the TUI shows **⚠ RE-KEYING**. An unknown PTT state is shown as `? PTT unknown`;
a TX already in progress keeps being timed through a comms loss. In console mode the watchdog
prints `!! TX WATCHDOG` lines instead.
The readback is only as reliable as the rig's CAT PTT status — for rigs that cannot report PTT,
a release is reported on a best-effort basis. The radio's own TX time-out remains the
independent safeguard.
Remove this section to disable.

```toml
[watchdog]
tx_timeout = 120   # seconds (minimum 10, default 120)
```

### Sinks

Sinks are output destinations. Use `[[sink]]` (double brackets) for each one.
Multiple sinks run simultaneously. Set `enabled = false` to disable a sink without removing it.
Add `name = "label"` to distinguish multiple instances of the same type in the connection bar.

```toml
# Full-screen TUI dashboard (default)
[[sink]]
type = "tui"

# WSJT-X grid locator via UDP
[[sink]]
type = "wsjtx"
port = 2237

# NMEA GPS feed via serial (Windows — virtual COM port pair)
[[sink]]
type = "nmea"
name = "Direwolf"
device = "COM10"      # rigtop writes here; consumer reads the other end

# NMEA GPS feed via TCP (Linux)
[[sink]]
type = "nmea"
port = 10110          # Direwolf: GPSNMEA host=localhost:10110

# gpsd-compatible JSON server
[[sink]]
type = "gpsd"
port = 2947           # gpspipe -w localhost:2947

# APRS-IS beacon + receiver
[[sink]]
type = "aprsis"
enabled = false       # set true to connect at startup
callsign = "N0CALL-1"
server = "euro.aprs2.net"
passcode = "12345"
interval = 120                      # beacon interval in seconds (min 30)
comment = "rigtop"
aprs_filter = "r/59.2/18.1/200"    # server filter (blank = auto from GPS)

# Icom CI-V proxy — lets HRD/other CAT software share the rig via rigctld
# [[sink]]
# type = "civ_proxy"
# device = "COM14"      # virtual serial port (rigtop writes here)
# baudrate = 19200
# rig_name = "IC-705"   # used for auto CI-V address lookup

# Plain console output
# [[sink]]
# type = "console"
# nmea = false
```

## Sink types

| Type | Protocol | Default port | Description |
|------|----------|-------------|-------------|
| `tui` | — | — | Full-screen terminal dashboard (default) |
| `console` | — | — | Plain text output to stdout |
| `wsjtx` | UDP | 2237 | Maidenhead grid locator to WSJT-X |
| `nmea` | TCP or serial | 10110 | NMEA GGA+RMC sentences for Direwolf, PinPoint, etc. |
| `gpsd` | TCP (JSON) | 2947 | gpsd protocol 3.x server for Xastir, YAAC, cgps |
| `aprsis` | TCP | 14580 | APRS-IS position beacon + traffic receiver |
| `civ_proxy` | serial | — | Icom CI-V proxy — share rig with HRD/other CAT via rigctld |

### NMEA sink

The NMEA sink outputs standard GGA and RMC sentences. Two modes:

- **TCP** (default): Listens on a port; clients connect to receive sentences.
  Works on all platforms. Direwolf config: `GPSNMEA host=localhost:10110`
- **Serial**: Writes to a COM/tty port. Required for Windows Direwolf.
  Use a virtual serial port pair (VSPD or com0com) — rigtop writes one end,
  the consumer reads the other. Direwolf config: `GPSNMEA COM11`

### gpsd sink

Implements the gpsd JSON protocol (subset): `VERSION`, `WATCH`, `DEVICES`, `POLL`, `TPV`.
Compatible with any gpsd client library: `gpspipe -w`, `cgps -s`, Xastir, YAAC, libgps.

### APRS-IS sink

Connects to an APRS-IS Tier 2 server and:
- **Beacons** live GPS position at the configured interval (minimum 30s)
- **Receives** nearby APRS traffic using a server-side filter
- Auto-generates a range filter from the first beacon position if none is configured
- Displays incoming traffic in a dedicated TUI pane
- Tracks receive count and connection status; shows **APRS IG** badge in title bar when connected
- `:beacon on/off` controls outgoing position sends without disconnecting the receiver

## TUI commands

The TUI uses a vim-style command interface. Press `:` to enter command mode.

| Command | Arguments | Description |
|---------|-----------|-------------|
| `:freq` | `[Hz\|MHz]` | Show or set rig frequency. Values < 1 MHz are treated as MHz. |
| `:mode` | `[MODE [passband]]` | Show or set rig mode (FM, USB, LSB, CW, AM, …) |
| `:fil` | `[1\|2\|3]` | Show or choose FIL1-3 (IC-7300 and IC-705, see below) |
| `:width` | `[Hz]` | Show or set the width of the filter in use, e.g. `:width 500` (see below) |
| `:data` | `[on\|off]` | Toggle data mode (e.g. USB → PKTUSB, FM → PKTFM) |
| `:vol` `:rf` `:sql` `:mic` `:pwr` | `[0-100]` | Show or set volume, RF gain, squelch, mic gain or power in % |
| `:att` | `[off\|dB]` | Show or set the attenuator |
| `:pre` | `[off\|on]` | Show or set the preamp |
| `:aprs` | `[on\|off]` | Show status or toggle all APRS sinks (NMEA + APRS-IS) |
| `:aprsis` | `[on\|off]` | Toggle APRS-IS (internet gateway) only |
| `:packet` | `[on\|off]` | QSY to packet BBS frequency/mode and start Direwolf |
| `:nmea` | `[on\|off]` | Toggle all NMEA sinks |
| `:gpsd` | `[on\|off]` | Toggle gpsd server sink |
| `:civ` | `[on\|off]` | Toggle CI-V proxy sink |
| `:wsjtx` | `[on\|off]` | Toggle WSJT-X grid updates |
| `:beacon` | `[on\|off]` | Enable/disable outgoing APRS-IS position beacon |
| `:dw` / `:modem` | `[aprs\|packet]` | Show the state of the modem (Direwolf or Graywolf) or start it with a profile |
| `:msg` / `:send` | `CALL text` | Send an APRS message via APRS-IS |
| `:gps` / `F2` | | Choose the own-position (GPS) source through aprsd (see below) |
| `:clock` | `[set]` | Compare the radio's clock with the PC, or set it (see below) |
| `:sat` | `[<name> [channel]\|off]` | Satellite passes; tune to one and follow its Doppler (see below) |
| `:scan` | | Scan LAN for radio services (rigctld, etc.) |
| `:info` | | Show rig connection info, frequency, mode, grid |
| `:help` | | Show command list |
| `:q` / `:quit` | | Exit rigtop |

Press `:` from any pane to jump to the command line (the colon itself is not typed). On the command line `:` is an ordinary character, and a leading `:` in a command (`:msg ...`, `:q`) is accepted. Tab completion is supported. Press `Esc` to cancel.

### GPS source (aprsd)

With `[aprsd]` enabled, a line under the position panel shows which own-position source aprsd is
using: `aprsd GPS: tbeam · fix · 3s · JO99bc` (source, fix state, age, Maidenhead locator; no
coordinates). Press `F2` (or `:gps`, or click the line) to choose:

- **Auto**: aprsd uses the best source that has a valid fix, in its preference order.
- **A named source**: aprsd uses only that source. If it has no fix the line says
  `pinned: lilygo, no fix`; there is no silent fallback, and the confirmation says so too.
- In Auto, `u` / `d` move the highlighted source up / down in the preference order.

This changes aprsd's own position only; rigtop's APRS-IS beacon and its NMEA/gpsd/WSJT-X outputs
keep using rigtop's own position (rigctld → GPS2IP → static).

The picker opens on the current choice and lists every source with its type, state and age. One
change is sent at a time; keys pressed while aprsd has not answered yet are ignored. A rejected
change shows aprsd's own error text (including `storage_unavailable`, when aprsd could not save
the choice; nothing changed, and rigtop re-reads aprsd's state). If aprsd does not answer in time
or the connection drops after the request was sent, the message says the selection *may have been
applied*, and the line follows whatever aprsd reports next. A fixed (static) source shows `fixed`
instead of an age. When aprsd reports a note about the saved choice (for example a pinned source
that is no longer configured), the picker shows it.

While aprsd is not answering, the line reads `aprsd GPS: unknown (aprsd not answering; last:
tbeam, 10m ago)` instead of showing the last fix as current, and the picker will not open (an
open picker shows the error and lists states and ages as unknown). The picker is offered only when
aprsd advertises `position_selection`; with an aprsd that cannot switch sources, or none running,
rigtop keeps working and `F2` says why it is unavailable. With `--console` only the same one-line
summary is printed, when the source, fix state, selection or note changes (not as the reading
ages). Polling uses `[aprsd] poll_interval` (at least 2 s); rigtop only calls aprsd's REST API for
this and never opens a GPS device itself.

### Filters

On an IC-7300 or IC-705 the button under `Data` shows the filter in use and its width, for example
`FIL2 2400`. Press it to step through FIL1, FIL2 and FIL3, or use `:fil 1`, `:fil 2`, `:fil 3`.

- `:width 500` changes the filter in use and leaves the mode alone. The radio **remembers** it, as if
  it had been set on the front panel. SSB and CW take 50 to 3600 Hz, RTTY 50 to 2700, AM 200 to 10000.
- FM widths are fixed (15, 10 and 7 kHz): use `:fil`.
- Nothing is changed during TX. rigtop reads the result back from the radio and shows that.
- rigtop asks the radio with CI-V through rigctld. If it says that the radio did not answer, set
  the CI-V address to its default (94h for the IC-7300, A4h for the IC-705). CI-V USB Echo Back can be
  on or off, but restart rigtop after changing it: Hamlib only checks it when it opens the radio.
- Other radios have `:width` only, through Hamlib.

### Radio clock

For a radio that forgets the time when it is off, e.g. an IC-7300 with a worn-out backup battery:

```toml
[[rig]]
name = "ic-7300"
sync_clock = true   # default false
```

At startup rigtop then compares the radio's clock with the PC and sets it if it is wrong. If the radio
is off, the check waits until it answers. `:clock` shows both clocks, `:clock set` sets it by hand.

- The radio takes no seconds, so rigtop sends the time as the next minute starts (up to 60 s later).
- It sets local time and the UTC offset, then reads the clock back. It never does so during TX.
- A radio you keep on UTC is left alone as long as its UTC offset is 0 and the time is right. For the
  same reason a change to or from summer time is not corrected by itself: use `:clock set`.
- It needs a radio whose clock Hamlib can set, such as the IC-7300, IC-705 and IC-9700, and a PC with
  the right time.

### Satellites

`:sat` shows the next passes of the ISS and a few FM satellites over your position, in place of
the Propagation panel. `:sat iss` tunes the rig when the ISS rises, follows the Doppler shift
until it sets, and then puts the old frequency and mode back. `:sat off` does that right away.

| Command | What it does |
|---------|--------------|
| `:sat` | Show or hide the panel |
| `:sat iss` | Receive packet (APRS) from the ISS on 437.825 MHz, decoded by Direwolf if configured |
| `:sat iss voice` | The ISS voice repeater downlink. Also `sstv` (145.800) and `sstv-uhf` (437.550) |
| `:sat so-50` | Another satellite: `so-50`, `ao-91`, `po-101`, `rs-44` (CW beacon) |
| `:sat off` | Stop and restore the rig |

- **Receive only.** rigtop never keys the radio for this, and does not retune while the rig is
  transmitting or its PTT state is unknown. During a pass, the Direwolf that rigtop runs has PTT,
  beacons and digipeating removed from its config. rigtop **cannot** silence anything else that can key
  the radio, such as a Direwolf or Graywolf you started yourself: stop its beacons first.
- Turning the VFO by more than 500 Hz ends the tracking and leaves the rig where you put it.
- Quitting rigtop during a pass leaves the rig on the satellite frequency.
- Orbits come from [CelesTrak](https://celestrak.org/), at most twice a day, and only once you use
  `:sat` (or set `show`). They are saved, so passes also work offline; the panel warns when they are
  more than a week old.
- The ISS sometimes changes frequency or switches its radios off. Check
  [ARISS](https://www.ariss.org/) and override a channel if needed:

```toml
[satellites]
show = true             # show the panel at startup (default false)
min_elevation = 10      # hide passes that stay lower than this (degrees)

[[satellites.channel]]  # replaces the built-in channel with the same sat and name, or adds one
sat = "ISS"
norad = 25544           # NORAD catalog number
name = "aprs"
freq = 145.825          # downlink in MHz
mode = "FM"
packet = true           # run Direwolf (receive only) during the pass
```

### Posting the radio's own fix to aprsd (optional)

RigTop owns the rigctld session, so it can hand the radio's own GPS fix (for example the IC-705's)
to aprsd. It is **off by default**:

```toml
[aprsd]
enabled = true
token_file = "~/.config/aprsd/token"   # aprsd's token file; or inline: token = "..."
post_position = true        # default false
post_source = "ic705"       # the aprsd source name: ^[a-z0-9][a-z0-9_-]{0,31}$
post_interval = 5           # seconds between posts: 2 to 15 (default 5)
```

A relative `token_file` is resolved against the config file's folder, and `~` is expanded. Set
`token` or `token_file`, not both. The file is read at startup and must hold a single token on one
line. If it cannot be used, no aprsd client starts: the Messages panel and `:msg` show why,
messaging does not fall back to the `aprsis` sink, and there is no GPS source line or rig-fix
posting until rigtop is restarted with a usable file.

aprsd must have a matching source of `type = "api"` (`[[position.source]] name = "ic705"`, or the
legacy form, which is **off unless enabled**: `[position.ic705]` with `enabled = true` and
`mode = "api"`; without `enabled = true` aprsd answers 409). RigTop checks GET /v1 for the
`position` capability and then sends `POST /v1/position` with
`{lat, lon, time, source, kind: "local", alt?}`.

- **Only the rig's own fix is posted**: the IC-705's GPS, read with its CI-V command `23 00` on
  the rigctld session RigTop already has (Hamlib itself has no command for it). Keep its CI-V
  address at the default A4h, and connect it by USB: IC-705 firmware is reported not to answer `23 00` over Wi-Fi. Never RigTop's static position, the
  GPS2IP fallback, or anything from APRS traffic. If the radio has no position, nothing is posted,
  so aprsd's `max_age` (default 30 s) lets the source go stale honestly. Non-finite numbers,
  out-of-range latitude/longitude and 0,0 are never posted; an altitude outside -1000..100000 m is
  left out of the post.
- **The radio's report carries no fix validity.** It has no fix status or satellite count, but it
  does have the GPS time: a position without one, or whose time stands still for 10 s, is not
  used. An IC-705 whose GPS Select is Manual may still answer with the typed position and a
  running clock. That is detected only by **not changing**: a position bit-for-bit identical (lat,
  lon and altitude) for longer than `max(60 s, 12 x post_interval)` is no longer posted (no extra
  CAT traffic), the line says `rig position not changing (no GPS lock?), not posting`, and aprsd's
  `max_age` expires the source honestly. Posting resumes the moment the position changes. A
  receiver with a real lock jitters, so it does not trip this; a perfectly constant answer that is
  in fact live would, which is the price of having no fix status.
- **`time` is the host's UTC clock when RigTop read the position from the rig** (whole seconds,
  ending in `Z`). It is not the satellite time. aprsd refuses a fix more than its `clock_skew`
  ahead or older than its `max_age`, so RigTop and aprsd should agree on the clock (same host:
  they do). A reading is not posted once it is older than 10 s or twice the poll interval plus 1
  s, whichever is longer, and never beyond 20 s (the poll loop stalled). aprsd's per-source
  `max_age` (`[[position.source]] max_age`, else `[position] max_age`, default 30 s) must be
  longer than that age limit plus `post_interval`. RigTop cannot see aprsd's per-source value: a
  reading older than the source's window is refused with `422 invalid_fix` (aprsd then also drops
  that source's earlier fix, which has aged out of such a short window anyway). RigTop shows
  `aprsd refused the rig fix (invalid_fix)`, does not back off for it, and posts the next fresh
  reading on the normal cadence, so the source recovers by itself; configure a longer `max_age` to
  avoid the refusals.
- It reposts every `post_interval` seconds while fresh fixes arrive (never faster than 2 s) and
  posts each reading once, never a time older than the last one posted: if the host clock steps
  back, the line says `rig fix not posted: host clock went back` until readings are newer again.
  It runs in its own thread, so a slow or dead aprsd never delays the poll loop or the TUI.
- The state is shown under the GPS source line (and printed in `--console` when it changes):
  `posting rig fix to aprsd as ic705`, or why not: `aprsd refused: no api-type position source
  named ic705` (409; retried every minute), `aprsd refused: token rejected`, `aprsd refused the rig
  fix (invalid_fix)` (422: retried with each new reading on the normal cadence), `rig fix not
  posted: aprsd unreachable`, or `rig position not changing (no GPS lock?), not posting`. Transport
  failures back off up to 60 s. Each state is logged once per change. In `--console` a line is also
  printed when posting stops (`no rig fix: not posting to aprsd`). Coordinates are never logged or
  shown.
- It needs no extra CAT connection, transmits nothing and does not beacon. `post_position = true`
  needs `[aprsd] enabled = true`: with aprsd off, nothing is posted anywhere.

### TUI title bar badges

| Badge | Colour | Meaning |
|-------|--------|---------|
| **APRS RF** | — | NMEA sink active; Direwolf/PinPoint receiving GPS |
| **APRS IG** | — | APRS-IS internet gateway connected |
| **APRS** | — | APRS mode active without IS or RF detail |
| **⚠ WATCHDOG** | — | TX watchdog tripped — PTT was forced off and read back as RX |
| **⚠ PTT RELEASE FAILED** | — | TX watchdog could not confirm PTT off — retried every poll |
| **⚠ RE-KEYING** | — | Radio keys up again right after watchdog releases — check radio / other software |
| **? PTT unknown** | — | Rig panel: PTT state could not be read (a running TX is still timed) |

### TUI panels

- **Rig / Meters** — frequency, mode, PTT indicator, meter bars (S-meter, ALC, SWR, power, etc.) with colour-coded warnings
- **GPS** — position in degrees/minutes, decimal, Maidenhead grid, GPS source
- **Connections** — status of all sinks (serial, TCP, UDP) with client counts
- **APRS** — incoming APRS traffic feed (yellow = local RF via Direwolf, green = RF-gated via APRS-IS, cyan = internet-only) with packet counts
- **Log** — filtered log output from rigtop and rigctld stderr
- **Command bar** — hint bar showing available commands, status messages

## CLI options

| Flag | Default | Description |
|------|---------|-------------|
| `-c, --config` | auto `rigtop.toml` | Path to TOML config file |
| `--log-level` | `WARNING` | Log level (also controls rigctld verbosity) |
| `--console` | off | Plain console output instead of TUI |
| `--once` | off | Read once and exit |
| `--no-rigctld` | off | Don't auto-start rigctld |
| `--no-gps` | off | Disable GPS fallback |
| `--no-meters` | off | Disable rig meters |

## rigctld

rigtop auto-starts `rigctld` when `[rigctld]` is in the config. Rigctld stderr
is logged to `rigtop.log`.

If the `rigctld` that rigtop started stops by itself, rigtop starts it again and tells you. Other
programs that use the radio through it may have to reconnect.

To run rigctld manually instead, use `--no-rigctld`:

```bash
# Windows
rigctld -m 3085 -r COM9 -s 19200 -T 127.0.0.1 -t 4532 -vvv

# Linux
rigctld -m 3085 -r /dev/ttyUSB0 -s 19200 -T 127.0.0.1 -t 4532 -vvv
```

Common Hamlib models: 3085 = IC-705, 3073 = IC-7300, 3081 = IC-9700.

## Architecture

```
┌──────────────┐     ┌──────────────┐     ┌──────────────┐
│   rigctld    │◄────│  rigtop      │────►│  Direwolf    │
│  (Hamlib)    │     │  main loop   │     │  KISS TCP    │
└──────┬───────┘     └──────┬───────┘     └──────────────┘
       │                    │               RF decodes ▲
  GPS, freq, mode,     polls every N sec               │
  meters, PTT              │
       │              ┌─────┴──────────────────────┐
       ▼              │         Sinks               │
┌──────────────┐      │                             │
│ GPS fallback │      │  ┌─────┐ ┌──────┐ ┌──────┐ │
│  (GPS2IP)    │      │  │ TUI │ │ NMEA │ │ gpsd │ │
└──────────────┘      │  └─────┘ └──────┘ └──────┘ │
                      │  ┌───────┐ ┌────────────┐  │
                      │  │WSJT-X │ │  APRS-IS   │  │
                      │  └───────┘ └────────────┘  │
                      └────────────────────────────┘
```

### Sources

- **RigctldSource** — connects to rigctld via TCP. Reads GPS position, frequency,
  mode, passband, PTT, and meter levels. Also supports `set_freq()`, `set_mode()`,
  and `set_ptt()` (used by the TX watchdog).
- **Gps2ipSource** — connects to iOS GPS2IP app via TCP. Parses NMEA GGA/RMC
  sentences for position. Used as fallback when the rig has no GPS fix.
- **DirewolfClient** — connects to Direwolf KISS TCP port. Decodes AX.25 UI frames
  to TNC2 text and feeds them into the shared APRS buffer (shown in yellow in the TUI).

### Sink plugin system

Sinks are registered via the `@register_sink("name")` decorator. The factory
`create_sink()` in `rigtop/sinks/__init__.py` creates instances from config dicts,
filtering constructor kwargs via `inspect.signature` so each sink only receives
the parameters it accepts.

## APRS setup example (Windows + IC-705)

This example uses APRS RF via Direwolf and APRS-IS via rigtop simultaneously.

### Requirements

- IC-705 connected via WLAN (remote control) or USB
- [Direwolf](https://github.com/wb2osz/direwolf) for 1200 baud AFSK
- [VSPD](https://www.eltima.com/products/vspdxp/) for virtual COM port pairs
- Virtual audio cable (e.g. VB-Cable) to route rig audio to Direwolf

### Virtual serial ports

Create two VSPD pairs:
- **COM10 ↔ COM11** — rigtop writes NMEA to COM10, Direwolf reads COM11
- **COM12 ↔ COM13** — rigtop writes NMEA to COM12, PinPoint reads COM13

### rigtop.toml

```toml
[aprs]
freq = 144.800
qsy_mode = "FM"

[[sink]]
type = "tui"

[[sink]]
type = "nmea"
device = "COM10"    # → Direwolf reads COM11

[[sink]]
type = "nmea"
device = "COM12"    # → PinPoint reads COM13

[[sink]]
type = "aprsis"
callsign = "N0CALL-1"
server = "euro.aprs2.net"
passcode = "12345"
interval = 120
aprs_filter = "r/59.2/18.1/200"
```

### Direwolf config

```
GPSNMEA COM11
MODEM 1200
```

The rig must be on 144.800 MHz FM (not data mode) for standard 1200 baud APRS.

## Logging

Logs are written to `rigtop.log` in the current directory (5 MB rotation, 3 files retained).

## Project structure

```
rigtop/
  cli.py                   Entry point, CLI parsing, sink/source wiring
  app.py                   Poll loop, resolve_position, collect_meters
  watchdog.py              TxWatchdog (re-exported from app.py)
  config.py                TOML config loader, Pydantic models
  geo.py                   Maidenhead, NMEA sentence builders, coordinate formatting
  zones.py                 CQ/IARU zone + country lookup from lat/lon
  rigctld_launcher.py      Spawn and manage rigctld subprocess
  direwolf_launcher.py     Start/stop Direwolf via winpty (Windows PTY)
  graywolf_launcher.py     Start/stop Graywolf, the alternative to Direwolf
  discovery.py             LAN scan for radio services
  sources/
    __init__.py            Position dataclass, GpsSource ABC, registry
    rigctld.py             RigctldSource — rig GPS, freq, mode, meters, PTT
    gps2ip.py              Gps2ipSource — iOS GPS2IP NMEA stream
    direwolf.py            DirewolfClient — KISS TCP client for RF decodes
  sinks/
    __init__.py            PositionSink ABC, registry, create_sink factory
    tui.py                 RigtopApp — rich full-screen Textual dashboard
    console.py             ConsoleSink — plain text output
    nmea.py                NmeaSink — NMEA GGA+RMC via serial or TCP
    gpsd.py                GpsdSink — gpsd JSON protocol server
    wsjtx.py               WsjtxSink — WSJT-X grid via UDP
    aprsis.py              AprsIsSink — APRS-IS beacon + receiver
    civ_proxy.py           CivProxySink — Icom CI-V serial proxy
```

## Contributing

### Commit style

rigtop uses [Conventional Commits](https://www.conventionalcommits.org/). Every commit message must follow the pattern:

```
<type>: <description>

# Examples
feat: add CI-V proxy sink
fix: poll worker exits cleanly when app stops
chore: update dependencies
docs: fix README command table
refactor: move enabled flag to PositionSink base class
```

Types: `feat`, `fix`, `docs`, `refactor`, `chore`, `test`, `ci`, `perf`.
Commit messages are validated automatically on every PR by the `commit-lint` CI job.

### Releasing

Version numbers follow [Semantic Versioning](https://semver.org/). While the project is pre-1.0:

| Commit type | Version bump |
|-------------|-------------|
| `fix:` | patch — 0.3.0 → 0.3.1 |
| `feat:` | minor — 0.3.0 → 0.4.0 |
| `BREAKING CHANGE` footer | minor (no 1.0 surprise before it's ready) |

**To cut a release** — go to [Actions → Bump version](../../actions/workflows/bump.yml) and click **Run workflow**. Leave *increment* blank to let commitizen infer it from commits since the last tag, or pick `patch`/`minor`/`major` to override.

This runs `cz bump`, which:
1. Determines the next version from commit history
2. Updates `version` in `pyproject.toml`
3. Appends an entry to `CHANGELOG.md`
4. Creates a commit and a `vX.Y.Z` tag

The pushed tag triggers the **Release** workflow, which builds the sdist + wheel and publishes a GitHub release with auto-generated notes.

**Or locally:**

```bash
uv run cz bump          # auto bump
uv run cz bump --increment minor   # force minor bump
git push --follow-tags  # triggers release workflow
```

## Roadmap

See [ROADMAP.md](ROADMAP.md) for the phased development plan, feature ideas, and
contribution guidance.

## License

MIT