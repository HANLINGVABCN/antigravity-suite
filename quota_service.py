"""Cloud Code quota lookup and minimal-token cycle warmup for Antigravity profiles.

All upstream requests (OAuth token refresh, loadCodeAssist, retrieveUserQuotaSummary,
fetchAvailableModels, and minimal-token generateContent warmup) are routed strictly
through each profile's bound OutboundProxy so account IP isolation is preserved.
"""
import asyncio
import datetime
import hashlib
import json
import mmap
import platform
import re
import struct
import sys
import time
import uuid
from functools import lru_cache
from pathlib import Path

import aiohttp

from account_storage import archive_bytes, parse_token_bytes, read_working_bytes, write_bytes
from config import atomic_json
from oauth_registration import resolve_registration, resolve_unified_registration
from outbound_proxy import OutboundProxy, open_request_proxy

BASELINE_HUB_VERSION = '2.34.0'
BASELINE_HUB_CL = '1026637980'

LOAD_CODE_ASSIST_ENDPOINTS = (
    'https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist',
    'https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:loadCodeAssist',
    'https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist',
)

# Strictly Daily -> Sandbox for quota & warmup (Prod returns inverted Gemini quotas).
QUOTA_SUMMARY_ENDPOINTS = (
    'https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary',
    'https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:retrieveUserQuotaSummary',
)
AVAILABLE_MODELS_ENDPOINTS = (
    'https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels',
    'https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:fetchAvailableModels',
)
WARMUP_BASE_URLS = (
    'https://daily-cloudcode-pa.googleapis.com/v1internal',
)

FALLBACK_WARMUP_MODELS = {
    'gemini': 'gemini-4-carbon-low',
    'claude': 'claude-sonnet-5-5-low',
}

_WARMUP_VERIFY_DELAY = 1.0
_FULL_WINDOW_SECONDS = {
    '5h': 5 * 3600,
    'daily': 24 * 3600,
    'weekly': 7 * 86400,
}

_CHANGELIST_RE = re.compile(rb'changelist\s+(\d{7,12})')
_SEMVER_RE = re.compile(r'^\d+\.\d+\.\d+$')
_CL_RE = re.compile(r'^\d{7,12}$')


def _platform_arch():
    os_type = 'windows' if sys.platform == 'win32' else 'darwin' if sys.platform == 'darwin' else 'linux'
    machine = platform.machine().lower()
    arch = 'arm64' if machine in ('arm64', 'aarch64') else 'amd64'
    return os_type, arch


@lru_cache(maxsize=4)
def _extract_asar_version(asar_path, size, mtime_ns):
    """Read package.json version directly from app.asar header without loading the full archive."""
    if not 32 < size < 2 * 1024 * 1024 * 1024:
        return None
    try:
        with Path(asar_path).open('rb') as stream:
            prefix = stream.read(16)
            if len(prefix) < 16:
                return None
            header_size = struct.unpack('<I', prefix[12:16])[0]
            if not 2 <= header_size <= 16 * 1024 * 1024:
                return None
            header_raw = stream.read(header_size)
            header = json.loads(header_raw.decode('utf-8'))
            pkg_entry = (header.get('files') or {}).get('package.json')
            if not isinstance(pkg_entry, dict) or pkg_entry.get('unpacked'):
                return None
            offset = int(pkg_entry.get('offset', -1))
            length = int(pkg_entry.get('size', -1))
            if offset < 0 or not 0 < length <= 256 * 1024:
                return None
            # Pickle data offset: 8 + unpack('<I', prefix[4:8])
            data_base = 8 + struct.unpack('<I', prefix[4:8])[0]
            stream.seek(data_base + offset)
            pkg = json.loads(stream.read(length).decode('utf-8'))
            ver = str(pkg.get('version') or '').strip()
            return ver if _SEMVER_RE.match(ver) else None
    except (OSError, ValueError, KeyError, struct.error):
        return None


@lru_cache(maxsize=4)
def _extract_binary_cl(binary_path, size, mtime_ns):
    """Extract embedded Google Piper changelist number from language_server binary via mmap."""
    if not 0 < size < 1024 * 1024 * 1024:
        return None
    try:
        with Path(binary_path).open('rb') as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            match = _CHANGELIST_RE.search(data)
            if match:
                return match.group(1).decode('ascii')
    except (OSError, ValueError):
        pass
    return None


def resolve_hub_user_agent(cfg=None):
    """Build an authentic Antigravity Hub User-Agent matched to the installed client (or baseline)."""
    cfg = cfg or {}
    os_type, arch = _platform_arch()

    custom_ver = str(cfg.get('hub_version') or '').strip()
    custom_cl = str(cfg.get('hub_cl') or '').strip()
    if _SEMVER_RE.match(custom_ver) and _CL_RE.match(custom_cl):
        return f'antigravity/hub/{custom_ver} (aidev_client; os_type={os_type}; arch={arch}; cl={custom_cl})'

    binary = cfg.get('antigravity_bin')
    if binary:
        root = Path(binary).parent
        asar = root / 'resources' / 'app.asar'
        local_ver = None
        if asar.is_file():
            try:
                st = asar.stat()
                local_ver = _extract_asar_version(str(asar.resolve()), st.st_size, st.st_mtime_ns)
            except OSError:
                local_ver = None
        local_cl = None
        if local_ver:
            for name in (
                'resources/bin/language_server.exe',
                'resources/bin/language_server',
                'resources/bin/language_server_linux_x64',
                'resources/bin/language_server_linux_arm',
            ):
                ls_path = root / name
                if not ls_path.is_file():
                    continue
                try:
                    st = ls_path.stat()
                    local_cl = _extract_binary_cl(str(ls_path.resolve()), st.st_size, st.st_mtime_ns)
                    if local_cl:
                        break
                except OSError:
                    continue
        if local_ver and local_cl:
            return f'antigravity/hub/{local_ver} (aidev_client; os_type={os_type}; arch={arch}; cl={local_cl})'

    return f'antigravity/hub/{BASELINE_HUB_VERSION} (aidev_client; os_type={os_type}; arch={arch}; cl={BASELINE_HUB_CL})'


def resolve_account_fingerprint(email):
    """Match official consumer (antigravity) vs enterprise/GCP (jetski) identity."""
    clean = str(email or '').strip().lower()
    if clean and '@' in clean and not (clean.endswith('@gmail.com') or clean.endswith('@googlemail.com')):
        return 'jetski', 'JETSKI'
    return 'antigravity', 'ANTIGRAVITY'


