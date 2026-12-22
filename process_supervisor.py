import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import tempfile
import hashlib
from pathlib import Path
from discovery import engine_processes,config_dir_for
from platform_support.fs import ensure_private_dir, open_log_nofollow, safe_ensure_dir
from platform_support.win32 import wait_lockfile_released, win_stop_credential_writers
from platform_support.win_cred import is_windows_native_home
from process_tracking import ExistingProcess,stop_process,process_ports,process_csrf_token

IS_WINDOWS = sys.platform == 'win32'


def _same_path(left, right):
    try:
        a, b = str(Path(left).resolve()), str(Path(right).resolve())
    except OSError:
        a, b = str(left), str(right)
    return a.lower() == b.lower() if IS_WINDOWS else a == b

_RESERVED_LAUNCH_PREFIXES = (
    '--proxy-server',
    '--proxy-bypass-list',
    '--proxy-pac-url',
    '--no-proxy-server',
    '--user-data-dir',
    '--force-webrtc-ip-handling-policy',
)


def resolve_compatible_launch_args(runtime_home, data_dir=None, extra_args=None):
    """Collect safe extra Antigravity launch flags (Powertools CDP flag, shortcut backups, user config)."""
    result = []
    seen_flags = set()

    def _add(flag):
        text = str(flag or '').strip()
        if not text.startswith('--') or any(ch in text for ch in ('\r', '\n', '\0')):
            return
        lower = text.lower()
        if any(lower == prefix or lower.startswith(prefix + '=') for prefix in _RESERVED_LAUNCH_PREFIXES):
            return
        key = lower.split('=', 1)[0]
        if key not in seen_flags:
            seen_flags.add(key)
            result.append(text)

    if isinstance(extra_args, (list, tuple)):
        for item in extra_args:
            _add(item)

    if data_dir:
        try:
            from platform_support.win_shortcuts import preserved_shortcut_args
            for flag in preserved_shortcut_args(data_dir):
                _add(flag)
        except Exception:
            pass

    if runtime_home is not None:
        try:
            powertools_dir = Path(runtime_home) / '.gemini' / 'config' / 'plugins' / 'agy-powertools'
            if powertools_dir.is_dir():
                _add('--remote-debugging-port=0')
        except OSError:
            pass

    return result


