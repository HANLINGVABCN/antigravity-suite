import asyncio
import hashlib
import platform
import struct
import sys
from pathlib import Path

import aiohttp
import pytest

import discovery
import oauth_registration
from platform_support.fs import atomic_replace
from platform_support.win32 import is_antigravity_main_process, validate_pe_binary
from server import create_app, is_local_mode
from test_suite import FakeSupervisor, config, start
import windows_app


def make_fake_pe(root, machine=None):
    exe = root / 'Antigravity.exe'
    exe.parent.mkdir(parents=True, exist_ok=True)
    header = bytearray(256)
    header[:2] = b'MZ'
    struct.pack_into('<I', header, 60, 128)
    header[128:132] = b'PE\x00\x00'
    expected = {'amd64': 0x8664, 'x86_64': 0x8664, 'arm64': 0xAA64, 'aarch64': 0xAA64}.get(
        platform.machine().lower(), 0x8664
    )
    struct.pack_into('<H', header, 132, machine if machine is not None else expected)
    exe.write_bytes(header)
    res = root / 'resources'
    res.mkdir(exist_ok=True)
    (res / 'app.asar').write_text('{}', encoding='utf-8')
    return exe


def test_validate_pe_binary_and_discovery_integration(tmp_path):
    exe = make_fake_pe(tmp_path / 'valid')
    assert validate_pe_binary(exe)['usable'] is True
    assert discovery.validate_binary(exe)['usable'] is True

    (exe.parent / 'resources' / 'app.asar').unlink()
    assert validate_pe_binary(exe)['usable'] is False

    bad_arch = make_fake_pe(tmp_path / 'wrong-arch', machine=0x014C)  # x86 32-bit
    if platform.machine().lower() in ('amd64', 'x86_64', 'arm64', 'aarch64'):
        assert validate_pe_binary(bad_arch)['usable'] is False

    corrupt = tmp_path / 'corrupt' / 'Antigravity.exe'
    corrupt.parent.mkdir()
    corrupt.write_bytes(b'NOT-A-PE')
    (corrupt.parent / 'resources').mkdir()
    (corrupt.parent / 'resources' / 'app.asar').write_text('{}', encoding='utf-8')
    assert validate_pe_binary(corrupt)['usable'] is False


def test_windows_main_process_filter_excludes_helpers_and_v240_sidecar():
    assert is_antigravity_main_process('Antigravity.exe', ['C:\\Apps\\Antigravity.exe']) is True
    assert is_antigravity_main_process('Antigravity.exe', ['C:\\Apps\\Antigravity.exe', '--proxy-server=http://127.0.0.1:1234']) is True
    assert is_antigravity_main_process('Antigravity.exe', ['C:\\Apps\\Antigravity.exe', '--type=renderer']) is False
    assert is_antigravity_main_process(
        'Antigravity.exe',
        ['C:\\Apps\\Antigravity.exe', '--import=file:///C:/Apps/resources/app/sidecar_sdk/register_loader.js', 'main.mjs'],
    ) is False
    assert is_antigravity_main_process('language_server.exe', ['language_server.exe']) is False


def test_oauth_registration_reads_windows_language_server_exe(tmp_path):
    root = tmp_path / 'app'
    ls = root / 'resources' / 'bin' / 'language_server.exe'
    ls.parent.mkdir(parents=True)
    fake_secret = b'GOCSPX-' + b'A' * 28
    assert len(fake_secret) == oauth_registration.SECRET_LENGTH
    orig_fp = oauth_registration.SECRET_FINGERPRINT
    try:
        oauth_registration.SECRET_FINGERPRINT = hashlib.sha256(fake_secret).hexdigest()
        oauth_registration._read_registration.cache_clear()
        ls.write_bytes(b'prefix' + oauth_registration.DESKTOP_CLIENT_ID.encode() + b'mid' + fake_secret + b'suffix')
        cid, sec = oauth_registration.resolve_registration({'antigravity_bin': str(root / 'Antigravity.exe')})
        assert cid == oauth_registration.DESKTOP_CLIENT_ID
        assert sec == fake_secret.decode('ascii')
    finally:
        oauth_registration.SECRET_FINGERPRINT = orig_fp
        oauth_registration._read_registration.cache_clear()