def normalize_subscription_tier(raw_tier):
    text = str(raw_tier or '').strip().lower()
    if not text:
        return 'FREE'
    if 'ultra' in text:
        return 'ULTRA'
    if 'pro' in text:
        return 'PRO'
    if 'plus' in text:
        return 'PLUS'
    if 'enterprise' in text or 'business' in text or 'standard' in text:
        return 'PRO'
    if 'free' in text:
        return 'FREE'
    return text.upper()[:24]


def classify_model_group(model_id, display_name=''):
    text = f'{model_id} {display_name}'.lower()
    if any(k in text for k in ('claude', 'anthropic', 'gpt', 'openai', '3p')):
        return 'claude'
    if 'gemini' in text or 'argon' in text:
        return 'gemini'
    return 'other'


def _extract_project_id(value):
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        for key in ('id', 'projectId', 'project_id', 'name'):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return None


def _is_uberproxy_or_html(body_text):
    low = str(body_text or '').strip().lower()
    return (
        'uberproxy' in low
        or '&uuml;berproxy' in low
        or low.startswith('<!doctype html')
        or low.startswith('<html')
    )


def _extract_upstream_error_message(body_text):
    raw = str(body_text or '').strip()
    if not raw or _is_uberproxy_or_html(raw):
        return ''
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            err = obj.get('error')
            if isinstance(err, dict):
                msg = str(err.get('message') or err.get('status') or '').strip()
                if msg:
                    return msg[:160]
            msg = str(obj.get('message') or '').strip()
            if msg:
                return msg[:160]
    except ValueError:
        pass
    return raw[:160]


def _is_internal_model_enum(model_id):
    text = str(model_id or '').strip()
    return text.startswith('MODEL_PLACEHOLDER_') or text.startswith('MODEL_GOOGLE_') or text.startswith('MODEL_')


def _is_validation_challenge(body_text):
    low = str(body_text or '').lower()
    return any(k in low for k in (
        'validation_required', 'validation_url', 'verify your account', 'further action is required',
    ))


def _is_tos_or_banned(body_text):
    low = str(body_text or '').lower()
    return any(k in low for k in (
        'tos_violation', 'terms of service', 'this service has been disabled',
        'disabled in this account', 'account has been suspended', 'account_suspended',
        'account_restricted', 'account_disabled', 'admin_suspended',
        'permanently disabled', 'ineligible',
    ))


def _safe_https_url(value):
    text = str(value or '').strip()
    return text[:300] if text.startswith('https://') else ''


def classify_cloudcode_forbidden(body_text):
    """Classify an HTTP 403 body from Cloud Code endpoints without false-alarming on UberProxy HTML."""
    raw = str(body_text or '').strip()
    if _is_uberproxy_or_html(raw):
        return {
            'kind': 'uberproxy',
            'forbidden': False,
            'tos_violation': False,
            'validation_required': False,
            'reason_code': 'UBERPROXY',
            'appeal_url': '',
            'validation_url': '',
            'message': '预热/检测端点不可达（上游网关返回 403，并非账号封禁）',
        }
    reason_code = ''
    appeal_url = ''
    validation_url = ''
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            err = obj.get('error')
            details = err.get('details') if isinstance(err, dict) else None
            if isinstance(details, list):
                for item in details:
                    if not isinstance(item, dict):
                        continue
                    r = str(item.get('reason') or '').strip()
                    if r and not reason_code:
                        reason_code = r
                    meta = item.get('metadata')
                    if isinstance(meta, dict):
                        if not appeal_url:
                            appeal_url = _safe_https_url(meta.get('appeal_url') or meta.get('appealUrl'))
                        if not validation_url:
                            validation_url = _safe_https_url(meta.get('validation_url') or meta.get('validationUrl'))
    except ValueError:
        pass
    low_reason = reason_code.lower()
    if 'validation_required' in low_reason or _is_validation_challenge(raw):
        return {
            'kind': 'validation_required',
            'forbidden': True,
            'tos_violation': False,
            'validation_required': True,
            'reason_code': reason_code or 'VALIDATION_REQUIRED',
            'appeal_url': appeal_url,
            'validation_url': validation_url,
            'message': '账号触发 Google 安全验证（403）',
        }
    if 'tos_violation' in low_reason or _is_tos_or_banned(raw):
        if 'tos_violation' in low_reason or 'terms of service' in raw.lower() or 'disabled in this account' in raw.lower():
            msg = '账号已被 Google 停用（违反服务条款 TOS_VIOLATION，403）'
        else:
            msg = '账号受限或已被停用（403）'
        return {
            'kind': 'tos_violation',
            'forbidden': True,
            'tos_violation': True,
            'validation_required': False,
            'reason_code': reason_code or 'TOS_VIOLATION',
            'appeal_url': appeal_url,
            'validation_url': validation_url,
            'message': msg,
        }
    detail = _extract_upstream_error_message(raw)
    return {
        'kind': 'forbidden',
        'forbidden': True,
        'tos_violation': False,
        'validation_required': False,
        'reason_code': reason_code or 'PERMISSION_DENIED',
        'appeal_url': appeal_url,
        'validation_url': validation_url,
        'message': f'账号无权访问服务（403：{detail}）' if detail else '账号无权访问服务（403 Forbidden）',
    }


def _build_forbidden_quota(info, tier='FREE', raw_tier='', project_id=''):
    return {
        'status': 'forbidden',
        'tier': tier or 'FREE',
        'raw_tier': str(raw_tier or ''),
        'project_id': project_id or '',
        'fetched_at': time.time(),
        'buckets': [],
        'models': [],
        'warmup_models': {},
        'warmup_candidates': {},
        'forbidden': True,
        'tos_violation': bool(info.get('tos_violation')),
        'validation_required': bool(info.get('validation_required')),
        'ban_reason': str(info.get('reason_code') or ''),
        'appeal_url': str(info.get('appeal_url') or info.get('validation_url') or ''),
        'error': str(info.get('message') or '账号受限或无权访问（403 Forbidden）'),
    }


