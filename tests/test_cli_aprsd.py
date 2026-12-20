"""cli wiring of the aprsd clients: enabled/disabled, shutdown, and console mode."""

from __future__ import annotations

import itertools
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import rigtop.app as app_module
import rigtop.cli as cli
from rigtop.config import AprsdConfig, Config
from rigtop.sinks.position_picker import console_update
from rigtop.sinks.tui import MessageBuffer
from rigtop.sources.aprsd_position import PositionView, parse_position
from tests.fake_aprsd_position import provider


def _cfg(**aprsd) -> Config:
    return Config(aprsd=AprsdConfig(**aprsd) if aprsd else None)


class TestStartAprsd:
    def test_disabled_builds_nothing_and_opens_nothing(self, monkeypatch):
        for name in ("AprsdInbox", "AprsdPosition"):
            monkeypatch.setattr(
                cli, name, MagicMock(side_effect=AssertionError(f"{name} must not be built"))
            )
        monkeypatch.setattr(
            "rigtop.sources.aprsd._urlopen",
            MagicMock(side_effect=AssertionError("no network call when aprsd is off")),
        )
        before = threading.active_count()
        sink = MagicMock()
        for cfg in (_cfg(), _cfg(enabled=False, token="t")):  # no section, and a disabled one
            assert cli._start_aprsd(cfg, [sink], MessageBuffer()) == (None, None, None)
        sink.disable_messaging.assert_not_called()  # the legacy sink keeps its messaging
        assert threading.active_count() == before

    def test_enabled_builds_and_starts_both_and_mutes_the_legacy_sinks(self, monkeypatch):
        inbox_cls, position_cls = MagicMock(), MagicMock()
        monkeypatch.setattr(cli, "AprsdInbox", inbox_cls)
        monkeypatch.setattr(cli, "AprsdPosition", position_cls)
        sink = MagicMock()
        buf = MessageBuffer()
        cfg = _cfg(enabled=True, url="http://127.0.0.1:9", token="tok", poll_interval=5.0)

        inbox, send, position = cli._start_aprsd(cfg, [sink], buf)

        inbox_cls.assert_called_once_with("http://127.0.0.1:9", "tok", buf, 5.0)
        position_cls.assert_called_once_with("http://127.0.0.1:9", "tok", 5.0)
        assert inbox is inbox_cls.return_value and position is position_cls.return_value
        assert send is inbox.send
        inbox.start.assert_called_once_with()
        position.start.assert_called_once_with()
        sink.disable_messaging.assert_called_once_with()


class TestShutdown:
    def test_stops_the_position_poller_and_the_inbox(self):
        position, inbox = MagicMock(), MagicMock()
        cli._shutdown(cli.AppResources(rig=None, aprsd_inbox=inbox, aprsd_position=position))
        position.stop.assert_called_once_with(wait=1.0)
        inbox.stop.assert_called_once_with(wait=1.0)

    def test_without_aprsd_there_is_nothing_to_stop(self):
        cli._shutdown(cli.AppResources(rig=None))  # must not raise


class TestConsoleWiring:
    NOTE = "pinned source 'x' no longer configured; reverted to auto"

    def _view(self, note=None) -> PositionView:
        st = parse_position(
            {
                "selected": "tbeam",
                "fix_state": "fix",
                "age_s": 1.0,
                "locator": "JO99bc",
                "selection": {"mode": "auto", "preference": ["tbeam"], "note": note},
                "providers": [provider("tbeam")],
            }
        )
        return PositionView(
            polled=True, available=True, can_select=True, status=st, fetched_at=time.monotonic()
        )

    def _run_console(self, monkeypatch, position):
        captured: dict = {}
        monkeypatch.setattr(cli, "run", lambda *a, **k: captured.update(k, args=a))
        res = cli.AppResources(rig=None, sinks=[], aprsd_position=position)
        cli._run_console(Config(), res)
        return captured

    def test_the_console_gets_the_line_with_the_note_and_a_key_without_the_age(self, monkeypatch):
        position = SimpleNamespace(view=lambda: self._view(self.NOTE))
        note = self._run_console(monkeypatch, position)["position_note"]
        key, line = note()
        assert line == f"aprsd GPS: tbeam · fix · 1s · JO99bc · aprsd: {self.NOTE}"
        assert key == console_update(self._view(self.NOTE))[0]
        assert "1s" in line and "75h" not in line
        assert self.NOTE in key  # a changed note prints again

    def test_without_aprsd_the_console_has_no_position_note(self, monkeypatch):
        assert self._run_console(monkeypatch, None)["position_note"] is None


class TestConsoleLoopPrintsOnChangeOnly:
    def _loop(self, monkeypatch, capsys, updates):
        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)
        monkeypatch.setattr(app_module.time, "sleep", lambda s: None)
        feed = iter(updates)

        def note():
            try:
                return next(feed)
            except StopIteration:
                raise KeyboardInterrupt from None  # ends the loop, as Ctrl+C does

        app_module.run(None, [], interval=0.1, position_note=note)
        return [ln for ln in capsys.readouterr().out.splitlines() if "aprsd GPS" in ln]

    def _view(self, selected="tbeam") -> PositionView:
        st = parse_position(
            {
                "selected": selected,
                "fix_state": "fix",
                "age_s": 1.0,
                "locator": "JO99bc",
                "selection": {"mode": "auto", "preference": ["tbeam", "lilygo"]},
                "providers": [provider("tbeam"), provider("lilygo")],
            }
        )
        return PositionView(polled=True, available=True, can_select=True, status=st, fetched_at=0)

    def test_an_unchanged_view_prints_once_even_as_it_ages_and_a_change_prints_again(
        self, monkeypatch, capsys
    ):
        ticks = itertools.count(1, 3)  # the clock moves 3 s per poll: the age text changes
        same = self._view()
        updates = [console_update(same, now=float(next(ticks))) for _ in range(3)]
        assert len({line for _, line in updates}) == 3  # three different lines...
        assert len({key for key, _ in updates}) == 1  # ...for one unchanged state
        updates.append(console_update(self._view("lilygo"), now=100.0))
        lines = self._loop(monkeypatch, capsys, updates)
        assert len(lines) == 2
        assert "tbeam" in lines[0] and "lilygo" in lines[1]

    def test_nothing_is_printed_before_the_first_poll(self, monkeypatch, capsys):
        assert self._loop(monkeypatch, capsys, [console_update(PositionView())] * 3) == []
