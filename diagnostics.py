import asyncio
import datetime
import json
import logging
import re
import sys
import time
import tempfile
from pathlib import Path
from types import SimpleNamespace

import aiohttp

from account_storage import (
    archive_bytes,
    parse_token_bytes,
    read_working_bytes,
    working_file,
    write_bytes,
    write_working_bytes,
)
from auth_probe import auth_status
from oauth_registration import resolve_registration, resolve_unified_registration
from outbound_proxy import open_request_proxy
from process_supervisor import ProcessSupervisor
from quota_service import (
    FALLBACK_WARMUP_MODELS,
    _resolve_project_and_tier,
    probe_account_entitlement,
    probe_profile_entitlement,
    resolve_account_fingerprint,
    resolve_hub_user_agent,
    save_quota_cache,
)

IS_WINDOWS = sys.platform == 'win32'


def _sanitize_diag_error(exc):
    detail = str(exc or '').strip() or type(exc).__name__
    detail = re.sub(r'://[^/\s@]+@', '://***@', detail)
    return detail[:140]


def _sync_quota_from_detection(state, p_id, result):
    """Keep cached quota state consistent when detection confirms an account-level 403 ban/challenge."""
    quotas = getattr(state, 'quotas', None)
    if not isinstance(quotas, dict):
        return
    kind = result.get('error_kind')
    if kind in ('tos_violation', 'validation_required', 'forbidden'):
        prev = dict(quotas.get(p_id) or {})
        prev.update({
            'status': 'forbidden',
            'tier': prev.get('tier') or 'FREE',
            'raw_tier': prev.get('raw_tier') or '',
            'project_id': prev.get('project_id') or '',
            'fetched_at': time.time(),
            'buckets': [],
            'models': [],
            'warmup_models': {},
            'warmup_candidates': {},
            'forbidden': True,
            'tos_violation': kind == 'tos_violation',
            'validation_required': kind == 'validation_required',
            'ban_reason': result.get('ban_reason') or ('TOS_VIOLATION' if kind == 'tos_violation' else 'VALIDATION_REQUIRED' if kind == 'validation_required' else 'PERMISSION_DENIED'),
            'appeal_url': result.get('appeal_url') or '',
            'error': result.get('reason') or '账号受限或已被停用（403）',
        })
        quotas[p_id] = prev
        if getattr(state, 'data', None):
            try:
                save_quota_cache(state.data, quotas)
            except OSError:
                pass


async def _probe_entitlement_after_auth(state, p_id, proxy_target, progress=None):
    """Supplementary zero-token TOS/ban check after native engine auth_status returns valid=true.

    Native language_server GetAuthStatus returns hasValidAuth=true right after startup even for
    TOS-banned accounts because loadCodeAssist/fetchAvailableModels still return HTTP 200; only
    an inference gate check (generateContent with empty contents[]) surfaces 403 TOS_VIOLATION.
    """
    if progress:
        progress(dict(stage='entitlement', reason='正在零消耗校验 Google 推理与封禁状态（不消耗配额）'))
    try:
        return await probe_profile_entitlement(state, p_id, proxy_target=proxy_target)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.debug('档案 %s 补充推理资格校验跳过：%s', p_id, _sanitize_diag_error(exc))
        return None


def _apply_entitlement_to_result(result, entitlement):
    if not isinstance(entitlement, dict):
        return result
    if entitlement.get('forbidden'):
        updated = dict(result)
        updated.update(
            authorized=False,
            token_present=True,
            error_kind=entitlement.get('kind') or 'forbidden',
            reason=entitlement.get('message') or '账号受限或已被停用（403）',
            tos_violation=bool(entitlement.get('tos_violation')),
            validation_required=bool(entitlement.get('validation_required')),
            ban_reason=entitlement.get('reason_code') or '',
            appeal_url=entitlement.get('appeal_url') or entitlement.get('validation_url') or '',
        )
        return updated
    if entitlement.get('allowed') is True and result.get('authorized'):
        updated = dict(result)
        updated['reason'] = '本次检测通过：Google 登录、账号权限与推理资格均正常'
        return updated
    return result


