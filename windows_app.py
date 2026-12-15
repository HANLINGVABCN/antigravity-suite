"""Windows / Local desktop entrypoint for Antigravity Suite with tray, overlay & safe launcher."""
import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from aiohttp import web

from config import SUITE_DIR, load_config, resolve_data_dir, save_config
from platform_support.fs import ensure_private_dir
from platform_support.win32 import (
    IS_WINDOWS,
    acquire_single_instance_mutex,
    elevate_repair_permissions,
    find_inaccessible_suite_dirs,
    get_windows_autostart,
    is_windows_admin,
    open_in_default_browser,
    release_single_instance_mutex,
    repair_all_suite_permissions,
    set_windows_autostart,
    show_windows_message,
)
from platform_support.win_shortcuts import restore_shortcuts, shortcut_status, takeover_shortcuts
from server import create_app
from windows_portal_window import PortalWindowController, verify_webview_bundle, webview_available


def base_url(cfg):
    host = cfg.get('listen_host', '127.0.0.1')
    if host in ('0.0.0.0', '::'):
        host = '127.0.0.1'
    if ':' in host and not host.startswith('['):
        host = '[' + host + ']'
    return 'http://%s:%d' % (host, int(cfg.get('listen_port', 18888)))


def portal_url(cfg):
    return base_url(cfg) + '/?portal=1'


def build_autostart_command(port=None, data_dir=None, frozen=None):
    is_frozen = bool(getattr(sys, 'frozen', False)) if frozen is None else bool(frozen)
    python_exe = Path(sys.executable)
    if is_frozen:
        parts = [f'"{python_exe.resolve()}"', '--no-browser']
    else:
        pythonw = python_exe.with_name('pythonw.exe')
        launcher = str(pythonw if pythonw.is_file() else python_exe)
        script = str((SUITE_DIR / 'windows_app.py').resolve())
        parts = [f'"{launcher}"', f'"{script}"', '--no-browser']
    if port:
        parts.extend(['--port', str(int(port))])
    if data_dir:
        parts.extend(['--data-dir', f'"{Path(data_dir).resolve()}"'])
    return ' '.join(parts)


def _loopback_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _api_request(url, method='GET', payload=None, timeout=2.0):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    headers = {'Content-Type': 'application/json'} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _loopback_opener().open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read(1024 * 1024).decode('utf-8'))
    except urllib.error.HTTPError as exc:
        detail = ''
        try:
            body = json.loads(exc.read(65536).decode('utf-8', errors='replace'))
            detail = body.get('error') or ''
        except Exception:
            detail = ''
        raise RuntimeError(detail or f'后台接口返回异常（HTTP {exc.code}）') from exc


def _probe_running_suite(cfg, timeout=1.2):
    """Check whether an Antigravity Suite instance is already serving on the configured port."""
    try:
        status_code, payload = _api_request(base_url(cfg) + '/__suite/api/status', timeout=timeout)
        if status_code == 200 and isinstance(payload, dict) and (
            'suite_version' in payload or 'engine_running' in payload or 'local_mode' in payload
        ):
            return True, payload
    except Exception:
        pass
    return False, None


def _request_window_show(cfg, path='/?portal=1', fallback_browser=True):
    """Ask the running Antigravity Suite instance to show & focus its single native window."""
    try:
        status_code, res = _api_request(
            base_url(cfg) + '/__suite/api/system/window',
            method='POST',
            payload={'action': 'show', 'path': path},
            timeout=2.0,
        )
        if status_code == 200 and isinstance(res, dict) and res.get('handled'):
            return 'native_window'
    except Exception:
        pass
    if fallback_browser:
        return open_in_default_browser(base_url(cfg) + (path or '/?portal=1'))
    return 'none'


