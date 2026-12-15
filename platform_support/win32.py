"""Windows runtime helpers: PE validation, psutil process tree, WM_CLOSE, TUN & WinCred."""
import ctypes
import os
import platform
import shutil
import struct
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from platform_support.fs import ensure_private_dir
from platform_support.paths import default_config_dir, windows_binary_candidates

IS_WINDOWS = sys.platform == 'win32'

TUN_INTERFACE_KEYWORDS = (
    'wintun', 'clash', 'mihomo', 'meta', 'sing-tun', 'singbox',
    'nekoray', 'v2ray', 'tun', 'tailscale', 'wireguard', 'utun',
)


def validate_pe_binary(path):
    """Validate a Windows PE executable and verify its Antigravity resources."""
    target = Path(path)
    report = dict(path=str(target), usable=False, reason='没有可执行的反重力本体')
    if not target.is_file():
        return report
    resolved = target.resolve()
    report['path'] = str(resolved)
    if not (resolved.parent / 'resources' / 'app.asar').is_file():
        report['reason'] = '缺少本体资源文件'
        return report
    try:
        with resolved.open('rb') as stream:
            dos = stream.read(64)
            if len(dos) < 64 or dos[:2] != b'MZ':
                report['reason'] = '本体不是有效的 Windows 可执行文件'
                return report
            pe_offset = struct.unpack('<I', dos[60:64])[0]
            if pe_offset > 16 * 1024 * 1024:
                report['reason'] = '本体 PE 文件头无效'
                return report
            stream.seek(pe_offset)
            pe_header = stream.read(6)
            if len(pe_header) < 6 or pe_header[:4] != b'PE\x00\x00':
                report['reason'] = '本体不是有效的 Windows 可执行文件'
                return report
            machine = struct.unpack('<H', pe_header[4:6])[0]
            expected = {'amd64': 0x8664, 'x86_64': 0x8664, 'arm64': 0xAA64, 'aarch64': 0xAA64}.get(
                platform.machine().lower()
            )
            if expected is not None and machine != expected:
                report['reason'] = '本体架构与当前系统不匹配'
                return report
        report.update(usable=True, reason='发现可用的 Windows 反重力本体及资源文件')
    except OSError:
        report['reason'] = '无法验证本体可用性'
    return report


def _psutil():
    try:
        import psutil
        return psutil
    except ImportError:
        return None


def is_antigravity_main_process(exe_name, cmdline):
    """Identify the main Electron Antigravity.exe process, excluding helper & 2.40 sidecar_sdk."""
    if exe_name.lower() not in ('antigravity.exe', 'antigravity'):
        return False
    joined = ' '.join(cmdline or [])
    lower = joined.lower()
    if '--type=' in lower:
        return False
    # Antigravity 2.40+ launches an ELECTRON_RUN_AS_NODE sidecar with --import=...sidecar_sdk/register_loader.js
    if '--import=' in lower or 'sidecar_sdk' in lower or 'register_loader.js' in lower:
        return False
    return True


def _proc_to_info(proc):
    try:
        exe = proc.exe()
        if not exe:
            return None
        cmdline = proc.cmdline() or [exe]
        try:
            env = proc.environ() or {}
        except Exception:
            env = {}
        if 'HOME' not in env and env.get('USERPROFILE'):
            env['HOME'] = env['USERPROFILE']
        elif 'HOME' not in env:
            env['HOME'] = str(Path.home())
        return dict(
            pid=proc.pid,
            ppid=proc.ppid() or 0,
            start_time=f'{proc.create_time():.6f}',
            state=proc.status() if hasattr(proc, 'status') else 'running',
            uid=0,
            executable=str(Path(exe).resolve()),
            args=cmdline,
            raw='\0'.join(cmdline),
            env=env,
        )
    except Exception:
        return None


def win_process_info(pid):
    psutil = _psutil()
    if psutil is None:
        return None
    try:
        return _proc_to_info(psutil.Process(int(pid)))
    except Exception:
        return None


