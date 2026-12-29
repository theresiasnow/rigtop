"""
rigtop - Ham radio rig dashboard.

Rigctld is always the primary source for GPS, frequency, mode, and meters.
Optional GPS fallback: gps2ip (iOS) when rig has no GPS fix.

Sinks: console, tui, wsjtx
"""

from __future__ import annotations

import argparse
import contextlib
import re
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger
from rich.console import Console
from rich.markup import escape as _esc
from rich.rule import Rule

from rigtop import zones
from rigtop.app import run
from rigtop.config import AprsdConfig, Config, SinkConfig, load_config, read_token_file
from rigtop.direwolf_launcher import DirewolfLauncher
from rigtop.graywolf_launcher import RECEIVE, GraywolfLauncher
from rigtop.process_guard import on_console_close
from rigtop.rigctld_launcher import RigctldLauncher
from rigtop.sinks import PositionSink, create_sink
from rigtop.sinks.position_picker import console_update
from rigtop.sinks.tui import AprsBuffer, DirewolfBuffer, MessageBuffer
from rigtop.sources import Position
from rigtop.sources.aprsd import AprsdInbox, SendResult
from rigtop.sources.aprsd_position import AprsdPosition
from rigtop.sources.aprsd_rigfix import MAX_FIX_AGE, WAITING, RigFixPoster, console_note
from rigtop.sources.direwolf import DirewolfClient
from rigtop.sources.gps2ip import Gps2ipSource
from rigtop.sources.icom_civ import CIV_ADDRESSES
from rigtop.sources.rigctld import RigctldSource

_console = Console(highlight=False)
HAMLIB_IC705 = 3085
HAMLIB_IC7300 = 3073

# ---------------------------------------------------------------------------
# Resources dataclass — everything that needs to be shut down on exit
# ---------------------------------------------------------------------------


@dataclass
class AppResources:
    rig: RigctldSource | None
    sinks: list[PositionSink] = field(default_factory=list)
    launcher: RigctldLauncher | None = None
    dw_launcher: DirewolfLauncher | None = None
    dw_client: DirewolfClient | None = None
    gps_fallback: Gps2ipSource | None = None
    static_pos: Position | None = None
    aprsd_inbox: AprsdInbox | None = None
    aprsd_position: AprsdPosition | None = None
    rig_fix_poster: RigFixPoster | None = None


# ---------------------------------------------------------------------------
# CLI argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    from rigtop import __version__

    parser = argparse.ArgumentParser(
        prog="rigtop",
        description="Ham radio rig dashboard — GPS, frequency, mode, meters.\n"
        "Configure sinks and settings in rigtop.toml.",
    )
    parser.add_argument("--version", action="version", version=f"rigtop {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=None,
        help="Path to TOML config file (auto-discovers rigtop.toml)",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Log level (also controls rigctld verbosity)",
    )
    parser.add_argument(
        "--console",
        action="store_true",
        default=False,
        help="Use plain console output instead of TUI",
    )
    parser.add_argument(
        "--no-mouse",
        action="store_true",
        default=False,
        help="Do not capture the mouse in the TUI, so the terminal's own text selection works",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        default=None,
        help="Read position once and exit",
    )
    parser.add_argument(
        "--no-rigctld",
        action="store_true",
        default=False,
        help="Don't auto-start rigctld (assume it's already running)",
    )
    parser.add_argument(
        "--no-direwolf",
        action="store_true",
        default=False,
        help="Don't auto-start the modem, Direwolf or Graywolf (assume it's already running)",
    )
    parser.add_argument(
        "--no-gps",
        action="store_true",
        default=False,
        help="Disable GPS fallback even if configured",
    )
    parser.add_argument(
        "--no-meters",
        action="store_true",
        default=False,
        help="Disable rig meters",
    )
    parser.add_argument(
        "--no-beacon",
        action="store_true",
        default=False,
        help="(default) Beacon is disabled at startup; use :beacon on to enable transmission.",
    )
    parser.add_argument(
        "--scan",
        action="store_true",
        default=False,
        help="Scan LAN for radios and rigctld instances, then exit",
    )
    parser.add_argument(
        "--rig",
        metavar="NAME",
        default=None,
        help="Select rig by name from config (default: first defined rig)",
    )
    return parser


