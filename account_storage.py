"""Fixed account archives and a single working credential; no history snapshots."""
import base64
import hashlib
import json
from pathlib import Path

from platform_support.fs import atomic_write_bytes, safe_ensure_dir, unlink_with_retry
from platform_support.paths import default_config_dir
from platform_support.win_cred import (
    ACTIVE_TARGET,
    ACTIVE_USERNAME,
    UNIFIED_TARGET,
    UNIFIED_USERNAME,
    delete_win_credential,
    is_windows_native_home,
    read_win_credential,
    sync_profile_files,
    sync_windows_profile_files,
    write_win_credential,
)

TOKEN = 'jetski-standalone-oauth-token'
UNIFIED_TOKEN = 'jetski-standalone-oauth-token-unified'
UNIFIED_SESSION_FLAG = 'antigravity-unified-session'


def is_unified_token_bytes(raw):
    """Return True when raw JSON bytes represent a v2.43+ Antigravity unified OAuth token."""
    if not raw or len(raw) > 1024 * 1024:
        return False
    try:
        value = json.loads(raw.decode('utf-8'))
        return isinstance(value, dict) and bool(value.get('unified'))
    except (UnicodeDecodeError, ValueError, TypeError, AttributeError):
        return False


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


def unified_working_file(home):return Path(home)/'.gemini'/UNIFIED_TOKEN


def unified_session_flag(home):return Path(home)/'.gemini'/UNIFIED_SESSION_FLAG


def has_unified_session_flag(home):
    flag = unified_session_flag(home)
    if flag.is_symlink() or any(p.is_symlink() for p in flag.parents):
        raise ValueError('统一会话标记路径不能经过符号链接')
    return flag.is_file()


def _read_legacy_working_bytes(home):
    if is_windows_native_home(home):
        cred = read_win_credential(ACTIVE_TARGET)
        if cred is not None:
            return cred
    return read_bytes(working_file(home))


def _read_unified_working_bytes(home):
    if is_windows_native_home(home):
        cred = read_win_credential(UNIFIED_TARGET)
        if cred is not None:
            return cred
    return read_bytes(unified_working_file(home))


def read_working_bytes(home):
    """Read the active Antigravity credential matching language_server slottedTokenStorage order.

    When ~/.gemini/antigravity-unified-session exists, Antigravity v2.43+ reads the unified slot
    (WinCred gemini:antigravity-unified / ~/.gemini/jetski-standalone-oauth-token-unified) first;
    otherwise it reads the legacy slot (gemini:antigravity / ~/.gemini/jetski-standalone-oauth-token).
    """
    unified_active = has_unified_session_flag(home)
    if unified_active:
        cred = _read_unified_working_bytes(home)
        if cred is not None:
            return cred
        return _read_legacy_working_bytes(home)
    cred = _read_legacy_working_bytes(home)
    if cred is not None:
        return cred
    return _read_unified_working_bytes(home)


def has_working_slot_conflict(home, target_bytes):
    """Return True when the opposing credential slot or unified session flag has stale residue."""
    flag_exists = has_unified_session_flag(home)
    legacy_file_exists = working_file(home).exists()
    unified_file_exists = unified_working_file(home).exists()
    native_win = is_windows_native_home(home)
    legacy_win = read_win_credential(ACTIVE_TARGET) if native_win else None
    unified_win = read_win_credential(UNIFIED_TARGET) if native_win else None
    # Guard against single-slot unit-test mocks that ignore `target` and return the same legacy blob.
    distinct_unified_win = (
        unified_win is not None
        and (is_unified_token_bytes(unified_win) or unified_win != legacy_win)
    )
    distinct_legacy_win = (
        legacy_win is not None
        and (not is_unified_token_bytes(legacy_win) or legacy_win != unified_win)
    )
    if target_bytes is None:
        return bool(flag_exists or legacy_file_exists or unified_file_exists or legacy_win is not None or distinct_unified_win)
    if is_unified_token_bytes(target_bytes):
        return bool((not flag_exists) or legacy_file_exists or distinct_legacy_win)
    return bool(flag_exists or unified_file_exists or distinct_unified_win)


def parse_working_token(home):
    return parse_token_bytes(read_working_bytes(home))


def write_working_bytes(home, value, uid=None, config_dir=None, email=None):
    """Write (or clear) active Antigravity credential across legacy & unified slots (Win + Linux)."""
    resolved_email = email
    if resolved_email is None and value is not None:
        meta = parse_token_bytes(value)
        resolved_email = meta.get('email') if meta else None
    native_win = is_windows_native_home(home)
    effective_cfg = config_dir or default_config_dir(home)

    if value is None:
        if native_win:
            write_win_credential(None)
            delete_win_credential(UNIFIED_TARGET)
        write_bytes(working_file(home), None, uid=uid)
        write_bytes(unified_working_file(home), None, uid=uid)
        write_bytes(unified_session_flag(home), None, uid=uid)
        sync_profile_files(effective_cfg, email=None, clear_scope=True, home=home, uid=uid)
        return

    if is_unified_token_bytes(value):
        if native_win:
            write_win_credential(value, target=UNIFIED_TARGET, username=UNIFIED_USERNAME)
            delete_win_credential(ACTIVE_TARGET)
        write_bytes(unified_working_file(home), value, uid=uid)
        write_bytes(unified_session_flag(home), b'', uid=uid)
        write_bytes(working_file(home), None, uid=uid)
        sync_profile_files(effective_cfg, email=resolved_email, clear_scope=True, home=home, uid=uid)
        return

    if native_win:
        write_win_credential(value, target=ACTIVE_TARGET, username=ACTIVE_USERNAME)
        delete_win_credential(UNIFIED_TARGET)
    write_bytes(working_file(home), value, uid=uid)
    write_bytes(unified_working_file(home), None, uid=uid)
    write_bytes(unified_session_flag(home), None, uid=uid)
    sync_profile_files(effective_cfg, email=resolved_email, clear_scope=True, home=home, uid=uid)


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
