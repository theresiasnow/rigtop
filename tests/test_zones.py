from __future__ import annotations

import importlib.machinery
import sys
import threading
import time

import pytest

from rigtop import zones


def test_lookup_uses_reverse_geocoder_data_without_importing_package(tmp_path, monkeypatch):
    pkg_dir = tmp_path / "reverse_geocoder"
    pkg_dir.mkdir()
    (pkg_dir / "rg_cities1000.csv").write_text(
        "lat,lon,name,admin1,admin2,cc\n"
        "59.33258,18.06490,Stockholm,Stockholm,,SE\n"
        "40.71278,-74.00600,New York City,New York,,US\n",
        encoding="utf-8",
    )

    spec = importlib.machinery.ModuleSpec("reverse_geocoder", loader=None, is_package=True)
    spec.submodule_search_locations = [str(pkg_dir)]

    monkeypatch.setattr(
        zones._importlib_util,
        "find_spec",
        lambda name: spec if name == "reverse_geocoder" else None,
    )
    monkeypatch.setattr(zones, "_country_rows", None)
    zones._cache.clear()
    sys.modules.pop("reverse_geocoder", None)

    result = zones.lookup(59.33, 18.07)

    assert result["cc"] == "SE"
    assert result["country"] == "Sweden"
    assert result["cq"] == "14"
    assert result["iaru"] == "18"
    assert "reverse_geocoder" not in sys.modules


def _isolate(monkeypatch, *, spec=None, meipass=None):
    monkeypatch.setattr(
        zones._importlib_util,
        "find_spec",
        lambda name: spec if name == "reverse_geocoder" else None,
    )
    monkeypatch.setattr(zones, "_country_rows", None)
    if meipass is None:
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    else:
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    zones._cache.clear()


def test_frozen_bundle_data_dir_is_used_when_the_module_is_absent(tmp_path, monkeypatch):
    data = tmp_path / "reverse_geocoder"
    data.mkdir()
    (data / "rg_cities1000.csv").write_text(
        "lat,lon,name,admin1,admin2,cc\n59.33258,18.06490,Stockholm,Stockholm,,SE\n",
        encoding="utf-8",
    )
    _isolate(monkeypatch, spec=None, meipass=tmp_path)
    assert zones.lookup(59.33, 18.07)["cc"] == "SE"


def test_missing_data_gives_empty_country_not_a_crash(monkeypatch):
    _isolate(monkeypatch, spec=None)
    result = zones.lookup(59.33, 18.07)
    assert result["cc"] == ""
    assert result["country"] == ""


def test_nearest_city_wins_and_longitude_wraps_at_the_date_line(tmp_path, monkeypatch):
    pkg = tmp_path / "reverse_geocoder"
    pkg.mkdir()
    (pkg / "rg_cities1000.csv").write_text(
        "lat,lon,name,admin1,admin2,cc\n-17.74,-179.9,Taveuni,,,FJ\n-17.74,170.0,Port Vila,,,VU\n",
        encoding="utf-8",
    )
    spec = importlib.machinery.ModuleSpec("reverse_geocoder", loader=None, is_package=True)
    spec.submodule_search_locations = [str(pkg)]
    _isolate(monkeypatch, spec=spec)
    assert zones._nearest_country(-17.74, 179.9) == "FJ"  # 0.2 deg across the date line


def test_malformed_rows_are_skipped(tmp_path, monkeypatch):
    pkg = tmp_path / "reverse_geocoder"
    pkg.mkdir()
    (pkg / "rg_cities1000.csv").write_text(
        "lat,lon,name,admin1,admin2,cc\n"
        "oops,18.0,Bad,,,XX\n"
        "59.33,18.07,NoCC,,,\n"
        "59.33258,18.06490,Stockholm,Stockholm,,SE\n",
        encoding="utf-8",
    )
    spec = importlib.machinery.ModuleSpec("reverse_geocoder", loader=None, is_package=True)
    spec.submodule_search_locations = [str(pkg)]
    _isolate(monkeypatch, spec=spec)
    assert zones._nearest_country(59.33, 18.07) == "SE"


