"""Unit tests for quota lookup, minimal-token cycle warmup, Hub UA extraction, and batch shortcut scan."""
import asyncio
import datetime
import json
import struct
import time
from pathlib import Path

import aiohttp
import pytest

import quota_service
from config import atomic_json
from server import create_app
from test_suite import FakeSupervisor, config, login, start


def _make_fake_asar(path, version='2.41.1'):
    pkg = json.dumps({'name': 'antigravity', 'version': version}).encode('utf-8')
    header_obj = {'files': {'package.json': {'size': len(pkg), 'offset': '0'}}}
    header_bytes = json.dumps(header_obj).encode('utf-8')
    pad = (-len(header_bytes)) % 4
    header_padded = header_bytes + (b'\x00' * pad)
    header_pickle_size = 8 + len(header_padded)
    prefix = struct.pack('<IIII', 4, header_pickle_size, header_pickle_size - 4, len(header_bytes))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(prefix + header_padded + pkg)


def test_resolve_hub_user_agent_extracts_local_version_and_cl(tmp_path):
    install_dir = tmp_path / 'Antigravity'
    binary = install_dir / 'Antigravity.exe'
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b'MZ')
    _make_fake_asar(install_dir / 'resources' / 'app.asar', version='2.41.1')
    ls_bin = install_dir / 'resources' / 'bin' / 'language_server.exe'
    ls_bin.parent.mkdir(parents=True)
    ls_bin.write_bytes(b'\x00prefix changelist 1044616450 with baseline 1044000000\x00')

    ua = quota_service.resolve_hub_user_agent({'antigravity_bin': str(binary)})
    assert ua.startswith('antigravity/hub/2.41.1 (aidev_client; os_type=')
    assert 'cl=1044616450)' in ua

    # Explicit custom pair takes precedence.
    custom = quota_service.resolve_hub_user_agent({'hub_version': '2.50.0', 'hub_cl': '1099999999'})
    assert custom.startswith('antigravity/hub/2.50.0 ')
    assert 'cl=1099999999)' in custom

    # Missing binary falls back safely to verified baseline pair.
    fallback = quota_service.resolve_hub_user_agent({'antigravity_bin': str(tmp_path / 'missing' / 'ag')})
    assert f'antigravity/hub/{quota_service.BASELINE_HUB_VERSION} ' in fallback
    assert f'cl={quota_service.BASELINE_HUB_CL})' in fallback


