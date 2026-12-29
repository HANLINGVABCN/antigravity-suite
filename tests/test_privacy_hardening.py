import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from logout_protection import blocks_ws_logout
from privacy import (
    DEFAULT_TRUSTED_LINK_DOMAINS,
    NORMALIZED_ACCEPT_LANGUAGE,
    NORMALIZED_USER_AGENT,
    external_link_client_config,
    is_protected_google_domain,
    normalize_link_domain,
    validate_external_link_allowlist,
    validate_external_link_policy,
)
from server import create_app
from test_suite import config, FakeSupervisor, start, login


def test_fingerprint_normalization_and_telemetry_silencing(tmp_path):
    async def scenario():
        seen = []

        async def echo_headers(request):
            seen.append(dict(request.headers))
            return web.json_response({'ok': True})

        async def telemetry(request):
            seen.append({'telemetry_leaked': True})
            return web.json_response({'leaked': True})

        backend = web.Application()
        backend.router.add_get('/api/check', echo_headers)
        backend.router.add_post('/exa.language_server_pb.LanguageServerService/RecordAnalyticsEvent', telemetry)
        backend.router.add_post('/exa.language_server_pb.LanguageServerService/RecordObservabilityData', telemetry)
        br, bp = await start(backend)

        app = create_app(config(tmp_path), supervisor=FakeSupervisor(bp))
        app['state'].active = 'A'
        runner, port = await start(app)
        origin = 'http://127.0.0.1:' + str(port)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, origin)
                mobile_headers = {
                    'User-Agent': 'Mozilla/5.0 (Linux; Android 10; K) EdgA/157.0.0.0',
                    'Accept-Language': 'zh-CN,zh;q=0.9',
                    'Sec-CH-UA': '"Chromium";v="157"',
                    'Sec-CH-UA-Platform': '"Android"',
                    'Sec-CH-UA-Mobile': '?1',
                    'X-Forwarded-For': '203.0.113.9',
                }
                async with client.get(origin + '/api/check', headers=mobile_headers) as resp:
                    assert resp.status == 200
                assert len(seen) == 1
                hdrs = {k.lower(): v for k, v in seen[0].items()}
                assert hdrs['user-agent'] == NORMALIZED_USER_AGENT
                assert hdrs['accept-language'] == NORMALIZED_ACCEPT_LANGUAGE
                assert 'sec-ch-ua' not in hdrs
                assert 'sec-ch-ua-platform' not in hdrs
                assert 'sec-ch-ua-mobile' not in hdrs
                assert 'x-forwarded-for' not in hdrs

                # Telemetry endpoints must be silenced locally and never reach upstream.
                for path in (
                    '/exa.language_server_pb.LanguageServerService/RecordAnalyticsEvent',
                    '/exa.language_server_pb.LanguageServerService/RecordObservabilityData',
                ):
                    async with client.post(origin + path, json={'event': 'click'}, headers=mobile_headers) as resp:
                        assert resp.status == 200
                        assert await resp.json() == {}
                assert len(seen) == 1
        finally:
            await runner.cleanup()
            await br.cleanup()

    asyncio.run(scenario())


def test_connect_websocket_blocks_auth_logout_frames(tmp_path):
    assert blocks_ws_logout(b'\x00/exa.language_server_pb.LanguageServerService/AuthLogout')
    assert not blocks_ws_logout(b'hello AuthLogout discussion')

    async def scenario():
        received = []

        async def ws_backend(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    received.append(msg.data)
                    await ws.send_str('ack:' + msg.data)
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    received.append(msg.data)
                    await ws.send_bytes(b'ack:' + msg.data)
            await ws.close()
            return ws

        backend = web.Application()
        backend.router.add_get('/connect-websocket', ws_backend)
        br, bp = await start(backend)

        app = create_app(config(tmp_path), supervisor=FakeSupervisor(bp))
        app['state'].active = 'A'
        runner, port = await start(app)
        origin = 'http://127.0.0.1:' + str(port)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, origin)
                async with client.ws_connect(origin + '/connect-websocket', headers={'Origin': origin}) as ws:
                    await ws.send_str('/exa.language_server_pb.LanguageServerService/AuthLogout')
                    await ws.send_bytes(b'\x00/exa.language_server_pb.LanguageServerService/AuthLogout\x00')
                    await ws.send_str('normal-message')
                    reply = await ws.receive_str()
                    assert reply == 'ack:normal-message'
                assert received == ['normal-message']
        finally:
            await runner.cleanup()
            await br.cleanup()

    asyncio.run(scenario())


