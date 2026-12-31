"""Windows Credential Manager (advapi32 CredReadW/CredWriteW/CredDeleteW) & profile sync.

Windows Antigravity (language_server.exe via go-keyring) stores its active Google OAuth
credential in Windows Generic Credential Manager under TargetName="gemini:antigravity"
(legacy) or TargetName="gemini:antigravity-unified" (v2.43+ unified session, active when
~/.gemini/antigravity-unified-session exists) rather than relying solely on
~/.gemini/jetski-standalone-oauth-token*.
"""
import base64
import ctypes
import json
import sys
from pathlib import Path

from platform_support.fs import atomic_write_bytes, unlink_with_retry

IS_WINDOWS = sys.platform == 'win32'

ACTIVE_TARGET = 'gemini:antigravity'
ACTIVE_USERNAME = 'antigravity'
UNIFIED_TARGET = 'gemini:antigravity-unified'
UNIFIED_USERNAME = 'antigravity-unified'
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
CRED_MAX_CREDENTIAL_BLOB_SIZE = 2560
ERROR_NOT_FOUND = 1168
GO_KEYRING_B64_PREFIX = 'go-keyring-base64:'


def is_windows_native_home(home):
    """Return True only when running on Windows against the real current user's HOME directory."""
    if not IS_WINDOWS or home is None:
        return False
    try:
        return str(Path(home).expanduser().resolve()).lower() == str(Path.home().resolve()).lower()
    except OSError:
        return False


def decode_wincred_blob(raw):
    """Decode raw Windows Credential Manager bytes into canonical UTF-8 JSON bytes."""
    if not raw:
        return None
    data = bytes(raw)
    is_utf16 = len(data) >= 4 and data[1] == 0 and data[3] == 0
    text = data.decode('utf-16-le' if is_utf16 else 'utf-8', errors='replace').strip()
    if text.startswith(GO_KEYRING_B64_PREFIX):
        b64_part = text[len(GO_KEYRING_B64_PREFIX):].strip()
        try:
            decoded = base64.b64decode(b64_part)
            if decoded:
                return decoded
        except Exception:
            return None
    return text.encode('utf-8') if text else None


def encode_wincred_blob(raw_bytes):
    """Normalize OAuth JSON bytes into compact UTF-8 bytes fitting Windows CredWriteW limits."""
    if raw_bytes is None:
        return None
    data = bytes(raw_bytes)
    try:
        parsed = json.loads(data.decode('utf-8'))
        if isinstance(parsed, dict):
            compact = json.dumps(parsed, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            if len(compact) <= CRED_MAX_CREDENTIAL_BLOB_SIZE:
                data = compact
            elif 'id_token' in parsed:
                # Native Windows Antigravity omits the large JWT id_token when storing in WinCred.
                trimmed = dict(parsed)
                id_token = trimmed.pop('id_token', None)
                if not trimmed.get('id_token_email') and isinstance(id_token, str):
                    try:
                        part = id_token.split('.')[1]
                        email = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))).get('email', '')
                        if isinstance(email, str) and email:
                            trimmed['id_token_email'] = email
                    except (ValueError, IndexError, TypeError):
                        pass
                trimmed_compact = json.dumps(trimmed, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                if len(trimmed_compact) <= CRED_MAX_CREDENTIAL_BLOB_SIZE:
                    data = trimmed_compact
    except (UnicodeDecodeError, ValueError):
        pass
    if len(data) > CRED_MAX_CREDENTIAL_BLOB_SIZE:
        raise ValueError(f'Windows 凭据数据超过 {CRED_MAX_CREDENTIAL_BLOB_SIZE} 字节上限')
    return data


if IS_WINDOWS:
    from ctypes import wintypes

    class _CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ('Flags', wintypes.DWORD),
            ('Type', wintypes.DWORD),
            ('TargetName', wintypes.LPWSTR),
            ('Comment', wintypes.LPWSTR),
            ('LastWritten', wintypes.FILETIME),
            ('CredentialBlobSize', wintypes.DWORD),
            ('CredentialBlob', ctypes.POINTER(ctypes.c_ubyte)),
            ('Persist', wintypes.DWORD),
            ('AttributeCount', wintypes.DWORD),
            ('Attributes', ctypes.c_void_p),
            ('TargetAlias', wintypes.LPWSTR),
            ('UserName', wintypes.LPWSTR),
        ]

    _advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    _advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))
    ]
    _advapi32.CredReadW.restype = wintypes.BOOL
    _advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIAL), wintypes.DWORD]
    _advapi32.CredWriteW.restype = wintypes.BOOL
    _advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _advapi32.CredDeleteW.restype = wintypes.BOOL
    _advapi32.CredFree.argtypes = [ctypes.c_void_p]
    _advapi32.CredFree.restype = None