def test_local_mode_passwordless_loopback_dns_rebinding_and_non_loopback_guard(tmp_path):
    async def scenario():
        cfg = config(tmp_path)
        cfg['local_mode'] = True
        cfg['listen_host'] = '127.0.0.1'
        assert is_local_mode(cfg) is True

        sr, sp = await start(create_app(cfg, supervisor=FakeSupervisor()))
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession() as client:
                # Passwordless loopback access succeeds and exposes local_mode flag.
                resp = await client.get(url + '/__suite/api/status')
                assert resp.status == 200
                st = await resp.json()
                assert st['local_mode'] is True
                assert st['platform'] in ('windows', 'linux')

                # Portal HTML loads directly without login redirect.
                portal = await client.get(url + '/?portal=1')
                assert portal.status == 200

                # DNS rebinding Host header is rejected with 403.
                rebind = await client.get(url + '/__suite/api/status', headers={'Host': 'evil.rebind.example:' + str(sp)})
                assert rebind.status == 403

                # Cross-origin POST is still blocked in local_mode.
                bad_post = await client.post(
                    url + '/__suite/api/profiles',
                    json={'name': 'attacker'},
                    headers={'Origin': 'https://evil.example'},
                )
                assert bad_post.status == 403

                # Local OAuth callback includes same-origin postMessage helper.
                cb = await client.get(url + '/__suite/api/auth/google/callback?code=abc&state=xyz')
                assert cb.status == 200
                assert 'ag_suite_oauth_callback' in await cb.text()
        finally:
            await sr.cleanup()

        # If listen_host is exposed beyond loopback, local_mode must automatically disable itself.
        cfg_public = config(tmp_path / 'pub')
        cfg_public['local_mode'] = True
        cfg_public['listen_host'] = '0.0.0.0'
        assert is_local_mode(cfg_public) is False
        sr2, sp2 = await start(create_app(cfg_public, supervisor=FakeSupervisor()))
        try:
            async with aiohttp.ClientSession() as client:
                assert (await client.get('http://127.0.0.1:' + str(sp2) + '/__suite/api/status')).status == 401
        finally:
            await sr2.cleanup()

    asyncio.run(scenario())


def test_atomic_replace_retries_transient_windows_permission_error(tmp_path, monkeypatch):
    import platform_support.fs as fs_mod

    src = tmp_path / 'src.tmp'
    dst = tmp_path / 'dst.json'
    src.write_text('new', encoding='utf-8')
    dst.write_text('old', encoding='utf-8')

    attempts = {'n': 0}
    real_replace = fs_mod.os.replace

    def flaky_replace(a, b):
        attempts['n'] += 1
        if attempts['n'] < 3:
            raise PermissionError(13, 'Sharing violation')
        return real_replace(a, b)

    monkeypatch.setattr(fs_mod, 'IS_WINDOWS', True)
    monkeypatch.setattr(fs_mod.os, 'replace', flaky_replace)
    monkeypatch.setattr(fs_mod.time, 'sleep', lambda _d: None)
    atomic_replace(src, dst)
    assert attempts['n'] == 3
    assert dst.read_text(encoding='utf-8') == 'new'


def test_windows_app_helpers_and_background_server_lifecycle(tmp_path):
    cfg = config(tmp_path)
    cfg['local_mode'] = True
    cfg['listen_host'] = '127.0.0.1'
    cfg['listen_port'] = 0
    cfg['discover_existing'] = False
    assert windows_app.portal_url(dict(listen_host='127.0.0.1', listen_port=18888)) == 'http://127.0.0.1:18888/?portal=1'
    cmd = windows_app.build_autostart_command(port=19999, data_dir=tmp_path)
    assert 'windows_app.py' in cmd and '--port 19999' in cmd and '--no-browser' in cmd

    # Verify background server thread starts cleanly, serves /__suite/api/status, and shuts down cleanly.
    import socket as sock_mod
    with sock_mod.socket() as s:
        s.bind(('127.0.0.1', 0))
        free_port = s.getsockname()[1]
    cfg['listen_port'] = free_port
    server_thread = windows_app.LocalServerThread(cfg)
    server_thread.start()
    try:
        async def check():
            async with aiohttp.ClientSession() as client:
                async with client.get(f'http://127.0.0.1:{free_port}/__suite/api/status') as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert data['local_mode'] is True
                    if sys.platform == 'win32':
                        assert 'mem_total' in data['system']
        asyncio.run(check())
    finally:
        server_thread.stop()


def test_shortcut_takeover_backup_idempotency_and_restore(tmp_path):
    from platform_support import win_shortcuts

    desktop = tmp_path / 'Desktop'
    desktop.mkdir()
    lnk = desktop / 'Antigravity.lnk'
    lnk.write_bytes(b'fake-lnk')
    other = desktop / 'Chrome.lnk'
    other.write_bytes(b'fake-lnk')

    exe = make_fake_pe(tmp_path / 'Programs' / 'Antigravity')
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    suite_dir = tmp_path / 'suite'
    suite_dir.mkdir()
    (suite_dir / 'windows_app.py').write_text('# launcher\n', encoding='utf-8')

    store = {
        str(lnk.resolve()): {
            'target_path': str(exe),
            'arguments': '--existing-flag',
            'working_directory': str(exe.parent),
            'icon_location': str(exe) + ',0',
            'description': 'Official Antigravity',
        },
        str(other.resolve()): {
            'target_path': 'C:\\Program Files\\Chrome\\chrome.exe',
            'arguments': '',
            'working_directory': '',
            'icon_location': '',
            'description': 'Chrome',
        },
    }

    def fake_reader(path):
        return dict(store[str(Path(path).resolve())])

    def fake_writer(path, target_path, arguments='', working_directory='', icon_location='', description=''):
        store[str(Path(path).resolve())] = dict(
            target_path=target_path,
            arguments=arguments,
            working_directory=working_directory,
            icon_location=icon_location,
            description=description,
        )

    res1 = win_shortcuts.takeover_shortcuts(
        data_dir, suite_dir, exe, python_exe=sys.executable, port=18888,
        search_dirs=[desktop], reader=fake_reader, writer=fake_writer,
    )
    assert res1['taken_over'] is True and res1['count'] == 1
    assert '--launch-antigravity' in store[str(lnk.resolve())]['arguments']
    assert store[str(lnk.resolve())]['icon_location'] == str(exe.resolve()) + ',0'
    # Unrelated shortcut must not be modified.
    assert 'chrome.exe' in store[str(other.resolve())]['target_path']

    # Re-running takeover must preserve the original official backup rather than overwriting it.
    res2 = win_shortcuts.takeover_shortcuts(
        data_dir, suite_dir, exe, python_exe=sys.executable, port=19999,
        search_dirs=[desktop], reader=fake_reader, writer=fake_writer,
    )
    assert res2['count'] == 1
    status = win_shortcuts.shortcut_status(data_dir, exe, search_dirs=[desktop], reader=fake_reader)
    assert status['taken_over'] is True and status['managed_count'] == 1 and status['backup_count'] == 1

    restored = win_shortcuts.restore_shortcuts(data_dir, writer=fake_writer)
    assert restored['restored'] == 1 and restored['remaining'] == 0
    assert store[str(lnk.resolve())]['target_path'] == str(exe)
    assert store[str(lnk.resolve())]['arguments'] == '--existing-flag'
    assert not (data_dir / win_shortcuts.BACKUP_FILENAME).exists()


