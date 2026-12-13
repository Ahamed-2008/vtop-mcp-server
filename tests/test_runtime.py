"""Socket-free regression coverage for the deployed MCP session lifecycle."""
import concurrent.futures
import time
from unittest.mock import Mock

import pytest
import requests

import mcp_server
import vtop_tools
from vtop_mcp.config import Settings
from vtop_mcp.errors import AuthenticationRequiredError, InvalidConfigurationError, SessionExpiredError
from vtop_mcp.runtime import AcademicCache, SessionManager
from vtop_mcp.vtop.session import Session


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    path = tmp_path / 'session.json'
    Session('token-a', 'student-a').save(path)
    manager = SessionManager(path, settings=Settings(session_path=path, request_rate=1000), recovery=lambda: False)
    monkeypatch.setattr(mcp_server, '_MANAGER', manager)
    monkeypatch.setenv('VTOP_SESSION_PATH', str(path))
    yield manager
    manager.close()


def renew(manager, token='token-b', student='student-a', **kw):
    Session(token, student, **kw).save(manager.path)


def test_external_renewal_without_restart(runtime):
    old = runtime.current()
    old.session.close = Mock()
    renew(runtime)
    new = runtime.current()
    assert new is not old and new.csrf_token == 'token-b'
    old.session.close.assert_called_once()
    assert runtime.current() is new


@pytest.mark.parametrize('content', ['{partial', '[]', '{"version":1,"csrf_token":1,"authorized_id":"x","established_at":1}'])
def test_bad_replacement_fails_closed_and_recovers(runtime, content):
    runtime.current()
    runtime.path.write_text(content)
    with pytest.raises(InvalidConfigurationError):
        runtime.current()
    assert runtime._session is None
    renew(runtime)
    assert runtime.current().csrf_token == 'token-b'


def test_deletion_cannot_serve_previous_user_cache(runtime):
    runtime.current()
    runtime.path.unlink()
    with pytest.raises(AuthenticationRequiredError):
        runtime.identity()
    assert runtime._stored is None


def test_recovery_replays_read_once(runtime):
    calls = []
    def body():
        calls.append(runtime.current().csrf_token)
        if len(calls) == 1:
            raise SessionExpiredError()
        return 'ok'
    def recover():
        renew(runtime)
        return True
    runtime._recovery = Mock(side_effect=recover)
    assert runtime.execute(body) == 'ok'
    assert calls == ['token-a', 'token-b']
    runtime._recovery.assert_called_once()


def test_external_login_during_rejected_read(runtime):
    calls = []
    def body():
        calls.append(runtime.current().csrf_token)
        if len(calls) == 1:
            renew(runtime)
            raise SessionExpiredError()
        return 'ok'
    runtime._recovery = Mock(return_value=False)
    assert runtime.execute(body) == 'ok'
    runtime._recovery.assert_not_called()


def test_write_is_never_replayed(runtime):
    body = Mock(side_effect=SessionExpiredError())
    runtime._recovery = Mock(return_value=True)
    with pytest.raises(AuthenticationRequiredError):
        runtime.execute(body, read_only=False)
    body.assert_called_once()
    runtime._recovery.assert_not_called()


def test_concurrent_rejected_calls_share_recovery_cooldown(runtime):
    runtime._recovery = Mock(return_value=False)
    def call(_):
        with pytest.raises(AuthenticationRequiredError):
            runtime.execute(lambda: (_ for _ in ()).throw(SessionExpiredError()))
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        list(pool.map(call, range(16)))
    runtime._recovery.assert_called_once()


def test_full_operations_are_serialized(runtime):
    events = []
    def call(i):
        def body():
            events.append(('menu', i))
            time.sleep(0.002)
            events.append(('process', i))
        runtime.execute(body)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        list(pool.map(call, range(16)))
    assert all(events[i][1] == events[i+1][1] for i in range(0, len(events), 2))


def test_failed_second_login_stops_after_one_retry(runtime):
    def recover():
        renew(runtime)
        return True
    runtime._recovery = Mock(side_effect=recover)
    body = Mock(side_effect=SessionExpiredError())
    with pytest.raises(AuthenticationRequiredError):
        runtime.execute(body)
    assert body.call_count == 2
    runtime._recovery.assert_called_once()