def read_win_credential(target=ACTIVE_TARGET):
    """Read raw UTF-8 credential bytes from Windows Generic Credential Manager (None if absent)."""
    if not IS_WINDOWS:
        return None
    cred_ptr = ctypes.POINTER(_CREDENTIAL)()
    if not _advapi32.CredReadW(str(target), CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr)):
        err = ctypes.get_last_error()
        if err == ERROR_NOT_FOUND:
            return None
        raise OSError(err, f'读取 Windows 凭据管理器失败（WinError {err}）')
    try:
        cred = cred_ptr.contents
        size = int(cred.CredentialBlobSize)
        if size <= 0 or not cred.CredentialBlob:
            return None
        raw = bytes(ctypes.string_at(cred.CredentialBlob, size))
        return decode_wincred_blob(raw)
    finally:
        _advapi32.CredFree(cred_ptr)


def delete_win_credential(target=ACTIVE_TARGET):
    """Delete an entry from Windows Generic Credential Manager (idempotent if absent)."""
    if not IS_WINDOWS:
        return True
    if not _advapi32.CredDeleteW(str(target), CRED_TYPE_GENERIC, 0):
        err = ctypes.get_last_error()
        if err != ERROR_NOT_FOUND:
            raise OSError(err, f'清理 Windows 凭据管理器失败（WinError {err}）')
    return True


def write_win_credential(raw_bytes, target=ACTIVE_TARGET, username=ACTIVE_USERNAME):
    """Write (or delete when raw_bytes is None) Windows Generic Credential Manager entry and verify."""
    if not IS_WINDOWS:
        return False
    if raw_bytes is None:
        return delete_win_credential(target)
    blob = encode_wincred_blob(raw_bytes)
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = _CREDENTIAL()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = str(target)
    cred.Comment = None
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.AttributeCount = 0
    cred.Attributes = None
    cred.TargetAlias = None
    cred.UserName = str(username)
    if not _advapi32.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise OSError(err, f'写入 Windows 凭据管理器失败（WinError {err}）')
    verify = read_win_credential(target)
    if verify is None:
        raise OSError(0, '写入 Windows 凭据管理器后回读校验失败')
    return True


def sync_windows_profile_files(config_dir, email=None, clear_scope=True, home=None, uid=None):
    """Clear Antigravity credential-user-scope (Windows & Linux) and sync onboarding lastLoginUsername."""
    scope_candidates = []
    base = Path(config_dir) if config_dir else None
    if base and base.is_dir() and not base.is_symlink():
        scope_candidates.append(base / 'credential-user-scope')
    if home:
        home_path = Path(home)
        if home_path.is_dir() and not home_path.is_symlink():
            linux_scope_dir = home_path / '.config' / 'antigravity'
            if linux_scope_dir.is_dir() and not linux_scope_dir.is_symlink():
                scope_candidates.append(linux_scope_dir / 'credential-user-scope')
    if clear_scope:
        seen_scopes = set()
        for scope in scope_candidates:
            try:
                key = str(scope.resolve()).lower() if IS_WINDOWS else str(scope.resolve())
            except OSError:
                key = str(scope)
            if key in seen_scopes:
                continue
            seen_scopes.add(key)
            if scope.exists() and not scope.is_symlink() and scope.is_file():
                try:
                    unlink_with_retry(scope)
                except OSError:
                    pass
    if not base or not base.is_dir() or base.is_symlink():
        return
    storage = base / 'app_storage.json'
    if storage.exists() and not storage.is_symlink() and storage.is_file():
        try:
            raw = storage.read_text(encoding='utf-8-sig')
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                return
            changed = False
            clean_email = str(email or '').strip()
            if clean_email == '未登录':
                clean_email = ''
            if clean_email:
                if obj.get('agy.onboarding.lastLoginUsername') != clean_email:
                    obj['agy.onboarding.lastLoginUsername'] = clean_email
                    changed = True
                if 'jetski.onboarding.lastLoginUsername' in obj and obj['jetski.onboarding.lastLoginUsername'] != clean_email:
                    obj['jetski.onboarding.lastLoginUsername'] = clean_email
                    changed = True
            else:
                for key in ('agy.onboarding.lastLoginUsername', 'jetski.onboarding.lastLoginUsername'):
                    if key in obj:
                        obj.pop(key, None)
                        changed = True
            if changed:
                payload = json.dumps(obj, ensure_ascii=False, indent=2).encode('utf-8')
                atomic_write_bytes(storage, payload, mode=0o600, uid=uid)
        except (OSError, ValueError):
            pass


sync_profile_files = sync_windows_profile_files
