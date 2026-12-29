from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import unquote, urlsplit

from aiohttp import web

CLIENT_IP_HEADERS = {'forwarded', 'x-forwarded-for', 'x-real-ip', 'cf-connecting-ip',
                     'true-client-ip', 'client-ip', 'x-client-ip', 'fastly-client-ip',
                     'x-original-forwarded-for', 'x-envoy-external-address'}

CLIENT_FINGERPRINT_HEADERS = {
    'sec-ch-ua', 'sec-ch-ua-mobile', 'sec-ch-ua-platform', 'sec-ch-ua-platform-version',
    'sec-ch-ua-full-version', 'sec-ch-ua-full-version-list', 'sec-ch-ua-arch',
    'sec-ch-ua-bitness', 'sec-ch-ua-model', 'sec-ch-ua-wow64',
    'sec-ch-prefers-color-scheme', 'dnt',
}

NORMALIZED_USER_AGENT = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36'
)
NORMALIZED_ACCEPT_LANGUAGE = 'en-US,en;q=0.9'

_TELEMETRY_RE = re.compile(
    r'/exa\.language_server_pb\.LanguageServerService/(?:RecordAnalyticsEvent|RecordObservabilityData)',
    re.I,
)

EXTERNAL_LINK_POLICIES = ('smart', 'confirm_all', 'strict')
DEFAULT_EXTERNAL_LINK_POLICY = 'smart'

# Hardcoded, unbypassable Google & identity-linked domains that must NEVER auto-open
# or be added to the user allowlist (protects against external client real-IP leaks).
PROTECTED_GOOGLE_DOMAINS = (
    'google.com',
    'googleapis.com',
    'gstatic.com',
    'googleusercontent.com',
    'antigravity.google',
    'deepmind.google',
    'youtube.com',
    'youtu.be',
    'gmail.com',
    'googlemail.com',
    'g.co',
    'goo.gl',
    'withgoogle.com',
    'googlesource.com',
    'firebaseapp.com',
    'web.app',
    'googleblog.com',
    'android.com',
    'chromium.org',
    'chrome.com',
    'google.dev',
    'gvt1.com',
    'gvt2.com',
    'ggpht.com',
    'doubleclick.net',
    'googleadservices.com',
    'googlesyndication.com',
    'googletagmanager.com',
    'google-analytics.com',
    'recaptcha.net',
)

# Regional Google domains (google.co.*, google.com.*, google.<ccTLD>) and any *.google gTLD.
_GOOGLE_CCTLD_RE = re.compile(
    r'^(?:[a-z0-9-]+\.)*google(?:\.(?:co|com)\.[a-z]{2,3}|\.[a-z]{2,3})?$',
    re.I,
)

DEFAULT_TRUSTED_LINK_DOMAINS = (
    'github.com',
    '*.github.com',
    'gist.github.com',
    'gitlab.com',
    '*.gitlab.com',
    'bitbucket.org',
    'npmjs.com',
    'www.npmjs.com',
    'pypi.org',
    'open-vsx.org',
    'marketplace.visualstudio.com',
    'stackoverflow.com',
    'developer.mozilla.org',
    'hub.docker.com',
    'cloudflare.com',
    'dash.cloudflare.com',
    'vercel.com',
    '*.vercel.com',
    'huggingface.co',
)

_DOMAIN_LABEL_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')
_TLD_RE = re.compile(r'^[a-z]{2,63}$')
_COMMON_SECOND_LEVEL = frozenset({'co', 'com', 'net', 'org', 'gov', 'edu', 'ac'})
MAX_CUSTOM_ALLOWLIST_SIZE = 200


def is_protected_google_domain(host_or_pattern: Any) -> bool:
    if not isinstance(host_or_pattern, str):
        return False
    cleaned = host_or_pattern.strip().lower().rstrip('.')
    if cleaned.startswith('*.'):
        cleaned = cleaned[2:]
    if not cleaned:
        return False
    for protected in PROTECTED_GOOGLE_DOMAINS:
        if cleaned == protected or cleaned.endswith('.' + protected):
            return True
    return bool(_GOOGLE_CCTLD_RE.fullmatch(cleaned))


