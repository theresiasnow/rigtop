"""`cli.main` hands the rig-fix poster to both runners and stops it on the way out.

The poster itself is covered in test_aprsd_rigfix.py; these tests only check the wiring that
nothing else exercises: the object `_start_rig_fix_poster` returns must reach `RigtopApp`
(TUI) and `AppResources` (console), and `_shutdown` must stop it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import rigtop.cli as cli
import rigtop.sinks.tui as tui_module

CONFIG = """
[rig]
has_cat = false

[aprsd]
enabled = true
token = "t"
post_position = true
"""


class Sentinel:
    """Stands in for the poster: only identity and stop() matter here."""

    def __init__(self) -> None:
        self.stops: list[float] = []

    def stop(self, wait: float = 0.0) -> None:
        self.stops.append(wait)

    def offer(self, pos) -> None:
        pass

    def view(self):
        return SimpleNamespace(state="waiting", text="")


@pytest.fixture
def wiring(monkeypatch, tmp_path):
    """Run `cli.main` with everything that touches the network, a rig or the screen replaced."""
    sentinel = Sentinel()
    seen: dict = {"app": [], "console": [], "cfgs": []}

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            seen["app"].append(kwargs)

        def run(self, **kwargs) -> None:
            seen["ran"] = True

    def start_poster(cfg):
        seen["cfgs"].append(cfg)
        return sentinel

    path = tmp_path / "rigtop.toml"
    path.write_text(CONFIG, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "force_utf8_output", lambda: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda cfg: None)
    monkeypatch.setattr(cli, "_preload_zones", lambda: None)
    monkeypatch.setattr(cli, "_start_aprsd", lambda cfg, sinks, buf: (None, None, None))
    monkeypatch.setattr(cli, "_start_rig_fix_poster", start_poster)
    monkeypatch.setattr(cli, "_run_console", lambda cfg, res: seen["console"].append(res))
    monkeypatch.setattr(tui_module, "RigtopApp", FakeApp)

    def run_main(*flags: str) -> None:
        monkeypatch.setattr("sys.argv", ["rigtop", "-c", str(path), *flags])
        cli.main()

    return SimpleNamespace(sentinel=sentinel, seen=seen, run=run_main)


def test_the_tui_gets_the_poster(wiring):
    wiring.run()
    assert wiring.seen.get("ran") is True
    (kwargs,) = wiring.seen["app"]
    assert kwargs["rig_fix_poster"] is wiring.sentinel
    assert wiring.seen["console"] == []  # TUI mode: the console loop is not used


def test_the_console_runner_gets_the_poster_in_its_resources(wiring):
    wiring.run("--console")
    (res,) = wiring.seen["console"]
    assert res.rig_fix_poster is wiring.sentinel
    assert wiring.seen["app"] == []  # console mode: no TUI app is built


@pytest.mark.parametrize("flags", [(), ("--console",)], ids=["tui", "console"])
def test_the_poster_is_started_from_the_loaded_config_and_stopped_at_shutdown(wiring, flags):
    wiring.run(*flags)
    (cfg,) = wiring.seen["cfgs"]
    assert cfg.aprsd.post_position and cfg.aprsd.post_source == "ic705"
    assert wiring.sentinel.stops == [1.0]  # stopped once, with a bounded wait


def test_the_poster_is_stopped_even_when_the_app_dies(wiring, monkeypatch):
    class Dying:
        def __init__(self, **kwargs) -> None:
            pass

        def run(self, **kwargs) -> None:
            raise RuntimeError("boom")

    monkeypatch.setattr(tui_module, "RigtopApp", Dying)
    with pytest.raises(SystemExit):
        wiring.run()
    assert wiring.sentinel.stops == [1.0]
