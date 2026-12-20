"""Client for aprsd's own-position API: which GPS source is active, and switching it.

aprsd owns the named own-position sources and the selection between them; this module only
reads `GET /v1/position` and writes `PUT /v1/position/selection` through the same HTTP
helpers as the inbox (bearer token, no redirects, one error mapping). It never opens a GPS or
serial device and never talks to a database.

This changes aprsd's own position only; rigtop's APRS-IS beacon and its NMEA/gpsd/WSJT-X
outputs keep using rigtop's own position (rigctld → GPS2IP → static).

Coordinates are sensitive: `PositionStatus` has no lat/lon/alt field, so they cannot reach a
log line or a panel from here. Only the source name, fix state, age and Maidenhead locator
are kept.
"""

from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass, replace

from loguru import logger

from rigtop.sources.aprsd import (
    MAX_BACKOFF,
    ApiIncompatibleError,
    AprsdRefused,
    AprsdUncertain,
    AprsdUnreachable,
    backoff_delay,
    fetch_info,
    get_json,
    request_json,
)

POSITION_CAP = "position"  # a position provider is enabled
# Shown by every aprsd client that polls position: `position` is advertised only when a source is
# enabled, so "none enabled" and "aprsd too old" look the same from here.
NO_POSITION_SOURCE = "aprsd has no position source enabled (or is too old)"
# aprsd advertises this whenever any ENABLED source exists (legacy tables included), so a
# server that has `position` without it is an aprsd that cannot switch sources (pre-PR #27).
SELECTION_CAP = "position_selection"
NO_SWITCH_REASON = "this aprsd version cannot switch sources (upgrade aprsd)"
MIN_INTERVAL = 2.0  # seconds; this poller never asks aprsd more often than that

_FIX_STATES = frozenset({"fix", "static", "none"})
_LOCATOR = re.compile(r"[A-Ra-r]{2}\d{2}(?:[A-Xa-x]{2}(?:\d{2}(?:[A-Xa-x]{2})?)?)?")
_MAX_TEXT = 64
_MAX_ITEMS = 32  # providers and preference entries that are ever read from one reply
SELECT_UNKNOWN_TEXT = "aprsd client error: the selection may have been applied"


