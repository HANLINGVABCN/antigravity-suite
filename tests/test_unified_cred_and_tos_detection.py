"""Regression tests for Antigravity v2.43+ unified credentials (Win & Linux) and TOS ban detection."""
import asyncio
import datetime
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

import account_storage
import auth_probe
import diagnostics
import oauth_registration
import quota_service
from config import atomic_json
from platform_support import win_cred
from profile_manager import ProfileManager
from server import create_app
from test_suite import FakeProcess, FakeSupervisor, config, login, start


TOS_403_BODY = json.dumps({
    'error': {
        'code': 403,
        'message': 'This service has been disabled in this account for violation of Terms of Service. Please submit an appeal to continue using this product.',
        'status': 'PERMISSION_DENIED',
        'details': [{
            '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
            'reason': 'TOS_VIOLATION',
            'domain': 'cloudcode-pa.googleapis.com',
            'metadata': {
                'uiMessage': 'true',
                'appeal_url': 'https://antigravity.google.com/appeal',
            },
        }],
    }
})

HEALTHY_EMPTY_CONTENTS_400 = json.dumps({
    'error': {
        'code': 400,
        'message': '* GenerateContentRequest.contents: contents is not specified',
        'status': 'INVALID_ARGUMENT',
    }
})


def _make_token(refresh, email, unified=False, access='acc-tok'):
    future_exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)).isoformat().replace('+00:00', 'Z')
    payload = {
        'token': {'access_token': access, 'token_type': 'Bearer', 'refresh_token': refresh, 'expiry': future_exp},
        'auth_method': 'consumer',
        'id_token_email': email,
        'writer_id': 'antigravity',
    }
    if unified:
        payload['unified'] = True
    return payload


