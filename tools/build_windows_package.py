"""Build Windows --onedir portable ZIP and Inno Setup installer for Antigravity Suite."""
import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Dynamically imported modules inside server.py, profile_manager.py, and platform_support/
HIDDEN_IMPORTS = [
    'account_storage',
    'auth_probe',
    'cli_credentials',
    'cli_launcher',
    'cli_processes',
    'cli_proxy',
    'client_assets',
    'config',
    'configure_install',
    'core_installer',
    'desktop_guard',
    'diagnostics',
    'discovery',
    'external_import',
    'gateway',
    'history_transfer',
    'installation_service',
    'login_sessions',
    'logout_protection',
    'native_control',
    'native_install_guard',
    'native_runtime',
    'oauth',
    'oauth_registration',
    'outbound_proxy',
    'privacy',
    'process_supervisor',
    'process_tracking',
    'profile_manager',
    'proxy_manager',
    'proxy_protocols',
    'quota_service',
    'restart_worker',
    'security_api',
    'server',
    'service_control',
    'service_restart',
    'session_operations',
    'shared_history',
    'singbox_runtime',
    'stream_transport',
    'suite_updater',
    'third_party_config',
    'two_factor',
    'update_worker',
    'windows_app',
    'windows_overlay',
    'windows_portal_window',
    'platform_support',
    'platform_support.fs',
    'platform_support.paths',
    'platform_support.win32',
    'platform_support.win_cred',
    'platform_support.win_shortcuts',
    'pystray._win32',
    'PIL._tkinter_finder',
    'clr',
    'pythonnet',
    'webview',
    'webview.platforms.winforms',
    'webview.platforms.edgechromium',
    'python_socks.async_.asyncio',
    'python_socks.async_.asyncio.v2',
    'qrcode.image.svg',
]


def read_version(repo_root=ROOT):
    return (Path(repo_root) / 'VERSION').read_text(encoding='utf-8').strip()


