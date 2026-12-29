"""Managed sing-box binary discovery, verified installer, and loopback bridge lifecycle."""
from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from config import DATA_DIR, RESOURCE_DIR, SUITE_DIR
from outbound_proxy import (
    ProxyPortBindError,
    allocate_loopback_port,
    is_singbox_port_bind_error,
)
from platform_support.fs import (
    atomic_replace,
    atomic_write_bytes,
    ensure_private_dir,
    is_trusted_root_binary,
    unlink_with_retry,
)
from proxy_protocols import (
    SUPPORTED_PROTOCOLS,
    build_singbox_config,
    chain_signature,
)

IS_WINDOWS = sys.platform == 'win32'
SINGBOX_REPO = 'SagerNet/sing-box'
SINGBOX_RELEASE_API = f'https://api.github.com/repos/{SINGBOX_REPO}/releases/latest'
TRUSTED_GITHUB_HOSTS = frozenset({
    'api.github.com',
    'github.com',
    'release-assets.githubusercontent.com',
    'objects.githubusercontent.com',
})
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_BINARY_BYTES = 160 * 1024 * 1024
_VERSION_RE = re.compile(r'sing-box\s+version\s+([0-9]+\.[0-9]+\.[0-9]+[^\s]*)', re.I)
_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')

_ACTIVE_BRIDGES: List['SingBoxBridge'] = []


def _atexit_cleanup() -> None:
    for bridge in list(_ACTIVE_BRIDGES):
        try:
            bridge._cleanup_sync()
        except Exception:
            pass


atexit.register(_atexit_cleanup)