def test_windows_unified_slot_heals_stale_banned_unified_cred_and_switches_both_ways(tmp_path, monkeypatch):
    """Reproduces the exact v2.43.1 bug: switching to legacy profile must wipe gemini:antigravity-unified & flag."""
    async def scenario():
        data_dir = tmp_path / 'data'
        home = tmp_path / 'win-home'
        cfg_dir = home / 'AppData' / 'Roaming' / 'Antigravity'
        cfg_dir.mkdir(parents=True)
        (cfg_dir / 'credential-user-scope').write_text('u49a6e1cee50749ed', encoding='utf-8')
        (cfg_dir / 'app_storage.json').write_text(
            json.dumps({'agy.onboarding.lastLoginUsername': 'banned-unified@example.invalid'}),
            encoding='utf-8',
        )

        tok_legacy = _make_token('ref-legacy-good', 'good-legacy@example.invalid', unified=False)
        tok_unified = _make_token('ref-unified-other', 'other-unified@example.invalid', unified=True)

        # Multi-target fake Windows Credential Manager
        wincred_store = {
            win_cred.ACTIVE_TARGET: win_cred.encode_wincred_blob(json.dumps(tok_legacy).encode('utf-8')),
            win_cred.UNIFIED_TARGET: win_cred.encode_wincred_blob(json.dumps(tok_unified).encode('utf-8')),
        }

        def fake_is_native(path):
            return path is not None and Path(path).resolve() == home.resolve()

        def fake_read(target=win_cred.ACTIVE_TARGET):
            return wincred_store.get(target)

        def fake_delete(target=win_cred.ACTIVE_TARGET):
            wincred_store.pop(target, None)
            return True

        def fake_write(raw_bytes, target=win_cred.ACTIVE_TARGET, username=win_cred.ACTIVE_USERNAME):
            if raw_bytes is None:
                wincred_store.pop(target, None)
            else:
                wincred_store[target] = win_cred.encode_wincred_blob(raw_bytes)
            return True

        monkeypatch.setattr(win_cred, 'is_windows_native_home', fake_is_native)
        monkeypatch.setattr(account_storage, 'is_windows_native_home', fake_is_native)
        monkeypatch.setattr(account_storage, 'read_win_credential', fake_read)
        monkeypatch.setattr(account_storage, 'write_win_credential', fake_write)
        monkeypatch.setattr(account_storage, 'delete_win_credential', fake_delete)

        # Create the stale unified session marker + legacy fallback file (exact real-world state!)
        atomic_json(home / '.gemini/jetski-standalone-oauth-token', tok_legacy)
        (home / '.gemini/antigravity-unified-session').write_bytes(b'')

        cfg = config(data_dir)
        cfg['discover_existing'] = True
        cfg['local_mode'] = True
        sup = FakeSupervisor(port=45000)
        sup.process = FakeProcess()
        app = create_app(cfg, supervisor=sup)
        st = app['state']
        st.request_detection = lambda identifier: None
        mgr = st.profiles

        spec = dict(
            home=str(home),
            config_dir=str(cfg_dir),
            uid=os.getuid() if hasattr(os, 'getuid') else 0,
            binary=str(tmp_path / 'Antigravity.exe'),
            display='',
            session_env={},
            available=True,
        )
        mgr.native_runtime.refresh_installations([spec])
        native = mgr.native_runtime.installations[0]

        prof_legacy = mgr.create_profile('GoodLegacy', '', 'good-legacy@example.invalid')
        atomic_json(mgr.profile_dir(prof_legacy['id']) / 'store/jetski-standalone-oauth-token', tok_legacy)
        mgr.native_runtime.associate(prof_legacy['id'], native)
        mgr.bind_home(prof_legacy['id'])
        st.active = st.loaded = prof_legacy['id']

        # 1) read_working_bytes matches Antigravity v2.43+: unified flag exists -> sees unified cred first!
        assert account_storage.parse_working_token(home)['email'] == 'other-unified@example.invalid'
        assert account_storage.has_working_slot_conflict(home, json.dumps(tok_legacy).encode('utf-8')) is True

        # 2) Even when ALREADY bound to prof_legacy, native_runtime.activate(prof_legacy) heals the unified residue!
        assert mgr.native_runtime.activate(prof_legacy['id']) is True
        assert win_cred.UNIFIED_TARGET not in wincred_store
        assert json.loads(wincred_store[win_cred.ACTIVE_TARGET].decode('utf-8'))['id_token_email'] == 'good-legacy@example.invalid'
        assert not (home / '.gemini/antigravity-unified-session').exists()
        assert not (home / '.gemini/jetski-standalone-oauth-token-unified').exists()
        assert (home / '.gemini/jetski-standalone-oauth-token').is_file()
        assert not (cfg_dir / 'credential-user-scope').exists()
        assert json.loads((cfg_dir / 'app_storage.json').read_text(encoding='utf-8'))['agy.onboarding.lastLoginUsername'] == 'good-legacy@example.invalid'

        # 3) Switching to a unified profile writes unified WinCred + unified file + flag and clears legacy slot!
        prof_unified = mgr.create_profile('UnifiedAcc', '', 'other-unified@example.invalid')
        atomic_json(mgr.profile_dir(prof_unified['id']) / 'store/jetski-standalone-oauth-token', tok_unified)
        await st.activate(prof_unified['id'])
        assert win_cred.ACTIVE_TARGET not in wincred_store
        assert json.loads(wincred_store[win_cred.UNIFIED_TARGET].decode('utf-8'))['id_token_email'] == 'other-unified@example.invalid'
        assert (home / '.gemini/antigravity-unified-session').is_file()
        assert (home / '.gemini/jetski-standalone-oauth-token-unified').is_file()
        assert not (home / '.gemini/jetski-standalone-oauth-token').exists()

        # 4) Switching back to legacy cleanly clears unified slot again!
        await st.activate(prof_legacy['id'])
        assert win_cred.UNIFIED_TARGET not in wincred_store
        assert win_cred.ACTIVE_TARGET in wincred_store
        assert not (home / '.gemini/antigravity-unified-session').exists()
        assert not (home / '.gemini/jetski-standalone-oauth-token-unified').exists()

        # 5) Logout clears BOTH legacy and unified slots + flag!
        wincred_store[win_cred.UNIFIED_TARGET] = win_cred.encode_wincred_blob(json.dumps(tok_unified).encode('utf-8'))
        (home / '.gemini/antigravity-unified-session').write_bytes(b'')
        monkeypatch.setattr('auth_probe.auth_status', lambda *a, **kw: asyncio.sleep(0, result=dict(token_present=False)))
        await st.session_ops.exit()
        assert wincred_store == {}
        assert not (home / '.gemini/jetski-standalone-oauth-token').exists()
        assert not (home / '.gemini/jetski-standalone-oauth-token-unified').exists()
        assert not (home / '.gemini/antigravity-unified-session').exists()
        if st.outbound_bridge:
            await st.outbound_bridge.close()

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != 'posix', reason='POSIX Linux unified credential & CLI test')
def test_linux_unified_slot_switching_clears_scope_and_links_cli_unified(tmp_path, monkeypatch):
    home = tmp_path / 'linux-home'
    cfg_dir = home / '.config/Antigravity'
    scope_dir = home / '.config/antigravity'
    cfg_dir.mkdir(parents=True)
    scope_dir.mkdir(parents=True)
    (scope_dir / 'credential-user-scope').write_text('u-stale-linux-scope', encoding='utf-8')
    (cfg_dir / 'app_storage.json').write_text(json.dumps({'agy.onboarding.lastLoginUsername': 'old@example.invalid'}), encoding='utf-8')
    cli_bin = home / '.local/bin/agy'
    cli_bin.parent.mkdir(parents=True)
    cli_bin.write_bytes(b'\x7fELF CLITokenFilePath cliFileTokenStorage')

    mgr = ProfileManager(tmp_path / 'data', tmp_path / 'data/profiles')
    monkeypatch.setattr(mgr.history, 'attach', lambda _h: None)
    monkeypatch.setattr(mgr.history, 'sync_native', lambda *a: None)
    spec = mgr.native_runtime.register_installation(dict(
        home=str(home), config_dir=str(cfg_dir), uid=os.getuid(),
        binary='/opt/antigravity/antigravity', display=':1', available=True,
    ))
    mgr.native_runtime.select()

    tok_legacy = _make_token('lin-legacy', 'legacy@example.invalid', unified=False)
    tok_unified = _make_token('lin-unified', 'unified@example.invalid', unified=True)
    p_leg = mgr.create_profile('LinuxLegacy', '', 'legacy@example.invalid')
    p_uni = mgr.create_profile('LinuxUnified', '', 'unified@example.invalid')
    atomic_json(mgr.profile_dir(p_leg['id']) / 'store/jetski-standalone-oauth-token', tok_legacy)
    atomic_json(mgr.profile_dir(p_uni['id']) / 'store/jetski-standalone-oauth-token', tok_unified)

    # Plant stale unified residue on Linux while activating legacy profile
    atomic_json(home / '.gemini/jetski-standalone-oauth-token-unified', tok_unified)
    (home / '.gemini/antigravity-unified-session').write_bytes(b'')
    mgr.native_runtime.associate(p_leg['id'], spec)

    # Even though already bound, activate detects unified residue and cleans it + Linux credential-user-scope!
    assert mgr.native_runtime.activate(p_leg['id']) is True
    assert not (home / '.gemini/antigravity-unified-session').exists()
    assert not (home / '.gemini/jetski-standalone-oauth-token-unified').exists()
    assert (home / '.gemini/jetski-standalone-oauth-token').is_file()
    assert not (scope_dir / 'credential-user-scope').exists()
    assert json.loads((cfg_dir / 'app_storage.json').read_text(encoding='utf-8'))['agy.onboarding.lastLoginUsername'] == 'legacy@example.invalid'

    # Both legacy and unified CLI symlinks point to their matching desktop slots
    legacy_src, legacy_alias = mgr.cli_credentials.paths(spec)
    uni_src, uni_alias = mgr.cli_credentials.unified_paths(spec)
    assert legacy_alias.is_symlink() and legacy_alias.resolve() == legacy_src
    assert uni_alias.is_symlink() and uni_alias.resolve() == uni_src

    # Switching to unified profile populates unified file + flag and removes legacy file
    assert mgr.native_runtime.activate(p_uni['id']) is True
    assert (home / '.gemini/antigravity-unified-session').is_file()
    assert (home / '.gemini/jetski-standalone-oauth-token-unified').is_file()
    assert not (home / '.gemini/jetski-standalone-oauth-token').exists()
    assert json.loads(uni_alias.read_text(encoding='utf-8'))['id_token_email'] == 'unified@example.invalid'