def test_enforce_managed_launch_intercepts_unproxied_windows_instance(tmp_path, monkeypatch):
    import server as server_mod
    from test_suite import FakeProcess

    async def scenario():
        cfg = config(tmp_path)
        cfg['local_mode'] = True
        cfg['enforce_managed_launch'] = True
        sup = FakeSupervisor(port=45123)
        sup.process = FakeProcess()
        sup.current_proxy_url = None  # Simulates user launching official Antigravity directly without proxy
        app = create_app(cfg, supervisor=sup)
        st = app['state']
        node = st.proxies.add_proxy('NodeA', 'socks5', '127.0.0.1', 1080)
        prof = st.profiles.create_profile('AccountA', node['id'], 'a@example.com')
        st.active = prof['id']
        st.engine_proxy_url = 'http://127.0.0.1:49999'

        restarts = []
        notifies = []
        monkeypatch.setattr(server_mod, 'IS_WINDOWS', True)
        monkeypatch.setattr(st, 'request_start', lambda target, restart=False, bypass_cooldown=False: restarts.append((target, restart, bypass_cooldown)))
        st.on_notify = lambda title, msg: notifies.append((title, msg))

        await st.observe_runtime()
        assert st.native_requires_restart is True
        assert restarts == [(prof['id'], True, True)]
        assert len(notifies) == 1

        # Calling immediately again must respect 8-second anti-loop cooldown.
        await st.observe_runtime()
        assert len(restarts) == 1

    asyncio.run(scenario())


def test_launch_antigravity_via_suite_focuses_when_running_and_starts_when_stopped(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    cfg['local_mode'] = True
    cfg['listen_host'] = '127.0.0.1'
    cfg['listen_port'] = 18888

    calls = []
    state = {'running': True}

    def fake_api(url, method='GET', payload=None, timeout=2.0):
        calls.append((method, url))
        if url.endswith('/__suite/api/status'):
            return 200, {'engine_running': state['running'], 'antigravity_ready': state['running']}
        return 200, {'ok': True}

    monkeypatch.setattr(windows_app, '_api_request', fake_api)
    assert windows_app.launch_antigravity_via_suite(cfg) == 'focused'
    assert calls[-1][1].endswith('/__suite/api/system/focus')

    state['running'] = False
    assert windows_app.launch_antigravity_via_suite(cfg) == 'started'
    assert calls[-1][1].endswith('/__suite/api/system/start')


def test_overlay_prefs_persistence_and_truncation(tmp_path):
    import windows_overlay

    assert windows_overlay.truncate_label('short') == 'short'
    assert windows_overlay.truncate_label('a-very-long-account-name', limit=10) == 'a-very-lo…'
    prefs = windows_overlay.load_overlay_prefs(tmp_path)
    assert prefs == {'x': None, 'y': None, 'only_when_running': False}
    prefs.update(x=1200, y=80, only_when_running=True)
    windows_overlay.save_overlay_prefs(tmp_path, prefs)
    assert windows_overlay.load_overlay_prefs(tmp_path) == {'x': 1200, 'y': 80, 'only_when_running': True}


def test_portal_button_labels_distinguish_selected_stopped_and_local_running():
    portal_js = (Path(__file__).parents[1] / 'static' / 'portal.js').read_text(encoding='utf-8')
    assert 'isLocalDesktop' not in portal_js
    assert 'data-running-id="${p.id}" disabled>运行中</button>' in portal_js
    assert 'data-launch-id="${p.id}" onclick="profileAction(\'${p.id}\')">进入</button>' in portal_js
    assert "isStarting ? '启动中…' : isCur ? '启动' : '切换并启动'" in portal_js
    assert '已选中 · 已停止' in portal_js


def test_frozen_exe_autostart_shortcuts_and_windows_builder_helpers(tmp_path):
    import importlib.util
    from platform_support import win_shortcuts

    frozen_autostart = windows_app.build_autostart_command(port=18888, data_dir=tmp_path, frozen=True)
    assert 'windows_app.py' not in frozen_autostart
    assert '--no-browser' in frozen_autostart and '--port 18888' in frozen_autostart

    frozen_args = win_shortcuts.build_managed_arguments(tmp_path, port=18888, frozen=True)
    assert 'windows_app.py' not in frozen_args
    assert '--launch-antigravity --no-browser --port 18888' == frozen_args
    assert win_shortcuts._is_antigravity_shortcut(
        {'target_path': r'C:\Users\me\AppData\Local\Programs\AntigravitySuite\AntigravitySuite.exe',
         'arguments': '--launch-antigravity --no-browser'}
    ) is True

    spec = importlib.util.spec_from_file_location('build_win_pkg', Path(__file__).parents[1] / 'tools/build_windows_package.py')
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)

    if importlib.util.find_spec('PIL') is not None:
        ico = builder.generate_icon(tmp_path / 'icon.ico')
        assert ico.is_file() and ico.stat().st_size > 100
    else:
        ico = tmp_path / 'icon.ico'
        ico.write_bytes(b'\x00\x00\x01\x00')

    cmd = builder.build_pyinstaller_command(Path(__file__).parents[1], tmp_path / 'dist', tmp_path / 'work', ico, onedir=True)
    assert '--onedir' in cmd and '--noconsole' in cmd and 'windows_overlay' in cmd
    assert 'windows_portal_window' in cmd and 'webview' in cmd and 'pythonnet' in cmd

    fake_bundle = tmp_path / 'bundle'
    (fake_bundle / '_internal').mkdir(parents=True)
    (fake_bundle / 'AntigravitySuite.exe').write_bytes(b'MZ-dummy')
    (fake_bundle / '_internal' / 'VERSION').write_text('0.10.6', encoding='utf-8')
    out_zip = builder.package_portable_zip(fake_bundle, tmp_path / 'portable.zip')
    sha_file, digest = builder.write_sha256(out_zip)
    assert out_zip.is_file() and sha_file.is_file() and len(digest) == 64

    iss = (Path(__file__).parents[1] / 'packaging' / 'windows' / 'AntigravitySuite.iss').read_text(encoding='utf-8')
    assert 'PrivilegesRequired=lowest' in iss
    assert '--restore-shortcuts' in iss and '--takeover-shortcuts' in iss
    assert '--repair-permissions' in iss and 'runasoriginaluser' in iss
    uninstall_section = iss.split('[UninstallRun]', 1)[1]
    assert 'runasoriginaluser' not in uninstall_section