# ---------------------------------------------------------------------------
# Startup phases
# ---------------------------------------------------------------------------


def _setup_logging(cfg: Config) -> None:
    logger.remove()
    log_file = Path("rigtop.log")
    logger.add(
        str(log_file),
        level=cfg.log_level.value,
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} {level:<8} | {name} - {message}",
        rotation="5 MB",
        retention=3,
        # diagnose=True (loguru's default) prints the values of local variables in a traceback,
        # which would put the aprsd bearer token and APRS-IS passcode in rigtop.log.
        diagnose=False,
    )


def _apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> tuple[Config, bool]:
    """Apply CLI flag overrides to *cfg*. Returns (cfg, beacon_disabled)."""
    if args.log_level is not None:
        cfg.log_level = args.log_level
    if args.once is not None and args.once:
        cfg.once = True
    if args.no_meters:
        cfg.meters = False
    if getattr(args, "rig", None):
        cfg.select_rig(args.rig)
    if args.no_rigctld:
        cfg.rigctld = None
        cfg.rig.rigctld = None
    if args.no_direwolf:
        for owner in (cfg, *cfg.rigs):
            for modem in (owner.direwolf, owner.graywolf):
                if modem is not None:
                    modem.install_path = None
    if args.no_gps:
        cfg.gps_fallback = None
    if args.no_mouse:
        cfg.mouse = False
    if args.console:
        cfg.sinks = [SinkConfig(type="console")]
    # Beacon is always disabled at startup; user enables explicitly with :beacon on.
    # --no-beacon is now redundant but kept for backwards compatibility.
    return cfg, True


def _create_sinks(cfg: Config) -> tuple[list[PositionSink], set[int]]:
    """Create all configured sinks. Returns (sinks, disabled_ids)."""
    sink_cfgs = list(cfg.sinks)
    if not cfg.rig.has_cat:
        # The CI-V proxy opens its own rigctld connection (default 127.0.0.1:4532), which with
        # no CAT could be another radio's: keep it off, not merely unconfigured.
        for i, s in enumerate(sink_cfgs):
            if s.type == "civ_proxy" and s.enabled:
                _console.print(
                    "  [yellow]CI-V proxy disabled:[/yellow] [dim]needs CAT control "
                    "(has_cat = false)[/dim]"
                )
                sink_cfgs[i] = s.model_copy(update={"enabled": False})
    sinks = [create_sink(s.model_dump(exclude_defaults=False)) for s in sink_cfgs]
    disabled_ids = {id(sinks[i]) for i, s in enumerate(sink_cfgs) if not s.enabled}
    return sinks, disabled_ids


def _hand_messaging_to_aprsd(sinks: list[PositionSink]) -> int:
    """Stop legacy sinks from acking, sending or retrying messages. Returns how many were muted.

    With [aprsd] enabled the service owns ACKs and retries; a second ACK from the
    APRS-IS sink would acknowledge the same message twice. Beacons are unaffected.
    """
    muted = 0
    for sink in sinks:
        disable = getattr(sink, "disable_messaging", None)
        if callable(disable):
            disable()
            muted += 1
    if muted:
        logger.warning(
            "[aprsd] is enabled: the aprsis sink no longer acks, sends or retries messages"
        )
        _console.print(
            "  [yellow]aprsd owns APRS messaging:[/yellow] the aprsis sink will not "
            "ack, send or retry messages (beacons unchanged)"
        )
    return muted


