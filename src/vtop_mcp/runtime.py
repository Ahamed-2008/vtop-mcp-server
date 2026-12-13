"""Lifecycle and private SQLite snapshots for the active requests-based server.

One manager belongs to one operator/session file. Its reentrant lock covers an
entire tool operation, including menu/process sequences and authentication.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import handoff
from .config import Settings
from .errors import AuthenticationRequiredError, InvalidConfigurationError, SessionExpiredError
from .vtop.session import Session

LOGIN_HELP = "VTOP authentication required. Run `vtop-mcp login` (Docker: `docker exec -it vtop-mcp vtop-mcp login`), then retry; no server restart is needed."


class SessionManager:
    def __init__(self, path: Path, *, settings: Settings | None = None, recovery=None):
        self.path = Path(path)
        self.settings = settings or Settings.from_env()
        self.lock = threading.RLock()
        self._condition = threading.Condition(self.lock)
        self._waiting = False
        self._session = None
        self._stored = None
        self._signature = None
        self._rejected = False
        self._active_operation = False
        self._last_recovery = float('-inf')
        self._recovery = recovery or self._automatic_login

    def _stamp(self):
        stat = self.path.stat()
        return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)

    def _clear(self):
        if self._session is not None:
            self._session.session.close()
        self._session = None
        self._stored = None
        self._signature = None
        self._rejected = False

    def _load(self):
        """Fail closed on deletion/corruption; never retain another user's identity."""
        try:
            signature = self._stamp()
            if signature == self._signature:
                return
            for _ in range(2):
                signature = self._stamp()
                stored = Session.load(self.path)
                if stored is not None and signature == self._stamp():
                    self._clear()
                    self._stored = stored
                    self._signature = signature
                    return
            raise InvalidConfigurationError("Session file changed while reading; retry after login finishes.")
        except FileNotFoundError:
            self._clear()
            raise AuthenticationRequiredError(LOGIN_HELP) from None
        except (InvalidConfigurationError, TypeError, ValueError, KeyError, OSError):
            self._clear()
            raise InvalidConfigurationError("Saved VTOP session is unreadable or invalid. Re-run `vtop-mcp login`.") from None

    def identity(self):
        with self.lock:
            if not self._active_operation:
                self._load()
            return self._identity()

    def _identity(self):
        return hashlib.sha256(
            f"{self.settings.base_url}\0{self._stored.authorized_id}".encode()
        ).hexdigest()

    def current(self):
        with self.lock:
            # Pin a multi-step tool to its original account until it completes.
            if not self._active_operation:
                self._load()
            self._stored.enforce_hard_max_age()
            if self._rejected:
                raise SessionExpiredError(LOGIN_HELP)
            if self._session is None:
                import vtop_tools
                self._session = vtop_tools.VtopSession.from_login_session(
                    self._stored, self.settings.base_url
                )
                self._session.timeout = (self.settings.timeout_connect, self.settings.timeout_read)
                self._session.min_interval = 1 / max(self.settings.request_rate, 0.01)
            return self._session

    def _automatic_login(self):
        if not self.settings.enable_login or os.environ.get('VTOP_RUNTIME_AUTOLOGIN', '').lower() != 'true':
            return False
        if not os.environ.get('VTOP_USERNAME') or not os.environ.get('VTOP_PASSWORD'):
            return False
        env = dict(os.environ, VTOP_SESSION_PATH=str(self.path), VTOP_BASE_URL=self.settings.base_url)
        try:
            result = subprocess.run(
                [sys.executable, '-m', 'vtop_mcp.auto_login', '--single-attempt'],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=90, check=False,
            )
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _recover(self, failed_signature):
        # An external login may have completed during the rejected request.
        try:
            self._load()
            if self._signature != failed_signature:
                self.current()
                return True
        except AuthenticationRequiredError:
            if failed_signature is not None:
                return False
        except SessionExpiredError:
            pass
        if self.settings.enable_login and handoff.watching(self.path):
            return self._wait_for_operator(failed_signature)
        # Failed attempts are shared by concurrent callers; no login storm.
        if time.monotonic() - self._last_recovery < 60:
            return False
        self._last_recovery = time.monotonic()
        if not self._recovery():
            return False
        self._load()
        if self._signature == failed_signature:
            return False
        self.current()
        return True

    def _wait_for_operator(self, failed_signature):
        # Condition.wait releases every level of the RLock, including _run's
        # outer lock. Snapshot reads remain available during a human prompt.
        seconds = 90
        deadline = time.monotonic() + seconds
        self._waiting = True
        try:
            with handoff.prompt_request(self.path, self.settings.base_url, seconds) as marker:
                while time.monotonic() < deadline:
                    # Check completion first so a just-saved session is reloaded
                    # even if the watcher removed its marker immediately.
                    pending = marker.exists() and handoff.watching(self.path)
                    try:
                        self._load()
                        if self._signature != failed_signature:
                            self.current()
                            return True
                    except AuthenticationRequiredError:
                        if failed_signature is not None:
                            return False
                    if not pending:
                        return False
                    self._condition.wait(timeout=0.2)
                return False
        finally:
            self._waiting = False
            self._condition.notify_all()

    def _invoke(self, body):
        owner = self._identity()
        self._active_operation = True
        try:
            result = body()
            self.result_identity = owner
            return result
        finally:
            self._active_operation = False

    def execute(self, body, *, read_only=True):
        with self.lock:
            if self._waiting:
                waiting_owner = self._identity() if self._stored else None
                self._condition.wait_for(lambda: not self._waiting)
                self.current()
                if waiting_owner and waiting_owner != self._identity():
                    raise AuthenticationRequiredError(LOGIN_HELP)
            try:
                self.current()
                return self._invoke(body)
            except (AuthenticationRequiredError, SessionExpiredError):
                owner = self._identity() if self._stored else None
                failed_signature = self._signature
                self._rejected = True
                # A write may already have reached VTOP. Never replay it.
                if read_only and self._recover(failed_signature):
                    if owner and owner != self._identity():
                        raise AuthenticationRequiredError(LOGIN_HELP)
                    try:
                        return self._invoke(body)
                    except SessionExpiredError:
                        self._rejected = True
                raise AuthenticationRequiredError(LOGIN_HELP) from None

    def close(self):
        with self.lock:
            self._clear()


