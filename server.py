import asyncio
import base64
import copy
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from config import DATA_DIR, RESOURCE_DIR, SUITE_DIR, atomic_json, check_password, hash_password, load_config, save_config
from core_installer import CoreInstaller
from gateway import proxy
from platform_support.fs import ensure_private_dir
from platform_support.win32 import detect_tun_interfaces, focus_process_window, win_memory_info
from process_supervisor import ProcessSupervisor
from profile_manager import ProfileManager
from proxy_manager import ProxyManager
from privacy import privacy_guard

IS_WINDOWS = sys.platform == 'win32'
LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def is_local_mode(cfg):
    return bool(cfg.get('local_mode')) and cfg.get('listen_host', '127.0.0.1') in LOOPBACK_HOSTS


def client_ip(request, cfg):
    remote = request.remote or 'unknown'
    if cfg.get('trusted_proxy') and remote in ('127.0.0.1', '::1'):
        real = request.headers.get('X-Real-IP', '').strip()
        if real:
            return real
        forwarded = request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
        if forwarded:
            return forwarded
    return remote


def _session_cookie_matches(expected, supplied):
    if expected is None and supplied is None:
        return True
    if not isinstance(expected, str) or not isinstance(supplied, str):
        return False
    return hmac.compare_digest(expected, supplied)


def _host_without_port(host_header):
    raw = (host_header or '').strip().lower()
    if raw.startswith('[') and ']' in raw:
        return raw[1:raw.index(']')]
    return raw.split(':', 1)[0]