def _wire_buffers(
    sinks: list[PositionSink],
    dw_client: DirewolfClient | None,
    beacon_disabled: bool,
) -> tuple[AprsBuffer | None, MessageBuffer | None]:
    """Attach APRS/message buffers to the APRS-IS sink and Direwolf client."""
    aprs_buf: AprsBuffer | None = None
    msg_buf: MessageBuffer | None = None

    for sink in sinks:
        if hasattr(sink, "aprs_buffer") and hasattr(sink, "_receiver_loop"):
            aprs_buf = AprsBuffer()
            msg_buf = MessageBuffer()
            sink.aprs_buffer = aprs_buf
            sink.msg_buffer = msg_buf
            if beacon_disabled:
                sink._beacon_enabled = False
            break

    if dw_client is not None:
        if aprs_buf is None:
            aprs_buf = AprsBuffer()
        dw_client.aprs_buffer = aprs_buf

    return aprs_buf, msg_buf


def _start_rigctld(cfg: Config) -> tuple[RigctldLauncher | None, DirewolfBuffer | None]:
    """Create and start the rigctld launcher if configured.

    Per-rig ``[rig.rigctld]`` takes precedence over the global ``[rigctld]`` block.
    """
    if not cfg.rig.has_cat:
        return None, None
    rc = cfg.effective_rigctld()
    if rc is None:
        return None, None

    _console.print(f"  [cyan][3/8][/cyan] Starting rigctld (model {rc.model}, {rc.serial_port})…")
    buf = DirewolfBuffer()
    launcher = RigctldLauncher(
        model=rc.model,
        serial_port=rc.serial_port,
        baud_rate=rc.baud_rate,
        data_bits=rc.data_bits,
        stop_bits=rc.stop_bits,
        serial_parity=rc.serial_parity.value,
        serial_handshake=rc.serial_handshake.value,
        dtr_state=rc.dtr_state.value,
        rts_state=rc.rts_state.value,
        ptt_type=rc.ptt_type.value,
        ptt_pathname=rc.ptt_pathname,
        ptt_share=rc.ptt_share,
        listen_host=cfg.rig.host,
        listen_port=cfg.rig.port,
        log_level=cfg.log_level.value,
        stderr_callback=buf.push,
    )
    try:
        launcher.start()
    except (FileNotFoundError, RuntimeError) as e:
        _console.print(f"  [bold red]✗  Error:[/bold red] {_esc(str(e))}")
        sys.exit(1)
    return launcher, buf


def _preload_zones() -> threading.Thread:
    """Parse the country data in the background so no poll pays for the first lookup."""
    t = threading.Thread(target=zones.preload, name="zones-preload", daemon=True)
    t.start()
    return t


def _make_dw_client(cfg: Config) -> DirewolfClient | None:
    """KISS TCP client for the selected rig's effective modem settings, if configured."""
    modem = cfg.effective_modem()
    if modem is None:
        return None
    label = cfg.modem_name().capitalize()
    return DirewolfClient(host=modem.host, port=modem.port, label=label)


def _rig_tag(cfg: Config) -> str:
    """File-name tag for the selected rig; empty with one rig, which keeps today's names."""
    if len(cfg.rigs) < 2:
        return ""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", cfg.rig.name).strip("-").lower() or "rig"


def _make_gw_launcher(cfg: Config) -> tuple[GraywolfLauncher | None, DirewolfBuffer | None]:
    gw = cfg.effective_graywolf()
    if gw is None or not gw.install_path:
        _console.print("  [cyan][4/8][/cyan] Graywolf launcher [dim]— disabled[/dim]")
        return None, None
    databases = {"aprs": gw.aprs_config, "packet": gw.packet_config, RECEIVE: gw.receive_config}
    _console.print("  [cyan][4/8][/cyan] Graywolf launcher [green]ready[/green] (on-demand)")
    buf = DirewolfBuffer()
    launcher = GraywolfLauncher(
        install_path=gw.install_path,
        source_configs={profile: Path(db) for profile, db in databases.items() if db},
        stderr_callback=buf.push,
        extra_args=gw.extra_args,
        kiss_host=gw.host,
        kiss_port=gw.port,
    )
    return launcher, buf