def test_config_load_config_respects_dynamic_data_dir_and_cp1252_stdout(tmp_path, monkeypatch):
    import io
    import config

    custom_dir = tmp_path / 'dynamic-data'
    monkeypatch.setenv('ANTIGRAVITY_SUITE_DATA', str(custom_dir))
    cp1252_buf = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')
    monkeypatch.setattr(sys, 'stdout', cp1252_buf)

    cfg = config.load_config()
    assert Path(cfg['data_dir']).resolve() == custom_dir.resolve()
    assert (custom_dir / 'config.json').is_file()
    assert (custom_dir / 'initial-credentials.txt').is_file()


def test_ensure_private_dir_omits_mode_0700_on_windows_and_preserves_on_posix(tmp_path, monkeypatch):
    import platform_support.fs as fs_mod

    recorded = []
    real_mkdir = Path.mkdir

    def spy_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        recorded.append((self.name, mode))
        return real_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, 'mkdir', spy_mkdir)

    monkeypatch.setattr(fs_mod, 'IS_WINDOWS', True)
    fs_mod.ensure_private_dir(tmp_path / 'win_dir', mode=0o700)
    assert recorded[-1] == ('win_dir', 0o777)

    monkeypatch.setattr(fs_mod, 'IS_WINDOWS', False)
    fs_mod.ensure_private_dir(tmp_path / 'posix_dir', mode=0o700)
    assert recorded[-1] == ('posix_dir', 0o700)


def test_windows_suite_user_dirs_include_data_and_native_control_cache(tmp_path):
    import platform_support.win32 as win32_mod

    data_dir = tmp_path / 'suite-data'
    fake_home = tmp_path / 'home'
    data_dir.mkdir()
    cache_dir = fake_home / '.cache' / 'antigravity-suite'
    cache_dir.mkdir(parents=True)

    dirs = win32_mod.windows_suite_user_dirs(data_dir, home=fake_home)
    assert data_dir.resolve() in dirs
    assert cache_dir.resolve() in dirs
    assert win32_mod.find_inaccessible_suite_dirs(data_dir, home=fake_home) == []