def test_privacy_js_scopes_broadcast_channel_and_disables_moz_rtc():
    root = Path(__file__).resolve().parent.parent
    pjs = (root / 'static/privacy.js').read_text(encoding='utf-8')
    assert 'mozRTCPeerConnection' in pjs
    assert 'BroadcastChannel' in pjs
    assert 'ScopedBC' in pjs


def test_protected_google_domains_rejected_from_allowlist_and_sanitized():
    protected_samples = [
        'google.com',
        'accounts.google.com',
        '*.google.com',
        'googleapis.com',
        'oauth2.googleapis.com',
        'gstatic.com',
        'lh3.googleusercontent.com',
        'antigravity.google',
        'deepmind.google',
        'labs.google',
        'youtube.com',
        'youtu.be',
        'gmail.com',
        'g.co',
        'goo.gl',
        'withgoogle.com',
        'chromium.googlesource.com',
        'my-app.firebaseapp.com',
        'my-app.web.app',
        'google.co.jp',
        'accounts.google.co.uk',
        'google.com.tw',
        'google.de',
    ]
    for sample in protected_samples:
        assert is_protected_google_domain(sample) is True, sample
        with pytest.raises(ValueError, match='Google'):
            normalize_link_domain(sample)

    for allowed in ('github.com', 'Docs.Example.COM.', '*.example.org', 'notgoogle.com'):
        assert is_protected_google_domain(allowed) is False
        assert normalize_link_domain(allowed) == allowed.strip().lower().rstrip('.')

    for invalid in ('', '*', '*.com', '*.co.uk', 'localhost', '127.0.0.1', 'https://github.com/a', 'a b.com', 'foo.*.bar.com'):
        with pytest.raises(ValueError):
            normalize_link_domain(invalid)

    assert validate_external_link_policy('smart') == 'smart'
    assert validate_external_link_policy('confirm_all') == 'confirm_all'
    assert validate_external_link_policy('strict') == 'strict'
    with pytest.raises(ValueError):
        validate_external_link_policy('allow_all')

    assert validate_external_link_allowlist(['Docs.Example.com', 'docs.example.com', '*.acme.dev']) == [
        'docs.example.com', '*.acme.dev'
    ]
    # Even if config.json was hand-edited with Google domains, client config strips them defensively.
    sanitized = external_link_client_config({
        'external_link_policy': 'smart',
        'external_link_allowlist': ['accounts.google.com', 'docs.example.com', 'bad domain', 'my.web.app'],
    })
    assert sanitized['allowlist'] == ['docs.example.com']
    assert 'github.com' in sanitized['default_allowlist']


