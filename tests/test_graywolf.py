"""Graywolf as the alternative to Direwolf: config, launcher, and what it may not do."""

from __future__ import annotations

import asyncio
import socket
import sys
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from rigtop import cli, graywolf_launcher
from rigtop.config import load_config
from rigtop.direwolf_launcher import DirewolfLauncher
from rigtop.graywolf_launcher import GraywolfLauncher, port_open, short_log_line
from rigtop.sat_tracker import TrackState
from rigtop.sinks.tui import RigtopApp
from tests.test_sat_tui import T0, make_service, run_pass

# Listens like Graywolf, tells which database it got, and notes a clean shutdown.
FAKE = """
import pathlib, signal, socket, sys, time
db, port, stubborn = pathlib.Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3] == "stubborn"
def bye(*_):
    if not stubborn:
        db.with_suffix(".clean").touch()
        sys.exit(0)
for name in ("SIGTERM", "SIGBREAK"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), bye)
srv = socket.create_server(("127.0.0.1", port))
print(f'time=2026-12-29T12:00:00Z level=INFO msg="running {db.name}"', flush=True)
while True:
    time.sleep(0.05)
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def make_launcher(tmp_path):
    made = []
    script = tmp_path / "fake.py"
    script.write_text(FAKE, encoding="utf-8")

    def _make(*profiles, stubborn=False):
        dbs = {}
        for profile in profiles:
            dbs[profile] = tmp_path / f"{profile}.db"
            dbs[profile].touch()
        lines: list[str] = []
        lnchr = GraywolfLauncher(
            install_path=str(tmp_path),
            source_configs=dbs,
            stderr_callback=lines.append,
            kiss_port=free_port(),
        )
        # Not sys.executable: in a virtual environment on Windows that is only a starter.
        python = getattr(sys, "_base_executable", sys.executable)
        how = "stubborn" if stubborn else "normal"
        lnchr._build_command = lambda: [
            *(python, "-I", str(script), str(lnchr._active_config), str(lnchr.kiss_port), how)
        ]
        lnchr.lines = lines
        made.append(lnchr)
        return lnchr

    yield _make
    for lnchr in made:
        if lnchr._proc is not None:
            lnchr._proc.kill()
            lnchr._proc.wait()


def start(lnchr, profile="aprs", **kw):
    lnchr.switch_config(profile, **kw)
    lnchr.start(settle=0)
    wait_for(lambda: port_open("127.0.0.1", lnchr.kiss_port))


def wait_for(done, seconds=10.0):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


class TestConfig:
    @staticmethod
    def load(tmp_path, text):
        path = tmp_path / "rigtop.toml"
        path.write_text(text, encoding="utf-8")
        return load_config(path)

    def test_direwolf_unless_told_otherwise(self, tmp_path):
        cfg = self.load(tmp_path, "[direwolf]\nport = 8010\n[graywolf]\nport = 8020\n")
        assert cfg.modem_name() == "direwolf"
        assert cfg.effective_modem().port == 8010

    def test_config_decides(self, tmp_path):
        text = '[modem]\nuse = "graywolf"\n[direwolf]\nport = 8010\n[graywolf]\nport = 8020\n'
        assert self.load(tmp_path, text).effective_modem().port == 8020

    def test_each_rig_can_have_its_own(self, tmp_path):
        cfg = self.load(
            tmp_path,
            "[direwolf]\nport = 8010\n"
            '[graywolf]\nport = 8020\naprs_config = "a.db"\nreceive_config = "r.db"\n'
            '[[rig]]\nname = "one"\n'
            '[[rig]]\nname = "two"\nmodem = "graywolf"\n[rig.graywolf]\naprs_config = "b.db"\n',
        )
        assert cfg.effective_modem().port == 8010
        cfg.select_rig("two")
        gw = cfg.effective_modem()
        # Never another radio's database, the receive only one included.
        assert (gw.port, gw.aprs_config, gw.receive_config) == (8020, "b.db", None)

    @pytest.mark.parametrize(
        ("text", "error"),
        [
            ('[modem]\nuse = "greywolf"\n', "graywolf"),
            ('[modem]\nuse = "graywolf"\n[direwolf]\nport = 8010\n', r"no \[graywolf\]"),
        ],
    )
    def test_a_modem_that_cannot_be_used_is_an_error(self, tmp_path, text, error):
        with pytest.raises(ValueError, match=error):
            self.load(tmp_path, text)

    def test_launcher_and_client_are_for_the_chosen_modem_only(self, tmp_path):
        text = (
            '[modem]\nuse = "{}"\n[direwolf]\nport = 8010\ninstall_path = "d"\n'
            '[graywolf]\nport = 8020\ninstall_path = "g"\naprs_config = "a.db"\n'
        )
        for name, kind, port in (
            ("direwolf", DirewolfLauncher, 8010),
            ("graywolf", GraywolfLauncher, 8020),
        ):
            cfg = self.load(tmp_path, text.format(name))
            launcher, _ = cli._make_dw_launcher(cfg, tmp_path)
            client = cli._make_dw_client(cfg)
            assert type(launcher) is kind
            assert launcher.kiss_port == port
            assert client.address == ("127.0.0.1", port)
            assert client.label.lower() == name

    def test_no_direwolf_option_means_connect_only_for_graywolf_too(self, tmp_path):
        text = '[modem]\nuse = "graywolf"\n[graywolf]\ninstall_path = "g"\n'
        cfg = self.load(tmp_path, text)
        cfg, _ = cli._apply_cli_overrides(cfg, cli.build_parser().parse_args(["--no-direwolf"]))
        assert cli._make_dw_launcher(cfg, tmp_path) == (None, None)
        assert cli._make_dw_client(cfg) is not None


class TestLauncher:
    def test_starts_with_the_profiles_database_and_stops_cleanly(self, make_launcher, tmp_path):
        lnchr = make_launcher("aprs")
        start(lnchr)
        assert lnchr.running
        assert lnchr.active_config == "aprs"
        wait_for(lambda: "running aprs.db" in lnchr.lines)
        lnchr.stop()
        assert not lnchr.running
        assert (tmp_path / "aprs.clean").exists(), "it was ended, not asked to stop"
        assert not port_open("127.0.0.1", lnchr.kiss_port)

    def test_one_that_does_not_stop_is_ended(self, make_launcher, monkeypatch):
        monkeypatch.setattr(graywolf_launcher, "_STOP_SECONDS", 0.5)
        lnchr = make_launcher("aprs", stubborn=True)
        start(lnchr)
        proc = lnchr._proc
        lnchr.stop()
        assert proc.poll() is not None
        assert not lnchr.running

    def test_switching_restarts_it(self, make_launcher):
        lnchr = make_launcher("aprs", "packet")
        start(lnchr)
        lnchr.switch_config("packet")
        assert lnchr.running
        wait_for(lambda: "running packet.db" in lnchr.lines)

    def test_no_second_one_next_to_a_foreign_one(self, make_launcher):
        lnchr = make_launcher("aprs")
        with socket.create_server(("127.0.0.1", lnchr.kiss_port)):
            lnchr.switch_config("aprs")
            with pytest.raises(RuntimeError, match="already in use"):
                lnchr.start(settle=0)
        assert not lnchr.running

    def test_a_missing_database_is_not_created(self, make_launcher, tmp_path):
        lnchr = make_launcher("aprs")
        (tmp_path / "aprs.db").unlink()
        with pytest.raises(FileNotFoundError, match="not found"):
            lnchr.switch_config("aprs")
        with pytest.raises(FileNotFoundError, match="packet_config"):
            lnchr.switch_config("packet")

    def test_without_beacons_it_is_stopped(self, make_launcher):
        lnchr = make_launcher("aprs", "receive")
        start(lnchr)
        with pytest.raises(RuntimeError, match="beacons are off"):
            lnchr.switch_config("aprs", beacon_enabled=False)
        assert not lnchr.running
        start(lnchr, "receive", beacon_enabled=False)  # that one cannot beacon
        assert lnchr.running

    def test_receive_only_always_means_receive_config(self, make_launcher):
        lnchr = make_launcher("aprs", "receive")
        lnchr.switch_config("aprs", receive_only=True)
        assert lnchr._active_config == lnchr.source_configs["receive"]

    def test_command(self, tmp_path):
        (tmp_path / "graywolf.exe").touch()
        db = tmp_path / "a.db"
        db.touch()
        lnchr = GraywolfLauncher(
            install_path=str(tmp_path),
            source_configs={"aprs": db},
            extra_args=["-http", "127.0.0.1:8081"],
        )
        lnchr.switch_config("aprs")
        exe, *args = lnchr._build_command()
        assert Path(exe).name == "graywolf.exe"
        assert args == [*("-config", str(db), "-shutdown-timeout", "4s", "-http", "127.0.0.1:8081")]


@pytest.mark.parametrize(
    ("line", "short"),
    [
        ('time=2026-12-29T12:45:21+01:00 level=INFO msg="modem ready" pid=7', "modem ready pid=7"),
        ("time=x level=ERROR msg=failed err=no", "ERROR: failed err=no"),
        ("something else", "something else"),
    ],
)
def test_log_lines_are_shortened(line, short):
    assert short_log_line(line) == short


class Fake:
    """Records what Graywolf would have been told."""

    label = "Graywolf"
    needs_receive_config = True
    stderr_callback = None

    def __init__(self, *profiles, running=False):
        self.source_configs = dict.fromkeys(profiles, Path("x.db"))
        self.running = running
        self.active_config = "aprs" if running else None
        self.calls = []

    def switch_config(self, profile, beacon_enabled=True, *, receive_only=False):
        if not beacon_enabled:
            raise RuntimeError("beacons are off")
        self.calls.append(profile)
        self.active_config = profile

    def start(self):
        self.calls.append("start")
        self.running = True

    def stop(self):
        self.calls.append("stop")
        self.running = False


class TestSatellites:
    def test_voice_stops_it_until_the_rig_is_back(self):
        lnchr = Fake("aprs", "receive", running=True)
        service, _, _ = make_service(lnchr)
        run_pass(service, "voice", 20)
        assert service.state is TrackState.TRACKING
        assert lnchr.calls == ["stop"]
        service.step(T0 + timedelta(seconds=620))
        assert lnchr.calls == ["stop", "aprs", "start"]

    def test_packet_runs_the_receive_only_database(self):
        lnchr = Fake("aprs", "receive", running=True)
        service, _, _ = make_service(lnchr)
        run_pass(service, "aprs", 20)
        assert lnchr.calls == ["stop", "receive", "start"]

    def test_packet_without_one_only_listens(self):
        lnchr = Fake("aprs", running=True)
        service, events, _ = make_service(lnchr)
        run_pass(service, "aprs", 20)
        assert service.state is TrackState.TRACKING
        assert lnchr.calls == ["stop"]
        assert "No Graywolf receive_config: listening without decoding" in events

    def test_does_not_tune_if_it_cannot_be_stopped(self):
        lnchr = Fake("aprs", running=True)
        lnchr.stop = MagicMock(side_effect=OSError("stuck"))
        service, _, _ = make_service(lnchr)
        run_pass(service, "voice", 20)
        assert service.state is TrackState.IDLE
        service._tracker._rig.set_freq.assert_not_called()

    def test_does_not_tune_next_to_a_foreign_one(self):
        service, events, _ = make_service(None, foreign_modem=lambda: True)
        run_pass(service, "voice", 20)
        assert service.state is TrackState.IDLE
        service._tracker._rig.set_freq.assert_not_called()
        assert any("started outside rigtop" in e for e in events)

    def test_beacons_turned_off_during_the_pass_keep_it_stopped(self):
        lnchr = Fake("aprs", running=True)
        service, events, _ = make_service(lnchr, beacon_enabled=lambda: False)
        run_pass(service, "voice", 20, 620)
        assert not lnchr.running
        assert any("beacons are off" in e for e in events)

    def test_tuned_by_hand_leaves_it_stopped(self):
        lnchr = Fake("aprs", running=True)
        service, events, _ = make_service(lnchr)
        run_pass(service, "voice", 20)
        service._tracker._rig.freq = 433_500_000
        service.step(T0 + timedelta(seconds=21))
        assert not lnchr.running
        assert any("Graywolf stays stopped; :dw aprs" in e for e in events)


class TestTui:
    @pytest.mark.parametrize(
        ("label", "own_running", "answers", "foreign"),
        [
            ("Graywolf", False, True, True),
            ("Graywolf", True, True, False),
            ("Graywolf", False, False, False),
            ("Direwolf", False, True, False),  # as before
        ],
    )
    def test_foreign_graywolf(self, monkeypatch, label, own_running, answers, foreign):
        monkeypatch.setattr("rigtop.sinks.tui.port_open", lambda host, port: answers)
        client = SimpleNamespace(label=label, address=("127.0.0.1", 8001))
        lnchr = SimpleNamespace(label=label, running=own_running, stderr_callback=None)
        app = RigtopApp(rig=None, sinks=[], dw_client=client, dw_launcher=lnchr)
        assert app._foreign_graywolf() is foreign

    def test_it_is_called_by_its_name(self, monkeypatch):
        for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
            monkeypatch.setattr(RigtopApp, worker, lambda self: None)

        async def go():
            app = RigtopApp(rig=None, sinks=[], dw_launcher=Fake("aprs", running=True))
            said = []
            app.notify = lambda text, **kw: said.append(text)
            async with app.run_test():
                app.execute_command("modem")
                app.execute_command("dw")
                app._update_dw_title()
                return said, str(app.query_one("#dw-log").border_title)

        said, title = asyncio.run(go())
        assert said == ["Graywolf: running (aprs)"] * 2
        assert title.startswith("Graywolf")