def _make_dw_launcher(
    cfg: Config, config_dir: Path
) -> tuple[DirewolfLauncher | None, DirewolfBuffer | None]:
    """Create the launcher of the rig's modem (started on-demand by :aprs / :packet)."""
    if cfg.modem_name() == "graywolf":
        return _make_gw_launcher(cfg)
    dwcfg = cfg.effective_direwolf()
    if dwcfg is None or not dwcfg.install_path:
        _console.print("  [cyan][4/8][/cyan] Direwolf launcher [dim]— disabled[/dim]")
        return None, None

    source_configs: dict[str, Path] = {}
    if dwcfg.aprs_config:
        source_configs["aprs"] = Path(dwcfg.aprs_config)
    if dwcfg.packet_config:
        source_configs["packet"] = Path(dwcfg.packet_config)

    _console.print("  [cyan][4/8][/cyan] Direwolf launcher [green]ready[/green] (on-demand)")
    buf = DirewolfBuffer()
    launcher = DirewolfLauncher(
        install_path=dwcfg.install_path,
        config_dir=config_dir,
        source_configs=source_configs,
        stderr_callback=buf.push,
        extra_args=dwcfg.extra_args,
        strict_profiles=cfg.rig_owns_direwolf_profiles(),
        kiss_port=dwcfg.port,
        rig_tag=_rig_tag(cfg),
    )
    return launcher, buf


def _hamlib_model(cfg: Config) -> int | None:
    """The model rigctld is started with; without one (rigctld runs elsewhere), from the name."""
    rigctld = cfg.effective_rigctld()
    if rigctld is not None:
        return rigctld.model
    name = re.sub(r"[^a-z0-9]", "", cfg.rig.name.lower())
    known = {"ic705": HAMLIB_IC705, "ic7300": HAMLIB_IC7300}
    return next((model for key, model in known.items() if key in name), None)


def _is_ic705(cfg: Config) -> bool:
    return _hamlib_model(cfg) == HAMLIB_IC705


def _connect_rig(cfg: Config, launcher: RigctldLauncher | None) -> RigctldSource | None:
    """Connect to rigctld; exit on failure. None for a rig with ``has_cat = false``."""
    if not cfg.rig.has_cat:
        _console.print(
            "  [cyan][5/8][/cyan] Rig control [dim]— disabled (has_cat = false, no CAT)[/dim]"
        )
        return None
    _console.print(
        f"  [cyan][5/8][/cyan] Connecting to rig"
        f" ([bold]{_esc(cfg.rig.name)}[/bold] @ {cfg.rig.host}:{cfg.rig.port})…"
    )
    rig = RigctldSource(
        host=cfg.rig.host,
        port=cfg.rig.port,
        ic705=_is_ic705(cfg),
        civ_address=CIV_ADDRESSES.get(_hamlib_model(cfg)),
    )
    try:
        rig.connect()
    except (ConnectionRefusedError, OSError) as e:
        if launcher:
            launcher.stop()
        _console.print(
            f"  [bold red]✗  Error:[/bold red] Could not connect to rigctld"
            f" at {cfg.rig.host}:{cfg.rig.port}\n         {_esc(str(e))}"
        )
        sys.exit(1)
    if launcher:
        rig.revive = launcher.revive
    return rig


def _wire_tui_sink(
    sinks: list[PositionSink],
    rig: RigctldSource | None,
    cfg: Config,
    dw_launcher: DirewolfLauncher | None,
    dw_buffer: DirewolfBuffer | None,
    rigctld_buffer: DirewolfBuffer | None,
    aprs_buf: AprsBuffer | None,
    msg_buf: MessageBuffer | None,
    dw_client: DirewolfClient | None,
) -> None:
    """Wire all references into the TUI sink and set up peer list."""
    for sink in sinks:
        if not getattr(sink, "tui", False):
            continue
        sink.aprs_buffer = aprs_buf
        sink.msg_buffer = msg_buf
        peers = [s for s in sinks if s is not sink]
        if dw_client is not None:
            peers.append(dw_client)
        sink.peers = peers
        sink.rig = rig
        sink.rig_name = cfg.rig.name
        sink.aprs_config = cfg.aprs
        sink.packet_config = cfg.bbs
        sink.dw_launcher = dw_launcher
        sink.dw_buffer = dw_buffer
        sink.rigctld_buffer = rigctld_buffer
        break


