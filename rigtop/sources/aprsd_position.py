"""Client for aprsd's own-position API: which GPS source is active, and switching it.

aprsd owns the named own-position sources and the selection between them; this module only
reads `GET /v1/position` and writes `PUT /v1/position/selection` through the same HTTP
helpers as the inbox (bearer token, no redirects, one error mapping). It never opens a GPS or
serial device and never talks to a database.

Coordinates are sensitive: `PositionStatus` has no lat/lon/alt field, so they cannot reach a
log line or a panel from here. Only the source name, fix state, age and Maidenhead locator
are kept.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from loguru import logger

from rigtop.sources.aprsd import (
    _MAX_BACKOFF,
    ApiIncompatibleError,
    _get_json,
    _urlopen,
    error_code_message,
    fetch_info,
)

POSITION_CAP = "position"  # a position provider is enabled
# aprsd advertises this whenever any ENABLED source exists (legacy tables included), so a
# server that has `position` without it is an aprsd that cannot switch sources (pre-PR #27).
SELECTION_CAP = "position_selection"
NO_SWITCH_REASON = "this aprsd version cannot switch sources (upgrade aprsd)"
MIN_INTERVAL = 2.0  # seconds; this poller never asks aprsd more often than that

_FIX_STATES = frozenset({"fix", "static", "none"})
_LOCATOR = re.compile(r"[A-Ra-r]{2}\d{2}(?:[A-Xa-x]{2}(?:\d{2}(?:[A-Xa-x]{2})?)?)?")
_MAX_TEXT = 64


def _clean(value: object, limit: int = _MAX_TEXT) -> str:
    """A short single-line printable string from untrusted aprsd JSON ("" for non-strings)."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isprintable())[:limit]


def _age(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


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
    selection = Selection(
        mode=mode,
        pinned=_clean(sel.get("pinned")) or None,
        preference=tuple(n for n in map(_clean, pref if isinstance(pref, list) else []) if n),
        note=_clean(sel.get("note"), 160) or None,
    )
    providers = body.get("providers")
    parsed = map(_parse_provider, providers) if isinstance(providers, list) else ()
    fix_state = body.get("fix_state")
    locator = body.get("locator")
    return PositionStatus(
        selected=_clean(body.get("selected")) or None,
        fix_state=fix_state if fix_state in _FIX_STATES else "none",
        age_s=_age(body.get("age_s")),
        locator=locator if isinstance(locator, str) and _LOCATOR.fullmatch(locator) else None,
        selection=selection,
        providers=tuple(p for p in parsed if p is not None),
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


def fetch_position(url: str, token: str, timeout: float = 5.0) -> PositionStatus:
    """GET /v1/position. Raises PermissionError/OSError, ValueError or TypeError on failure."""
    return parse_position(_get_json(url, token, "/v1/position", timeout))


def _put_error_text(e: urllib.error.HTTPError) -> str:
    code, msg = error_code_message(e)
    if e.code in (401, 403):
        return "Not changed: aprsd rejected the token (check [aprsd] token)"
    detail = _clean(f"{code}: {msg}" if code and msg else code or msg, 200)
    return f"Not changed: {detail or f'HTTP {e.code}'}"


def put_selection(
    url: str, token: str, payload: dict, timeout: float = 10.0
) -> tuple[SelectResult, PositionStatus | None]:
    """PUT /v1/position/selection. Never raises; says exactly what happened."""
    req = urllib.request.Request(
        f"{url.rstrip('/')}/v1/position/selection",
        data=json.dumps(payload).encode(),
        method="PUT",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with _urlopen(req, timeout=timeout) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        return SelectResult(False, _put_error_text(e)), None
    except urllib.error.URLError as e:
        return SelectResult(False, f"Not changed: aprsd unreachable ({e.reason})"), None
    except TimeoutError:
        text = "aprsd did not answer in time: the selection may have been applied"
        return SelectResult(False, text), None
    except ValueError:  # 200 with a body we cannot read: the change itself went through
        return SelectResult(True, "Selection changed"), None
    except OSError as e:
        text = f"aprsd connection lost: the selection may have been applied ({e})"
        return SelectResult(False, text), None
    try:
        status = parse_position(body)
    except TypeError:
        return SelectResult(True, "Selection changed"), None
    return SelectResult(True, "Selection changed"), status


class AprsdPosition:
    """Background poller for the own-position source, plus the selection writer.

    Never raises into the UI: a failure keeps the last good reading, marks it stale and backs
    off up to _MAX_BACKOFF. It asks `GET /v1/position` only while aprsd advertises `position`;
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

    def view(self) -> PositionView:
        return self._view

    def next_delay(self) -> float:
        if self._idle:
            return max(_MAX_BACKOFF, self._interval)
        if self._failures == 0:
            return self._interval
        return min(self._interval * 2**self._failures, max(_MAX_BACKOFF, self._interval))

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
                self._unavailable("aprsd has no position capability (old aprsd?)")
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
        self._caps = None  # re-read GET /v1 next time
        self._failures = 0
        self._idle = True
        with self._lock:
            self._view = PositionView(polled=True, reason=reason)

    def _fail(self, reason: str) -> None:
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
        result, status = self._put(self._url, self._token, payload)
        if status is None and not self._stop.is_set():
            # Refused, unreadable or unanswered: the real state is whatever aprsd says now,
            # not what we assume. Ask (we are on the worker thread; poll_once never raises).
            self.poll_once()
        elif status is not None and not self._stop.is_set():
            with self._lock:
                self._gen += 1
                self._view = PositionView(
                    polled=True,
                    available=True,
                    can_select=True,
                    status=status,
                    fetched_at=self._clock(),
                )
        return result

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="aprsd-position", daemon=True)
        self._thread.start()

    def stop(self, wait: float = 0.0) -> None:
        self._stop.set()
        if wait > 0 and self._thread is not None:
            self._thread.join(wait)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self.next_delay())
