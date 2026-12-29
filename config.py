import hashlib
import hmac
import json
import os
import secrets
import sys
import platform
from pathlib import Path

from platform_support.fs import atomic_write_bytes, ensure_private_dir
from platform_support.paths import default_antigravity_bin, default_data_dir

IS_WINDOWS = sys.platform == 'win32'
IS_FROZEN = bool(getattr(sys, 'frozen', False))
SUITE_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, '_MEIPASS', SUITE_DIR)).resolve()
DATA_DIR = default_data_dir(SUITE_DIR)
PROFILES_DIR = DATA_DIR / 'profiles'
CONFIG_FILE = DATA_DIR / 'config.json'

def atomic_json(path, value, uid=None):
    payload = json.dumps(value, ensure_ascii=False, indent=2).encode('utf-8')
    atomic_write_bytes(path, payload, mode=0o600, uid=uid)

def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), 300000).hex()
    return 'pbkdf2_sha256$300000$' + salt + '$' + digest

def check_password(password, stored):
    try:
        alg, rounds, salt, expected = stored.split('$')
        if alg != 'pbkdf2_sha256' or not 100000 <= int(rounds) <= 1000000: return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), int(rounds)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, AttributeError): return False

def generate_secure_password(length=20):
    return secrets.token_urlsafe(length)[:length]

def default_config(data_dir=None):
    data_dir = Path(data_dir).resolve() if data_dir is not None else DATA_DIR
    artifact='linux-arm' if platform.machine().lower() in ('aarch64','arm64') else 'linux-x64'
    existing=default_antigravity_bin()
    return dict(listen_host='127.0.0.1', listen_port=18888, auth_user='admin',
               auth_password_hash='', session_secret=secrets.token_hex(32),
               mfa_enabled=False,mfa_secret='',mfa_recovery_hashes=[],mfa_last_counter=-1,
               active_profile_id=None,
               antigravity_bin=existing, display_num='' if IS_WINDOWS else ':99',
               runtime_home=str(data_dir / 'runtime-home'), profiles_dir=str(data_dir / 'profiles'),
               backend_scheme='https', backend_verify_tls=False, trusted_proxy=False,
               local_mode=IS_WINDOWS, enforce_managed_launch=IS_WINDOWS, overlay_enabled=IS_WINDOWS,
               cookie_secure='auto',
               external_link_policy='smart',
               external_link_allowlist=[],
               core_deb_url='https://storage.googleapis.com/antigravity-public/antigravity-hub/2.29.0-5723181030440960/'+artifact+'/Antigravity.deb')

def resolve_data_dir(data_dir=None):
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve()
    env = os.environ.get('ANTIGRAVITY_SUITE_DATA', '').strip()
    if env:
        return Path(env).expanduser().resolve()
    return DATA_DIR

def _safe_print(message):
    stream = sys.stdout
    if stream is None:
        return
    try:
        print(message)
    except UnicodeEncodeError:
        encoding = getattr(stream, 'encoding', None) or 'utf-8'
        print(message.encode(encoding, errors='replace').decode(encoding, errors='replace'))

def load_config(data_dir=None):
    target_dir = resolve_data_dir(data_dir)
    config_file = target_dir / 'config.json'
    ensure_private_dir(target_dir, mode=0o700)
    cfg = default_config(target_dir)
    if config_file.exists():
        with config_file.open(encoding='utf-8') as f: saved = json.load(f)
        cfg.update(saved)
        if 'profiles_dir' not in saved and (SUITE_DIR / 'profiles').is_dir():
            cfg['profiles_dir'] = str(SUITE_DIR / 'profiles')
    cfg.setdefault('data_dir', str(target_dir))
    cfg.pop('default_profile_id', None)
    old_password = cfg.pop('auth_pass', '')
    if cfg.get('mfa_enabled') and not cfg.get('mfa_secret'):raise ValueError('验证器配置损坏：缺少密钥，请恢复私有备份')
    if not cfg['auth_password_hash']:
        password = old_password or generate_secure_password()
        cfg['auth_password_hash'] = hash_password(password)
        if not old_password:
            path = target_dir / 'initial-credentials.txt'
            atomic_json(path, {'username':cfg['auth_user'], 'password':password})
            _safe_print('首次管理员凭据已写入 ' + str(path) + '（权限 600）')
    if not 1 <= int(cfg['listen_port']) <= 65535: raise ValueError('监听端口必须在 1–65535 范围内')
    save_config(cfg, target_dir)
    return cfg

def save_config(cfg, data_dir=None):
    target_dir = resolve_data_dir(data_dir if data_dir is not None else cfg.get('data_dir'))
    atomic_json(target_dir / 'config.json', cfg)