def _apply_qsy(cfg: Config, rig: RigctldSource | None) -> None:
    """QSY to APRS frequency/mode on startup if [aprs] is enabled with qsy_on_start."""
    if not (cfg.aprs and cfg.aprs.enabled):
        _console.print("  [cyan][6/8][/cyan] QSY [dim]— skipped (use :aprs on / :packet on)[/dim]")
        return
    if not cfg.aprs.qsy_on_start:
        _console.print("  [cyan][6/8][/cyan] QSY [dim]— skipped (qsy_on_start = false)[/dim]")
        return
    if rig is None:
        _console.print("  [cyan][6/8][/cyan] QSY [dim]— skipped (no CAT control)[/dim]")
        return

    _console.print(f"  [cyan][6/8][/cyan] QSY → {cfg.aprs.freq:.3f} MHz {cfg.aprs.qsy_mode}…")
    try:
        if cfg.aprs.freq > 0:
            freq_hz = int(cfg.aprs.freq * 1e6)
            if rig.set_freq(freq_hz):
                logger.info("QSY → {:.6f} MHz", cfg.aprs.freq)
            else:
                # An HF rig cannot go to 2 m: leave its mode alone too, not FM on an HF band.
                _console.print(
                    f"         [yellow]⚠  Rig did not accept {cfg.aprs.freq:.3f} MHz[/yellow]"
                    " — frequency and mode left as they are"
                )
                logger.warning("Rig did not accept {:.6f} MHz; mode unchanged", cfg.aprs.freq)
                return
        if cfg.aprs.qsy_mode:
            if rig.set_mode(cfg.aprs.qsy_mode):
                logger.info("Mode → {}", cfg.aprs.qsy_mode)
            else:
                logger.error("Failed to set mode {}", cfg.aprs.qsy_mode)
    except (ConnectionError, OSError) as e:
        _console.print(
            f"  [yellow]⚠  Radio not responding[/yellow]"
            f" — is it powered on and connected? ({_esc(str(e))})"
        )
        logger.warning("QSY failed — radio disconnected: {}", e)


def _setup_gps_fallback(cfg: Config) -> Gps2ipSource | None:
    """Connect to the GPS fallback (gps2ip) if configured."""
    if cfg.gps_fallback is None or not cfg.gps_fallback.enabled:
        _console.print("  [cyan][7/8][/cyan] GPS fallback [dim]— disabled[/dim]")
        return None

    _console.print(
        f"  [cyan][7/8][/cyan] GPS fallback → {cfg.gps_fallback.host}:{cfg.gps_fallback.port}…"
    )
    gps = Gps2ipSource(host=cfg.gps_fallback.host, port=cfg.gps_fallback.port, timeout=3.0)
    try:
        gps.connect()
    except (ConnectionRefusedError, TimeoutError, OSError) as e:
        _console.print(
            f"         [yellow]⚠  GPS fallback unavailable[/yellow] ({_esc(str(e))}) — skipping"
        )
        return None
    else:
        _console.print("         [green]✓[/green] GPS fallback connected")
        return gps


def _build_static_pos(cfg: Config) -> Position | None:
    if cfg.gps_static is not None and cfg.gps_static.enabled:
        return Position(lat=cfg.gps_static.lat, lon=cfg.gps_static.lon, alt=cfg.gps_static.alt)
    return None


def _start_sinks(
    sinks: list[PositionSink],
    dw_client: DirewolfClient | None,
    disabled_ids: set[int],
) -> None:
    if dw_client is not None:
        dw_client.start()
    for sink in sinks:
        if id(sink) in disabled_ids:
            logger.info("Sink {} disabled at startup (toggle with command)", sink)
            continue
        try:
            sink.start()
        except Exception as e:
            logger.warning("Sink {} failed to start: {}", sink, e)


