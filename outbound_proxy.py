"""Loopback HTTP bridge: pure-Python for simple HTTP(S)/SOCKS4/SOCKS5, sing-box for advanced/chained proxies."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import errno
import hashlib
import logging
import re
import secrets
import socket
import ssl
import sys
from typing import Any, Dict, Iterable, Optional, Sequence, Set
import urllib.request
from urllib.parse import unquote, urlsplit

try:
    from python_socks.async_.asyncio import Proxy
except ImportError:
    Proxy = None  # type: ignore[assignment]

from proxy_protocols import (
    BASIC_PROTOCOLS,
    LEGACY_PROTOCOLS,
    chain_signature,
    normalize_protocol,
    parse_link,
)


STABLE_PROXY_PORT_MIN = 22000
STABLE_PROXY_PORT_MAX = 31999

_WIN_PORT_BIND_ERRORS = frozenset({10013, 10048, 10049})
_POSIX_PORT_BIND_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, 'EADDRINUSE', None),
        getattr(errno, 'EACCES', None),
        getattr(errno, 'EADDRNOTAVAIL', None),
    )
    if code is not None
)
_SINGBOX_BIND_ERR_RE = re.compile(
    r'(?:listen\s+(?:tcp|udp)[46]?\s+[^:\n]+:\d+:\s*bind:'
    r'|address\s+already\s+in\s+use'
    r'|only\s+one\s+usage\s+of\s+each\s+socket\s+address'
    r'|access\s+a\s+socket\s+in\s+a\s+way\s+forbidden\s+by\s+its\s+access\s+permissions'
    r'|cannot\s+assign\s+requested\s+address'
    r'|以一种访问权限不允许的方式做了一个访问套接字的尝试'
    r'|通常每个套接字地址)',
    re.I,
)


class ProxyPortBindError(ValueError):
    """Raised when a loopback proxy bridge cannot bind or listen on its target port."""

    def __init__(self, message: str, *, port: int = 0):
        super().__init__(message)
        self.port = int(port or 0)


def is_port_bind_oserror(exc: BaseException) -> bool:
    if isinstance(exc, ProxyPortBindError):
        return True
    if not isinstance(exc, OSError):
        return False
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, 'winerror', None) in _WIN_PORT_BIND_ERRORS:
        return True
    if getattr(exc, 'errno', None) in _POSIX_PORT_BIND_ERRNOS:
        return True
    return False


def is_singbox_port_bind_error(stderr_text: str) -> bool:
    return bool(stderr_text and _SINGBOX_BIND_ERR_RE.search(stderr_text))


def allocate_loopback_port(
    *,
    prefer_stable: bool = False,
    exclude_ports: Iterable[int] = (),
) -> int:
    """Allocate a bindable 127.0.0.1 TCP port.

    When prefer_stable=True (for persisted shared_proxy_port), choose randomly from
    22000-31999 — outside Windows/macOS (49152-65535) and Linux (32768-60999)
    dynamic ephemeral ranges and typical Hyper-V/WSL2 excluded ranges — before
    falling back to OS ephemeral allocation.
    """
    excluded: Set[int] = {int(p) for p in exclude_ports if p}
    if prefer_stable:
        span = STABLE_PROXY_PORT_MAX - STABLE_PROXY_PORT_MIN + 1
        seen: Set[int] = set()
        for _ in range(48):
            candidate = STABLE_PROXY_PORT_MIN + secrets.randbelow(span)
            if candidate in excluded or candidate in seen:
                continue
            seen.add(candidate)
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.bind(('127.0.0.1', candidate))
                    sock.listen(1)
                    return candidate
            except OSError:
                continue
    for _ in range(16):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(('127.0.0.1', 0))
            port = int(sock.getsockname()[1])
            if port not in excluded:
                return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


def _is_basic_url(value: str) -> bool:
    if '://' not in value:
        return False
    scheme = value.split('://', 1)[0].lower().strip()
    try:
        proto = normalize_protocol(scheme)
    except ValueError:
        return False
    return proto in BASIC_PROTOCOLS or proto in LEGACY_PROTOCOLS


class OutboundProxy:
    def __init__(
        self,
        target: Any,
        *,
        data_dir: Any = None,
        config: Optional[Dict[str, Any]] = None,
        allow_port_fallback: bool = False,
        prefer_stable_port: bool = False,
        exclude_ports: Sequence[int] = (),
    ):
        self._data_dir = data_dir
        self._config = config
        self._allow_port_fallback = bool(allow_port_fallback)
        self._prefer_stable_port = bool(prefer_stable_port)
        self._exclude_ports = tuple(int(p) for p in exclude_ports if p)
        self._singbox = None
        self._singbox_target: Optional[Dict[str, Any]] = None
        self.server = None
        self.url: Optional[str] = None
        self.connections = set()
        self.port = 0
        self.upstream: Optional[str] = None
        self.signature: str = ''

        if not target:
            return

        if isinstance(target, dict):
            self.signature = str(target.get('signature') or '')
            if target.get('requires_singbox'):
                self._singbox_target = target
                self.upstream = 'singbox://' + self.signature
            else:
                self.upstream = target.get('url') or None
                if not self.signature and self.upstream:
                    self.signature = hashlib.sha256(self.upstream.encode('utf-8')).hexdigest()
        elif isinstance(target, str):
            text = target.strip()
            if not text:
                return
            if _is_basic_url(text):
                self.upstream = text
                self.signature = hashlib.sha256(text.encode('utf-8')).hexdigest()
            else:
                node = parse_link(text)
                sig = chain_signature([node])
                self.signature = sig
                self._singbox_target = {
                    'chain': [node],
                    'signature': sig,
                    'requires_singbox': True,
                    'data_dir': data_dir,
                }
                self.upstream = 'singbox://' + sig
        else:
            raise ValueError('无效的出站代理目标')

    def is_alive(self) -> bool:
        if self._singbox is not None:
            return self._singbox.is_alive()
        if self._singbox_target is not None:
            return False
        if not self.upstream:
            return True
        return self.server is not None

    async def __aenter__(self):
        if self._singbox_target is not None:
            from singbox_runtime import SingBoxBridge

            self._singbox = SingBoxBridge(
                self._singbox_target,
                data_dir=self._data_dir or self._singbox_target.get('data_dir'),
                port=self.port,
                config=self._config,
                allow_port_fallback=self._allow_port_fallback,
                prefer_stable_port=self._prefer_stable_port,
                exclude_ports=self._exclude_ports,
            )
            await self._singbox.__aenter__()
            self.url = self._singbox.url
            self.port = self._singbox.port
            return self

        if self.upstream:
            requested_port = int(self.port or 0)
            excluded: Set[int] = set(self._exclude_ports)
            if requested_port > 0 and requested_port in excluded:
                if self._allow_port_fallback:
                    logging.warning('预设共享代理端口 127.0.0.1:%d 与保留端口冲突，正在自动分配新端口', requested_port)
                    requested_port = 0
                else:
                    raise ProxyPortBindError(f'代理桥端口 127.0.0.1:{requested_port} 与保留端口冲突', port=requested_port)
            tried_ports: Set[int] = set(excluded)
            attempts = 5 if (requested_port == 0 or self._allow_port_fallback) else 1
            for attempt in range(attempts):
                if attempt == 0 and requested_port > 0:
                    candidate = requested_port
                elif self._prefer_stable_port and attempt < attempts - 1:
                    candidate = allocate_loopback_port(prefer_stable=True, exclude_ports=tried_ports)
                else:
                    candidate = 0
                try:
                    self.server = await asyncio.start_server(self.handle, '127.0.0.1', candidate, limit=65536)
                    bound_port = self.server.sockets[0].getsockname()[1]
                    self.port = bound_port
                    self.url = 'http://127.0.0.1:%d' % bound_port
                    return self
                except OSError as exc:
                    if not is_port_bind_oserror(exc):
                        raise
                    if candidate > 0:
                        tried_ports.add(candidate)
                    if attempt == 0 and requested_port > 0 and self._allow_port_fallback:
                        logging.warning('出站代理桥绑定预设端口 127.0.0.1:%d 失败（%s），正在自动分配新端口重试', requested_port, exc)
                    if attempt + 1 >= attempts:
                        raise
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        if self._singbox is not None:
            sb = self._singbox
            self._singbox = None
            await sb.close()
            self.url = None
            return
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        for task in list(self.connections):
            task.cancel()
        await asyncio.gather(*self.connections, return_exceptions=True)
        self.url = None

    async def connect(self, host, port):
        if self._singbox is not None and self.url:
            parsed = urlsplit(self.url)
            reader, writer = await asyncio.wait_for(asyncio.open_connection(parsed.hostname, parsed.port), 15)
            authority = ('[%s]' % host if ':' in host else host) + ':' + str(port)
            writer.write(('CONNECT ' + authority + ' HTTP/1.1\r\nHost: ' + authority + '\r\n\r\n').encode())
            await writer.drain()
            try:
                status = await asyncio.wait_for(reader.readline(), 15)
                if len(status.split()) < 2 or status.split()[1] != b'200':
                    raise OSError('sing-box 代理桥拒绝连接')
                total = 0
                while True:
                    line = await asyncio.wait_for(reader.readline(), 15)
                    total += len(line)
                    if line in (b'\r\n', b''):
                        break
                    if total > 65536:
                        raise OSError('代理响应过大')
                return reader, writer
            except BaseException:
                writer.close()
                raise

        parsed = urlsplit(self.upstream)
        if parsed.scheme == 'https':
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(parsed.hostname, parsed.port, ssl=ssl.create_default_context()), 15
            )
            authority = ('[%s]' % host if ':' in host else host) + ':' + str(port)
            headers = 'CONNECT ' + authority + ' HTTP/1.1\r\nHost: ' + authority + '\r\n'
            if parsed.username is not None:
                auth = unquote(parsed.username) + ':' + unquote(parsed.password or '')
                headers += 'Proxy-Authorization: Basic ' + base64.b64encode(auth.encode()).decode() + '\r\n'
            writer.write((headers + '\r\n').encode())
            await writer.drain()
            try:
                status = await asyncio.wait_for(reader.readline(), 15)
                if len(status.split()) < 2 or status.split()[1] != b'200':
                    raise OSError('HTTPS 代理拒绝连接')
                total = 0
                while True:
                    line = await asyncio.wait_for(reader.readline(), 15)
                    total += len(line)
                    if line in (b'\r\n', b''):
                        break
                    if total > 65536:
                        raise OSError('代理响应过大')
                return reader, writer
            except BaseException:
                writer.close()
                raise
        if Proxy is None:
            raise RuntimeError('缺少 python-socks 依赖，无法连接代理')
        normalized = self.upstream.replace('socks5h://', 'socks5://', 1).replace('socks4a://', 'socks4://', 1)
        connection = await Proxy.from_url(normalized, rdns=True).connect(host, port, timeout=15)
        try:
            return await asyncio.open_connection(sock=connection)
        except BaseException:
            connection.close()
            raise

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.connections.add(task)
        remote = None
        try:
            first = await asyncio.wait_for(reader.readline(), 15)
            pieces = first.decode('latin1').strip().split()
            if len(pieces) != 3:
                raise ValueError('代理请求格式无效')
            method, target, version = pieces
            headers = []
            total = 0
            while True:
                line = await asyncio.wait_for(reader.readline(), 15)
                total += len(line)
                if line in (b'\r\n', b''):
                    break
                if total > 65536:
                    raise ValueError('代理请求头过大')
                if line.lower().startswith((b'proxy-authorization:', b'proxy-connection:', b'connection:', b'keep-alive:')):
                    continue
                headers.append(line)
            parsed = urlsplit('http://' + target if method == 'CONNECT' else target)
            host = parsed.hostname
            port = parsed.port or (443 if method == 'CONNECT' else 80)
            if not host or not 1 <= port <= 65535:
                raise ValueError('代理目标无效')
            upstream, remote = await self.connect(host, port)
            if method == 'CONNECT':
                writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                await writer.drain()
            else:
                path = parsed.path or '/'
                if parsed.query:
                    path += '?' + parsed.query
                remote.write(
                    ('%s %s %s\r\n' % (method, path, version)).encode('latin1')
                    + b''.join(headers)
                    + b'Connection: close\r\n\r\n'
                )
                await remote.drain()

            async def pipe(src, dst):
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()

            tasks = [asyncio.create_task(pipe(reader, remote)), asyncio.create_task(pipe(upstream, writer))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            try:
                writer.write(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                await writer.drain()
            except OSError:
                pass
        finally:
            if remote:
                remote.close()
            writer.close()
            self.connections.discard(task)


def create_proxy_bridge(
    target: Any,
    data_dir: Any = None,
    port: int = 0,
    config: Optional[Dict[str, Any]] = None,
    *,
    allow_port_fallback: bool = False,
    prefer_stable_port: bool = False,
    exclude_ports: Sequence[int] = (),
) -> OutboundProxy:
    bridge = OutboundProxy(
        target,
        data_dir=data_dir,
        config=config,
        allow_port_fallback=allow_port_fallback,
        prefer_stable_port=prefer_stable_port,
        exclude_ports=exclude_ports,
    )
    bridge.port = int(port or 0)
    return bridge


def _normalize_system_proxy_url(raw: Any) -> Optional[str]:
    text = str(raw or '').strip()
    if not text:
        return None
    if '://' not in text:
        text = 'http://' + text
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme == 'socks':
        scheme = 'socks5h'
        text = 'socks5h://' + text.split('://', 1)[1]
        parsed = urlsplit(text)
    if scheme not in ('http', 'https', 'socks4', 'socks4a', 'socks5', 'socks5h'):
        return None
    if not parsed.hostname or not parsed.port:
        return None
    return text


def _loopback_port_listening(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _suite_own_proxy_ports(state: Any) -> set:
    ports = set()
    if state is None:
        return ports
    cfg = getattr(state, 'cfg', None)
    if isinstance(cfg, dict):
        sp = cfg.get('shared_proxy_port')
        if isinstance(sp, int) and sp > 0:
            ports.add(sp)
    eng_url = getattr(state, 'engine_proxy_url', None)
    if isinstance(eng_url, str) and eng_url:
        try:
            p = urlsplit(eng_url).port
            if p:
                ports.add(int(p))
        except ValueError:
            pass
    bridge = getattr(state, 'outbound_bridge', None)
    bport = getattr(bridge, 'port', None)
    if isinstance(bport, int) and bport > 0:
        ports.add(bport)
    return ports


def resolve_local_system_proxy(state: Any = None, probe_timeout: float = 0.35) -> Optional[str]:
    """Return reachable Windows local system proxy (WinINET / env) for unbound requests only."""
    if sys.platform != 'win32':
        return None
    if state is not None and callable(getattr(state, 'is_local_mode', None)) and not state.is_local_mode():
        return None

    own_ports = _suite_own_proxy_ports(state)
    sources = []
    if hasattr(urllib.request, 'getproxies_registry'):
        try:
            sources.append(urllib.request.getproxies_registry() or {})
        except Exception:
            pass
    try:
        sources.append(urllib.request.getproxies_environment() or {})
    except Exception:
        pass

    seen = set()
    for mapping in sources:
        if not isinstance(mapping, dict):
            continue
        for key in ('https', 'http', 'all'):
            candidate = _normalize_system_proxy_url(mapping.get(key))
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            parsed = urlsplit(candidate)
            host = (parsed.hostname or '').lower()
            port = int(parsed.port or 0)
            if host in ('127.0.0.1', 'localhost', '::1'):
                if port in own_ports:
                    continue
                if probe_timeout and probe_timeout > 0 and not _loopback_port_listening(host, port, probe_timeout):
                    continue
            return candidate
    return None


@asynccontextmanager
async def open_request_proxy(state: Any, proxy_target: Any, *, allow_system_proxy: bool = False):
    """Yield (proxy_url, kind) reusing active bridge when possible; never falls back for bound profiles."""
    if proxy_target:
        sig = proxy_target.get('signature') if isinstance(proxy_target, dict) else ''
        existing = getattr(state, 'outbound_bridge', None) if state is not None else None
        existing_url = getattr(state, 'engine_proxy_url', None) if state is not None else None
        if (
            sig
            and existing is not None
            and existing_url
            and getattr(existing, 'signature', '') == sig
            and existing.is_alive()
        ):
            yield existing_url, 'bound'
            return
        async with OutboundProxy(
            proxy_target,
            data_dir=getattr(state, 'data', None),
            config=getattr(state, 'cfg', None),
        ) as bridge:
            yield bridge.url, 'bound'
            return

    if allow_system_proxy:
        sys_proxy = await asyncio.to_thread(resolve_local_system_proxy, state)
        if sys_proxy:
            if sys_proxy.startswith('http://'):
                yield sys_proxy, 'system'
                return
            async with OutboundProxy(
                sys_proxy,
                data_dir=getattr(state, 'data', None),
                config=getattr(state, 'cfg', None),
            ) as bridge:
                yield bridge.url, 'system'
                return

    yield None, 'direct'