def _clean(value: object, limit: int = _MAX_TEXT) -> str:
    """A short single-line printable string from untrusted aprsd JSON ("" for non-strings)."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable())[:limit]


def _age(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        age = float(value)
    except OverflowError:  # an int too large for a float
        return None
    return age if math.isfinite(age) and age >= 0 else None


@dataclass(frozen=True)
class Provider:
    name: str
    type: str  # "nmea-tcp" | "api" | "static" (unknown values are shown as sent)
    mode: str
    state: str  # "fix" | "stale" | "invalid" | "disconnected" | "waiting"
    detail: str
    age_s: float | None


@dataclass(frozen=True)
class Selection:
    mode: str  # "auto" | "pinned"
    pinned: str | None
    preference: tuple[str, ...]
    note: str | None = None  # aprsd: the saved choice could not be fully restored at start


@dataclass(frozen=True)
class PositionStatus:
    selected: str | None
    fix_state: str  # "fix" | "static" | "none"
    age_s: float | None
    locator: str | None
    selection: Selection
    providers: tuple[Provider, ...]


def _parse_provider(raw: object) -> Provider | None:
    if not isinstance(raw, dict):
        return None
    name = _clean(raw.get("name"))
    if not name:
        return None
    return Provider(
        name=name,
        type=_clean(raw.get("type")),
        mode=_clean(raw.get("mode")),
        state=_clean(raw.get("state")),
        detail=_clean(raw.get("detail"), 120),
        age_s=_age(raw.get("age_s")),
    )


def parse_position(body: object) -> PositionStatus:
    """Turn a GET /v1/position (or PUT selection) body into a PositionStatus.

    Unknown extra fields are ignored; anything malformed degrades to "no position" rather than
    claiming a fix. Raises TypeError when the body is not a JSON object.
    """
    if not isinstance(body, dict):
        raise TypeError("unexpected aprsd response")
    sel = body.get("selection")
    sel = sel if isinstance(sel, dict) else {}
    mode = sel.get("mode") if sel.get("mode") in ("auto", "pinned") else "auto"
    pref = sel.get("preference")
    names = (_clean(n) for n in (pref[:_MAX_ITEMS] if isinstance(pref, list) else []))
    selection = Selection(
        mode=mode,
        pinned=_clean(sel.get("pinned")) or None,
        preference=tuple(dict.fromkeys(n for n in names if n)),  # each name once, in order
        note=_clean(sel.get("note"), 160) or None,
    )
    raw_providers = body.get("providers")
    by_name: dict[str, Provider] = {}
    for raw in raw_providers[:_MAX_ITEMS] if isinstance(raw_providers, list) else ():
        p = _parse_provider(raw)
        if p is not None:
            by_name.setdefault(p.name, p)  # a repeated name keeps its first entry
    fix_state = body.get("fix_state")
    locator = body.get("locator")
    return PositionStatus(
        selected=_clean(body.get("selected")) or None,
        fix_state=fix_state if isinstance(fix_state, str) and fix_state in _FIX_STATES else "none",
        age_s=_age(body.get("age_s")),
        locator=locator if isinstance(locator, str) and _LOCATOR.fullmatch(locator) else None,
        selection=selection,
        providers=tuple(by_name.values()),
    )


@dataclass(frozen=True)
class PositionView:
    """Everything the UI needs, as one immutable snapshot (safe to read from any thread)."""

    polled: bool = False  # a poll has finished at least once
    available: bool = False  # aprsd advertises `position`
    can_select: bool = False  # aprsd advertises `position_selection`
    reason: str = ""  # why not available / what is wrong, one line
    status: PositionStatus | None = None  # last good reading
    fetched_at: float | None = None  # monotonic time of `status`
    error: str = ""  # the current outage, "" when the last poll worked


@dataclass(frozen=True)
class SelectResult:
    ok: bool
    text: str  # one line for the user
    fix_state: str | None = None  # of the status aprsd returned with a successful change


def fetch_position(url: str, token: str, timeout: float = 5.0) -> PositionStatus:
    """GET /v1/position. Raises PermissionError/OSError, ValueError or TypeError on failure."""
    return parse_position(get_json(url, token, "/v1/position", timeout))


def _put_error_text(e: AprsdRefused) -> str:
    if e.status in (401, 403):
        return "Not changed: aprsd rejected the token (check [aprsd] token)"
    detail = _clean(f"{e.code}: {e.message}" if e.code and e.message else e.code or e.message, 200)
    return f"Not changed: {detail or f'HTTP {e.status}'}"


def put_selection(
    url: str, token: str, payload: dict, timeout: float = 10.0
) -> tuple[SelectResult, PositionStatus | None]:
    """PUT /v1/position/selection. Never raises; says exactly what happened.

    Once the request has been sent, every outcome that is not an answer from aprsd (timeout,
    lost connection, broken reply) says the selection *may have been applied*.
    """
    try:
        body = request_json(
            "PUT", url, token, "/v1/position/selection", payload, timeout, lenient=True
        )
    except AprsdRefused as e:
        return SelectResult(False, _put_error_text(e)), None
    except AprsdUnreachable as e:
        return SelectResult(False, f"Not changed: aprsd unreachable ({e.reason})"), None
    except AprsdUncertain as e:
        if e.timed_out:
            text = "aprsd did not answer in time: the selection may have been applied"
        else:
            text = f"aprsd connection lost: the selection may have been applied ({e})"
        return SelectResult(False, text), None
    except Exception as e:  # nothing from aprsd may take the TUI down; no body, no coordinates
        logger.warning("aprsd selection failed unexpectedly ({})", type(e).__name__)
        return SelectResult(False, SELECT_UNKNOWN_TEXT), None
    try:
        status = parse_position(body)  # None (an unreadable 2xx body) is a TypeError
    except Exception:  # the change itself went through; only the reply is unusable
        return SelectResult(True, "Selection changed"), None
    return SelectResult(True, "Selection changed"), status


class AprsdPosition:
    """Background poller for the own-position source, plus the selection writer.

    Never raises into the UI: a failure keeps the last good reading, marks it stale and backs
    off up to MAX_BACKOFF. It asks `GET /v1/position` only while aprsd advertises `position`;
    an old aprsd or a missing capability is a plain "unavailable" state, not an error.
    """

    def __init__(
        self,
        url: str,
        token: str,
        interval: float = 3.0,
        put=put_selection,
        clock=time.monotonic,
    ) -> None:
        self._url = url
        self._token = token
        self._interval = max(interval, MIN_INTERVAL)
        self._put = put
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._view = PositionView()
        self._caps: frozenset[str] | None = None  # None: GET /v1 must be (re-)read
        self._failures = 0
        self._idle = False  # aprsd answered but has nothing to poll: re-check slowly
        self._gen = 0  # bumped by every selection, so a poll that began earlier is dropped
        self._lock = threading.Lock()  # serialises PUTs against poll results
        self._wake = threading.Event()  # set by stop() and request_refresh(): poll now

    def view(self) -> PositionView:
        return self._view

    def next_delay(self) -> float:
        if self._idle:
            return max(MAX_BACKOFF, self._interval)
        return backoff_delay(self._interval, self._failures)

    def poll_once(self) -> None:
        """One attempt. Never raises."""
        gen = self._gen
        try:
            if self._caps is None:
                info = fetch_info(self._url, self._token, needed=None)
                self._caps = info.capabilities
            if POSITION_CAP not in self._caps:
                # Old aprsd (or no provider enabled): nothing to poll. Look again later,
                # since aprsd may be upgraded or reconfigured while rigtop runs.
                self._unavailable(NO_POSITION_SOURCE)
                return
            status = fetch_position(self._url, self._token)
        except ApiIncompatibleError as e:
            self._fail(str(e))
            return
        except (OSError, ValueError, TypeError, RecursionError) as e:  # PermissionError: OSError
            self._fail(str(e) or type(e).__name__)
            return
        except Exception as e:  # a poller that dies silently is worse than a noisy one
            logger.exception("aprsd position poll crashed")
            self._fail(f"aprsd client error ({type(e).__name__})")
            return
        if self._stop.is_set():
            return
        self._failures = 0
        self._idle = False
        can_select = SELECTION_CAP in (self._caps or ())
        with self._lock:
            if gen != self._gen:
                return  # a selection landed meanwhile; this reading may predate it
            self._view = PositionView(
                polled=True,
                available=True,
                can_select=can_select,
                reason="" if can_select else NO_SWITCH_REASON,
                status=status,
                fetched_at=self._clock(),
            )

    def _unavailable(self, reason: str) -> None:
        reason = _clean(reason, 200)  # reason text may come from aprsd
        self._caps = None  # re-read GET /v1 next time
        self._failures = 0
        self._idle = True
        with self._lock:
            self._view = PositionView(polled=True, reason=reason)

    def _fail(self, reason: str) -> None:
        reason = _clean(reason, 200) or "aprsd error"  # reason text may come from aprsd
        logger.debug("aprsd position poll failed: {}", reason)
        if self._stop.is_set():
            return
        self._caps = None  # re-read GET /v1: the service may have been replaced
        self._idle = False
        self._failures += 1
        with self._lock:
            old = self._view
            self._view = PositionView(
                polled=True,
                available=old.available,
                can_select=old.can_select,
                reason=reason,
                status=old.status,
                fetched_at=old.fetched_at,
                error=reason,
            )

    def select_auto(self, preference: list[str] | None = None) -> SelectResult:
        payload: dict = {"mode": "auto"}
        if preference is not None:
            payload["preference"] = list(preference)
        return self._select(payload)

    def select_pinned(self, name: str) -> SelectResult:
        return self._select({"mode": "pinned", "source": name})

    def _select(self, payload: dict) -> SelectResult:
        """PUT the selection. Blocks until aprsd answers: call it from a worker thread."""
        view = self._view
        if not view.can_select:
            return SelectResult(False, f"Not changed: {view.reason or 'selection unavailable'}")
        try:
            result, status = self._put(self._url, self._token, payload)
        except Exception as e:  # last resort: a failing writer must not reach the UI
            logger.warning("aprsd selection failed unexpectedly ({})", type(e).__name__)
            result, status = SelectResult(False, SELECT_UNKNOWN_TEXT), None
        if self._stop.is_set():
            return result
        if status is None:
            # Refused, unreadable or unanswered: the real state is whatever aprsd says now, not
            # what we assume. The poller thread (the only one that touches poll state) asks.
            self.request_refresh()
            return result
        with self._lock:
            self._gen += 1
            self._view = PositionView(
                polled=True,
                available=True,
                can_select=True,
                status=status,
                fetched_at=self._clock(),
            )
        return replace(result, fix_state=status.fix_state)

    def request_refresh(self) -> None:
        """Ask the poller thread to read aprsd now instead of when its delay is up."""
        self._wake.set()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="aprsd-position", daemon=True)
        self._thread.start()

    def stop(self, wait: float = 0.0) -> None:
        self._stop.set()
        self._wake.set()
        if wait > 0 and self._thread is not None:
            self._thread.join(wait)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()  # a refresh asked for while polling stays set for the wait below
            self.poll_once()
            self._wake.wait(self.next_delay())