def test_expired_local_session_can_read_cache(runtime):
    mcp_server._run(lambda: {'cgpa': 8.9}, cache_tool='get_cgpa_credits')
    renew(runtime, established_at=time.time()-7*3600)
    result = mcp_server.get_cached_academic_data('get_cgpa_credits')
    assert result['data'] == {'cgpa': 8.9}
    assert result['stale'] and result['session_available'] is False


def test_cache_persists_and_isolates_accounts_and_arguments(runtime):
    mcp_server._run(lambda: [1], cache_tool='get_attendance', arguments={'semester_sub_id':'s1'})
    cache = AcademicCache(runtime.path.parent / 'academic-cache.sqlite3')
    assert cache.get(runtime.identity(), 'get_attendance', {'semester_sub_id':'s1'})['data'] == [1]
    assert cache.path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match='No cached'):
        cache.get(runtime.identity(), 'get_attendance', {'semester_sub_id':'s2'})
    renew(runtime, student='student-b')
    with pytest.raises(ValueError, match='No cached'):
        mcp_server.get_cached_academic_data('get_attendance', {'semester_sub_id':'s1'})


def test_external_identity_switch_during_read_does_not_misattribute_cache(runtime):
    owner = runtime.identity()
    def body():
        renew(runtime, student='student-b')
        return {'student_a_data': 1}
    mcp_server._run(body, cache_tool='get_cgpa_credits')
    cache = mcp_server._cache(runtime)
    assert cache.get(owner, 'get_cgpa_credits', {})['data'] == {'student_a_data':1}
    with pytest.raises(ValueError, match='No cached'):
        cache.get(runtime.identity(), 'get_cgpa_credits', {})


def test_snapshot_refresh_failure_falls_back_with_metadata(runtime, monkeypatch):
    mcp_server._run(lambda: [1], cache_tool='get_attendance', arguments={'semester_sub_id':None})
    def unavailable(semester_sub_id=None):
        raise ValueError('unavailable')
    monkeypatch.setitem(mcp_server._CACHE_TOOLS, 'get_attendance', unavailable)
    result = mcp_server.get_cached_academic_data('get_attendance', refresh=True)
    assert result['stale'] and result['session_available'] is None


def test_live_tool_and_snapshot_roundtrip(runtime, monkeypatch):
    monkeypatch.setattr(vtop_tools.DashboardTools, 'get_cgpa_credits', lambda self: '<html>fixture</html>')
    monkeypatch.setattr(mcp_server.parsers, 'parse_cgpa_credits', lambda html: {'cgpa':8.9})
    assert mcp_server.get_cgpa_credits() == {'cgpa':8.9}
    result = mcp_server.get_cached_academic_data('get_cgpa_credits', refresh=True)
    assert result['data'] == {'cgpa':8.9} and result['session_available'] is True
    assert not result['stale']


@pytest.mark.parametrize('name', ['submit_leave', 'get_employee_profile', '__import__'])
def test_cache_rejects_nonacademic_and_write_tools(runtime, name):
    with pytest.raises(ValueError, match='Unsupported'):
        mcp_server.get_cached_academic_data(name, refresh=True)


@pytest.mark.parametrize('status,location,html', [
    (302, '/vtop/login', ''), (302, '/vtop/open/page', ''),
    (200, '', '<form><input type="password"></form>'), (401, '', '')])
def test_auth_response_detection(status, location, html):
    response = requests.Response()
    response.status_code = status
    response.url = 'https://vtop.invalid/data'
    response.headers['Location'] = location
    response._content = html.encode()
    session = Mock()
    session.post.return_value = response
    vtop = vtop_tools.VtopSession(session, 'https://vtop.invalid', 'id', 'csrf', min_interval=0)
    with pytest.raises(SessionExpiredError):
        vtop.post('/data', {})
    assert session.post.call_args.kwargs['allow_redirects'] is False
    assert session.post.call_args.kwargs['timeout'] == (10,30)


def test_transport_errors_never_leak_request_secrets(runtime):
    with pytest.raises(ValueError) as error:
        mcp_server._run(lambda: (_ for _ in ()).throw(requests.ConnectionError('secret-token')))
    assert 'secret-token' not in str(error.value)


