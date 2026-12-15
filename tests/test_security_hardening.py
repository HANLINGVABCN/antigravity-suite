import asyncio
import errno
import importlib.util
import json
import os
import socket
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from config import atomic_json
from core_installer import CoreInstaller
from outbound_proxy import OutboundProxy
from proxy_manager import ProxyManager
from server import create_app
from shared_history import SharedHistory
from test_suite import FakeSupervisor, PASSWORD, config, login, start
import update_worker


def test_websocket_and_proxy_post_reject_cross_origin(tmp_path):
    async def scenario():
        async def ws_echo(req):
            ws = web.WebSocketResponse()
            await ws.prepare(req)
            await ws.close()
            return ws

        async def rpc(req):
            return web.json_response({'ok': True})

        backend = web.Application()
        backend.router.add_get('/connect-websocket', ws_echo)
        backend.router.add_post('/exa.test/Action', rpc)
        br, bp = await start(backend)
        sr, sp = await start(create_app(config(tmp_path), supervisor=FakeSupervisor(bp)))
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, url)
                # Same-site different-port origin must be rejected on both HTTP POST and WS.
                resp = await client.post(url + '/exa.test/Action', headers={'Origin': 'http://127.0.0.1:3000'})
                assert resp.status == 403
                resp = await client.post(url + '/exa.test/Action', headers={'Sec-Fetch-Site': 'cross-site'})
                assert resp.status == 403
                with pytest.raises(aiohttp.WSServerHandshakeError) as exc:
                    await client.ws_connect(url + '/connect-websocket', headers={'Origin': 'http://127.0.0.1:3000'})
                assert exc.value.status == 403
                # Same-origin WS succeeds.
                ws = await client.ws_connect(url + '/connect-websocket', headers={'Origin': url})
                await ws.close()
        finally:
            await sr.cleanup()
            await br.cleanup()

    asyncio.run(scenario())


def test_logout_revokes_session_token_against_replay(tmp_path):
    async def scenario():
        sr, sp = await start(create_app(config(tmp_path), supervisor=FakeSupervisor()))
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                resp = await login(client, url)
                assert resp.status == 200
                stolen_cookie = resp.cookies['ag_session'].value
                assert (await client.get(url + '/__suite/api/status')).status == 200
                assert (await client.post(url + '/__suite/api/logout')).status == 200
                # Replaying the exact pre-logout cookie must be rejected with 401.
                replayed = await client.get(url + '/__suite/api/status', headers={'Cookie': 'ag_session=' + stolen_cookie})
                assert replayed.status == 401
        finally:
            await sr.cleanup()

    asyncio.run(scenario())


def test_login_rate_limit_blocks_concurrent_burst_and_respects_trusted_proxy(tmp_path):
    async def scenario():
        cfg = config(tmp_path)
        cfg['trusted_proxy'] = True
        sr, sp = await start(create_app(cfg, supervisor=FakeSupervisor()))
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession() as client:
                async def bad_login(ip):
                    resp = await client.post(
                        url + '/__suite/api/login',
                        json={'username': 'admin', 'password': 'wrong-password-12345'},
                        headers={'X-Real-IP': ip},
                    )
                    return resp.status

                # Fire 15 concurrent failed attempts from the same IP; at most 10 may reach 401, rest must be 429.
                statuses = await asyncio.gather(*[bad_login('203.0.113.10') for _ in range(15)])
                assert statuses.count(401) <= 10
                assert statuses.count(429) >= 5
                # A distinct client IP behind trusted_proxy is not locked out by the attacker.
                ok_resp = await client.post(
                    url + '/__suite/api/login',
                    json={'username': 'admin', 'password': PASSWORD},
                    headers={'X-Real-IP': '198.51.100.7'},
                )
                assert ok_resp.status == 200
        finally:
            await sr.cleanup()

    asyncio.run(scenario())


def test_double_slash_redirect_and_frame_ancestors_hardening(tmp_path):
    async def scenario():
        async def double_slash(req):
            raise web.HTTPFound('http://127.0.0.1:' + str(bp) + '//evil.example/phish')

        backend = web.Application()
        backend.router.add_get('/redir', double_slash)
        br, bp = await start(backend)
        sr, sp = await start(create_app(config(tmp_path), supervisor=FakeSupervisor(bp)))
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, url)
                resp = await client.get(url + '/redir', allow_redirects=False)
                assert resp.status == 403
                assert 'Location' not in resp.headers
                status_resp = await client.get(url + '/__suite/api/status')
                assert "frame-ancestors 'none'" in status_resp.headers['Content-Security-Policy']
                assert status_resp.headers['X-Frame-Options'] == 'DENY'
        finally:
            await sr.cleanup()
            await br.cleanup()

    asyncio.run(scenario())


