"""`[aprsd] token_file`: resolved locally, read once, never echoed, and never fatal."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from loguru import logger

import rigtop.cli as cli
import rigtop.sinks.tui as tui_module
from rigtop.config import AprsdConfig, Config, load_config, read_token_file
from rigtop.sinks.tui import MessageBuffer

SECRET = "s3cret-TOKEN_value"


def _load(tmp_path, body: str) -> Config:
    path = tmp_path / "rigtop.toml"
    path.write_text(body, encoding="utf-8")
    return load_config(path)


class TestConfig:
    def test_a_relative_path_is_resolved_against_the_config_folder(self, tmp_path, monkeypatch):
        (tmp_path / "conf").mkdir()
        monkeypatch.chdir(tmp_path)
        cfg = _load(tmp_path / "conf", '[aprsd]\nenabled = true\ntoken_file = "token"\n')
        assert cfg.aprsd.token_file == str(tmp_path / "conf" / "token")

    def test_home_is_expanded_and_an_absolute_path_is_kept(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
        cfg = _load(tmp_path, '[aprsd]\nenabled = true\ntoken_file = "~/aprsd/token"\n')
        assert cfg.aprsd.token_file == str(tmp_path / "home" / "aprsd" / "token")

        absolute = tmp_path / "elsewhere" / "token"
        (tmp_path / "conf").mkdir()
        # A literal TOML string: Windows backslashes are not escapes there.
        cfg = _load(tmp_path / "conf", f"[aprsd]\nenabled = true\ntoken_file = '{absolute}'\n")
        assert cfg.aprsd.token_file == str(absolute)

    def test_token_and_token_file_together_are_refused(self):
        with pytest.raises(ValueError, match="not both"):
            AprsdConfig(enabled=True, token="t", token_file="f")

    def test_enabled_needs_one_of_them(self):
        with pytest.raises(ValueError, match="token or token_file required"):
            AprsdConfig(enabled=True)

    def test_a_validation_error_never_shows_the_token(self):
        with pytest.raises(ValueError) as e:
            AprsdConfig(enabled=True, url="ftp://x", token=SECRET)  # a model-level error
        assert SECRET not in str(e.value)

    def test_disabled_never_touches_the_file(self, monkeypatch):
        read = MagicMock(side_effect=AssertionError("the token file must not be read"))
        monkeypatch.setattr(cli, "read_token_file", read)
        cfg = Config(aprsd=AprsdConfig(enabled=False, token_file="nowhere"))
        assert cli._start_aprsd(cfg, [], MessageBuffer()) == (None, None, None)


class TestReadTokenFile:
    @pytest.mark.parametrize(
        "raw",
        [
            SECRET.encode(),
            SECRET.encode() + b"\n",
            b"\xef\xbb\xbf" + SECRET.encode() + b"\r\n",  # Notepad: BOM and CRLF
        ],
    )
    def test_reads_one_token(self, tmp_path, raw):
        path = tmp_path / "token"
        path.write_bytes(raw)
        assert read_token_file(str(path)) == SECRET

    @pytest.mark.parametrize(
        "raw",
        [
            b"",
            b"  \n",
            f"{SECRET}\n{SECRET}\n".encode(),  # would put a newline in the HTTP header
            f"{SECRET} trailing".encode(),
            f"{SECRET}\x00".encode(),
            f"{SECRET}\u00e5".encode(),
            b"\xff\xfe" + SECRET.encode("utf-16-le"),
            SECRET.encode() * 300,  # not a token file
        ],
    )
    def test_refuses_anything_else_without_echoing_it(self, tmp_path, raw):
        path = tmp_path / "distinct-name"
        path.write_bytes(raw)
        with pytest.raises(ValueError, match="does not hold a single token") as e:
            read_token_file(str(path))
        assert "s3cret" not in str(e.value)
        assert str(path.parent) in str(e.value)
        assert path.name not in str(e.value)

    def test_the_token_length_limit_is_512_characters(self, tmp_path):
        path = tmp_path / "token"
        path.write_bytes(b"a" * 512 + b"\n")
        assert read_token_file(str(path)) == "a" * 512
        path.write_bytes(b"a" * 513)
        with pytest.raises(ValueError, match="does not hold a single token"):
            read_token_file(str(path))

    def test_a_missing_file_and_a_folder_are_refused(self, tmp_path):
        for path in (tmp_path / "absent", tmp_path):
            with pytest.raises(ValueError, match="not found or not a file") as e:
                read_token_file(str(path))
            assert str(path.parent) in str(e.value)

    def test_an_os_error_is_reported_by_type_without_the_token(self, tmp_path, monkeypatch):
        path = tmp_path / "token"
        path.write_text(SECRET, encoding="ascii")
        # chmod cannot make a file unreadable on Windows, so fail the open itself.
        monkeypatch.setattr(Path, "open", MagicMock(side_effect=PermissionError("denied")))
        with pytest.raises(ValueError, match=r"unreadable \(PermissionError\)") as e:
            read_token_file(str(path))
        assert "s3cret" not in str(e.value)
        assert str(path.parent) in str(e.value)


class TestStartAprsd:
    def test_the_token_from_the_file_reaches_both_clients(self, tmp_path, monkeypatch):
        inbox_cls, position_cls = MagicMock(), MagicMock()
        monkeypatch.setattr(cli, "AprsdInbox", inbox_cls)
        monkeypatch.setattr(cli, "AprsdPosition", position_cls)
        path = tmp_path / "token"
        path.write_text(SECRET + "\n", encoding="ascii")
        cfg = Config(aprsd=AprsdConfig(enabled=True, token_file=str(path)))

        cli._start_aprsd(cfg, [], MessageBuffer())

        assert inbox_cls.call_args.args[1] == SECRET
        assert position_cls.call_args.args[1] == SECRET
        assert cfg.aprsd.token == ""  # the token is not copied into the config

    def test_the_rig_fix_poster_reads_the_token_file_itself(self, tmp_path, monkeypatch):
        poster_cls = MagicMock()
        monkeypatch.setattr(cli, "RigFixPoster", poster_cls)
        path = tmp_path / "token"
        path.write_text(SECRET + "\n", encoding="ascii")
        cfg = Config(aprsd=AprsdConfig(enabled=True, token_file=str(path), post_position=True))

        assert cli._start_rig_fix_poster(cfg) is poster_cls.return_value

        assert poster_cls.call_args.args[1] == SECRET
        assert cfg.aprsd.token == ""

    def test_a_token_pasted_as_the_path_is_never_shown(self, tmp_path, capsys):
        cfg = _load(tmp_path, f'[aprsd]\nenabled = true\ntoken_file = "{SECRET}"\n')
        buf, logged = MessageBuffer(), []
        handler = logger.add(logged.append, format="{message}")
        try:
            _inbox, send, _position = cli._start_aprsd(cfg, [], buf)
            result = send("N0CALL", "hi")
        finally:
            logger.remove(handler)

        out, err = capsys.readouterr()
        for shown in (buf.render().plain, result.text, out, "".join(logged)):
            assert "token_file" in shown  # the reason did get there
        for shown in (buf.render().plain, result.text, out, err, "".join(logged)):
            assert "s3cret" not in shown.replace("\n", "")  # Rich wraps console lines

    def test_an_unreadable_file_builds_no_client_and_does_not_fall_back(
        self, tmp_path, monkeypatch
    ):
        for name in ("AprsdInbox", "AprsdPosition", "RigFixPoster"):
            monkeypatch.setattr(
                cli, name, MagicMock(side_effect=AssertionError(f"{name} must not be built"))
            )
        cfg = Config(
            aprsd=AprsdConfig(enabled=True, token_file=str(tmp_path / "absent"), post_position=True)
        )
        sink, buf = MagicMock(), MessageBuffer()

        inbox, send, position = cli._start_aprsd(cfg, [sink], buf)

        assert inbox is None and position is None
        sink.disable_messaging.assert_called_once_with()  # aprsd still owns messaging
        result = send("N0CALL", "hi")
        assert not result.ok and result.text.startswith("Not sent: ")
        assert "token_file" in buf.render().plain
        assert cli._start_rig_fix_poster(cfg) is None


def test_main_shows_the_reason_in_the_messages_panel_and_starts_the_app(tmp_path, monkeypatch):
    seen: dict = {}

    class FakeApp:
        def __init__(self, **kwargs) -> None:
            seen.update(kwargs)

        def run(self, **kwargs) -> None:
            seen["ran"] = True

    path = tmp_path / "rigtop.toml"
    path.write_text(
        '[rig]\nhas_cat = false\n[aprsd]\nenabled = true\ntoken_file = "absent"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "force_utf8_output", lambda: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda cfg: None)
    monkeypatch.setattr(cli, "_preload_zones", lambda: None)
    monkeypatch.setattr(tui_module, "RigtopApp", FakeApp)
    monkeypatch.setattr("sys.argv", ["rigtop", "-c", str(path)])

    cli.main()

    assert seen["ran"] is True
    assert "token_file" in seen["msg_buffer"].render().plain
    assert not seen["aprsd_send"]("N0CALL", "hi").ok
    assert seen["aprsd_position"] is None