async def _probe_inactive_windows_oauth(state, p_id, proxy_target, progress):
    """Windowless OAuth refresh + zero-token Cloud Code TOS probe on Windows."""
    raw = archive_bytes(state.profiles, p_id)
    if not raw:
        return dict(authorized=False, token_present=False, error_kind='no_token',
                    reason='该配置尚未保存登录凭据；请点击“登录 Google 账号”或切换启动后登录')
    try:
        stored = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return dict(authorized=False, token_present=False, error_kind='invalid_token',
                    reason='已保存的登录凭据格式无效，请重新授权')
    refresh = (stored.get('token') or {}).get('refresh_token')
    if not isinstance(refresh, str) or not refresh:
        return dict(authorized=False, token_present=False, error_kind='no_token',
                    reason='该配置缺少可续期的刷新令牌，请重新授权')
    progress(dict(stage='auth', reason='正在通过无窗 OAuth 探活验证凭据（不弹出桌面窗口）'))
    if stored.get('unified'):
        client_id, client_secret = await asyncio.to_thread(resolve_unified_registration, state.cfg)
    else:
        client_id, client_secret = await asyncio.to_thread(resolve_registration, state.cfg)
    params = dict(client_id=client_id, refresh_token=refresh, grant_type='refresh_token')
    if client_secret:
        params['client_secret'] = client_secret
    user_agent = await asyncio.to_thread(resolve_hub_user_agent, state.cfg)
    entitlement = None
    async with open_request_proxy(state, proxy_target, allow_system_proxy=True) as (bridge_url, used_proxy_kind), aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=25, sock_connect=15), trust_env=False
    ) as client:
        try:
            async with client.post('https://oauth2.googleapis.com/token', data=params, proxy=bridge_url) as resp:
                payload = await resp.json(content_type=None)
                if resp.status != 200 or not isinstance(payload, dict) or not payload.get('access_token'):
                    err = str(payload.get('error_description') or payload.get('error') or resp.status) if isinstance(payload, dict) else str(resp.status)
                    return dict(authorized=False, token_present=True, error_kind='oauth_error',
                                reason='凭据刷新失败（' + err + '），可能已失效或需重新授权')
            access_token = payload['access_token']
            async with client.get('https://www.googleapis.com/oauth2/v2/userinfo',
                                  headers={'Authorization': 'Bearer ' + access_token}, proxy=bridge_url) as resp:
                if resp.status != 200:
                    return dict(authorized=False, token_present=True, error_kind='userinfo_error',
                                reason='Google 用户信息接口验证失败（HTTP ' + str(resp.status) + '）')
                user = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            detail = _sanitize_diag_error(exc)
            hint = '请检查绑定的代理节点状态' if used_proxy_kind == 'bound' else '请检查网络、开启系统代理或为该档案绑定代理节点'
            return dict(authorized=False, token_present=True, error_kind='network_error',
                        reason=f'OAuth 探活连接失败（{detail}），{hint}')

        email = str(user.get('email') or stored.get('id_token_email') or '').strip()
        progress(dict(stage='entitlement', reason='正在零消耗校验 Google 推理与封禁状态（不消耗配额）'))
        try:
            _, ide_type = resolve_account_fingerprint(email)
            cached = state.quotas.get(p_id) if isinstance(getattr(state, 'quotas', None), dict) else None
            cached_proj = (cached or {}).get('project_id') or None
            project_id = cached_proj
            if not project_id:
                project_id, _, _ = await _resolve_project_and_tier(
                    client, bridge_url, access_token, user_agent, ide_type, fallback_project=None
                )
            probe_model = ((cached or {}).get('warmup_models') or {}).get('gemini') or FALLBACK_WARMUP_MODELS['gemini']
            entitlement = await probe_account_entitlement(
                client, bridge_url, access_token, user_agent, project_id, email, model_id=probe_model
            )
        except Exception as exc:
            logging.debug('档案 %s 无窗推理资格校验跳过：%s', p_id, _sanitize_diag_error(exc))
            entitlement = None

    expires_in = int(payload.get('expires_in', 3599))
    expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=expires_in)
    stored.setdefault('token', {})['access_token'] = access_token
    stored['token']['expiry'] = expiry.isoformat().replace('+00:00', 'Z')
    stored['token']['expires_in'] = expires_in
    if user.get('email'):
        stored['id_token_email'] = user['email']
    async with state.lock:
        if state.profiles.get_profile(p_id):
            write_bytes(state.profiles.profile_dir(p_id) / 'store/jetski-standalone-oauth-token',
                        json.dumps(stored, ensure_ascii=False, indent=2).encode('utf-8'))
            if user.get('email') and state.profiles.get_profile(p_id).get('email') != user['email']:
                state.profiles.update_profile(p_id, email=user['email'])

    if isinstance(entitlement, dict) and entitlement.get('forbidden'):
        return dict(
            authorized=False,
            token_present=True,
            error_kind=entitlement.get('kind') or 'forbidden',
            reason=entitlement.get('message') or '账号受限或已被停用（403）',
            tos_violation=bool(entitlement.get('tos_violation')),
            validation_required=bool(entitlement.get('validation_required')),
            ban_reason=entitlement.get('reason_code') or '',
            appeal_url=entitlement.get('appeal_url') or entitlement.get('validation_url') or '',
        )
    if isinstance(entitlement, dict) and entitlement.get('allowed') is True:
        return dict(authorized=True, token_present=True, error_kind='ok',
                    reason='OAuth 凭据与 Google 推理资格验证正常（Windows 无窗探活）')
    return dict(authorized=True, token_present=True, error_kind='ok',
                reason='OAuth 凭据刷新与账号验证正常（Windows 无窗探活）')