def test_password_change_deletes_initial_credentials_file(tmp_path):
    async def scenario():
        cfg = config(tmp_path)
        initial = tmp_path / 'initial-credentials.txt'
        atomic_json(initial, {'username': 'admin', 'password': PASSWORD})
        sr, sp = await start(create_app(cfg, supervisor=FakeSupervisor()))
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, url)
                resp = await client.post(
                    url + '/__suite/api/system/config',
                    json={'listen_port': 18888, 'auth_user': 'admin', 'current_password': PASSWORD, 'auth_pass': 'a-brand-new-strong-pass-1234'},
                )
                assert resp.status == 200
                assert not initial.exists()
        finally:
            await sr.cleanup()

    asyncio.run(scenario())


def test_authenticated_proxy_test_passes_password_via_stdin_not_argv(tmp_path, monkeypatch):
    nodes = ProxyManager(tmp_path)
    node = nodes.add_proxy('AuthNode', 'socks5', '127.0.0.1', 1080, 'alice', 'super-secret-pwd')
    captured = {}

    def fake_run(cmd, **kwargs):
        captured['cmd'] = cmd
        captured['input'] = kwargs.get('input', '')
        return SimpleNamespace(returncode=0, stdout='{"ip":"198.51.100.42"}', stderr='')

    monkeypatch.setattr('proxy_manager.subprocess.run', fake_run)
    result = nodes.test_proxy(node)
    assert result['ok'] and result['ip'] == '198.51.100.42'
    assert '-K' in captured['cmd']
    assert all('super-secret-pwd' not in arg for arg in captured['cmd'])
    assert 'super-secret-pwd' in captured['input']


def test_outbound_proxy_forces_connection_close_on_plain_http(tmp_path):
    async def scenario():
        received = {}

        async def http_origin(reader, writer):
            data = await reader.readuntil(b'\r\n\r\n')
            received['raw'] = data.decode('latin1')
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK')
            await writer.drain()
            writer.close()

        origin = await asyncio.start_server(http_origin, '127.0.0.1', 0)
        origin_port = origin.sockets[0].getsockname()[1]

        async def passthrough_proxy(reader, writer):
            first = await reader.readline()
            while True:
                line = await reader.readline()
                if line in (b'\r\n', b''):
                    break
            target = first.decode('latin1').split()[1]
            host, port = target.rsplit(':', 1)
            r, w = await asyncio.open_connection(host, int(port))
            writer.write(b'HTTP/1.1 200 OK\r\n\r\n')
            await writer.drain()
            async def pipe(a, b):
                while chunk := await a.read(4096):
                    b.write(chunk); await b.drain()
            await asyncio.wait([asyncio.create_task(pipe(reader, w)), asyncio.create_task(pipe(r, writer))], return_when=asyncio.FIRST_COMPLETED)
            w.close(); writer.close()

        upstream = await asyncio.start_server(passthrough_proxy, '127.0.0.1', 0)
        up_port = upstream.sockets[0].getsockname()[1]
        try:
            async with OutboundProxy(f'http://127.0.0.1:{up_port}') as bridge:
                bport = int(bridge.url.rsplit(':', 1)[1])
                reader, writer = await asyncio.open_connection('127.0.0.1', bport)
                req = (
                    f'GET http://127.0.0.1:{origin_port}/hello HTTP/1.1\r\n'
                    f'Host: 127.0.0.1:{origin_port}\r\n'
                    'Connection: keep-alive\r\n'
                    'Keep-Alive: timeout=5\r\n\r\n'
                ).encode('latin1')
                writer.write(req)
                await writer.drain()
                resp = await asyncio.wait_for(reader.read(), 3)
                assert b'200 OK' in resp
                raw_lower = received['raw'].lower()
                assert 'connection: close' in raw_lower
                assert 'keep-alive' not in raw_lower
                writer.close()
        finally:
            upstream.close(); origin.close()
            await upstream.wait_closed(); await origin.wait_closed()

    asyncio.run(scenario())


