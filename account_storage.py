"""Fixed account archives and a single working credential; no history snapshots."""
import base64
import hashlib
import json
from pathlib import Path

from platform_support.fs import atomic_write_bytes, safe_ensure_dir, unlink_with_retry
from platform_support.paths import default_config_dir
from platform_support.win_cred import (
    is_windows_native_home,
    read_win_credential,
    sync_windows_profile_files,
    write_win_credential,
)

TOKEN='jetski-standalone-oauth-token'


def parse_token_bytes(raw):
    try:
        if not raw or len(raw) > 1024 * 1024:
            return None
        value = json.loads(raw.decode('utf-8'))
        if not isinstance(value, dict):
            return None
        refresh = value.get('token', {}).get('refresh_token')
        if not isinstance(refresh, str) or not refresh:
            return None
        email = value.get('id_token_email', '')
        if not email and isinstance(value.get('id_token'), str):
            try:
                part = value['id_token'].split('.')[1]
                email = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))).get('email', '')
            except (ValueError, IndexError, TypeError):
                pass
        return dict(
            fingerprint=hashlib.sha256(refresh.encode()).hexdigest(),
            email=email if isinstance(email, str) and len(email) <= 320 else '',
            full_fingerprint=hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest(),
        )
    except (UnicodeDecodeError, ValueError, TypeError, AttributeError):
        return None


def read_bytes(path):
    path=Path(path)
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):raise ValueError('登录存档不能经过符号链接')
    if not path.exists():return None
    if not path.is_file() or path.stat().st_size>1024*1024:raise ValueError('登录凭据文件格式或大小异常')
    return path.read_bytes()


def write_bytes(path,value,uid=None):
    path=Path(path)
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):raise ValueError('登录文件路径不能经过符号链接')
    if value is None:
        unlink_with_retry(path);return
    if len(value)>1024*1024:raise ValueError('登录凭据不能超过 1MB')
    safe_ensure_dir(path.parent, mode=0o700, uid=uid)
    atomic_write_bytes(path, value, mode=0o600, uid=uid)


def archive_bytes(manager,identifier):
    folder=manager.profile_dir(identifier)
    archive=folder/'store'/TOKEN
    value=read_bytes(archive)
    if value is None:
        value=read_bytes(folder/'home/.gemini'/TOKEN)
    return value


def working_file(home):return Path(home)/'.gemini'/TOKEN


def read_working_bytes(home):
    """Read the active Antigravity credential (Windows Credential Manager first on native Windows)."""
    if is_windows_native_home(home):
        cred = read_win_credential()
        if cred is not None:
            return cred
    return read_bytes(working_file(home))


def parse_working_token(home):
    return parse_token_bytes(read_working_bytes(home))


def write_working_bytes(home, value, uid=None, config_dir=None, email=None):
    """Write (or clear) active Antigravity credential across WinCred + profile files + fallback file."""
    if is_windows_native_home(home):
        write_win_credential(value)
        resolved_email = email
        if resolved_email is None and value is not None:
            meta = parse_token_bytes(value)
            resolved_email = meta.get('email') if meta else None
        sync_windows_profile_files(config_dir or default_config_dir(home), email=resolved_email, clear_scope=True)
    write_bytes(working_file(home), value, uid=uid)


def save_current(manager,identifier):
    profile=manager.get_profile(identifier)
    if not profile:return False
    if manager.bound_profile not in (None,identifier):return False
    binding=manager.native_runtime.binding
    if binding and binding['profile_id']!=identifier and profile.get('kind')!='existing':return False
    value=read_working_bytes(manager.home_for(identifier))
    token=parse_token_bytes(value)
    if not token:return False
    if profile.get('kind')!='existing' and not manager.account_matches(identifier,token):return False
    write_bytes(manager.profile_dir(identifier)/'store'/TOKEN,value)
    return True