def test_longitude_is_scaled_by_latitude(tmp_path, monkeypatch):
    # At 70 N one degree of longitude is about 0.34 degrees of latitude, so the city
    # 1 deg east is nearer than the one 0.5 deg north. Unscaled degrees would pick NO.
    pkg = tmp_path / "reverse_geocoder"
    pkg.mkdir()
    (pkg / "rg_cities1000.csv").write_text(
        "lat,lon,name,admin1,admin2,cc\n70.5,20.0,North,,,NO\n70.0,21.0,East,,,FI\n",
        encoding="utf-8",
    )
    spec = importlib.machinery.ModuleSpec("reverse_geocoder", loader=None, is_package=True)
    spec.submodule_search_locations = [str(pkg)]
    _isolate(monkeypatch, spec=spec)
    assert zones._nearest_country(70.0, 20.0) == "FI"


def _csv_spec(tmp_path, content: bytes):
    pkg = tmp_path / "reverse_geocoder"
    pkg.mkdir()
    (pkg / "rg_cities1000.csv").write_bytes(content)
    spec = importlib.machinery.ModuleSpec("reverse_geocoder", loader=None, is_package=True)
    spec.submodule_search_locations = [str(pkg)]
    return spec


@pytest.mark.parametrize(
    "content",
    [
        b"lat,lon,name,admin1,admin2,cc\n59.3,18.0,Stockholm,,,S\xe9\n",  # not UTF-8
        b'lat,lon,name,admin1,admin2,cc\n59.3,18.0,"' + b"x" * 200_000 + b'",,,SE\n',
    ],
    ids=["invalid-utf8", "csv-field-too-large"],
)
def test_a_corrupt_data_file_gives_an_empty_country_and_is_not_reread(
    tmp_path, monkeypatch, content
):
    _isolate(monkeypatch, spec=_csv_spec(tmp_path, content))
    reads = []
    real = zones._reverse_geocoder_data_path
    monkeypatch.setattr(zones, "_reverse_geocoder_data_path", lambda: reads.append(1) or real())
    assert zones.lookup(59.33, 18.07)["cc"] == ""  # must not raise
    assert zones.lookup(10.0, 10.0)["cc"] == ""  # a new grid cell
    assert len(reads) == 1  # the failure is cached, not retried on every poll


def test_threads_racing_to_the_first_lookup_parse_the_data_once(tmp_path, monkeypatch):
    spec = _csv_spec(
        tmp_path, b"lat,lon,name,admin1,admin2,cc\n59.33258,18.06490,Stockholm,Stockholm,,SE\n"
    )
    _isolate(monkeypatch, spec=spec)
    calls = []
    real = zones._reverse_geocoder_data_path

    def slow_path():
        calls.append(1)
        time.sleep(0.1)  # widen the window in which a second thread would also start parsing
        return real()

    monkeypatch.setattr(zones, "_reverse_geocoder_data_path", slow_path)
    barrier = threading.Barrier(6)
    results = []

    def go():
        barrier.wait()
        results.append(zones._nearest_country(59.33, 18.07))

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert results == ["SE"] * 6
    assert len(calls) == 1


def test_preload_parses_the_data_before_the_first_lookup(tmp_path, monkeypatch):
    spec = _csv_spec(
        tmp_path, b"lat,lon,name,admin1,admin2,cc\n59.33258,18.06490,Stockholm,Stockholm,,SE\n"
    )
    _isolate(monkeypatch, spec=spec)
    assert zones._country_rows is None
    zones.preload()
    assert zones._country_rows is not None and len(zones._country_rows) == 1


def test_cli_preloads_the_zones_in_the_background(monkeypatch):
    from rigtop import cli

    seen = []
    monkeypatch.setattr(zones, "preload", lambda: seen.append(threading.current_thread().name))
    t = cli._preload_zones()
    t.join(2)
    assert seen == ["zones-preload"]  # off the calling thread
