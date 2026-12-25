"""Regression checks for embedded portal CSP framing and runtime_fingerprint stability."""
import asyncio

import aiohttp
from aiohttp import web

from server import create_app
from test_suite import FakeSupervisor, config, login, start


def test_embedded_portal_csp_only_allows_authenticated_same_origin_embed(tmp_path):
    async def scenario():
        async def ide_home(_req):
            return web.Response(text='<html><body>IDE</body></html>', content_type='text/html')

        backend = web.Application()
        backend.router.add_get('/', ide_home)
        br, bp = await start(backend)
        app = create_app(config(tmp_path), supervisor=FakeSupervisor(bp))
        sr, sp = await start(app)
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                # Unauthenticated /__suite/portal?embed=1 must still reject framing.
                unauth = await client.get(url + '/__suite/portal?embed=1')
                assert unauth.status == 401
                assert "frame-ancestors 'none'" in unauth.headers['Content-Security-Policy']
                assert unauth.headers['X-Frame-Options'] == 'DENY'

                await login(client, url)

                # Embedded portal allows same-origin framing only.
                embed = await client.get(url + '/__suite/portal?embed=1')
                assert embed.status == 200
                assert "frame-ancestors 'self'" in embed.headers['Content-Security-Policy']
                assert embed.headers['X-Frame-Options'] == 'SAMEORIGIN'

                # Standalone portal, IDE, and API endpoints stay strictly DENY / frame-ancestors 'none'.
                for path in ('/__suite/portal', '/?portal=1', '/?portal=1&embed=1', '/__suite/api/status', '/'):
                    resp = await client.get(url + path, allow_redirects=False)
                    assert "frame-ancestors 'none'" in resp.headers['Content-Security-Policy'], path
                    assert resp.headers['X-Frame-Options'] == 'DENY', path
        finally:
            await sr.cleanup()
            await br.cleanup()

    asyncio.run(scenario())


def test_runtime_fingerprint_ignores_cosmetic_edits_and_tracks_runtime_changes(tmp_path):
    async def scenario():
        app = create_app(config(tmp_path), supervisor=FakeSupervisor())
        state = app['state']
        node_a = state.proxies.add_proxy('台湾节点A', 'socks5', '127.0.0.1', 1080, 'u1', 'p1')
        node_b = state.proxies.add_proxy('日本节点B', 'http', '127.0.0.1', 8080, '', '')
        prof_a = state.profiles.create_profile('主力账号', node_a['id'], 'main@example.invalid')
        prof_b = state.profiles.create_profile('备用账号', '', 'backup@example.invalid')
        state.proxies.test_proxy = lambda _pid: {'ok': True, 'ip': '198.51.100.1', 'latency_ms': 10}

        sr, sp = await start(app)
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, url)

                assert (await client.post(url + '/__suite/api/profiles/switch', json={'profile_id': prof_a['id']})).status == 202
                if state.launch_task:
                    await state.launch_task

                st0 = await (await client.get(url + '/__suite/api/status')).json()
                fp0 = st0['runtime_fingerprint']
                assert fp0 and st0['antigravity_ready'] is True

                # 1. Renaming active profile and updating email label must NOT change runtime_fingerprint.
                r = await client.post(url + '/__suite/api/profiles/update', json={
                    'id': prof_a['id'],
                    'name': '主力账号-改名测试',
                    'email': 'renamed@example.invalid',
                    'proxy_id': node_a['id'],
                })
                assert r.status == 200
                st1 = await (await client.get(url + '/__suite/api/status')).json()
                assert st1['runtime_fingerprint'] == fp0

                # 2. Renaming active proxy (without changing host/port/auth/proto) must NOT change fingerprint.
                r = await client.post(url + '/__suite/api/proxies/update', json={
                    'id': node_a['id'],
                    'name': '台湾节点A-仅改名',
                    'protocol': 'socks5',
                    'host': '127.0.0.1',
                    'port': 1080,
                    'username': 'u1',
                    'password': '',
                })
                assert r.status == 200
                st2 = await (await client.get(url + '/__suite/api/status')).json()
                assert st2['runtime_fingerprint'] == fp0

                # 3. Creating/editing/deleting an unrelated profile or proxy must NOT change fingerprint.
                r = await client.post(url + '/__suite/api/profiles', json={'name': '临时空配置', 'proxy_id': node_b['id']})
                assert r.status == 200
                extra = await r.json()
                assert (await client.delete(url + '/__suite/api/profiles?id=' + extra['id'])).status == 200
                st3 = await (await client.get(url + '/__suite/api/status')).json()
                assert st3['runtime_fingerprint'] == fp0

                # 4. Stopping the engine clears runtime_fingerprint.
                assert (await client.post(url + '/__suite/api/system/stop', json={})).status == 200
                st_stopped = await (await client.get(url + '/__suite/api/status')).json()
                assert st_stopped['antigravity_ready'] is False
                assert st_stopped['runtime_fingerprint'] is None

                # 5. Starting the SAME profile again MUST produce a NEW runtime_fingerprint.
                state.last_switch = 0
                assert (await client.post(url + '/__suite/api/profiles/switch', json={'profile_id': prof_a['id']})).status == 202
                if state.launch_task:
                    await state.launch_task
                st_restarted = await (await client.get(url + '/__suite/api/status')).json()
                fp_restarted = st_restarted['runtime_fingerprint']
                assert fp_restarted and fp_restarted != fp0

                # 6. Switching to another profile produces another distinct fingerprint.
                state.last_switch = 0
                assert (await client.post(url + '/__suite/api/profiles/switch', json={'profile_id': prof_b['id']})).status == 202
                if state.launch_task:
                    await state.launch_task
                st_switched = await (await client.get(url + '/__suite/api/status')).json()
                fp_switched = st_switched['runtime_fingerprint']
                assert fp_switched and fp_switched != fp_restarted and fp_switched != fp0
        finally:
            await sr.cleanup()

    asyncio.run(scenario())