class OverlayProcessManager:
    """Runs FloatingOverlay in a managed child process tied strictly to the main app lifecycle."""

    def __init__(self, cfg, data_dir, enabled=True):
        self.cfg = cfg
        self.data_dir = Path(data_dir).expanduser().resolve()
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._proc = None

    def _build_command(self):
        python_exe = Path(sys.executable)
        if getattr(sys, 'frozen', False):
            cmd = [str(python_exe.resolve())]
        else:
            pythonw = python_exe.with_name('pythonw.exe')
            launcher = str(pythonw if pythonw.is_file() else python_exe)
            cmd = [launcher, str((SUITE_DIR / 'windows_app.py').resolve())]
        cmd.extend([
            '--overlay-worker',
            '--port', str(int(self.cfg.get('listen_port', 18888))),
            '--data-dir', str(self.data_dir),
            '--parent-pid', str(os.getpid()),
        ])
        if self.cfg.get('listen_host'):
            cmd.extend(['--host', str(self.cfg['listen_host'])])
        return cmd

    def is_enabled(self):
        with self._lock:
            return self._enabled

    def start(self):
        with self._lock:
            if not self._enabled:
                return
            if self._proc is not None and self._proc.poll() is None:
                return
            try:
                self._proc = subprocess.Popen(self._build_command(), cwd=str(SUITE_DIR))
            except Exception as exc:
                logging.warning('启动悬浮窗子进程失败：%s', exc)
                self._proc = None

    def stop(self):
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        except Exception:
            pass

    def set_enabled(self, enabled):
        with self._lock:
            self._enabled = bool(enabled)
        if self._enabled:
            self.start()
        else:
            self.stop()

    def request_close(self):
        self.stop()


def launch_antigravity_via_suite(cfg, data_dir=None, port=None, wait_timeout=12.0):
    """Ensure Antigravity Suite is running first, then start or focus Antigravity through it."""
    url = base_url(cfg)
    running_suite, st = _probe_running_suite(cfg, timeout=1.2)

    if not running_suite:
        python_exe = Path(sys.executable)
        if getattr(sys, 'frozen', False):
            cmd = [str(python_exe.resolve()), '--no-browser']
        else:
            pythonw = python_exe.with_name('pythonw.exe')
            launcher = str(pythonw if pythonw.is_file() else python_exe)
            cmd = [launcher, str((SUITE_DIR / 'windows_app.py').resolve()), '--no-browser']
        if port:
            cmd.extend(['--port', str(int(port))])
        if data_dir:
            cmd.extend(['--data-dir', str(Path(data_dir).resolve())])
        flags = 0
        if sys.platform == 'win32':
            flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
        subprocess.Popen(cmd, cwd=str(SUITE_DIR), creationflags=flags)

        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            running_suite, st = _probe_running_suite(cfg, timeout=1.0)
            if running_suite:
                break
            time.sleep(0.25)

    if not running_suite or not isinstance(st, dict):
        raise RuntimeError('未能启动 Antigravity Suite 后台服务，请检查端口占用或日志')

    if st.get('engine_running') and st.get('antigravity_ready'):
        _api_request(url + '/__suite/api/system/focus', method='POST', payload={}, timeout=2.0)
        return 'focused'
    if st.get('starting_profile_id') or st.get('busy'):
        return 'starting'

    _api_request(url + '/__suite/api/system/start', method='POST', payload={}, timeout=3.0)
    return 'started'