def test_portal_window_controller_single_window_debounce_close_to_tray_and_quit(tmp_path, monkeypatch):
    import windows_portal_window as wpw

    class FakeWindow:
        def __init__(self, url):
            self.url = url
            self.shown = 0
            self.restored = 0
            self.hidden = 0
            self.destroyed = 0
            self.loaded = []
            self.on_top = False

        def get_current_url(self):
            return self.url

        def load_url(self, u):
            self.url = u
            self.loaded.append(u)

        def show(self):
            self.shown += 1

        def restore(self):
            self.restored += 1

        def hide(self):
            self.hidden += 1

        def destroy(self):
            self.destroyed += 1

    monkeypatch.setattr(wpw, '_raise_window_foreground', lambda _w: True)
    ctrl = wpw.PortalWindowController('http://127.0.0.1:18888', tmp_path)
    win = FakeWindow('http://127.0.0.1:18888/?portal=1')
    ctrl._window = win
    ctrl._started.set()

    # Clicking X hides to tray and cancels destruction.
    assert ctrl._on_closing() is False
    assert win.hidden == 1 and win.destroyed == 0

    # Double-clicking tray rapidly coalesces without reloading or spawning duplicates.
    assert ctrl.show('/?portal=1') is True
    assert ctrl.show('/?portal=1') is True
    assert win.shown == 1
    assert win.loaded == []

    # Switching route to '/' navigates the SAME single window.
    assert ctrl.show('/') is True
    assert win.loaded == ['http://127.0.0.1:18888/']
    assert win.shown == 2

    # External URLs are ignored safely.
    assert ctrl.normalize_path('https://evil.example') is None

    # Quitting from tray destroys the window cleanly and allows closing.
    ctrl.quit()
    assert win.destroyed == 1
    assert ctrl._on_closing() is True


def test_system_window_api_endpoint_routes_relative_paths_and_rejects_external_urls(tmp_path):
    async def scenario():
        cfg = config(tmp_path)
        cfg['local_mode'] = True
        cfg['listen_host'] = '127.0.0.1'
        app = create_app(cfg, supervisor=FakeSupervisor())
        events = []
        app['state'].on_window_action = lambda action, path: (events.append((action, path)) or True)
        sr, sp = await start(app)
        url = 'http://127.0.0.1:' + str(sp)
        try:
            async with aiohttp.ClientSession() as client:
                r1 = await client.post(url + '/__suite/api/system/window', json={'action': 'show', 'path': '/?portal=1'})
                assert r1.status == 200
                d1 = await r1.json()
                assert d1['handled'] is True
                assert events[-1] == ('show', '/?portal=1')

                r2 = await client.post(url + '/__suite/api/system/window', json={'action': 'show', 'path': '/'})
                assert r2.status == 200
                assert events[-1] == ('show', '/')

                bad1 = await client.post(url + '/__suite/api/system/window', json={'action': 'show', 'path': 'https://evil.example'})
                assert bad1.status == 400
                bad2 = await client.post(url + '/__suite/api/system/window', json={'action': 'show', 'path': '//evil.example'})
                assert bad2.status == 400
        finally:
            await sr.cleanup()

    asyncio.run(scenario())


def test_windows_app_single_instance_wakes_portal_window_instead_of_restarting_server(tmp_path, monkeypatch):
    woke = []
    monkeypatch.setattr(windows_app, '_ensure_accessible_data_dir', lambda _dir, interactive=True: True)
    monkeypatch.setattr(windows_app, '_probe_running_suite', lambda _cfg, timeout=1.2: (True, {'suite_version': '0.12.0', 'local_mode': True}))
    monkeypatch.setattr(windows_app, '_request_window_show', lambda cfg, path='/?portal=1', fallback_browser=True: woke.append((windows_app.base_url(cfg), path, fallback_browser)))
    monkeypatch.setattr(windows_app, 'LocalServerThread', lambda _cfg: (_ for _ in ()).throw(AssertionError('should not start duplicate server')))

    rc = windows_app.main(['--data-dir', str(tmp_path), '--port', '19123', '--no-tray', '--no-overlay'])
    assert rc == 0
    assert woke == [('http://127.0.0.1:19123', '/?portal=1', True)]


def test_overlay_process_manager_command_and_lifecycle(tmp_path, monkeypatch):
    class FakePopen:
        def __init__(self, cmd, **kw):
            self.cmd = cmd
            self.terminated = False
            self.killed = False
            self._rc = None

        def poll(self):
            return self._rc

        def terminate(self):
            self.terminated = True
            self._rc = 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.killed = True
            self._rc = -9

    spawned = []
    monkeypatch.setattr(windows_app.subprocess, 'Popen', lambda cmd, **kw: spawned.append(FakePopen(cmd, **kw)) or spawned[-1])
    mgr = windows_app.OverlayProcessManager({'listen_host': '127.0.0.1', 'listen_port': 18888}, tmp_path, enabled=True)
    mgr.start()
    assert len(spawned) == 1
    assert '--overlay-worker' in spawned[0].cmd and '--parent-pid' in spawned[0].cmd
    # Calling start() again while alive must not spawn a duplicate overlay.
    mgr.start()
    assert len(spawned) == 1
    mgr.request_close()
    assert spawned[0].terminated is True


def test_launch_antigravity_handles_starting_state_and_opens_portal_on_error(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    cfg['local_mode'] = True
    cfg['listen_host'] = '127.0.0.1'
    cfg['listen_port'] = 18888

    monkeypatch.setattr(
        windows_app, '_api_request',
        lambda url, method='GET', payload=None, timeout=2.0: (200, {'engine_running': False, 'starting_profile_id': 'abc', 'busy': True}),
    )
    assert windows_app.launch_antigravity_via_suite(cfg) == 'starting'

    # When launch fails while suite is reachable, _run_main should wake the portal window before re-raising.
    woke = []
    monkeypatch.setattr(windows_app, '_ensure_accessible_data_dir', lambda _dir, interactive=True: True)
    monkeypatch.setattr(windows_app, '_probe_running_suite', lambda _cfg, timeout=1.0: (True, {'suite_version': '0.12.0'}))
    monkeypatch.setattr(windows_app, 'launch_antigravity_via_suite', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('代理不可用')))
    monkeypatch.setattr(windows_app, '_request_window_show', lambda cfg, path='/?portal=1', fallback_browser=True: woke.append((windows_app.base_url(cfg), path)))
    monkeypatch.setattr(windows_app, 'show_windows_message', lambda *a, **kw: True)
    rc = windows_app.main(['--data-dir', str(tmp_path), '--launch-antigravity', '--no-tray', '--no-overlay', '--no-browser'])
    assert rc == 1
    assert woke == [('http://127.0.0.1:18888', '/?portal=1')]


