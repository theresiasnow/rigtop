"""TOML configuration loader for rigtop."""

from __future__ import annotations

import re
import sys
import tomllib
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _default_serial_port() -> str:
    """Return a platform-appropriate serial port placeholder."""
    if sys.platform == "win32":
        return "COM9"
    if sys.platform == "darwin":
        return "/dev/cu.usbserial-0001"
    return "/dev/ttyUSB0"


class LogLevel(StrEnum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


# Default rig capability values — extracted so they are visible without reading Field() lambdas.
DEFAULT_ATT_STEPS: list[int] = [0, 6, 12, 18]
DEFAULT_MODES: list[str] = [
    "FM",
    "USB",
    "LSB",
    "AM",
    "CW",
    "CWR",
    "PKTFM",
    "PKTUSB",
    "PKTLSB",
]


class RigConfig(BaseModel):
    name: str = "default"
    host: str = "127.0.0.1"
    port: int = Field(default=4532, ge=1, le=65535)
    # UI capability hints — set these to match your rig's hamlib behaviour
    att_steps: list[int] = Field(default_factory=DEFAULT_ATT_STEPS.copy)
    att_settable: bool = True  # set False if hamlib returns RPRT -9 for ATT (e.g. IC-705)
    modes: list[str] = Field(default_factory=DEFAULT_MODES.copy)
    has_data_modes: bool = True  # show Data button (maps FM↔PKTFM etc.)
    sync_clock: bool = False  # at startup, set the radio's clock from the PC if it is wrong
    has_cat: bool = True  # False for a radio with no CAT/rigctld (e.g. behind a Digirig): no rig
    rigctld: RigctldConfig | None = None  # per-rig serial config; overrides global [rigctld]
    direwolf: DirewolfConfig | None = None  # per-rig Direwolf settings; overlay on [direwolf]
    modem: ModemName | None = None  # overrides [modem] use
    graywolf: GraywolfConfig | None = None  # per-rig Graywolf settings; overlay on [graywolf]

    @field_validator("att_steps")
    @classmethod
    def _validate_att_steps(cls, v: list[int]) -> list[int]:
        if not v:
            raise ValueError("att_steps must not be empty")
        if any(s < 0 for s in v):
            raise ValueError("att_steps values must be non-negative")
        return v

    @field_validator("modes")
    @classmethod
    def _validate_modes(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("modes must not be empty")
        if len(v) != len(set(v)):
            raise ValueError("modes must not contain duplicates")
        return v


class Parity(StrEnum):
    NONE = "None"
    ODD = "Odd"
    EVEN = "Even"
    MARK = "Mark"
    SPACE = "Space"


class Handshake(StrEnum):
    NONE = "None"
    XONXOFF = "XONXOFF"
    HARDWARE = "Hardware"


class DtrRtsState(StrEnum):
    UNSET = "Unset"
    ON = "ON"
    OFF = "OFF"


class PttType(StrEnum):
    RIG = "RIG"
    RIGMICDATA = "RIGMICDATA"
    DTR = "DTR"
    RTS = "RTS"
    PARALLEL = "Parallel"
    CM108 = "CM108"
    GPIO = "GPIO"
    GPION = "GPION"
    NONE = "None"


class RigctldConfig(BaseModel):
    model: int = 3085
    serial_port: str = Field(default_factory=_default_serial_port)
    baud_rate: int = 19200
    data_bits: Literal[5, 6, 7, 8] = 8
    stop_bits: Literal[1, 2] = 1
    serial_parity: Parity = Parity.NONE
    serial_handshake: Handshake = Handshake.NONE
    dtr_state: DtrRtsState = DtrRtsState.UNSET
    rts_state: DtrRtsState = DtrRtsState.UNSET
    ptt_type: PttType = PttType.RIG
    ptt_pathname: str = ""
    ptt_share: bool = False

    @field_validator("baud_rate")
    @classmethod
    def _valid_baud(cls, v: int) -> int:
        valid = {1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200}
        if v not in valid:
            raise ValueError(f"baud_rate must be one of {sorted(valid)}")
        return v


class GpsConfig(BaseModel):
    enabled: bool = True
    host: str = "192.168.1.1"
    port: int = Field(default=11123, ge=1, le=65535)


class GpsStaticConfig(BaseModel):
    """Hard-coded GPS position — used when rig and fallback have no fix."""

    enabled: bool = True
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    alt: float | None = None


class WatchdogConfig(BaseModel):
    """TX watchdog — force PTT off if transmitting too long."""

    tx_timeout: int = Field(default=120, ge=10)  # seconds


#: Direwolf settings that bind a profile to one radio's sound card and PTT.
PROFILE_CONFIG_KEYS = frozenset({"aprs_config", "packet_config"})
GRAYWOLF_CONFIG_KEYS = PROFILE_CONFIG_KEYS | {"receive_config"}


class DirewolfConfig(BaseModel):
    """Direwolf KISS TCP + optional launcher."""

    host: str = "127.0.0.1"
    port: int = Field(default=8001, ge=1, le=65535)
    install_path: str | None = None  # set to enable launcher
    extra_args: list[str] = Field(default_factory=list)
    aprs_config: str | None = None  # path to source APRS Direwolf config file
    packet_config: str | None = None  # path to source packet/BBS Direwolf config file


class GraywolfConfig(BaseModel):
    """Graywolf KISS TCP + optional launcher. Each ``*_config`` is a Graywolf database."""

    host: str = "127.0.0.1"
    port: int = Field(default=8001, ge=1, le=65535)
    install_path: str | None = None  # set to enable launcher
    extra_args: list[str] = Field(default_factory=list)
    aprs_config: str | None = None
    packet_config: str | None = None
    receive_config: str | None = None  # the operator's word that this one cannot transmit


ModemName = Literal["direwolf", "graywolf"]


class ModemConfig(BaseModel):
    use: ModemName = "direwolf"


class BbsConfig(BaseModel):
    """Packet BBS settings — frequency/mode for :bbs command."""

    enabled: bool = False
    freq: float = 144.675  # packet frequency in MHz
    mode: str = "PKTFM"  # rig mode (PKTFM for 1200 baud, PKTUSB for 9600)


class AprsConfig(BaseModel):
    """APRS settings — QSY frequency/mode for :aprs on and, if enabled, for startup."""

    enabled: bool = False
    freq: float = 0  # QSY rig to this freq (MHz)
    qsy_mode: str = ""  # rig mode (e.g. FM, USB)
    qsy_on_start: bool = True  # with enabled: also QSY when rigtop starts, not only on :aprs on


class SatChannelConfig(BaseModel):
    """One satellite downlink, for :sat (receive only)."""

    sat: str = Field(pattern=r"^\S+$")  # name typed in :sat, e.g. ISS
    norad: int = Field(gt=0)  # NORAD catalog number
    name: str = Field(default="voice", pattern=r"^\S+$")
    freq: float = Field(gt=0)  # downlink in MHz, without Doppler
    mode: str = "FM"  # rig mode
    packet: bool = False  # 1200 baud packet: run Direwolf (receive only) during the pass


class SatellitesConfig(BaseModel):
    """Satellite pass panel and tracking."""

    show: bool = False  # show the panel (instead of Propagation) at startup
    min_elevation: float = Field(default=10, ge=0, lt=90)  # hide passes lower than this
    channel: list[SatChannelConfig] = Field(default_factory=list)  # added to the built-in ones


# An aprsd position source name (`[[position.source]] name`), as aprsd itself validates it.
POSITION_SOURCE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"


class AprsdConfig(BaseModel):
    """Read-only inbox from a local aprsd instance (shown in the Messages panel)."""

    # extra="forbid": a misspelt or renamed key is an error, not ignored.
    # hide_input_in_errors: a validation error must not print the token.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    url: str = "http://127.0.0.1:8745"
    token: str = ""  # aprsd bearer token
    token_file: str = ""  # or a file holding it, e.g. the one aprsd generated
    poll_interval: float = Field(default=3.0, ge=1)
    # Opt in: post the radio's own fix (the IC-705's GPS, never a fallback) to aprsd.
    post_position: bool = False
    post_source: str = Field(default="ic705", pattern=POSITION_SOURCE_PATTERN)
    # Seconds between posts: never faster than 2, and well inside aprsd's 30 s default max_age.
    post_interval: float = Field(default=5.0, ge=2, le=15)

    @model_validator(mode="after")
    def _check(self) -> AprsdConfig:
        if self.token and self.token_file:
            raise ValueError("aprsd: set token or token_file, not both")
        if self.enabled and not (self.token or self.token_file):
            raise ValueError("aprsd: token or token_file required when enabled")
        if self.post_position and not self.enabled:
            raise ValueError("aprsd: post_position needs enabled = true")
        if not self.url.startswith(("http://", "https://")):
            raise ValueError("aprsd: url must start with http:// or https://")
        return self


# Visible ASCII only: anything else (a second line, say) has no place in an HTTP header.
_TOKEN_RE = re.compile(r"[!-~]{1,512}")


def read_token_file(path: str) -> str:
    """The token in *path*. A ValueError never includes the content or the file name."""
    file = Path(path)
    # Name the folder only: a token pasted in place of the path must not be printed.
    where = f"in {file.parent}; check [aprsd] token_file"
    try:
        if not file.is_file():  # also keeps a pipe or device from blocking startup
            raise ValueError(f"aprsd token_file not found or not a file {where}")
        with file.open("rb") as f:
            raw = f.read(1024)
    except OSError as e:
        raise ValueError(f"aprsd token_file unreadable ({type(e).__name__}) {where}") from None
    token = raw.decode("utf-8-sig", errors="replace").strip()
    if not _TOKEN_RE.fullmatch(token):
        raise ValueError(f"aprsd token_file does not hold a single token {where}")
    return token


class SinkConfig(BaseModel):
    type: Literal["aprsis", "civ_proxy", "console", "nmea", "gpsd", "tui", "wsjtx"]
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = Field(default=0, ge=0, le=65535)  # 0 = use sink-type default
    name: str = ""  # display label (shown in ConnectionBar)
    nmea: bool = False
    device: str = ""  # serial port for nmea/civ_proxy sink
    baudrate: int = 4800  # serial baud rate for nmea/civ_proxy sink
    rig_addr: int = 0  # CI-V address override (0 = auto from rig_name)
    rig_name: str = ""  # rig model for CI-V address lookup
    callsign: str = ""  # APRS-IS callsign (aprsis sink)
    server: str = ""  # APRS-IS server host (aprsis sink)
    passcode: str = ""  # APRS-IS passcode (aprsis sink)
    comment: str = "rigtop"  # beacon comment (aprsis sink)
    interval: int = 120  # beacon interval seconds (aprsis sink)
    aprs_filter: str = ""  # APRS-IS server filter (e.g. r/59.2/18.1/200)

    _PORT_DEFAULTS: dict[str, int] = {
        "aprsis": 14580,
        "gpsd": 2947,
        "wsjtx": 2237,
        "nmea": 10110,
    }

    @model_validator(mode="after")
    def _apply_default_port(self) -> SinkConfig:
        if self.port == 0:
            self.port = self._PORT_DEFAULTS.get(self.type, 0)
        return self


class Config(BaseModel):
    """Parsed rigtop configuration."""

    model_config = {"validate_assignment": True}

    interval: float = Field(default=0.5, gt=0)
    once: bool = False
    meters: bool = True
    mouse: bool = True
    log_level: LogLevel = LogLevel.WARNING
    rigs: list[RigConfig] = Field(default_factory=lambda: [RigConfig()])
    rig: RigConfig = Field(default_factory=RigConfig)
    rigctld: RigctldConfig | None = None
    gps_fallback: GpsConfig | None = None
    gps_static: GpsStaticConfig | None = None
    aprs: AprsConfig | None = None
    bbs: BbsConfig | None = None
    aprsd: AprsdConfig | None = None
    satellites: SatellitesConfig = Field(default_factory=SatellitesConfig)
    direwolf: DirewolfConfig | None = None
    graywolf: GraywolfConfig | None = None
    modem: ModemConfig = Field(default_factory=ModemConfig)
    watchdog: WatchdogConfig | None = None
    sinks: list[SinkConfig] = Field(default_factory=lambda: [SinkConfig(type="tui")])

    @model_validator(mode="after")
    def _select_first_rig(self) -> Config:
        if self.rigs and self.rig == RigConfig():
            # Bypass validate_assignment to avoid infinite recursion.
            object.__setattr__(self, "rig", self.rigs[0])
        return self

    def effective_direwolf(self) -> DirewolfConfig | None:
        """The selected rig's ``[rig.direwolf]`` laid over the global ``[direwolf]``.

        Only the keys the rig block sets override the global value (host, port, install_path,
        extra_args), except the profile configs: ``aprs_config`` and ``packet_config`` select
        one radio's sound card and PTT, so a rig block that sets either one owns both, and a
        profile it leaves out is unset for that rig, never inherited from another radio's
        global config. A rig without its own block uses the global one as is. None when
        neither is configured.
        """
        return _overlay(self.direwolf, self.rig.direwolf, PROFILE_CONFIG_KEYS)

    def effective_graywolf(self) -> GraywolfConfig | None:
        """``[rig.graywolf]`` over ``[graywolf]``, by the same rules as Direwolf."""
        return _overlay(self.graywolf, self.rig.graywolf, GRAYWOLF_CONFIG_KEYS)

    def modem_name(self, rig: RigConfig | None = None) -> ModemName:
        """The modem of *rig*, or of the selected one."""
        return (rig or self.rig).modem or self.modem.use

    def effective_modem(self) -> DirewolfConfig | GraywolfConfig | None:
        """Settings of the one modem the selected rig uses."""
        if self.modem_name() == "graywolf":
            return self.effective_graywolf()
        return self.effective_direwolf()

    def rig_owns_direwolf_profiles(self) -> bool:
        """True when the selected rig's ``[rig.direwolf]`` sets its own profile configs."""
        rig_dw = self.rig.direwolf
        return rig_dw is not None and bool(rig_dw.model_fields_set & PROFILE_CONFIG_KEYS)

    def effective_rigctld(self) -> RigctldConfig | None:
        """The selected rig's ``[rig.rigctld]`` if it has one, else the global ``[rigctld]``.

        Unlike ``[rig.direwolf]`` this replaces the global block outright: a partial
        ``[rig.rigctld]`` does not inherit anything from ``[rigctld]``.
        """
        return self.rig.rigctld or self.rigctld

    def select_rig(self, name: str | None = None) -> None:
        """Set *self.rig* to the rig matching *name* (first rig if None)."""
        if name is None:
            object.__setattr__(self, "rig", self.rigs[0])
            return
        for r in self.rigs:
            if r.name.lower() == name.lower():
                object.__setattr__(self, "rig", r)
                return
        available = ", ".join(r.name for r in self.rigs)
        raise ValueError(f"Unknown rig '{name}'. Available: {available}")


def _overlay[M: BaseModel](
    shared: M | None, own: M | None, config_keys: frozenset[str]
) -> M | None:
    if shared is None or own is None:
        return own or shared
    overrides = own.model_dump(exclude_unset=True)
    if overrides.keys() & config_keys:
        for key in config_keys:
            overrides.setdefault(key, None)
    return shared.model_copy(update=overrides)


def _parse_rigs(data: dict) -> list[RigConfig]:
    """Parse rig entries.  Supports both ``[rig]`` (single) and ``[[rig]]`` (list)."""
    raw = data.get("rig")
    if raw is None:
        return [RigConfig()]
    if isinstance(raw, dict):
        raw.setdefault("name", "default")
        return [RigConfig(**raw)]
    rigs: list[RigConfig] = []
    for i, entry in enumerate(raw):
        entry.setdefault("name", f"rig{i + 1}")
        rigs.append(RigConfig(**entry))
    return rigs if rigs else [RigConfig()]


def _parse_sinks(data: dict) -> list[SinkConfig]:
    """Parse all sink entries (including disabled ones)."""
    raw = data.get("sink", [{"type": "tui"}])
    if isinstance(raw, dict):
        raw = [raw]
    return [SinkConfig(**entry) for entry in raw]


def load_config(path: Path | None) -> Config:
    """Load configuration from a TOML file.

    If *path* is None, auto-discovers ``rigtop.toml`` in the current directory.
    Returns defaults if no file is found.
    """
    if path is None:
        auto = Path("rigtop.toml")
        if auto.is_file():
            path = auto
        else:
            return Config()

    with path.open("rb") as f:
        data = tomllib.load(f)

    if "aprstop" in data:
        # Renamed in 0.13; ignoring it would silently send :msg through the legacy sink.
        raise ValueError("config: the [aprstop] section was renamed to [aprsd]; please rename it")

    general = data.get("general", {})
    rigs = _parse_rigs(data)
    rigctld_raw = data.get("rigctld")
    gps_raw = data.get("gps_fallback")
    gps_static_raw = data.get("gps_static")
    aprs_raw = data.get("aprs")
    bbs_raw = data.get("bbs")
    aprsd_raw = data.get("aprsd")
    direwolf_raw = data.get("direwolf")
    watchdog_raw = data.get("watchdog")
    sinks = _parse_sinks(data)
    aprsd = AprsdConfig(**aprsd_raw) if aprsd_raw else None
    if aprsd and aprsd.token_file:
        # Relative to the config file, not to wherever rigtop was started from.
        aprsd.token_file = str(path.absolute().parent / Path(aprsd.token_file).expanduser())

    cfg = Config(
        interval=general.get("interval", 2.0),
        once=general.get("once", False),
        meters=general.get("meters", True),
        mouse=general.get("mouse", True),
        log_level=general.get("log_level", "WARNING").upper(),
        rigs=rigs,
        rigctld=RigctldConfig(**rigctld_raw) if rigctld_raw else None,
        gps_fallback=GpsConfig(**gps_raw) if gps_raw else None,
        gps_static=GpsStaticConfig(**gps_static_raw) if gps_static_raw else None,
        aprs=AprsConfig(**aprs_raw) if aprs_raw else None,
        bbs=BbsConfig(**bbs_raw) if bbs_raw else None,
        aprsd=aprsd,
        satellites=SatellitesConfig(**data.get("satellites", {})),
        direwolf=DirewolfConfig(**direwolf_raw) if direwolf_raw else None,
        graywolf=GraywolfConfig(**data["graywolf"]) if data.get("graywolf") else None,
        modem=ModemConfig(**data.get("modem", {})),
        watchdog=WatchdogConfig(**watchdog_raw) if watchdog_raw else None,
        sinks=sinks,
    )
    for rig in cfg.rigs:
        if cfg.modem_name(rig) == "graywolf" and not (cfg.graywolf or rig.graywolf):
            raise ValueError(f"config: rig '{rig.name}' uses Graywolf, but there is no [graywolf]")
    cfg.select_rig()
    return cfg