def win_engine_processes():
    psutil = _psutil()
    if psutil is None:
        return []
    result = []
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            name = (proc.info.get('name') or '').lower()
            if name not in ('antigravity.exe', 'antigravity'):
                continue
            info = _proc_to_info(proc)
            if info and is_antigravity_main_process(Path(info['executable']).name, info['args']):
                result.append(info)
        except Exception:
            continue
    return result


def win_config_dir_for(item):
    args = item.get('args') or []
    for index, arg in enumerate(args):
        if arg.startswith('--user-data-dir='):
            return Path(arg.split('=', 1)[1]).resolve()
        if arg == '--user-data-dir' and index + 1 < len(args):
            return Path(args[index + 1]).resolve()
    env = item.get('env') or {}
    if env.get('APPDATA'):
        return (Path(env['APPDATA']) / 'Antigravity').resolve()
    home = Path(env.get('USERPROFILE') or env.get('HOME') or str(Path.home()))
    return default_config_dir(home).resolve()


def win_descendants(pid):
    psutil = _psutil()
    if psutil is None:
        return []
    try:
        root = psutil.Process(int(pid))
        children = root.children(recursive=True)
    except Exception:
        return []
    result = []
    for child in children:
        info = _proc_to_info(child)
        if info:
            result.append(info)
    return result


def win_process_ports(pid):
    psutil = _psutil()
    if psutil is None:
        return set()
    ports = set()
    try:
        root = psutil.Process(int(pid))
        procs = [root] + root.children(recursive=True)
    except Exception:
        return ports
    for proc in procs:
        try:
            conns = proc.net_connections(kind='tcp') if hasattr(proc, 'net_connections') else proc.connections(kind='tcp')
            for conn in conns:
                if getattr(conn, 'status', '') == psutil.CONN_LISTEN and conn.laddr:
                    ports.add(int(conn.laddr.port))
        except Exception:
            continue
    return ports


def win_process_csrf_token(pid):
    candidates = win_descendants(pid)
    root = win_process_info(pid)
    if root:
        candidates.append(root)
    candidates.sort(key=lambda item: 'language_server' not in Path(item['executable']).name.lower())
    for info in candidates:
        token = (info.get('env') or {}).get('ANTIGRAVITY_SERVER_CSRF_TOKEN')
        if token:
            return token
        args = info.get('args') or []
        for idx, arg in enumerate(args):
            if arg.startswith('--csrf_token=') and arg.split('=', 1)[1]:
                return arg.split('=', 1)[1]
            if arg == '--csrf_token' and idx + 1 < len(args) and args[idx + 1]:
                return args[idx + 1]
    return None


def focus_process_window(pid):
    """Bring the visible top-level window of pid (or its descendants) to the foreground on Windows."""
    if not IS_WINDOWS or not pid:
        return False
    target_pids = {int(pid)}
    try:
        for desc in win_descendants(pid):
            if desc.get('pid'):
                target_pids.add(int(desc['pid']))
    except Exception:
        pass
    try:
        user32 = ctypes.windll.user32
        SW_RESTORE = 9
        focused = False
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd, _lparam):
            nonlocal focused
            win_pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value in target_pids and user32.IsWindowVisible(hwnd):
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
                focused = True
                return False
            return True

        user32.EnumWindows(WNDENUMPROC(callback), 0)
        return focused
    except Exception:
        return False


def focus_window_by_title(title_substring):
    """Find a visible top-level Windows window containing title_substring and focus it."""
    if not IS_WINDOWS or not title_substring:
        return False
    needle = str(title_substring).lower()
    try:
        user32 = ctypes.windll.user32
        SW_RESTORE = 9
        focused = False
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd, _lparam):
            nonlocal focused
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if needle in buf.value.lower():
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
                focused = True
                return False
            return True

        user32.EnumWindows(WNDENUMPROC(callback), 0)
        return focused
    except Exception:
        return False