def _parse_iso_future(iso_str):
    if not iso_str or not isinstance(iso_str, str):
        return False
    try:
        dt = datetime.datetime.fromisoformat(iso_str.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp() > time.time() + 15
    except ValueError:
        return False


def _is_sliding_placeholder_reset(window, reset_time, frac=None, now_ts=None):
    """Return True when reset_time is missing or merely Google's unstarted full-window placeholder."""
    if not reset_time or not isinstance(reset_time, str):
        return True
    if isinstance(frac, (int, float)) and float(frac) < 0.999999:
        return False
    try:
        dt = datetime.datetime.fromisoformat(reset_time.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return True
    now_ts = time.time() if now_ts is None else now_ts
    remaining_sec = dt.timestamp() - now_ts
    if remaining_sec <= 15:
        return True
    full_window = _FULL_WINDOW_SECONDS.get(window)
    # When remainingFraction == 1.0 and resetTime sits within 3 minutes of a full window (5h / 24h / 7d),
    # Google has not locked the billing window yet (it slides forward with wall-clock time).
    if full_window and remaining_sec >= full_window - 180:
        return True
    return False


def _format_bucket_label(group_key, group_display, bucket_id, bucket_display, window):
    win = str(window or '').lower()
    bid = str(bucket_id or '').lower()
    bdisp = str(bucket_display or '').lower()
    gdisp = str(group_display or '').lower()

    if 'argon' in gdisp or 'argon' in bid or 'argon' in bdisp:
        prefix = 'Argon'
    elif group_key == 'gemini':
        prefix = 'Gemini'
    elif group_key == 'claude':
        prefix = 'Claude/GPT'
    else:
        prefix = (group_display or bucket_display or '模型').strip()[:16]

    if 'week' in win or 'week' in bid or 'week' in bdisp:
        return f'{prefix} 周配额', 'weekly'
    if '5h' in win or 'five' in bdisp or '5h' in bid or 'short' in win:
        return f'{prefix} 5H', '5h'
    if 'day' in win or 'daily' in bid or '24h' in win:
        return f'{prefix} 日配额', 'daily'
    return f'{prefix} 配额', (win or 'other')


def _is_retired_or_non_text_model(model_id, info):
    low = str(model_id or '').lower()
    if any(k in low for k in ('image', 'imagen', 'veo', 'audio', 'tts', 'embedding', 'whisper', 'lyria', 'video')):
        return True
    if isinstance(info, dict):
        if info.get('isInternal') is True or info.get('deprecated') is True:
            return True
    return False


def pick_warmup_candidates(models_list, limit=4):
    """Rank live quota-billed text models per group (gemini / claude) for cycle warmup with fallback."""
    by_group = {}
    for item in models_list or []:
        mid = str(item.get('id') or '').strip()
        if not mid or _is_retired_or_non_text_model(mid, item) or _is_internal_model_enum(mid):
            continue
        grp = item.get('group') or classify_model_group(mid, item.get('display_name', ''))
        if grp not in ('gemini', 'claude'):
            continue
        by_group.setdefault(grp, []).append(item)

    chosen = {}
    if 'gemini' in by_group:
        pool = by_group['gemini']
        # Strictly prefer official user-selectable models in agentModelSorts (never background flash-lite/tiered aliases).
        sort_pool = [m for m in pool if m.get('in_agent_sorts')]
        active_pool = sort_pool or pool

        def _gemini_rank(m):
            low = m['id'].lower()
            is_low = '-low' in low or low.endswith('low')
            is_medium = '-medium' in low
            is_lite_or_tiered = ('flash-lite' in low or 'tiered' in low or 'worker' in low or low.startswith('gemini-2.5-'))
            is_orchestrator = 'orchestrator' in low or 'sonar' in low
            is_in_sort = bool(m.get('in_agent_sorts'))
            is_rec = bool(m.get('recommended'))
            return (not is_in_sort, is_lite_or_tiered, is_orchestrator, not is_rec, not is_low, not is_medium, low)

        chosen['gemini'] = [m['id'] for m in sorted(active_pool, key=_gemini_rank)[:limit]]

    if 'claude' in by_group:
        pool = by_group['claude']
        sort_pool = [m for m in pool if m.get('in_agent_sorts')]
        active_pool = sort_pool or pool

        def _claude_rank(m):
            low = m['id'].lower()
            is_haiku = 'haiku' in low
            is_sonnet = 'sonnet' in low
            is_low = '-low' in low or low.endswith('low')
            is_claude = 'claude' in low
            is_in_sort = bool(m.get('in_agent_sorts'))
            is_rec = bool(m.get('recommended'))
            return (not is_in_sort, not is_rec, not is_claude, not (is_haiku or is_sonnet), not is_low, low)

        chosen['claude'] = [m['id'] for m in sorted(active_pool, key=_claude_rank)[:limit]]

    return chosen


def pick_warmup_models(models_list):
    """Select the lightest live text model per quota group (gemini / claude) for minimal-token warmup."""
    candidates = pick_warmup_candidates(models_list, limit=1)
    return {grp: ids[0] for grp, ids in candidates.items() if ids}


def parse_quota_payload(summary_json, models_json, tier='FREE', raw_tier='', project_id=None):
    """Normalize retrieveUserQuotaSummary + fetchAvailableModels into a unified UI-ready structure."""
    agent_sort_ids = set()
    tiered_ids = set()
    if isinstance(models_json, dict):
        for sort in models_json.get('agentModelSorts') or []:
            for grp in (sort or {}).get('groups') or []:
                for mid in (grp or {}).get('modelIds') or []:
                    if isinstance(mid, str) and mid.strip():
                        agent_sort_ids.add(mid.strip().lower())
        for ids in (models_json.get('tieredModelIds') or {}).values():
            if isinstance(ids, list):
                for mid in ids:
                    if isinstance(mid, str) and mid.strip():
                        tiered_ids.add(mid.strip().lower())
    official_ids = agent_sort_ids | tiered_ids

    models = []
    raw_models = models_json.get('models') if isinstance(models_json, dict) else None
    if isinstance(raw_models, dict):
        for key, info in raw_models.items():
            if not isinstance(info, dict):
                continue
            # Dict key is the real API model ID (e.g. 'gemini-4-carbon-low', 'claude-sonnet-5-5-low');
            # info['model'] is often an internal protobuf enum ('MODEL_PLACEHOLDER_Mxxx') that returns 404.
            key_id = str(key or '').strip()
            info_model = str(info.get('model') or '').strip()
            model_id = key_id if (key_id and not _is_internal_model_enum(key_id)) else (info_model or key_id)
            if not model_id or _is_retired_or_non_text_model(model_id, info):
                continue
            qinfo = info.get('quotaInfo') if isinstance(info.get('quotaInfo'), dict) else {}
            frac = qinfo.get('remainingFraction')
            frac_val = float(frac) if isinstance(frac, (int, float)) else None
            pct = None
            if frac_val is not None:
                pct = max(0, min(100, int(round(frac_val * 100.0))))
            elif qinfo.get('resetTime'):
                pct = 0
            in_sort = (model_id.lower() in agent_sort_ids) or (key_id.lower() in agent_sort_ids)
            in_official = in_sort or (model_id.lower() in tiered_ids) or (key_id.lower() in tiered_ids)
            rec = bool(info.get('recommended')) or in_official
            if official_ids and not rec:
                continue
            display_name = str(info.get('displayName') or model_id).strip()
            grp = classify_model_group(model_id, display_name)
            models.append({
                'id': model_id,
                'display_name': display_name,
                'group': grp,
                'percentage': 100 if pct is None else pct,
                'remaining_fraction': frac_val,
                'reset_time': str(qinfo.get('resetTime') or ''),
                'recommended': rec,
                'in_agent_sorts': in_sort,
            })
    models.sort(key=lambda m: (0 if m['group'] == 'gemini' else 1 if m['group'] == 'claude' else 2, not m['in_agent_sorts'], not m['recommended'], m['id']))

    buckets = []
    raw_groups = summary_json.get('groups') if isinstance(summary_json, dict) else None
    if isinstance(raw_groups, list):
        for grp in raw_groups:
            if not isinstance(grp, dict):
                continue
            g_display = str(grp.get('displayName') or '').strip()
            g_desc = str(grp.get('description') or '').strip()
            g_key = classify_model_group(g_display, g_desc)
            for b in grp.get('buckets') or []:
                if not isinstance(b, dict):
                    continue
                bid = str(b.get('bucketId') or '').strip()
                b_display = str(b.get('displayName') or '').strip()
                raw_win = str(b.get('window') or b.get('refreshWindowLabel') or '').strip()
                frac = b.get('remainingFraction')
                frac_val = float(frac) if isinstance(frac, (int, float)) else None
                if frac_val is not None:
                    pct = max(0, min(100, int(round(frac_val * 100.0))))
                else:
                    pct = 0 if b.get('disabled') else 100
                raw_reset = str(b.get('resetTime') or '').strip()
                label, norm_win = _format_bucket_label(g_key, g_display, bid, b_display, raw_win)
                bucket_group = g_key if g_key in ('gemini', 'claude') else classify_model_group(bid, b_display)
                disabled = bool(b.get('disabled'))
                is_placeholder = _is_sliding_placeholder_reset(norm_win, raw_reset, frac_val)
                cycle_active = bool(not disabled and _parse_iso_future(raw_reset) and not is_placeholder)
                reset_time = raw_reset if cycle_active else ''
                needs_warmup = bool(not disabled and not cycle_active and pct >= 100)
                buckets.append({
                    'id': bid or f'{bucket_group}-{norm_win}',
                    'group': bucket_group,
                    'group_label': g_display or bucket_group.title(),
                    'label': label,
                    'window': norm_win,
                    'percentage': pct,
                    'remaining_fraction': frac_val,
                    'reset_time': reset_time,
                    'cycle_active': cycle_active,
                    'disabled': disabled,
                    'needs_warmup': needs_warmup,
                })

    # Fallback: if retrieveUserQuotaSummary wasn't populated, derive summary bars from fetchAvailableModels.
    if not buckets and models:
        for grp, label in (('gemini', 'Gemini 额度'), ('claude', 'Claude/GPT 额度')):
            grp_models = [m for m in models if m['group'] == grp]
            if not grp_models:
                continue
            worst = min(grp_models, key=lambda m: (m['percentage'], m['reset_time'] == ''))
            pct = worst['percentage']
            frac_val = worst.get('remaining_fraction')
            raw_reset = worst['reset_time']
            is_placeholder = _is_sliding_placeholder_reset('5h', raw_reset, frac_val)
            cycle_active = bool(_parse_iso_future(raw_reset) and not is_placeholder)
            reset_time = raw_reset if cycle_active else ''
            buckets.append({
                'id': f'{grp}-models',
                'group': grp,
                'group_label': 'Gemini' if grp == 'gemini' else 'Claude/GPT',
                'label': label,
                'window': '5h',
                'percentage': pct,
                'remaining_fraction': frac_val,
                'reset_time': reset_time,
                'cycle_active': cycle_active,
                'disabled': False,
                'needs_warmup': bool(not cycle_active and pct >= 100),
            })

    # Stable ordering: Gemini (5h then weekly) -> Claude/GPT (5h then weekly) -> other.
    win_rank = {'5h': 0, 'daily': 1, 'weekly': 2, 'other': 3}
    grp_rank = {'gemini': 0, 'claude': 1, 'other': 2}
    buckets.sort(key=lambda b: (grp_rank.get(b['group'], 2), win_rank.get(b['window'], 3), b['id']))

    warmup_candidates = pick_warmup_candidates(models)
    warmup_models = {grp: ids[0] for grp, ids in warmup_candidates.items() if ids}
    return {
        'status': 'ready',
        'tier': normalize_subscription_tier(tier or raw_tier),
        'raw_tier': str(raw_tier or ''),
        'project_id': project_id or '',
        'fetched_at': time.time(),
        'buckets': buckets,
        'models': models[:24],
        'warmup_models': warmup_models,
        'warmup_candidates': warmup_candidates,
        'forbidden': False,
        'validation_required': False,
        'error': '',
    }


def _load_profile_token(state, p_id):
    profile = state.profiles.get_profile(p_id)
    if not profile:
        raise ValueError('档案不存在')
    raw = None
    if p_id == state.active or state.profiles.native_runtime.spec_for(p_id) or state.profiles.bound_profile == p_id:
        home = state.profiles.home_for(p_id)
        working = read_working_bytes(home)
        meta = parse_token_bytes(working)
        if meta and state.profiles.account_matches(p_id, meta):
            raw = working
    if raw is None:
        raw = archive_bytes(state.profiles, p_id)
    if not raw:
        raise ValueError('该配置尚未保存登录凭据，请先登录或导入账号')
    try:
        stored = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError('登录凭据格式无效，请重新授权') from exc
    if not isinstance(stored, dict):
        raise ValueError('登录凭据格式无效，请重新授权')
    return profile, stored


def _token_needs_refresh(stored):
    tok = stored.get('token') if isinstance(stored.get('token'), dict) else {}
    access = tok.get('access_token')
    if not isinstance(access, str) or not access.strip():
        return True
    expiry = tok.get('expiry')
    if not isinstance(expiry, str) or not expiry.strip():
        return True
    try:
        dt = datetime.datetime.fromisoformat(expiry.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp() <= time.time() + 120
    except ValueError:
        return True


def _format_network_error(exc, used_proxy_kind='direct', context='请求 Google 服务'):
    detail = str(exc or '').strip()
    if not detail:
        detail = type(exc).__name__
    detail = re.sub(r'://[^/\s@]+@', '://***@', detail)[:140]
    if used_proxy_kind == 'bound':
        return f'绑定的代理节点连接失败或超时（{context}：{detail}），已阻止改走直连，请检查代理节点状态'
    if used_proxy_kind == 'system':
        return f'通过系统代理{context}失败或超时（{detail}），请检查系统代理或为该档案绑定独立节点'
    return f'{context}失败或超时（{detail}），请检查网络、开启系统代理或为该档案绑定代理节点'


async def _ensure_access_token(state, p_id, client, bridge_url, used_proxy_kind='direct'):
    profile, stored = _load_profile_token(state, p_id)
    tok = stored.setdefault('token', {})
    email = str(stored.get('id_token_email') or profile.get('email') or '').strip()
    if email == '未登录':
        email = ''
    project_id = _extract_project_id(stored.get('project_id') or tok.get('project_id') or profile.get('project_id'))

    if not _token_needs_refresh(stored):
        return tok['access_token'], email, project_id, stored

    refresh = tok.get('refresh_token')
    if not isinstance(refresh, str) or not refresh.strip():
        raise ValueError('该配置缺少可续期的刷新令牌，请重新授权')

    if stored.get('unified'):
        client_id, client_secret = await asyncio.to_thread(resolve_unified_registration, state.cfg)
    else:
        client_id, client_secret = await asyncio.to_thread(resolve_registration, state.cfg)
    params = {
        'client_id': client_id,
        'refresh_token': refresh,
        'grant_type': 'refresh_token',
    }
    if client_secret:
        params['client_secret'] = client_secret

    try:
        async with client.post('https://oauth2.googleapis.com/token', data=params, proxy=bridge_url) as resp:
            payload = await resp.json(content_type=None)
            if resp.status != 200 or not isinstance(payload, dict) or not payload.get('access_token'):
                err = payload.get('error_description') or payload.get('error') if isinstance(payload, dict) else resp.status
                raise ValueError(f'Google 凭据续期失败（{err}）')
    except ValueError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        raise ValueError(_format_network_error(exc, used_proxy_kind, '续期 Google 凭据')) from exc

    access_token = payload['access_token']
    expires_in = int(payload.get('expires_in', 3599))
    expiry = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=expires_in)
    tok['access_token'] = access_token
    tok['expiry'] = expiry.isoformat().replace('+00:00', 'Z')
    tok['expires_in'] = expires_in
    async with state.lock:
        if state.profiles.get_profile(p_id):
            write_bytes(
                state.profiles.profile_dir(p_id) / 'store/jetski-standalone-oauth-token',
                json.dumps(stored, ensure_ascii=False, indent=2).encode('utf-8'),
            )
    return access_token, email, project_id, stored


async def _post_json_endpoints(client, bridge_url, endpoints, access_token, user_agent, body):
    """Try candidate Cloud Code endpoints in order; returns (status, data_or_text, endpoint)."""
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json',
        'User-Agent': user_agent,
    }
    last_status = 0
    last_text = ''
    last_ep = endpoints[0]
    for ep in endpoints:
        last_ep = ep
        try:
            async with client.post(ep, json=body, headers=headers, proxy=bridge_url) as resp:
                last_status = resp.status
                raw = await resp.text()
                last_text = raw
                if 200 <= resp.status < 300:
                    try:
                        return resp.status, json.loads(raw) if raw.strip() else {}, ep
                    except ValueError:
                        return resp.status, {'raw': raw}, ep
                if resp.status == 403:
                    if _is_uberproxy_or_html(raw):
                        continue
                    return 403, raw, ep
                if resp.status in (429, 500, 502, 503, 504):
                    continue
                return resp.status, raw, ep
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            last_text = str(exc)
            continue
    return last_status, last_text, last_ep


async def _resolve_project_and_tier(client, bridge_url, access_token, user_agent, ide_type, fallback_project=None):
    status, data, _ = await _post_json_endpoints(
        client,
        bridge_url,
        LOAD_CODE_ASSIST_ENDPOINTS,
        access_token,
        user_agent,
        {'metadata': {'ideType': ide_type}},
    )
    if status != 200 or not isinstance(data, dict):
        return fallback_project, 'FREE', ''
    project_id = _extract_project_id(data.get('cloudaicompanionProject')) or fallback_project
    raw_tier = ''
    for key in ('paidTier', 'currentTier'):
        tier_obj = data.get(key)
        if isinstance(tier_obj, dict):
            raw_tier = str(tier_obj.get('id') or tier_obj.get('name') or '').strip()
            if raw_tier:
                break
    if not raw_tier and isinstance(data.get('allowedTiers'), list):
        for item in data['allowedTiers']:
            if isinstance(item, dict) and (item.get('isDefault') or item.get('id') == 'free-tier'):
                raw_tier = str(item.get('id') or item.get('name') or '').strip()
                if raw_tier:
                    break
    return project_id, normalize_subscription_tier(raw_tier or 'free-tier'), raw_tier


async def probe_account_entitlement(client, bridge_url, access_token, user_agent, project_id, email, model_id=None):
    """Zero-token inference gate check: sends generateContent with empty contents[].

    Google evaluates account-level TOS_VIOLATION / VALIDATION_REQUIRED (HTTP 403) before
    validating request.contents (HTTP 400 INVALID_ARGUMENT). Healthy accounts therefore
    return 400/404 with 0 tokens billed and never lock 5h/weekly quota windows, while
    TOS-banned accounts immediately surface 403 even when loadCodeAssist/quota return 200.
    """
    ua_name, _ = resolve_account_fingerprint(email)
    body = {
        'model': model_id or FALLBACK_WARMUP_MODELS['gemini'],
        'userAgent': ua_name,
        'requestType': 'agent',
        'request': {'contents': []},
    }
    if project_id:
        body['project'] = project_id
    endpoints = tuple(base + ':generateContent' for base in WARMUP_BASE_URLS)
    status, data, _ = await _post_json_endpoints(
        client, bridge_url, endpoints, access_token, user_agent, body
    )
    if status == 403 and isinstance(data, str):
        info = classify_cloudcode_forbidden(data)
        if info['kind'] == 'uberproxy':
            return dict(info, checked=False, allowed=None)
        return dict(info, checked=True, allowed=False)
    if status in (200, 400, 404, 422):
        return {
            'checked': True,
            'allowed': True,
            'kind': 'ok',
            'forbidden': False,
            'tos_violation': False,
            'validation_required': False,
            'reason_code': '',
            'appeal_url': '',
            'validation_url': '',
            'message': '',
        }
    if status == 401:
        return {
            'checked': True,
            'allowed': False,
            'kind': 'unauthorized',
            'forbidden': False,
            'tos_violation': False,
            'validation_required': False,
            'reason_code': 'UNAUTHENTICATED',
            'appeal_url': '',
            'validation_url': '',
            'message': 'Google 凭据已失效（401），请重新授权',
        }
    return {
        'checked': False,
        'allowed': None,
        'kind': 'inconclusive',
        'forbidden': False,
        'tos_violation': False,
        'validation_required': False,
        'reason_code': '',
        'appeal_url': '',
        'validation_url': '',
        'message': '',
    }


async def probe_profile_entitlement(state, p_id, proxy_target=None):
    """Run zero-token Cloud Code entitlement/TOS probe over the profile's bound proxy."""
    profile = state.profiles.get_profile(p_id)
    if not profile:
        raise ValueError('档案不存在')
    if proxy_target is None:
        proxy_target = state.proxy_target(profile) if hasattr(state, 'proxy_target') else state.proxy_url(profile)
    user_agent = await asyncio.to_thread(resolve_hub_user_agent, state.cfg)
    async with open_request_proxy(state, proxy_target, allow_system_proxy=True) as (bridge_url, used_proxy_kind), aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20, sock_connect=12), trust_env=False
    ) as client:
        access_token, email, stored_project, _ = await _ensure_access_token(
            state, p_id, client, bridge_url, used_proxy_kind=used_proxy_kind
        )
        project_id = stored_project
        if not project_id:
            cached = state.quotas.get(p_id) if isinstance(getattr(state, 'quotas', None), dict) else None
            project_id = (cached or {}).get('project_id') or None
        if not project_id:
            _, ide_type = resolve_account_fingerprint(email)
            project_id, _, _ = await _resolve_project_and_tier(
                client, bridge_url, access_token, user_agent, ide_type, fallback_project=stored_project
            )
        cached = state.quotas.get(p_id) if isinstance(getattr(state, 'quotas', None), dict) else None
        probe_model = ((cached or {}).get('warmup_models') or {}).get('gemini') or FALLBACK_WARMUP_MODELS['gemini']
        return await probe_account_entitlement(
            client, bridge_url, access_token, user_agent, project_id, email, model_id=probe_model
        )


