import json
import re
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


def inject_privacy(html, profile_id):
    # CSP protects even pages and workers that do not load our JavaScript.
    html = re.sub(rb'<link\b[^>]*\brel=["\x27](?:dns-prefetch|preconnect)["\x27][^>]*>', b'', html, flags=re.I)
    setting = json.dumps(str(profile_id or ''), ensure_ascii=True).replace('<', '\\u003c')
    boot = ('<script>window.__SUITE_PROFILE_ID__=' + setting + ';</script>'
            '<script src="/__suite/privacy.js"></script>').encode()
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