class ProcessSupervisor:
    def __init__(self,antigravity_bin='/opt/Antigravity/antigravity',display=':99',log_path=None,runtime_home=None,data_dir=None,extra_args=None):
        self.antigravity_bin=antigravity_bin
        self.display=display
        self.runtime_home=Path(runtime_home or Path.home())
        self.data_dir=Path(data_dir) if data_dir is not None else None
        self.extra_args=list(extra_args) if isinstance(extra_args,(list,tuple)) else []
        self.log_path=Path(log_path or self.runtime_home/'.config/Antigravity/logs/main.log')
        self.process=None; self.active_port=None; self.active_scheme=None; self.current_proxy_url=None
        self.is_restarting=False; self.last_error=''; self._running=True
        self.exit_sequence=0
        self._lock=threading.RLock(); self._monitor_thread=None; self._xvfb=None
        self._temp=None
        self.native=False;self.run_uid=None;self.session_env={};self.config_dir=self.runtime_home/'.config/Antigravity'
    def set_home(self, home):
        self.runtime_home=Path(home)
        self.native=False;self.run_uid=None;self.session_env={}
        self.config_dir=self.runtime_home/'.config/Antigravity'
        self.log_path=self.config_dir/'logs/main.log'
    def configure_native(self, profile):
        self.runtime_home=Path(profile['native_home']);self.config_dir=Path(profile['native_config_dir'])
        self.log_path=self.config_dir/'logs/main.log';self.native=True
        self.run_uid=profile['native_uid'];self.display=profile['native_display']
        self.session_env=profile.get('native_env',{})
    def find_existing(self):
        for info in engine_processes():
            proc_home = info['env'].get('HOME') or info['env'].get('USERPROFILE') or ''
            if (_same_path(info['executable'], self.antigravity_bin)
                    and _same_path(proc_home, self.runtime_home)
                    and _same_path(config_dir_for(info), self.config_dir)):
                if self.run_uid is None or info['uid']==self.run_uid:return info
        return None
    def adopt_existing(self):
        with self._lock:
            if self.process and self.process.poll() is None:return True
            existing=self.find_existing()
            if not existing:return False
            self.process=ExistingProcess(existing);self.active_port=self.detect_port_from_log()
            if not self.active_port:self.active_scheme=None
            from process_tracking import process_environment
            arg_proxy=next((a.split('=',1)[1] for a in existing.get('args',[]) if a.startswith('--proxy-server=') and a.split('=',1)[1]),None)
            environment=process_environment(existing,('https_proxy','HTTPS_PROXY'))
            self.current_proxy_url=arg_proxy or environment.get('https_proxy') or environment.get('HTTPS_PROXY')
            self._start_monitor()
            return True
    def refresh_runtime(self,adopt=True):
        """Observe external opens/closes without launching a replacement process."""
        with self._lock:
            if self.is_restarting:return
            if self.process and self.process.poll() is not None:
                self.process=None;self.active_port=None;self.active_scheme=None;self.exit_sequence+=1
            if self.process is None and adopt:self.adopt_existing()
            if self.process and self.process.poll() is None:
                self.active_port=self.detect_port_from_log()
                if not self.active_port:self.active_scheme=None
    def _start_monitor(self):
        if not self._monitor_thread or not self._monitor_thread.is_alive():
            self._monitor_thread=threading.Thread(target=self._monitor_loop,daemon=True);self._monitor_thread.start()
    def installed(self):
        path = Path(self.antigravity_bin)
        if IS_WINDOWS:
            return path.is_file()
        return path.is_file() and os.access(path,os.X_OK)
    def ensure_xvfb(self):
        if IS_WINDOWS:
            return
        if self._xvfb and self._xvfb.poll() is None: return
        try:
            environment=dict(os.environ,**self.session_env)
            r=subprocess.run(['xdpyinfo','-display',self.display],env=environment,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=3)
            if r.returncode==0: return
        except FileNotFoundError: pass
        self._xvfb=subprocess.Popen(['Xvfb',self.display,'-screen','0','1280x800x24','-nolisten','tcp'],
                                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        time.sleep(.6)
        if self._xvfb.poll() is not None: raise RuntimeError('虚拟显示器启动失败，请检查 Xvfb 和 DISPLAY')
    def csrf_token(self):
        if not self.process or self.process.poll() is not None: return None
        return process_csrf_token(self.process.pid)
    def detect_port_from_log(self):
        if not self.process or self.process.poll() is not None or not self.log_path.exists(): return None
        try:
            with self.log_path.open('rb') as f:
                f.seek(max(0,self.log_path.stat().st_size-131072))
                content=f.read().decode('utf-8',errors='ignore')
        except OSError:
            return None
        owned=process_ports(self.process.pid)
        for line in reversed(content.splitlines()):
            lower=line.lower()
            if 'host bridge' in lower or 'host_bridge_url' in lower: continue
            for scheme,text in reversed(re.findall(r'(https?)://127\.0\.0\.1:(\d+)/',line)):
                p=int(text)
                if not 1<=p<=65535 or p not in owned: continue
                with socket.socket() as s:
                    s.settimeout(.15)
                    if s.connect_ex(('127.0.0.1',p))==0:
                        self.active_scheme=scheme
                        return p
        return None
    def start_antigravity(self,proxy_url=None):
        with self._lock:
            if self.process and self.process.poll() is None: return self.active_port
            if self.adopt_existing():
                for _ in range(30):
                    self.active_port=self.detect_port_from_log()
                    if self.active_port:return self.active_port
                    time.sleep(.3)
                raise RuntimeError('已有反重力实例未就绪；请查看它的原生运行日志')
            if not self.installed(): raise RuntimeError('反重力本体尚未安装')
            self.ensure_xvfb()
            ensure_private_dir(self.runtime_home, mode=0o700)
            env=os.environ.copy()
            if self.native:env.update(self.session_env)
            if self._temp:self._temp.cleanup()
            workspace=self.runtime_home/'workspace'
            user_arguments={}
            popen_kwargs={}
            if IS_WINDOWS:
                self._temp=None
                workspace.mkdir(exist_ok=True)
                env['USERPROFILE']=str(self.runtime_home)
                env['HOME']=str(self.runtime_home)
                if self.config_dir.parent.name.lower()=='roaming':
                    env['APPDATA']=str(self.config_dir.parent)
                popen_kwargs['creationflags']=getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0)
            else:
                # Chromium uses a Unix socket here; deeply nested HOME paths exceed 108 bytes.
                label=hashlib.sha256(str(self.runtime_home).encode()).hexdigest()[:8]
                self._temp=tempfile.TemporaryDirectory(prefix='agy-'+label+'-',dir='/tmp')
                env.update(HOME=str(self.runtime_home),DISPLAY=self.display,
                           XDG_CONFIG_HOME=str(self.config_dir.parent),XDG_DATA_HOME=str(self.runtime_home/'.local/share'),
                           XDG_CACHE_HOME=str(self.runtime_home/'.cache'),TMPDIR=self._temp.name)
                target_uid=self.run_uid if (self.run_uid is not None and self.run_uid!=os.geteuid()) else None
                safe_ensure_dir(workspace, mode=0o700, uid=target_uid)
                if target_uid is not None:
                    import pwd
                    account=pwd.getpwuid(self.run_uid)
                    user_arguments=dict(user=self.run_uid,group=account.pw_gid,extra_groups=[])
                    env['USER']=env['LOGNAME']=account.pw_name
                    os.chown(self._temp.name,self.run_uid,account.pw_gid)
                popen_kwargs['start_new_session']=True
            for k in ['http_proxy','https_proxy','all_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY']: env.pop(k,None)
            env['no_proxy']=env['NO_PROXY']='localhost,127.0.0.1,::1'
            if IS_WINDOWS:
                cmd=[self.antigravity_bin,'--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
                     '--user-data-dir='+str(self.config_dir)]
            else:
                cmd=[self.antigravity_bin,'--no-sandbox','--disable-gpu','--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
                     '--user-data-dir='+str(self.config_dir)]
            cmd.extend(resolve_compatible_launch_args(self.runtime_home, data_dir=self.data_dir, extra_args=self.extra_args))
            if proxy_url:
                for k in ['http_proxy','https_proxy','all_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY']: env[k]=proxy_url
                cmd.append('--proxy-server='+proxy_url)
            log=self.runtime_home/'antigravity-suite-engine.log' if self.native else self.runtime_home/'engine.log'
            fd=open_log_nofollow(log,0o600)
            with os.fdopen(fd,'ab') as out:
                self.process=subprocess.Popen(cmd,env=env,cwd=workspace,stdout=out,stderr=out,**popen_kwargs,**user_arguments)
            self.current_proxy_url=proxy_url; self.active_port=None; self.active_scheme=None; self.last_error=''
            for _ in range(90):
                if self.process.poll() is not None:
                    self.last_error='反重力进程退出，请查看 '+str(log)
                    raise RuntimeError(self.last_error)
                port=self.detect_port_from_log()
                if port:
                    self.active_port=port
                    self._start_monitor()
                    return port
                time.sleep(.5)
            self.last_error='启动超时，未检测到 Web IDE 端口；请查看 '+str(log)
            self.stop_antigravity()
            raise RuntimeError(self.last_error)
    def stop_antigravity(self):
        with self._lock:
            p=self.process
            if p is None:
                existing=self.find_existing()
                if existing:p=ExistingProcess(existing)
            self.process=None;self.active_port=None;self.active_scheme=None
            stop_process(p)
            if IS_WINDOWS:
                if self.native and is_windows_native_home(self.runtime_home):
                    win_stop_credential_writers(self.antigravity_bin)
                wait_lockfile_released(self.config_dir)
            if self._temp:self._temp.cleanup();self._temp=None
    def restart(self,proxy_url=None):
        self.is_restarting=True
        try:
            self.stop_antigravity(); return self.start_antigravity(proxy_url)
        finally: self.is_restarting=False
    def _monitor_loop(self):
        while self._running:
            if not self._running:break
            try:
                self.refresh_runtime()
            except Exception:
                logging.debug('后台监控循环发生临时异常，继续观测', exc_info=True)
            time.sleep(1)
    def detach(self):
        """Stop monitoring without terminating a running Antigravity instance."""
        self._running=False
        with self._lock:
            self.process=None;self.active_port=None;self.active_scheme=None
    def close(self):
        self._running=False
        self.stop_antigravity()
        if self._xvfb and self._xvfb.poll() is None:
            try: os.killpg(self._xvfb.pid,signal.SIGTERM); self._xvfb.wait(timeout=3)
            except (ProcessLookupError,subprocess.TimeoutExpired): pass