class SuiteState:
    def __init__(self,cfg,profile_mgr=None,supervisor=None):
        self.cfg=cfg; self.static=RESOURCE_DIR/'static'; self.data=Path(cfg.get('data_dir',DATA_DIR))
        self.cfg['data_dir']=str(self.data)
        self.cfg.setdefault('core_directory',str(self.data/'core'))
        self.profiles=profile_mgr or ProfileManager(self.data,cfg['profiles_dir'],cfg['runtime_home'])
        self.proxies=ProxyManager(self.data,config=cfg)
        self._singbox_lock=asyncio.Lock()
        self.supervisor=supervisor or ProcessSupervisor(
            cfg['antigravity_bin'], cfg['display_num'],
            runtime_home=cfg['runtime_home'], data_dir=self.data,
            extra_args=cfg.get('antigravity_extra_args'),
        )
        self.installer=CoreInstaller(cfg,self.supervisor)
        self.active=cfg.get('active_profile_id'); self.loaded=None; self.busy=False; self.last_error=''
        self.lock=asyncio.Lock(); self.pending_oauth={}; self.login_attempts={}; self.http=None
        self.launch_task=None; self.starting_profile_id=None; self.diagnostics={}; self.detection_tasks={}
        from quota_service import load_quota_cache
        self.quotas=load_quota_cache(self.data); self.quota_tasks={}
        self.last_third_party_backup=None
        self.outbound_bridge=None; self.engine_proxy_url=None
        self.last_switch=0
        self._last_enforce_at=0
        self.on_notify=None
        self.on_window_action=None
        self.on_app_exit=None
        self.preserve_antigravity_on_exit=False
        self.pending_imports={}
        self.auth_lock=asyncio.Lock();self.pending_mfa={};self.security_attempts={}
        self.password_semaphore=asyncio.Semaphore(2);self.detection_lock=asyncio.Lock()
        self.revoked_sessions={}
        self.protected_connections=set()
        self.discovery_enabled=cfg.get('discover_existing',supervisor is None)
        self.discovered=dict(binary=None,installations=[],configurations=[])
        self.discovery_task=None;self.discovery_running=False
        self.initial_import_pending=False;self.native_requires_restart=False;self.native_runtime_proxy_id=None
        from login_sessions import LoginSessions
        self.sessions=LoginSessions(self.data)
        self.exit_task=None;self.exit_state=dict(phase='idle',message='')
        self.opening_login=False
        self.login_environment_open=False
        self._runtime_running=None;self._runtime_identity=None;self._runtime_exit_sequence=0;self._runtime_generation=0
        from native_control import NativeControl
        from session_operations import SessionOperations
        self.native_controls=NativeControl(self);self.session_ops=SessionOperations(self)
        from suite_updater import SuiteUpdater
        self.updater=SuiteUpdater(self)
        from service_restart import ServiceRestart
        self.service_restart=ServiceRestart(self)
    def is_local_mode(self):
        return is_local_mode(self.cfg)

    def bump_runtime_generation(self):
        self._runtime_generation += 1

    def revoke_session(self, token):
        if not isinstance(token, str) or not token:
            return
        now = time.time()
        self.revoked_sessions = {k: exp for k, exp in self.revoked_sessions.items() if exp > now}
        digest = hashlib.sha256(token.encode()).hexdigest()
        self.revoked_sessions[digest] = now + 31 * 86400

    async def refresh_existing(self, import_logins=False):
        if not self.discovery_enabled:return
        from discovery import discover
        async with self.lock:
            found=await asyncio.to_thread(discover,self.cfg)
            self.discovered=found
            if found['binary']:
                changed=self.cfg.get('installation_directory')!=str(Path(found['binary']).parent) or self.cfg.get('antigravity_bin')!=found['binary']
                self.cfg['installation_directory']=str(Path(found['binary']).parent)
                self.cfg['antigravity_bin']=found['binary'];self.supervisor.antigravity_bin=found['binary']
                if changed:self.persist()
            self.profiles.native_runtime.refresh_installations(found['configurations'])
            for spec in self.profiles.native_runtime.installations:
                if spec.get('available'):
                    self.native_controls.publish(spec)
                    try:await asyncio.to_thread(self.profiles.cli_credentials.ensure,spec)
                    except (OSError,ValueError) as error:self.last_error=str(error)
            if import_logins:self.initial_import_pending=True
            if self.initial_import_pending and not self.updater.busy() and not self.service_restart.busy():
                imported=await asyncio.to_thread(self.profiles.import_installed_accounts_once,self.cfg.get('machine_name'))
                self.initial_import_pending=False
                if not self.active and imported:
                    self.active=imported[0];self.persist()
                for identifier in imported:
                    if identifier!=self.active:self.request_detection(identifier)
            await self.observe_runtime()
            await self.sync_native_login()

    async def observe_runtime(self):
        if self.busy or self.starting_profile_id or self.opening_login or self.updater.busy():return
        if self.installer.task and not self.installer.task.done():return
        if hasattr(self.supervisor,'refresh_runtime'):
            if self.profiles.get_profile(self.active):self.bind_engine_home(self.active)
            else:
                spec=self.session_ops.runtime()
                if spec and hasattr(self.supervisor,'configure_native'):self.supervisor.configure_native(spec)
            await asyncio.to_thread(self.supervisor.refresh_runtime)
        process=self.supervisor.process
        running=bool(process and process.poll() is None)
        identity=(getattr(process,'pid',id(process)),getattr(process,'identity',None)) if running else None
        exits=getattr(self.supervisor,'exit_sequence',0)
        changed=False
        if running:
            if self.cfg.get('engine_stopped'):
                self.cfg['engine_stopped']=False;changed=True
            if identity!=self._runtime_identity:
                if self._runtime_identity is not None:
                    self.bump_runtime_generation()
                self._auth_cache=None
                profile=self.profiles.get_profile(self.active)
                if hasattr(self.supervisor,'current_proxy_url'):
                    observed_proxy=self.supervisor.current_proxy_url
                    self.native_runtime_proxy_id=(profile.get('proxy_id') or None) if profile and observed_proxy and observed_proxy==self.engine_proxy_url else None
                self.native_requires_restart=bool(profile and (profile.get('proxy_id') or None)!=self.native_runtime_proxy_id)
            if self.active:self.loaded=self.active
            if self.cfg.get('native_logged_out'):self.login_environment_open=True
            if (IS_WINDOWS and self.cfg.get('enforce_managed_launch') and self.native_requires_restart
                    and self.active and not self.cfg.get('native_logged_out')
                    and time.monotonic()-self._last_enforce_at>8):
                active_prof = self.profiles.get_profile(self.active)
                bound_proxy_id = active_prof.get('proxy_id') if active_prof else None
                can_relaunch = bool(
                    active_prof
                    and bound_proxy_id
                    and self.proxies.get_proxy(bound_proxy_id)
                    and (not hasattr(self.supervisor, 'installed') or self.supervisor.installed())
                )
                if can_relaunch:
                    self._last_enforce_at=time.monotonic()
                    logging.warning('检测到未携带绑定代理的 Antigravity 直连实例，正在自动拦截并通过绑定代理重启')
                    if callable(self.on_notify):
                        try:self.on_notify('Antigravity Suite 代理守护','已拦截直连启动，正在通过绑定代理重新启动 Antigravity')
                        except Exception:pass
                    try:self.request_start(self.active,restart=True,bypass_cooldown=True)
                    except ValueError:pass
        elif self._runtime_running is True or exits>self._runtime_exit_sequence:
            self.bump_runtime_generation()
            self.cfg['engine_stopped']=True;self.login_environment_open=False;self._auth_cache=None
            self.native_requires_restart=False;changed=True
        self._runtime_running=running;self._runtime_identity=identity;self._runtime_exit_sequence=exits
        if changed:self.persist()

    async def refresh_runtime_status(self):
        if self.lock.locked():return
        async with self.lock:await self.observe_runtime()

    async def initialize_account_layout(self):
        spec=self.session_ops.runtime(create=True)
        if not self.profiles.native_runtime.selected:self.profiles.native_runtime.selected=spec
        marker=self.data/'account-layout-v2.json'
        pending_recovery=any((p/'journal.json').is_file() for p in self.profiles.history.root.parent.glob('.history-transfer-*'))
        if marker.is_file() and not pending_recovery:
            self.profiles.history.use_native(Path(spec['native_home'])/'.gemini/antigravity');return
        async with self.lock:
            running=bool(self.supervisor.process and self.supervisor.process.poll() is None)
            self.busy=True;self.supervisor.is_restarting=True
            try:
                await asyncio.to_thread(self.profiles.cli_credentials.stop,spec)
                await asyncio.to_thread(self.supervisor.stop_antigravity)
                self.bump_runtime_generation()
                await asyncio.to_thread(self.profiles.migrate_account_layout_once,spec)
                if running and self.profiles.get_profile(self.active):
                    self.bind_engine_home(self.active)
                    await self.prepare_engine_proxy(self.profiles.get_profile(self.active))
                    await asyncio.to_thread(self.supervisor.start_antigravity,self.engine_proxy_url)
                    self.bump_runtime_generation()
            finally:self.busy=False;self.supervisor.is_restarting=False

    async def import_account(self,path,include_proxy=False,include_history=False,history_mode='merge'):
        await self.ensure_switch_allowed()
        if self.sessions.in_progress():raise ValueError('请先完成或取消当前登录，再导入')
        was_running=bool(self.supervisor.process and self.supervisor.process.poll() is None)
        if include_history:
            spec=self.session_ops.runtime()
            if spec:await asyncio.to_thread(self.profiles.cli_credentials.stop,spec)
            await self.stop_and_save()
            self.busy=True;self.supervisor.is_restarting=True
        try:
            return await asyncio.to_thread(self.profiles.import_profile,path,self.proxies,include_proxy,include_history,history_mode)
        finally:
            if include_history:
                try:
                    if was_running:
                        await asyncio.to_thread(self.supervisor.start_antigravity,self.engine_proxy_url)
                        self.bump_runtime_generation()
                finally:self.busy=False;self.supervisor.is_restarting=False

    async def sync_native_login(self, force=False, allow_manual=False):
        if (not self.discovery_enabled and not allow_manual) or self.updater.busy() or self.service_restart.busy():return
        observed=self.profiles.native_runtime.observe_login(force,self.sessions.state.get('working'))
        if not observed:return
        native=observed['native'];token=observed['token']
        if not token:
            if self.active is not None or not self.cfg.get('native_logged_out'):
                self.active=None;self.loaded=None;self.native_requires_restart=False
                self.profiles.native_runtime.detach()
                self.sessions.exited(native)
                self.cfg['native_logged_out']=True;self.persist()
            return
        active=self.profiles.get_profile(self.active)
        matches=bool(active and self.profiles.account_matches(active['id'],token))
        pending=self.sessions.state.get('pending')
        if pending and not pending.get('confirmed') and time.time()-pending['started_at']<=1800:return
        explicit=bool(pending and pending.get('confirmed') and pending.get('valid_auth'))
        reassociated_saved=None
        if not matches and not explicit and not self.sessions.state.get('waiting'):
            reassociated_saved=self.profiles.find_saved_account_by_fingerprint(token,preferred_id=self.active)
        if reassociated_saved is not None:
            event=None
            profile=reassociated_saved
        else:
            event=self.sessions.new_login(token,self.active,matches)
            profile=next((p for p in self.profiles.profiles if p.get('login_event_id')==event),None) if event else active
        created=False
        if not profile:
            number=1+sum(p.get('email')==token['email'] for p in self.profiles.list_profiles())
            name=(token['email'] or '账号')+' · 登录 '+str(number)
            profile=self.profiles.create_profile(name,self.native_runtime_proxy_id or '',token['email'],identifier=event)
            profile['login_event_id']=event
            profile['pending_native_import']=True;self.profiles._save()
            created=True
        needs_snapshot=created
        if needs_snapshot:
            try:await asyncio.to_thread(self.profiles.capture_installed_account,profile,native,token)
            except Exception:
                if created:self.profiles.delete_profile(profile['id'])
                raise
        if created:profile.pop('pending_native_import',None);self.profiles._save()
        should_renew_reassociated=bool(reassociated_saved is not None and self.sessions.state.get('full')!=token.get('full_fingerprint'))
        if not created and reassociated_saved is None and self.sessions.state.get('full')!=token.get('full_fingerprint'):
            await asyncio.to_thread(self.profiles.renew_session_token,profile['id'],native,token)
        if event:self.sessions.captured(event,profile['id'],token)
        elif self.sessions.state.get('profile_id')!=profile['id'] or self.sessions.state.get('full')!=token.get('full_fingerprint'):
            self.sessions.renewed(profile['id'],token)
        if self.sessions.state.get('working')!=native:self.sessions.state['working']=native;self.sessions.save()
        common=self.profiles.native_runtime.binding
        changed=self.active!=profile['id'] or not common or common['profile_id']!=profile['id'] or self.cfg.get('native_logged_out')
        email_changed=bool(token['email'] and profile.get('email')!=token['email'])
        if not changed and not email_changed and not needs_snapshot:
            running=bool(self.supervisor.process and self.supervisor.process.poll() is None)
            self.native_requires_restart=running and (profile.get('proxy_id') or None)!=self.native_runtime_proxy_id
            return
        if email_changed:self.profiles.update_profile(profile['id'],email=token['email'])
        running=bool(self.supervisor.process and self.supervisor.process.poll() is None)
        self.profiles.native_runtime.associate(profile['id'],native)
        self.bind_engine_home(profile['id'])
        if should_renew_reassociated:
            await asyncio.to_thread(self.profiles.renew_session_token,profile['id'],native,token)
        self.active=profile['id'];self.loaded=profile['id'];self.cfg['native_logged_out']=False
        self.login_environment_open=False;self.cfg['login_environment']=False
        if not running and hasattr(self.supervisor,'adopt_existing'):
            running=await asyncio.to_thread(self.supervisor.adopt_existing)
            if running:self.native_runtime_proxy_id=None
        self.native_requires_restart=running and (profile.get('proxy_id') or None)!=self.native_runtime_proxy_id
        self.persist()
        if running and not self.native_requires_restart and not self.busy:self.request_detection(profile['id'])

    async def capture_native_login(self):
        """Explicitly extract the currently logged-in native Antigravity account into project profiles."""
        if self.updater.busy() or self.service_restart.busy():
            raise ValueError('项目正在更新或后台正在重启，请稍后重试')
        if self.installer.task and not self.installer.task.done():
            raise ValueError('反重力本体操作中，请等待完成')
        async with self.lock:
            await self.ensure_switch_allowed()
            if self.sessions.in_progress():
                raise ValueError('当前正在登录流程中，请先完成或取消后再提取')
            native=self.session_ops.runtime()
            if not native and self.discovery_enabled:
                from discovery import discover
                found=await asyncio.to_thread(discover,self.cfg)
                self.discovered=found
                if found['binary']:
                    changed=self.cfg.get('installation_directory')!=str(Path(found['binary']).parent) or self.cfg.get('antigravity_bin')!=found['binary']
                    self.cfg['installation_directory']=str(Path(found['binary']).parent)
                    self.cfg['antigravity_bin']=found['binary'];self.supervisor.antigravity_bin=found['binary']
                    if changed:self.persist()
                self.profiles.native_runtime.refresh_installations(found['configurations'])
                native=self.session_ops.runtime()
            if not native:
                raise ValueError('未检测到本机反重力运行环境，请先安装并登录反重力')
            try:await asyncio.to_thread(self.profiles.cli_credentials.ensure,native)
            except (OSError,ValueError):pass
            token=await asyncio.to_thread(self.profiles.installed_token_for_home,native['native_home'])
            if not token:
                raise ValueError('当前本机反重力未登录，请先在反重力中完成登录后再提取')
            before_ids={p['id'] for p in self.profiles.list_profiles()}
            self.profiles.native_runtime.clear_ignored_login()
            self.profiles.native_runtime._login_observation=None
            await self.sync_native_login(force=True,allow_manual=True)
            captured=self.profiles.get_profile(self.active)
            if not captured:
                raise ValueError('未能提取当前本机登录，请确认反重力登录状态后重试')
            saved=self.profiles.saved_token_metadata(captured['id'])
            if not saved or not any(item.get('full_fingerprint')==token.get('full_fingerprint') for item in saved):
                await asyncio.to_thread(self.profiles.capture_installed_account,captured,native,token)
                self.sessions.renewed(captured['id'],token)
            created=captured['id'] not in before_ids
            label=token.get('email') or captured.get('name') or captured['id']
            return dict(
                profile=captured,
                created=created,
                action='created' if created else 'synced',
                email=token.get('email') or '',
                message=(
                    f'已提取当前本机登录（{label}）并保存到项目配置'
                    if created
                    else f'当前本机登录（{label}）已在项目配置中，已同步最新凭据并设为当前选中'
                ),
            )
    def prune_imports(self):
        now=time.time()
        for token,item in list(self.pending_imports.items()):
            if item['expires_at']<now:
                Path(item['path']).unlink(missing_ok=True)
                self.pending_imports.pop(token,None)
    def singbox_manager(self):
        from singbox_runtime import SingBoxManager
        mgr=getattr(self,'_singbox_mgr',None)
        if mgr is None:
            data_dir=getattr(self,'data',None) or getattr(self.proxies,'data_dir',DATA_DIR)
            mgr=SingBoxManager(data_dir,getattr(self,'cfg',None))
            self._singbox_mgr=mgr
        return mgr
    def proxy_public(self, item, reveal_password=False):
        return self.proxies.describe_proxy(item, reveal_password=reveal_password)
    async def prepare_engine_proxy(self, profile):
        from outbound_proxy import OutboundProxy
        target=self.proxy_target(profile)
        sig=target['signature'] if target else ''
        if self.outbound_bridge and getattr(self.outbound_bridge,'signature',object())==sig and (not target or self.outbound_bridge.is_alive()):
            self.publish_cli_proxy(self.session_ops.runtime(),profile,self.engine_proxy_url)
            return self.engine_proxy_url
        if self.outbound_bridge:
            await self.outbound_bridge.close()
            self.outbound_bridge=None
            self.engine_proxy_url=None
        data_dir=getattr(self,'data',None) or getattr(self.proxies,'data_dir',None)
        listen_port=int(self.cfg.get('listen_port') or 0)
        saved_port=int(self.cfg.get('shared_proxy_port') or 0)
        preferred_port=saved_port if (1<=saved_port<=65535 and saved_port!=listen_port) else 0
        bridge=OutboundProxy(
            target,
            data_dir=data_dir,
            config=getattr(self,'cfg',None),
            allow_port_fallback=True,
            prefer_stable_port=True,
            exclude_ports=(listen_port,) if listen_port>0 else (),
        )
        bridge.port=preferred_port
        try:
            await bridge.__aenter__()
        except Exception:
            try:
                self.publish_cli_proxy(self.session_ops.runtime(),profile,None)
            except Exception:
                pass
            raise
        self.outbound_bridge=bridge
        self.engine_proxy_url=bridge.url
        bound_port=urlsplit(self.engine_proxy_url).port if self.engine_proxy_url else None
        if bound_port and saved_port!=bound_port:
            if preferred_port and bound_port!=preferred_port:
                logging.warning('共享代理端口 %d 不可用，已自动切换并保存新端口 %d', preferred_port, bound_port)
            self.cfg['shared_proxy_port']=bound_port
            self.persist()
        self.publish_cli_proxy(self.session_ops.runtime(),profile,self.engine_proxy_url)
        return self.engine_proxy_url
    def publish_cli_proxy(self,native,profile=None,proxy_url=None,required=None):
        if not native or not self.profiles.cli_proxy:return
        if required is None:required=bool(profile and profile.get('proxy_id'))
        self.profiles.cli_proxy.publish(native,proxy_url,required,ready=not required or bool(proxy_url),profile_id=profile['id'] if profile else None)
    async def ensure_switch_allowed(self):
        if self.service_restart.busy():raise ValueError('后台正在重启，请等待恢复')
        if self.launch_task and not self.launch_task.done():raise ValueError('正在启动档案，请等待完成')
        if self.exit_task and not self.exit_task.done():raise ValueError('正在退出配置，请稍后重试')
    def bind_engine_home(self, p_id):
        self.profiles.bind_home(p_id)
        p=self.profiles.get_profile(p_id)
        native=self.profiles.native_runtime.spec_for(p_id)
        if native and hasattr(self.supervisor,'configure_native'):self.supervisor.configure_native(native)
        elif hasattr(self.supervisor,'set_home'):
            self.supervisor.set_home(self.profiles.home);self.supervisor.display=self.cfg['display_num']
        if native:self.native_controls.publish(native)
    def persist(self):
        self.cfg['active_profile_id']=self.active
        atomic_json(self.data/'config.json',self.cfg)
    def proxy_url(self,p):
        if not p or not p.get('proxy_id'): return None
        item=self.proxies.get_proxy(p['proxy_id'])
        if not item: raise ValueError('绑定的代理不存在，请重新选择')
        return self.proxies.get_proxy_url(item)
    def proxy_target(self,p):
        if not p or not p.get('proxy_id'): return None
        item=self.proxies.get_proxy(p['proxy_id'])
        if not item: raise ValueError('绑定的代理不存在，请重新选择')
        return self.proxies.resolve_target(item,config=getattr(self,'cfg',None))
    def third_party_home(self, target=None):
        pid=target or self.active
        spec=None
        if pid:
            spec=self.profiles.native_runtime.spec_for(pid)
        if not spec:
            spec=self.profiles.native_runtime.selected or self.session_ops.runtime()
        if spec and spec.get('native_home'):
            return Path(spec['native_home'])
        if pid and self.profiles.get_profile(pid):
            return Path(self.profiles.home_for(pid))
        return Path(self.profiles.home)

    def third_party_status(self, target=None):
        from third_party_config import inspect_third_party_config
        return inspect_third_party_config(
            self.third_party_home(target),
            self.data,
            last_backup=self.last_third_party_backup,
        )

    def request_start(self, target, restart=False, bypass_cooldown=False, clear_third_party_config=False):
        if self.sessions.in_progress():raise ValueError('登录尚未结束，请完成或取消后再切换配置')
        target=self.profiles.native_runtime.resolve(target)
        if not self.profiles.get_profile(target): raise ValueError('档案不存在')
        clear_third_party=bool(clear_third_party_config)
        needs_clear=clear_third_party and bool(self.third_party_status(target).get('active'))
        if target==self.active and self.supervisor.active_port and not self.busy and not restart and not self.native_requires_restart and not needs_clear: return
        if self.launch_task and not self.launch_task.done():
            if self.starting_profile_id==target: return
            raise ValueError('已有档案正在启动，请等待完成')
        if self.exit_task and not self.exit_task.done():raise ValueError('正在退出配置，请稍后重试')
        if not bypass_cooldown and time.monotonic()-self.last_switch<4: raise ValueError('切换过于频繁，请等待几秒后重试')
        self.last_switch=time.monotonic()
        self.starting_profile_id=target
        async def launch():
            try:
                if clear_third_party:
                    await self.activate(target, clear_third_party_config=True)
                else:
                    await self.activate(target)
                self.request_detection(target)
            except Exception as e:
                self.last_error=str(e)
                self.diagnostics[target]=dict(status='abnormal',severity='error',reason='可能是启动环境、运行文件或代理连接存在问题：'+str(e),checked_at=time.time())
                if callable(self.on_notify):
                    try:self.on_notify('Antigravity 启动失败', str(e))
                    except Exception:pass
            finally: self.starting_profile_id=None
        self.launch_task=asyncio.create_task(launch())
    def request_detection(self, target):
        target=self.profiles.native_runtime.resolve(target)
        if not self.profiles.get_profile(target): raise ValueError('档案不存在')
        task=self.detection_tasks.get(target)
        if task and not task.done(): return
        self.diagnostics[target]=dict(status='checking',reason='正在检查登录、代理和引擎连接',checked_at=None)
        async def detect():
            from diagnostics import run_detection
            try: await run_detection(self,target)
            except Exception:
                self.diagnostics[target]=dict(status='abnormal',severity='error',reason='可能是检测进程、网络连接或凭据读取异常，请查看服务日志',checked_at=time.time())
        self.detection_tasks[target]=asyncio.create_task(detect())
    def _sync_diagnostics_from_quota(self, target, result):
        if not isinstance(result, dict):
            return
        if result.get('forbidden'):
            kind = (
                'tos_violation' if result.get('tos_violation')
                else 'validation_required' if result.get('validation_required')
                else 'forbidden'
            )
            self.diagnostics[target] = dict(
                status='abnormal',
                severity='error',
                authorized=False,
                token_present=True,
                error_kind=kind,
                tos_violation=bool(result.get('tos_violation')),
                validation_required=bool(result.get('validation_required')),
                ban_reason=result.get('ban_reason') or '',
                appeal_url=result.get('appeal_url') or '',
                reason=result.get('error') or '账号受限或已被停用（403）',
                checked_at=time.time(),
            )
        elif result.get('status') == 'ready':
            prev_diag = self.diagnostics.get(target)
            if isinstance(prev_diag, dict) and prev_diag.get('error_kind') in ('tos_violation', 'validation_required', 'forbidden'):
                self.diagnostics.pop(target, None)

    def request_quota(self, target):
        target=self.profiles.native_runtime.resolve(target)
        if not self.profiles.get_profile(target): raise ValueError('档案不存在')
        task=self.quota_tasks.get(target)
        if task and not task.done(): return
        prev=dict(self.quotas.get(target) or {})
        prev.update(status='loading',error='',started_at=time.time())
        self.quotas[target]=prev
        async def run():
            from quota_service import fetch_profile_quota,save_quota_cache
            try:
                result=await fetch_profile_quota(self,target)
                if prev.get('last_warmup') and 'last_warmup' not in result and not result.get('forbidden'):
                    result['last_warmup']=prev['last_warmup']
                self.quotas[target]=result
                self._sync_diagnostics_from_quota(target,result)
                save_quota_cache(self.data,self.quotas)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning('档案 %s 查询配额失败：%s', target, exc)
                failed=dict(prev)
                failed.update(status='error',error=str(exc),fetched_at=time.time())
                self.quotas[target]=failed
                save_quota_cache(self.data,self.quotas)
        self.quota_tasks[target]=asyncio.create_task(run())
    def request_warmup(self, target, group='all', force=True):
        if group not in ('all','gemini','claude'): raise ValueError('预热分组仅支持 all、gemini 或 claude')
        target=self.profiles.native_runtime.resolve(target)
        if not self.profiles.get_profile(target): raise ValueError('档案不存在')
        task=self.quota_tasks.get(target)
        if task and not task.done(): raise ValueError('该配置正在查询额度或预热中，请稍候')
        prev=dict(self.quotas.get(target) or {})
        prev.update(status='warming',error='',started_at=time.time())
        self.quotas[target]=prev
        async def run():
            from quota_service import save_quota_cache,warmup_profile_quota
            try:
                result=await warmup_profile_quota(self,target,group=group,force=bool(force))
                self.quotas[target]=result
                self._sync_diagnostics_from_quota(target,result)
                save_quota_cache(self.data,self.quotas)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning('档案 %s 预热失败：%s', target, exc)
                failed=dict(prev)
                failed.update(
                    status='forbidden' if prev.get('forbidden') else ('ready' if prev.get('buckets') else 'error'),
                    error=str(exc),
                    last_warmup=dict(at=time.time(),ok=False,skipped=False,summary='预热失败：'+str(exc),results=[]),
                )
                self.quotas[target]=failed
                save_quota_cache(self.data,self.quotas)
        self.quota_tasks[target]=asyncio.create_task(run())
    def request_open_login(self):
        if self.login_environment_open and self.supervisor.active_port and not self.busy:return
        if self.launch_task and not self.launch_task.done():return
        if self.exit_task and not self.exit_task.done():raise ValueError('正在退出配置，请稍后重试')
        if not self.sessions.state.get('waiting') and self.active is not None and not self.cfg.get('native_logged_out'):
            raise ValueError('请先退出当前配置，再打开登录界面')
        if self.installer.task and not self.installer.task.done():raise ValueError('本体操作尚未完成')
        self.opening_login=True;self.last_error=''
        async def launch():
            try:
                if not self.sessions.state.get('waiting'):
                    # A deleted/detached current card can leave a credential-generation record behind.
                    # Use the same backed-up local exit to clear only the working login.
                    await self.session_ops.exit()
                else:
                    async with self.lock:
                        self.busy=True;self.supervisor.is_restarting=True
                        try:
                            await asyncio.to_thread(self.supervisor.stop_antigravity)
                            await self.session_ops.start_empty(self.session_ops.runtime(create=True))
                            self.cfg['login_environment']=True;self.persist()
                        finally:
                            self.busy=False;self.supervisor.is_restarting=False
            except Exception as error:
                self.last_error=str(error)
                if callable(self.on_notify):
                    try:self.on_notify('Antigravity 启动失败', str(error))
                    except Exception:pass
            finally:self.opening_login=False
        self.launch_task=asyncio.create_task(launch())
    async def activate(self,target,clear_third_party_config=False):
        p=self.profiles.get_profile(target)
        if not p: raise ValueError('档案不存在')
        if self.installer.task and not self.installer.task.done(): raise ValueError('本体操作中，请等待完成')
        async with self.lock:
            await self.sync_native_login(force=True)
            old=self.active; old_profile=self.profiles.get_profile(old); old_loaded=self.loaded
            if old!=target or (self.native_runtime_proxy_id or None)!=(p.get('proxy_id') or None):
                native=self.session_ops.runtime()
                if native:await asyncio.to_thread(self.profiles.cli_credentials.stop,native)
            old_running=bool(self.supervisor.process and self.supervisor.process.poll() is None)
            self.proxy_target(p); self.busy=True; self.supervisor.is_restarting=True
            switched=False
            cleared_third_party=None
            cleared_home=None
            cleared_uid=None
            try:
                if p.get('kind')=='existing' and not p.get('available'):raise ValueError('已有共享配置不可接管，请检查本体和权限')
                if p.get('proxy_id'):
                    result=await asyncio.to_thread(self.proxies.test_proxy,p['proxy_id'])
                    if not result.get('ok'): raise ValueError('可能是代理不可用或鉴权失败，已阻止启动，避免改走直连')
                await asyncio.to_thread(self.supervisor.stop_antigravity)
                if old_profile and old_loaded==old: await asyncio.to_thread(self.profiles.save_active_to_profile,old)
                self.bind_engine_home(target)
                # Stop any exact-matching orphan before changing runtime or proxy parameters.
                await asyncio.to_thread(self.supervisor.stop_antigravity)
                if not self.profiles.native_runtime.selected:
                    self.profiles.native_runtime.selected=self.session_ops.runtime(create=True)
                if self.cfg.get('shared_native_runtime',True):
                    if not self.profiles.native_runtime.selected and self.sessions.state.get('working'):
                        self.profiles.native_runtime.selected=self.sessions.state['working']
                    native=self.profiles.native_runtime.selected
                    if native and not self.profiles.native_runtime.spec_for(target):
                        original=ProcessSupervisor(self.cfg['antigravity_bin'],native['native_display'],runtime_home=native['native_home'])
                        original.configure_native(native)
                        await asyncio.to_thread(original.stop_antigravity)
                    await asyncio.to_thread(self.profiles.native_runtime.activate,target)
                    switched=True
                await asyncio.to_thread(self.profiles.restore_profile,target)
                self.bind_engine_home(target)
                switched=True
                if clear_third_party_config:
                    from third_party_config import backup_and_clear_third_party_config
                    current_spec=self.profiles.native_runtime.spec_for(target) or self.profiles.native_runtime.selected
                    cleared_home=self.profiles.home
                    cleared_uid=current_spec.get('native_uid') if current_spec else None
                    cleared_third_party=await asyncio.to_thread(
                        backup_and_clear_third_party_config, cleared_home, self.data, cleared_uid
                    )
                    if cleared_third_party:
                        self.last_third_party_backup={
                            k:cleared_third_party[k]
                            for k in ('path','at','url','wire_protocol','model_count')
                            if k in cleared_third_party
                        }
                self.loaded=target
                current_native=self.profiles.native_runtime.spec_for(target)
                token=self.profiles.installed_token_for_home(self.profiles.home)
                self.sessions.restored(target,token)
                self.sessions.state['working']=current_native;self.sessions.save()
                await self.session_ops.ensure_desktop_guard()
                proxy_url=await self.prepare_engine_proxy(p)
                await asyncio.to_thread(self.supervisor.start_antigravity,proxy_url)
                self.bump_runtime_generation()
                self.native_runtime_proxy_id=p.get('proxy_id') or None;self.native_requires_restart=False
                self.cfg['native_logged_out']=False
                self.cfg['login_environment']=False;self.login_environment_open=False
                self.active=target; self.last_error='';self.cfg['engine_stopped']=False; self.persist()
            except Exception as e:
                self.last_error=str(e)
                await asyncio.to_thread(self.supervisor.stop_antigravity)
                if cleared_third_party and cleared_home:
                    try:
                        from third_party_config import restore_third_party_config_bytes
                        await asyncio.to_thread(
                            restore_third_party_config_bytes,
                            cleared_home,
                            cleared_third_party.get('original_bytes'),
                            cleared_uid,
                        )
                    except Exception:
                        pass
                if old_profile:
                    try:
                        if switched:
                            if self.cfg.get('shared_native_runtime',True):
                                await asyncio.to_thread(self.profiles.native_runtime.activate,old)
                            await asyncio.to_thread(self.profiles.restore_profile,old)
                            self.bind_engine_home(old)
                        if old_running:
                            await self.prepare_engine_proxy(old_profile)
                            await asyncio.to_thread(self.supervisor.start_antigravity,self.engine_proxy_url)
                            self.bump_runtime_generation()
                            self.native_runtime_proxy_id=old_profile.get('proxy_id') or None
                            self.native_requires_restart=False
                            token=self.profiles.installed_token_for_home(self.profiles.home)
                            self.sessions.restored(old,token)
                    except Exception: self.last_error+='；原档案恢复启动失败，请查看日志'
                self.active=old; self.loaded=old_loaded; self.persist()
                raise
            finally:
                self.busy=False; self.supervisor.is_restarting=False
    async def stop_and_save(self):
        await self.sync_native_login(force=True)
        self.busy=True; self.supervisor.is_restarting=True
        try:
            await asyncio.to_thread(self.supervisor.stop_antigravity)
            self.bump_runtime_generation()
            if self.loaded==self.active and self.profiles.get_profile(self.active) and not self.sessions.in_progress():
                await asyncio.to_thread(self.profiles.save_active_to_profile,self.active)
        finally:
            self.busy=False; self.supervisor.is_restarting=False

    def should_preserve_antigravity_on_exit(self):
        return bool(self.preserve_antigravity_on_exit)

    async def detach_for_update(self):
        """Detach Suite cleanly during self-update without closing a running Antigravity instance."""
        try:
            await self.sync_native_login(force=True)
        except Exception:
            logging.debug('更新前同步登录状态失败，跳过', exc_info=True)
        if hasattr(self.supervisor, 'detach'):
            await asyncio.to_thread(self.supervisor.detach)
        else:
            self.supervisor._running = False

    def request_exit(self, expected_profile_id=None):
        if expected_profile_id is not None and expected_profile_id!=self.active:
            raise ValueError('当前选中的配置已变化，请从当前卡片重新退出')
        if self.sessions.in_progress():raise ValueError('登录尚未结束，请完成或取消后再退出配置')
        if self.exit_task and not self.exit_task.done():return self.exit_state
        if self.launch_task and not self.launch_task.done():raise ValueError('正在启动配置，请稍后退出')
        if self.installer.task and not self.installer.task.done():raise ValueError('本体操作尚未完成')
        self.exit_state=dict(phase='queued',message='正在退出当前配置')
        async def run():
            try:await self.session_ops.exit(expected_profile_id)
            except Exception:
                self.exit_state.update(phase='error',message='可能是登录缓存、运行环境或原生保护不兼容，退出未完成；存档保留。')
        self.exit_task=asyncio.create_task(run())
        return self.exit_state
    def runtime_fingerprint(self):
        proc=self.supervisor.process
        running=bool(proc and proc.poll() is None)
        port=None if self.busy or self.starting_profile_id or self.native_requires_restart else self.supervisor.active_port
        if not running or not port:
            return None
        p=self.profiles.get_profile(self.active)
        proxy_id=p.get('proxy_id') if p else (self.native_runtime_proxy_id if self.login_environment_open else None)
        px=self.proxies.get_proxy(proxy_id) if proxy_id else None
        proxy_sig=None
        if px:
            try:
                proxy_sig=self.proxies.resolve_target(px,config=getattr(self,'cfg',None))['signature']
            except ValueError:
                proxy_sig=(
                    px.get('id'),
                    self.proxies.normalize_protocol(px.get('protocol')),
                    px.get('host'),
                    px.get('port'),
                    px.get('username') or '',
                    hashlib.sha256(str(px.get('password') or '').encode('utf-8')).hexdigest(),
                )
        payload=json.dumps({
            'generation':self._runtime_generation,
            'profile_id':self.active or '',
            'proxy':proxy_sig,
            'engine_proxy_url':self.engine_proxy_url or '',
            'port':int(port),
            'pid':getattr(proc,'pid',None),
            'proc_identity':repr(getattr(proc,'identity',None)),
            'exit_seq':getattr(self.supervisor,'exit_sequence',0),
            'logged_out':bool(self.cfg.get('native_logged_out')),
            'login_env':bool(self.login_environment_open),
        },sort_keys=True,separators=(',',':'))
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:24]

    def status(self):
        p=self.profiles.get_profile(self.active)
        px=self.proxies.get_proxy(p.get('proxy_id')) if p and p.get('proxy_id') else None
        if not p and self.login_environment_open and self.native_runtime_proxy_id:px=self.proxies.get_proxy(self.native_runtime_proxy_id)
        if px: px=self.proxy_public(px)
        port=None if self.busy or self.starting_profile_id or self.native_requires_restart else self.supervisor.active_port
        running=bool(self.supervisor.process and self.supervisor.process.poll() is None)
        if not running:port=None
        return dict(active_profile=p,active_profile_id=self.active,active_proxy=px,engine_running=running,
                    antigravity_ready=bool(port),
                    antigravity_port=port,active_port=port,runtime_fingerprint=self.runtime_fingerprint(),
                    busy=self.busy,last_error=self.last_error,
                    starting_profile_id=self.starting_profile_id,diagnostics=self.diagnostics,
                    quotas=self.quotas,
                    privacy=dict(enabled=True,browser_external_connections='blocked',client_ip_headers='removed',profile_homes='shared'),
                    history=self.profiles.history.summary(),
                    common_runtime=self.profiles.native_runtime.status(),suite_version=((RESOURCE_DIR/'VERSION') if (RESOURCE_DIR/'VERSION').is_file() else (SUITE_DIR/'VERSION')).read_text(encoding='utf-8').strip(),
                    native_session=dict(state='logged_out' if self.cfg.get('native_logged_out') else 'logged_in' if p else 'unknown'),
                    login_sessions=self.sessions.status(),exit_state=self.exit_state,
                    login_environment_ready=self.login_environment_open and bool(port),
                    opening_login=self.opening_login,
                    logout_protection=self.session_ops.desktop_status,
                    third_party_config=self.third_party_status(),
                    local_mode=is_local_mode(self.cfg),
                    enforce_managed_launch=bool(self.cfg.get('enforce_managed_launch', False)),
                    overlay_enabled=bool(self.cfg.get('overlay_enabled', False)),
                    platform='windows' if IS_WINDOWS else 'linux',
                    tun_interfaces=detect_tun_interfaces() if IS_WINDOWS else [],
                    profiles=self.profiles.list_profiles(),proxies=[self.proxy_public(p) for p in self.proxies.list_proxies()],system=system_memory())

