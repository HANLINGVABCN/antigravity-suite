"""Cross-platform path defaults for Linux VPS and Windows local deployments."""
import os
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == 'win32'


def default_data_dir(suite_dir):
    env = os.environ.get('ANTIGRAVITY_SUITE_DATA', '').strip()
    if env:
        return Path(env).resolve()
    if IS_WINDOWS:
        appdata = os.environ.get('APPDATA')
        if appdata:
            return (Path(appdata) / 'AntigravitySuite').resolve()
        return (Path.home() / 'AppData' / 'Roaming' / 'AntigravitySuite').resolve()
    return (Path(suite_dir) / 'data').resolve()


def windows_binary_candidates():
    candidates = []
    local_app = os.environ.get('LOCALAPPDATA')
    if local_app:
        candidates.append(Path(local_app) / 'Programs' / 'Antigravity' / 'Antigravity.exe')
        candidates.append(Path(local_app) / 'Antigravity' / 'Antigravity.exe')
    home = Path.home()
    candidates.append(home / 'AppData' / 'Local' / 'Programs' / 'Antigravity' / 'Antigravity.exe')
    for env_key in ('ProgramFiles', 'ProgramFiles(x86)'):
        root = os.environ.get(env_key)
        if root:
            candidates.append(Path(root) / 'Antigravity' / 'Antigravity.exe')
    return candidates


def default_antigravity_bin():
    if IS_WINDOWS:
        for candidate in windows_binary_candidates():
            if candidate.is_file():
                return str(candidate)
        local_app = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
        return str(Path(local_app) / 'Programs' / 'Antigravity' / 'Antigravity.exe')
    if Path('/opt/Antigravity/antigravity').is_file():
        return '/opt/Antigravity/antigravity'
    return '/opt/antigravity/antigravity'


def default_config_dir(home):
    home = Path(home)
    if IS_WINDOWS:
        try:
            if home.resolve() == Path.home().resolve() and os.environ.get('APPDATA'):
                return Path(os.environ['APPDATA']) / 'Antigravity'
        except OSError:
            pass
        return home / 'AppData' / 'Roaming' / 'Antigravity'
    return home / '.config' / 'Antigravity'


def native_control_dir(home):
    # Matches static/native-main.js (path.join(os.homedir(), '.cache', 'antigravity-suite')) on all platforms.
    return Path(home) / '.cache' / 'antigravity-suite'


def default_log_path(home=None):
    base = default_config_dir(home or Path.home())
    return base / 'logs' / 'main.log'


def windows_cli_candidates(home=None):
    candidates = []
    local_app = os.environ.get('LOCALAPPDATA')
    if local_app:
        candidates.append(Path(local_app) / 'agy' / 'bin' / 'agy.exe')
    base = Path(home) if home else Path.home()
    candidates.append(base / 'AppData' / 'Local' / 'agy' / 'bin' / 'agy.exe')
    return candidates