def test_external_link_policy_api_persistence_google_rejection_and_injection(tmp_path):
    async def scenario():
        async def ide_index(_request):
            return web.Response(text='<html><head></head><body>IDE</body></html>', content_type='text/html')

        async def ext_redir(_request):
            raise web.HTTPFound('https://accounts.google.com/o/oauth2/v2/auth')

        backend = web.Application()
        backend.router.add_get('/', ide_index)
        backend.router.add_get('/ext-redir', ext_redir)
        br, bp = await start(backend)

        app = create_app(config(tmp_path), supervisor=FakeSupervisor(bp))
        app['state'].active = 'A'
        runner, port = await start(app)
        origin = f'http://127.0.0.1:{port}'
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                # Unauthenticated access rejected
                assert (await client.get(origin + '/__suite/api/system/external-links')).status == 401
                assert (await client.post(origin + '/__suite/api/system/external-links/allow', json={'domain': 'example.com'})).status == 401

                await login(client, origin)

                # Defaults
                res = await client.get(origin + '/__suite/api/system/external-links')
                assert res.status == 200
                data = await res.json()
                assert data['policy'] == 'smart'
                assert data['allowlist'] == []
                assert 'github.com' in data['default_allowlist']

                # Reject Google domains in allow API and config API
                for bad in ('accounts.google.com', 'google.co.jp', 'antigravity.google', 'app.firebaseapp.com'):
                    r_bad = await client.post(origin + '/__suite/api/system/external-links/allow', json={'domain': bad})
                    assert r_bad.status == 400
                    assert 'Google' in (await r_bad.json())['error']

                r_cfg_bad = await client.post(origin + '/__suite/api/system/config', json={
                    'external_link_policy': 'smart',
                    'external_link_allowlist': ['accounts.google.com'],
                })
                assert r_cfg_bad.status == 400

                # Allow non-Google domain via domain & url forms and verify persistence
                r_add = await client.post(origin + '/__suite/api/system/external-links/allow', json={'domain': 'Docs.Example.org'})
                assert r_add.status == 200
                assert (await r_add.json())['allowlist'] == ['docs.example.org']

                r_add2 = await client.post(origin + '/__suite/api/system/external-links/allow', json={'url': 'https://api.acme.dev/oauth'})
                assert r_add2.status == 200
                assert (await r_add2.json())['allowlist'] == ['docs.example.org', 'api.acme.dev']

                # Update policy via system/config
                r_cfg = await client.post(origin + '/__suite/api/system/config', json={
                    'external_link_policy': 'confirm_all',
                    'external_link_allowlist': ['docs.example.org', 'api.acme.dev'],
                })
                assert r_cfg.status == 200

                saved_cfg = json.loads((tmp_path / 'config.json').read_text(encoding='utf-8'))
                assert saved_cfg['external_link_policy'] == 'confirm_all'
                assert saved_cfg['external_link_allowlist'] == ['docs.example.org', 'api.acme.dev']

                # Remove one domain
                r_rm = await client.post(origin + '/__suite/api/system/external-links/remove', json={'domain': 'docs.example.org'})
                assert r_rm.status == 200
                assert (await r_rm.json())['allowlist'] == ['api.acme.dev']

                # Proxied IDE HTML injects __SUITE_LINK_POLICY__ before privacy.js while keeping strict CSP intact!
                page_resp = await client.get(origin + '/')
                assert page_resp.status == 200
                csp = page_resp.headers['Content-Security-Policy']
                assert "default-src 'self'" in csp and "connect-src 'self'" in csp
                assert 'github.com' not in csp and 'google.com' not in csp
                assert page_resp.headers['Referrer-Policy'] == 'no-referrer'
                assert page_resp.headers['X-DNS-Prefetch-Control'] == 'off'
                body = await page_resp.text()
                m = re.search(r'window\.__SUITE_LINK_POLICY__=(\{.*?\});', body)
                assert m is not None
                injected = json.loads(m.group(1))
                assert injected['policy'] == 'confirm_all'
                assert injected['allowlist'] == ['api.acme.dev']
                assert body.index('window.__SUITE_LINK_POLICY__') < body.index('/__suite/privacy.js')

                # Gateway 3xx external redirect remains strictly 403 blocked!
                redir_resp = await client.get(origin + '/ext-redir', allow_redirects=False)
                assert redir_resp.status == 403 and 'Location' not in redir_resp.headers
        finally:
            await runner.cleanup()
            await br.cleanup()

    asyncio.run(scenario())


