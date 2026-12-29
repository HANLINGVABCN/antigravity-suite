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

from account_storage import archive_bytes, working_file, write_bytes
from auth_probe import auth_status
from oauth_registration import resolve_registration
from outbound_proxy import open_request_proxy
from process_supervisor import ProcessSupervisor

IS_WINDOWS = sys.platform == 'win32'


def _sanitize_diag_error(exc):
    detail = str(exc or '').strip() or type(exc).__name__
    detail = re.sub(r'://[^/\s@]+@', '://***@', detail)
    return detail[:140]


async def _probe_inactive_windows_oauth(state, p_id, proxy_target, progress):
    """Windowless OAuth refresh probe on Windows so inactive checks never flash an Electron window."""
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
    client_id, client_secret = await asyncio.to_thread(resolve_registration, state.cfg)
    params = dict(client_id=client_id, refresh_token=refresh, grant_type='refresh_token')
    if client_secret:
        params['client_secret'] = client_secret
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
            write_bytes(working_file(home), archive_bytes(state.profiles, p_id))
            temporary = ProcessSupervisor(state.cfg['antigravity_bin'], state.cfg['display_num'], runtime_home=home)
            temporary.is_restarting = True
            from outbound_proxy import OutboundProxy
            bridge = await OutboundProxy(proxy, data_dir=getattr(state, 'data', None), config=getattr(state, 'cfg', None)).__aenter__()
            await asyncio.to_thread(temporary.start_antigravity, bridge.url)
            context = SimpleNamespace(cfg=state.cfg, supervisor=temporary, http=state.http, active=p_id, busy=False)
            result = await auth_status(context, force=True, progress=progress)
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
                metadata = state.profiles.installed_token(working_file(isolated.name)) if isolated else None
                if metadata and state.profiles.account_matches(p_id, metadata):
                    async with state.lock:
                        if state.profiles.get_profile(p_id):
                            write_bytes(state.profiles.profile_dir(p_id) / 'store/jetski-standalone-oauth-token',
                                        working_file(isolated.name).read_bytes())
            if bridge:
                await bridge.close()
            if isolated:
                isolated.cleanup()