def test_unified_oauth_registration_extraction(tmp_path, monkeypatch):
    monkeypatch.delenv('ANTIGRAVITY_UNIFIED_OAUTH_CLIENT_ID', raising=False)
    monkeypatch.delenv('ANTIGRAVITY_UNIFIED_OAUTH_CLIENT_SECRET', raising=False)
    secret = 'example-unified-test-secret-0123456'
    monkeypatch.setattr(oauth_registration, 'UNIFIED_CLIENT_ID', 'unified-example.apps.googleusercontent.com')
    monkeypatch.setattr(oauth_registration, 'UNIFIED_SECRET_FINGERPRINT', hashlib.sha256(secret.encode()).hexdigest())
    monkeypatch.setattr(oauth_registration, 'UNIFIED_SECRET_LENGTH', len(secret))

    binary = tmp_path / 'resources/bin/language_server'
    binary.parent.mkdir(parents=True)
    payload = oauth_registration.UNIFIED_CLIENT_ID.encode() + b'\0' + secret.encode()
    binary.write_bytes(payload)

    class MockMap:
        def __init__(self, value): self.value = value
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def __getitem__(self, key): return self.value[key]
        def find(self, key, offset=0):
            if key == oauth_registration.UNIFIED_CLIENT_ID.encode():
                return self.value.find(key, offset)
            return self.value.find(secret.encode(), offset)

    monkeypatch.setattr(oauth_registration.mmap, 'mmap', lambda *a, **kw: MockMap(payload))
    oauth_registration._read_registration.cache_clear()
    cfg = {'antigravity_bin': str(tmp_path / 'antigravity')}
    assert oauth_registration.resolve_registration_for_token(cfg, {'unified': True}) == (
        oauth_registration.UNIFIED_CLIENT_ID, secret
    )
    oauth_registration._read_registration.cache_clear()


