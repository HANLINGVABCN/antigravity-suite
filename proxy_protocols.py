"""Native anti-censorship proxy protocol parser, validator, link builder, redactor, and sing-box config generator."""
from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress
import json
import re
import urllib.parse
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

BASIC_PROTOCOLS: Tuple[str, ...] = ('http', 'https', 'socks5')
LEGACY_PROTOCOLS: Tuple[str, ...] = ('socks4', 'socks4a')
SINGBOX_PROTOCOLS: Tuple[str, ...] = (
    'vless',
    'hysteria2',
    'tuic',
    'trojan',
    'vmess',
    'anytls',
    'shadowsocks',
)
SUPPORTED_PROTOCOLS: Tuple[str, ...] = BASIC_PROTOCOLS + SINGBOX_PROTOCOLS

PROTOCOL_ALIASES: Dict[str, str] = {
    'ss5': 'socks5',
    'socks': 'socks5',
    'socks5h': 'socks5',
    'hy2': 'hysteria2',
    'ss': 'shadowsocks',
}

SCHEME_PREFIXES: Tuple[str, ...] = (
    'http://',
    'https://',
    'socks5://',
    'socks5h://',
    'socks://',
    'ss5://',
    'socks4://',
    'socks4a://',
    'vless://',
    'hysteria2://',
    'hy2://',
    'tuic://',
    'trojan://',
    'vmess://',
    'anytls://',
    'ss://',
    'shadowsocks://',
)

PROTOCOL_LABELS: Dict[str, str] = {
    'socks5': 'SOCKS5',
    'https': 'HTTPS',
    'http': 'HTTP',
    'vless': 'VLESS',
    'hysteria2': 'Hysteria2',
    'tuic': 'TUIC v5',
    'trojan': 'Trojan',
    'vmess': 'VMess',
    'anytls': 'AnyTLS',
    'shadowsocks': 'Shadowsocks',
    'socks4': 'SOCKS4',
    'socks4a': 'SOCKS4a',
}

SUPPORTED_ERROR_MSG = (
    '仅支持 HTTP、HTTPS、SOCKS5、VLESS、Hysteria2、TUIC、Trojan、VMess、AnyTLS 和 Shadowsocks 协议'
)

SECRET_CONFIG_KEYS = frozenset({
    'uuid',
    'password',
    'obfs_password',
    'auth',
    'private_key',
    'secret',
    'token',
    'key',
    'psk',
})

TRANSPORTS: Tuple[str, ...] = ('tcp', 'ws', 'grpc', 'httpupgrade', 'http', 'xhttp')
TRANSPORT_ALIASES: Dict[str, str] = {
    '': 'tcp',
    'raw': 'tcp',
    'tcp': 'tcp',
    'ws': 'ws',
    'websocket': 'ws',
    'grpc': 'grpc',
    'httpupgrade': 'httpupgrade',
    'http': 'http',
    'h2': 'http',
    'xhttp': 'xhttp',
    'splithttp': 'xhttp',
}

SHADOWSOCKS_METHODS = frozenset({
    '2022-blake3-aes-128-gcm',
    '2022-blake3-aes-256-gcm',
    '2022-blake3-chacha20-poly1305',
    'aes-128-gcm',
    'aes-192-gcm',
    'aes-256-gcm',
    'chacha20-ietf-poly1305',
    'xchacha20-ietf-poly1305',
    'aes-128-ctr',
    'aes-192-ctr',
    'aes-256-ctr',
    'aes-128-cfb',
    'aes-192-cfb',
    'aes-256-cfb',
    'rc4-md5',
    'chacha20-ietf',
    'xchacha20',
    'none',
    'plain',
})

TUIC_CONGESTION_CONTROLS = frozenset({'cubic', 'new_reno', 'bbr'})
TUIC_UDP_RELAY_MODES = frozenset({'native', 'quic'})
VMESS_CIPHERS = frozenset({'auto', 'aes-128-gcm', 'chacha20-poly1305', 'none', 'zero'})

_DURATION_RE = re.compile(r'^\d+(?:ms|s|m|h)$')
_MPORT_RE = re.compile(r'^\d{1,5}(?:[-:]\d{1,5})?(?:,\d{1,5}(?:[-:]\d{1,5})?)*$')
_HEX_RE = re.compile(r'^[0-9a-fA-F]*$')


def normalize_protocol(protocol: Any) -> str:
    if not isinstance(protocol, str):
        raise ValueError('协议必须是字符串')
    value = protocol.lower().strip()
    return PROTOCOL_ALIASES.get(value, value)


def is_basic_protocol(protocol: Any, *, allow_legacy: bool = False) -> bool:
    proto = normalize_protocol(protocol)
    if proto in BASIC_PROTOCOLS:
        return True
    return allow_legacy and proto in LEGACY_PROTOCOLS


def is_singbox_protocol(protocol: Any) -> bool:
    return normalize_protocol(protocol) in SINGBOX_PROTOCOLS


def node_requires_singbox(node: Dict[str, Any]) -> bool:
    if not isinstance(node, dict):
        return False
    if str(node.get('upstream_proxy_id') or '').strip():
        return True
    try:
        return is_singbox_protocol(node.get('protocol', 'http'))
    except ValueError:
        return False


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _clean_str(value: Any, label: str, *, allow_space: bool = True, max_len: int = 2048) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError(f'{label}必须是字符串')
    text = value.strip()
    if len(text) > max_len:
        raise ValueError(f'{label}长度超出限制')
    if _has_control_chars(text):
        raise ValueError(f'{label}包含非法控制字符')
    if not allow_space and any(ch.isspace() for ch in text):
        raise ValueError(f'{label}不能包含空白字符')
    return text


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ('1', 'true', 'yes', 'on'):
            return True
        if low in ('', '0', 'false', 'no', 'off'):
            return False
    raise ValueError('布尔参数格式无效')


def _parse_alpn(value: Any) -> List[str]:
    if value is None or value == '' or value == []:
        return []
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.split(',')]
    elif isinstance(value, (list, tuple)):
        raw_items = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError('ALPN 条目必须是字符串')
            raw_items.append(item.strip())
    else:
        raise ValueError('ALPN 必须是字符串或列表')
    result: List[str] = []
    for item in raw_items:
        if not item:
            continue
        if _has_control_chars(item) or any(ch.isspace() for ch in item):
            raise ValueError('ALPN 包含无效字符')
        if item not in result:
            result.append(item)
    return result


def _parse_nonneg_int(value: Any, label: str, *, max_value: int = 1000000) -> int:
    if value is None or value == '':
        return 0
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f'{label}必须是非负整数')
    if isinstance(value, str):
        text = value.strip()
        # Accept "100 Mbps" / "100mbps" style values from Hysteria2 URIs
        match = re.match(r'^(\d+)\s*(?:mbps|m)?$', text, re.I)
        if match:
            text = match.group(1)
        try:
            num = int(text)
        except ValueError as exc:
            raise ValueError(f'{label}必须是非负整数') from exc
    elif isinstance(value, int):
        num = value
    else:
        raise ValueError(f'{label}必须是非负整数')
    if num < 0 or num > max_value:
        raise ValueError(f'{label}超出有效范围')
    return num


