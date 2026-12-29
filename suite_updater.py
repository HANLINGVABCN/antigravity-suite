"""Download official GitHub releases and hand off to an isolated update worker."""
import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import aiohttp
from config import RESOURCE_DIR, SUITE_DIR, atomic_json
from platform_support.fs import ensure_private_dir
from platform_support.win32 import is_pid_running
from service_control import detect_controller, is_worker_unit_active, launch_worker


REPOSITORY='HANLINGVABCN/antigravity-suite'
RELEASE_API='https://api.github.com/repos/'+REPOSITORY+'/releases/latest'
BUSY_PHASES={'queued','downloading','verifying','dependencies','backup','installing','restarting','rolling_back'}
PRIVATE={'data','profiles','runtime-home','shared-history','backups','core','.venv','.git','updates','__pycache__'}
PRIVATE_FILES={'config.json','profiles.json','proxies.json','initial-credentials.txt','.env','shared-native-runtime.json'}


def version_tuple(value):
    match=re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)',str(value))
    if not match:raise ValueError('发布版本格式无效')
    return tuple(map(int,match.groups()))


def safe_source_name(name):
    parts=PurePosixPath(name).parts
    if not parts or name.startswith('/') or '\\' in name or any(part in ('','..','.') for part in parts):
        raise ValueError('更新包包含不安全路径')
    if PRIVATE.intersection(parts) or any(part in PRIVATE_FILES for part in parts):
        raise ValueError('更新包不能包含运行配置、账号凭据或本体')
    if parts[0] not in {'.github','static','docs','examples','tests','tools','systemd','platform_support','packaging'} and len(parts)>1:
        raise ValueError('更新包包含未知源码目录')
    if PurePosixPath(name).suffix.lower() not in {'.py','.js','.css','.html','.md','.txt','.sh','.ini','.yml','.yaml','.toml','.conf','.service','.iss',''}:
        raise ValueError('更新包包含不支持的源码文件')
    return name


def extract_release(archive,source,version):
    source=Path(source);ensure_private_dir(source, mode=0o700)
    files={};total=0
    with zipfile.ZipFile(archive) as bundle:
        if len(bundle.infolist())>2000:raise ValueError('更新包文件数量超出限制')
        for item in bundle.infolist():
            if item.is_dir():continue
            if not item.filename.startswith('antigravity-suite/'):
                raise ValueError('不是本项目的更新包')
            name=safe_source_name(item.filename[len('antigravity-suite/'):])
            if name in files or item.external_attr>>16 & 0o170000==0o120000:
                raise ValueError('更新包包含重复文件或符号链接')
            if item.file_size>4*1024*1024:raise ValueError('更新包大小超出限制')
            target=source/name;ensure_private_dir(target.parent, mode=0o700)
            digest=hashlib.sha256();file_bytes=0
            with bundle.open(item,'r') as src, target.open('wb') as out:
                while True:
                    chunk=src.read(65536)
                    if not chunk:break
                    file_bytes+=len(chunk);total+=len(chunk)
                    if file_bytes>4*1024*1024 or total>64*1024*1024:raise ValueError('更新包大小超出限制')
                    digest.update(chunk);out.write(chunk)
            os.chmod(target,0o600)
            files[name]=digest.hexdigest()
    if any(name not in files for name in ('VERSION','server.py','config.py','requirements.txt','static/portal.html','update_worker.py','service_control.py')):
        raise ValueError('更新包缺少必要文件')
    if (source/'VERSION').read_text(encoding='utf-8').strip()!=version:raise ValueError('更新包版本与发布信息不一致')
    return files


def release_asset(release,name,max_size=32*1024*1024):
    tag=release['tag_name']
    asset=next((a for a in release.get('assets',[]) if a.get('name')==name and a.get('state','uploaded')=='uploaded'),None)
    if not asset:raise ValueError('此版本缺少可校验的官方更新附件：'+name)
    url=asset.get('browser_download_url','')
    expected='https://github.com/'+REPOSITORY+'/releases/download/'+tag+'/'+name
    if url!=expected or not isinstance(asset.get('size'),int) or not 0<asset['size']<=max_size:
        raise ValueError('发布附件来源或大小无效')
    return asset