def _aprsd_token(aprsd: AprsdConfig) -> str:
    """The bearer token from token_file when set, else from the config. Raises ValueError."""
    return read_token_file(aprsd.token_file) if aprsd.token_file else aprsd.token


def _start_aprsd(
    cfg: Config, sinks: list[PositionSink], msg_buf: MessageBuffer
) -> tuple[AprsdInbox | None, Callable[[str, str], object] | None, AprsdPosition | None]:
    """Start the aprsd clients when `[aprsd]` is enabled; otherwise nothing is built or opened.

    Returns (inbox, send, position). With aprsd on, `:msg` sends through it instead of rigtop's
    own APRS-IS sink. The own-position client shows and switches the source only if aprsd offers
    it (checked by its poller through GET /v1): an old or absent aprsd leaves it unavailable,
    never fatal. A token_file that cannot be used builds no client: the Messages panel and
    `:msg` say why, and messaging does not fall back to the legacy sink.
    """
    if cfg.aprsd is None or not cfg.aprsd.enabled:
        return None, None, None
    _hand_messaging_to_aprsd(sinks)
    try:
        token = _aprsd_token(cfg.aprsd)
    except ValueError as e:
        reason = str(e)
        logger.warning("{}", reason)
        _console.print(f"  [yellow]{_esc(reason)}[/yellow]")
        msg_buf.set_status(reason)
        return None, lambda _dest, _text: SendResult(False, f"Not sent: {reason}"), None
    inbox = AprsdInbox(cfg.aprsd.url, token, msg_buf, cfg.aprsd.poll_interval)
    inbox.start()
    position = AprsdPosition(cfg.aprsd.url, token, cfg.aprsd.poll_interval)
    position.start()
    return inbox, inbox.send, position


def _start_rig_fix_poster(cfg: Config) -> RigFixPoster | None:
    """Start the rig-fix poster only when `[aprsd]` is enabled and `post_position` is on.

    Off (the default) builds nothing and makes no network call. It posts what the rig itself
    reports through the existing rigctld session: no new CAT connection, nothing transmitted.
    """
    aprsd = cfg.aprsd
    if aprsd is None or not aprsd.enabled or not aprsd.post_position:
        return None
    try:
        token = _aprsd_token(aprsd)
    except ValueError:
        return None  # unusable token_file, already reported by _start_aprsd
    # A reading older than the poll period would never be fresh enough to post.
    max_age = min(max(10.0, 2 * cfg.interval + 1), MAX_FIX_AGE)
    poster = RigFixPoster(
        aprsd.url, token, aprsd.post_source, aprsd.post_interval, max_fix_age=max_age
    )
    poster.start()
    return poster


def _console_note(
    position: AprsdPosition | None, poster: RigFixPoster | None
) -> Callable[[], tuple[object, str]] | None:
    """The console's change-driven note: aprsd's GPS line and the rig-fix post state."""
    if poster is None:
        return (lambda: console_update(position.view())) if position is not None else None

    active = False  # has the poster said anything but "waiting" yet: then losing it is news

    def note() -> tuple[object, str]:
        nonlocal active
        view = poster.view()
        key, line = console_note(view, active)
        active = active or view.state != WAITING
        if position is None:
            return key, line
        pos_key, pos_line = console_update(position.view())
        return (pos_key, key), "\n  ".join(t for t in (pos_line, line) if t)

    return note


def _run_console(cfg: Config, res: AppResources) -> None:
    """Plain stdout mode: the poll loop, plus aprsd's own-position line when it changes."""
    poster = res.rig_fix_poster
    run(
        res.rig,
        res.sinks,
        interval=cfg.interval,
        once=cfg.once,
        meters=cfg.meters,
        gps_fallback=res.gps_fallback,
        watchdog=cfg.watchdog,
        static_pos=res.static_pos,
        position_note=_console_note(res.aprsd_position, poster),
        on_rig_fix=poster.offer if poster is not None else None,
    )


def _say(message: object) -> None:
    """Print shutdown progress; the console may already be gone, which must stop nothing."""
    with contextlib.suppress(Exception):
        _console.print(message)