async def _fetch_profile_quota_via(
    state, p_id, client, bridge_url, user_agent, used_proxy_kind='direct', check_entitlement=True
):
    access_token, email, stored_project, _ = await _ensure_access_token(
        state, p_id, client, bridge_url, used_proxy_kind=used_proxy_kind
    )
    _, ide_type = resolve_account_fingerprint(email)
    project_id, tier, raw_tier = await _resolve_project_and_tier(
        client, bridge_url, access_token, user_agent, ide_type, fallback_project=stored_project
    )

    req_body = {'project': project_id} if project_id else {}
    summary_status, summary_data, _ = await _post_json_endpoints(
        client, bridge_url, QUOTA_SUMMARY_ENDPOINTS, access_token, user_agent, req_body
    )
    models_status, models_data, _ = await _post_json_endpoints(
        client, bridge_url, AVAILABLE_MODELS_ENDPOINTS, access_token, user_agent, req_body
    )

    for st_code, payload in ((summary_status, summary_data), (models_status, models_data)):
        if st_code == 403 and isinstance(payload, str):
            info = classify_cloudcode_forbidden(payload)
            if info['kind'] == 'uberproxy':
                continue
            if info['validation_required'] or info['tos_violation'] or (summary_status != 200 and models_status != 200):
                return _build_forbidden_quota(info, tier=tier, raw_tier=raw_tier, project_id=project_id)

    if summary_status != 200 and models_status != 200:
        if not summary_status and not models_status:
            raw_err = str(summary_data or models_data or '连接超时').strip()
            raise ValueError(_format_network_error(raw_err, used_proxy_kind, '查询配额'))
        err_code = summary_status or models_status or '网络异常'
        raise ValueError(f'查询配额失败（HTTP {err_code}），请检查代理节点与账号授权状态')

    parsed = parse_quota_payload(
        summary_data if summary_status == 200 and isinstance(summary_data, dict) else {},
        models_data if models_status == 200 and isinstance(models_data, dict) else {},
        tier=tier,
        raw_tier=raw_tier,
        project_id=project_id,
    )
    if check_entitlement:
        probe_model = (parsed.get('warmup_models') or {}).get('gemini') or FALLBACK_WARMUP_MODELS['gemini']
        entitlement = await probe_account_entitlement(
            client, bridge_url, access_token, user_agent, project_id, email, model_id=probe_model
        )
        if entitlement.get('forbidden'):
            return _build_forbidden_quota(
                entitlement, tier=parsed['tier'], raw_tier=parsed['raw_tier'], project_id=parsed['project_id']
            )
    return parsed


