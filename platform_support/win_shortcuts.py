"""Reversible takeover of Windows Desktop / Start Menu Antigravity shortcuts (no UAC)."""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from config import atomic_json

BACKUP_FILENAME = 'windows-shortcut-backups.json'
MANAGED_MARKER = '--launch-antigravity'


def shortcut_search_dirs():
    """Return current-user Desktop and Start Menu directories (never touches ProgramData)."""
    dirs = []
    home = Path.home()
    candidates = [
        home / 'Desktop',
        home / 'OneDrive' / 'Desktop',
        Path(os.environ['APPDATA']) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'
        if os.environ.get('APPDATA')
        else home / 'AppData' / 'Roaming' / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs',
    ]
    seen = set()
    for folder in candidates:
        try:
            resolved = folder.resolve()
        except OSError:
            continue
        key = str(resolved).lower()
        if key not in seen and resolved.is_dir():
            seen.add(key)
            dirs.append(resolved)
    return dirs


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _run_powershell(script, stdin_text=None, timeout=20):
    if sys.platform != 'win32':
        raise RuntimeError('仅支持 Windows 系统操作快捷方式')
    kwargs = dict(capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout)
    if stdin_text is not None:
        kwargs['input'] = stdin_text
    if hasattr(subprocess, 'CREATE_NO_WINDOW'):
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
    result = subprocess.run(
        ['powershell', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', script],
        **kwargs,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or 'PowerShell 操作快捷方式失败')
    return result.stdout.strip()


def read_shortcuts_batch(lnk_paths):
    """Read metadata for many Windows .lnk files in ONE PowerShell invocation (~0.3s vs minutes)."""
    paths = [str(Path(p).resolve()) for p in lnk_paths]
    if not paths:
        return {}
    script = (
        '[Console]::InputEncoding=[System.Text.UTF8Encoding]::new($false);'
        '[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);'
        '$raw=[Console]::In.ReadToEnd();'
        '$paths=ConvertFrom-Json $raw;'
        'if ($paths -is [string]) { $paths = @($paths) };'
        '$ws=New-Object -ComObject WScript.Shell;'
        '$out=@{};'
        'foreach ($p in $paths) {'
        '  try {'
        '    $s=$ws.CreateShortcut($p);'
        '    $out[$p]=@{target_path=$s.TargetPath;arguments=$s.Arguments;'
        '      working_directory=$s.WorkingDirectory;icon_location=$s.IconLocation;description=$s.Description};'
        '  } catch {}'
        '};'
        '$out | ConvertTo-Json -Compress -Depth 4'
    )
    output = _run_powershell(script, stdin_text=json.dumps(paths, ensure_ascii=False), timeout=25)
    parsed = json.loads(output) if output else {}
    if not isinstance(parsed, dict):
        return {}
    result = {}
    for key, data in parsed.items():
        if not isinstance(data, dict):
            continue
        result[key.lower()] = {
            'target_path': str(data.get('target_path') or ''),
            'arguments': str(data.get('arguments') or ''),
            'working_directory': str(data.get('working_directory') or ''),
            'icon_location': str(data.get('icon_location') or ''),
            'description': str(data.get('description') or ''),
        }
    return result


def read_shortcut(lnk_path):
    """Read a Windows .lnk shortcut metadata dict via WScript.Shell."""
    script = (
        '$s=(New-Object -ComObject WScript.Shell).CreateShortcut(' + _ps_quote(Path(lnk_path).resolve()) + ');'
        '@{target_path=$s.TargetPath;arguments=$s.Arguments;working_directory=$s.WorkingDirectory;'
        'icon_location=$s.IconLocation;description=$s.Description} | ConvertTo-Json -Compress'
    )
    output = _run_powershell(script)
    data = json.loads(output) if output else {}
    return {
        'target_path': str(data.get('target_path') or ''),
        'arguments': str(data.get('arguments') or ''),
        'working_directory': str(data.get('working_directory') or ''),
        'icon_location': str(data.get('icon_location') or ''),
        'description': str(data.get('description') or ''),
    }


def write_shortcut(lnk_path, target_path, arguments='', working_directory='', icon_location='', description=''):
    """Create or update a Windows .lnk shortcut via WScript.Shell."""
    script = (
        '$s=(New-Object -ComObject WScript.Shell).CreateShortcut(' + _ps_quote(Path(lnk_path)) + ');'
        '$s.TargetPath=' + _ps_quote(target_path) + ';'
        '$s.Arguments=' + _ps_quote(arguments) + ';'
        '$s.WorkingDirectory=' + _ps_quote(working_directory) + ';'
        + ('$s.IconLocation=' + _ps_quote(icon_location) + ';' if icon_location else '')
        + ('$s.Description=' + _ps_quote(description) + ';' if description else '')
        + '$s.Save()'
    )
    _run_powershell(script)


def _iter_lnk_files(search_dirs):
    found = []
    for base in search_dirs:
        base = Path(base)
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            if entry.is_file() and entry.suffix.lower() == '.lnk':
                found.append(entry)
            elif entry.is_dir() and not entry.is_symlink():
                try:
                    for sub in entry.iterdir():
                        if sub.is_file() and sub.suffix.lower() == '.lnk':
                            found.append(sub)
                except OSError:
                    continue
    return found


def _basename_lower(raw_path):
    text = (raw_path or '').strip().replace('\\', '/').rstrip('/')
    return text.rsplit('/', 1)[-1].lower() if text else ''


def _is_antigravity_shortcut(meta, antigravity_bin=None):
    target = (meta.get('target_path') or '').strip()
    args = (meta.get('arguments') or '').strip()
    target_name = _basename_lower(target)
    if MANAGED_MARKER in args and ('windows_app.py' in args.lower() or target_name == 'antigravitysuite.exe'):
        return True
    if not target:
        return False
    if target_name == 'antigravity.exe':
        return True
    if antigravity_bin:
        try:
            if Path(target).resolve() == Path(antigravity_bin).resolve():
                return True
        except OSError:
            pass
    return False


def _launcher_python(python_exe=None, frozen=None):
    is_frozen = bool(getattr(sys, 'frozen', False)) if frozen is None else bool(frozen)
    exe = Path(python_exe or sys.executable)
    if is_frozen:
        return str(exe.resolve())
    pythonw = exe.with_name('pythonw.exe')
    return str(pythonw if pythonw.is_file() else exe)


def build_managed_arguments(suite_dir, port=None, data_dir=None, frozen=None):
    is_frozen = bool(getattr(sys, 'frozen', False)) if frozen is None else bool(frozen)
    parts = []
    if not is_frozen:
        script = str((Path(suite_dir) / 'windows_app.py').resolve())
        parts.append(f'"{script}"')
    parts.extend([MANAGED_MARKER, '--no-browser'])
    if port:
        parts.extend(['--port', str(int(port))])
    if data_dir:
        parts.extend(['--data-dir', f'"{Path(data_dir).resolve()}"'])
    return ' '.join(parts)


def load_backups(data_dir):
    path = Path(data_dir) / BACKUP_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_SAFE_SHORTCUT_FLAG_RE = re.compile(r'^--remote-debugging-port=\d{1,5}$')


def preserved_shortcut_args(data_dir):
    """Extract safe compatible flags (e.g. --remote-debugging-port=0) from backed-up shortcuts."""
    if not data_dir:
        return []
    backups = load_backups(data_dir)
    found = []
    seen = set()
    for meta in backups.values():
        raw = str((meta or {}).get('arguments') or '').strip()
        if not raw:
            continue
        try:
            tokens = shlex.split(raw, posix=False)
        except ValueError:
            tokens = raw.split()
        i = 0
        while i < len(tokens):
            tok = tokens[i].strip('"\'')
            if _SAFE_SHORTCUT_FLAG_RE.match(tok):
                if tok not in seen:
                    seen.add(tok)
                    found.append(tok)
            elif tok == '--remote-debugging-port' and i + 1 < len(tokens):
                nxt = tokens[i + 1].strip('"\'')
                if nxt.isdigit() and len(nxt) <= 5:
                    combined = f'--remote-debugging-port={nxt}'
                    if combined not in seen:
                        seen.add(combined)
                        found.append(combined)
                    i += 1
            i += 1
    return found


def find_antigravity_shortcuts(antigravity_bin=None, search_dirs=None, reader=read_shortcut):
    dirs = search_dirs if search_dirs is not None else shortcut_search_dirs()
    lnk_files = _iter_lnk_files(dirs)
    matches = []
    if reader is read_shortcut and sys.platform == 'win32' and len(lnk_files) > 1:
        try:
            batch = read_shortcuts_batch(lnk_files)
            for lnk in lnk_files:
                meta = batch.get(str(lnk.resolve()).lower())
                if meta and _is_antigravity_shortcut(meta, antigravity_bin):
                    matches.append((lnk, meta))
            return matches
        except Exception:
            pass
    for lnk in lnk_files:
        try:
            meta = reader(lnk)
        except Exception:
            continue
        if _is_antigravity_shortcut(meta, antigravity_bin):
            matches.append((lnk, meta))
    return matches


def takeover_shortcuts(
    data_dir,
    suite_dir,
    antigravity_bin,
    python_exe=None,
    port=None,
    custom_data_dir=None,
    search_dirs=None,
    reader=read_shortcut,
    writer=write_shortcut,
):
    """Redirect Desktop / Start Menu Antigravity shortcuts through Antigravity Suite (reversible)."""
    data_dir = Path(data_dir).resolve()
    backups = load_backups(data_dir)
    matches = find_antigravity_shortcuts(antigravity_bin, search_dirs=search_dirs, reader=reader)
    launcher = _launcher_python(python_exe)
    arguments = build_managed_arguments(suite_dir, port=port, data_dir=custom_data_dir)
    icon_target = str(Path(antigravity_bin).resolve()) + ',0' if antigravity_bin and Path(antigravity_bin).is_file() else ''

    updated = []
    for lnk, meta in matches:
        key = str(lnk.resolve())
        target_name = _basename_lower(meta.get('target_path') or '')
        already_managed = MANAGED_MARKER in (meta.get('arguments') or '') and (
            'windows_app.py' in (meta.get('arguments') or '').lower() or target_name == 'antigravitysuite.exe'
        )
        if not already_managed and key not in backups:
            backups[key] = dict(meta, backed_up_at=time.time())
        icon = icon_target or meta.get('icon_location') or (meta.get('target_path') + ',0' if meta.get('target_path') else '')
        writer(
            lnk,
            target_path=launcher,
            arguments=arguments,
            working_directory=str(Path(suite_dir).resolve()),
            icon_location=icon,
            description=meta.get('description') or 'Antigravity (via Antigravity Suite)',
        )
        updated.append(key)

    if backups:
        atomic_json(data_dir / BACKUP_FILENAME, backups)
    return dict(taken_over=bool(updated or backups), count=len(updated), paths=updated)


def restore_shortcuts(data_dir, writer=write_shortcut):
    """Restore all previously backed-up Windows shortcuts back to the official Antigravity target."""
    data_dir = Path(data_dir).resolve()
    backup_path = data_dir / BACKUP_FILENAME
    backups = load_backups(data_dir)
    restored = []
    remaining = {}
    for key, meta in backups.items():
        lnk = Path(key)
        if not lnk.exists():
            continue
        try:
            writer(
                lnk,
                target_path=meta.get('target_path', ''),
                arguments=meta.get('arguments', ''),
                working_directory=meta.get('working_directory', ''),
                icon_location=meta.get('icon_location', ''),
                description=meta.get('description', ''),
            )
            restored.append(key)
        except Exception:
            remaining[key] = meta
    if remaining:
        atomic_json(backup_path, remaining)
    else:
        backup_path.unlink(missing_ok=True)
    return dict(restored=len(restored), paths=restored, remaining=len(remaining))


def shortcut_status(data_dir, antigravity_bin=None, search_dirs=None, reader=read_shortcut):
    backups = load_backups(data_dir)
    matches = find_antigravity_shortcuts(antigravity_bin, search_dirs=search_dirs, reader=reader)
    managed = [
        str(lnk.resolve())
        for lnk, meta in matches
        if MANAGED_MARKER in (meta.get('arguments') or '') and (
            'windows_app.py' in (meta.get('arguments') or '').lower()
            or _basename_lower(meta.get('target_path') or '') == 'antigravitysuite.exe'
        )
    ]
    return dict(
        taken_over=bool(managed),
        managed_count=len(managed),
        discovered_count=len(matches),
        managed_paths=managed,
        backup_count=len(backups),
    )