class AcademicCache:
    """Private local data, keyed by portal + student + tool + arguments."""
    def __init__(self, path: Path, ttl=120.0):
        self.path = Path(path)
        self.ttl = ttl

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Create privately before SQLite opens it; do not rely on the umask.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        conn = sqlite3.connect(self.path)
        try:
            conn.execute('CREATE TABLE IF NOT EXISTS snapshots (owner TEXT, key TEXT, data TEXT, synced REAL, PRIMARY KEY(owner, key))')
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    @staticmethod
    def key(tool, arguments):
        return json.dumps([tool, arguments], sort_keys=True, separators=(',', ':'))

    def put(self, owner, tool, arguments, data):
        payload = json.dumps(data)
        with closing(self._connect()) as conn, conn:
            conn.execute('INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?)',
                         (owner, self.key(tool, arguments), payload, time.time()))

    def get(self, owner, tool, arguments, *, session_available=None, refresh_failed=False):
        with closing(self._connect()) as conn, conn:
            row = conn.execute('SELECT data, synced FROM snapshots WHERE owner=? AND key=?',
                               (owner, self.key(tool, arguments))).fetchone()
        if row is None:
            raise ValueError('No cached data for this account, tool and arguments. Fetch live data first.')
        return {
            'data': json.loads(row[0]),
            'last_synced_at': datetime.fromtimestamp(row[1], timezone.utc).isoformat(),
            'stale': refresh_failed or time.time() - row[1] > self.ttl or session_available is False,
            'session_available': session_available,
            'source': 'cache',
        }