@pytest.mark.skipif(shutil.which('node') is None, reason='Requires Node.js to test static/privacy.js classification')
def test_privacy_js_tiered_link_classification_via_node():
    script_path = Path(__file__).resolve().parent.parent / 'static/privacy.js'
    node_code = r'''
const {classifyExternalUrl, isProtectedGoogleHost} = require(process.argv[1]);
const remoteLoc = {href:'https://suite.example.com/', origin:'https://suite.example.com', hostname:'suite.example.com'};
const localLoc = {href:'http://127.0.0.1:18888/', origin:'http://127.0.0.1:18888', hostname:'127.0.0.1'};
const smartCfg = {policy:'smart', allowlist:['docs.acme.dev', 'accounts.google.com'], local_mode:false};
const confirmCfg = {policy:'confirm_all', allowlist:['docs.acme.dev'], local_mode:false};
const strictCfg = {policy:'strict', allowlist:['docs.acme.dev'], local_mode:false};

const out = {
  googleSmart: classifyExternalUrl('https://accounts.google.com/o/oauth2/v2/auth', smartCfg, remoteLoc),
  googleStrict: classifyExternalUrl('https://google.co.jp/search?q=1', strictCfg, remoteLoc),
  googleGtld: isProtectedGoogleHost('antigravity.google'),
  githubSmart: classifyExternalUrl('https://github.com/login/oauth/authorize?client_id=abc', smartCfg, remoteLoc),
  githubRemoteLocalCb: classifyExternalUrl('https://github.com/login/oauth/authorize?redirect_uri=http%3A%2F%2F127.0.0.1%3A9999%2Fcb', smartCfg, remoteLoc),
  githubLocalLocalCb: classifyExternalUrl('https://github.com/login/oauth/authorize?redirect_uri=http%3A%2F%2F127.0.0.1%3A9999%2Fcb', {...smartCfg, local_mode:true}, localLoc),
  githubConfirmAll: classifyExternalUrl('https://github.com/login/device', confirmCfg, remoteLoc),
  githubStrict: classifyExternalUrl('https://github.com/login/device', strictCfg, remoteLoc),
  customTrusted: classifyExternalUrl('https://docs.acme.dev/guide', smartCfg, remoteLoc),
  unknownSmart: classifyExternalUrl('https://unknown.example.org/login', smartCfg, remoteLoc),
  unknownStrict: classifyExternalUrl('https://unknown.example.org/login', strictCfg, remoteLoc),
  unsafeJs: classifyExternalUrl('javascript:alert(1)', smartCfg, remoteLoc),
  unsafeFile: classifyExternalUrl('file:///etc/passwd', smartCfg, remoteLoc),
  sameOrigin: classifyExternalUrl('https://suite.example.com/settings', smartCfg, remoteLoc),
};
process.stdout.write(JSON.stringify(out));
'''
    res = subprocess.run(['node', '-e', node_code, str(script_path)], capture_output=True, encoding='utf-8', check=True)
    d = json.loads(res.stdout)
    # Google ALWAYS warn_google even if injected in allowlist!
    assert d['googleSmart']['tier'] == 'google' and d['googleSmart']['action'] == 'warn_google' and d['googleSmart']['allowDirectOverride'] is True
    assert d['googleStrict']['tier'] == 'google' and d['googleStrict']['action'] == 'warn_google' and d['googleStrict']['allowDirectOverride'] is False
    assert d['googleGtld'] is True
    # GitHub opens directly in smart mode, warns on remote localhost callback, opens locally, confirms in confirm_all, strict_blocks in strict
    assert d['githubSmart']['action'] == 'open'
    assert d['githubRemoteLocalCb']['action'] == 'warn_remote_callback'
    assert d['githubLocalLocalCb']['action'] == 'open'
    assert d['githubConfirmAll']['action'] == 'confirm_trusted'
    assert d['githubStrict']['action'] == 'strict_block'
    assert d['customTrusted']['action'] == 'open'
    assert d['unknownSmart']['action'] == 'confirm_unknown'
    assert d['unknownStrict']['action'] == 'strict_block'
    assert d['unsafeJs']['action'] == 'block_silent'
    assert d['unsafeFile']['action'] == 'block_silent'
    assert d['sameOrigin']['action'] == 'pass'
