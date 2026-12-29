"""Loopback HTTP bridge: pure-Python for simple HTTP(S)/SOCKS4/SOCKS5, sing-box for advanced/chained proxies."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ssl
from typing import Any, Dict, Optional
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
    def __init__(self, target: Any, *, data_dir: Any = None, config: Optional[Dict[str, Any]] = None):
        self._data_dir = data_dir
        self._config = config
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
            )
            await self._singbox.__aenter__()
            self.url = self._singbox.url
            self.port = self._singbox.port
            return self

        if self.upstream:
            self.server = await asyncio.start_server(self.handle, '127.0.0.1', self.port, limit=65536)
            bound_port = self.server.sockets[0].getsockname()[1]
            self.port = bound_port
            self.url = 'http://127.0.0.1:%d' % bound_port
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


def create_proxy_bridge(target: Any, data_dir: Any = None, port: int = 0, config: Optional[Dict[str, Any]] = None) -> OutboundProxy:
    bridge = OutboundProxy(target, data_dir=data_dir, config=config)
    bridge.port = int(port or 0)
    return bridge