def find_app_mode_browser(candidates=None):
    """Locate Microsoft Edge or Google Chrome on Windows for standalone --app= desktop windows."""
    if candidates is not None:
        search = [Path(p) for p in candidates]
    else:
        search = []
        for env_key in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA'):
            root = os.environ.get(env_key)
            if root:
                search.append(Path(root) / 'Microsoft' / 'Edge' / 'Application' / 'msedge.exe')
        for env_key in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
            root = os.environ.get(env_key)
            if root:
                search.append(Path(root) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe')
    for candidate in search:
        try:
            if candidate.is_file():
                return str(candidate.resolve())
        except OSError:
            continue
    for exe in ('msedge', 'chrome'):
        found = shutil.which(exe)
        if found:
            return found
    return None


def build_portal_window_command(url, data_dir=None, browser_exe=None):
    """Build command to open the Control Center in a chromeless standalone desktop window."""
    browser = browser_exe or find_app_mode_browser()
    if not browser:
        return None
    cmd = [
        str(browser),
        f'--app={url}',
        '--no-first-run',
        '--no-default-browser-check',
        '--disable-default-apps',
        '--window-size=1260,840',
    ]
    if data_dir is not None:
        profile_dir = Path(data_dir).expanduser().resolve() / 'portal-window'
        try:
            ensure_private_dir(profile_dir)
            first_run = profile_dir / 'First Run'
            if not first_run.exists():
                first_run.write_text('', encoding='utf-8')
            cmd.append(f'--user-data-dir={profile_dir}')
        except OSError:
            pass
    return cmd


def open_portal_window(url, data_dir=None, title_hint='Antigravity 控制管理中心', prefer_app_window=True):
    """Open the Control Center as a standalone desktop window on Windows, falling back to browser."""
    if IS_WINDOWS and prefer_app_window:
        if title_hint and focus_window_by_title(title_hint):
            return 'focused'
        cmd = build_portal_window_command(url, data_dir=data_dir)
        if cmd:
            try:
                flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                subprocess.Popen(cmd, creationflags=flags, close_fds=True)
                return 'app_window'
            except OSError:
                pass
    webbrowser.open(url)
    return 'browser'


def is_windows_admin():
    """Return True if the current Windows process holds elevated Administrator privileges."""
    if not IS_WINDOWS:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def show_windows_message(title, message, kind='info', yes_no=False):
    """Display a native Win32 MessageBoxW dialog (safe no-op on non-Windows)."""
    if not IS_WINDOWS:
        return False
    try:
        MB_OK = 0x00000000
        MB_YESNO = 0x00000004
        MB_ICONERROR = 0x00000010
        MB_ICONWARNING = 0x00000030
        MB_ICONINFO = 0x00000040
        MB_SETFOREGROUND = 0x00010000
        MB_TOPMOST = 0x00040000
        IDYES = 6
        IDOK = 1
        icon = {'error': MB_ICONERROR, 'warning': MB_ICONWARNING}.get(kind, MB_ICONINFO)
        buttons = MB_YESNO if yes_no else MB_OK
        result = ctypes.windll.user32.MessageBoxW(
            None, str(message), str(title), buttons | icon | MB_SETFOREGROUND | MB_TOPMOST
        )
        return result == (IDYES if yes_no else IDOK)
    except Exception:
        return False


def check_dir_accessible(path):
    """Return True if path does not exist yet or is readable & writable by the current user."""
    target = Path(path)
    try:
        if not target.exists():
            return True
    except PermissionError:
        return False
    except OSError:
        return False
    try:
        list(target.iterdir())
        probe = target / f'.ag-access-probe-{os.getpid()}'
        probe.write_bytes(b'ok')
        probe.unlink(missing_ok=True)
        return True
    except PermissionError:
        return False
    except OSError:
        return False


def _current_windows_account():
    user = os.environ.get('USERNAME', '').strip()
    domain = os.environ.get('USERDOMAIN', '').strip()
    if domain and user:
        return f'{domain}\\{user}'
    return user


def repair_windows_dir_permissions(path, owner=None):
    """Reset broken Windows protected DACLs (e.g. from legacy v0.11.0 admin install) on a data directory."""
    if not IS_WINDOWS:
        return True
    target = Path(path).expanduser().resolve()
    if not target.exists():
        return True
    kwargs = dict(capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)
    if hasattr(subprocess, 'CREATE_NO_WINDOW'):
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
    target_str = str(target)
    account = (owner or _current_windows_account() or '').strip()

    # Restore inherited per-user ACLs (fixes Python 3.11.9+ mode=0o700 D:P lockout).
    r_reset = subprocess.run(['icacls', target_str, '/reset', '/T', '/C', '/Q'], **kwargs)
    if r_reset.returncode != 0:
        # Take ownership first if current elevated token is not yet owner, then retry reset.
        subprocess.run(['takeown', '/F', target_str, '/R', '/D', 'Y'], **kwargs)
        subprocess.run(['icacls', target_str, '/reset', '/T', '/C', '/Q'], **kwargs)
    if account:
        subprocess.run(['icacls', target_str, '/grant', f'{account}:(OI)(CI)F', '/T', '/C', '/Q'], **kwargs)
    return check_dir_accessible(target)


def elevate_repair_permissions(target_dir, exe_path=None, script_path=None, owner=None, wait_timeout=15.0):
    """Trigger a one-time UAC elevation to repair locked data directory ACLs and wait until accessible."""
    if not IS_WINDOWS:
        return False
    target = str(Path(target_dir).expanduser().resolve())
    account = (owner or _current_windows_account() or '').strip()
    is_frozen = bool(getattr(sys, 'frozen', False))
    executable = str(Path(exe_path or sys.executable).resolve())
    args = []
    if not is_frozen and script_path:
        args.append(f'"{Path(script_path).resolve()}"')
    args.extend(['--repair-permissions', '--data-dir', f'"{target}"'])
    if account:
        args.extend(['--owner', f'"{account}"'])
    params = ' '.join(args)
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(None, 'runas', executable, params, None, 0)
    except Exception:
        return False
    if rc <= 32:
        return False
    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if check_dir_accessible(target):
            return True
        time.sleep(0.25)
    return check_dir_accessible(target)


def is_process_using_proxy(info, expected_proxy_url=None):
    """Check whether an observed Antigravity process was launched with the expected proxy bridge."""
    if not info:
        return False
    observed = None
    for arg in info.get('args') or []:
        if arg.startswith('--proxy-server='):
            observed = arg.split('=', 1)[1].strip()
            break
    if not observed:
        env = info.get('env') or {}
        observed = (env.get('https_proxy') or env.get('HTTPS_PROXY') or '').strip() or None
    if expected_proxy_url:
        return observed == expected_proxy_url
    return bool(observed)


def _send_wm_close(pid):
    """Send WM_CLOSE to top-level windows belonging to pid for clean Electron/SQLite shutdown."""
    if not IS_WINDOWS:
        return False
    try:
        user32 = ctypes.windll.user32
        WM_CLOSE = 0x0010
        sent = False
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd, _lparam):
            nonlocal sent
            win_pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value == pid and user32.IsWindowVisible(hwnd):
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                sent = True
            return True

        user32.EnumWindows(WNDENUMPROC(callback), 0)
        return sent
    except Exception:
        return False