def test_quota_and_warmup_detect_tos_ban_even_when_quota_summary_returns_200(tmp_path, monkeypatch):
    """Reproduces hanlingxabcn: loadCodeAssist/summary/models return 200, yet generateContent returns 403 TOS_VIOLATION."""
    probe_bodies = []

    async def fake_post_json(client, bridge_url, endpoints, access_token, user_agent, body):
        ep = endpoints[0]
        if 'loadCodeAssist' in ep:
            return 200, {'cloudaicompanionProject': 'aicode-consumers', 'paidTier': {'id': 'g1-pro-tier'}}, ep
        if 'retrieveUserQuotaSummary' in ep:
            return 200, {
                'groups': [{
                    'displayName': 'Gemini Models',
                    'buckets': [{'bucketId': 'gemini-5h', 'window': '5h', 'remainingFraction': 1.0, 'resetTime': ''}],
                }]
            }, ep
        if 'fetchAvailableModels' in ep:
            return 200, {
                'agentModelSorts': [{'groups': [{'modelIds': ['gemini-4-carbon-low']}]}],
                'models': {'gemini-4-carbon-low': {'model': 'gemini-4-carbon-low', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}}},
            }, ep
        if ':generateContent' in ep:
            probe_bodies.append(body)
            return 403, TOS_403_BODY, ep
        return 404, 'not found', ep

    monkeypatch.setattr(quota_service, '_post_json_endpoints', fake_post_json)
    monkeypatch.setattr(quota_service, '_WARMUP_VERIFY_DELAY', 0)

    async def scenario():
        app = create_app(config(tmp_path), supervisor=FakeSupervisor())
        st = app['state']
        prof = st.profiles.create_profile('BannedPro', '', 'banned@gmail.com')
        atomic_json(
            st.profiles.profile_dir(prof['id']) / 'store/jetski-standalone-oauth-token',
            _make_token('rt-banned', 'banned@gmail.com'),
        )
        # Seed a previously "normal" diagnostic to verify quota refresh overwrites it to abnormal!
        st.diagnostics[prof['id']] = {'status': 'normal', 'authorized': True, 'reason': 'old ok'}

        st.request_quota(prof['id'])
        await st.quota_tasks[prof['id']]

        # Zero-token probe sent empty contents[] and caught 403 TOS_VIOLATION!
        assert len(probe_bodies) == 1
        assert probe_bodies[0]['request'] == {'contents': []}
        q = st.quotas[prof['id']]
        assert q['status'] == 'forbidden'
        assert q['forbidden'] is True
        assert q['tos_violation'] is True
        assert q['ban_reason'] == 'TOS_VIOLATION'
        assert q['appeal_url'] == 'https://antigravity.google.com/appeal'
        assert 'TOS_VIOLATION' in q['error']
        assert q['buckets'] == []
        # Diagnostics card automatically synced to abnormal!
        d = st.diagnostics[prof['id']]
        assert d['status'] == 'abnormal' and d['authorized'] is False and d['error_kind'] == 'tos_violation'

        # Warmup on already-forbidden account stays forbidden instead of reverting to status=ready!
        st.request_warmup(prof['id'], group='all', force=True)
        await st.quota_tasks[prof['id']]
        q2 = st.quotas[prof['id']]
        assert q2['status'] == 'forbidden' and q2['forbidden'] is True
        assert q2['last_warmup']['ok'] is False

    asyncio.run(scenario())


