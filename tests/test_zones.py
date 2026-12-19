from __future__ import annotations

import importlib.machinery
import sys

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