def test_runtime_autologin_is_opt_in(runtime, monkeypatch):
    monkeypatch.delenv('VTOP_RUNTIME_AUTOLOGIN', raising=False)
    monkeypatch.setattr('subprocess.run', Mock(side_effect=AssertionError('should not run')))
    assert not runtime._automatic_login()


def test_runtime_autologin_is_single_attempt_and_silenced(runtime, monkeypatch):
    monkeypatch.setenv('VTOP_RUNTIME_AUTOLOGIN','true')
    monkeypatch.setenv('VTOP_USERNAME','student')
    monkeypatch.setenv('VTOP_PASSWORD','password')
    run = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr('subprocess.run', run)
    assert not runtime._automatic_login()
    args, kw = run.call_args
    assert '--single-attempt' in args[0]
    assert 'password' not in args[0]
    assert kw['timeout'] == 90 and kw['stdout'] == -3 and kw['stderr'] == -3


async def test_active_mcp_schema_registers_snapshot_and_preserves_write_confirmation():
    tools = {tool.name: tool for tool in await mcp_server.mcp.list_tools()}
    assert 'get_cached_academic_data' in tools
    assert 'tool_name' in tools['get_cached_academic_data'].input_schema['required']
    assert tools['submit_leave'].input_schema['properties']['confirm']['default'] is False


async def test_single_attempt_login_stops_on_rejection(runtime, monkeypatch):
    from unittest.mock import AsyncMock
    from vtop_mcp import auto_login
    from vtop_mcp.errors import LoginFailedError
    client = Mock(initialize=AsyncMock(return_value=Mock(requires_browser=False)), close=AsyncMock())
    auth = Mock(login=AsyncMock(side_effect=LoginFailedError('rejected')))
    monkeypatch.setattr(auto_login, 'VTOPClient', Mock(return_value=client))
    monkeypatch.setattr(auto_login, 'AuthManager', Mock(return_value=auth))
    result = await auto_login.run(runtime.settings, 'user', 'pass', 'ABCDE', single_attempt=True)
    assert result == 1
    auth.login.assert_awaited_once()
    client.initialize.assert_awaited_once()
    client.close.assert_awaited_once()


async def test_single_attempt_browser_challenge_stops_without_submission(runtime, monkeypatch):
    from unittest.mock import AsyncMock
    from vtop_mcp import auto_login
    client = Mock(initialize=AsyncMock(return_value=Mock(requires_browser=True)), close=AsyncMock())
    auth = Mock(login=AsyncMock())
    monkeypatch.setattr(auto_login, 'VTOPClient', Mock(return_value=client))
    monkeypatch.setattr(auto_login, 'AuthManager', Mock(return_value=auth))
    assert await auto_login.run(runtime.settings, 'user', 'pass', '', single_attempt=True) == 1
    auth.login.assert_not_awaited()
    client.initialize.assert_awaited_once()


def test_cookie_without_domain_loads(runtime):
    renew(runtime, cookies=[{'name':'session', 'value':'private'}])
    assert runtime.current().session.cookies.get('session') == 'private'


def test_cache_failure_keeps_successful_live_result(runtime, monkeypatch):
    import sqlite3
    cache = Mock(put=Mock(side_effect=sqlite3.OperationalError('disk full')))
    monkeypatch.setattr(mcp_server, '_cache', lambda manager: cache)
    assert mcp_server._run(lambda: {'ok': True}, cache_tool='get_cgpa_credits') == {'ok':True}


def test_local_max_age_checked_on_every_operation(runtime):
    runtime.current()
    runtime._stored.established_at = time.time() - 7*3600
    with pytest.raises(SessionExpiredError):
        runtime.current()


def test_account_is_pinned_for_complete_menu_process_operation(runtime):
    owner = runtime.identity()
    def body():
        renew(runtime, student='student-b')
        # The file changed between execute() and the first _vtop() call.
        assert mcp_server._vtop().authorized_id == 'student-a'
        assert runtime.identity() == owner
        return {'student_a_data':1}
    mcp_server._run(body, cache_tool='get_cgpa_credits')
    assert runtime.current().authorized_id == 'student-b'
    assert runtime.result_identity == owner
    with pytest.raises(ValueError, match='No cached'):
        mcp_server.get_cached_academic_data('get_cgpa_credits')
