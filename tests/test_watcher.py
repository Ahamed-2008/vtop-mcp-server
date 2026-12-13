"""Exercise the actual file handoff and terminal reader without portal traffic."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import base64
import os
import sys
import time
from unittest.mock import AsyncMock, Mock

import pytest

import mcp_server
from vtop_mcp import cli, handoff
from vtop_mcp.config import Settings
from vtop_mcp.errors import AuthenticationRequiredError, SessionExpiredError
from vtop_mcp.runtime import SessionManager
from vtop_mcp.vtop.session import Session

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX terminal helper")


@pytest.fixture
def setup_watch(tmp_path, monkeypatch):
    path = tmp_path / "session.json"
    Session("old", "A", username="student").save(path)
    settings = Settings(session_path=path, base_url="https://mock.invalid")
    manager = SessionManager(path, settings=settings)
    monkeypatch.setenv("VTOP_SESSION_PATH", str(path))
    monkeypatch.setenv("VTOP_CACHE_PATH", str(tmp_path / "cache.sqlite3"))
    monkeypatch.setattr(mcp_server, "_MANAGER", manager)
    monkeypatch.setattr(cli, "_args_auto_open", False)
    challenge = Mock(requires_browser=False, captcha_mime="image/png",
                     captcha_image=base64.b64encode(b"fixture" * 10).decode())
    client = Mock(initialize=AsyncMock(return_value=challenge),
                  submit_login=AsyncMock(return_value=Session("new", "A")),
                  close=AsyncMock())
    monkeypatch.setattr(cli, "VTOPClient", Mock(return_value=client))
    with handoff.watcher_lock(path):
        yield manager, client
    manager.close()


@pytest.fixture
def pool():
    with ThreadPoolExecutor(3) as workers:
        yield workers


def wait_for_marker(marker):
    deadline = time.monotonic() + 3
    while not marker.exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return marker.read_text()


def test_pending_read_and_cache(setup_watch, pool, monkeypatch):
    manager, client = setup_watch
    marker = handoff.request_path(manager.path)
    mcp_server._run(lambda: [42], cache_tool="get_marks", arguments={"semester_sub_id": None})
    attempts = []

    def read():
        attempts.append(manager.current().csrf_token)
        if attempts[-1] == "old":
            raise SessionExpiredError()
        return [55]

    task = pool.submit(mcp_server._run, read)
    ticket = wait_for_marker(marker)
    second = pool.submit(manager.execute, lambda: manager.current().csrf_token)
    try:
        snapshot = pool.submit(mcp_server.get_cached_academic_data, "get_marks").result(timeout=2)
        assert snapshot["stale"] and snapshot["data"] == [42]
        assert snapshot["session_available"] is False
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd) as terminal, os.fdopen(write_fd, "w") as keyboard:
            monkeypatch.setattr(sys, "stdin", terminal)
            keyboard.write("ABC123\n")
            keyboard.flush()
            asyncio.run(cli._answer_request(manager.settings, "student", "fixture", marker, ticket))
    finally:
        marker.unlink(missing_ok=True)
    assert task.result(timeout=3) == [55]
    assert second.result(timeout=3) == "new"
    assert attempts == ["old", "new"]
    client.submit_login.assert_awaited_once_with(client.initialize.return_value, "student", "fixture", "ABC123")
    client.close.assert_awaited_once()


@pytest.mark.parametrize("case", ["browser", "cancel", "expired", "logout", "different"])
def test_stop_without_replay(setup_watch, pool, monkeypatch, case):
    manager, client = setup_watch
    marker = handoff.request_path(manager.path)
    body = Mock(side_effect=SessionExpiredError())
    task = pool.submit(manager.execute, body)
    ticket = wait_for_marker(marker)
    try:
        if case == "browser":
            client.initialize.return_value.requires_browser = True
        if case == "expired":
            ticket = ticket.split()[0] + " " + str(time.time() - 1)
            marker.write_text(ticket)
        if case == "logout":
            manager.path.unlink()
        if case == "different":
            Session("new", "B").save(manager.path)
        r, w = os.pipe()
        with os.fdopen(r) as terminal, os.fdopen(w, "w") as keyboard:
            monkeypatch.setattr(sys, "stdin", terminal)
            keyboard.write("\n")
            keyboard.flush()
            asyncio.run(cli._answer_request(manager.settings, "student", "fixture", marker, ticket))
    finally:
        marker.unlink(missing_ok=True)
    with pytest.raises(AuthenticationRequiredError):
        task.result(timeout=3)
    client.submit_login.assert_not_awaited()
    body.assert_called_once()


def test_dead_watcher_does_not_block(tmp_path):
    path = tmp_path / "session.json"
    with handoff.watcher_lock(path):
        assert handoff.watching(path)
        with pytest.raises(BlockingIOError):
            with handoff.watcher_lock(path):
                pass
    assert not handoff.watching(path)