async def fetch_profile_quota(state, p_id):
    """Fetch official tier, quota summary buckets (5h + weekly), and live available models."""
    profile = state.profiles.get_profile(p_id)
    if not profile:
        raise ValueError('档案不存在')
    proxy_target = state.proxy_target(profile) if hasattr(state, 'proxy_target') else state.proxy_url(profile)

    user_agent = await asyncio.to_thread(resolve_hub_user_agent, state.cfg)
    async with open_request_proxy(state, proxy_target, allow_system_proxy=True) as (bridge_url, used_proxy_kind), aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30, sock_connect=15), trust_env=False
    ) as client:
        return await _fetch_profile_quota_via(
            state, p_id, client, bridge_url, user_agent, used_proxy_kind=used_proxy_kind
        )


def _build_warmup_envelope(project_id, model_id, email, minimal_thinking=False):
    session_id = f'warmup_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}'
    conv_id = hashlib.sha256(session_id.encode()).hexdigest()[:16]
    traj_id = uuid.uuid4().hex[:8]
    request_id = f'agent/{conv_id}/{int(time.time() * 1000)}/{traj_id}/1'
    ua_name, _ = resolve_account_fingerprint(email)

    # Use a small but non-trivial output budget (64 tokens; 128 for thinking-required models)
    # so Google's quota ledger commits a real deduction and locks the 5h/weekly reset window
    # instead of treating a 1-token stub as 0 usage.
    gen_cfg = {
        'maxOutputTokens': 128 if minimal_thinking else 64,
        'temperature': 0,
    }
    if minimal_thinking:
        gen_cfg['thinkingConfig'] = {
            'includeThoughts': True,
            'thinkingLevel': 'LOW',
        }

    inner = {
        'contents': [{'role': 'user', 'parts': [{'text': 'Please reply with OK and one brief sentence confirming readiness.'}]}],
        'systemInstruction': {
            'role': 'user',
            'parts': [{'text': 'You are Antigravity, a helpful assistant.'}],
        },
        'generationConfig': gen_cfg,
        'sessionId': session_id,
    }
    envelope = {
        'requestId': request_id,
        'request': inner,
        'model': model_id,
        'userAgent': ua_name,
        'requestType': 'agent',
    }
    if project_id:
        envelope['project'] = project_id
    return envelope


