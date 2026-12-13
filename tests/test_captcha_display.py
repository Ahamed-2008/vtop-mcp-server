import base64
import subprocess
from unittest.mock import Mock

import pytest

from vtop_mcp import cli
from vtop_mcp.vtop.client import LoginChallenge


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("VTOP_CAPTCHA", raising=False)
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")
    run = Mock()
    monkeypatch.setattr(cli.subprocess, "run", run)
    return run


def test_terminal_viewer(terminal):
    cli._display_captcha("image.png")
    terminal.assert_called_once_with(
        ["/bin/chafa", "--format=symbols", "--symbols=block", "image.png"],
        stdin=subprocess.DEVNULL, check=True, timeout=5,
    )


def test_redirected_output(terminal, monkeypatch):
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: False)
    cli._display_captcha("image.png")
    terminal.assert_not_called()


def test_desktop_viewer(terminal, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    launch = Mock()
    monkeypatch.setattr(cli, "subprocess_run", launch)
    cli._display_captcha("image.png")
    launch.assert_called_once_with(["/bin/xdg-open", "image.png"])
    terminal.assert_not_called()


@pytest.mark.parametrize("auto_open", [False, True])
def test_prompt_survives_viewer_failure_and_cleans_up(terminal, monkeypatch, tmp_path, auto_open):
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(cli, "_args_auto_open", auto_open)
    monkeypatch.setattr("builtins.input", lambda _: "example")
    terminal.side_effect = subprocess.CalledProcessError(1, "chafa")
    challenge = LoginChallenge("token", "builtin", base64.b64encode(b"image" * 100).decode())
    assert cli._prompt_captcha(challenge, None) == "example"
    assert terminal.called == auto_open
    assert not list(tmp_path.iterdir())
