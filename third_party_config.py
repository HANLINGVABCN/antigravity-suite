"""Detect, back up, and clear external third-party Antigravity gateway configs (e.g. CC Switch)."""
import datetime
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from platform_support.fs import atomic_write_bytes, ensure_private_dir

BACKUP_SUBDIR = 'third-party-backups'
_MAX_CONFIG_BYTES = 8 * 1024 * 1024
_ACTIVE_STRING_KEYS = ('url', 'baseUrl', 'apiBaseUrl', 'endpoint', 'wireProtocol', 'defaultModel', 'apiKey')
_ACTIVE_CONTAINER_KEYS = ('models', 'modelOptions', 'customHeaders')


def config_file_for_home(home):
    return Path(home) / '.gemini' / 'config' / 'config.json'


def backup_dir_for_data(data_dir):
    return Path(data_dir) / BACKUP_SUBDIR


def _sanitize_url(value):
    raw = str(value or '').strip()
    if not raw:
        return ''
    try:
        parts = urlsplit(raw)
        if not parts.scheme or not parts.hostname:
            return raw.split('?', 1)[0].split('#', 1)[0][:160]
        host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
        netloc = f'{host}:{parts.port}' if parts.port else host
        return urlunsplit((parts.scheme, netloc, parts.path or '', '', ''))[:200]
    except ValueError:
        return raw.split('?', 1)[0].split('#', 1)[0][:160]


def _is_active_gateway(gateway):
    if not isinstance(gateway, dict) or not gateway:
        return False
    if gateway.get('enabled') is False:
        return False
    if gateway.get('enabled') is True:
        return True
    for key in _ACTIVE_STRING_KEYS:
        val = gateway.get(key)
        if isinstance(val, str) and val.strip():
            return True
    for key in _ACTIVE_CONTAINER_KEYS:
        val = gateway.get(key)
        if isinstance(val, (list, dict)) and len(val) > 0:
            return True
    return False


def _read_config_json(cfg_path):
    path = Path(cfg_path)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        return None, None
    if not path.is_file():
        return None, None
    try:
        if path.stat().st_size > _MAX_CONFIG_BYTES:
            return None, None
        raw = path.read_bytes()
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict):
            return None, None
        return raw, data
    except (OSError, UnicodeDecodeError, ValueError):
        return None, None


def _gateway_summary(gateway):
    url = ''
    for key in ('url', 'baseUrl', 'apiBaseUrl', 'endpoint'):
        val = gateway.get(key)
        if isinstance(val, str) and val.strip():
            url = _sanitize_url(val)
            break
    wire_protocol = str(gateway.get('wireProtocol') or '').strip()
    default_model = str(gateway.get('defaultModel') or '').strip()
    raw_models = gateway.get('models')
    models = []
    if isinstance(raw_models, list):
        for item in raw_models:
            if isinstance(item, str) and item.strip():
                models.append(item.strip())
            elif isinstance(item, dict):
                mid = str(item.get('id') or item.get('name') or item.get('model') or '').strip()
                if mid:
                    models.append(mid)
    elif isinstance(raw_models, dict):
        models = [str(k).strip() for k in raw_models.keys() if str(k).strip()]
    return {
        'url': url,
        'wire_protocol': wire_protocol,
        'default_model': default_model,
        'models': models[:8],
        'model_count': len(models),
    }


def inspect_third_party_config(home, data_dir, last_backup=None):
    """Return a sanitized status summary of any active third-party gateway config."""
    cfg_path = config_file_for_home(home) if home else None
    backup_dir = backup_dir_for_data(data_dir)
    result = {
        'active': False,
        'config_path': str(cfg_path) if cfg_path else '',
        'backup_dir': str(backup_dir),
        'url': '',
        'wire_protocol': '',
        'default_model': '',
        'models': [],
        'model_count': 0,
        'last_backup': dict(last_backup) if isinstance(last_backup, dict) else None,
    }
    if not cfg_path:
        return result
    _, data = _read_config_json(cfg_path)
    if not data:
        return result
    gateway = data.get('gateway')
    if not _is_active_gateway(gateway):
        return result
    result['active'] = True
    result.update(_gateway_summary(gateway))
    return result


def backup_and_clear_third_party_config(home, data_dir, uid=None):
    """Back up the active third-party gateway block to data_dir/third-party-backups and remove it."""
    if not home:
        return None
    cfg_path = config_file_for_home(home)
    if cfg_path.is_symlink() or any(parent.is_symlink() for parent in cfg_path.parents):
        raise ValueError('第三方配置文件路径不能经过符号链接')
    raw, data = _read_config_json(cfg_path)
    if not data:
        return None
    gateway = data.get('gateway')
    if not _is_active_gateway(gateway):
        return None

    backup_dir = backup_dir_for_data(data_dir)
    ensure_private_dir(backup_dir, mode=0o700)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    backup_path = backup_dir / f'gateway-backup-{stamp}-{secrets.token_hex(2)}.json'
    summary = _gateway_summary(gateway)
    backup_payload = {
        'backed_up_at': datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00', 'Z'),
        'source_path': str(cfg_path),
        'summary': summary,
        'gateway': gateway,
        'original_config': data,
    }
    atomic_write_bytes(
        backup_path,
        json.dumps(backup_payload, ensure_ascii=False, indent=2).encode('utf-8'),
        mode=0o600,
    )

    cleaned = dict(data)
    cleaned.pop('gateway', None)
    mode = 0o600
    try:
        mode = (cfg_path.stat().st_mode & 0o777) or 0o600
    except OSError:
        mode = 0o600
    atomic_write_bytes(
        cfg_path,
        (json.dumps(cleaned, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
        mode=mode,
        uid=uid,
    )
    return {
        'path': str(backup_path),
        'at': time.time(),
        'url': summary['url'],
        'wire_protocol': summary['wire_protocol'],
        'model_count': summary['model_count'],
        'original_bytes': raw,
        'config_path': str(cfg_path),
    }


def restore_third_party_config_bytes(home, original_bytes, uid=None):
    """Restore the exact previous config.json bytes during activation rollback."""
    if not home or original_bytes is None:
        return
    cfg_path = config_file_for_home(home)
    mode = 0o600
    try:
        if cfg_path.exists():
            mode = (cfg_path.stat().st_mode & 0o777) or 0o600
    except OSError:
        mode = 0o600
    atomic_write_bytes(cfg_path, original_bytes, mode=mode, uid=uid)