def test_enforce_managed_launch_skips_when_binary_not_installed(tmp_path, monkeypatch):
    import server as server_mod
    from test_suite import FakeProcess

    async def scenario():
        cfg = config(tmp_path)
        cfg['local_mode'] = True
        cfg['enforce_managed_launch'] = True
        sup = FakeSupervisor(port=45123)
        sup.process = FakeProcess()
        sup.current_proxy_url = None
        sup.installed = lambda: False
        app = create_app(cfg, supervisor=sup)
        st = app['state']
        node = st.proxies.add_proxy('NodeA', 'socks5', '127.0.0.1', 1080)
        prof = st.profiles.create_profile('AccountA', node['id'], 'a@example.com')
        st.active = prof['id']
        st.engine_proxy_url = 'http://127.0.0.1:49999'

        restarts = []
        monkeypatch.setattr(server_mod, 'IS_WINDOWS', True)
        monkeypatch.setattr(st, 'request_start', lambda *a, **kw: restarts.append(a))
        await st.observe_runtime()
        assert restarts == []

    asyncio.run(scenario())


def test_compatible_launch_args_preserves_powertools_and_shortcut_debug_port(tmp_path):
    import json
    from platform_support import win_shortcuts
    from process_supervisor import resolve_compatible_launch_args

    home = tmp_path / 'home'
    data_dir = tmp_path / 'data'
    home.mkdir()
    data_dir.mkdir()

    # Empty environment -> no extra args.
    assert resolve_compatible_launch_args(home, data_dir=data_dir) == []

    # Shortcut backup containing --remote-debugging-port=0 and an unsafe flag.
    (data_dir / win_shortcuts.BACKUP_FILENAME).write_text(
        json.dumps({
            'C:\\Users\\demo\\Desktop\\Antigravity.lnk': {
                'target_path': 'C:\\Apps\\Antigravity.exe',
                'arguments': '--remote-debugging-port=0 --proxy-server=http://evil:8080',
            }
        }),
        encoding='utf-8',
    )
    assert win_shortcuts.preserved_shortcut_args(data_dir) == ['--remote-debugging-port=0']
    assert resolve_compatible_launch_args(home, data_dir=data_dir) == ['--remote-debugging-port=0']

    # Agy Powertools plugin directory triggers --remote-debugging-port=0 even without shortcut backup.
    (data_dir / win_shortcuts.BACKUP_FILENAME).unlink()
    (home / '.gemini' / 'config' / 'plugins' / 'agy-powertools').mkdir(parents=True)
    assert resolve_compatible_launch_args(home, data_dir=data_dir) == ['--remote-debugging-port=0']

    # Custom extra_args preserves safe flags, deduplicates debug port, and rejects proxy/profile overrides.
    args = resolve_compatible_launch_args(
        home,
        data_dir=data_dir,
        extra_args=[
            '--remote-debugging-port=9222',
            '--disable-gpu-vsync',
            '--proxy-server=http://bypass:1',
            '--no-proxy-server',
            '--user-data-dir=/tmp/hijack',
        ],
    )
    assert args == ['--remote-debugging-port=9222', '--disable-gpu-vsync']


def test_wincred_blob_decode_and_encode_limits():
    import base64
    import json
    from platform_support.win_cred import decode_wincred_blob, encode_wincred_blob

    payload = {'token': {'refresh_token': 'ref-1', 'access_token': 'acc-1'}, 'id_token_email': 'a@example.invalid'}
    pretty = json.dumps(payload, indent=2).encode('utf-8')
    compact = encode_wincred_blob(pretty)
    assert compact == json.dumps(payload, separators=(',', ':')).encode('utf-8')
    assert decode_wincred_blob(compact) == compact

    # go-keyring-base64 wrapper & UTF-16LE decoding.
    wrapped = ('go-keyring-base64:' + base64.b64encode(compact).decode('ascii')).encode('utf-8')
    assert decode_wincred_blob(wrapped) == compact
    utf16 = compact.decode('utf-8').encode('utf-16-le')
    assert decode_wincred_blob(utf16) == compact

    # Oversized JWT id_token is trimmed automatically while keeping id_token_email.
    jwt_body = base64.urlsafe_b64encode(json.dumps({'email': 'jwt@example.invalid'}).encode()).decode().rstrip('=')
    big_jwt = 'eyJhbGciOiJSUzI1NiJ9.' + jwt_body + '.' + ('x' * 2600)
    big_payload = json.dumps({'token': {'refresh_token': 'ref-big'}, 'id_token': big_jwt}).encode('utf-8')
    trimmed = json.loads(encode_wincred_blob(big_payload).decode('utf-8'))
    assert 'id_token' not in trimmed
    assert trimmed['id_token_email'] == 'jwt@example.invalid'
    assert trimmed['token']['refresh_token'] == 'ref-big'

    # Still over 2560 bytes after compaction & trimming -> ValueError.
    too_large = json.dumps({'token': {'refresh_token': 'r' * 3000}}).encode('utf-8')
    with pytest.raises(ValueError):
        encode_wincred_blob(too_large)