def detect_windows_update_mode():
    """Return 'installer', 'portable', or None when running on Windows."""
    if sys.platform != 'win32' or not getattr(sys, 'frozen', False):
        return None
    exe_dir = Path(sys.executable).resolve().parent
    if (exe_dir / 'unins000.exe').is_file():
        return 'installer'
    return 'portable'


def _windows_asset_name(tag, mode):
    if mode == 'installer':
        return f'AntigravitySuite-{tag}-win64-setup.exe'
    return f'AntigravitySuite-{tag}-win64-portable.zip'


def _format_bytes(size):
    size = max(0, int(size or 0))
    if size >= 1024 * 1024:
        return f'{size / (1024 * 1024):.1f} MB'
    if size >= 1024:
        return f'{size / 1024:.0f} KB'
    return f'{size} B'


def _format_speed(bps):
    bps = max(0, int(bps or 0))
    if bps >= 1024 * 1024:
        return f'{bps / (1024 * 1024):.1f} MB/s'
    if bps >= 1024:
        return f'{bps / 1024:.0f} KB/s'
    return f'{bps} B/s'


def _launch_windows_detached(cmd, cwd=None):
    exe_name = Path(str(cmd[0])).name.lower() if cmd else ''
    is_console = exe_name in {'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe', 'cmd', 'cmd.exe'}
    flags = (
        getattr(subprocess, 'DETACHED_PROCESS', 0)
        | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
        | (getattr(subprocess, 'CREATE_NO_WINDOW', 0) if is_console else 0)
    )
    return subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


def _extract_portable_zip(archive, dest):
    dest = Path(dest)
    ensure_private_dir(dest, mode=0o700)
    total = 0
    with zipfile.ZipFile(archive) as bundle:
        if len(bundle.infolist()) > 10000:
            raise ValueError('便携更新包文件数量超出限制')
        for item in bundle.infolist():
            if item.is_dir():
                continue
            parts = PurePosixPath(item.filename).parts
            if not parts or item.filename.startswith('/') or '\\' in item.filename or any(p in ('', '.', '..') for p in parts):
                raise ValueError('便携更新包包含不安全路径')
            if parts[0] != 'AntigravitySuite':
                raise ValueError('不是本项目的 Windows 便携更新包')
            if item.external_attr >> 16 & 0o170000 == 0o120000:
                raise ValueError('便携更新包不能包含符号链接')
            target = dest.joinpath(*parts[1:])
            ensure_private_dir(target.parent, mode=0o700)
            with bundle.open(item, 'r') as src, target.open('wb') as out:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 512 * 1024 * 1024:
                        raise ValueError('便携更新包解压体积超过限制')
                    out.write(chunk)
    if not (dest / 'AntigravitySuite.exe').is_file():
        raise ValueError('便携更新包缺少 AntigravitySuite.exe')
    return dest


