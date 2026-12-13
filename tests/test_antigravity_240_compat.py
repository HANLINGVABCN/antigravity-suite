import asyncio
import base64
import socket
from types import SimpleNamespace

import aiohttp
from aiohttp import web

import process_supervisor
from auth_probe import auth_status
from process_supervisor import ProcessSupervisor
from server import create_app
from test_suite import FakeSupervisor, config, login, start


class SchemeSupervisor(FakeSupervisor):
    def __init__(self, port, scheme='http', csrf='test-csrf-token'):
        super().__init__(port)
        self.active_scheme = scheme
        self._csrf = csrf

    def csrf_token(self):
        return self._csrf


def test_detect_port_from_log_supports_http_and_https_and_skips_host_bridge(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    log = home / '.config/Antigravity/logs/main.log'
    log.parent.mkdir(parents=True)

    s_http = socket.socket()
    s_http.bind(('127.0.0.1', 0))
    s_http.listen(1)
    p_http = s_http.getsockname()[1]

    s_https = socket.socket()
    s_https.bind(('127.0.0.1', 0))
    s_https.listen(1)
    p_https = s_https.getsockname()[1]

    s_bridge = socket.socket()
    s_bridge.bind(('127.0.0.1', 0))
    s_bridge.listen(1)
    p_bridge = s_bridge.getsockname()[1]

    try:
        monkeypatch.setattr(process_supervisor, 'process_ports', lambda pid: {p_http, p_https, p_bridge})
        sup = ProcessSupervisor(runtime_home=home)
        sup.process = SimpleNamespace(pid=4242, poll=lambda: None)

        # v2.40.0 logs HTTP Hub URL alongside Host bridge server URL
        log.write_text(
            f'Local: https://127.0.0.1:{p_https}/\n'
            f'Host bridge server listening on http://127.0.0.1:{p_bridge}/\n'
            f'Local: http://127.0.0.1:{p_http}/\n'
            f'Host bridge server listening on http://127.0.0.1:{p_bridge}/\n',
            encoding='utf-8',
        )
        assert sup.detect_port_from_log() == p_http
        assert sup.active_scheme == 'http'

        # Legacy v2.38.x HTTPS Hub URL remains supported
        log.write_text(f'Local: https://127.0.0.1:{p_https}/\n', encoding='utf-8')
        assert sup.detect_port_from_log() == p_https
        assert sup.active_scheme == 'https'

        # Stopping clears both port and scheme
        sup.active_port = p_https
        monkeypatch.setattr(process_supervisor, 'stop_process', lambda proc: None)
        sup.stop_antigravity()
        assert sup.active_port is None
        assert sup.active_scheme is None
    finally:
        s_http.close()
        s_https.close()
        s_bridge.close()


def test_http_backend_works_with_default_https_config(tmp_path):
    async def scenario():
        csrf = 'admin-csrf-240'
        session_csrf = 'session-csrf-240'

        async def index(request):
            assert request.headers.get('Origin', '').startswith('http://127.0.0.1:') or 'Origin' not in request.headers
            return web.Response(
                text='<html><head><script>window.__APP_CONFIG__={"csrfToken":"","appVersion":"2.40.0"};</script></head><body>ok-240</body></html>',
                content_type='text/html',
            )

        async def mint(request):
            assert request.headers.get('x-codeium-csrf-token') == csrf
            return web.json_response({'bootstrapToken': 'boot-240'})

        async def auth(request):
            assert request.headers.get('Origin', '').startswith('http://127.0.0.1:')
            data = await request.json()
            assert data.get('bootstrapToken') == 'boot-240'
            return web.json_response({'sessionToken': session_csrf})

        async def has_token(request):
            assert request.headers.get('Origin', '').startswith('http://127.0.0.1:')
            assert request.headers.get('x-codeium-csrf-token') == csrf
            return web.json_response({'hasToken': True})

        async def get_auth(request):
            assert request.headers.get('Origin', '').startswith('http://127.0.0.1:')
            return web.json_response({'authResult': {'hasValidAuth': True}})

        async def sub_mcp(request):
            assert request.headers.get('Origin', '').startswith('http://127.0.0.1:')
            assert request.headers.get('x-codeium-csrf-token') == session_csrf
            return web.Response(body=b'stream-ok', content_type='application/connect+json')

        async def ws_echo(request):
            assert request.headers.get('Origin', '').startswith('http://127.0.0.1:')
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await ws.send_str('http-ws:' + msg.data)
                    break
            await ws.close()
            return ws

        backend = web.Application()
        backend.router.add_get('/', index)
        backend.router.add_post('/auth/mint', mint)
        backend.router.add_post('/auth', auth)
        backend.router.add_post('/exa.language_server_pb.LanguageServerService/HasAuthToken', has_token)
        backend.router.add_post('/exa.language_server_pb.LanguageServerService/GetAuthStatus', get_auth)
        backend.router.add_post('/exa.language_server_pb.LanguageServerService/SubscribeToMcpServerStates', sub_mcp)
        backend.router.add_get('/connect-websocket', ws_echo)
        br, bp = await start(backend)

        # Explicitly keep backend_scheme='https' to mirror upgraded installs from <= 0.10.5
        cfg = config(tmp_path)
        cfg['backend_scheme'] = 'https'
        sup = SchemeSupervisor(bp, scheme='http', csrf=csrf)
        app = create_app(cfg, supervisor=sup)
        app['state'].active = 'A'
        runner, port = await start(app)
        origin = 'http://127.0.0.1:' + str(port)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, origin)

                # 1. Gateway HTML + CSRF minting over HTTP despite backend_scheme='https'
                async with client.get(origin + '/', headers={'Accept': 'text/html', 'Origin': origin}) as resp:
                    html = await resp.text()
                    assert resp.status == 200
                    assert 'ok-240' in html
                    assert session_csrf in html

                # 2. WebSocket proxy over HTTP
                async with client.ws_connect(origin + '/connect-websocket', headers={'Origin': origin}) as ws:
                    await ws.send_str('hello')
                    assert await ws.receive_str() == 'http-ws:hello'

                # 3. Native stream subscription tunnel over HTTP
                async with client.ws_connect(origin + '/__suite/native-stream', headers={'Origin': origin}) as ws:
                    await ws.send_json({
                        'method': 'POST',
                        'subscription': 'SubscribeToMcpServerStates',
                        'body': base64.b64encode(b'{}').decode(),
                        'headers': {
                            'content-type': 'application/connect+json',
                            'connect-protocol-version': '1',
                            'x-codeium-csrf-token': session_csrf,
                        },
                    })
                    meta = await ws.receive_json()
                    assert meta.get('status') == 200
                    payload = await ws.receive_bytes()
                    assert payload == b'stream-ok'
                    end = await ws.receive_json()
                    assert end.get('end') is True

                # 4. auth_probe over HTTP despite backend_scheme='https'
                probe = await auth_status(app['state'], force=True)
                assert probe['authorized'] is True and probe['error_kind'] == 'ok'
        finally:
            await runner.cleanup()
            await br.cleanup()

    asyncio.run(scenario())