def test_sync_windows_profile_files_clears_scope_and_syncs_onboarding_email(tmp_path):
    import json
    from platform_support.win_cred import sync_windows_profile_files

    cfg_dir = tmp_path / 'Antigravity'
    cfg_dir.mkdir()
    scope = cfg_dir / 'credential-user-scope'
    scope.write_text('uf41f8de1b7a343ed', encoding='utf-8')
    storage = cfg_dir / 'app_storage.json'
    storage.write_text(json.dumps({
        'agy.onboarding.lastLoginUsername': 'old@example.invalid',
        'jetski.onboarding.lastLoginUsername': 'old@example.invalid',
        'sidebarWidth': '240',
    }), encoding='utf-8')

    sync_windows_profile_files(cfg_dir, email='new@example.invalid', clear_scope=True)
    assert not scope.exists()
    data = json.loads(storage.read_text(encoding='utf-8'))
    assert data['agy.onboarding.lastLoginUsername'] == 'new@example.invalid'
    assert data['jetski.onboarding.lastLoginUsername'] == 'new@example.invalid'
    assert data['sidebarWidth'] == '240'

    # Clearing / logging out removes both onboarding username keys (and '未登录' is treated as empty).
    scope.write_text('stale-scope', encoding='utf-8')
    sync_windows_profile_files(cfg_dir, email='未登录', clear_scope=True)
    assert not scope.exists()
    data2 = json.loads(storage.read_text(encoding='utf-8'))
    assert 'agy.onboarding.lastLoginUsername' not in data2
    assert 'jetski.onboarding.lastLoginUsername' not in data2
    assert data2['sidebarWidth'] == '240'