def parse_version_tuple(version_str: str) -> Optional[Tuple[int, ...]]:
    match = re.match(r'^v?(\d+)\.(\d+)\.(\d+)', str(version_str or '').strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def detect_platform_arch() -> Tuple[str, str]:
    sys_name = platform.system().lower()
    if sys_name.startswith('win'):
        plat = 'windows'
    elif sys_name == 'darwin':
        plat = 'darwin'
    elif sys_name == 'linux':
        plat = 'linux'
    else:
        plat = sys_name
    machine = platform.machine().lower()
    if machine in ('x86_64', 'amd64'):
        arch = 'amd64'
    elif machine in ('aarch64', 'arm64'):
        arch = 'arm64'
    else:
        arch = machine
    return plat, arch


def _binary_name() -> str:
    return 'sing-box.exe' if IS_WINDOWS else 'sing-box'


def _popen_kwargs() -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if IS_WINDOWS and hasattr(subprocess, 'CREATE_NO_WINDOW'):
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
    elif os.name == 'posix':
        kwargs['start_new_session'] = True
    return kwargs


def _clean_child_env() -> Dict[str, str]:
    env = dict(os.environ)
    for key in (
        'HTTP_PROXY',
        'HTTPS_PROXY',
        'ALL_PROXY',
        'http_proxy',
        'https_proxy',
        'all_proxy',
    ):
        env.pop(key, None)
    return env


def _probe_binary_version(binary_path: Path) -> str:
    kwargs: Dict[str, Any] = {
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'text': True,
        'timeout': 5,
        'env': _clean_child_env(),
    }
    if IS_WINDOWS and hasattr(subprocess, 'CREATE_NO_WINDOW'):
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run([str(binary_path), 'version'], **kwargs)
    except Exception:
        return ''
    output = (proc.stdout or '') + '\n' + (proc.stderr or '')
    match = _VERSION_RE.search(output)
    if match:
        return match.group(1)
    return ''


def _allocate_loopback_port(
    *,
    prefer_stable: bool = False,
    exclude_ports: Iterable[int] = (),
) -> int:
    return allocate_loopback_port(prefer_stable=prefer_stable, exclude_ports=exclude_ports)


def _parse_checksums(text: str, filename: str) -> Optional[str]:
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            digest = parts[0].strip().lower()
            name = parts[-1].lstrip('*').strip()
            if (name == filename or name.endswith('/' + filename)) and re.fullmatch(r'[0-9a-f]{64}', digest):
                return digest
    return None


class SingBoxManager:
    """Locate, inspect, and install the official sing-box binary."""

    def __init__(self, data_dir: Any = None, config: Optional[Dict[str, Any]] = None):
        self.data_dir = Path(data_dir) if data_dir is not None else DATA_DIR
        self.config = config if isinstance(config, dict) else {}
        self.managed_dir = self.data_dir / 'bin'
        self._version_cache: Dict[Tuple[str, int, int], str] = {}

    def _is_usable_binary(self, path: Path, *, check_root_trust: bool = False, managed_dir: Optional[Path] = None) -> bool:
        try:
            if not path.is_file():
                return False
            if os.name == 'posix' and not os.access(str(path), os.X_OK):
                return False
            if check_root_trust and not is_trusted_root_binary(path, managed_dir=managed_dir):
                return False
            return True
        except OSError:
            return False

    def find_binary(self) -> Tuple[Optional[Path], str]:
        """Locate sing-box in priority order: config -> bundled -> managed -> PATH."""
        bin_name = _binary_name()

        explicit = str(self.config.get('sing_box_bin') or '').strip()
        if explicit:
            candidate = Path(explicit).expanduser()
            if self._is_usable_binary(candidate):
                return candidate.resolve(), 'config'

        bundled_candidates = [RESOURCE_DIR / 'bin' / bin_name]
        suite_bundled = SUITE_DIR / 'bin' / bin_name
        if suite_bundled != bundled_candidates[0]:
            bundled_candidates.append(suite_bundled)
        for candidate in bundled_candidates:
            if self._is_usable_binary(candidate):
                return candidate.resolve(), 'bundled'

        managed = self.managed_dir / bin_name
        if self._is_usable_binary(managed):
            return managed.resolve(), 'managed'

        found = shutil.which(bin_name)
        if found:
            candidate = Path(found)
            if self._is_usable_binary(candidate, check_root_trust=True):
                return candidate.resolve(), 'path'

        return None, 'missing'

    def get_version(self, binary_path: Optional[Path] = None) -> str:
        path = binary_path
        if path is None:
            path, _ = self.find_binary()
        if path is None:
            return ''
        try:
            st = path.stat()
            cache_key = (str(path), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return ''
        if cache_key in self._version_cache:
            return self._version_cache[cache_key]
        version = _probe_binary_version(path)
        self._version_cache[cache_key] = version
        return version

    def status(self) -> Dict[str, Any]:
        plat, arch = detect_platform_arch()
        binary_path, source = self.find_binary()
        version = self.get_version(binary_path) if binary_path else ''
        return {
            'available': binary_path is not None,
            'path': str(binary_path) if binary_path else '',
            'source': source,
            'version': version,
            'platform': plat,
            'arch': arch,
            'supported_protocols': list(SUPPORTED_PROTOCOLS),
        }

    async def install_latest(
        self,
        proxy_target: Any = None,
        progress_cb: Optional[Callable[[int, Optional[int]], None]] = None,
    ) -> Dict[str, Any]:
        """Download, verify, and atomically install the latest official SagerNet/sing-box binary."""
        import aiohttp
        from outbound_proxy import OutboundProxy

        plat, arch = detect_platform_arch()
        if (plat, arch) not in {
            ('linux', 'amd64'),
            ('linux', 'arm64'),
            ('windows', 'amd64'),
            ('darwin', 'amd64'),
            ('darwin', 'arm64'),
        }:
            raise ValueError(f'暂不支持自动安装 sing-box 的系统架构：{plat}/{arch}')

        ext = 'zip' if plat == 'windows' else 'tar.gz'
        ensure_private_dir(self.managed_dir, mode=0o700)
        headers = {
            'User-Agent': 'antigravity-suite-singbox-installer',
            'Accept': 'application/vnd.github+json',
        }

        async def _fetch_bytes(
            client: Any,
            url: str,
            bridge_url: Optional[str],
            limit: int,
            expected_size: Optional[int] = None,
            report_progress: bool = False,
        ) -> bytes:
            async with client.get(url, headers=headers, allow_redirects=True, proxy=bridge_url) as resp:
                if resp.status != 200:
                    raise ValueError(f'下载 sing-box 失败（HTTP {resp.status}）')
                final = urlsplit(str(resp.url))
                if final.scheme != 'https' or final.hostname not in TRUSTED_GITHUB_HOSTS:
                    raise ValueError('sing-box 下载重定向来源不受信任')
                total = expected_size or resp.content_length
                chunks: List[bytes] = []
                size = 0
                async for chunk in resp.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError('sing-box 安装包超过大小限制')
                    chunks.append(chunk)
                    if report_progress and progress_cb:
                        progress_cb(size, total)
                if expected_size is not None and size != expected_size:
                    raise ValueError('sing-box 安装包下载不完整')
                return b''.join(chunks)

        async with OutboundProxy(proxy_target, data_dir=self.data_dir, config=self.config) as bridge, aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=240, sock_connect=20),
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as client:
            release_raw = await _fetch_bytes(client, SINGBOX_RELEASE_API, bridge.url, 2 * 1024 * 1024)
            release = json.loads(release_raw.decode('utf-8'))
            tag = str(release.get('tag_name') or '').strip()
            if not tag.startswith('v') or release.get('draft') or release.get('prerelease'):
                raise ValueError('无法识别官方 sing-box 正式发布版本')
            ver = tag[1:]
            asset_name = f'sing-box-{ver}-{plat}-{arch}.{ext}'
            assets = release.get('assets') if isinstance(release.get('assets'), list) else []
            target_asset = next((a for a in assets if isinstance(a, dict) and a.get('name') == asset_name), None)
            if not target_asset:
                raise ValueError(f'官方发布中未找到匹配的安装包：{asset_name}')
            download_url = str(target_asset.get('browser_download_url') or '')
            expected_prefix = f'https://github.com/{SINGBOX_REPO}/releases/download/'
            if not download_url.startswith(expected_prefix):
                raise ValueError('sing-box 安装包下载地址来源无效')
            expected_size = target_asset.get('size')
            if expected_size is not None:
                expected_size = int(expected_size)
                if expected_size <= 0 or expected_size > MAX_ARCHIVE_BYTES:
                    raise ValueError('sing-box 安装包大小异常')

            expected_sha256: Optional[str] = None
            digest_field = str(target_asset.get('digest') or '').strip()
            if digest_field.lower().startswith('sha256:'):
                cand = digest_field.split(':', 1)[1].strip().lower()
                if re.fullmatch(r'[0-9a-f]{64}', cand):
                    expected_sha256 = cand
            if not expected_sha256:
                checksum_asset = next(
                    (
                        a
                        for a in assets
                        if isinstance(a, dict)
                        and str(a.get('name') or '').lower()
                        in (
                            asset_name.lower() + '.sha256',
                            'checksums.txt',
                            'sha256sums',
                            'sha256sum.txt',
                        )
                    ),
                    None,
                )
                if checksum_asset and str(checksum_asset.get('browser_download_url') or '').startswith(expected_prefix):
                    cs_bytes = await _fetch_bytes(
                        client, str(checksum_asset['browser_download_url']), bridge.url, 512 * 1024
                    )
                    expected_sha256 = _parse_checksums(cs_bytes.decode('utf-8', errors='replace'), asset_name)

            archive_bytes = await _fetch_bytes(
                client,
                download_url,
                bridge.url,
                MAX_ARCHIVE_BYTES,
                expected_size=expected_size,
                report_progress=True,
            )

        if expected_sha256:
            actual_sha256 = hashlib.sha256(archive_bytes).hexdigest()
            if actual_sha256 != expected_sha256:
                raise ValueError('sing-box 安装包 SHA256 校验失败，已中止安装')

        bin_name = _binary_name()
        binary_bytes = await asyncio.to_thread(self._extract_binary_bytes, archive_bytes, ext, bin_name)
        target_path = self.managed_dir / bin_name
        await asyncio.to_thread(self._install_binary_atomically, binary_bytes, target_path)
        self._version_cache.clear()
        return self.status()

    @staticmethod
    def _extract_binary_bytes(archive_bytes: bytes, ext: str, bin_name: str) -> bytes:
        import io

        if ext == 'zip':
            with zipfile.ZipFile(io.BytesIO(archive_bytes), 'r') as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    # Reject symlinks (Unix mode 0120000 in external_attr)
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        continue
                    parts = Path(info.filename).parts
                    if '..' in parts or not parts:
                        continue
                    if parts[-1] == bin_name:
                        if info.file_size <= 0 or info.file_size > MAX_BINARY_BYTES:
                            raise ValueError('sing-box 可执行文件大小异常')
                        return zf.read(info)
            raise ValueError(f'压缩包中未找到 {bin_name}')

        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode='r:gz') as tf:
            for member in tf.getmembers():
                if not member.isfile() or member.issym() or member.islnk():
                    continue
                parts = Path(member.name).parts
                if '..' in parts or not parts:
                    continue
                if parts[-1] == bin_name:
                    if member.size <= 0 or member.size > MAX_BINARY_BYTES:
                        raise ValueError('sing-box 可执行文件大小异常')
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        raise ValueError(f'无法读取压缩包内的 {bin_name}')
                    return extracted.read()
        raise ValueError(f'压缩包中未找到 {bin_name}')

    def _install_binary_atomically(self, binary_bytes: bytes, target_path: Path) -> None:
        ensure_private_dir(target_path.parent, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(
            dir=target_path.parent,
            prefix='.sing-box-install-',
            suffix=target_path.suffix,
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(binary_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            if not IS_WINDOWS:
                os.chmod(tmp_path, 0o755)
            version = _probe_binary_version(tmp_path)
            if not version:
                raise ValueError('下载的 sing-box 二进制自检失败，无法执行 version 命令')
            atomic_replace(tmp_path, target_path)
        finally:
            if tmp_path.exists():
                unlink_with_retry(tmp_path)


class SingBoxBridge:
    """Async loopback HTTP/SOCKS5 bridge powered by a managed sing-box subprocess."""

    def __init__(
        self,
        chain_or_target: Any,
        *,
        data_dir: Any = None,
        port: int = 0,
        config: Optional[Dict[str, Any]] = None,
        manager: Optional[SingBoxManager] = None,
        allow_port_fallback: bool = False,
        prefer_stable_port: bool = False,
        exclude_ports: Sequence[int] = (),
    ):
        if isinstance(chain_or_target, dict) and 'chain' in chain_or_target:
            self.chain: List[Dict[str, Any]] = list(chain_or_target['chain'])
            self.signature: str = str(chain_or_target.get('signature') or chain_signature(self.chain))
            resolved_dir = data_dir or chain_or_target.get('data_dir')
        elif isinstance(chain_or_target, Sequence) and not isinstance(chain_or_target, (str, bytes)):
            self.chain = list(chain_or_target)
            self.signature = chain_signature(self.chain)
            resolved_dir = data_dir
        else:
            raise ValueError('SingBoxBridge 需要有效的代理链配置')

        self.data_dir = Path(resolved_dir) if resolved_dir is not None else None
        self.config = config if isinstance(config, dict) else {}
        self.manager = manager or SingBoxManager(self.data_dir or DATA_DIR, self.config)
        self.upstream: str = 'singbox://' + self.signature
        self.port: int = int(port or 0)
        self.allow_port_fallback: bool = bool(allow_port_fallback)
        self.prefer_stable_port: bool = bool(prefer_stable_port)
        self.exclude_ports: Tuple[int, ...] = tuple(int(p) for p in exclude_ports if p)
        self.url: Optional[str] = None
        self.server = None
        self.process: Optional[subprocess.Popen] = None
        self._config_path: Optional[Path] = None
        self._log_path: Optional[Path] = None
        self._temp_dir: Optional[tempfile.TemporaryDirectory] = None

    def is_alive(self) -> bool:
        return bool(self.process is not None and self.process.poll() is None and self.url)

    async def __aenter__(self) -> 'SingBoxBridge':
        if not self.chain:
            return self
        binary_path, _ = self.manager.find_binary()
        if binary_path is None:
            raise ValueError('未检测到 sing-box 内核，请在代理节点池点击“安装 sing-box”后再使用高级协议或链式代理')

        version_str = self.manager.get_version(binary_path)
        version_tuple = parse_version_tuple(version_str) if version_str else None

        requested_port = int(self.port or 0)
        excluded: Set[int] = set(self.exclude_ports)
        if requested_port > 0 and requested_port in excluded:
            if self.allow_port_fallback:
                logging.warning('sing-box 预设端口 127.0.0.1:%d 与保留端口冲突，正在自动分配新端口', requested_port)
                requested_port = 0
            else:
                raise ProxyPortBindError(f'sing-box 端口 127.0.0.1:{requested_port} 与保留端口冲突', port=requested_port)

        tried_ports: Set[int] = set(excluded)
        attempts = 5 if (requested_port == 0 or self.allow_port_fallback) else 1
        last_error: Optional[Exception] = None

        for attempt in range(attempts):
            if self.data_dir is not None:
                run_dir = self.data_dir / 'sing-box-run'
                ensure_private_dir(run_dir, mode=0o700)
            else:
                if self._temp_dir is None:
                    self._temp_dir = tempfile.TemporaryDirectory(prefix='agy-singbox-')
                run_dir = Path(self._temp_dir.name)

            if attempt == 0 and requested_port > 0:
                chosen_port = requested_port
            else:
                use_stable = self.prefer_stable_port and attempt < attempts - 1
                chosen_port = _allocate_loopback_port(prefer_stable=use_stable, exclude_ports=tried_ports)

            sb_config = build_singbox_config(self.chain, chosen_port, singbox_version=version_tuple)
            token = secrets.token_hex(8)
            cfg_path = run_dir / f'sb-{token}.json'
            log_path = run_dir / f'sb-{token}.log'
            atomic_write_bytes(
                cfg_path,
                json.dumps(sb_config, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                mode=0o600,
            )
            self._config_path = cfg_path
            self._log_path = log_path
            log_fd = None
            try:
                log_fd = os.open(str(log_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                self.process = subprocess.Popen(
                    [str(binary_path), 'run', '-c', str(cfg_path)],
                    stdin=subprocess.DEVNULL,
                    stdout=log_fd,
                    stderr=log_fd,
                    env=_clean_child_env(),
                    **_popen_kwargs(),
                )
                os.close(log_fd)
                log_fd = None
                if self not in _ACTIVE_BRIDGES:
                    _ACTIVE_BRIDGES.append(self)
                await self._wait_ready(chosen_port)
                self.port = chosen_port
                self.url = f'http://127.0.0.1:{chosen_port}'
                return self
            except Exception as exc:
                if log_fd is not None:
                    try:
                        os.close(log_fd)
                    except OSError:
                        pass
                last_error = exc
                await self.close()
                is_bind_failure = isinstance(exc, ProxyPortBindError)
                if not is_bind_failure:
                    raise
                tried_ports.add(chosen_port)
                if attempt == 0 and requested_port > 0 and self.allow_port_fallback:
                    logging.warning('sing-box 绑定预设端口 127.0.0.1:%d 失败，正在自动分配新端口重试', chosen_port)
                if attempt + 1 >= attempts:
                    raise

        raise ValueError(str(last_error or 'sing-box 代理桥启动失败'))

    async def _wait_ready(self, port: int, timeout: float = 6.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process is None:
                raise ValueError('sing-box 进程未启动')
            code = self.process.poll()
            if code is not None:
                err_snippet = self._read_stderr_snippet()
                detail = f'：{err_snippet}' if err_snippet else ''
                if is_singbox_port_bind_error(err_snippet):
                    raise ProxyPortBindError(f'sing-box 启动失败（退出码 {code}）{detail}', port=port)
                raise ValueError(f'sing-box 启动失败（退出码 {code}）{detail}')
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection('127.0.0.1', port), 0.25)
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                return
            except OSError:
                await asyncio.sleep(0.05)
        err_snippet = self._read_stderr_snippet()
        detail = f'：{err_snippet}' if err_snippet else ''
        raise ValueError(f'sing-box 代理桥启动超时（127.0.0.1:{port}）{detail}')

    def _read_stderr_snippet(self) -> str:
        log_path = self._log_path
        if log_path is None or not log_path.is_file():
            return ''
        try:
            raw = log_path.read_bytes()[-4096:]
            text = _ANSI_ESCAPE_RE.sub('', raw.decode('utf-8', errors='replace')).strip()
        except OSError:
            return ''
        if not text:
            return ''
        # Redact any node secrets before surfacing stderr diagnostics.
        for node in self.chain:
            for secret in (
                node.get('password'),
                (node.get('config') or {}).get('uuid'),
                (node.get('config') or {}).get('obfs_password'),
            ):
                if isinstance(secret, str) and len(secret) >= 4:
                    text = text.replace(secret, '***')
        return text[-300:]

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        await asyncio.to_thread(self._cleanup_sync)

    def _cleanup_sync(self) -> None:
        proc = self.process
        self.process = None
        self.url = None
        if self in _ACTIVE_BRIDGES:
            try:
                _ACTIVE_BRIDGES.remove(self)
            except ValueError:
                pass
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
            except Exception:
                pass
        cfg = self._config_path
        self._config_path = None
        if cfg is not None:
            try:
                unlink_with_retry(cfg)
            except Exception:
                pass
        log = self._log_path
        self._log_path = None
        if log is not None:
            try:
                unlink_with_retry(log)
            except Exception:
                pass
        if self._temp_dir is not None:
            try:
                self._temp_dir.cleanup()
            except Exception:
                pass
            self._temp_dir = None