def _group_cycle_locked(quota_data, group):
    """Return True if the target group has an actually locked (billed) 5h quota cycle."""
    buckets = [b for b in (quota_data or {}).get('buckets') or [] if b.get('group') == group]
    five_h = [b for b in buckets if b.get('window') == '5h']
    check_list = five_h or buckets
    for b in check_list:
        if b.get('cycle_active'):
            return True
        frac = b.get('remaining_fraction')
        if isinstance(frac, (int, float)) and float(frac) < 0.999999 and _parse_iso_future(b.get('reset_time')):
            return True
    return False


def _group_models_locked(quota_data, group):
    """Return True if fetchAvailableModels also reflects a billed (<1.0) quota fraction for this group."""
    for m in (quota_data or {}).get('models') or []:
        if m.get('group') != group:
            continue
        frac = m.get('remaining_fraction')
        if isinstance(frac, (int, float)) and float(frac) < 0.999999:
            return True
    return False


def _has_stale_warmup_models(cached):
    warmup = dict((cached or {}).get('warmup_models') or {})
    for mid in warmup.values():
        if not mid:
            continue
        low = str(mid).lower()
        if _is_internal_model_enum(mid) or 'flash-lite' in low or 'tiered' in low:
            return True
    return False


async def _send_single_warmup(client, bridge_url, access_token, user_agent, project_id, model_id, email):
    started = time.monotonic()
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json',
        'User-Agent': user_agent,
    }

    async def _attempt(minimal_thinking):
        envelope = _build_warmup_envelope(project_id, model_id, email, minimal_thinking=minimal_thinking)
        last_status = 0
        last_text = ''
        for base in WARMUP_BASE_URLS:
            for suffix in (':streamGenerateContent?alt=sse', ':generateContent'):
                url = base + suffix
                try:
                    async with client.post(url, json=envelope, headers=headers, proxy=bridge_url) as resp:
                        last_status = resp.status
                        body = await resp.text()
                        last_text = body
                        if 200 <= resp.status < 300:
                            retired = any(k in body.lower() for k in (
                                'no longer available', 'is retired', 'please switch to',
                            ))
                            if retired:
                                return False, resp.status, '目标模型已下线'
                            return True, resp.status, '已触发极少 Token 预热'
                        if resp.status == 400:
                            detail = _extract_upstream_error_message(body)
                            return False, 400, (detail or body[:200])
                        if resp.status == 404:
                            return False, 404, f'模型 {model_id} 不可用或已下线（404）'
                        if resp.status == 403:
                            info = classify_cloudcode_forbidden(body)
                            if info['kind'] == 'uberproxy':
                                return False, 403, '预热端点不可达（上游网关返回 403，并非账号封禁）', info
                            if info['kind'] in ('validation_required', 'tos_violation'):
                                return False, 403, info['message'], info
                            detail = _extract_upstream_error_message(body)
                            msg = f'模型 {model_id} 请求被拒（403：{detail}）' if detail else f'模型 {model_id} 请求被拒（403）'
                            return False, 403, msg, info
                        if resp.status in (429, 500, 502, 503, 504):
                            continue
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                    last_text = str(exc)
                    continue
        return False, last_status, (last_text[:200] or '上游请求失败'), None

    res_tuple = await _attempt(minimal_thinking=False)
    ok, status, msg = res_tuple[0], res_tuple[1], res_tuple[2]
    info = res_tuple[3] if len(res_tuple) > 3 else None
    # Some thinking-mandatory models reject maxOutputTokens=1 with 400; retry once with minimal thinking budget.
    if not ok and status == 400 and any(k in msg.lower() for k in ('thinking', 'maxoutputtokens', 'max_output_tokens', 'budget')):
        res_tuple = await _attempt(minimal_thinking=True)
        ok, status, msg = res_tuple[0], res_tuple[1], res_tuple[2]
        info = res_tuple[3] if len(res_tuple) > 3 else None

    out = {
        'model': model_id,
        'ok': ok,
        'status': status,
        'message': msg,
        'duration_ms': int((time.monotonic() - started) * 1000),
    }
    if isinstance(info, dict):
        out['error_kind'] = info.get('kind', '')
        if info.get('reason_code'):
            out['reason_code'] = info['reason_code']
        if info.get('appeal_url') or info.get('validation_url'):
            out['appeal_url'] = info.get('appeal_url') or info.get('validation_url')
    return out