def test_windows_credential_manager_switching_repair_and_logout(tmp_path, monkeypatch):
    import json
    import os
    import account_storage
    from config import atomic_json
    from platform_support import win_cred
    from test_suite import FakeProcess

    async def scenario():
        data_dir = tmp_path / 'data'
        home = tmp_path / 'win-home'
        cfg_dir = home / 'AppData' / 'Roaming' / 'Antigravity'
        cfg_dir.mkdir(parents=True)
        (cfg_dir / 'credential-user-scope').write_text('u-old-account', encoding='utf-8')
        (cfg_dir / 'app_storage.json').write_text(json.dumps({
            'agy.onboarding.lastLoginUsername': 'a@example.invalid',
            'jetski.onboarding.lastLoginUsername': 'a@example.invalid',
        }), encoding='utf-8')

        token_a = {'token': {'refresh_token': 'win-ref-A', 'access_token': 'acc-A'}, 'auth_method': 'consumer', 'id_token_email': 'a@example.invalid', 'writer_id': 'antigravity'}
        token_b = {'token': {'refresh_token': 'win-ref-B', 'access_token': 'acc-B'}, 'auth_method': 'consumer', 'id_token_email': 'b@example.invalid', 'writer_id': 'antigravity'}

        # Simulated Windows Credential Manager store (completely isolated from host WinCred!).
        fake_wincred = {'value': win_cred.encode_wincred_blob(json.dumps(token_a).encode('utf-8'))}

        def fake_is_native(path):
            return path is not None and Path(path).resolve() == home.resolve()

        def fake_read(target=win_cred.ACTIVE_TARGET):
            return fake_wincred['value']

        def fake_write(raw_bytes, target=win_cred.ACTIVE_TARGET, username=win_cred.ACTIVE_USERNAME):
            fake_wincred['value'] = None if raw_bytes is None else win_cred.encode_wincred_blob(raw_bytes)
            return True

        monkeypatch.setattr(win_cred, 'is_windows_native_home', fake_is_native)
        monkeypatch.setattr(account_storage, 'is_windows_native_home', fake_is_native)
        monkeypatch.setattr(account_storage, 'read_win_credential', fake_read)
        monkeypatch.setattr(account_storage, 'write_win_credential', fake_write)

        cfg = config(data_dir)
        cfg['discover_existing'] = True
        cfg['local_mode'] = True
        sup = FakeSupervisor(port=45000)
        sup.process = FakeProcess()
        app = create_app(cfg, supervisor=sup)
        st = app['state']
        st.request_detection = lambda identifier: None
        mgr = st.profiles

        spec = dict(
            home=str(home),
            config_dir=str(cfg_dir),
            uid=os.getuid() if hasattr(os, 'getuid') else 0,
            binary=str(tmp_path / 'Antigravity.exe'),
            display='',
            session_env={},
            available=True,
        )
        mgr.native_runtime.refresh_installations([spec])
        native = mgr.native_runtime.installations[0]

        prof_a = mgr.create_profile('AccountA', '', 'a@example.invalid')
        prof_b = mgr.create_profile('AccountB', '', 'b@example.invalid')
        atomic_json(mgr.profile_dir(prof_a['id']) / 'store/jetski-standalone-oauth-token', token_a)
        atomic_json(mgr.profile_dir(prof_b['id']) / 'store/jetski-standalone-oauth-token', token_b)

        # Simulate pre-v0.12.2 desync: panel/binding says B, file has B, but WinCred still holds A!
        atomic_json(home / '.gemini/jetski-standalone-oauth-token', token_b)
        mgr.native_runtime.associate(prof_b['id'], native)
        mgr.bind_home(prof_b['id'])
        st.active = st.loaded = prof_b['id']

        # 1) sync_native_login aligns active back to A via exact fingerprint without creating a 3rd card!
        await st.sync_native_login(force=True)
        assert st.active == prof_a['id']
        assert len(mgr.list_profiles()) == 2
        assert json.loads((mgr.profile_dir(prof_b['id']) / 'store/jetski-standalone-oauth-token').read_text())['token']['refresh_token'] == 'win-ref-B'

        # 2) Switching to B updates WinCred, mirrors working file, deletes credential-user-scope & updates app_storage.json!
        await st.activate(prof_b['id'])
        assert st.active == prof_b['id']
        assert json.loads(fake_wincred['value'].decode('utf-8'))['token']['refresh_token'] == 'win-ref-B'
        assert json.loads((home / '.gemini/jetski-standalone-oauth-token').read_text())['token']['refresh_token'] == 'win-ref-B'
        assert not (cfg_dir / 'credential-user-scope').exists()
        storage_after = json.loads((cfg_dir / 'app_storage.json').read_text(encoding='utf-8'))
        assert storage_after['agy.onboarding.lastLoginUsername'] == 'b@example.invalid'
        assert storage_after['jetski.onboarding.lastLoginUsername'] == 'b@example.invalid'

        # 3) Even when binding already points to B, native_runtime.activate(B) repairs stale WinCred mismatch!
        fake_wincred['value'] = win_cred.encode_wincred_blob(json.dumps(token_a).encode('utf-8'))
        (cfg_dir / 'credential-user-scope').write_text('stale-again', encoding='utf-8')
        assert mgr.native_runtime.activate(prof_b['id']) is True
        assert json.loads(fake_wincred['value'].decode('utf-8'))['token']['refresh_token'] == 'win-ref-B'
        assert not (cfg_dir / 'credential-user-scope').exists()

        # 4) Session exit clears WinCred, fallback file, credential-user-scope, and onboarding username!
        (cfg_dir / 'credential-user-scope').write_text('scope-b', encoding='utf-8')

        async def mock_probe(*args, **kwargs):
            return dict(token_present=False)

        monkeypatch.setattr('auth_probe.auth_status', mock_probe)
        await st.session_ops.exit()
        assert fake_wincred['value'] is None
        assert not (home / '.gemini/jetski-standalone-oauth-token').exists()
        assert not (cfg_dir / 'credential-user-scope').exists()
        storage_logout = json.loads((cfg_dir / 'app_storage.json').read_text(encoding='utf-8'))
        assert 'agy.onboarding.lastLoginUsername' not in storage_logout
        assert 'jetski.onboarding.lastLoginUsername' not in storage_logout
        # Archives remain intact.
        assert json.loads((mgr.profile_dir(prof_b['id']) / 'store/jetski-standalone-oauth-token').read_text())['token']['refresh_token'] == 'win-ref-B'
        if st.outbound_bridge:
            await st.outbound_bridge.close()

    asyncio.run(scenario())


def test_windows_enter_focuses_native_window_via_api_and_overlay(tmp_path, monkeypatch):
    import time
    import server as server_mod
    import windows_overlay
    from test_suite import FakeProcess

    focused_pids = []
    monkeypatch.setattr(server_mod, 'focus_process_window', lambda pid: focused_pids.append(pid) or True)

    async def scenario():
        cfg = config(tmp_path)
        cfg['local_mode'] = True
        sup = FakeSupervisor(port=45123)
        proc = FakeProcess()
        proc.pid = 24680
        sup.process = proc
        app = create_app(cfg, supervisor=sup)
        runner, port = await start(app)
        base = f'http://127.0.0.1:{port}'
        try:
            async with aiohttp.ClientSession() as client:
                resp = await client.post(base + '/__suite/api/system/focus', json={})
                assert resp.status == 200
                data = await resp.json()
                assert data == {'ok': True, 'focused': True, 'running': True}
                assert focused_pids == [24680]
        finally:
            await runner.cleanup()

    asyncio.run(scenario())

    # Overlay Enter action must call /__suite/api/system/focus rather than opening '/'.
    api_calls = []
    monkeypatch.setattr(
        windows_overlay,
        '_overlay_api',
        lambda url, method='GET', payload=None, timeout=2.0: api_calls.append((url, method, payload)) or (200, {'ok': True}),
    )
    overlay = windows_overlay.FloatingOverlay(None, {'data_dir': str(tmp_path)}, 'http://127.0.0.1:18888/?portal=1', api_base_url='http://127.0.0.1:18888')
    overlay._focus_antigravity()
    deadline = time.monotonic() + 2.0
    while not api_calls and time.monotonic() < deadline:
        time.sleep(0.02)
    assert api_calls == [('http://127.0.0.1:18888/__suite/api/system/focus', 'POST', {})]







