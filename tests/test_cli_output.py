"""rigtop's console output must survive a non-UTF-8 stdout (Windows pipes default to cp1252)."""

from __future__ import annotations

import io
import os
import subprocess
import sys

from rigtop.cli import force_utf8_output


def _cp1252_stream() -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


def test_helper_makes_a_cp1252_stream_accept_the_banner_characters(monkeypatch):
    stream = _cp1252_stream()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", _cp1252_stream())
    force_utf8_output()
    stream.write("Ready \u2713 \u2014 \u2192")
    stream.flush()
    assert stream.buffer.getvalue().decode("utf-8") == "Ready \u2713 \u2014 \u2192"


def test_without_the_helper_that_stream_would_have_failed():
    # Guards the guard: proves the cp1252 stream really rejects the character.
    stream = _cp1252_stream()
    try:
        stream.write("\u2713")
        stream.flush()
    except UnicodeEncodeError:
        return
    raise AssertionError("cp1252 stream unexpectedly accepted the check mark")


def test_streams_without_reconfigure_are_left_alone(monkeypatch):
    class Bare:
        def write(self, _):
            return 0

    monkeypatch.setattr(sys, "stdout", Bare())
    monkeypatch.setattr(sys, "stderr", Bare())
    force_utf8_output()  # must not raise


def test_real_process_with_cp1252_stdout_prints_the_banner_without_crashing():
    code = (
        "import sys; from rigtop.cli import force_utf8_output; force_utf8_output();"
        " print('Ready \u2713')"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
        check=False,
    )
    assert r.returncode == 0, r.stderr.decode(errors="replace")
    assert r.stdout.decode("utf-8").strip() == "Ready \u2713"