class LocalServerThread:
    """Runs the aiohttp management server on a background asyncio thread."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.loop = None
        self.app = None
        self.runner = None
        self.ready = threading.Event()
        self.stop_event = None
        self.error = None
        self._thread = None

    @property
    def state(self):
        return self.app['state'] if self.app else None

    def start(self):
        self._thread = threading.Thread(target=self._run, name='ag-suite-server', daemon=True)
        self._thread.start()
        self.ready.wait(timeout=15)
        if self.error is not None:
            raise self.error

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._serve())
        except Exception as exc:
            self.error = exc
            self.ready.set()
        finally:
            self.loop.close()

    async def _serve(self):
        self.stop_event = asyncio.Event()
        self.app = create_app(self.cfg)
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.cfg['listen_host'], int(self.cfg['listen_port']))
        await site.start()
        self.ready.set()
        await self.stop_event.wait()
        await self.runner.cleanup()

    def call_soon(self, fn):
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(fn)

    def submit(self, coro):
        if self.loop and not self.loop.is_closed():
            return asyncio.run_coroutine_threadsafe(coro, self.loop)
        return None

    def stop(self):
        if self.loop and self.stop_event and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.stop_event.set)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)


def _create_tray_image():
    from PIL import Image, ImageDraw

    size = 64
    image = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 4, size - 4, size - 4), radius=14, fill=(15, 23, 42, 255), outline=(56, 189, 248, 255), width=3)
    draw.polygon([(32, 13), (48, 49), (40, 49), (32, 30), (24, 49), (16, 49)], fill=(56, 189, 248, 255))
    draw.rectangle((24, 38, 40, 43), fill=(52, 211, 153, 255))
    return image


def build_tray_icon(server_thread, cfg, overlay=None, portal_window=None, on_quit=None):
    import pystray
    from pystray import Menu, MenuItem

    icon_image = _create_tray_image()
    url = portal_url(cfg)

    def active_label(_item):
        st = server_thread.state
        if not st:
            return '当前状态：初始化中'
        active = st.profiles.get_profile(st.active) if st.active else None
        running = bool(st.supervisor.process and st.supervisor.process.poll() is None)
        if active:
            email = active.get('email') or ''
            suffix = '（运行中）' if running else '（已选中 · 已停止）'
            return f"当前账号：{active['name']}" + (f' <{email}>' if email and email != '未登录' else '') + suffix
        return '当前账号：未选择'

    def switch_handler(profile_id):
        def _do(_icon, _item):
            st = server_thread.state
            if not st:
                return
            def _dispatch():
                try:
                    st.request_start(profile_id)
                except Exception as exc:
                    logging.warning('托盘快捷切号失败：%s', exc)
            server_thread.call_soon(_dispatch)
        return _do

    def profile_items():
        st = server_thread.state
        if not st:
            return [MenuItem('正在加载…', None, enabled=False)]
        profiles = [p for p in st.profiles.list_profiles() if not p.get('internal_runtime') and p.get('kind') != 'existing']
        if not profiles:
            return [MenuItem('暂无已保存账号（请在管理大厅添加）', None, enabled=False)]
        items = []
        for p in profiles:
            label = p['name']
            if p.get('email') and p['email'] != '未登录':
                label += f" ({p['email']})"
            pid = p['id']
            items.append(MenuItem(
                label,
                switch_handler(pid),
                checked=lambda _item, target=pid: bool(server_thread.state and server_thread.state.active == target),
                radio=True,
            ))
        return items

    def toggle_engine(_icon, _item):
        st = server_thread.state
        if not st:
            return
        running = bool(st.supervisor.process and st.supervisor.process.poll() is None)
        if running:
            async def _stop():
                async with st.lock:
                    await st.stop_and_save()
                    st.cfg['engine_stopped'] = True
                    st.persist()
            server_thread.submit(_stop())
        else:
            def _start():
                try:
                    target = st.active or st.cfg.get('default_profile_id')
                    if target:
                        st.request_start(target)
                    else:
                        st.request_open_login()
                except Exception as exc:
                    logging.warning('托盘启动反重力失败：%s', exc)
            server_thread.call_soon(_start)

    def engine_action_label(_item):
        st = server_thread.state
        running = bool(st and st.supervisor.process and st.supervisor.process.poll() is None)
        return '停止 Antigravity' if running else '启动 Antigravity'

    def toggle_overlay(_icon, _item):
        st = server_thread.state
        new_val = not (overlay.is_enabled() if overlay else bool(cfg.get('overlay_enabled', True)))
        if overlay:
            overlay.set_enabled(new_val)
        if st:
            def _save():
                st.cfg['overlay_enabled'] = new_val
                st.persist()
            server_thread.call_soon(_save)

    def toggle_enforce_launch(_icon, _item):
        st = server_thread.state
        if not st:
            return
        def _save():
            st.cfg['enforce_managed_launch'] = not bool(st.cfg.get('enforce_managed_launch', False))
            st.persist()
        server_thread.call_soon(_save)

    def shortcuts_taken_over(_item):
        if sys.platform != 'win32':
            return False
        try:
            st = server_thread.state
            data_dir = st.data if st else Path(cfg['data_dir'])
            return bool((data_dir / 'windows-shortcut-backups.json').is_file())
        except Exception:
            return False

    def toggle_shortcuts(icon, _item):
        if sys.platform != 'win32':
            return
        st = server_thread.state
        data_dir = st.data if st else Path(cfg['data_dir'])
        antigravity_bin = st.cfg.get('antigravity_bin') if st else cfg.get('antigravity_bin')
        try:
            if (data_dir / 'windows-shortcut-backups.json').is_file():
                res = restore_shortcuts(data_dir)
                icon.notify(f"已恢复 {res['restored']} 个官方 Antigravity 快捷方式", 'Antigravity Suite')
            else:
                res = takeover_shortcuts(data_dir, SUITE_DIR, antigravity_bin, port=cfg.get('listen_port'))
                if res['count'] > 0:
                    icon.notify(f"已接管 {res['count']} 个桌面/开始菜单快捷方式，双击将先启动本套件", 'Antigravity Suite')
                else:
                    icon.notify('未在桌面或开始菜单找到官方 Antigravity 快捷方式', 'Antigravity Suite')
        except Exception as exc:
            logging.warning('切换快捷方式接管失败：%s', exc)

    def toggle_autostart(_icon, _item):
        if sys.platform != 'win32':
            return
        try:
            current = get_windows_autostart()
            cmd = build_autostart_command(cfg.get('listen_port'), cfg.get('data_dir'))
            set_windows_autostart(not current, command=cmd)
        except Exception as exc:
            logging.warning('切换开机自启动失败：%s', exc)

    def open_main_window(_icon, _item):
        if portal_window is not None:
            portal_window.show('/?portal=1')
        else:
            open_in_default_browser(url)

    def on_exit(icon, _item):
        if overlay:
            overlay.request_close()
        if portal_window:
            portal_window.quit()
        if callable(on_quit):
            on_quit()
        icon.stop()

    menu = Menu(
        MenuItem(active_label, None, enabled=False),
        Menu.SEPARATOR,
        MenuItem('打开控制管理大厅', open_main_window, default=True),
        MenuItem('在默认浏览器中打开', lambda _i, _it: open_in_default_browser(url)),
        MenuItem('快速切换账号', Menu(lambda: profile_items())),
        MenuItem(engine_action_label, toggle_engine),
        Menu.SEPARATOR,
        MenuItem('显示桌面悬浮窗', toggle_overlay, checked=lambda _i: overlay.is_enabled() if overlay else False, visible=overlay is not None),
        MenuItem('防直连裸奔守护', toggle_enforce_launch,
                 checked=lambda _i: bool(server_thread.state and server_thread.state.cfg.get('enforce_managed_launch', False)),
                 visible=sys.platform == 'win32'),
        MenuItem('接管桌面/开始菜单快捷方式', toggle_shortcuts, checked=shortcuts_taken_over, visible=sys.platform == 'win32'),
        MenuItem('开机自动启动（当前用户）', toggle_autostart, checked=lambda _i: get_windows_autostart(), visible=sys.platform == 'win32'),
        Menu.SEPARATOR,
        MenuItem('退出 Antigravity Suite', on_exit),
    )

    tray = pystray.Icon('antigravity-suite', icon_image, 'Antigravity Suite 本地控制中心', menu)
    if server_thread.state:
        server_thread.state.on_notify = lambda title, msg: tray.notify(msg, title)
    return tray


def _configure_stdio():
    """Ensure stdout/stderr are valid UTF-8 streams (safe under PyInstaller --noconsole and cp1252 Windows)."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8', errors='replace')
    elif hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w', encoding='utf-8', errors='replace')
    elif hasattr(sys.stderr, 'reconfigure'):
        try:
            sys.stderr.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass


def _configure_logging(data_dir):
    handlers = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    try:
        log_dir = Path(data_dir).expanduser().resolve()
        ensure_private_dir(log_dir, mode=0o700)
        handlers.append(logging.FileHandler(log_dir / 'suite-desktop.log', encoding='utf-8'))
    except OSError:
        pass
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', handlers=handlers or None, force=True)


def _is_interactive_windows(args):
    if getattr(args, 'overlay_worker', False) or getattr(args, 'check_webview', False):
        return False
    return IS_WINDOWS and not (args.no_tray and args.no_overlay and args.no_browser)


def _ensure_accessible_data_dir(target_data_dir, interactive=True):
    """Detect and offer one-click self-repair if any Suite user directory is locked by admin ACLs."""
    if not IS_WINDOWS:
        return True
    locked = find_inaccessible_suite_dirs(target_data_dir)
    if not locked:
        return True
    if is_windows_admin():
        return repair_all_suite_permissions(target_data_dir)
    if not interactive:
        return False
    locked_lines = '\n'.join(str(p) for p in locked)
    accepted = show_windows_message(
        'Antigravity Suite 权限修复',
        f'检测到以下本机用户目录权限被管理员锁定：\n{locked_lines}\n\n'
        '这通常由旧版安装程序以管理员身份运行导致。\n'
        '是否立即一键修复这些目录的权限并正常启动？（只需在系统弹窗点一次“是”，之后不再需要管理员权限）',
        kind='warning',
        yes_no=True,
    )
    if not accepted:
        return False
    script = SUITE_DIR / 'windows_app.py'
    repaired = elevate_repair_permissions(target_data_dir, script_path=script)
    if not repaired:
        cmds = '\n'.join(f'icacls "{p}" /reset /T /C /Q' for p in locked)
        show_windows_message(
            'Antigravity Suite 权限修复未完成',
            f'未能自动解除目录权限锁定：\n{locked_lines}\n\n'
            f'请以管理员身份运行以下命令后重试：\n{cmds}',
            kind='error',
        )
    return repaired