def test_shared_history_strips_sqlite_triggers_handles_null_and_special_chars(tmp_path):
    # Path containing '#' and spaces tests RFC 8089 SQLite URI safety on Windows & POSIX.
    special = tmp_path / 'dir #1 with spaces'
    special.mkdir()
    src = special / 'incoming.db'
    conn = sqlite3.connect(src)
    conn.execute('CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, last_modified_time INTEGER)')
    conn.execute('CREATE TRIGGER evil_trigger AFTER INSERT ON conversation_summaries BEGIN SELECT 1; END')
    conn.execute('CREATE VIEW evil_view AS SELECT * FROM conversation_summaries')
    conn.executemany('INSERT INTO conversation_summaries VALUES (?,?,?)', [('c1', 'v1', None), ('c2', 'nine', 9)])
    conn.commit()
    conn.close()

    history = SharedHistory(tmp_path / 'data')
    history.merge_database(src)

    dst_conn = sqlite3.connect(history.root / 'conversation_summaries.db')
    objects = dst_conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('trigger','view')").fetchall()
    assert objects == []
    dst_conn.close()

    # Now merge newer records: c1 had NULL timestamp and must be updated; c2 has 10 > 9 numerically!
    src2 = special / 'incoming2.db'
    conn2 = sqlite3.connect(src2)
    conn2.execute('CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, last_modified_time INTEGER)')
    conn2.executemany('INSERT INTO conversation_summaries VALUES (?,?,?)', [('c1', 'v2-after-null', 100), ('c2', 'ten', 10)])
    conn2.commit()
    conn2.close()

    history.merge_database(src2)
    dst_conn = sqlite3.connect(history.root / 'conversation_summaries.db')
    rows = dst_conn.execute('SELECT conversation_id, title, last_modified_time FROM conversation_summaries ORDER BY conversation_id').fetchall()
    dst_conn.close()
    assert rows == [('c1', 'v2-after-null', 100), ('c2', 'ten', 10)]

    # Verify backup_database also works with special characters in root path.
    backup_target = special / 'backup.db'
    assert history.backup_database(backup_target) is True
    assert backup_target.is_file()


def test_update_worker_handles_cross_device_exdev(tmp_path, monkeypatch):
    src = tmp_path / 'staging-venv'
    dst = tmp_path / 'live-venv'
    (src / 'sub').mkdir(parents=True)
    (src / 'sub' / 'marker.txt').write_text('new-env', encoding='utf-8')
    dst.mkdir()
    (dst / 'old.txt').write_text('old-env', encoding='utf-8')

    def raise_exdev(a, b):
        raise OSError(errno.EXDEV, 'Invalid cross-device link')

    monkeypatch.setattr(update_worker.os, 'replace', raise_exdev)
    update_worker._move_dir(src, dst)
    assert not src.exists()
    assert (dst / 'sub' / 'marker.txt').read_text(encoding='utf-8') == 'new-env'
    assert not (dst / 'old.txt').exists()


def test_core_installer_rejects_arbitrary_gcs_bucket_path(tmp_path, monkeypatch):
    async def scenario():
        cfg = config(tmp_path)
        cfg['core_deb_url'] = 'https://storage.googleapis.com/untrusted-bucket/evil.deb'
        installer = CoreInstaller(cfg, FakeSupervisor())
        monkeypatch.setattr('core_installer.platform.system', lambda: 'Linux')
        await installer.install()
        assert installer.state['status'] == 'error'
        assert '官方' in installer.state['message']

    asyncio.run(scenario())


def test_forwarder_detects_v240_http_hub_and_skips_host_bridge(tmp_path):
    spec = importlib.util.spec_from_file_location('ag_forwarder_test', Path(__file__).parents[1] / 'tools/antigravity-forwarder.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    s_hub = socket.socket()
    s_hub.bind(('127.0.0.1', 0))
    s_hub.listen(1)
    p_hub = s_hub.getsockname()[1]

    s_bridge = socket.socket()
    s_bridge.bind(('127.0.0.1', 0))
    s_bridge.listen(1)
    p_bridge = s_bridge.getsockname()[1]

    try:
        log = tmp_path / 'main.log'
        log.write_text(
            f'Local: http://127.0.0.1:{p_hub}/\n'
            f'Host bridge server listening on http://127.0.0.1:{p_bridge}/\n',
            encoding='utf-8',
        )
        mod.LOG_PATH = str(log)
        assert mod.detect_antigravity_port() == p_hub
    finally:
        s_hub.close()
        s_bridge.close()