def test_parse_quota_payload_normalizes_buckets_models_and_warmup_targets():
    future_iso = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=4)).isoformat().replace('+00:00', 'Z')
    summary = {
        'groups': [
            {
                'displayName': 'Gemini Models',
                'buckets': [
                    {'bucketId': 'gemini-weekly', 'displayName': 'Weekly Limit', 'window': 'weekly', 'remainingFraction': 0.49, 'resetTime': future_iso},
                    {'bucketId': 'gemini-5h', 'displayName': 'Five Hour Limit', 'window': '5h', 'remainingFraction': 0.92, 'resetTime': future_iso},
                ],
            },
            {
                'displayName': 'Claude and GPT models',
                'buckets': [
                    {'bucketId': '3p-weekly', 'displayName': 'Weekly Limit', 'window': 'weekly', 'remainingFraction': 0.5, 'resetTime': future_iso},
                    {'bucketId': '3p-5h', 'displayName': 'Five Hour Limit', 'window': '5h', 'remainingFraction': 1.0, 'resetTime': ''},
                ],
            },
        ]
    }
    models = {
        'agentModelSorts': [{'groups': [{'modelIds': ['gemini-3.8-flash-low', 'gemini-3.8-pro', 'claude-sonnet-4-6', 'claude-opus-4-6']}]}],
        'models': {
            'gemini-3.8-flash-low': {'model': 'gemini-3.8-flash-low', 'displayName': 'Gemini 3.8 Flash Low', 'recommended': True, 'quotaInfo': {'remainingFraction': 0.92, 'resetTime': future_iso}},
            'gemini-3.8-pro': {'model': 'gemini-3.8-pro', 'displayName': 'Gemini 3.8 Pro', 'recommended': True, 'quotaInfo': {'remainingFraction': 0.92, 'resetTime': future_iso}},
            'gemini-3.1-flash-image': {'model': 'gemini-3.1-flash-image', 'displayName': 'Image', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
            'claude-sonnet-4-6': {'model': 'claude-sonnet-4-6', 'displayName': 'Claude Sonnet 4.6', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
            'claude-opus-4-6': {'model': 'claude-opus-4-6', 'displayName': 'Claude Opus 4.6', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
        },
    }

    parsed = quota_service.parse_quota_payload(summary, models, tier='PRO', raw_tier='g1-pro-tier', project_id='proj-1')
    assert parsed['tier'] == 'PRO'
    assert parsed['project_id'] == 'proj-1'
    labels = [(b['label'], b['percentage'], b['needs_warmup']) for b in parsed['buckets']]
    assert labels == [
        ('Gemini 5H', 92, False),
        ('Gemini 周配额', 49, False),
        ('Claude/GPT 5H', 100, True),
        ('Claude/GPT 周配额', 50, False),
    ]
    # Warmup picks lightest text model per group (flash-low for Gemini, sonnet for Claude; never image).
    assert parsed['warmup_models'] == {
        'gemini': 'gemini-3.8-flash-low',
        'claude': 'claude-sonnet-4-6',
    }

    # Fallback derivation when retrieveUserQuotaSummary returns empty.
    fallback = quota_service.parse_quota_payload({}, models, tier='FREE')
    assert len(fallback['buckets']) == 2
    assert {b['group'] for b in fallback['buckets']} == {'gemini', 'claude'}


def test_quota_and_warmup_api_endpoints_and_minimal_token_payload(tmp_path, monkeypatch):
    future_iso = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=4, minutes=59)).isoformat().replace('+00:00', 'Z')
    calls = []

    async def fake_post_json(client, bridge_url, endpoints, access_token, user_agent, body):
        calls.append((endpoints[0], body, user_agent))
        if 'loadCodeAssist' in endpoints[0]:
            return 200, {'cloudaicompanionProject': 'demo-proj', 'paidTier': {'id': 'g1-pro-tier'}}, endpoints[0]
        if 'retrieveUserQuotaSummary' in endpoints[0]:
            # Never allow Prod cloudcode-pa.googleapis.com for quota reads.
            assert all('daily-cloudcode-pa' in ep for ep in endpoints)
            return 200, {
                'groups': [
                    {'displayName': 'Gemini Models', 'buckets': [{'bucketId': 'gemini-5h', 'window': '5h', 'remainingFraction': 0.99, 'resetTime': future_iso}]},
                    {'displayName': 'Claude and GPT models', 'buckets': [{'bucketId': '3p-5h', 'window': '5h', 'remainingFraction': 1.0, 'resetTime': ''}]},
                ]
            }, endpoints[0]
        if 'fetchAvailableModels' in endpoints[0]:
            assert all('daily-cloudcode-pa' in ep for ep in endpoints)
            return 200, {
                'models': {
                    'gemini-3.8-flash-low': {'model': 'gemini-3.8-flash-low', 'recommended': True, 'quotaInfo': {'remainingFraction': 0.99, 'resetTime': future_iso}},
                    'claude-sonnet-4-6': {'model': 'claude-sonnet-4-6', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
                }
            }, endpoints[0]
        return 404, 'not found', endpoints[0]

    warmed = []

    async def fake_send_warmup(client, bridge_url, access_token, user_agent, project_id, model_id, email):
        env = quota_service._build_warmup_envelope(project_id, model_id, email, minimal_thinking=False)
        assert env['request']['generationConfig']['maxOutputTokens'] == 1
        assert env['request']['contents'][0]['parts'][0]['text'] == 'hi'
        assert env['project'] == 'demo-proj'
        assert env['userAgent'] == 'antigravity'
        warmed.append(model_id)
        return {'model': model_id, 'ok': True, 'status': 200, 'message': '已触发极少 Token 预热', 'duration_ms': 42}

    monkeypatch.setattr(quota_service, '_post_json_endpoints', fake_post_json)
    monkeypatch.setattr(quota_service, '_send_single_warmup', fake_send_warmup)

    async def scenario():
        cfg = config(tmp_path)
        app = create_app(cfg, supervisor=FakeSupervisor())
        st = app['state']
        prof = st.profiles.create_profile('QuotaAccount', '', 'user@gmail.com')
        future_exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)).isoformat().replace('+00:00', 'Z')
        atomic_json(
            st.profiles.profile_dir(prof['id']) / 'store/jetski-standalone-oauth-token',
            {'token': {'access_token': 'dummy-at', 'refresh_token': 'dummy-rt', 'expiry': future_exp}, 'id_token_email': 'user@gmail.com'},
        )
        runner, port = await start(app)
        base = f'http://127.0.0.1:{port}'
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, base)
                # 1. Trigger quota lookup via API.
                r1 = await client.post(base + '/__suite/api/profiles/quota', json={'profile_id': prof['id']})
                assert r1.status == 202
                await st.quota_tasks[prof['id']]
                status_data = await (await client.get(base + '/__suite/api/status')).json()
                q = status_data['quotas'][prof['id']]
                assert q['status'] == 'ready' and q['tier'] == 'PRO'
                assert len(q['buckets']) == 2
                # Cache file must not contain OAuth tokens.
                cache_text = (Path(tmp_path) / 'quota-cache.json').read_text(encoding='utf-8')
                assert 'dummy-at' not in cache_text and 'dummy-rt' not in cache_text

                # 2. Batch non-force warmup targets ONLY idle group (Claude 100% with no resetTime), skipping active Gemini!
                r2 = await client.post(base + '/__suite/api/profiles/warmup', json={'all': True, 'group': 'all', 'force': False})
                assert r2.status == 202
                await st.quota_tasks[prof['id']]
                assert warmed == ['claude-sonnet-4-6']
                q2 = st.quotas[prof['id']]
                assert q2['last_warmup']['ok'] is True

                # 3. Single-card explicit group warmup triggers requested Gemini group directly.
                warmed.clear()
                r3 = await client.post(base + '/__suite/api/profiles/warmup', json={'profile_id': prof['id'], 'group': 'gemini', 'force': True})
                assert r3.status == 202
                await st.quota_tasks[prof['id']]
                assert warmed == ['gemini-3.8-flash-low']

                # 4. Invalid warmup group rejected with 400.
                r4 = await client.post(base + '/__suite/api/profiles/warmup', json={'profile_id': prof['id'], 'group': 'invalid'})
                assert r4.status == 400
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_find_antigravity_shortcuts_uses_single_batch_reader_on_windows(tmp_path, monkeypatch):
    from platform_support import win_shortcuts

    (tmp_path / 'Other1.lnk').write_bytes(b'x')
    (tmp_path / 'Other2.lnk').write_bytes(b'x')
    ag = tmp_path / 'Antigravity.lnk'
    ag.write_bytes(b'x')

    batch_calls = []

    def fake_batch(paths):
        batch_calls.append(len(paths))
        return {
            str(ag.resolve()).lower(): {
                'target_path': r'C:\Apps\Antigravity\Antigravity.exe',
                'arguments': '',
                'working_directory': r'C:\Apps\Antigravity',
                'icon_location': '',
                'description': 'Antigravity',
            }
        }

    monkeypatch.setattr(win_shortcuts.sys, 'platform', 'win32')
    monkeypatch.setattr(win_shortcuts, 'read_shortcuts_batch', fake_batch)
    matches = win_shortcuts.find_antigravity_shortcuts(search_dirs=[tmp_path])
    assert batch_calls == [3]
    assert len(matches) == 1 and matches[0][0] == ag