def system_memory():
    if IS_WINDOWS:
        return win_memory_info()
    try:
        mem={line.split(':')[0]:int(line.split(':')[1].split()[0]) for line in Path('/proc/meminfo').read_text().splitlines()}
        return dict(mem_total='%dMB'%(mem['MemTotal']//1024),mem_used='%dMB'%((mem['MemTotal']-mem['MemAvailable'])//1024),swap_total='%dMB'%(mem['SwapTotal']//1024),swap_used='%dMB'%((mem['SwapTotal']-mem['SwapFree'])//1024))
    except (OSError,KeyError,ValueError): return {}

def session_token(cfg):
    text=cfg['auth_user']+'.'+str(int(time.time()))
    return text+'.'+hmac.new(cfg['session_secret'].encode(),text.encode(),hashlib.sha256).hexdigest()

def valid_session(token,cfg,revoked=None):
    try:
        if not isinstance(token,str): return False
        if revoked:
            digest=hashlib.sha256(token.encode()).hexdigest()
            exp=revoked.get(digest)
            if exp and exp>time.time(): return False
        user,stamp,sig=token.rsplit('.',2)
        issued=int(stamp)
        age=time.time()-issued
        not_before=int(cfg.get('session_not_before',0) or 0)
        if not_before and issued<not_before: return False
        text=user+'.'+stamp
        expected=hmac.new(cfg['session_secret'].encode(),text.encode(),hashlib.sha256).hexdigest()
        return hmac.compare_digest(user,cfg['auth_user']) and 0<=age<30*86400 and hmac.compare_digest(sig,expected)
    except (ValueError,TypeError,AttributeError): return False

def secure_cookie(request,cfg):
    setting=cfg.get('cookie_secure','auto')
    if isinstance(setting,bool): return setting
    if request.secure: return True
    if cfg.get('trusted_proxy') and request.remote in ('127.0.0.1','::1'):
        return request.headers.get('X-Forwarded-Proto','').split(',')[0].strip()=='https'
    return False

@web.middleware
async def guard(request,handler):
    s=request.app['state']
    local_access=is_local_mode(s.cfg) and request.remote in ('127.0.0.1','::1')
    if local_access and _host_without_port(request.host) not in LOOPBACK_HOSTS:
        return web.json_response({'ok':False,'error':'本地模式仅允许通过本机回环地址访问'},status=403)
    public=request.path in ('/__suite/api/login','/__suite/api/auth/google/callback','/__suite/native/control')
    authenticated=local_access or valid_session(request.cookies.get('ag_session'),s.cfg,s.revoked_sessions)
    if not public and not authenticated:
        if request.path=='/' and request.method=='GET': return web.FileResponse(s.static/'login.html',headers={'Cache-Control':'no-store'})
        return web.json_response({'ok':False,'error':'未登录'},status=401)
    is_ws=request.headers.get('Upgrade','').lower()=='websocket'
    if request.method not in ('GET','HEAD','OPTIONS') or is_ws:
        origin=request.headers.get('Origin')
        if origin and urlsplit(origin).netloc!=request.host:
            return web.json_response({'ok':False,'error':'请求来源不匹配'},status=403)
        if request.headers.get('Sec-Fetch-Site','').lower()=='cross-site':
            return web.json_response({'ok':False,'error':'已阻止跨站请求'},status=403)
    if request.path.startswith('/__suite/api/') and request.method not in ('GET','HEAD','OPTIONS'):
        if s.updater.busy() and request.path not in ('/__suite/api/system/update/check','/__suite/api/system/update/start','/__suite/api/login','/__suite/api/logout'):
            return web.json_response(dict(ok=False,error='项目正在更新，请等待完成后再修改配置或启动 IDE'),status=409)
        if s.service_restart.busy() and request.path not in ('/__suite/api/system/service-restart','/__suite/api/login','/__suite/api/logout'):
            return web.json_response(dict(ok=False,error='后台正在重启，请等待恢复'),status=409)
    transport=request.transport
    if authenticated and transport:s.protected_connections.add(transport)
    try: response=await handler(request)
    except (ValueError,KeyError,TypeError,json.JSONDecodeError) as e: return web.json_response({'ok':False,'error':str(e)},status=400)
    except web.HTTPException: raise
    except Exception:
        logging.exception('请求执行失败')
        return web.json_response({'ok':False,'error':'操作失败，请查看服务日志'},status=500)
    finally:
        if transport:s.protected_connections.discard(transport)
    if request.path.startswith('/__suite/'):
        response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
    return response

async def api(request):
    s=request.app['state']; path=request.match_info['tail']; method=request.method
    d={}
    if method=='POST' and path not in ('profiles/import','profiles/import/preview'):
        if request.can_read_body:
            if request.content_type!='application/json': raise ValueError('请求需要使用 JSON 格式')
            d=await request.json()
            if not isinstance(d,dict): raise ValueError('请求必须是 JSON 对象')
    def ok(**values): return web.json_response(dict(ok=True,**values))
    def require_proxy(px):
        if px and not s.proxies.get_proxy(px): raise ValueError('代理不存在')
    if path=='login' and method=='POST':
        ip=client_ip(request, s.cfg); now=time.monotonic()
        s.login_attempts={k:[t for t in v if now-t<60] for k,v in s.login_attempts.items() if any(now-t<60 for t in v)}
        attempts=s.login_attempts.setdefault(ip,[])
        if len(attempts)>=10: return web.json_response({'ok':False,'error':'尝试次数过多，请稍后重试'},status=429)
        # Reserve an attempt slot before awaiting off-thread PBKDF2 to prevent concurrent burst bypass.
        attempts.append(now)
        user=d.get('username','').strip(); password=d.get('password','')
        if not isinstance(password,str) or len(password)>1024:
            return web.json_response({'ok':False,'error':'用户名或密码错误'},status=401)
        checked_hash=s.cfg['auth_password_hash']
        async with s.password_semaphore:
            valid=await asyncio.to_thread(check_password,password,checked_hash)
        if not hmac.compare_digest(user,s.cfg['auth_user']) or not valid:
            return web.json_response({'ok':False,'error':'用户名或密码错误'},status=401)
        async with s.auth_lock:
            # Password settings can change while the hash is checked off-thread.
            if not hmac.compare_digest(user,s.cfg['auth_user']) or checked_hash!=s.cfg['auth_password_hash']:
                return web.json_response(dict(ok=False,error='用户名或密码错误'),status=401)
            if s.cfg.get('mfa_enabled'):
                from two_factor import check_factor
                code=d.get('code','')
                if not code:
                    return web.json_response(dict(ok=False,mfa_required=True,error='请输入验证器验证码，也可使用一条恢复码'),status=401)
                factor=check_factor(s.cfg,code)
                if factor is None:
                    return web.json_response(dict(ok=False,mfa_required=True,error='验证码或恢复码不正确，可能已使用或设备时间不一致'),status=401)
                from security_api import commit_security
                commit_security(s,factor)
        s.login_attempts.pop(ip,None)
        response=ok()
        response.set_cookie('ag_session',session_token(s.cfg),httponly=True,samesite='Lax',secure=secure_cookie(request,s.cfg),max_age=30*86400,path='/')
        return response
    if path=='logout' and method=='POST':
        s.revoke_session(request.cookies.get('ag_session'))
        response=ok(); response.del_cookie('ag_session',path='/'); return response
    if path=='status' and method=='GET':
        await s.refresh_runtime_status()
        return web.json_response(s.status())
    if path=='sessions/login-begin' and method=='POST':
        async with s.lock:
            await s.ensure_switch_allowed()
            return ok(intent_id=s.session_ops.begin())
    if path=='sessions/login-complete' and method=='POST':
        async with s.lock:
            profile_id=await s.session_ops.complete(d.get('intent_id',''),d.get('valid_auth',False))
            return ok(profile_id=profile_id)
    if path=='sessions/exit' and method=='POST':return web.json_response(dict(ok=True,state=s.request_exit(d.get('profile_id'))),status=202)
    if path=='system/update/status' and method=='GET': return ok(**s.updater.status())
    if path=='system/update/check' and method=='POST':
        if s.updater.busy():return ok(**s.updater.status())
        return ok(**(await s.updater.check()))
    if path=='system/update/start' and method=='POST':
        async with s.lock:
            await s.ensure_switch_allowed()
            if s.installer.task and not s.installer.task.done():raise ValueError('反重力本体操作中，请等待完成')
            return web.json_response(dict(ok=True,**(await s.updater.start())),status=202)
    if path=='profiles':
        if method=='GET': return web.json_response(s.profiles.list_profiles())
        if method=='POST':
            require_proxy(d.get('proxy_id'))
            async with s.lock: p=await asyncio.to_thread(s.profiles.create_profile,d.get('name',''),d.get('proxy_id',''))
            return web.json_response(p)
        if method=='DELETE':
            p_id=request.query.get('id'); s.profiles.profile_dir(p_id)
            if s.profiles.get_profile(p_id).get('kind')=='existing':raise ValueError('已有共享配置不能删除，原配置由现有反重力使用')
            async with s.lock:
                await s.sync_native_login(force=True)
                if s.active==p_id: await s.stop_and_save(); s.active=None
                if s.loaded==p_id: s.loaded=None
                await asyncio.to_thread(s.profiles.delete_profile,p_id)
                s.sessions.profile_deleted(p_id)
                if s.quotas.pop(p_id,None) is not None:
                    from quota_service import save_quota_cache
                    save_quota_cache(s.data,s.quotas)
                s.persist()
            return ok()
    if path=='profiles/capture-native' and method=='POST':
        result=await s.capture_native_login()
        return ok(**result)
    if path=='profiles/switch' and method=='POST':
        s.request_start(d.get('profile_id'), clear_third_party_config=bool(d.get('clear_third_party_config', False)))
        return web.json_response(dict(ok=True,status='starting',profile_id=d.get('profile_id')),status=202)
    if path=='profiles/detect' and method=='POST':
        s.request_detection(d.get('profile_id'))
        return web.json_response(dict(ok=True,status='checking'),status=202)
    if path=='profiles/quota' and method=='POST':
        if d.get('all'):
            ids=[]
            for item in s.profiles.list_profiles():
                if item.get('kind')=='existing':continue
                try:
                    s.request_quota(item['id']);ids.append(item['id'])
                except ValueError:pass
            return web.json_response(dict(ok=True,status='loading',profile_ids=ids),status=202)
        pid=d.get('profile_id')
        s.request_quota(pid)
        return web.json_response(dict(ok=True,status='loading',profile_ids=[pid]),status=202)
    if path=='profiles/warmup' and method=='POST':
        group=str(d.get('group') or 'all').strip().lower()
        if group not in ('all','gemini','claude'):raise ValueError('预热分组仅支持 all、gemini 或 claude')
        if d.get('all'):
            force=bool(d.get('force',False))
            ids=[]
            for item in s.profiles.list_profiles():
                if item.get('kind')=='existing':continue
                try:
                    s.request_warmup(item['id'],group=group,force=force);ids.append(item['id'])
                except ValueError:pass
            return web.json_response(dict(ok=True,status='warming',profile_ids=ids),status=202)
        pid=d.get('profile_id')
        force=bool(d.get('force',True))
        s.request_warmup(pid,group=group,force=force)
        return web.json_response(dict(ok=True,status='warming',profile_ids=[pid]),status=202)
    if path=='profiles/detail' and method=='GET':
        p_id=request.query.get('id'); folder=s.profiles.profile_dir(p_id)
        files=[dict(path=str(p.relative_to(folder/'store')).replace('\\','/'),size=p.stat().st_size) for p in (folder/'store').rglob('*') if p.is_file() and not p.is_symlink()]
        return ok(profile=s.profiles.get_profile(p_id),files=files)
    if path=='profiles/update' and method=='POST':
        if set(d)-{'id','name','proxy_id','email'}:raise ValueError('档案 ID 和创建时间不可修改')
        require_proxy(d.get('proxy_id'))
        async with s.lock:
            p=s.profiles.get_profile(d.get('id'))
            if not p: raise ValueError('档案不存在')
            if s.active==p['id'] and s.supervisor.active_port and d.get('proxy_id',p['proxy_id'])!=p['proxy_id']:
                raise ValueError('修改当前档案代理前，请先停止 IDE')
            p=await asyncio.to_thread(s.profiles.update_profile,p['id'],d.get('name'),d.get('proxy_id'),d.get('email'))
        return ok(profile=p)
    if path=='profiles/file' and method in ('GET','POST'):
        p_id=request.query.get('id') if method=='GET' else d.get('id')
        rel=request.query.get('path','') if method=='GET' else d.get('path','')
        async with s.lock:
            if p_id==s.active and s.supervisor.process and s.supervisor.process.poll() is None:
                raise ValueError('请先停止 IDE，再读取或修改当前档案文件')
            file=s.profiles.resolve_file(p_id,rel)
            runtime_file=s.profiles.file_in_home(p_id,rel)
            if method=='GET':
                if not file.is_file() or file.stat().st_size>1024*1024: raise ValueError('只能编辑 1MB 以内的文本文件')
                return ok(content=file.read_text(encoding='utf-8'))
            content=d.get('content','')
            if not isinstance(content,str) or len(content.encode())>1024*1024: raise ValueError('文件不能超过 1MB')
            if file.suffix=='.json' or file.name=='jetski-standalone-oauth-token': json.loads(content)
            file.parent.mkdir(parents=True,exist_ok=True)
            fd,name=tempfile.mkstemp(dir=file.parent,prefix='.edit-')
            try:
                with os.fdopen(fd,'w',encoding='utf-8') as out: out.write(content); out.flush(); os.fsync(out.fileno())
                os.replace(name,file); os.chmod(file,0o600)
            finally:
                if os.path.exists(name): os.unlink(name)
            # Persistent HOME is authoritative once initialized. Apply the edit there too.
            home=s.profiles.home_for(p_id)
            if runtime_file is not None:
                from account_storage import write_working_bytes
                spec=s.session_ops.runtime()
                write_working_bytes(
                    home,
                    content.encode(),
                    uid=spec.get('native_uid') if spec else None,
                    config_dir=spec.get('native_config_dir') if spec else None,
                )
        return ok()
    if path=='profiles/import/preview' and method=='POST':
        source=request.query.get('source','suite')
        if source not in ('suite','cpa','sub2api'):raise ValueError('不支持的导入来源')
        async with s.lock:
            s.prune_imports()
            if len(s.pending_imports)>=16:raise ValueError('待导入文件过多，请完成已有导入后重试')
            temporary=s.data/'.pending-imports';ensure_private_dir(temporary, mode=0o700)
        fd,name=tempfile.mkstemp(dir=temporary,prefix='profile-',suffix='.tar.gz');os.close(fd)
        file=Path(name)
        try:
            await save_profile_upload(request,file,max_bytes=4*1024*1024 if source!='suite' else 512*1024*1024)
            if source=='suite':info=await asyncio.to_thread(s.profiles.inspect_import,file)
            else:
                from external_import import preview_external
                info=await asyncio.to_thread(preview_external,file,source)
            token=secrets.token_urlsafe(32)
            async with s.lock:
                s.prune_imports()
                if len(s.pending_imports)>=16:raise ValueError('待导入文件过多，请完成已有导入后重试')
                s.pending_imports[token]=dict(path=str(file),source=source,session=request.cookies.get('ag_session'),expires_at=time.time()+600,has_proxy=info['has_proxy'],has_history=info.get('has_history',False))
        except Exception:
            file.unlink(missing_ok=True);raise
        return ok(import_token=token,**info)
    if path=='profiles/import/confirm' and method=='POST':
        include_proxy=d.get('include_proxy',False)
        if not isinstance(include_proxy,bool):raise ValueError('是否导入对应代理必须是布尔值')
        include_history=d.get('include_history',False);history_mode=d.get('history_mode','merge')
        if not isinstance(include_history,bool):raise ValueError('是否导入聊天文件必须是布尔值')
        if history_mode not in ('merge','replace'):raise ValueError('聊天导入方式必须为合并或覆盖')
        if include_history and history_mode=='replace' and d.get('confirm_replace') is not True:
            raise ValueError('覆盖会替换本机全部聊天记录，请先明确确认')
        async with s.lock:
            s.prune_imports()
            token=d.get('import_token');item=s.pending_imports.get(token)
            if not item or not _session_cookie_matches(item['session'],request.cookies.get('ag_session')):raise ValueError('导入预览已失效，请重新选择文件')
            source=item.get('source','suite')
            imported={}
            if source=='suite':
                if include_history and not item['has_history']:raise ValueError('无聊天文件')
                p=await s.import_account(Path(item['path']),include_proxy and item['has_proxy'],include_history,history_mode)
                imported=dict(profiles=[p],imported_count=1,proxy_imported=bool(include_proxy and item['has_proxy']))
            else:
                if include_history:raise ValueError('第三方账号文件不包含聊天记录')
                from external_import import import_external
                imported=await asyncio.to_thread(import_external,Path(item['path']),source,s.profiles)
                p=imported.pop('profile')
            s.pending_imports.pop(token,None);Path(item['path']).unlink(missing_ok=True)
        if source!='suite':
            for profile in imported['profiles']:s.request_detection(profile['id'])
        message='代理由你自己配置' if source!='suite' else '对应代理已导入' if imported['proxy_imported'] else '未导入对应代理' if item['has_proxy'] else '无代理文件'
        history_message='聊天记录已合并导入' if include_history and history_mode=='merge' else '本机聊天记录已替换为导入文件' if include_history else '未导入聊天记录' if item['has_history'] else '无聊天文件'
        return ok(profile=p,has_proxy=item['has_proxy'],source=source,proxy_message=message,history_message=history_message,history_imported=include_history,**imported)
    if path=='profiles/import/cancel' and method=='POST':
        async with s.lock:
            token=d.get('import_token');item=s.pending_imports.get(token)
            if item and _session_cookie_matches(item['session'],request.cookies.get('ag_session')):
                Path(item['path']).unlink(missing_ok=True);s.pending_imports.pop(token,None)
        return ok()
    if path=='profiles/import' and method=='POST':
        # Backwards compatible direct imports omit proxies unless explicitly requested.
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/'profile.tar.gz'
            await save_profile_upload(request,file)
            include_history=request.query.get('include_history')=='1';mode=request.query.get('history_mode','merge')
            if include_history and mode=='replace' and request.query.get('confirm_replace')!='1':raise ValueError('请明确确认覆盖本机聊天记录')
            async with s.lock:p=await s.import_account(file,request.query.get('include_proxy')=='1',include_history,mode)
        return ok(profile=p)
    if path=='profiles/export' and method=='GET':
        p_id=request.query.get('id'); s.profiles.profile_dir(p_id)
        format=request.query.get('format','suite')
        if format not in ('suite','cpa','sub2api'):raise ValueError('不支持的导出格式')
        export_tmp=None;export_file=None;json_data=None
        async with s.lock:
            await s.ensure_switch_allowed()
            include_proxy=format=='suite' and request.query.get('include_proxy')=='1'
            option=request.query.get('include_history','0')
            if option not in ('0','1'):raise ValueError('是否导出聊天记录必须为 0 或 1')
            include_history=format=='suite' and option=='1'
            profile=s.profiles.get_profile(p_id)
            raw_node=s.proxies.get_proxy(profile.get('proxy_id')) if include_proxy and profile.get('proxy_id') else None
            if include_proxy and not raw_node:raise ValueError('此配置没有可导出的对应代理')
            node=s.proxies.export_node_payload(raw_node) if raw_node is not None else None
            if p_id==s.active and not s.sessions.in_progress():await asyncio.to_thread(s.profiles.save_active_to_profile,p_id)
            if format!='suite':
                from external_import import export_external
                exported=await asyncio.to_thread(export_external,s.profiles,p_id,format)
                json_data=json.dumps(exported,ensure_ascii=False,indent=2).encode('utf-8')
            else:
                export_tmp=tempfile.TemporaryDirectory(prefix='agy-export-')
                export_file=Path(export_tmp.name)/'profile.tar.gz'
                try:
                    await asyncio.to_thread(s.profiles.export_profile,p_id,export_file,node,include_history)
                except Exception:
                    export_tmp.cleanup();raise
        suffix='tar.gz' if format=='suite' else 'json'
        content_type='application/gzip' if format=='suite' else 'application/json'
        headers={'Content-Disposition':'attachment; filename="%s_%s.%s"'%(format,p_id,suffix),'Cache-Control':'no-store'}
        if json_data is not None:
            return web.Response(body=json_data,content_type=content_type,headers=headers)
        try:
            headers['Content-Length']=str(export_file.stat().st_size)
            response=web.StreamResponse(status=200,headers={**headers,'Content-Type':content_type})
            await response.prepare(request)
            with export_file.open('rb') as stream:
                while True:
                    chunk=await asyncio.to_thread(stream.read,65536)
                    if not chunk:break
                    await response.write(chunk)
            await response.write_eof()
            return response
        finally:
            if export_tmp is not None:export_tmp.cleanup()
    if path=='proxies':
        if method=='GET': return web.json_response([s.proxy_public(p) for p in s.proxies.list_proxies()])
        if method=='POST':
            async with s.lock: p=await asyncio.to_thread(s.proxies.add_from_input,d)
            return ok(proxy=s.proxy_public(p))
        if method=='DELETE':
            px=request.query.get('id')
            async with s.lock:
                if any(p.get('proxy_id')==px for p in s.profiles.list_profiles()): raise ValueError('代理仍绑定在档案中，请先解除绑定')
                dependents=s.proxies.dependent_proxies(px)
                if dependents:
                    names='、'.join(item['name'] for item in dependents[:5])
                    raise ValueError(f'此代理正被其他节点作为前置跳板使用（{names}），请先解除链式引用')
                s.proxies.delete_proxy(px)
            return ok()
    if path=='proxies/core' and method=='GET':
        return ok(**(await asyncio.to_thread(s.singbox_manager().status)))
    if path=='proxies/core/install' and method=='POST':
        install_lock=getattr(s,'_singbox_lock',None) or s.lock
        async with install_lock:
            proxy_id=str(d.get('proxy_id') or '').strip()
            proxy_target=None
            if proxy_id:
                item=s.proxies.get_proxy(proxy_id)
                if not item: raise ValueError('所选下载代理不存在')
                proxy_target=s.proxies.resolve_target(item,config=s.cfg)
            status=await s.singbox_manager().install_latest(proxy_target=proxy_target)
        return ok(**status)
    if path=='proxies/detail' and method=='GET':
        async with s.lock:
            item=s.proxies.get_proxy(request.query.get('id'))
            if not item:raise ValueError('代理节点不存在')
            proxy=s.proxy_public(item,reveal_password=request.query.get('reveal_password')=='1')
            if request.query.get('include_link')=='1':proxy['link']=s.proxies.get_proxy_link(item)
            bound=[dict(id=p['id'],name=p['name']) for p in s.profiles.list_profiles() if p.get('proxy_id')==item['id']]
            dependents=[dict(id=dep['id'],name=dep['name']) for dep in s.proxies.dependent_proxies(item['id'])]
        return ok(proxy=proxy,bound_profiles=bound,dependent_proxies=dependents)
    if path=='proxies/update' and method=='POST':
        proxy_id=d.get('id')
        fields={key:value for key,value in d.items() if key!='id'}
        async with s.lock:
            await s.ensure_switch_allowed()
            candidate=s.proxies.prepare_update(proxy_id,fields)
            item=s.proxies.get_proxy(proxy_id)
            connection_changed=any(
                (s.proxies.normalize_protocol(item.get(key))!=s.proxies.normalize_protocol(candidate.get(key)))
                if key=='protocol'
                else ((item.get(key) or {})!=(candidate.get(key) or {}) if key=='config'
                      else (str(item.get(key) or '')!=str(candidate.get(key) or '') if key=='upstream_proxy_id'
                            else item.get(key)!=candidate.get(key)))
                for key in ('protocol','host','port','username','password','config','upstream_proxy_id')
            )
            active=s.profiles.get_profile(s.active)
            running=bool(s.supervisor.process and s.supervisor.process.poll() is None)
            active_proxy_id=active.get('proxy_id') if active else None
            active_uses_node=bool(active_proxy_id and s.proxies.chain_contains(active_proxy_id,proxy_id))
            if connection_changed and running and active_uses_node:
                return web.json_response(dict(ok=False,error='此节点（或其下游链式代理）正被当前 IDE 使用。请先停止 IDE，再修改连接信息；节点 ID 和绑定保持原值。',requires_stop=True),status=409)
            has_live_bridge=s.outbound_bridge is not None
            has_cli_launcher=bool(s.profiles.cli_proxy and s.session_ops.runtime() and s.profiles.cli_proxy.records)
            affects_cli=bool(connection_changed and active_uses_node and (has_live_bridge or has_cli_launcher))
            previous=copy.deepcopy(item)
            if affects_cli:
                native=s.session_ops.runtime()
                if native:await asyncio.to_thread(s.profiles.cli_credentials.stop,native)
            updated=await asyncio.to_thread(s.proxies.update_proxy,proxy_id,fields)
            if affects_cli:
                try:await s.prepare_engine_proxy(active)
                except Exception:
                    item.clear();item.update(previous);s.proxies._save()
                    try:await s.prepare_engine_proxy(active)
                    except Exception:pass
                    raise ValueError('可能是共用代理桥重建失败，节点原配置已恢复，请检查后台运行状态')
            if connection_changed:
                for p in s.profiles.list_profiles():
                    if p.get('proxy_id') and s.proxies.chain_contains(p['proxy_id'],proxy_id):
                        s.diagnostics.pop(p['id'],None)
                s._auth_cache=None
        return ok(proxy=s.proxy_public(updated),connection_changed=connection_changed)
    if path=='proxies/test' and method=='POST': return web.json_response(await asyncio.to_thread(s.proxies.test_proxy,d.get('proxy_id')))
    if path=='proxies/import-links' and method=='POST':
        async with s.lock: nodes=await asyncio.to_thread(s.proxies.import_links,d.get('links',''))
        return ok(proxies=[s.proxy_public(node) for node in nodes])
    if path=='system/core-status' and method=='GET':
        await s.refresh_runtime_status()
        proc=s.supervisor.process
        file=Path(s.cfg['antigravity_bin'])
        installed=bool(s.discovered['binary']) if s.discovery_enabled else s.supervisor.installed()
        installations=s.discovered['installations']
        diagnostic=None if installed else next(
            (item for item in installations if not item.get('usable') and item.get('code')!='missing' and item.get('reason')!='没有可执行的反重力本体'),
            None,
        )
        return ok(installed=installed,usable=installed,button_label='卸载反重力' if installed else '安装反重力',binary_path=s.discovered['binary'] if s.discovery_enabled else str(file),
            installations=installations,diagnostic=diagnostic,size_mb=round(file.stat().st_size/1024/1024,1) if file.exists() else 0,running=bool(proc and proc.poll() is None),active_port=s.supervisor.active_port,install_state=s.installer.state,managed=s.installer.managed_directory() in file.resolve().parents)
    if path=='system/discover' and method=='POST':
        if d.get('clear_ignore') or d.get('capture'):
            async with s.lock:
                s.profiles.native_runtime.clear_ignored_login()
                s.profiles.native_runtime._login_observation=None
        await s.refresh_existing()
        return ok(discovered=s.discovered)
    if path=='system/auth-status' and method=='GET':
        from auth_probe import auth_status
        return ok(**(await auth_status(s,force=request.query.get('force')=='1')))
    if path=='system/install-core' and method=='POST':
        async with s.lock:
            await s.ensure_switch_allowed()
            s.installer.start()
        return ok(state=s.installer.state,message='安装任务已提交')
    if path=='system/uninstall-core' and method=='POST':
        async with s.lock:
            if s.launch_task and not s.launch_task.done():raise ValueError('正在启动档案，请等待完成')
            if s.installer.task and not s.installer.task.done():raise ValueError('已有本体操作正在进行')
            await s.stop_and_save()
            if s.discovery_enabled:
                from discovery import engine_processes
                from process_tracking import ExistingProcess,stop_process
                binary=Path(s.supervisor.antigravity_bin).resolve()
                for info in await asyncio.to_thread(engine_processes):
                    if Path(info['executable']).resolve()==binary:await asyncio.to_thread(stop_process,ExistingProcess(info))
            s.installer.start_uninstall()
        return web.json_response(dict(ok=True,state=s.installer.state),status=202)
    if path=='system/install-core/status' and method=='GET': return ok(state=s.installer.state)
    if path=='system/stop' and method=='POST':
        async with s.lock:
            await s.ensure_switch_allowed()
            await s.stop_and_save()
            s.cfg['engine_stopped']=True;s.login_environment_open=False;s.persist()
        return ok()
    if path=='system/restart' and method=='POST':
        s.request_start(s.active,restart=True)
        return web.json_response(dict(ok=True,status='starting'),status=202)
    if path=='system/start' and method=='POST':
        if s.cfg.get('native_logged_out') or not s.active:s.request_open_login()
        else:s.request_start(s.active)
        return web.json_response(dict(ok=True,status='starting'),status=202)
    if path=='system/focus' and method=='POST':
        proc=s.supervisor.process
        if not proc or proc.poll() is not None:
            await s.refresh_runtime_status()
            proc=s.supervisor.process
        focused=False
        running=bool(proc and proc.poll() is None)
        if running and getattr(proc,'pid',None):
            focused=await asyncio.to_thread(focus_process_window,proc.pid)
        return ok(focused=focused,running=running)
    if path=='system/window' and method=='POST':
        action=d.get('action','show')
        if action not in ('show','hide'):raise ValueError('不支持的窗口操作')
        target_path=d.get('path')
        if target_path is not None:
            if not isinstance(target_path,str) or not target_path.startswith('/') or target_path.startswith('//'):
                raise ValueError('窗口路径必须为站内相对路径')
        handled=False
        if callable(s.on_window_action):
            handled=bool(await asyncio.to_thread(s.on_window_action,action,target_path))
        return ok(handled=handled,action=action)
    if path=='system/windows-guard':
        if not IS_WINDOWS:raise ValueError('该设置仅支持 Windows 本地模式')
        from platform_support.win_shortcuts import restore_shortcuts, shortcut_status, takeover_shortcuts
        if method=='GET':
            sc=await asyncio.to_thread(shortcut_status,s.data,s.cfg.get('antigravity_bin'))
            return ok(enforce_managed_launch=bool(s.cfg.get('enforce_managed_launch',False)),
                      overlay_enabled=bool(s.cfg.get('overlay_enabled',False)),shortcuts=sc)
        if method=='POST':
            async with s.lock:
                changed=False
                if 'enforce_managed_launch' in d:
                    s.cfg['enforce_managed_launch']=bool(d['enforce_managed_launch']);changed=True
                if 'overlay_enabled' in d:
                    s.cfg['overlay_enabled']=bool(d['overlay_enabled']);changed=True
                if changed:s.persist()
                action=d.get('shortcuts')
                sc_result=None
                if action=='takeover':
                    sc_result=await asyncio.to_thread(takeover_shortcuts,s.data,SUITE_DIR,s.cfg.get('antigravity_bin'),
                        port=s.cfg.get('listen_port'))
                elif action=='restore':
                    sc_result=await asyncio.to_thread(restore_shortcuts,s.data)
            sc=await asyncio.to_thread(shortcut_status,s.data,s.cfg.get('antigravity_bin'))
            return ok(enforce_managed_launch=bool(s.cfg.get('enforce_managed_launch',False)),
                      overlay_enabled=bool(s.cfg.get('overlay_enabled',False)),shortcuts=sc,action_result=sc_result)
    if path=='system/service-restart/status' and method=='GET':return ok(**s.service_restart.status())
    if path=='system/service-restart' and method=='POST':
        return web.json_response(dict(ok=True,**await s.service_restart.start()),status=202)
    if path=='system/config':
        from privacy import (
            external_link_client_config,
            validate_external_link_allowlist,
            validate_external_link_policy,
        )
        if method=='GET':
            link_cfg=external_link_client_config(s.cfg)
            return ok(
                **{k:s.cfg.get(k) for k in ['listen_host','listen_port','auth_user']},
                external_link_policy=link_cfg['policy'],
                external_link_allowlist=link_cfg['allowlist'],
                external_link_default_allowlist=link_cfg['default_allowlist'],
                external_link_protected_domains=link_cfg['protected_domains'],
            )
        if method=='POST':
            async with s.lock,s.auth_lock:
                port=d.get('listen_port',s.cfg['listen_port'])
                if not 1<=int(port)<=65535: raise ValueError('端口必须在 1–65535 范围内')
                changed_user=d.get('auth_user',s.cfg['auth_user']).strip()
                if not changed_user: raise ValueError('用户名不能为空')
                password=d.get('auth_pass')
                if password and len(password)<12: raise ValueError('新密码至少需要 12 个字符')
                from security_api import commit_security
                updates={}
                if 'external_link_policy' in d:
                    updates['external_link_policy']=validate_external_link_policy(d.get('external_link_policy'))
                if 'external_link_allowlist' in d:
                    updates['external_link_allowlist']=validate_external_link_allowlist(d.get('external_link_allowlist'))
                if password or changed_user!=s.cfg['auth_user']:
                    from security_api import verify_current
                    updates.update(await verify_current(s,request,d))
                    updates['session_secret']=secrets.token_hex(32)
                if password:
                    updates['auth_password_hash']=await asyncio.to_thread(hash_password,password)
                    (s.data/'initial-credentials.txt').unlink(missing_ok=True)
                changed=int(port)!=s.cfg['listen_port'];updates.update(listen_port=int(port),auth_user=changed_user)
                commit_security(s,updates,keep_transport=request.transport)
            return ok(restart_required=changed)
    if path=='system/external-links':
        from privacy import (
            external_link_client_config,
            validate_external_link_allowlist,
            validate_external_link_policy,
        )
        if method=='GET':
            return ok(**external_link_client_config(s.cfg))
        if method=='POST':
            async with s.lock,s.auth_lock:
                from security_api import commit_security
                updates={}
                if 'policy' in d:
                    updates['external_link_policy']=validate_external_link_policy(d.get('policy'))
                if 'allowlist' in d:
                    updates['external_link_allowlist']=validate_external_link_allowlist(d.get('allowlist'))
                if updates:
                    commit_security(s,updates,keep_transport=request.transport)
            return ok(**external_link_client_config(s.cfg))
    if path=='system/external-links/allow' and method=='POST':
        from privacy import external_link_client_config, normalize_link_domain
        raw_target=d.get('domain')
        if not raw_target and isinstance(d.get('url'),str):
            raw_target=urlsplit(d['url'].strip()).hostname or ''
        domain=normalize_link_domain(raw_target)
        async with s.lock,s.auth_lock:
            from security_api import commit_security
            current=external_link_client_config(s.cfg)['allowlist']
            if domain not in current:
                if len(current)>=200: raise ValueError('自定义信任域名数量不能超过 200 个')
                current=current+[domain]
                commit_security(s,{'external_link_allowlist':current},keep_transport=request.transport)
        return ok(domain=domain,**external_link_client_config(s.cfg))
    if path=='system/external-links/remove' and method=='POST':
        from privacy import external_link_client_config
        target=str(d.get('domain') or '').strip().lower().rstrip('.')
        if not target: raise ValueError('请指定要移除的域名')
        async with s.lock,s.auth_lock:
            from security_api import commit_security
            current=[item for item in external_link_client_config(s.cfg)['allowlist'] if item!=target]
            commit_security(s,{'external_link_allowlist':current},keep_transport=request.transport)
        return ok(**external_link_client_config(s.cfg))
    if path.startswith('system/security/'):
        from security_api import security_api
        return await security_api(request,s,path,d)
    if path.startswith('auth/google/'):
        from oauth import google_api
        return await google_api(request,s,path,d)
    raise web.HTTPNotFound()

async def save_profile_upload(request,file,max_bytes=512*1024*1024):
    if request.content_type!='multipart/form-data':raise ValueError('请上传配置压缩包')
    reader=await request.multipart();field=await reader.next()
    if not field or field.name!='file':raise ValueError('请上传 file 字段')
    size=0
    with Path(file).open('wb') as output:
        os.chmod(file,0o600)
        while True:
            chunk=await field.read_chunk()
            if not chunk:break
            size+=len(chunk)
            if size>max_bytes:raise ValueError('上传文件超过 %dMB 限制'%(max_bytes//1024//1024))
            output.write(chunk)
    if not size:raise ValueError('上传文件为空')

async def page(request):
    s=request.app['state']
    if request.path=='/__suite/native/control':
        if request.method!='POST' or request.content_type!='application/json':raise web.HTTPBadRequest()
        data=await request.json()
        if not isinstance(data,dict):raise web.HTTPBadRequest()
        spec=s.native_controls.authorize(request,data)
        if not spec:raise web.HTTPForbidden()
        if s.updater.busy() or s.service_restart.busy():return web.json_response(dict(ok=False,error='项目正在更新或后台正在重启'),status=409)
        operation=data.get('operation');fields=data.get('fields',{})
        if not isinstance(fields,dict):raise web.HTTPBadRequest()
        if operation=='status':
            await s.refresh_runtime_status()
            return web.json_response(dict(ok=True,**s.native_controls.minimal_status()))
        if operation=='ready':
            current=s.session_ops.runtime()
            if not current or current.get('id')!=spec['id']:raise web.HTTPForbidden()
            s.session_ops.desktop_status['renderer_ready']=True
            s.session_ops.desktop_status['renderer_guard_version']=fields.get('guard_version',1)
            return web.json_response(dict(ok=True))
        current=s.session_ops.runtime()
        if current and current.get('id')!=spec['id']:return web.json_response(dict(ok=False,error='此窗口不是当前配置的运行环境，请返回配置面板'),status=409)
        if operation=='auth-status':
            from auth_probe import auth_status
            return web.json_response(dict(ok=True,**(await auth_status(s))))
        if operation=='begin':
            async with s.lock:
                await s.ensure_switch_allowed()
                return web.json_response(dict(ok=True,intent_id=s.session_ops.begin(spec,'native')))
        if operation=='complete':
            async with s.lock:
                identifier=await s.session_ops.complete(fields.get('intent_id',''),fields.get('valid_auth',False))
                return web.json_response(dict(ok=True,profile_id=identifier))
        if operation=='exit':return web.json_response(dict(ok=True,state=s.request_exit(fields.get('profile_id'))),status=202)
        if operation=='switch':
            identifier=fields.get('profile_id')
            if not any(p['id']==identifier for p in s.profiles.list_profiles()):raise web.HTTPBadRequest()
            s.request_start(identifier, clear_third_party_config=bool(fields.get('clear_third_party_config', False)))
            return web.json_response(dict(ok=True),status=202)
        if operation=='restart':s.request_start(s.active,restart=True);return web.json_response(dict(ok=True),status=202)
        raise web.HTTPBadRequest()
    if request.path in (
        '/__suite/floating.js','/__suite/privacy.js','/__suite/proxy-editor.js','/__suite/security.js',
        '/__suite/portal-ui.js','/__suite/portal.js','/__suite/transfer-feedback.js','/__suite/core-toggle.js',
        '/__suite/service-restart.js','/__suite/update.js','/__suite/logout-guard.js','/__suite/stream-transport.js',
        '/__suite/ide-ready.js','/__suite/runtime-watch.js',
    ):
        return web.FileResponse(s.static/request.path.rsplit('/',1)[1],headers={'Content-Type':'application/javascript; charset=utf-8'})
    if request.path=='/__suite/native-stream':
        from stream_transport import subscription
        return await subscription(request)
    if request.path=='/__suite/portal.css': return web.FileResponse(s.static/'portal.css',headers={'Content-Type':'text/css; charset=utf-8'})
    if request.path=='/__suite/portal' or (request.path=='/' and 'portal' in request.query):
        return web.FileResponse(s.static/'portal.html',headers={'Cache-Control':'no-store','Content-Type':'text/html; charset=utf-8'})
    if request.path.startswith('/__suite/'): raise web.HTTPNotFound()
    if request.path=='/' and request.method in ('GET','HEAD'):
        await s.refresh_runtime_status()
        if not s.supervisor.active_port or not (s.supervisor.process and s.supervisor.process.poll() is None):
            raise web.HTTPFound('/?portal=1')
    if s.native_requires_restart or (s.cfg.get('native_logged_out') and not s.login_environment_open):
        if request.method in ('GET','HEAD'):raise web.HTTPFound('/?portal=1')
        return web.json_response(dict(ok=False,error='当前原生会话未登录，或需要按该配置的代理重新启动，请在配置页面选择账号'),status=409)
    return await proxy(request)

async def resources(app):
    s=app['state']
    connector_kwargs=dict(limit=256,limit_per_host=0)
    if sys.version_info<(3,12,7):connector_kwargs['enable_cleanup_closed']=True
    s.http=aiohttp.ClientSession(connector=aiohttp.TCPConnector(**connector_kwargs),
                                 timeout=aiohttp.ClientTimeout(total=None,sock_connect=10),
                                 auto_decompress=False,cookie_jar=aiohttp.DummyCookieJar(),trust_env=False)
    s.stream_http=aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=64),timeout=aiohttp.ClientTimeout(total=None,sock_connect=10),
                                 auto_decompress=False,cookie_jar=aiohttp.DummyCookieJar(),trust_env=False)
    boot=None
    if s.discovery_enabled:
        if not s.updater.busy() and s.profiles.get_profile(s.active):
            try:
                await s.prepare_engine_proxy(s.profiles.get_profile(s.active))
            except Exception:
                logging.warning('启动预备出站代理桥失败，将在刷新后重试', exc_info=True)
        await s.refresh_existing(import_logins=True)
        if not s.updater.busy():await s.session_ops.protect_existing()
        if not s.updater.busy():await s.initialize_account_layout()
        if not s.updater.busy() and s.profiles.get_profile(s.active):
            try:
                await s.prepare_engine_proxy(s.profiles.get_profile(s.active))
            except Exception as exc:
                s.last_error=str(exc)
                logging.error('启动初始化出站代理桥失败，控制中心将继续启动以便排查：%s', exc, exc_info=True)
        elif not s.updater.busy() and s.session_ops.runtime():
            try:
                await s.prepare_engine_proxy(dict(id=None,proxy_id=s.cfg.get('login_proxy_id')))
            except Exception as exc:
                s.last_error=str(exc)
                logging.error('启动初始化登录代理桥失败，控制中心将继续启动以便排查：%s', exc, exc_info=True)
        s.discovery_running=True
        async def scan_existing():
            while s.discovery_running:
                await asyncio.sleep(3)
                if s.busy or s.starting_profile_id or (s.installer.task and not s.installer.task.done()):continue
                try:await s.refresh_existing()
                except Exception:logging.error('已有反重力配置扫描失败，请检查目录权限')
        s.discovery_task=asyncio.create_task(scan_existing())
    async def autoboot():
        try:
            if s.cfg.get('login_environment') and s.sessions.state.get('waiting'):
                if s.cfg.get('engine_stopped'):return
                s.request_open_login();return
            if s.cfg.get('native_logged_out'):return
            resumed=s.cfg.pop('restart_resume_profile_id',None)
            if resumed:s.persist()
            if s.cfg.get('engine_stopped') and not resumed:return
            target=resumed or s.active
            if target and not s.profiles.get_profile(target):return
            common=s.profiles.native_runtime
            migrate=bool(common.selected and target and (not common.binding or common.binding['profile_id']!=target))
            running_adopted=bool(s.supervisor.process and s.supervisor.process.poll() is None)
            if target and ((not s.supervisor.active_port and not running_adopted) or migrate):
                s.request_start(target,restart=migrate)
        except Exception as e: s.last_error=str(e); logging.error('自动启动当前档案失败：%s',e)
    if s.active or s.cfg.get('restart_resume_profile_id'): boot=asyncio.create_task(autoboot())
    elif s.cfg.get('login_environment'):boot=asyncio.create_task(autoboot())
    yield
    s.discovery_running=False
    if s.discovery_task:
        s.discovery_task.cancel();await asyncio.gather(s.discovery_task,return_exceptions=True)
    if boot and not boot.done():
        await boot
    if s.launch_task and not s.launch_task.done(): await s.launch_task
    if s.exit_task and not s.exit_task.done():await s.exit_task
    for task in s.detection_tasks.values():
        if not task.done(): task.cancel()
    await asyncio.gather(*s.detection_tasks.values(),return_exceptions=True)
    if s.installer.task and not s.installer.task.done():
        s.installer.task.cancel(); await asyncio.gather(s.installer.task,return_exceptions=True)
    async with s.lock:
        if s.should_preserve_antigravity_on_exit():
            await s.detach_for_update()
        else:
            await s.stop_and_save()
            await asyncio.to_thread(s.supervisor.close)
    await s.http.close()
    await s.stream_http.close()
    if s.outbound_bridge: await s.outbound_bridge.close()
    for item in s.pending_imports.values():Path(item['path']).unlink(missing_ok=True)
    s.pending_imports.clear()
    s.pending_mfa.clear()

async def shutting_down(app):
    s=app['state']
    if s.profiles.cli_proxy:s.profiles.cli_proxy.suspend()
    s.supervisor._running=False
    s.supervisor.is_restarting=True
    await asyncio.gather(*[ws.close(code=1001,message=b'backend restarting') for ws in list(getattr(s,'native_stream_sockets',set()))],return_exceptions=True)

def create_app(cfg=None,profile_mgr=None,supervisor=None):
    cfg=cfg or load_config()
    app=web.Application(middlewares=[privacy_guard,guard],client_max_size=512*1024*1024)
    app['state']=SuiteState(cfg,profile_mgr,supervisor)
    app.router.add_route('*','/__suite/api/{tail:.*}',api)
    app.router.add_route('*','/{path:.*}',page)
    app.cleanup_ctx.append(resources)
    app.on_shutdown.append(shutting_down)
    return app

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    config=load_config()
    web.run_app(create_app(config),host=config['listen_host'],port=int(config['listen_port']),access_log=None)