def _step(label: str, action: Callable[[], object], *, announce: bool = True) -> None:
    """Run one shutdown step. A failure is logged and never skips the steps after it."""
    if announce:
        _say(f"  [dim]{label}[/dim]")
    try:
        action()
    except Exception:
        logger.exception("Shutdown step failed: {}", label)


def _release_ptt(rig: RigctldSource) -> None:
    if not rig.set_ptt(False):
        logger.warning("PTT release was not confirmed at shutdown: check the radio")


def _shutdown(res: AppResources) -> None:
    # Make the radio safe before printing anything: a console that blocks output (text selected
    # in its window) would hold up everything after the first line.
    # The modem first: it can key the radio through rigctld, so PTT is released after it.
    modem = getattr(res.dw_launcher or res.dw_client, "label", "Direwolf")
    if res.dw_client:
        _step(f"Stopping {modem} KISS client", res.dw_client.close, announce=False)
    if res.dw_launcher:
        _step(f"Stopping {modem}", res.dw_launcher.stop, announce=False)
    rig = res.rig
    if rig is not None:
        # Our rigctld is about to stop, and the TX watchdog with it: nothing could end a
        # transmission after this. A rigctld we did not start keeps serving its other clients,
        # so their transmission is not ours to cut.
        if res.launcher:
            _step("Releasing PTT", lambda: _release_ptt(rig), announce=False)
        _step("Closing rig connection", rig.close, announce=False)
    if res.launcher:
        _step("Stopping rigctld", res.launcher.stop, announce=False)
    _say(Rule("[dim]Shutting down[/dim]", style="dim"))
    if rig is not None:
        _say(f"  [dim]Closed rig connection ({rig})[/dim]")
    if res.launcher:
        _say("  [dim]Stopped rigctld[/dim]")
    if res.aprsd_inbox:
        inbox = res.aprsd_inbox
        _step("Stopping aprsd client", lambda: inbox.stop(wait=1.0))
    if res.aprsd_position:
        position = res.aprsd_position
        _step("Stopping aprsd position", lambda: position.stop(wait=1.0), announce=False)
    if res.rig_fix_poster:
        poster = res.rig_fix_poster
        _step("Stopping rig-fix poster", lambda: poster.stop(wait=1.0), announce=False)
    if res.gps_fallback:
        _step("Closing GPS fallback", res.gps_fallback.close)
    for sink in res.sinks:
        _step(f"Closing sink {sink}", sink.close, announce=not getattr(sink, "tui", False))
    _say("[green]✓ Done.[/green]")