class SuiteUpdater:
    STALE_WORKER_GRACE_SECONDS = 15.0

    def __init__(self,state):
        self.state=state;self.root=state.data/'updates';self.status_file=self.root/'status.json'
        self.task=None;self.check_lock=asyncio.Lock();self.start_lock=asyncio.Lock();self.release=None
        self.checked_at=0;self.last_check_error=''
        self._progress_callback=None
        self.controller=detect_controller()
        self.windows_mode=detect_windows_update_mode()
        old=self._read_raw_status()
        if old.get('phase') in BUSY_PHASES:
            self._reconcile_job(old, on_startup=True)

    def current_version(self):
        path = RESOURCE_DIR / 'VERSION'
        if not path.is_file():
            path = SUITE_DIR / 'VERSION'
        return path.read_text(encoding='utf-8').strip()

    def _read_raw_status(self):
        try:return json.loads(self.status_file.read_text(encoding='utf-8'))
        except (OSError,ValueError):return dict(phase='idle',message='尚未执行更新')

    def _is_worker_alive(self, status):
        pid = status.get('worker_pid')
        job_id = str(status.get('job_id') or '')
        if pid == os.getpid():
            if self.controller and self.controller.get('kind') == 'systemd' and job_id:
                return is_worker_unit_active(job_id)
            return False
        if sys.platform == 'win32':
            return bool(pid and is_pid_running(pid))
        if pid:
            try:
                command = (Path('/proc') / str(pid) / 'cmdline').read_bytes()
                if job_id and job_id.encode() in command:
                    return True
            except OSError:
                pass
        if self.controller and self.controller.get('kind') == 'systemd' and job_id:
            return is_worker_unit_active(job_id)
        return False

    def _reconcile_job(self, status, *, on_startup=False):
        if status.get('phase') not in BUSY_PHASES:
            return status
        if not on_startup and self.task is not None and not self.task.done():
            return status
        completed_version = False
        if status.get('target_version'):
            try:
                completed_version = version_tuple(self.current_version()) >= version_tuple(status['target_version'])
            except ValueError:
                completed_version = False
        if completed_version:
            updated = dict(status, phase='success', message='已自动更新至 v' + self.current_version(), finished_at=time.time())
            atomic_json(self.status_file, updated)
            (self.root / 'update.lock').unlink(missing_ok=True)
            old_job_dir = self.root / str(status.get('job_id') or '')
            if status.get('job_id') and old_job_dir.is_dir():
                shutil.rmtree(old_job_dir, ignore_errors=True)
            return updated
        if not on_startup:
            updated_at = status.get('updated_at')
            if not isinstance(updated_at, (int, float)) or (time.time() - float(updated_at)) < self.STALE_WORKER_GRACE_SECONDS:
                return status
            if not status.get('worker_pid'):
                return status
        if not self._is_worker_alive(status):
            msg = (
                '可能是上次更新进程意外退出，请检查服务状态后重试'
                if on_startup
                else '更新进程已意外退出，已自动解除锁定，请查看更新日志后重试'
            )
            updated = dict(status, phase='error', message=msg, finished_at=time.time())
            atomic_json(self.status_file, updated)
            (self.root / 'update.lock').unlink(missing_ok=True)
            return updated
        return status

    def job_status(self):
        status = self._read_raw_status()
        if status.get('phase') in BUSY_PHASES:
            return self._reconcile_job(status, on_startup=False)
        return status

    def busy(self):return self.job_status().get('phase') in BUSY_PHASES

    def status(self):
        latest=self.release['tag_name'][1:] if self.release else None
        current=self.current_version()
        if self.windows_mode:
            supported = True
            support_reason = (
                'Windows 安装版一键更新：自动下载官方安装程序、校验 SHA-256、快速覆盖安装并重启控制中心（全程不关闭反重力，保留全部账号、代理与聊天记录）。'
                if self.windows_mode == 'installer'
                else 'Windows 便携版一键更新：自动下载官方便携包、校验 SHA-256、替换程序文件并重启控制中心（全程不关闭反重力，保留全部账号、代理与聊天记录）。'
            )
        elif self.controller:
            supported = bool(os.access(SUITE_DIR, os.W_OK))
            support_reason = '' if supported else '管理服务没有源码目录写权限，无法自动更新'
        else:
            supported = False
            support_reason = (
                '当前为 Windows 源码开发运行模式，不支持覆盖安装包自更新；请使用官方安装包或 git pull 更新'
                if sys.platform == 'win32'
                else '此部署未识别到可控制的 systemd 或 Supervisor 服务，请使用部署说明升级'
            )
        return dict(current_version=current,latest_version=latest,
            update_available=bool(latest and version_tuple(latest)>version_tuple(current)),
            supported=supported,
            support_reason=support_reason,
            update_mode=self.windows_mode or ('service' if self.controller else 'manual'),
            checked_at=self.checked_at,check_error=self.last_check_error,release_url=self.release.get('html_url') if self.release else None,
            notes=(self.release.get('body') or '')[:16000] if self.release else '',job=self.job_status())

    async def _download_once(self,url,dest,limit,expected_size=None,proxy_url=None,trust_env=False,on_progress=None):
        timeout=aiohttp.ClientTimeout(total=240,sock_connect=15)
        callback=on_progress or self._progress_callback
        async with aiohttp.ClientSession(timeout=timeout,trust_env=trust_env,cookie_jar=aiohttp.DummyCookieJar()) as client:
            async with client.get(url,headers={'User-Agent':'antigravity-suite-updater','Accept':'application/vnd.github+json'},allow_redirects=True,proxy=proxy_url) as response:
                if response.status!=200:raise ValueError('发布服务器暂时不可用，请稍后重试')
                final=urlsplit(str(response.url))
                if final.scheme!='https' or final.hostname not in {'api.github.com','github.com','release-assets.githubusercontent.com','objects.githubusercontent.com'}:
                    raise ValueError('更新附件跳转来源无效')
                total=expected_size or response.content_length
                size=0
                with Path(dest).open('wb') as output:
                    async for content in response.content.iter_chunked(65536):
                        size+=len(content)
                        if size>limit:raise ValueError('发布附件超过大小限制')
                        output.write(content)
                        if callback:
                            callback(size,total)
                if expected_size is not None and size!=expected_size:raise ValueError('发布附件下载不完整')
                if callback:
                    callback(size,total or size)

    async def _download(self,url,dest,limit,expected_size=None):
        trust_env = bool(sys.platform == 'win32' and self.state.is_local_mode())
        try:
            await self._download_once(url,dest,limit,expected_size=expected_size,trust_env=trust_env)
            return
        except Exception:
            if sys.platform != 'win32' or not self.state.is_local_mode():
                raise
        # On Windows local mode, try system proxy (WinINET / env), then active profile's bound proxy.
        from outbound_proxy import OutboundProxy, resolve_local_system_proxy
        sys_proxy = await asyncio.to_thread(resolve_local_system_proxy, self.state)
        if sys_proxy:
            try:
                if sys_proxy.startswith('http://'):
                    await self._download_once(url,dest,limit,expected_size=expected_size,proxy_url=sys_proxy,trust_env=False)
                else:
                    async with OutboundProxy(sys_proxy, data_dir=getattr(self.state, 'data', None), config=getattr(self.state, 'cfg', None)) as bridge:
                        await self._download_once(url,dest,limit,expected_size=expected_size,proxy_url=bridge.url,trust_env=False)
                return
            except Exception:
                pass
        active = self.state.profiles.get_profile(self.state.active) if getattr(self.state, 'active', None) else None
        if active and active.get('proxy_id'):
            upstream = self.state.proxy_target(active) if hasattr(self.state, 'proxy_target') else self.state.proxy_url(active)
        else:
            upstream = None
        if not upstream:
            raise ValueError('连接 GitHub 失败，请检查网络或代理设置后重试')
        async with OutboundProxy(upstream, data_dir=getattr(self.state, 'data', None), config=getattr(self.state, 'cfg', None)) as bridge:
            await self._download_once(url,dest,limit,expected_size=expected_size,proxy_url=bridge.url,trust_env=False)

    async def check(self):
        async with self.check_lock:
            ensure_private_dir(self.root, mode=0o700)
            path=self.root/'release-check.json'
            try:
                await self._download(RELEASE_API,path,1024*1024)
                release=json.loads(path.read_text(encoding='utf-8'))
                version_tuple(release.get('tag_name'))
                if release.get('draft') or release.get('prerelease') or not release['tag_name'].startswith('v'):
                    raise ValueError('只支持正式发布版本')
                if release.get('html_url')!='https://github.com/'+REPOSITORY+'/releases/tag/'+release['tag_name']:
                    raise ValueError('发布信息来源无效')
                if self.windows_mode:
                    win_name = _windows_asset_name(release['tag_name'], self.windows_mode)
                    try:
                        release_asset(release, win_name, max_size=128 * 1024 * 1024)
                        release_asset(release, win_name + '.sha256', max_size=4096)
                    except ValueError as exc:
                        raise ValueError('新版 Windows 安装包正在云端构建上传中，请稍等 1–2 分钟后再点检查更新') from exc
                else:
                    name='antigravity-suite-'+release['tag_name']+'-source.zip'
                    release_asset(release,name);release_asset(release,name+'.sha256')
                self.release=release;self.checked_at=time.time();self.last_check_error=''
            except ValueError as err:
                msg = str(err)
                self.release=None
                self.last_check_error = msg if ('Windows' in msg or '正式发布' in msg or '来源' in msg) else '可能是 GitHub 暂时不可用、请求限速或网络连接失败，请稍后重试'
                raise ValueError(self.last_check_error)
            except Exception:
                self.release=None;self.last_check_error='可能是 GitHub 暂时不可用、请求限速或网络连接失败，请稍后重试'
                raise ValueError(self.last_check_error)
            finally:path.unlink(missing_ok=True)
        return self.status()

    def _make_download_reporter(self, plan, label):
        from update_worker import progress
        started = time.monotonic()
        last_emit = [0.0]

        def _report(downloaded, total):
            now = time.monotonic()
            done = bool(total and downloaded >= total)
            if not done and last_emit[0] and (now - last_emit[0]) < 0.35:
                return
            last_emit[0] = now
            elapsed = max(now - started, 0.1)
            speed_bps = int(downloaded / elapsed)
            if total and total > 0:
                pct = min(100, int(downloaded * 100 / total))
                msg = f'正在下载{label}… {pct}%（{_format_bytes(downloaded)} / {_format_bytes(total)}，{_format_speed(speed_bps)}）'
            else:
                pct = None
                msg = f'正在下载{label}… 已下载 {_format_bytes(downloaded)}（{_format_speed(speed_bps)}）'
            progress(
                plan,
                'downloading',
                msg,
                progress_percent=pct,
                downloaded_bytes=downloaded,
                total_bytes=total,
                speed_bps=speed_bps,
            )

        return _report

    async def start(self):
        async with self.start_lock:
            if self.busy():return self.status()
            if not self.controller and not self.windows_mode:
                raise ValueError(self.status()['support_reason'])
            fresh_release = bool(
                self.release
                and self.checked_at
                and (time.time() - self.checked_at) < 300
                and not self.last_check_error
            )
            if not fresh_release:
                await self.check()
            if not self.status()['update_available']:return self.status()
            if not self.windows_mode and not os.access(SUITE_DIR,os.W_OK):
                raise ValueError('管理服务没有源码目录写权限，无法自动更新')
            if shutil.disk_usage(self.state.data).free<256*1024*1024:raise ValueError('可用磁盘空间不足，请至少保留 256MB 后再更新')
            ensure_private_dir(self.root, mode=0o700)
            job_id=secrets.token_hex(12);lock=self.root/'update.lock'
            try:
                fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            except FileExistsError:raise ValueError('已有更新任务，请等待它结束后重试')
            with os.fdopen(fd,'w') as output:output.write(job_id)
            job=self.root/job_id;ensure_private_dir(job, mode=0o700)
            s=self.state
            engine_running=bool(s.supervisor.process and s.supervisor.process.poll() is None)
            resume_profile_id=s.active if (engine_running or s.supervisor.active_port) and not s.cfg.get('native_logged_out') else None
            plan=dict(job_id=job_id,job_dir=str(job),live=str(SUITE_DIR),data=str(self.state.data),
                source=str(job/'source'),state_file=str(self.status_file),controller=self.controller,
                windows_mode=self.windows_mode,
                version=self.release['tag_name'][1:],started_at=time.time(),resume_profile_id=resume_profile_id)
            atomic_json(self.status_file,dict(job_id=job_id,phase='queued',message='更新任务已提交，准备下载…',target_version=plan['version'],started_at=plan['started_at'],progress_percent=0))
            if self.windows_mode:
                self.task=asyncio.create_task(self.prepare_windows(plan,dict(self.release)))
            else:
                self.task=asyncio.create_task(self.prepare(plan,dict(self.release)))
            return self.status()

    async def prepare_windows(self,plan,release):
        from update_worker import progress
        job=Path(plan['job_dir']);lock=self.root/'update.lock'
        mode = plan.get('windows_mode') or self.windows_mode or 'installer'
        saved_resume = False
        try:
            name = _windows_asset_name(release['tag_name'], mode)
            asset = release_asset(release, name, max_size=128 * 1024 * 1024)
            checksum = release_asset(release, name + '.sha256', max_size=4096)
            progress(
                plan,
                'downloading',
                f'正在连接 GitHub 下载 Windows 更新包（{_format_bytes(asset["size"])}）…',
                progress_percent=0,
                downloaded_bytes=0,
                total_bytes=asset['size'],
            )
            local_pkg = job / name
            local_sha = job / (name + '.sha256')
            self._progress_callback = self._make_download_reporter(plan, 'Windows 更新包')
            try:
                await self._download(asset['browser_download_url'], local_pkg, 128 * 1024 * 1024, asset['size'])
            finally:
                self._progress_callback = None
            await self._download(checksum['browser_download_url'], local_sha, 4096, checksum['size'])
            progress(plan,'verifying','下载完成，正在校验 Windows 更新包 SHA-256…',progress_percent=100)
            text = local_sha.read_text(encoding='utf-8').strip()
            if not re.fullmatch(r'[a-fA-F0-9]{64}\s+\*?' + re.escape(name), text):
                raise ValueError('发布校验文件格式无效')
            expected = text.split()[0].lower()
            actual = hashlib.sha256(local_pkg.read_bytes()).hexdigest()
            if actual != expected:
                raise ValueError('Windows 更新包 SHA256 校验不匹配')
            digest = asset.get('digest')
            if digest and digest != 'sha256:' + actual:
                raise ValueError('GitHub 发布附件校验值不匹配')

            install_dir = Path(sys.executable).resolve().parent
            if plan.get('resume_profile_id'):
                self.state.cfg['restart_resume_profile_id'] = plan['resume_profile_id']
                self.state.persist()
                saved_resume = True
            self.state.preserve_antigravity_on_exit = True

            if mode == 'installer':
                progress(plan,'installing','校验通过，正在启动安装程序（反重力保持运行）…',progress_percent=100,preserve_antigravity=True)
                cmd = [
                    str(local_pkg),
                    '/SILENT',
                    '/SUPPRESSMSGBOXES',
                    '/NORESTART',
                    '/SP-',
                    '/RELAUNCH',
                    f'/DIR={install_dir}',
                ]
                proc = await asyncio.to_thread(_launch_windows_detached, cmd, job)
            else:
                progress(plan,'installing','校验通过，正在解压便携更新包（反重力保持运行）…',progress_percent=100,preserve_antigravity=True)
                extracted = await asyncio.to_thread(_extract_portable_zip, local_pkg, job / 'portable')
                ps1 = job / 'apply-portable-update.ps1'
                src_q = str(extracted).replace("'", "''")
                dst_q = str(install_dir).replace("'", "''")
                exe_q = str(install_dir / 'AntigravitySuite.exe').replace("'", "''")
                job_q = str(job).replace("'", "''")
                ps1.write_text(
                    f"$ErrorActionPreference = 'SilentlyContinue'\n"
                    f"for ($i = 0; $i -lt 40; $i++) {{\n"
                    f"  if (-not (Get-Process -Id {os.getpid()} -ErrorAction SilentlyContinue)) {{ break }}\n"
                    f"  Start-Sleep -Milliseconds 250\n"
                    f"}}\n"
                    f"taskkill /IM AntigravitySuite.exe /F | Out-Null\n"
                    f"Start-Sleep -Milliseconds 200\n"
                    f"Copy-Item -Path '{src_q}\\*' -Destination '{dst_q}' -Recurse -Force\n"
                    f"Start-Process -FilePath '{exe_q}' -WorkingDirectory '{dst_q}'\n"
                    f"Start-Sleep -Seconds 2\n"
                    f"Remove-Item -Path '{job_q}' -Recurse -Force\n",
                    encoding='utf-8',
                )
                cmd = ['powershell', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', str(ps1)]
                proc = await asyncio.to_thread(_launch_windows_detached, cmd, job)

            progress(
                plan,
                'restarting',
                '正在覆盖安装并重启控制中心（反重力保持运行），请稍候…',
                worker_pid=getattr(proc,'pid',None),
                progress_percent=100,
                preserve_antigravity=True,
            )
            await asyncio.sleep(0.4)
            if callable(getattr(self.state, 'on_app_exit', None)):
                self.state.on_app_exit()
        except Exception as exc:
            self.state.preserve_antigravity_on_exit = False
            if saved_resume and self.state.cfg.pop('restart_resume_profile_id', None):
                self.state.persist()
            progress(plan,'error',f'Windows 自动更新失败：{exc}')
            if lock.is_file() and lock.read_text(encoding='utf-8').strip()==plan['job_id']:lock.unlink()

    async def prepare(self,plan,release):
        from update_worker import progress
        job=Path(plan['job_dir']);lock=self.root/'update.lock'
        try:
            name='antigravity-suite-'+release['tag_name']+'-source.zip'
            archive=release_asset(release,name);checksum=release_asset(release,name+'.sha256')
            progress(plan,'downloading',f'正在从项目 GitHub 发布页下载更新包（{_format_bytes(archive["size"])}）…',progress_percent=0,downloaded_bytes=0,total_bytes=archive['size'])
            self._progress_callback = self._make_download_reporter(plan, '更新包')
            try:
                await self._download(archive['browser_download_url'],job/'source.zip',32*1024*1024,archive['size'])
            finally:
                self._progress_callback = None
            await self._download(checksum['browser_download_url'],job/'source.zip.sha256',4096,checksum['size'])
            progress(plan,'verifying','正在校验更新包及版本',progress_percent=100)
            text=(job/'source.zip.sha256').read_text(encoding='utf-8').strip()
            if not re.fullmatch(r'[a-fA-F0-9]{64}\s+\*?'+re.escape(name),text):raise ValueError('发布校验文件格式无效')
            expected=text.split()[0].lower();actual=hashlib.sha256((job/'source.zip').read_bytes()).hexdigest()
            if actual!=expected:raise ValueError('更新包 SHA256 不匹配')
            digest=archive.get('digest')
            if digest and digest!='sha256:'+actual:raise ValueError('GitHub 发布附件校验值不匹配')
            plan['files']=await asyncio.to_thread(extract_release,job/'source.zip',Path(plan['source']),plan['version'])
            for filename in ('update_worker.py','service_control.py'):
                shutil.copy2(SUITE_DIR/filename,job/filename)
            platform_src = SUITE_DIR / 'platform_support'
            if platform_src.is_dir():
                platform_dst = job / 'platform_support'
                if platform_dst.exists():
                    shutil.rmtree(platform_dst, ignore_errors=True)
                shutil.copytree(platform_src, platform_dst, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            atomic_json(job/'plan.json',plan)
            worker_pid = await asyncio.to_thread(launch_worker,self.controller,sys.executable,job/'update_worker.py',job/'plan.json',plan['job_id'],job/'worker.log')
            if isinstance(worker_pid, int) and worker_pid > 0:
                current = self._read_raw_status()
                if current.get('job_id') == plan['job_id'] and current.get('phase') == 'verifying' and current.get('worker_pid') == os.getpid():
                    atomic_json(self.status_file, dict(current, worker_pid=worker_pid, updated_at=time.time()))
        except Exception:
            progress(plan,'error','可能是网络连接、下载校验、源码格式或更新进程启动失败；原服务未被修改')
            if lock.is_file() and lock.read_text(encoding='utf-8').strip()==plan['job_id']:lock.unlink()