def test_warmup_catching_tos_403_marks_account_forbidden_and_stops_immediately(tmp_path, monkeypatch):
    """If quota fetch returned ready before ban, warmup hitting 403 TOS_VIOLATION must flip status to forbidden & sync diagnostics."""
    sent_models = []

    async def fake_post_json(client, bridge_url, endpoints, access_token, user_agent, body):
        ep = endpoints[0]
        if 'loadCodeAssist' in ep:
            return 200, {'cloudaicompanionProject': 'aicode-consumers', 'paidTier': {'id': 'g1-pro-tier'}}, ep
        if 'retrieveUserQuotaSummary' in ep:
            return 200, {
                'groups': [
                    {'displayName': 'Gemini Models', 'buckets': [{'bucketId': 'gemini-5h', 'window': '5h', 'remainingFraction': 1.0, 'resetTime': ''}]},
                    {'displayName': 'Claude and GPT models', 'buckets': [{'bucketId': '3p-5h', 'window': '5h', 'remainingFraction': 1.0, 'resetTime': ''}]},
                ]
            }, ep
        if 'fetchAvailableModels' in ep:
            return 200, {
                'agentModelSorts': [{'groups': [{'modelIds': ['gemini-4-carbon-low', 'claude-sonnet-5-5-low']}]}],
                'models': {
                    'gemini-4-carbon-low': {'model': 'gemini-4-carbon-low', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
                    'claude-sonnet-5-5-low': {'model': 'claude-sonnet-5-5-low', 'recommended': True, 'quotaInfo': {'remainingFraction': 1.0}},
                },
            }, ep
        if ':generateContent' in ep:
            return 400, HEALTHY_EMPTY_CONTENTS_400, ep
        return 404, 'not found', ep

    async def fake_send_warmup(client, bridge_url, access_token, user_agent, project_id, model_id, email):
        sent_models.append(model_id)
        return {
            'model': model_id,
            'ok': False,
            'status': 403,
            'message': '账号已被 Google 停用（违反服务条款 TOS_VIOLATION，403）',
            'error_kind': 'tos_violation',
            'reason_code': 'TOS_VIOLATION',
            'appeal_url': 'https://antigravity.google.com/appeal',
            'duration_ms': 100,
        }

    monkeypatch.setattr(quota_service, '_post_json_endpoints', fake_post_json)
    monkeypatch.setattr(quota_service, '_send_single_warmup', fake_send_warmup)
    monkeypatch.setattr(quota_service, '_WARMUP_VERIFY_DELAY', 0)

    async def scenario():
        app = create_app(config(tmp_path), supervisor=FakeSupervisor())
        st = app['state']
        prof = st.profiles.create_profile('NewlyBanned', '', 'newlybanned@gmail.com')
        atomic_json(
            st.profiles.profile_dir(prof['id']) / 'store/jetski-standalone-oauth-token',
            _make_token('rt-newban', 'newlybanned@gmail.com'),
        )
        # Fresh ready cache (simulates ban happening right after quota fetch)
        st.quotas[prof['id']] = {
            'status': 'ready',
            'tier': 'PRO',
            'raw_tier': 'g1-pro-tier',
            'project_id': 'aicode-consumers',
            'fetched_at': datetime.datetime.now(datetime.timezone.utc).timestamp(),
            'buckets': [{'id': 'gemini-5h', 'group': 'gemini', 'window': '5h', 'percentage': 100, 'cycle_active': False, 'needs_warmup': True}],
            'models': [],
            'warmup_models': {'gemini': 'gemini-4-carbon-low', 'claude': 'claude-sonnet-5-5-low'},
            'warmup_candidates': {'gemini': ['gemini-4-carbon-low'], 'claude': ['claude-sonnet-5-5-low']},
            'forbidden': False,
            'validation_required': False,
            'error': '',
        }
        st.request_warmup(prof['id'], group='all', force=True)
        await st.quota_tasks[prof['id']]

        # Stopped after first 403 TOS_VIOLATION without wasting a second request on Claude!
        assert sent_models == ['gemini-4-carbon-low']
        q = st.quotas[prof['id']]
        assert q['status'] == 'forbidden' and q['forbidden'] is True and q['tos_violation'] is True
        assert q['buckets'] == []
        assert st.diagnostics[prof['id']]['status'] == 'abnormal'
        assert st.diagnostics[prof['id']]['error_kind'] == 'tos_violation'

    asyncio.run(scenario())


def test_diagnostics_windows_and_linux_both_catch_tos_violation_and_allow_healthy_400(tmp_path, monkeypatch):
    """Verify both Windows windowless probe and Linux/active engine detection catch TOS 403 and pass healthy 400."""
    class FakeResp:
        def __init__(self, status, body):
            self.status = status
            self._body = body
        async def json(self, content_type=None):
            return json.loads(self._body)
        async def text(self):
            return self._body
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    mode = ['banned']

    class FakeSession:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def post(self, url, **kw):
            if 'oauth2.googleapis.com/token' in url:
                return FakeResp(200, json.dumps({'access_token': 'fresh-at', 'expires_in': 3600}))
            if 'loadCodeAssist' in url:
                return FakeResp(200, json.dumps({'cloudaicompanionProject': 'aicode-consumers', 'paidTier': {'id': 'g1-pro-tier'}}))
            if ':generateContent' in url:
                assert kw['json']['request'] == {'contents': []}
                if mode[0] == 'banned':
                    return FakeResp(403, TOS_403_BODY)
                return FakeResp(400, HEALTHY_EMPTY_CONTENTS_400)
            return FakeResp(404, '{}')
        def get(self, url, **kw):
            if 'userinfo' in url:
                return FakeResp(200, json.dumps({'email': 'check@gmail.com'}))
            return FakeResp(404, '{}')

    monkeypatch.setattr(diagnostics.aiohttp, 'ClientSession', FakeSession)
    monkeypatch.setattr(diagnostics, 'resolve_registration', lambda _cfg: ('cid', 'csec'))

    async def scenario():
        app = create_app(config(tmp_path), supervisor=FakeSupervisor(port=45111))
        st = app['state']
        prof = st.profiles.create_profile('CheckAcc', '', 'check@gmail.com')
        atomic_json(
            st.profiles.profile_dir(prof['id']) / 'store/jetski-standalone-oauth-token',
            _make_token('rt-check', 'check@gmail.com'),
        )

        # 1) Windows windowless probe: TOS-banned -> authorized=False, error_kind=tos_violation!
        mode[0] = 'banned'
        res_win_ban = await diagnostics._probe_inactive_windows_oauth(st, prof['id'], None, lambda _p: None)
        assert res_win_ban['authorized'] is False
        assert res_win_ban['error_kind'] == 'tos_violation'
        assert 'TOS_VIOLATION' in res_win_ban['reason']

        # 2) Windows windowless probe: healthy (HTTP 400 on empty contents[]) -> authorized=True!
        mode[0] = 'healthy'
        res_win_ok = await diagnostics._probe_inactive_windows_oauth(st, prof['id'], None, lambda _p: None)
        assert res_win_ok['authorized'] is True
        assert res_win_ok['error_kind'] == 'ok'

        # 3) Active / Linux detection: language_server GetAuthStatus returns valid=true,
        #    but supplementary zero-token entitlement probe catches 403 TOS_VIOLATION!
        st.active = prof['id']
        monkeypatch.setattr(diagnostics, 'auth_status', lambda *a, **kw: asyncio.sleep(0, result=dict(
            authorized=True, token_present=True, error_kind='ok', reason='ok'
        )))
        monkeypatch.setattr(diagnostics, 'probe_profile_entitlement', lambda *a, **kw: asyncio.sleep(0, result=dict(
            checked=True, allowed=False, kind='tos_violation', forbidden=True,
            tos_violation=True, validation_required=False, reason_code='TOS_VIOLATION',
            appeal_url='https://antigravity.google.com/appeal',
            message='账号已被 Google 停用（违反服务条款 TOS_VIOLATION，403）',
        )))
        await diagnostics.run_detection(st, prof['id'])
        assert st.diagnostics[prof['id']]['status'] == 'abnormal'
        assert st.diagnostics[prof['id']]['authorized'] is False
        assert st.diagnostics[prof['id']]['error_kind'] == 'tos_violation'
        assert st.quotas[prof['id']]['status'] == 'forbidden'
        assert st.quotas[prof['id']]['forbidden'] is True

    asyncio.run(scenario())


def test_auth_probe_recognizes_tos_violation_and_verification_required():
    async def scenario():
        auth_payload = [dict(hasValidAuth=False, tosViolation={})]

        async def backend(request):
            if request.path == '/':
                return aiohttp.web.Response(text='{"csrfToken":"tok"}')
            if request.path.endswith('HasAuthToken'):
                return aiohttp.web.json_response(dict(hasToken=True))
            return aiohttp.web.json_response(dict(authResult=auth_payload[0]))

        srv = aiohttp.web.Application()
        srv.router.add_route('*', '/{tail:.*}', backend)
        runner, port = await start(srv)
        try:
            async with aiohttp.ClientSession() as client:
                fake_st = SimpleNamespace(
                    cfg=dict(backend_scheme='http', auth_probe_timeout=5),
                    supervisor=SimpleNamespace(active_port=port),
                    active='p1', busy=False, http=client,
                )
                r_tos = await auth_probe.auth_status(fake_st, force=True)
                assert r_tos['authorized'] is False
                assert r_tos['error_kind'] == 'tos_violation'
                assert 'TOS_VIOLATION' in r_tos['reason']

                auth_payload[0] = dict(hasValidAuth=False, verificationRequired={})
                r_ver = await auth_probe.auth_status(fake_st, force=True)
                assert r_ver['authorized'] is False
                assert r_ver['error_kind'] == 'validation_required'
                assert '安全验证' in r_ver['reason']
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