class ShutdownOnce:
    """Runs ``_shutdown`` once, from ``main`` or from the console-close thread.

    The second caller waits for the first: returning early would let the process end while
    the cleanup is still running.
    """

    def __init__(self, res: AppResources) -> None:
        self._res = res
        self._lock = threading.Lock()
        self._done = False

    def __call__(self) -> None:
        with self._lock:
            if not self._done:
                self._done = True
                _shutdown(self._res)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def force_utf8_output() -> None:
    """Write UTF-8 to stdout/stderr whatever the console or redirect says.

    On Windows a redirected stdout defaults to cp1252, and the banner's check mark
    then raises UnicodeEncodeError. Unencodable characters are replaced, never fatal.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def main() -> None:
    force_utf8_output()
    parser = build_parser()
    args = parser.parse_args()

    # --- LAN scan mode ---
    if args.scan:
        from rigtop.discovery import format_results, scan_lan

        _console.print("[bold]Scanning LAN for radio services…[/bold]")
        results = scan_lan(
            progress_cb=lambda done, total: _console.print(
                f"  [dim]{done}/{total}[/dim]", end="\r"
            ),
        )
        _console.print(format_results(results))
        return

    _console.print(Rule("[bold cyan]rigtop[/bold cyan] starting", style="cyan dim"))

    # [1/8] Config
    _console.print("  [cyan][1/8][/cyan] Loading config…")
    cfg = load_config(args.config)
    cfg, beacon_disabled = _apply_cli_overrides(cfg, args)
    _setup_logging(cfg)
    _preload_zones()

    # [2/8] Sinks
    _console.print("  [cyan][2/8][/cyan] Creating sinks…")
    sinks, disabled_ids = _create_sinks(cfg)

    # Wire APRS-IS sink buffers
    dw_client = _make_dw_client(cfg)
    aprs_buf, msg_buf = _wire_buffers(sinks, dw_client, beacon_disabled)
    aprsd_buf = MessageBuffer()
    aprsd_inbox, aprsd_send, aprsd_position = _start_aprsd(cfg, sinks, aprsd_buf)
    rig_fix_poster = _start_rig_fix_poster(cfg)
    if aprsd_send is not None:
        msg_buf = aprsd_buf  # aprsd's inbox replaces the Messages panel contents

    # [3/8] rigctld
    launcher, rigctld_buffer = _start_rigctld(cfg)
    if launcher is None:
        why = "has_cat = false" if not cfg.rig.has_cat else "--no-rigctld"
        _console.print(f"  [cyan][3/8][/cyan] rigctld [dim]— skipped ({why})[/dim]")

    # [4/8] Direwolf launcher
    config_dir = args.config.parent if args.config else Path.cwd()
    dw_launcher, dw_buffer = _make_dw_launcher(cfg, config_dir)

    # [5/8] Connect to rig
    rig = _connect_rig(cfg, launcher)

    # Wire TUI sink
    _wire_tui_sink(
        sinks,
        rig,
        cfg,
        dw_launcher,
        dw_buffer,
        rigctld_buffer,
        aprs_buf,
        msg_buf,
        dw_client,
    )

    # [6/8] QSY
    _apply_qsy(cfg, rig)

    # [7/8] GPS fallback
    gps_fallback = _setup_gps_fallback(cfg)

    # [8/8] Start sinks
    _console.print("  [cyan][8/8][/cyan] Starting sinks…")
    _start_sinks(sinks, dw_client, disabled_ids)

    static_pos = _build_static_pos(cfg)

    res = AppResources(
        rig=rig,
        sinks=sinks,
        launcher=launcher,
        dw_launcher=dw_launcher,
        dw_client=dw_client,
        gps_fallback=gps_fallback,
        static_pos=static_pos,
        aprsd_inbox=aprsd_inbox,
        aprsd_position=aprsd_position,
        rig_fix_poster=rig_fix_poster,
    )
    shutdown = ShutdownOnce(res)
    on_console_close(shutdown)  # closing the window skips the finally: below

    _console.print(Rule("[bold green]Ready ✓[/bold green]", style="green dim"))
    tui_sink = next((s for s in sinks if getattr(s, "tui", False)), None)
    try:
        if tui_sink is not None:
            from rigtop.sinks.tui import RigtopApp

            app = RigtopApp(
                rig=rig,
                sinks=sinks,
                dw_launcher=dw_launcher,
                dw_client=dw_client,
                dw_buffer=dw_buffer,
                rigctld_buffer=rigctld_buffer,
                aprs_buffer=aprs_buf,
                msg_buffer=msg_buf,
                aprs_config=cfg.aprs,
                packet_config=cfg.bbs,
                rig_name=cfg.rig.name,
                rig_config=cfg.rig,
                interval=cfg.interval,
                meters=cfg.meters,
                gps_fallback=gps_fallback,
                static_pos=static_pos,
                watchdog=cfg.watchdog,
                beacon_disabled=beacon_disabled,
                aprsd_send=aprsd_send,
                aprsd_position=aprsd_position,
                rig_fix_poster=rig_fix_poster,
                satellites=cfg.satellites,
            )
            app.run(mouse=cfg.mouse)
        else:
            _run_console(cfg, res)
    except KeyboardInterrupt:
        pass
    except Exception:
        logger.exception("Fatal error — rigtop exiting")
        sys.exit(1)
    finally:
        shutdown()


if __name__ == "__main__":
    main()