def _decode_b64_text(raw: str) -> str:
    cleaned = ''.join(raw.strip().split())
    if not cleaned:
        raise ValueError('Base64 内容为空')
    pad = '=' * (-len(cleaned) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            data = decoder((cleaned + pad).encode('ascii'))
            return data.decode('utf-8')
        except Exception:
            continue
    raise ValueError('Base64 解码失败')


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def validate_host(host: Any) -> str:
    if not isinstance(host, str):
        raise ValueError('节点文本字段必须是字符串')
    cleaned = host.strip().strip('[]')
    if (
        not cleaned
        or any(ch in cleaned for ch in '/@?# \\')
        or _has_control_chars(cleaned)
    ):
        raise ValueError('请填写有效的代理名称、主机和端口')
    if ':' in cleaned:
        try:
            ipaddress.IPv6Address(cleaned)
        except ValueError as exc:
            raise ValueError('IPv6 地址格式无效') from exc
    return cleaned


def validate_port(port: Any) -> int:
    try:
        if isinstance(port, bool) or isinstance(port, float):
            raise ValueError()
        num = int(port)
    except (ValueError, TypeError) as exc:
        raise ValueError('端口必须是 1–65535 的整数') from exc
    if not 1 <= num <= 65535:
        raise ValueError('请填写有效的代理名称、主机和端口')
    return num


def _normalize_uuid(raw: Any, label: str = 'UUID') -> str:
    text = _clean_str(raw, label, allow_space=False, max_len=128)
    if not text:
        raise ValueError(f'缺少 {label}')
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def _normalize_mport(raw: Any) -> str:
    text = _clean_str(raw, '端口跳跃 mport', allow_space=False, max_len=256)
    if not text:
        return ''
    if not _MPORT_RE.fullmatch(text):
        raise ValueError('Hysteria2 端口跳跃 mport 格式无效（示例：20000-30000）')
    parts: List[str] = []
    for seg in text.split(','):
        if '-' in seg or ':' in seg:
            sep = '-' if '-' in seg else ':'
            a_s, b_s = seg.split(sep, 1)
            a, b = int(a_s), int(b_s)
            if not (1 <= a <= 65535 and 1 <= b <= 65535 and a <= b):
                raise ValueError('Hysteria2 端口跳跃范围无效')
            parts.append(f'{a}-{b}')
        else:
            p = int(seg)
            if not 1 <= p <= 65535:
                raise ValueError('Hysteria2 端口跳跃端口无效')
            parts.append(str(p))
    return ','.join(parts)


def _normalize_transport_fields(cfg: Dict[str, Any], allowed_transports: Tuple[str, ...]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    raw_t = _clean_str(cfg.get('transport', cfg.get('type', 'tcp')), '传输层协议', allow_space=False).lower()
    transport = TRANSPORT_ALIASES.get(raw_t, raw_t)
    if transport not in allowed_transports:
        raise ValueError(f'不支持的传输层类型：{transport}')
    if transport != 'tcp':
        out['transport'] = transport
    path = _clean_str(cfg.get('path', ''), '传输路径', allow_space=True)
    host = _clean_str(cfg.get('host', cfg.get('transport_host', '')), '传输 Host', allow_space=False)
    service_name = _clean_str(
        cfg.get('service_name', cfg.get('serviceName', '')), 'gRPC serviceName', allow_space=False
    )
    mode = _clean_str(cfg.get('mode', ''), '传输模式', allow_space=False)
    header_type = _clean_str(cfg.get('header_type', cfg.get('headerType', '')), '伪装类型', allow_space=False)
    if path:
        out['path'] = path
    if host:
        out['host'] = host
    if service_name:
        out['service_name'] = service_name
    if mode:
        out['mode'] = mode
    if header_type and header_type.lower() != 'none':
        out['header_type'] = header_type
    return out


def validate_config(
    protocol: str,
    config: Optional[Dict[str, Any]],
    *,
    password: str = '',
) -> Tuple[Dict[str, Any], str]:
    """Validate and canonicalize protocol-specific config and password.

    Returns (clean_config, normalized_password).
    """
    proto = normalize_protocol(protocol)
    if config is None:
        cfg: Dict[str, Any] = {}
    elif isinstance(config, dict):
        cfg = dict(config)
    else:
        raise ValueError('协议配置必须是对象')

    if proto in BASIC_PROTOCOLS or proto in LEGACY_PROTOCOLS:
        # Basic protocols do not carry advanced config.
        return {}, password

    if proto == 'vless':
        raw_uuid = cfg.get('uuid') or password
        clean: Dict[str, Any] = {'uuid': _normalize_uuid(raw_uuid, 'VLESS UUID')}
        sec = _clean_str(cfg.get('security', 'none'), '安全层', allow_space=False).lower() or 'none'
        if sec not in ('none', 'tls', 'reality'):
            raise ValueError('VLESS 安全层仅支持 none、tls 或 reality')
        if sec != 'none':
            clean['security'] = sec
        encryption = _clean_str(cfg.get('encryption', 'none'), '加密参数', allow_space=False) or 'none'
        if encryption != 'none':
            clean['encryption'] = encryption
        flow = _clean_str(cfg.get('flow', ''), 'VLESS Flow', allow_space=False)
        if flow:
            clean['flow'] = flow
        pkt = _clean_str(
            cfg.get('packet_encoding', cfg.get('packetEncoding', '')), 'Packet Encoding', allow_space=False
        )
        if pkt:
            clean['packet_encoding'] = pkt
        sni = _clean_str(cfg.get('sni', ''), 'SNI', allow_space=False)
        fp = _clean_str(cfg.get('fp', ''), 'uTLS 指纹', allow_space=False)
        alpn = _parse_alpn(cfg.get('alpn'))
        insecure = _parse_bool(cfg.get('insecure', cfg.get('allowInsecure', cfg.get('allow_insecure', False))))
        if sni:
            clean['sni'] = sni
        if fp:
            clean['fp'] = fp
        if alpn:
            clean['alpn'] = alpn
        if insecure:
            clean['insecure'] = True
        if sec == 'reality':
            pbk = _clean_str(cfg.get('pbk', cfg.get('public_key', '')), 'Reality 公钥 (pbk)', allow_space=False)
            if not pbk:
                raise ValueError('VLESS Reality 必须填写公钥 (pbk)')
            sid = _clean_str(cfg.get('sid', cfg.get('short_id', '')), 'Reality ShortId (sid)', allow_space=False)
            if sid and not _HEX_RE.fullmatch(sid):
                raise ValueError('Reality ShortId (sid) 必须是十六进制字符串')
            spx = _clean_str(cfg.get('spx', cfg.get('spider_x', '')), 'Reality SpiderX (spx)', allow_space=True)
            clean['pbk'] = pbk
            if sid:
                clean['sid'] = sid
            if spx:
                clean['spx'] = spx
        clean.update(_normalize_transport_fields(cfg, ('tcp', 'ws', 'grpc', 'httpupgrade', 'http', 'xhttp')))
        return clean, ''

    if proto == 'hysteria2':
        auth_pwd = password if password != '' else _clean_str(cfg.get('auth', cfg.get('password', '')), 'Hysteria2 密码')
        if not auth_pwd:
            raise ValueError('Hysteria2 必须填写认证密码')
        if _has_control_chars(auth_pwd):
            raise ValueError('Hysteria2 认证密码包含非法字符')
        clean = {}
        sni = _clean_str(cfg.get('sni', ''), 'SNI', allow_space=False)
        alpn = _parse_alpn(cfg.get('alpn'))
        insecure = _parse_bool(cfg.get('insecure', cfg.get('allowInsecure', cfg.get('allow_insecure', False))))
        obfs = _clean_str(cfg.get('obfs', ''), '混淆类型', allow_space=False).lower()
        obfs_password = _clean_str(cfg.get('obfs_password', cfg.get('obfs-password', '')), '混淆密码', allow_space=True)
        pin = _clean_str(cfg.get('pin_sha256', cfg.get('pinSHA256', '')), '证书指纹 pinSHA256', allow_space=False)
        up_mbps = _parse_nonneg_int(cfg.get('up_mbps', cfg.get('up', 0)), '上行带宽 (Mbps)')
        down_mbps = _parse_nonneg_int(cfg.get('down_mbps', cfg.get('down', 0)), '下行带宽 (Mbps)')
        mport = _normalize_mport(cfg.get('mport', ''))
        if obfs and obfs != 'salamander':
            raise ValueError('Hysteria2 混淆类型目前仅支持 salamander')
        if obfs == 'salamander' and not obfs_password:
            raise ValueError('启用 Hysteria2 salamander 混淆时必须填写混淆密码')
        if sni:
            clean['sni'] = sni
        if alpn:
            clean['alpn'] = alpn
        if insecure:
            clean['insecure'] = True
        if obfs:
            clean['obfs'] = obfs
            clean['obfs_password'] = obfs_password
        if pin:
            clean['pin_sha256'] = pin
        if up_mbps > 0:
            clean['up_mbps'] = up_mbps
        if down_mbps > 0:
            clean['down_mbps'] = down_mbps
        if mport:
            clean['mport'] = mport
        return clean, auth_pwd

    if proto == 'tuic':
        clean = {'uuid': _normalize_uuid(cfg.get('uuid'), 'TUIC UUID')}
        cc = _clean_str(cfg.get('congestion_control', 'bbr'), '拥塞控制', allow_space=False).lower() or 'bbr'
        if cc not in TUIC_CONGESTION_CONTROLS:
            raise ValueError('TUIC 拥塞控制仅支持 cubic、new_reno 或 bbr')
        udp_mode = _clean_str(cfg.get('udp_relay_mode', 'native'), 'UDP 中继模式', allow_space=False).lower() or 'native'
        if udp_mode not in TUIC_UDP_RELAY_MODES:
            raise ValueError('TUIC UDP 中继模式仅支持 native 或 quic')
        sni = _clean_str(cfg.get('sni', ''), 'SNI', allow_space=False)
        alpn = _parse_alpn(cfg.get('alpn'))
        insecure = _parse_bool(cfg.get('insecure', cfg.get('allow_insecure', cfg.get('allowInsecure', False))))
        disable_sni = _parse_bool(cfg.get('disable_sni', False))
        zero_rtt = _parse_bool(cfg.get('zero_rtt_handshake', False))
        clean['congestion_control'] = cc
        clean['udp_relay_mode'] = udp_mode
        if sni:
            clean['sni'] = sni
        if alpn:
            clean['alpn'] = alpn
        if insecure:
            clean['insecure'] = True
        if disable_sni:
            clean['disable_sni'] = True
        if zero_rtt:
            clean['zero_rtt_handshake'] = True
        if _has_control_chars(password):
            raise ValueError('TUIC 密码包含非法字符')
        return clean, password

    if proto == 'trojan':
        if not password:
            raise ValueError('Trojan 必须填写密码')
        if _has_control_chars(password):
            raise ValueError('Trojan 密码包含非法字符')
        clean = {}
        sni = _clean_str(cfg.get('sni', ''), 'SNI', allow_space=False)
        fp = _clean_str(cfg.get('fp', ''), 'uTLS 指纹', allow_space=False)
        alpn = _parse_alpn(cfg.get('alpn'))
        insecure = _parse_bool(cfg.get('insecure', cfg.get('allowInsecure', cfg.get('allow_insecure', False))))
        if sni:
            clean['sni'] = sni
        if fp:
            clean['fp'] = fp
        if alpn:
            clean['alpn'] = alpn
        if insecure:
            clean['insecure'] = True
        clean.update(_normalize_transport_fields(cfg, ('tcp', 'ws', 'grpc', 'httpupgrade', 'http')))
        return clean, password

    if proto == 'vmess':
        raw_uuid = cfg.get('uuid') or password
        clean = {'uuid': _normalize_uuid(raw_uuid, 'VMess UUID')}
        alter_id = _parse_nonneg_int(cfg.get('alter_id', cfg.get('aid', 0)), 'AlterId', max_value=65535)
        cipher = _clean_str(cfg.get('cipher', cfg.get('scy', 'auto')), 'VMess 加密方式', allow_space=False).lower() or 'auto'
        if cipher not in VMESS_CIPHERS:
            raise ValueError('VMess 加密方式仅支持 auto、aes-128-gcm、chacha20-poly1305、none 或 zero')
        sec = _clean_str(cfg.get('security', 'none'), 'TLS 开关', allow_space=False).lower() or 'none'
        if sec not in ('none', 'tls'):
            raise ValueError('VMess 安全层仅支持 none 或 tls')
        if alter_id:
            clean['alter_id'] = alter_id
        if cipher != 'auto':
            clean['cipher'] = cipher
        if sec == 'tls':
            clean['security'] = 'tls'
        sni = _clean_str(cfg.get('sni', ''), 'SNI', allow_space=False)
        fp = _clean_str(cfg.get('fp', ''), 'uTLS 指纹', allow_space=False)
        alpn = _parse_alpn(cfg.get('alpn'))
        insecure = _parse_bool(cfg.get('insecure', cfg.get('allowInsecure', cfg.get('allow_insecure', False))))
        pkt = _clean_str(
            cfg.get('packet_encoding', cfg.get('packetEncoding', '')), 'Packet Encoding', allow_space=False
        )
        if sni:
            clean['sni'] = sni
        if fp:
            clean['fp'] = fp
        if alpn:
            clean['alpn'] = alpn
        if insecure:
            clean['insecure'] = True
        if pkt:
            clean['packet_encoding'] = pkt
        clean.update(_normalize_transport_fields(cfg, ('tcp', 'ws', 'grpc', 'httpupgrade', 'http')))
        return clean, ''

    if proto == 'anytls':
        if not password:
            raise ValueError('AnyTLS 必须填写密码')
        if _has_control_chars(password):
            raise ValueError('AnyTLS 密码包含非法字符')
        clean = {}
        sni = _clean_str(cfg.get('sni', ''), 'SNI', allow_space=False)
        fp = _clean_str(cfg.get('fp', ''), 'uTLS 指纹', allow_space=False)
        alpn = _parse_alpn(cfg.get('alpn'))
        insecure = _parse_bool(cfg.get('insecure', cfg.get('allowInsecure', cfg.get('allow_insecure', False))))
        check_interval = _clean_str(cfg.get('idle_session_check_interval', ''), 'idle_session_check_interval', allow_space=False)
        idle_timeout = _clean_str(cfg.get('idle_session_timeout', ''), 'idle_session_timeout', allow_space=False)
        if check_interval and not _DURATION_RE.fullmatch(check_interval):
            raise ValueError('idle_session_check_interval 格式无效（示例：30s）')
        if idle_timeout and not _DURATION_RE.fullmatch(idle_timeout):
            raise ValueError('idle_session_timeout 格式无效（示例：30s）')
        min_idle_raw = cfg.get('min_idle_session')
        if sni:
            clean['sni'] = sni
        if fp:
            clean['fp'] = fp
        if alpn:
            clean['alpn'] = alpn
        if insecure:
            clean['insecure'] = True
        if check_interval:
            clean['idle_session_check_interval'] = check_interval
        if idle_timeout:
            clean['idle_session_timeout'] = idle_timeout
        if min_idle_raw not in (None, ''):
            clean['min_idle_session'] = _parse_nonneg_int(min_idle_raw, 'min_idle_session', max_value=1024)
        return clean, password

    if proto == 'shadowsocks':
        method = _clean_str(cfg.get('method', ''), 'Shadowsocks 加密方式', allow_space=False).lower()
        if not method or method not in SHADOWSOCKS_METHODS:
            raise ValueError('不支持的 Shadowsocks 加密方式：' + (method or '未指定'))
        if method not in ('none', 'plain') and not password:
            raise ValueError('Shadowsocks 必须填写密码')
        if _has_control_chars(password):
            raise ValueError('Shadowsocks 密码包含非法字符')
        clean = {'method': method}
        plugin = _clean_str(cfg.get('plugin', ''), 'Shadowsocks 插件', allow_space=False)
        plugin_opts = _clean_str(cfg.get('plugin_opts', ''), 'Shadowsocks 插件参数', allow_space=True)
        uot = _parse_bool(cfg.get('uot', cfg.get('udp_over_tcp', False)))
        if plugin:
            clean['plugin'] = plugin
        if plugin_opts:
            clean['plugin_opts'] = plugin_opts
        if uot:
            clean['uot'] = True
        return clean, password

    raise ValueError(SUPPORTED_ERROR_MSG)


def validate_node_fields(
    name: Any,
    protocol: Any,
    host: Any,
    port: Any,
    username: Any = '',
    password: Any = '',
    config: Optional[Dict[str, Any]] = None,
    upstream_proxy_id: Any = '',
    *,
    allow_legacy: bool = False,
) -> Dict[str, Any]:
    if not all(isinstance(v, str) for v in (name, protocol, host, username, password)):
        raise ValueError('节点文本字段必须是字符串')
    if upstream_proxy_id is None:
        upstream_proxy_id = ''
    if not isinstance(upstream_proxy_id, str):
        raise ValueError('前置跳板代理 ID 必须是字符串')
    proto = normalize_protocol(protocol)
    if proto not in SUPPORTED_PROTOCOLS and not (allow_legacy and proto in LEGACY_PROTOCOLS):
        raise ValueError(SUPPORTED_ERROR_MSG)
    clean_name = name.strip()
    if not clean_name or _has_control_chars(clean_name):
        raise ValueError('请填写有效的代理名称、主机和端口')
    clean_host = validate_host(host)
    clean_port = validate_port(port)
    clean_user = username.strip()
    if _has_control_chars(clean_user):
        raise ValueError('用户名包含非法控制字符')
    clean_config, norm_password = validate_config(proto, config, password=password)
    if proto in SINGBOX_PROTOCOLS:
        clean_user = ''
    result: Dict[str, Any] = {
        'name': clean_name,
        'protocol': proto,
        'host': clean_host,
        'port': clean_port,
        'username': clean_user,
        'password': norm_password,
    }
    if clean_config:
        result['config'] = clean_config
    clean_upstream = upstream_proxy_id.strip()
    if clean_upstream:
        result['upstream_proxy_id'] = clean_upstream
    return result


def split_import_lines(text: str) -> List[str]:
    """Split line-based import input or decode a base64 subscription bundle into link lines."""
    if not isinstance(text, str):
        raise ValueError('请填写 1–100 个节点链接，每行一个')
    raw = text.strip()
    if not raw:
        return []
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    # Detect raw base64 subscription payload (single blob or wrapped base64 lines without :// or host:port)
    joined = ''.join(lines)
    if '://' not in joined and ':' not in joined and len(joined) >= 16:
        try:
            decoded = _decode_b64_text(joined)
            candidate_lines = [line.strip() for line in decoded.splitlines() if line.strip()]
            if candidate_lines and all(
                line.lower().startswith(SCHEME_PREFIXES) for line in candidate_lines
            ):
                return candidate_lines
        except ValueError:
            pass
    return lines


def _split_hostport(hostport: str) -> Tuple[str, Optional[int]]:
    hp = hostport.strip()
    if not hp:
        raise ValueError('节点链接缺少主机地址')
    if hp.startswith('['):
        end = hp.find(']')
        if end < 0:
            raise ValueError('节点链接中的 IPv6 地址格式无效')
        host = hp[1:end].strip()
        rest = hp[end + 1:]
        if not rest:
            return host, None
        if not rest.startswith(':'):
            raise ValueError('节点链接中的端口格式无效')
        port_str = rest[1:]
        if not port_str.isdigit():
            raise ValueError('端口必须是 1–65535 的整数')
        return host, int(port_str)
    if ':' in hp:
        host, port_str = hp.rsplit(':', 1)
        if not port_str.isdigit():
            raise ValueError('端口必须是 1–65535 的整数')
        return host.strip(), int(port_str)
    return hp, None


def _query_first(qs: Dict[str, List[str]], *keys: str, default: str = '') -> str:
    lower_map = {k.lower(): v for k, v in qs.items()}
    for key in keys:
        vals = qs.get(key)
        if vals is None:
            vals = lower_map.get(key.lower())
        if vals:
            return vals[0]
    return default


def _parse_uri_parts(row: str) -> Tuple[str, str, str, str, Dict[str, List[str]], str]:
    """Return (scheme, userinfo, hostport, path, query_dict, fragment)."""
    scheme_sep = row.find('://')
    scheme = row[:scheme_sep].lower().strip()
    rest = row[scheme_sep + 3:]
    fragment = ''
    if '#' in rest:
        rest, raw_frag = rest.split('#', 1)
        fragment = urllib.parse.unquote(raw_frag).strip()
    query_str = ''
    if '?' in rest:
        rest, query_str = rest.split('?', 1)
    path = ''
    if '/' in rest:
        authority, path = rest.split('/', 1)
        path = '/' + path
    else:
        authority = rest
    userinfo = ''
    hostport = authority
    if '@' in authority:
        userinfo, hostport = authority.rsplit('@', 1)
    qs = urllib.parse.parse_qs(query_str, keep_blank_values=True) if query_str else {}
    return scheme, userinfo, hostport, path, qs, fragment


def _parse_vmess_link(row: str, fallback_name: str) -> Dict[str, Any]:
    rest = row[len('vmess://'):].strip()
    frag_name = ''
    if '#' in rest:
        before_hash, raw_frag = rest.split('#', 1)
        frag_name = urllib.parse.unquote(raw_frag).strip()
    else:
        before_hash = rest

    # URI form: vmess://uuid@host:port?...#name
    if '@' in before_hash.split('?', 1)[0]:
        _, userinfo, hostport, path, qs, fragment = _parse_uri_parts(row)
        if path not in ('', '/'):
            raise ValueError('VMess 节点链接路径无效')
        host, port = _split_hostport(hostport)
        if port is None:
            port = 443
        raw_uuid = urllib.parse.unquote(userinfo).split(':', 1)[0]
        cfg: Dict[str, Any] = {
            'uuid': raw_uuid,
            'alter_id': _query_first(qs, 'aid', 'alterId', 'alter_id', default='0'),
            'cipher': _query_first(qs, 'scy', 'cipher', 'encryption', default='auto'),
            'security': _query_first(qs, 'security', 'tls', default='none'),
            'transport': _query_first(qs, 'type', 'net', default='tcp'),
            'sni': _query_first(qs, 'sni', 'servername'),
            'fp': _query_first(qs, 'fp', 'fingerprint'),
            'alpn': _query_first(qs, 'alpn'),
            'insecure': _query_first(qs, 'allowInsecure', 'insecure', 'allow_insecure', default='0'),
            'path': _query_first(qs, 'path'),
            'host': _query_first(qs, 'host'),
            'service_name': _query_first(qs, 'serviceName', 'service_name'),
            'mode': _query_first(qs, 'mode'),
            'packet_encoding': _query_first(qs, 'packetEncoding', 'packet_encoding'),
        }
        if cfg['security'] in ('1', 'true'):
            cfg['security'] = 'tls'
        name = fragment or fallback_name
        return validate_node_fields(name, 'vmess', host, port, '', '', cfg)

    # Standard V2RayN Base64 JSON: vmess://<base64-json>
    try:
        decoded = _decode_b64_text(before_hash)
        payload = json.loads(decoded)
    except Exception as exc:
        raise ValueError('VMess Base64 链接格式无效') from exc
    if not isinstance(payload, dict):
        raise ValueError('VMess 链接 JSON 内容无效')
    host = str(payload.get('add') or '')
    port = payload.get('port', 0)
    tls_val = str(payload.get('tls') or '').strip().lower()
    security = 'tls' if tls_val in ('tls', '1', 'true', 'xtls') else 'none'
    net = str(payload.get('net') or 'tcp').strip().lower()
    raw_path = str(payload.get('path') or '')
    service_name = str(payload.get('serviceName') or '')
    if net == 'grpc' and not service_name and raw_path:
        service_name = raw_path
        raw_path = ''
    cfg = {
        'uuid': str(payload.get('id') or ''),
        'alter_id': payload.get('aid', 0),
        'cipher': str(payload.get('scy') or 'auto'),
        'security': security,
        'transport': net,
        'header_type': str(payload.get('type') or ''),
        'host': str(payload.get('host') or ''),
        'path': raw_path,
        'service_name': service_name,
        'sni': str(payload.get('sni') or ''),
        'fp': str(payload.get('fp') or ''),
        'alpn': payload.get('alpn') or '',
        'insecure': payload.get('allowInsecure', payload.get('skip-cert-verify', False)),
    }
    name = frag_name or str(payload.get('ps') or '').strip() or fallback_name
    return validate_node_fields(name, 'vmess', host, port, '', '', cfg)


def _parse_ss_link(row: str, fallback_name: str) -> Dict[str, Any]:
    _, userinfo, hostport, path, qs, fragment = _parse_uri_parts(row)
    if path not in ('', '/'):
        raise ValueError('Shadowsocks 链接路径无效')
    method = ''
    password = ''
    host = ''
    port: Optional[int] = None

    if userinfo:
        # SIP002: plain method:password@host:port OR base64(method:password)@host:port
        host, port = _split_hostport(hostport)
        raw_ui = urllib.parse.unquote(userinfo)
        if ':' in raw_ui:
            cand_method, cand_pwd = raw_ui.split(':', 1)
            if cand_method.strip().lower() in SHADOWSOCKS_METHODS:
                method, password = cand_method.strip().lower(), cand_pwd
        if not method:
            decoded_ui = _decode_b64_text(raw_ui)
            if ':' not in decoded_ui:
                raise ValueError('Shadowsocks 认证信息格式无效')
            method, password = decoded_ui.split(':', 1)
            method = method.strip().lower()
    else:
        # Legacy: ss://base64(method:password@host:port)#name
        if not hostport:
            raise ValueError('Shadowsocks 链接缺少节点信息')
        try:
            decoded_all = _decode_b64_text(urllib.parse.unquote(hostport))
        except ValueError as exc:
            raise ValueError('Shadowsocks 链接格式无效') from exc
        if '@' not in decoded_all:
            raise ValueError('Shadowsocks 链接格式无效')
        creds, hp = decoded_all.rsplit('@', 1)
        if ':' not in creds:
            raise ValueError('Shadowsocks 链接缺少加密方式或密码')
        method, password = creds.split(':', 1)
        method = method.strip().lower()
        host, port = _split_hostport(hp)

    if port is None:
        raise ValueError('Shadowsocks 链接缺少端口')

    cfg: Dict[str, Any] = {'method': method}
    raw_plugin = _query_first(qs, 'plugin')
    if raw_plugin:
        if ';' in raw_plugin:
            plugin_name, plugin_opts = raw_plugin.split(';', 1)
            cfg['plugin'] = plugin_name.strip()
            if plugin_opts.strip():
                cfg['plugin_opts'] = plugin_opts.strip()
        else:
            cfg['plugin'] = raw_plugin.strip()
    uot_val = _query_first(qs, 'uot', 'udp_over_tcp')
    if uot_val:
        cfg['uot'] = uot_val
    name = fragment or fallback_name
    return validate_node_fields(name, 'shadowsocks', host, port, '', password, cfg)


def parse_link(row: str, fallback_name: str = '导入节点', *, allow_legacy: bool = False) -> Dict[str, Any]:
    if not isinstance(row, str) or not row.strip() or len(row.splitlines()) != 1:
        raise ValueError('编辑节点时只能填写一个链接')
    text = row.strip()
    if '://' not in text:
        text = 'http://' + text
    scheme = text.split('://', 1)[0].lower().strip()
    protocol = normalize_protocol(scheme)
    if protocol not in SUPPORTED_PROTOCOLS and not (allow_legacy and protocol in LEGACY_PROTOCOLS):
        raise ValueError(SUPPORTED_ERROR_MSG)

    if protocol in BASIC_PROTOCOLS or protocol in LEGACY_PROTOCOLS:
        parsed = urllib.parse.urlsplit(text)
        if parsed.path not in ('', '/') or parsed.query or not parsed.hostname:
            raise ValueError('节点链接无效')
        port = parsed.port or (443 if scheme == 'https' else 8080 if scheme == 'http' else 1080)
        return validate_node_fields(
            urllib.parse.unquote(parsed.fragment) or fallback_name,
            protocol,
            parsed.hostname,
            port,
            urllib.parse.unquote(parsed.username or ''),
            urllib.parse.unquote(parsed.password or ''),
            allow_legacy=allow_legacy,
        )

    if protocol == 'vmess':
        return _parse_vmess_link(text, fallback_name)

    if protocol == 'shadowsocks':
        return _parse_ss_link(text, fallback_name)

    _, userinfo, hostport, path, qs, fragment = _parse_uri_parts(text)
    if path not in ('', '/'):
        raise ValueError('节点链接路径无效')
    host, port = _split_hostport(hostport)
    if port is None:
        port = 443
    name = fragment or fallback_name

    if protocol == 'vless':
        raw_uuid = urllib.parse.unquote(userinfo).split(':', 1)[0]
        cfg: Dict[str, Any] = {
            'uuid': raw_uuid,
            'security': _query_first(qs, 'security', default='none'),
            'encryption': _query_first(qs, 'encryption', default='none'),
            'flow': _query_first(qs, 'flow'),
            'transport': _query_first(qs, 'type', default='tcp'),
            'sni': _query_first(qs, 'sni', 'servername'),
            'fp': _query_first(qs, 'fp', 'fingerprint'),
            'alpn': _query_first(qs, 'alpn'),
            'insecure': _query_first(qs, 'allowInsecure', 'insecure', 'allow_insecure', default='0'),
            'pbk': _query_first(qs, 'pbk'),
            'sid': _query_first(qs, 'sid'),
            'spx': _query_first(qs, 'spx'),
            'path': _query_first(qs, 'path'),
            'host': _query_first(qs, 'host'),
            'service_name': _query_first(qs, 'serviceName', 'service_name'),
            'mode': _query_first(qs, 'mode'),
            'header_type': _query_first(qs, 'headerType', 'header_type'),
            'packet_encoding': _query_first(qs, 'packetEncoding', 'packet_encoding'),
        }
        return validate_node_fields(name, 'vless', host, port, '', '', cfg)

    if protocol == 'hysteria2':
        auth_pwd = urllib.parse.unquote(userinfo)
        cfg = {
            'sni': _query_first(qs, 'sni', 'servername'),
            'alpn': _query_first(qs, 'alpn'),
            'insecure': _query_first(qs, 'insecure', 'allowInsecure', 'allow_insecure', default='0'),
            'obfs': _query_first(qs, 'obfs'),
            'obfs_password': _query_first(qs, 'obfs-password', 'obfs_password'),
            'pin_sha256': _query_first(qs, 'pinSHA256', 'pin_sha256'),
            'up_mbps': _query_first(qs, 'up', 'upmbps', 'up_mbps', default='0'),
            'down_mbps': _query_first(qs, 'down', 'downmbps', 'down_mbps', default='0'),
            'mport': _query_first(qs, 'mport'),
        }
        return validate_node_fields(name, 'hysteria2', host, port, '', auth_pwd, cfg)

    if protocol == 'tuic':
        if ':' in userinfo:
            raw_u, raw_p = userinfo.split(':', 1)
            raw_uuid = urllib.parse.unquote(raw_u)
            pwd = urllib.parse.unquote(raw_p)
        else:
            raw_uuid = urllib.parse.unquote(userinfo)
            pwd = ''
        cfg = {
            'uuid': raw_uuid,
            'congestion_control': _query_first(qs, 'congestion_control', default='bbr'),
            'udp_relay_mode': _query_first(qs, 'udp_relay_mode', default='native'),
            'sni': _query_first(qs, 'sni', 'servername'),
            'alpn': _query_first(qs, 'alpn'),
            'insecure': _query_first(qs, 'allow_insecure', 'insecure', 'allowInsecure', default='0'),
            'disable_sni': _query_first(qs, 'disable_sni', default='0'),
            'zero_rtt_handshake': _query_first(qs, 'zero_rtt_handshake', default='0'),
        }
        return validate_node_fields(name, 'tuic', host, port, '', pwd, cfg)

    if protocol == 'trojan':
        pwd = urllib.parse.unquote(userinfo)
        cfg = {
            'sni': _query_first(qs, 'sni', 'servername'),
            'fp': _query_first(qs, 'fp', 'fingerprint'),
            'alpn': _query_first(qs, 'alpn'),
            'insecure': _query_first(qs, 'allowInsecure', 'insecure', 'allow_insecure', default='0'),
            'transport': _query_first(qs, 'type', default='tcp'),
            'path': _query_first(qs, 'path'),
            'host': _query_first(qs, 'host'),
            'service_name': _query_first(qs, 'serviceName', 'service_name'),
            'mode': _query_first(qs, 'mode'),
            'header_type': _query_first(qs, 'headerType', 'header_type'),
        }
        return validate_node_fields(name, 'trojan', host, port, '', pwd, cfg)

    if protocol == 'anytls':
        pwd = urllib.parse.unquote(userinfo)
        cfg = {
            'sni': _query_first(qs, 'sni', 'servername'),
            'fp': _query_first(qs, 'fp', 'fingerprint'),
            'alpn': _query_first(qs, 'alpn'),
            'insecure': _query_first(qs, 'insecure', 'allowInsecure', 'allow_insecure', default='0'),
            'idle_session_check_interval': _query_first(qs, 'idle_session_check_interval'),
            'idle_session_timeout': _query_first(qs, 'idle_session_timeout'),
            'min_idle_session': _query_first(qs, 'min_idle_session'),
        }
        return validate_node_fields(name, 'anytls', host, port, '', pwd, cfg)

    raise ValueError(SUPPORTED_ERROR_MSG)


def _fmt_host(host: str) -> str:
    h = host.strip().strip('[]')
    return f'[{h}]' if ':' in h else h


def _encode_query(pairs: Sequence[Tuple[str, str]]) -> str:
    filtered = [(k, v) for k, v in pairs if v != '']
    if not filtered:
        return ''
    return '?' + urllib.parse.urlencode(filtered, quote_via=urllib.parse.quote)


def build_link(node: Dict[str, Any], *, remote_dns: bool = False, include_name: bool = True) -> str:
    """Build a canonical importable link from a proxy node dictionary."""
    if not isinstance(node, dict):
        raise ValueError('代理节点不存在')
    proto = normalize_protocol(node.get('protocol', 'http'))
    host = _fmt_host(str(node.get('host', '')))
    port = int(node.get('port', 0))
    name = str(node.get('name', ''))
    cfg = node.get('config') if isinstance(node.get('config'), dict) else {}
    frag = ('#' + urllib.parse.quote(name, safe='')) if include_name else ''

    if proto in BASIC_PROTOCOLS or proto in LEGACY_PROTOCOLS:
        scheme = 'socks5h' if (proto == 'socks5' and remote_dns) else proto
        auth = ''
        if node.get('username') or node.get('password'):
            user = urllib.parse.quote(str(node.get('username', '')), safe='')
            pwd = str(node.get('password', ''))
            auth = user + (':' + urllib.parse.quote(pwd, safe='') if pwd != '' or node.get('username') else '') + '@'
            if node.get('username') and pwd == '':
                auth = user + ':@'
        return f'{scheme}://{auth}{host}:{port}{frag}'

    if proto == 'vless':
        uid = urllib.parse.quote(str(cfg.get('uuid', '')), safe='')
        pairs: List[Tuple[str, str]] = []
        pairs.append(('encryption', str(cfg.get('encryption') or 'none')))
        if cfg.get('flow'):
            pairs.append(('flow', str(cfg['flow'])))
        sec = str(cfg.get('security') or 'none')
        pairs.append(('security', sec))
        if cfg.get('sni'):
            pairs.append(('sni', str(cfg['sni'])))
        if cfg.get('fp'):
            pairs.append(('fp', str(cfg['fp'])))
        if cfg.get('alpn'):
            pairs.append(('alpn', ','.join(cfg['alpn'])))
        if cfg.get('insecure'):
            pairs.append(('allowInsecure', '1'))
        if sec == 'reality':
            if cfg.get('pbk'):
                pairs.append(('pbk', str(cfg['pbk'])))
            if cfg.get('sid'):
                pairs.append(('sid', str(cfg['sid'])))
            if cfg.get('spx'):
                pairs.append(('spx', str(cfg['spx'])))
        transport = str(cfg.get('transport') or 'tcp')
        pairs.append(('type', transport))
        if cfg.get('host'):
            pairs.append(('host', str(cfg['host'])))
        if cfg.get('path'):
            pairs.append(('path', str(cfg['path'])))
        if cfg.get('service_name'):
            pairs.append(('serviceName', str(cfg['service_name'])))
        if cfg.get('mode'):
            pairs.append(('mode', str(cfg['mode'])))
        if cfg.get('header_type'):
            pairs.append(('headerType', str(cfg['header_type'])))
        if cfg.get('packet_encoding'):
            pairs.append(('packetEncoding', str(cfg['packet_encoding'])))
        return f'vless://{uid}@{host}:{port}{_encode_query(pairs)}{frag}'

    if proto == 'hysteria2':
        auth = urllib.parse.quote(str(node.get('password', '')), safe=':')
        pairs = []
        if cfg.get('sni'):
            pairs.append(('sni', str(cfg['sni'])))
        if cfg.get('insecure'):
            pairs.append(('insecure', '1'))
        if cfg.get('alpn'):
            pairs.append(('alpn', ','.join(cfg['alpn'])))
        if cfg.get('obfs'):
            pairs.append(('obfs', str(cfg['obfs'])))
        if cfg.get('obfs_password'):
            pairs.append(('obfs-password', str(cfg['obfs_password'])))
        if cfg.get('pin_sha256'):
            pairs.append(('pinSHA256', str(cfg['pin_sha256'])))
        if cfg.get('up_mbps'):
            pairs.append(('up', str(cfg['up_mbps'])))
        if cfg.get('down_mbps'):
            pairs.append(('down', str(cfg['down_mbps'])))
        if cfg.get('mport'):
            pairs.append(('mport', str(cfg['mport'])))
        return f'hysteria2://{auth}@{host}:{port}/{_encode_query(pairs)}{frag}'

    if proto == 'tuic':
        uid = urllib.parse.quote(str(cfg.get('uuid', '')), safe='')
        pwd = urllib.parse.quote(str(node.get('password', '')), safe='')
        auth = f'{uid}:{pwd}' if pwd != '' else uid
        pairs = [
            ('congestion_control', str(cfg.get('congestion_control') or 'bbr')),
            ('udp_relay_mode', str(cfg.get('udp_relay_mode') or 'native')),
        ]
        if cfg.get('sni'):
            pairs.append(('sni', str(cfg['sni'])))
        if cfg.get('alpn'):
            pairs.append(('alpn', ','.join(cfg['alpn'])))
        if cfg.get('insecure'):
            pairs.append(('allow_insecure', '1'))
        if cfg.get('disable_sni'):
            pairs.append(('disable_sni', '1'))
        if cfg.get('zero_rtt_handshake'):
            pairs.append(('zero_rtt_handshake', '1'))
        return f'tuic://{auth}@{host}:{port}{_encode_query(pairs)}{frag}'

    if proto == 'trojan':
        pwd = urllib.parse.quote(str(node.get('password', '')), safe='')
        pairs = []
        if cfg.get('sni'):
            pairs.append(('sni', str(cfg['sni'])))
        if cfg.get('fp'):
            pairs.append(('fp', str(cfg['fp'])))
        if cfg.get('alpn'):
            pairs.append(('alpn', ','.join(cfg['alpn'])))
        if cfg.get('insecure'):
            pairs.append(('allowInsecure', '1'))
        transport = str(cfg.get('transport') or 'tcp')
        if transport != 'tcp':
            pairs.append(('type', transport))
        if cfg.get('host'):
            pairs.append(('host', str(cfg['host'])))
        if cfg.get('path'):
            pairs.append(('path', str(cfg['path'])))
        if cfg.get('service_name'):
            pairs.append(('serviceName', str(cfg['service_name'])))
        if cfg.get('mode'):
            pairs.append(('mode', str(cfg['mode'])))
        return f'trojan://{pwd}@{host}:{port}{_encode_query(pairs)}{frag}'

    if proto == 'vmess':
        transport = str(cfg.get('transport') or 'tcp')
        payload: Dict[str, Any] = {
            'v': '2',
            'ps': name if include_name else '',
            'add': str(node.get('host', '')).strip().strip('[]'),
            'port': str(port),
            'id': str(cfg.get('uuid', '')),
            'aid': str(int(cfg.get('alter_id', 0) or 0)),
            'scy': str(cfg.get('cipher') or 'auto'),
            'net': transport,
            'type': str(cfg.get('header_type') or 'none'),
            'host': str(cfg.get('host') or ''),
            'path': str(cfg.get('service_name') if transport == 'grpc' and cfg.get('service_name') else cfg.get('path') or ''),
            'tls': 'tls' if cfg.get('security') == 'tls' else '',
            'sni': str(cfg.get('sni') or ''),
            'alpn': ','.join(cfg.get('alpn') or []),
            'fp': str(cfg.get('fp') or ''),
        }
        if cfg.get('insecure'):
            payload['allowInsecure'] = True
        encoded = base64.b64encode(
            json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        ).decode('ascii')
        return 'vmess://' + encoded

    if proto == 'anytls':
        pwd = urllib.parse.quote(str(node.get('password', '')), safe='')
        pairs = []
        if cfg.get('sni'):
            pairs.append(('sni', str(cfg['sni'])))
        if cfg.get('fp'):
            pairs.append(('fp', str(cfg['fp'])))
        if cfg.get('alpn'):
            pairs.append(('alpn', ','.join(cfg['alpn'])))
        if cfg.get('insecure'):
            pairs.append(('insecure', '1'))
        if cfg.get('idle_session_check_interval'):
            pairs.append(('idle_session_check_interval', str(cfg['idle_session_check_interval'])))
        if cfg.get('idle_session_timeout'):
            pairs.append(('idle_session_timeout', str(cfg['idle_session_timeout'])))
        if cfg.get('min_idle_session') is not None:
            pairs.append(('min_idle_session', str(cfg['min_idle_session'])))
        return f'anytls://{pwd}@{host}:{port}{_encode_query(pairs)}{frag}'

    if proto == 'shadowsocks':
        method = str(cfg.get('method', ''))
        pwd = str(node.get('password', ''))
        userinfo_b64 = base64.urlsafe_b64encode(f'{method}:{pwd}'.encode('utf-8')).decode('ascii').rstrip('=')
        pairs = []
        if cfg.get('plugin'):
            plugin_val = str(cfg['plugin'])
            if cfg.get('plugin_opts'):
                plugin_val += ';' + str(cfg['plugin_opts'])
            pairs.append(('plugin', plugin_val))
        if cfg.get('uot'):
            pairs.append(('uot', '1'))
        query = _encode_query(pairs)
        slash = '/' if query else ''
        return f'ss://{userinfo_b64}@{host}:{port}{slash}{query}{frag}'

    raise ValueError(SUPPORTED_ERROR_MSG)


def sync_name(link: str, previous_name: str, next_name: str) -> str:
    """Update untouched remark in either #fragment URIs or vmess://<base64-json> links."""
    value = str(link or '')
    if not value.strip() or '\n' in value or '\r' in value:
        return value
    prev_clean = str(previous_name or '').strip()
    next_clean = str(next_name or '').strip()
    low = value.strip().lower()
    if low.startswith('vmess://'):
        body = value.strip()[len('vmess://'):]
        if '#' not in body and '@' not in body.split('?', 1)[0]:
            try:
                payload = json.loads(_decode_b64_text(body))
                if isinstance(payload, dict):
                    saved_ps = str(payload.get('ps') or '').strip()
                    if saved_ps and saved_ps != prev_clean:
                        return value
                    payload['ps'] = next_clean
                    encoded = base64.b64encode(
                        json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                    ).decode('ascii')
                    return 'vmess://' + encoded
            except Exception:
                return value
    hash_idx = value.find('#')
    if hash_idx >= 0:
        try:
            saved = urllib.parse.unquote(value[hash_idx + 1:])
        except Exception:
            return value
        if saved != prev_clean:
            return value
        connection = value[:hash_idx]
    else:
        connection = value
    return connection + '#' + urllib.parse.quote(next_clean, safe='')


def _contains_secret_in_dict(mapping: Any) -> bool:
    if not isinstance(mapping, dict):
        return False
    for k, v in mapping.items():
        if str(k).lower() in SECRET_CONFIG_KEYS and v not in (None, '', False):
            return True
        if isinstance(v, dict) and _contains_secret_in_dict(v):
            return True
    return False


def has_secret(node: Dict[str, Any]) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get('password'):
        return True
    return _contains_secret_in_dict(node.get('config'))


def redact_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Recursively strip all secret values from a protocol config dict while preserving safe metadata."""
    if not isinstance(config, dict):
        return {}
    clean: Dict[str, Any] = {}
    for k, v in config.items():
        key_low = str(k).lower()
        if key_low in SECRET_CONFIG_KEYS:
            if key_low == 'uuid' and v:
                clean['has_uuid'] = True
            elif key_low == 'obfs_password' and v:
                clean['has_obfs_password'] = True
            continue
        if isinstance(v, dict):
            nested = redact_config(v)
            if nested:
                clean[k] = nested
        else:
            clean[k] = copy.deepcopy(v)
    return clean


def node_summary_tags(node: Dict[str, Any]) -> List[str]:
    """Build concise safe display badges describing protocol security/transport metadata."""
    if not isinstance(node, dict):
        return []
    proto = normalize_protocol(node.get('protocol', 'http'))
    cfg = node.get('config') if isinstance(node.get('config'), dict) else {}
    tags: List[str] = []
    if proto == 'vless':
        sec = cfg.get('security', 'none')
        if sec == 'reality':
            tags.append('Reality')
        elif sec == 'tls':
            tags.append('TLS')
        if cfg.get('flow'):
            tags.append(str(cfg['flow']))
        tr = cfg.get('transport', 'tcp')
        if tr and tr != 'tcp':
            tags.append(tr.upper())
    elif proto == 'hysteria2':
        if cfg.get('obfs'):
            tags.append(str(cfg['obfs']))
        if cfg.get('mport'):
            tags.append('跳端口')
    elif proto == 'tuic':
        if cfg.get('congestion_control'):
            tags.append(str(cfg['congestion_control']).upper())
    elif proto == 'trojan':
        tags.append('TLS')
        tr = cfg.get('transport', 'tcp')
        if tr and tr != 'tcp':
            tags.append(tr.upper())
    elif proto == 'vmess':
        if cfg.get('security') == 'tls':
            tags.append('TLS')
        tr = cfg.get('transport', 'tcp')
        if tr and tr != 'tcp':
            tags.append(tr.upper())
        if cfg.get('cipher') and cfg.get('cipher') != 'auto':
            tags.append(str(cfg['cipher']))
    elif proto == 'anytls':
        tags.append('TLS')
        if cfg.get('fp'):
            tags.append(str(cfg['fp']))
    elif proto == 'shadowsocks':
        if cfg.get('method'):
            tags.append(str(cfg['method']))
        if cfg.get('uot'):
            tags.append('UoT')
    return tags


def public_node(item: Dict[str, Any], *, reveal_password: bool = False) -> Dict[str, Any]:
    """Return a public/redacted representation of a proxy node (no secrets unless reveal_password=True)."""
    if not item:
        raise ValueError('代理节点不存在')
    result: Dict[str, Any] = {k: copy.deepcopy(v) for k, v in item.items() if k not in ('password', 'config')}
    proto = normalize_protocol(item.get('protocol', 'http'))
    result['protocol'] = proto
    result['has_password'] = bool(item.get('password'))
    result['has_secret'] = has_secret(item)
    result['requires_singbox'] = node_requires_singbox(item)
    if reveal_password:
        result['password'] = item.get('password', '')
    if isinstance(item.get('config'), dict) and item['config']:
        result['config'] = copy.deepcopy(item['config']) if reveal_password else redact_config(item['config'])
    tags = node_summary_tags(item)
    if tags:
        result['summary_tags'] = tags
    return result


def _build_singbox_tls(
    *,
    enabled: bool,
    host: str,
    sni: str = '',
    alpn: Optional[List[str]] = None,
    fp: str = '',
    insecure: bool = False,
    disable_sni: bool = False,
    reality_pbk: str = '',
    reality_sid: str = '',
) -> Optional[Dict[str, Any]]:
    if not enabled:
        return None
    tls: Dict[str, Any] = {'enabled': True}
    if disable_sni:
        tls['disable_sni'] = True
    else:
        server_name = sni or ('' if _is_ip_literal(host) else host)
        if server_name:
            tls['server_name'] = server_name
    if insecure and not reality_pbk:
        tls['insecure'] = True
    if alpn:
        tls['alpn'] = list(alpn)
    effective_fp = fp or ('chrome' if reality_pbk else '')
    if effective_fp:
        tls['utls'] = {'enabled': True, 'fingerprint': effective_fp}
    if reality_pbk:
        reality: Dict[str, Any] = {'enabled': True, 'public_key': reality_pbk}
        if reality_sid:
            reality['short_id'] = reality_sid
        tls['reality'] = reality
    return tls


def _build_singbox_transport(cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    tr = str(cfg.get('transport') or 'tcp').lower()
    if tr == 'tcp':
        return None
    if tr == 'ws':
        path = str(cfg.get('path') or '/')
        obj: Dict[str, Any] = {'type': 'ws', 'path': path}
        # Support ?ed=2048 early data notation cleanly
        if '?ed=' in path:
            base_path, ed_part = path.split('?ed=', 1)
            if ed_part.isdigit():
                obj['path'] = base_path or '/'
                obj['max_early_data'] = int(ed_part)
                obj['early_data_header_name'] = 'Sec-WebSocket-Protocol'
        if cfg.get('host'):
            obj['headers'] = {'Host': str(cfg['host'])}
        return obj
    if tr == 'grpc':
        obj = {'type': 'grpc'}
        if cfg.get('service_name'):
            obj['service_name'] = str(cfg['service_name'])
        return obj
    if tr == 'httpupgrade':
        obj = {'type': 'httpupgrade', 'path': str(cfg.get('path') or '/')}
        if cfg.get('host'):
            obj['host'] = str(cfg['host'])
        return obj
    if tr in ('http', 'xhttp'):
        obj = {'type': 'http', 'path': str(cfg.get('path') or '/')}
        if cfg.get('host'):
            obj['host'] = [str(cfg['host'])]
        return obj
    return None


def node_to_singbox_outbound(node: Dict[str, Any], tag: str, detour: Optional[str] = None) -> Dict[str, Any]:
    """Convert one validated proxy node into a sing-box 1.11+/1.12+ outbound JSON object."""
    proto = normalize_protocol(node.get('protocol', 'http'))
    host = str(node['host']).strip().strip('[]')
    port = int(node['port'])
    cfg = node.get('config') if isinstance(node.get('config'), dict) else {}
    outbound: Dict[str, Any]

    if proto in ('http', 'https'):
        outbound = {'type': 'http', 'tag': tag, 'server': host, 'server_port': port}
        if node.get('username'):
            outbound['username'] = str(node['username'])
        if node.get('password'):
            outbound['password'] = str(node['password'])
        if proto == 'https':
            outbound['tls'] = _build_singbox_tls(enabled=True, host=host)
    elif proto in ('socks5', 'socks4', 'socks4a'):
        version = '5' if proto == 'socks5' else ('4a' if proto == 'socks4a' else '4')
        outbound = {'type': 'socks', 'tag': tag, 'server': host, 'server_port': port, 'version': version}
        if node.get('username'):
            outbound['username'] = str(node['username'])
        if proto == 'socks5' and node.get('password'):
            outbound['password'] = str(node['password'])
    elif proto == 'vless':
        outbound = {
            'type': 'vless',
            'tag': tag,
            'server': host,
            'server_port': port,
            'uuid': str(cfg['uuid']),
        }
        if cfg.get('flow'):
            outbound['flow'] = str(cfg['flow'])
        if cfg.get('packet_encoding'):
            outbound['packet_encoding'] = str(cfg['packet_encoding'])
        sec = str(cfg.get('security') or 'none')
        tls = _build_singbox_tls(
            enabled=sec in ('tls', 'reality'),
            host=host,
            sni=str(cfg.get('sni') or ''),
            alpn=cfg.get('alpn'),
            fp=str(cfg.get('fp') or ''),
            insecure=bool(cfg.get('insecure')),
            reality_pbk=str(cfg.get('pbk') or '') if sec == 'reality' else '',
            reality_sid=str(cfg.get('sid') or '') if sec == 'reality' else '',
        )
        if tls:
            outbound['tls'] = tls
        transport = _build_singbox_transport(cfg)
        if transport:
            outbound['transport'] = transport
    elif proto == 'hysteria2':
        outbound = {
            'type': 'hysteria2',
            'tag': tag,
            'server': host,
            'server_port': port,
            'password': str(node.get('password', '')),
        }
        if cfg.get('up_mbps'):
            outbound['up_mbps'] = int(cfg['up_mbps'])
        if cfg.get('down_mbps'):
            outbound['down_mbps'] = int(cfg['down_mbps'])
        if cfg.get('obfs'):
            outbound['obfs'] = {
                'type': str(cfg['obfs']),
                'password': str(cfg.get('obfs_password', '')),
            }
        if cfg.get('mport'):
            outbound['server_ports'] = [seg.replace('-', ':') for seg in str(cfg['mport']).split(',') if seg]
        outbound['tls'] = _build_singbox_tls(
            enabled=True,
            host=host,
            sni=str(cfg.get('sni') or ''),
            alpn=cfg.get('alpn'),
            insecure=bool(cfg.get('insecure')),
        )
    elif proto == 'tuic':
        outbound = {
            'type': 'tuic',
            'tag': tag,
            'server': host,
            'server_port': port,
            'uuid': str(cfg['uuid']),
            'password': str(node.get('password', '')),
            'congestion_control': str(cfg.get('congestion_control') or 'bbr'),
            'udp_relay_mode': str(cfg.get('udp_relay_mode') or 'native'),
        }
        if cfg.get('zero_rtt_handshake'):
            outbound['zero_rtt_handshake'] = True
        outbound['tls'] = _build_singbox_tls(
            enabled=True,
            host=host,
            sni=str(cfg.get('sni') or ''),
            alpn=cfg.get('alpn'),
            insecure=bool(cfg.get('insecure')),
            disable_sni=bool(cfg.get('disable_sni')),
        )
    elif proto == 'trojan':
        outbound = {
            'type': 'trojan',
            'tag': tag,
            'server': host,
            'server_port': port,
            'password': str(node.get('password', '')),
            'tls': _build_singbox_tls(
                enabled=True,
                host=host,
                sni=str(cfg.get('sni') or ''),
                alpn=cfg.get('alpn'),
                fp=str(cfg.get('fp') or ''),
                insecure=bool(cfg.get('insecure')),
            ),
        }
        transport = _build_singbox_transport(cfg)
        if transport:
            outbound['transport'] = transport
    elif proto == 'vmess':
        outbound = {
            'type': 'vmess',
            'tag': tag,
            'server': host,
            'server_port': port,
            'uuid': str(cfg['uuid']),
            'security': str(cfg.get('cipher') or 'auto'),
            'alter_id': int(cfg.get('alter_id', 0) or 0),
        }
        if cfg.get('packet_encoding'):
            outbound['packet_encoding'] = str(cfg['packet_encoding'])
        tls = _build_singbox_tls(
            enabled=cfg.get('security') == 'tls',
            host=host,
            sni=str(cfg.get('sni') or ''),
            alpn=cfg.get('alpn'),
            fp=str(cfg.get('fp') or ''),
            insecure=bool(cfg.get('insecure')),
        )
        if tls:
            outbound['tls'] = tls
        transport = _build_singbox_transport(cfg)
        if transport:
            outbound['transport'] = transport
    elif proto == 'anytls':
        outbound = {
            'type': 'anytls',
            'tag': tag,
            'server': host,
            'server_port': port,
            'password': str(node.get('password', '')),
            'tls': _build_singbox_tls(
                enabled=True,
                host=host,
                sni=str(cfg.get('sni') or ''),
                alpn=cfg.get('alpn'),
                fp=str(cfg.get('fp') or ''),
                insecure=bool(cfg.get('insecure')),
            ),
        }
        if cfg.get('idle_session_check_interval'):
            outbound['idle_session_check_interval'] = str(cfg['idle_session_check_interval'])
        if cfg.get('idle_session_timeout'):
            outbound['idle_session_timeout'] = str(cfg['idle_session_timeout'])
        if cfg.get('min_idle_session') is not None:
            outbound['min_idle_session'] = int(cfg['min_idle_session'])
    elif proto == 'shadowsocks':
        outbound = {
            'type': 'shadowsocks',
            'tag': tag,
            'server': host,
            'server_port': port,
            'method': str(cfg['method']),
            'password': str(node.get('password', '')),
        }
        if cfg.get('plugin'):
            outbound['plugin'] = str(cfg['plugin'])
        if cfg.get('plugin_opts'):
            outbound['plugin_opts'] = str(cfg['plugin_opts'])
        if cfg.get('uot'):
            outbound['udp_over_tcp'] = True
    else:
        raise ValueError(SUPPORTED_ERROR_MSG)

    if detour:
        outbound['detour'] = detour
    return outbound


def build_singbox_outbounds(chain: Sequence[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], str]:
    """Generate ordered sing-box outbounds for [jump_0, ..., landing] with detour chaining."""
    if not chain:
        raise ValueError('代理链不能为空')
    outbounds: List[Dict[str, Any]] = []
    prev_tag: Optional[str] = None
    for index, node in enumerate(chain):
        tag = f'hop-{index}'
        outbounds.append(node_to_singbox_outbound(node, tag=tag, detour=prev_tag))
        prev_tag = tag
    assert prev_tag is not None
    return outbounds, prev_tag


def build_singbox_config(
    chain: Sequence[Dict[str, Any]],
    listen_port: int,
    *,
    singbox_version: Optional[Tuple[int, ...]] = None,
) -> Dict[str, Any]:
    """Build a minimal remote-DNS-safe sing-box config exposing a loopback mixed proxy."""
    outbounds, landing_tag = build_singbox_outbounds(chain)
    config: Dict[str, Any] = {
        'log': {'level': 'error', 'timestamp': False},
        'inbounds': [
            {
                'type': 'mixed',
                'tag': 'mixed-in',
                'listen': '127.0.0.1',
                'listen_port': int(listen_port),
            }
        ],
        'outbounds': outbounds + [{'type': 'direct', 'tag': 'direct'}],
        'route': {'final': landing_tag},
    }
    # sing-box 1.12+ requires route.default_domain_resolver when any outbound server is a domain name.
    # This resolver is used only to resolve proxy server hostnames; client destination FQDNs on the
    # mixed inbound pass straight through to the remote proxy outbound with zero local DNS leaks.
    if singbox_version is None or singbox_version >= (1, 12):
        config['dns'] = {
            'servers': [{'tag': 'local-dns', 'type': 'local'}],
            'final': 'local-dns',
        }
        config['route']['default_domain_resolver'] = 'local-dns'
    return config


def chain_signature(chain: Sequence[Dict[str, Any]]) -> str:
    """Deterministic SHA-256 signature of the full resolved proxy chain (including secrets)."""
    canonical = []
    for node in chain:
        canonical.append({
            'id': node.get('id') or '',
            'protocol': normalize_protocol(node.get('protocol', 'http')),
            'host': str(node.get('host', '')).strip().strip('[]'),
            'port': int(node.get('port', 0)),
            'username': str(node.get('username') or ''),
            'password': str(node.get('password') or ''),
            'config': node.get('config') or {},
        })
    encoded = json.dumps(canonical, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()