async def run_detection(state, p_id):
    started = time.time()
    def progress(value):
        state.diagnostics[p_id] = dict(status='checking', started_at=started, checked_at=None, **value)
    progress(dict(stage='queue', reason='等待检测；配置已经保存'))
    det_lock = getattr(state, 'detection_lock', None) or state.lock
    async with det_lock:
        profile = state.profiles.get_profile(p_id)
        if not profile:
            return
        proxy = state.proxy_target(profile) if hasattr(state, 'proxy_target') else state.proxy_url(profile)
        proxy_result = None
        if proxy:
            progress(dict(stage='proxy', reason='正在检查代理节点；配置已经保存'))
            existing = getattr(state, 'outbound_bridge', None)
            existing_url = getattr(state, 'engine_proxy_url', None)
            reuse_url = (
                existing_url
                if isinstance(proxy, dict)
                and proxy.get('signature')
                and existing is not None
                and existing_url
                and getattr(existing, 'signature', '') == proxy.get('signature')
                and existing.is_alive()
                else None
            )
            if reuse_url and hasattr(state.proxies, 'test_proxy_via_url'):
                proxy_result = await asyncio.to_thread(state.proxies.test_proxy_via_url, reuse_url)
            else:
                proxy_result = await asyncio.to_thread(state.proxies.test_proxy, profile['proxy_id'])
            if not proxy_result.get('ok'):
                err_detail = str(proxy_result.get('error') or '').strip()
                suffix = f'（{err_detail[:120]}）' if err_detail else ''
                state.diagnostics[p_id] = dict(status='abnormal', severity='error', authorized=False,
                    reason=f'代理节点检测失败{suffix}；请检查节点配置或出口网络后重试', checked_at=time.time())
                return

        if p_id == state.active and state.supervisor.active_port:
            try:
                result = await auth_status(state, force=True, progress=progress)
                if result.get('authorized'):
                    entitlement = await _probe_entitlement_after_auth(state, p_id, proxy, progress=progress)
                    result = _apply_entitlement_to_result(result, entitlement)
                _sync_quota_from_detection(state, p_id, result)
                state.diagnostics[p_id] = dict(result, status='normal' if result['authorized'] else 'abnormal',
                    severity='success' if result['authorized'] else 'error', checked_at=time.time(),
                    proxy_ip=proxy_result.get('ip') if proxy_result else None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning('档案 %s 活跃检测异常: %s', p_id, _sanitize_diag_error(exc))
                state.diagnostics[p_id] = dict(status='abnormal', severity='error', authorized=False,
                    reason=f'检测引擎或凭据读取异常（{_sanitize_diag_error(exc)}）；请检查运行日志和代理', checked_at=time.time())
            return

        if IS_WINDOWS and not state.cfg.get('windows_windowed_detection'):
            try:
                result = await _probe_inactive_windows_oauth(state, p_id, proxy, progress)
                _sync_quota_from_detection(state, p_id, result)
                state.diagnostics[p_id] = dict(result, status='normal' if result['authorized'] else 'abnormal',
                    severity='success' if result['authorized'] else 'error', checked_at=time.time(),
                    proxy_ip=proxy_result.get('ip') if proxy_result else None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning('档案 %s Windows 无窗探活异常: %s', p_id, _sanitize_diag_error(exc))
                state.diagnostics[p_id] = dict(status='abnormal', severity='error', authorized=False,
                    reason=f'OAuth 无窗探活失败（{_sanitize_diag_error(exc)}）；请检查代理或重新授权后重试', checked_at=time.time())
            return

        temporary = None
        bridge = None
        isolated = None
        try:
            progress(dict(stage='starting', reason='正在准备配置并启动检测引擎；配置已经保存'))
            if not state.supervisor.installed():
                state.diagnostics[p_id] = dict(status='abnormal', severity='warning', authorized=False,
                    reason='可能是尚未安装可用的反重力本体，暂时不能完成原生账号检测；凭据仍已保存', checked_at=time.time())
                return
            isolated = tempfile.TemporaryDirectory(dir=state.data, prefix='.account-check-')
            home = Path(isolated.name)
            write_working_bytes(home, archive_bytes(state.profiles, p_id))
            temporary = ProcessSupervisor(state.cfg['antigravity_bin'], state.cfg['display_num'], runtime_home=home)
            temporary.is_restarting = True
            from outbound_proxy import OutboundProxy
            bridge = await OutboundProxy(proxy, data_dir=getattr(state, 'data', None), config=getattr(state, 'cfg', None)).__aenter__()
            await asyncio.to_thread(temporary.start_antigravity, bridge.url)
            context = SimpleNamespace(cfg=state.cfg, supervisor=temporary, http=state.http, active=p_id, busy=False)
            result = await auth_status(context, force=True, progress=progress)
            if result.get('authorized'):
                entitlement = await _probe_entitlement_after_auth(state, p_id, proxy, progress=progress)
                result = _apply_entitlement_to_result(result, entitlement)
            _sync_quota_from_detection(state, p_id, result)
            state.diagnostics[p_id] = dict(result, status='normal' if result['authorized'] else 'abnormal',
                severity='success' if result['authorized'] else 'error', checked_at=time.time(),
                proxy_ip=proxy_result.get('ip') if proxy_result else None)
        except asyncio.CancelledError:
            raise
        except Exception:
            state.diagnostics[p_id] = dict(status='abnormal', severity='error', authorized=False,
                reason='可能是引擎启动失败、凭据异常或网络连接问题；请检查运行日志和代理', checked_at=time.time())
        finally:
            if temporary:
                temporary._running = False
                await asyncio.to_thread(temporary.close)
                raw_after = read_working_bytes(isolated.name) if isolated else None
                metadata = parse_token_bytes(raw_after) if raw_after else None
                if metadata and state.profiles.account_matches(p_id, metadata):
                    async with state.lock:
                        if state.profiles.get_profile(p_id):
                            write_bytes(state.profiles.profile_dir(p_id) / 'store/jetski-standalone-oauth-token', raw_after)
            if bridge:
                await bridge.close()
            if isolated:
                isolated.cleanup()
