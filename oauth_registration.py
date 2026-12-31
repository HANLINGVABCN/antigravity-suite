"""Resolve desktop OAuth registration from a user's installed official client."""
import hashlib
import mmap
import os
from functools import lru_cache
from pathlib import Path

# Public application identifiers; no application secrets are distributed here.
DESKTOP_CLIENT_ID = '1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com'
SECRET_FINGERPRINT = '1d2f041093fd95aa8995a038c711d50a7960da09a505381c09a745d6ad0ecc60'
SECRET_LENGTH = 35

# Antigravity v2.43+ UnifiedOAuthConfig client (used when stored token has unified=True).
UNIFIED_CLIENT_ID = '884354919052-36trc1jjb3tguiac32ov6cod268c5blh.apps.googleusercontent.com'
UNIFIED_SECRET_FINGERPRINT = 'a2ddedc84850a9c48b7e01d61700848083bf0e10fb8d6c99c496803e8b48ced0'
UNIFIED_SECRET_LENGTH = 35


@lru_cache(maxsize=8)
def _read_registration(path, size, mtime_ns, client_id=None, secret_fingerprint=None, secret_length=None):
    if not 0 < size < 1024 * 1024 * 1024:
        return None
    cid = DESKTOP_CLIENT_ID if client_id is None else client_id
    fp = SECRET_FINGERPRINT if secret_fingerprint is None else secret_fingerprint
    slen = SECRET_LENGTH if secret_length is None else secret_length
    with Path(path).open('rb') as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
        if data.find(cid.encode()) < 0:
            return None
        offset = 0
        while True:
            offset = data.find(b'GO' + b'CSPX-', offset)
            if offset < 0:
                return None
            candidate = data[offset:offset + slen]
            if hashlib.sha256(candidate).hexdigest() == fp:
                return cid, candidate.decode('ascii')
            offset += 7


def _iter_language_server_binaries(cfg):
    root = Path(cfg.get('antigravity_bin', '/opt/Antigravity/antigravity')).parent
    for name in ['resources/bin/language_server', 'resources/bin/language_server.exe',
                 'resources/bin/language_server_linux_x64', 'resources/bin/language_server_linux_arm']:
        path = root / name
        if path.is_file():
            yield path


def resolve_registration(cfg):
    identifier = cfg.get('oauth_client_id') or os.environ.get('ANTIGRAVITY_OAUTH_CLIENT_ID')
    secret = cfg.get('oauth_client_secret') or os.environ.get('ANTIGRAVITY_OAUTH_CLIENT_SECRET')
    if identifier:
        return identifier, secret
    for path in _iter_language_server_binaries(cfg):
        info = path.stat()
        found = _read_registration(str(path.resolve()), info.st_size, info.st_mtime_ns)
        if found:
            return found
    raise ValueError('未能识别本机官方客户端的授权配置。请安装兼容的 Antigravity 本体、导入已有档案，或填写有权使用的 OAuth 配置。详见 docs/oauth.md')


def resolve_unified_registration(cfg):
    identifier = cfg.get('unified_oauth_client_id') or os.environ.get('ANTIGRAVITY_UNIFIED_OAUTH_CLIENT_ID')
    secret = cfg.get('unified_oauth_client_secret') or os.environ.get('ANTIGRAVITY_UNIFIED_OAUTH_CLIENT_SECRET')
    if identifier:
        return identifier, secret
    for path in _iter_language_server_binaries(cfg):
        info = path.stat()
        found = _read_registration(
            str(path.resolve()), info.st_size, info.st_mtime_ns,
            UNIFIED_CLIENT_ID, UNIFIED_SECRET_FINGERPRINT, UNIFIED_SECRET_LENGTH,
        )
        if found:
            return found
    return resolve_registration(cfg)


def resolve_registration_for_token(cfg, stored):
    if isinstance(stored, dict) and stored.get('unified'):
        return resolve_unified_registration(cfg)
    return resolve_registration(cfg)