def normalize_link_domain(raw: Any) -> str:
    """Validate and normalize a domain or *.domain pattern for external_link_allowlist."""
    if not isinstance(raw, str):
        raise ValueError('域名必须是字符串')
    value = raw.strip().lower().rstrip('.')
    if not value or len(value) > 253:
        raise ValueError('域名格式无效，请填写纯域名（如 example.com 或 *.example.com）')
    if any(ch in value for ch in ' /\\:@?#\t\r\n') or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError('域名格式无效，请填写纯域名（如 example.com 或 *.example.com）')

    wildcard = False
    base = value
    if value.startswith('*.'):
        wildcard = True
        base = value[2:]
    if '*' in base:
        raise ValueError('通配符仅支持前缀形式（如 *.example.com）')

    labels = base.split('.')
    if len(labels) < 2:
        raise ValueError('请填写完整域名（至少包含二级域名与后缀，如 example.com）')
    if not all(_DOMAIN_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError('域名包含非法字符或标签格式无效')
    if not _TLD_RE.fullmatch(labels[-1]):
        raise ValueError('域名顶级后缀格式无效')
    if wildcard and len(labels) == 2 and labels[0] in _COMMON_SECOND_LEVEL and len(labels[1]) == 2:
        raise ValueError('不允许添加过于宽泛的公共后缀通配符')

    normalized = ('*.' + base) if wildcard else base
    if is_protected_google_domain(normalized):
        raise ValueError(f'Google 相关受保护域名（{normalized}）禁止加入自动放行白名单，以防暴露本机真实 IP 触发养号风控')
    return normalized


def validate_external_link_policy(policy: Any) -> str:
    if not isinstance(policy, str):
        raise ValueError('外链放行策略必须是字符串')
    value = policy.strip().lower()
    if value not in EXTERNAL_LINK_POLICIES:
        raise ValueError('外链放行策略仅支持 smart、confirm_all 或 strict')
    return value


def validate_external_link_allowlist(items: Any) -> List[str]:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise ValueError('自定义信任域名列表必须是数组')
    if len(items) > MAX_CUSTOM_ALLOWLIST_SIZE:
        raise ValueError(f'自定义信任域名数量不能超过 {MAX_CUSTOM_ALLOWLIST_SIZE} 个')
    result: List[str] = []
    seen = set()
    for entry in items:
        norm = normalize_link_domain(entry)
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def external_link_client_config(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Build sanitized external-link policy payload for injection into static/privacy.js."""
    cfg = cfg if isinstance(cfg, dict) else {}
    raw_policy = cfg.get('external_link_policy', DEFAULT_EXTERNAL_LINK_POLICY)
    policy = raw_policy if isinstance(raw_policy, str) and raw_policy in EXTERNAL_LINK_POLICIES else DEFAULT_EXTERNAL_LINK_POLICY
    raw_list = cfg.get('external_link_allowlist')
    safe_custom: List[str] = []
    if isinstance(raw_list, (list, tuple)):
        seen = set()
        for entry in raw_list:
            try:
                norm = normalize_link_domain(entry)
            except ValueError:
                continue
            if norm not in seen:
                seen.add(norm)
                safe_custom.append(norm)
    local_mode = bool(cfg.get('local_mode')) and cfg.get('listen_host', '127.0.0.1') in ('127.0.0.1', 'localhost', '::1')
    return {
        'policy': policy,
        'default_allowlist': list(DEFAULT_TRUSTED_LINK_DOMAINS),
        'allowlist': safe_custom,
        'protected_domains': list(PROTECTED_GOOGLE_DOMAINS),
        'local_mode': local_mode,
    }


def is_telemetry_path(url):
    path = unquote(urlsplit(str(url)).path).rstrip('/')
    return bool(_TELEMETRY_RE.fullmatch(path))


def normalize_upstream_headers(headers):
    for key in list(headers):
        low = key.lower()
        if low in CLIENT_IP_HEADERS or low in CLIENT_FINGERPRINT_HEADERS:
            headers.popall(key, None)
    headers['User-Agent'] = NORMALIZED_USER_AGENT
    headers['Accept-Language'] = NORMALIZED_ACCEPT_LANGUAGE


_SAFE_HOST_RE = re.compile(r'^(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(?::\d{1,5})?$')


def _allow_same_origin_embed(request, response=None):
    if request is None or request.method not in ('GET', 'HEAD'):
        return False
    if request.path != '/__suite/portal' or request.query.get('embed') != '1':
        return False
    if response is not None and getattr(response, 'status', None) != 200:
        return False
    return True


def content_policy(request, same_origin_frame=False):
    # Reject cross-origin browser traffic, including fetch, beacon, frames and fonts.
    # OAuth is a deliberate top-level navigation from the manager, not a subresource.
    host = request.host if _SAFE_HOST_RE.fullmatch(request.host or '') else ''
    ws_sources = (' ws://' + host + ' wss://' + host) if host else ''
    frame_ancestors = "'self'" if same_origin_frame else "'none'"
    return ("default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; "
            "connect-src 'self'" + ws_sources + "; "
            "frame-src 'self' blob:; frame-ancestors " + frame_ancestors + "; worker-src 'self' blob:; media-src 'self' data: blob:; "
            "object-src 'none'; base-uri 'self'; form-action 'self'")


def privacy_headers(request, same_origin_frame=False):
    return {'Content-Security-Policy': content_policy(request, same_origin_frame=same_origin_frame), 'Referrer-Policy': 'no-referrer',
            'X-DNS-Prefetch-Control': 'off', 'X-Content-Type-Options': 'nosniff',
            'X-Frame-Options': 'SAMEORIGIN' if same_origin_frame else 'DENY',
            'Permissions-Policy': 'camera=(), microphone=(self), geolocation=(), display-capture=()'}


def inject_privacy(html, profile_id, link_config=None):
    # CSP protects even pages and workers that do not load our JavaScript.
    html = re.sub(rb'<link\b[^>]*\brel=["\x27](?:dns-prefetch|preconnect)["\x27][^>]*>', b'', html, flags=re.I)
    setting = json.dumps(str(profile_id or ''), ensure_ascii=True).replace('<', '\\u003c')
    policy_payload = link_config if isinstance(link_config, dict) else external_link_client_config()
    policy_json = json.dumps(policy_payload, ensure_ascii=True, separators=(',', ':')).replace('<', '\\u003c')
    boot = ('<script>window.__SUITE_PROFILE_ID__=' + setting +
            ';window.__SUITE_LINK_POLICY__=' + policy_json + ';</script>'
            '<script charset="utf-8" src="/__suite/privacy.js"></script>').encode()
    match = re.search(rb'<head\b[^>]*>', html, re.I)
    pos = match.end() if match else 0
    return html[:pos] + boot + html[pos:]


@web.middleware
async def privacy_guard(request, handler):
    response = await handler(request)
    if not isinstance(response, web.WebSocketResponse) and not response.prepared:
        same_origin_frame = _allow_same_origin_embed(request, response)
        for key, value in privacy_headers(request, same_origin_frame=same_origin_frame).items():
            response.headers[key] = value
    return response