def generate_icon(ico_path):
    """Generate a crisp multi-size Windows .ico file using Pillow."""
    from PIL import Image, ImageDraw

    ico_path = Path(ico_path)
    ico_path.parent.mkdir(parents=True, exist_ok=True)
    size = 256
    image = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((16, 16, size - 16, size - 16), radius=56, fill=(15, 23, 42, 255), outline=(56, 189, 248, 255), width=12)
    draw.polygon([(128, 52), (192, 196), (160, 196), (128, 120), (96, 196), (64, 196)], fill=(56, 189, 248, 255))
    draw.rectangle((96, 152, 160, 172), fill=(52, 211, 153, 255))
    image.save(ico_path, format='ICO', sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return ico_path


def write_sha256(artifact_path):
    artifact_path = Path(artifact_path)
    digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
    checksum_path = artifact_path.with_name(artifact_path.name + '.sha256')
    checksum_path.write_text(f'{digest}  {artifact_path.name}\n', encoding='utf-8')
    return checksum_path, digest


def build_pyinstaller_command(repo_root, dist_dir, work_dir, icon_path, onedir=True):
    repo_root = Path(repo_root).resolve()
    sep = ';' if os.name == 'nt' else ':'
    cmd = [
        sys.executable, '-m', 'PyInstaller',
        '--clean', '--noconfirm', '--noconsole',
        '--onedir' if onedir else '--onefile',
        '--name', 'AntigravitySuite',
        '--icon', str(icon_path),
        '--distpath', str(dist_dir),
        '--workpath', str(work_dir),
        '--specpath', str(work_dir),
        '--add-data', f'{repo_root / "static"}{sep}static',
        '--add-data', f'{repo_root / "VERSION"}{sep}.',
        '--collect-submodules', 'aiohttp',
        '--collect-submodules', 'python_socks',
        '--collect-all', 'webview',
        '--collect-all', 'pythonnet',
        '--collect-all', 'clr_loader',
    ]
    for mod in HIDDEN_IMPORTS:
        cmd.extend(['--hidden-import', mod])
    cmd.append(str(repo_root / 'windows_app.py'))
    return cmd


def package_portable_zip(bundle_dir, output_zip):
    bundle_dir = Path(bundle_dir).resolve()
    output_zip = Path(output_zip).resolve()
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for file in sorted(bundle_dir.rglob('*')):
            if file.is_file():
                arcname = Path('AntigravitySuite') / file.relative_to(bundle_dir)
                archive.write(file, arcname.as_posix())
    return output_zip


def find_iscc():
    found = shutil.which('ISCC') or shutil.which('iscc')
    if found:
        return found
    for candidate in (
        Path(r'C:\Program Files (x86)\Inno Setup 6\ISCC.exe'),
        Path(r'C:\Program Files\Inno Setup 6\ISCC.exe'),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def build_inno_installer(repo_root, bundle_dir, output_dir, icon_path, version):
    iscc = find_iscc()
    if not iscc:
        raise RuntimeError('未找到 Inno Setup 编译器 ISCC.exe，请先安装 Inno Setup 6')
    iss = Path(repo_root).resolve() / 'packaging' / 'windows' / 'AntigravitySuite.iss'
    cmd = [
        iscc,
        f'/DAppVersion={version}',
        f'/DSourceDir={Path(bundle_dir).resolve()}',
        f'/DOutputDir={Path(output_dir).resolve()}',
        f'/DIconFile={Path(icon_path).resolve()}',
        str(iss),
    ]
    subprocess.run(cmd, check=True)
    installer = Path(output_dir).resolve() / f'AntigravitySuite-v{version}-win64-setup.exe'
    if not installer.is_file():
        raise RuntimeError(f'Inno Setup 编译完成但未找到输出文件：{installer}')
    return installer


def smoke_test_executable(exe_path):
    """Launch the built exe in headless loopback mode and verify /__suite/api/status & portal."""
    exe_path = Path(exe_path).resolve()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix='agy-exe-smoke-') as tmp:
        data_dir = Path(tmp) / 'data'
        proc = subprocess.Popen(
            [str(exe_path), '--no-tray', '--no-overlay', '--no-browser', '--port', str(port), '--data-dir', str(data_dir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            deadline = time.monotonic() + 30.0
            status_data = None
            last_error = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=3)
                    log_file = data_dir / 'suite-desktop.log'
                    log_tail = log_file.read_text(encoding='utf-8', errors='replace')[-2000:] if log_file.is_file() else ''
                    raise RuntimeError(
                        f'Exe exited early ({proc.returncode}): stdout={out.decode(errors="replace")!r} '
                        f'stderr={err.decode(errors="replace")!r} log={log_tail!r}'
                    )
                try:
                    with opener.open(f'http://127.0.0.1:{port}/__suite/api/status', timeout=2.0) as resp:
                        if resp.status == 200:
                            status_data = json.loads(resp.read().decode('utf-8'))
                            break
                except Exception as exc:
                    last_error = exc
                    time.sleep(0.3)
            if not status_data or status_data.get('local_mode') is not True:
                proc.terminate()
                try:
                    out, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, err = proc.communicate(timeout=3)
                log_file = data_dir / 'suite-desktop.log'
                log_tail = log_file.read_text(encoding='utf-8', errors='replace')[-2000:] if log_file.is_file() else ''
                raise RuntimeError(
                    f'Smoke test failed: status={status_data!r} last_error={last_error!r} '
                    f'stdout={out.decode(errors="replace")!r} stderr={err.decode(errors="replace")!r} log={log_tail!r}'
                )
            if not (data_dir / 'config.json').is_file():
                raise RuntimeError(f'Smoke test failed: --data-dir was not honored ({data_dir})')
            with opener.open(f'http://127.0.0.1:{port}/?portal=1', timeout=3.0) as resp:
                body = resp.read().decode('utf-8', errors='replace')
                if resp.status != 200 or 'Antigravity' not in body:
                    raise RuntimeError('Smoke test failed: portal page did not render')
            # Verify single-instance detection exits cleanly (0) instead of failing with port-in-use.
            second = subprocess.run(
                [str(exe_path), '--no-tray', '--no-overlay', '--no-browser', '--port', str(port), '--data-dir', str(data_dir)],
                capture_output=True, text=True, timeout=15,
            )
            if second.returncode != 0:
                raise RuntimeError(f'Smoke test failed: second launch did not exit 0 (rc={second.returncode})')
            # Verify --repair-permissions CLI succeeds on the data dir.
            repair = subprocess.run(
                [str(exe_path), '--repair-permissions', '--data-dir', str(data_dir)],
                capture_output=True, text=True, timeout=15,
            )
            if repair.returncode != 0:
                raise RuntimeError(f'Smoke test failed: --repair-permissions exited {repair.returncode}')
            # Verify embedded WebView2 + pythonnet/clr bundle loads cleanly inside frozen exe.
            wv = subprocess.run(
                [str(exe_path), '--check-webview'],
                capture_output=True, text=True, timeout=20,
            )
            if wv.returncode != 0:
                raise RuntimeError(
                    f'Smoke test failed: --check-webview exited {wv.returncode} '
                    f'stdout={wv.stdout!r} stderr={wv.stderr!r}'
                )
            print(f'Smoke test passed: {exe_path.name} served v{status_data.get("suite_version")} on port {port} (webview={wv.stdout.strip()})')
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Build Windows portable ZIP and Inno Setup installer.')
    parser.add_argument('--output', default='dist', help='Output directory for packaged artifacts.')
    parser.add_argument('--skip-installer', action='store_true', help='Build portable ZIP only without Inno Setup.')
    parser.add_argument('--smoke-test', action='store_true', help='Launch and verify the compiled executable.')
    parser.add_argument('--sing-box-bin', default='', help='Optional path to sing-box.exe to bundle under bin/sing-box.exe.')
    args = parser.parse_args(argv)

    if sys.platform != 'win32':
        raise SystemExit('Windows 可执行文件打包需要在 Windows x64 环境（如 GitHub Actions windows-latest）执行。')

    sing_box_src = None
    if args.sing_box_bin:
        sing_box_src = Path(args.sing_box_bin).expanduser().resolve()
        if not sing_box_src.is_file():
            raise SystemExit(f'指定的 sing-box 可执行文件不存在：{sing_box_src}')

    version = read_version(ROOT)
    output_dir = (ROOT / args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir = output_dir / '_build_work'
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    icon_path = generate_icon(output_dir / 'AntigravitySuite.ico')
    pyi_cmd = build_pyinstaller_command(ROOT, output_dir, work_dir, icon_path, onedir=True)
    subprocess.run(pyi_cmd, check=True)

    bundle_dir = output_dir / 'AntigravitySuite'
    exe_path = bundle_dir / 'AntigravitySuite.exe'
    if not exe_path.is_file():
        raise SystemExit(f'PyInstaller did not produce {exe_path}')

    if sing_box_src is not None:
        bundled_bin_dir = bundle_dir / 'bin'
        bundled_bin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sing_box_src, bundled_bin_dir / 'sing-box.exe')
        print(f'Bundled sing-box binary: {bundled_bin_dir / "sing-box.exe"}')

    if args.smoke_test:
        smoke_test_executable(exe_path)

    portable_zip = package_portable_zip(bundle_dir, output_dir / f'AntigravitySuite-v{version}-win64-portable.zip')
    _, zip_sha = write_sha256(portable_zip)
    print(f'Built portable ZIP: {portable_zip.name} (sha256={zip_sha})')

    if not args.skip_installer:
        installer = build_inno_installer(ROOT, bundle_dir, output_dir, icon_path, version)
        _, setup_sha = write_sha256(installer)
        print(f'Built installer EXE: {installer.name} (sha256={setup_sha})')

    shutil.rmtree(work_dir, ignore_errors=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