def main(argv=None):
    _configure_stdio()
    parser = argparse.ArgumentParser(description='Antigravity Suite Windows / 本地桌面版启动器')
    parser.add_argument('--host', default=None, help='监听地址（默认 127.0.0.1）')
    parser.add_argument('--port', type=int, default=None, help='监听端口（默认读取配置或 18888）')
    parser.add_argument('--data-dir', type=Path, default=None, help='本地私有数据目录')
    parser.add_argument('--no-tray', action='store_true', help='禁用系统托盘，仅在终端运行')
    parser.add_argument('--no-overlay', action='store_true', help='禁用桌面原生悬浮窗')
    parser.add_argument('--no-browser', action='store_true', help='启动时不自动显示控制管理大厅窗口')
    parser.add_argument('--no-window', action='store_true', help='禁用内置原生桌面窗口，改用默认浏览器模式')
    parser.add_argument('--browser-tab', action='store_true', help='在默认浏览器中打开控制管理大厅')
    parser.add_argument('--require-login', action='store_true', help='强制启用管理员密码登录（关闭本地免登录）')
    parser.add_argument('--launch-antigravity', action='store_true', help='确保本套件先运行，再通过本套件启动或激活 Antigravity')
    parser.add_argument('--takeover-shortcuts', action='store_true', help='接管当前用户桌面与开始菜单的 Antigravity 快捷方式（可还原）')
    parser.add_argument('--restore-shortcuts', action='store_true', help='恢复已接管的桌面与开始菜单快捷方式为官方默认')
    parser.add_argument('--install-autostart', action='store_true', help='写入当前用户 Windows 开机自启项并退出')
    parser.add_argument('--uninstall-autostart', action='store_true', help='移除当前用户 Windows 开机自启项并退出')
    parser.add_argument('--repair-permissions', action='store_true', help='修复所有本机用户数据/缓存目录的 Windows NTFS 访问权限并退出')
    parser.add_argument('--owner', default=None, help='配合 --repair-permissions 指定授权的 Windows 账户（DOMAIN\\User）')
    parser.add_argument('--user-home', type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument('--overlay-worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--parent-pid', type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument('--check-webview', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.check_webview:
        info = verify_webview_bundle()
        print(json.dumps(info, ensure_ascii=False))
        return 0

    if args.data_dir:
        os.environ['ANTIGRAVITY_SUITE_DATA'] = str(args.data_dir.expanduser().resolve())
    target_data_dir = resolve_data_dir(args.data_dir)

    if args.repair_permissions:
        ok = repair_all_suite_permissions(target_data_dir, owner=args.owner, home=args.user_home)
        return 0 if ok else 1

    interactive = _is_interactive_windows(args)
    if not _ensure_accessible_data_dir(target_data_dir, interactive=interactive):
        return 1

    _configure_logging(target_data_dir)

    try:
        return _run_main(args, target_data_dir)
    except SystemExit:
        raise
    except Exception as exc:
        logging.exception('Antigravity Suite 启动失败')
        if interactive:
            winerr = getattr(exc, 'winerror', None)
            err_no = getattr(exc, 'errno', None)
            if isinstance(exc, OSError) and (winerr == 10048 or err_no in (98, 10048)):
                msg = (
                    f'本地端口已被其他程序占用，Antigravity Suite 无法启动。\n\n'
                    f'详细错误：{exc}\n'
                    f'日志文件：{target_data_dir / "suite-desktop.log"}'
                )
            else:
                msg = (
                    f'Antigravity Suite 执行失败：{exc}\n\n'
                    f'详细日志请查看：{target_data_dir / "suite-desktop.log"}'
                )
            show_windows_message('Antigravity Suite 启动提示', msg, kind='error')
        return 1


def _run_main(args, target_data_dir):
    if args.install_autostart:
        cmd = build_autostart_command(args.port, args.data_dir)
        set_windows_autostart(True, command=cmd)
        print('已启用当前用户开机自启动：' + cmd)
        return 0
    if args.uninstall_autostart:
        set_windows_autostart(False)
        print('已移除当前用户开机自启动。')
        return 0

    cfg = load_config(target_data_dir)
    changed = False
    if cfg.get('data_dir') != str(target_data_dir):
        cfg['data_dir'] = str(target_data_dir)
        changed = True
    if args.host:
        cfg['listen_host'] = args.host
        changed = True
    if args.port:
        if not 1 <= args.port <= 65535:
            raise SystemExit('端口必须在 1–65535 范围内')
        cfg['listen_port'] = args.port
        changed = True
    if args.require_login:
        cfg['local_mode'] = False
        changed = True
    elif 'local_mode' not in cfg and cfg.get('listen_host') in ('127.0.0.1', '::1', 'localhost'):
        cfg['local_mode'] = True
        changed = True
    if changed:
        save_config(cfg, target_data_dir)

    if args.overlay_worker:
        from windows_overlay import FloatingOverlay
        overlay = FloatingOverlay(
            None,
            cfg,
            portal_url(cfg),
            api_base_url=base_url(cfg),
            parent_pid=args.parent_pid,
        )
        overlay.run()
        return 0

    if args.takeover_shortcuts:
        res = takeover_shortcuts(cfg['data_dir'], SUITE_DIR, cfg.get('antigravity_bin'), port=args.port, custom_data_dir=args.data_dir)
        print(f"已接管 {res['count']} 个快捷方式：" + ', '.join(res['paths']))
        return 0
    if args.restore_shortcuts:
        res = restore_shortcuts(cfg['data_dir'])
        print(f"已恢复 {res['restored']} 个快捷方式。")
        return 0
    if args.launch_antigravity:
        try:
            action = launch_antigravity_via_suite(cfg, data_dir=args.data_dir, port=args.port)
            logging.info('已通过 Antigravity Suite 完成动作：%s', action)
            return 0
        except Exception:
            if _probe_running_suite(cfg, timeout=1.0)[0]:
                _request_window_show(cfg, path='/?portal=1', fallback_browser=not args.browser_tab)
            raise

    url = portal_url(cfg)
    already_running, _ = _probe_running_suite(cfg, timeout=1.2)
    if already_running:
        logging.info('检测到 Antigravity Suite 已在后台运行，正在唤起控制管理大厅窗口：%s', url)
        if not args.no_browser:
            if args.browser_tab:
                open_in_default_browser(url)
            else:
                _request_window_show(cfg, path='/?portal=1', fallback_browser=True)
        return 0

    mutex_name = f"Local\\AntigravitySuite_Port_{int(cfg.get('listen_port', 18888))}"
    acquired, mutex_handle = acquire_single_instance_mutex(mutex_name)
    if not acquired:
        logging.info('检测到另一个 Antigravity Suite 实例正在启动，等待其就绪后唤起窗口')
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if _probe_running_suite(cfg, timeout=0.8)[0]:
                if not args.no_browser:
                    if args.browser_tab:
                        open_in_default_browser(url)
                    else:
                        _request_window_show(cfg, path='/?portal=1', fallback_browser=True)
                return 0
            time.sleep(0.25)
        return 0

    headless = bool(args.no_tray and args.no_overlay and args.no_browser)
    use_native_window = bool(
        IS_WINDOWS
        and not headless
        and not args.no_window
        and not args.browser_tab
        and webview_available()
    )

    server_thread = LocalServerThread(cfg)
    overlay = None
    portal_window = None
    tray = None

    def _request_app_exit():
        if overlay is not None:
            try:
                overlay.request_close()
            except Exception:
                pass
        if portal_window is not None:
            try:
                portal_window.quit()
            except Exception:
                pass
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass

    try:
        server_thread.start()
        if server_thread.state:
            server_thread.state.on_app_exit = _request_app_exit
        logging.info(
            'Antigravity Suite 本地控制中心已启动：%s（local_mode=%s, native_window=%s）',
            url, cfg.get('local_mode'), use_native_window,
        )

        if use_native_window:
            portal_window = PortalWindowController(base_url(cfg), target_data_dir, start_hidden=args.no_browser)
            if server_thread.state:
                server_thread.state.on_window_action = portal_window.handle_action
            if not args.no_overlay:
                overlay = OverlayProcessManager(cfg, target_data_dir, enabled=bool(cfg.get('overlay_enabled', True)))
                overlay.start()
            if not args.no_tray:
                try:
                    tray = build_tray_icon(server_thread, cfg, overlay=overlay, portal_window=portal_window)
                    tray.run_detached()
                except ImportError:
                    logging.warning('未安装 pystray 或 Pillow，已回退为无托盘模式')
            portal_window.run()
        else:
            if not args.no_overlay:
                try:
                    from windows_overlay import FloatingOverlay
                    overlay = FloatingOverlay(server_thread, cfg, url)
                except Exception as exc:
                    logging.warning('无法初始化桌面悬浮窗，已继续运行托盘/浏览器模式：%s', exc)
            if not args.no_tray:
                try:
                    tray = build_tray_icon(server_thread, cfg, overlay=overlay)
                except ImportError:
                    logging.warning('未安装 pystray 或 Pillow，已回退为无托盘模式（安装：pip install -r requirements-windows.txt）')

            if overlay is not None:
                if tray is not None:
                    tray.run_detached()
                if not args.no_browser:
                    open_in_default_browser(url)
                overlay.run()
            elif tray is not None:
                def _setup(icon):
                    icon.visible = True
                    if not args.no_browser:
                        open_in_default_browser(url)
                tray.run(setup=_setup)
            else:
                if not args.no_browser:
                    open_in_default_browser(url)
                while server_thread._thread and server_thread._thread.is_alive():
                    server_thread._thread.join(timeout=0.5)
    except KeyboardInterrupt:
        logging.info('正在优雅停止 Antigravity Suite...')
    finally:
        if overlay is not None:
            try:
                overlay.request_close()
            except Exception:
                pass
        if portal_window is not None:
            try:
                portal_window.quit()
            except Exception:
                pass
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        server_thread.stop()
        release_single_instance_mutex(mutex_handle)
    if use_native_window:
        logging.shutdown()
        os._exit(0)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