async def warmup_profile_quota(state, p_id, group='all', force=True):
    """Send minimal-token (~1 token) request(s) to start/refresh the account's quota cycle, then re-fetch quota."""
    if group not in ('all', 'gemini', 'claude'):
        raise ValueError('预热分组仅支持 all、gemini 或 claude')
    profile = state.profiles.get_profile(p_id)
    if not profile:
        raise ValueError('档案不存在')
    proxy_target = state.proxy_target(profile) if hasattr(state, 'proxy_target') else state.proxy_url(profile)

    user_agent = await asyncio.to_thread(resolve_hub_user_agent, state.cfg)
    results = []
    latest_quota = None

    async with open_request_proxy(state, proxy_target, allow_system_proxy=True) as (bridge_url, used_proxy_kind), aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=35, sock_connect=15), trust_env=False
    ) as client:
        # Ensure we have fresh model list & project_id over the SAME single bridge/session.
        cached = state.quotas.get(p_id) if isinstance(getattr(state, 'quotas', None), dict) else None
        has_stale = _has_stale_warmup_models(cached)
        if (
            not cached
            or cached.get('status') != 'ready'
            or has_stale
            or (time.time() - float(cached.get('fetched_at') or 0)) > 300
        ):
            cached = await _fetch_profile_quota_via(
                state, p_id, client, bridge_url, user_agent, used_proxy_kind=used_proxy_kind
            )
        if cached.get('forbidden'):
            blocked = dict(cached)
            err_msg = blocked.get('error') or '账号受限（403），无法预热'
            blocked['last_warmup'] = {
                'at': time.time(),
                'ok': False,
                'skipped': False,
                'summary': f'预热未生效（{err_msg}）',
                'results': [],
            }
            return blocked

        warmup_models = {
            g: mid for g, mid in (cached.get('warmup_models') or {}).items()
            if mid and not _is_internal_model_enum(mid)
        }
        raw_candidates = cached.get('warmup_candidates') if isinstance(cached.get('warmup_candidates'), dict) else {}
        warmup_candidates = {}
        for g, mids in raw_candidates.items():
            if isinstance(mids, list):
                cleaned = [m for m in mids if isinstance(m, str) and m.strip() and not _is_internal_model_enum(m)]
                if cleaned:
                    warmup_candidates[g] = cleaned
        if not warmup_models:
            warmup_models = dict(FALLBACK_WARMUP_MODELS)

        wanted_groups = ['gemini', 'claude'] if group == 'all' else [group]
        # In non-force mode (e.g. batch "一键预热"), prefer groups whose 5h cycle hasn't started yet.
        buckets = cached.get('buckets') or []
        idle_groups = {
            b.get('group')
            for b in buckets
            if b.get('window') == '5h' and b.get('needs_warmup')
        }
        target_groups = [g for g in wanted_groups if g in warmup_models]
        if not force and idle_groups:
            filtered = [g for g in target_groups if g in idle_groups]
            if filtered:
                target_groups = filtered
        elif not force and buckets and not idle_groups:
            # All 5h buckets are already ticking; skip unnecessary token spend in batch mode.
            refreshed = dict(cached)
            refreshed['last_warmup'] = {
                'at': time.time(),
                'ok': True,
                'skipped': True,
                'summary': '所有模型组周期已在计时中，已跳过重复预热',
                'results': [],
            }
            return refreshed

        if not target_groups:
            target_groups = [g for g in wanted_groups if g in FALLBACK_WARMUP_MODELS]

        before_locked = {grp: _group_cycle_locked(cached, grp) for grp in target_groups}
        access_token, email, stored_project, _ = await _ensure_access_token(
            state, p_id, client, bridge_url, used_proxy_kind=used_proxy_kind
        )
        project_id = cached.get('project_id') or stored_project
        if not project_id:
            _, ide_type = resolve_account_fingerprint(email)
            project_id, _, _ = await _resolve_project_and_tier(
                client, bridge_url, access_token, user_agent, ide_type, fallback_project=stored_project
            )
        account_forbidden = None
        for grp in target_groups:
            latest_quota = None
            cand_list = list(warmup_candidates.get(grp) or [])
            primary = warmup_models.get(grp) or FALLBACK_WARMUP_MODELS[grp]
            if primary not in cand_list:
                cand_list.insert(0, primary)
            res = None
            was_idle = not before_locked.get(grp, False)
            for idx, model_id in enumerate(cand_list[:4]):
                res = await _send_single_warmup(
                    client, bridge_url, access_token, user_agent, project_id, model_id, email
                )
                if not res['ok']:
                    if res['status'] in (400, 404):
                        continue
                    if res['status'] == 0:
                        res['message'] = _format_network_error(res.get('message') or '连接超时', used_proxy_kind, '预热请求')
                    break
                # If this group was idle, verify Google actually locked the quota cycle instead of faking success.
                if was_idle:
                    if _WARMUP_VERIFY_DELAY > 0:
                        await asyncio.sleep(_WARMUP_VERIFY_DELAY)
                    verify_err = None
                    for attempt in range(2):
                        try:
                            latest_quota = await _fetch_profile_quota_via(
                                state, p_id, client, bridge_url, user_agent,
                                used_proxy_kind=used_proxy_kind, check_entitlement=False,
                            )
                            verify_err = None
                            break
                        except Exception as exc:
                            latest_quota = None
                            verify_err = exc
                            if attempt == 0 and _WARMUP_VERIFY_DELAY > 0:
                                await asyncio.sleep(min(_WARMUP_VERIFY_DELAY, 0.6))
                    if latest_quota is not None and _group_cycle_locked(latest_quota, grp):
                        res['verified'] = True
                        if _group_models_locked(latest_quota, grp):
                            res['message'] = '已触发计费并锁定重置周期'
                        else:
                            res['message'] = '已锁定配额周期（客户端模型列表可能稍后同步）'
                        break
                    if verify_err is not None:
                        res['verified'] = False
                        res['ok'] = False
                        res['message'] = f'预热请求已返回 200，但回查配额状态失败（{verify_err}），请稍后手动刷新额度确认'
                        break
                    # HTTP 200 returned, but the quota bucket still didn't start ticking; try next billed model.
                    res['verified'] = False
                    if idx + 1 < min(len(cand_list), 4):
                        continue
                    res['ok'] = False
                    res['message'] = f'模型 {model_id} 返回 200，但未触发配额周期计时，预热未生效'
                else:
                    res['verified'] = True
                    res['message'] = '已发送轻量预热（该组周期已在计时中）'
                    break
            res['group'] = grp
            results.append(res)
            if (
                not res['ok']
                and res['status'] == 403
                and res.get('error_kind') in ('tos_violation', 'validation_required')
            ):
                account_forbidden = res
                break

        if account_forbidden is not None:
            ek = account_forbidden.get('error_kind')
            updated = _build_forbidden_quota(
                {
                    'tos_violation': ek == 'tos_violation',
                    'validation_required': ek == 'validation_required',
                    'reason_code': account_forbidden.get('reason_code') or ('TOS_VIOLATION' if ek == 'tos_violation' else 'PERMISSION_DENIED'),
                    'appeal_url': account_forbidden.get('appeal_url') or '',
                    'message': account_forbidden.get('message') or '账号受限或已被停用（403）',
                },
                tier=cached.get('tier', 'FREE'),
                raw_tier=cached.get('raw_tier', ''),
                project_id=project_id or cached.get('project_id', ''),
            )
        # Re-fetch final quota if not just refreshed during verification, reusing the SAME bridge/session.
        elif latest_quota is None:
            if _WARMUP_VERIFY_DELAY > 0 and any(r['ok'] for r in results):
                await asyncio.sleep(min(_WARMUP_VERIFY_DELAY, 0.6))
            try:
                updated = await _fetch_profile_quota_via(
                    state, p_id, client, bridge_url, user_agent,
                    used_proxy_kind=used_proxy_kind, check_entitlement=not any(r['ok'] for r in results),
                )
            except Exception:
                updated = dict(cached)
        else:
            updated = latest_quota

    ok_count = sum(1 for r in results if r['ok'])
    parts = [f"{('Gemini' if r['group'] == 'gemini' else 'Claude/GPT')} {'✓' if r['ok'] else '✗'}" for r in results]
    summary_text = (
        f"预热已生效并锁定周期（{', '.join(parts)}）"
        if ok_count == len(results) and results
        else f"预热部分生效（{', '.join(parts)}）" if ok_count > 0
        else f"预热未生效（{results[0]['message'] if results else '无可用模型'}）"
    )
    updated['last_warmup'] = {
        'at': time.time(),
        'ok': ok_count > 0,
        'skipped': False,
        'summary': summary_text,
        'results': results,
    }
    return updated


def load_quota_cache(data_dir):
    path = Path(data_dir) / 'quota-cache.json'
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_quota_cache(data_dir, quotas):
    """Persist only non-secret quota summaries (percentages, reset times, tier, warmup status)."""
    cleaned = {}
    for pid, item in (quotas or {}).items():
        if not isinstance(item, dict):
            continue
        if item.get('status') in ('loading', 'warming'):
            continue
        cleaned[pid] = {
            k: item[k]
            for k in (
                'status', 'tier', 'raw_tier', 'project_id', 'fetched_at',
                'buckets', 'models', 'warmup_models', 'warmup_candidates', 'forbidden',
                'tos_violation', 'validation_required', 'ban_reason', 'appeal_url',
                'error', 'last_warmup',
            )
            if k in item
        }
    atomic_json(Path(data_dir) / 'quota-cache.json', cleaned)