def wait_lockfile_released(config_dir, timeout=4.0):
    """Wait briefly until Chromium's lockfile is no longer held by a dying process."""
    if not config_dir:
        return
    lockfile = Path(config_dir) / 'lockfile'
    deadline = time.monotonic() + timeout
    while lockfile.exists() and time.monotonic() < deadline:
        try:
            with lockfile.open('r+b'):
                return
        except OSError:
            time.sleep(0.1)


def win_stop_process(process, grace_period=6, config_dir=None):
    """Gracefully stop a Windows Antigravity process tree (WM_CLOSE -> terminate -> kill)."""
    if process is None or process.poll() is not None:
        return
    psutil = _psutil()
    pid = process.pid
    if psutil is None:
        try:
            process.terminate()
            process.wait(timeout=grace_period)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        return
    try:
        root = psutil.Process(pid)
        expected_ct = root.create_time()
        descendants = root.children(recursive=True)
    except Exception:
        return

    # 1. Ask GUI windows to close cleanly so SQLite WAL flushes.
    _send_wm_close(pid)
    deadline = time.monotonic() + min(grace_period, 4.0)
    while time.monotonic() < deadline:
        if not root.is_running():
            break
        try:
            if abs(root.create_time() - expected_ct) > 0.01:
                break
        except Exception:
            break
        time.sleep(0.15)

    # 2. Terminate root and any remaining descendants (including sidecar_sdk & language_server.exe).
    all_procs = []
    for p in [root] + list(reversed(descendants)):
        try:
            if p.is_running():
                p.terminate()
                all_procs.append(p)
        except Exception:
            continue
    if all_procs:
        _, alive = psutil.wait_procs(all_procs, timeout=max(2.0, grace_period - 2.0))
        for p in alive:
            try:
                p.kill()
            except Exception:
                continue
        if alive:
            psutil.wait_procs(alive, timeout=2.0)

    if config_dir:
        wait_lockfile_released(config_dir)