def test_parse_quota_payload_prefers_api_key_over_internal_enum_and_avoids_uberproxy_403_alarm(monkeypatch):
    # Real fetchAvailableModels maps API model key -> internal MODEL_PLACEHOLDER_* / MODEL_GOOGLE_* enum.
    models_json = {
        'agentModelSorts': [{
            'displayName': 'Recommended',
            'groups': [{'modelIds': ['gemini-4-carbon-low', 'gemini-4-neon-high', 'claude-sonnet-5-5-low', 'claude-opus-5-5-low']}],
        }],
        'models': {
            'gemini-2.5-flash-lite': {'model': 'MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE', 'displayName': 'Gemini 3.5 Flash Lite', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
            'gemini-3.5-flash-lite': {'model': 'MODEL_PLACEHOLDER_M198', 'displayName': 'Gemini 3.5 Flash Lite', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
            'gemini-4-carbon-low': {'model': 'MODEL_PLACEHOLDER_M438', 'displayName': 'Gemini 4 Carbon (Low)', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
            'claude-opus-5-5-low': {'model': 'MODEL_PLACEHOLDER_M400', 'displayName': 'Claude Opus 5.5 (Low)', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
            'claude-sonnet-5-5-low': {'model': 'MODEL_PLACEHOLDER_M403', 'displayName': 'Claude Sonnet 5.5 (Low)', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
        },
    }
    parsed = quota_service.parse_quota_payload({}, models_json, tier='PRO', project_id='aicode-consumers')
    # Must NEVER pick internal protobuf enums like MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE or MODEL_PLACEHOLDER_M400.
    assert not parsed['warmup_models']['gemini'].startswith('MODEL_')
    assert parsed['warmup_models']['claude'] == 'claude-sonnet-5-5-low'
    assert parsed['warmup_models']['gemini'] in ('gemini-3.5-flash-lite', 'gemini-4-carbon-low')
    assert all(not mid.startswith('MODEL_') for mids in parsed['warmup_candidates'].values() for mid in mids)

    # ÜberProxy HTML 403 must never be reported as account banned or security verification.
    class FakeResp:
        def __init__(self, status, text):
            self.status = status
            self._text = text
        async def text(self):
            return self._text
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    class FakeClient:
        def __init__(self, responses):
            self._responses = list(responses)
        def post(self, url, **kwargs):
            return self._responses.pop(0)

    async def run_checks():
        html_403 = '<!DOCTYPE html><html><head><title>&Uuml;berProxy: Error 403</title></head></html>'
        res_uber = await quota_service._send_single_warmup(
            FakeClient([FakeResp(403, html_403)]), None, 'at', 'ua', 'aicode-consumers', 'gemini-4-carbon-low', 'u@gmail.com'
        )
        assert res_uber['ok'] is False and res_uber['status'] == 403
        assert '账号受限' not in res_uber['message']
        assert '安全验证' not in res_uber['message']
        assert '并非账号封禁' in res_uber['message']

        # Real 404 returns immediately without falling back to UberProxy sandbox.
        res_404 = await quota_service._send_single_warmup(
            FakeClient([FakeResp(404, '{"error":{"code":404,"message":"Requested entity was not found."}}')]),
            None, 'at', 'ua', 'aicode-consumers', 'bad-model', 'u@gmail.com'
        )
        assert res_404['ok'] is False and res_404['status'] == 404
        assert '404' in res_404['message']

    asyncio.run(run_checks())