def win_stop_cli(binary_path=None):
    """Stop running agy.exe CLI processes owned by the current user."""
    psutil = _psutil()
    if psutil is None:
        return 0
    target = Path(binary_path).resolve() if binary_path else None
    matched = []
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            name = (proc.info.get('name') or '').lower()
            if name != 'agy.exe':
                continue
            if target is not None:
                exe = proc.exe()
                if not exe or Path(exe).resolve() != target:
                    continue
            matched.append(proc)
        except Exception:
            continue
    for proc in matched:
        try:
            proc.terminate()
        except Exception:
            continue
    if matched:
        _, alive = psutil.wait_procs(matched, timeout=4.0)
        for proc in alive:
            try:
                proc.kill()
            except Exception:
                continue
        if alive:
            psutil.wait_procs(alive, timeout=2.0)
    return len(matched)


def win_memory_info():
    psutil = _psutil()
    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            sm = psutil.swap_memory()
            return dict(
                mem_total='%dMB' % (vm.total // (1024 * 1024)),
                mem_used='%dMB' % (vm.used // (1024 * 1024)),
                swap_total='%dMB' % (sm.total // (1024 * 1024)),
                swap_used='%dMB' % (sm.used // (1024 * 1024)),
            )
        except Exception:
            pass
    if IS_WINDOWS:
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ('dwLength', ctypes.c_ulong),
                    ('dwMemoryLoad', ctypes.c_ulong),
                    ('ullTotalPhys', ctypes.c_ulonglong),
                    ('ullAvailPhys', ctypes.c_ulonglong),
                    ('ullTotalPageFile', ctypes.c_ulonglong),
                    ('ullAvailPageFile', ctypes.c_ulonglong),
                    ('ullTotalVirtual', ctypes.c_ulonglong),
                    ('ullAvailVirtual', ctypes.c_ulonglong),
                    ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
                ]
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(stat)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_mb = stat.ullTotalPhys // (1024 * 1024)
                used_mb = (stat.ullTotalPhys - stat.ullAvailPhys) // (1024 * 1024)
                swap_total = max(0, (stat.ullTotalPageFile - stat.ullTotalPhys) // (1024 * 1024))
                swap_used = max(0, ((stat.ullTotalPageFile - stat.ullAvailPageFile) - (stat.ullTotalPhys - stat.ullAvailPhys)) // (1024 * 1024))
                return dict(
                    mem_total='%dMB' % total_mb,
                    mem_used='%dMB' % used_mb,
                    swap_total='%dMB' % swap_total,
                    swap_used='%dMB' % swap_used,
                )
        except Exception:
            pass
    return {}


def detect_tun_interfaces():
    """Return active TUN/VPN virtual adapter names when detectable."""
    psutil = _psutil()
    if psutil is None:
        return []
    found = []
    try:
        stats = psutil.net_if_stats()
        for name, info in stats.items():
            if not info.isup:
                continue
            low = name.lower()
            if any(keyword in low for keyword in TUN_INTERFACE_KEYWORDS):
                found.append(name)
    except Exception:
        return []
    return sorted(found)


def win_discover(cfg, home_candidates=None, binary_candidates=None):
    """Windows-native Antigravity installation and user profile discovery."""
    engines = win_engine_processes()
    data = Path(cfg.get('data_dir', Path(cfg['runtime_home']).parent)).resolve()
    managed = Path(cfg.get('core_directory', data / 'core')).resolve()
    candidates = [Path(p['executable']) for p in engines]
    if binary_candidates is not None:
        candidates += [Path(p) for p in binary_candidates]
    else:
        candidates.append(Path(cfg['antigravity_bin']))
        candidates += windows_binary_candidates()

    reports = []
    seen = set()
    for path in candidates:
        try:
            key = str(path.resolve()).lower()
        except OSError:
            key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        reports.append(validate_pe_binary(path))

    usable = [r for r in reports if r['usable']]
    cfg_bin_key = str(Path(cfg['antigravity_bin']).resolve()).lower()
    usable.sort(key=lambda r: (Path(r['path']).is_relative_to(managed), r['path'].lower() != cfg_bin_key))
    selected = usable[0]['path'] if usable else None

    homes = []
    for proc in engines:
        env = proc.get('env') or {}
        proc_home = Path(env.get('USERPROFILE') or env.get('HOME') or str(Path.home()))
        homes.append((proc_home, win_config_dir_for(proc), proc))

    defaults = [Path(p) for p in home_candidates] if home_candidates is not None else [Path.home()]
    for home in defaults:
        homes.append((home, default_config_dir(home), None))

    results = []
    seen_homes = set()
    for home, config_dir, proc in homes:
        home_r = home.resolve()
        config_r = config_dir.resolve()
        key = (str(home_r).lower(), str(config_r).lower())
        if key in seen_homes or home_r.is_relative_to(data) or config_r.is_relative_to(data):
            continue
        seen_homes.add(key)
        token = home_r / '.gemini' / 'jetski-standalone-oauth-token'
        if not home_r.is_dir() or not (config_r.is_dir() or token.is_file()):
            continue
        binary = proc['executable'] if proc and any(r['path'].lower() == proc['executable'].lower() and r['usable'] for r in reports) else selected
        results.append(dict(
            home=str(home_r),
            config_dir=str(config_r),
            uid=0,
            binary=binary,
            display='',
            session_env={},
            available=bool(binary),
            pid=proc['pid'] if proc else None,
        ))
    return dict(binary=selected, installations=reports, configurations=results)


def set_windows_autostart(enabled, command=None, value_name='AntigravitySuite'):
    """Enable or disable per-user Windows startup in HKCU Run (no UAC needed)."""
    if not IS_WINDOWS:
        raise RuntimeError('仅支持 Windows 系统')
    import winreg
    key_path = r'Software\Microsoft\Windows\CurrentVersion\Run'
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            if not command:
                raise ValueError('缺少自启动命令')
            winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, value_name)
            except FileNotFoundError:
                pass
    return enabled


def get_windows_autostart(value_name='AntigravitySuite'):
    if not IS_WINDOWS:
        return False
    import winreg
    key_path = r'Software\Microsoft\Windows\CurrentVersion\Run'
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, value_name)
            return bool(value)
    except OSError:
        return False
