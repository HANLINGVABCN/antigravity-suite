import asyncio
import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

import discovery
from desktop_guard import MARKER, WINDOW_HOOK, encode_archive, install, read_archive, restore
from logout_protection import transform_client
from platform_support import fs as platform_fs
from server import create_app
from test_existing_installation import fake_binary
from test_suite import FakeSupervisor, config, login, start

V243_FIXTURE = (
    'globalThis.AuthFixture=class {\n'
    'async loginWithRedirect(a){var b=()=>0,c=()=>0;let l=await this._lsClient.login({\n'
    'isGcpTos:a?.isGcpTos});if(this.sessionTracker.id===1){var d=\n'
    'l.authResult;d?.hasValidAuth?this.ok(d):this.fail(d);}}\n'
    'async logout(){var a=()=>0;try{this.isLoggingOut=!0;await this._lsClient.authLogout({});}finally{a();}}\n'
    '};'
)

DOLLAR_VAR_FIXTURE = (
    'globalThis.AuthFixture=class {\n'
    'async loginWithRedirect(a){let l=await this._lsClient.login({});var $r=\n'
    'l.authResult;if($r?.hasValidAuth)this.ok($r);}\n'
    'async logout(){this.isLoggingOut=!0;await this._lsClient.authLogout({});}\n'
    '};'
)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX root binary trust checks')
def test_root_binary_trust_pinpoints_owner_mode_and_allows_managed_dir_under_user_parent(tmp_path, monkeypatch):
    parent = tmp_path / 'container-config'
    managed = parent / 'suite/data/core'
    binary = fake_binary(managed)
    system_dir = tmp_path / 'opt-antigravity'
    system_bin = fake_binary(system_dir)

    monkeypatch.setattr(platform_fs.os, 'geteuid', lambda: 0)
    real_stat = Path.stat

    def make_stat(uid_map, mode_map=None):
        mode_map = mode_map or {}

        def fake_stat(self, *args, **kwargs):
            res = real_stat(self, *args, **kwargs)
            key = os.path.realpath(os.fspath(self))
            uid = uid_map.get(key, 0)
            mode = mode_map.get(key, (res.st_mode & ~0o022))
            return os.stat_result((mode, res.st_ino, res.st_dev, res.st_nlink, uid, 0, res.st_size, res.st_atime, res.st_mtime, res.st_ctime))

        return fake_stat

    # 1. Parent /opt/antigravity owned by uid 1000 -> rejected with exact path & chown hint
    monkeypatch.setattr(Path, 'stat', make_stat({str(system_dir.resolve()): 1000}))
    issue = platform_fs.root_binary_trust_issue(system_bin)
    assert issue is not None
    assert str(system_dir.resolve()) in issue
    assert 'chown root:root' in issue
    assert platform_fs.is_trusted_root_binary(system_bin) is False

    # 2. Parent /opt/antigravity group-writable -> rejected with exact path & chmod hint
    monkeypatch.setattr(Path, 'stat', make_stat({}, {str(system_dir.resolve()): stat.S_IFDIR | 0o775}))
    issue_mode = platform_fs.root_binary_trust_issue(system_bin)
    assert issue_mode is not None
    assert str(system_dir.resolve()) in issue_mode
    assert 'chmod go-w' in issue_mode

    # 3. Managed core under non-root /config ancestor -> trusted when managed_dir is passed, rejected without it
    monkeypatch.setattr(Path, 'stat', make_stat({str(parent.resolve()): 1000}))
    assert platform_fs.root_binary_trust_issue(binary, managed_dir=managed) is None
    assert platform_fs.is_trusted_root_binary(binary, managed_dir=managed) is True
    assert platform_fs.root_binary_trust_issue(binary, managed_dir=None) is not None

    # 4. Managed core itself owned by non-root -> still rejected even with managed_dir
    monkeypatch.setattr(Path, 'stat', make_stat({str(parent.resolve()): 1000, str(managed.resolve()): 1000}))
    assert platform_fs.is_trusted_root_binary(binary, managed_dir=managed) is False


@pytest.mark.skipif(os.name == 'nt', reason='POSIX discovery managed_dir and diagnostic test')
def test_discover_passes_managed_dir_and_reports_untrusted_running_binary(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    managed = data / 'core'
    managed_bin = fake_binary(managed)
    untrusted_bin = fake_binary(tmp_path / 'untrusted-opt')
    cfg = config(data)
    cfg['antigravity_bin'] = str(untrusted_bin)
    cfg['core_directory'] = str(managed)

    seen_managed_dirs = []

    def fake_trust_issue(path, managed_dir=None):
        seen_managed_dirs.append((str(Path(path).resolve()), str(Path(managed_dir).resolve()) if managed_dir else None))
        if Path(path).resolve() == untrusted_bin.resolve():
            return f'路径 {untrusted_bin.parent.resolve()} 属主为 UID 1000，非 root'
        return None

    monkeypatch.setattr(discovery, 'root_binary_trust_issue', fake_trust_issue)
    monkeypatch.setattr(discovery.shutil, 'which', lambda name: None)
    monkeypatch.setattr(discovery, 'engine_processes', lambda proc_root: [
        dict(pid=4321, ppid=1, start_time='1', state='S', uid=1000,
             executable=str(untrusted_bin.resolve()), args=[str(untrusted_bin.resolve())],
             raw=str(untrusted_bin.resolve()), env={'HOME': str(tmp_path / 'home')}),
    ])

    found = discovery.discover(cfg, proc_root=tmp_path / 'empty-proc', home_candidates=[], binary_candidates=[untrusted_bin, managed_bin])
    assert found['binary'] == str(managed_bin.resolve())
    assert any(m == str(managed.resolve()) for _, m in seen_managed_dirs)
    untrusted_report = next(r for r in found['installations'] if r['path'] == str(untrusted_bin.resolve()))
    assert untrusted_report['usable'] is False
    assert untrusted_report['code'] == 'untrusted_path'
    assert '属主为 UID 1000' in untrusted_report['reason']


def test_core_status_exposes_diagnostic_when_binary_exists_but_validation_fails(tmp_path, monkeypatch):
    async def scenario():
        data = tmp_path / 'data'
        cfg = config(data)
        cfg['discover_existing'] = True
        result = dict(
            binary=None,
            installations=[
                dict(path='/opt/antigravity/antigravity', usable=False, code='untrusted_path',
                     reason='路径 /opt/antigravity 属主为 abc (UID 1000)，非 root'),
                dict(path='/usr/share/antigravity/antigravity', usable=False, code='missing',
                     reason='没有可执行的反重力本体'),
            ],
            configurations=[],
        )
        monkeypatch.setattr(discovery, 'discover', lambda c: result)
        supervisor = FakeSupervisor()
        supervisor.adopt_existing = lambda: False
        app = create_app(cfg, supervisor=supervisor)
        runner, port = await start(app)
        url = f'http://127.0.0.1:{port}'
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, url)
                status = await (await client.get(url + '/__suite/api/system/core-status')).json()
                assert status['installed'] is False
                assert status['diagnostic']['path'] == '/opt/antigravity/antigravity'
                assert status['diagnostic']['code'] == 'untrusted_path'
                assert 'abc (UID 1000)' in status['diagnostic']['reason']

                # When truly missing, diagnostic is None
                result['installations'] = [dict(path='/opt/antigravity/antigravity', usable=False, code='missing', reason='没有可执行的反重力本体')]
                await app['state'].refresh_existing()
                status2 = await (await client.get(url + '/__suite/api/system/core-status')).json()
                assert status2['installed'] is False
                assert status2['diagnostic'] is None
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_desktop_guard_supports_v240_v243_await_load_url_and_restores_cleanly(tmp_path, monkeypatch):
    archive = tmp_path / 'client/resources/app.asar'
    archive.parent.mkdir(parents=True)
    utils_243 = (
        b'async function invokeWindowLoadUrl(win, url) {\n'
        b'    try {\n'
        b'        await win.loadURL(url);\n'
        b'    } catch (err) {}\n'
        b'}\n'
    )
    data = {
        'dist/main.js': b'"use strict";const electron = require("electron");',
        'dist/preload.js': b'"use strict";require("electron").contextBridge.exposeInMainWorld("old",{});',
        'dist/utils.js': utils_243,
    }
    original = encode_archive({'files': {}}, data)
    archive.write_bytes(original)
    binary = tmp_path / 'client/antigravity'
    binary.write_bytes(b'fixture')
    monkeypatch.setattr('discovery.engine_processes', lambda: [])

    res = install(binary, tmp_path / 'data')
    assert res['installed'] is True
    _, patched_files = read_archive(archive)
    expected_hook = f'{WINDOW_HOOK}\n        await win.loadURL(url);'.encode()
    assert expected_hook in patched_files['dist/utils.js']
    assert MARKER.encode() in patched_files['dist/main.js']

    # Idempotent even when engine is running
    patched_bytes = archive.read_bytes()
    assert install(binary, tmp_path / 'data', engine_running=True)['installed'] is True
    assert archive.read_bytes() == patched_bytes

    # Clean restore
    assert restore(tmp_path / 'data') is True
    assert archive.read_bytes() == original

    # Ambiguous utils.js containing both anchors is rejected
    ambiguous = encode_archive({'files': {}}, dict(data, **{'dist/utils.js': b'void win.loadURL(url);\nawait win.loadURL(url);'}))
    archive.write_bytes(ambiguous)
    assert install(binary, tmp_path / 'data')['installed'] is False


@pytest.mark.parametrize('fixture', [V243_FIXTURE, DOLLAR_VAR_FIXTURE])
def test_client_transform_supports_v243_multiline_auth_result_with_node_parity(fixture):
    source, supported = transform_client(fixture)
    assert supported is True
    script = Path(__file__).resolve().parents[1] / 'static/client-transform.js'
    node = 'const t=require(' + json.dumps(str(script)) + ');process.stdout.write(JSON.stringify(t.transform(' + json.dumps(fixture) + ')));'
    native = json.loads(subprocess.check_output(['node', '-e', node], text=True))
    assert native == dict(source=source, supported=True)

    execution = '''
let warnings=0,rpcs=0,begins=0,completions=0,okCalled=0;
globalThis.__AGY_SESSION__={
    warn:async()=>{warnings++},
    begin:async()=>{begins++;return 'nonce-243'},
    complete:async(n,v)=>{if(n!=='nonce-243'||!v)throw Error('bad complete');completions++}
};
''' + source + '''
(async()=>{
    const a=new AuthFixture();
    a.sessionTracker={id:1};
    a.isLoggingOut=false;
    a.ok=()=>{okCalled++};
    a.fail=()=>{throw Error('should not fail')};
    a._lsClient={authLogout:async()=>{rpcs++},login:async()=>({authResult:{hasValidAuth:true}})};
    await a.logout();
    if(warnings!==1||rpcs!==0||a.isLoggingOut)throw Error('logout leaked');
    await a.loginWithRedirect({});
    if(begins!==1||completions!==1||okCalled!==1)throw Error('login untracked');
})();
'''
    subprocess.run(['node', '-e', execution], check=True)


def test_native_main_supports_http_hub_bootstrap_url_and_blocks_logout(tmp_path):
    root = Path(__file__).resolve().parents[1]
    native_main_src = (root / 'static/native-main.js').read_text(encoding='utf-8')
    native_main_src = native_main_src.replace('__AGY_BOOTSTRAP__', json.dumps('/* boot */'))
    native_main_src = native_main_src.replace('__AGY_DOCK__', json.dumps('/* dock */'))
    (tmp_path / 'suite-native-main.js').write_text(native_main_src, encoding='utf-8')
    (tmp_path / 'suite-client-transform.js').write_bytes((root / 'static/client-transform.js').read_bytes())

    harness = f'''
const http = require('node:http');
const Module = require('node:module');
const fixture = {json.dumps(V243_FIXTURE)};
let beforeRequestFilter = null, beforeRequestHandler = null, schemeHandler = null, destroyedListeners = 0;
const privilegedCalls = [];
const fakeSession = {{
    protocol: {{ handle: (scheme, fn) => {{ if (scheme === 'agy-suite') schemeHandler = fn; }} }},
    webRequest: {{ onBeforeRequest: (filter, fn) => {{ beforeRequestFilter = filter; beforeRequestHandler = fn; }} }},
}};
const fakeElectron = {{
    app: {{ isReady: () => false, on: () => {{}}, whenReady: () => Promise.resolve(), quit: () => {{}} }},
    session: {{ defaultSession: fakeSession }},
    protocol: {{ registerSchemesAsPrivileged: (schemes) => {{ privilegedCalls.push(schemes); }} }},
    ipcMain: {{ handle: () => {{}} }},
    shell: {{ openExternal: () => Promise.resolve() }},
    webContents: {{ fromId: () => ({{ executeJavaScript: () => Promise.resolve() }}) }},
}};
const origLoad = Module._load;
Module._load = function(req, parent, isMain) {{
    if (req === 'electron') return fakeElectron;
    return origLoad.apply(this, arguments);
}};
const nativeMain = require({json.dumps(str(tmp_path / 'suite-native-main.js'))});
nativeMain.install();
// Simulate Antigravity v2.43.1 dist/customScheme.js calling registerSchemesAsPrivileged synchronously
fakeElectron.protocol.registerSchemesAsPrivileged([{{ scheme: 'plugin', privileges: {{ standard: true }} }}]);
fakeElectron.app.isReady = () => true;
const server = http.createServer((req, res) => {{
    res.writeHead(200, {{'Content-Type': 'application/javascript'}});
    res.end(fixture);
}});
server.listen(0, '127.0.0.1', async () => {{
    try {{
        if (privilegedCalls.length !== 1) throw new Error('expected single merged registerSchemesAsPrivileged call, got ' + privilegedCalls.length);
        const schemeNames = privilegedCalls[0].map(s => s.scheme);
        if (!schemeNames.includes('plugin') || !schemeNames.includes('agy-suite')) {{
            throw new Error('merged schemes missing entries: ' + JSON.stringify(schemeNames));
        }}
        const port = server.address().port;
        const win = {{
            webContents: {{
                id: 7,
                session: fakeSession,
                once: (ev) => {{ if (ev === 'destroyed') destroyedListeners++; }},
            }},
        }};
        // Register twice (simulates Hub reload / port refresh) with HTTP + #t= bootstrap fragment
        nativeMain.registerWindow(win, `http://127.0.0.1:${{port}}/#t=bootstrap-secret`);
        nativeMain.registerWindow(win, `http://127.0.0.1:${{port}}/#t=bootstrap-secret-2`);
        if (destroyedListeners !== 1) throw new Error('duplicate destroyed listener: ' + destroyedListeners);
        if (!beforeRequestFilter.urls.includes('http://127.0.0.1:*/*')) throw new Error('missing http filter');

        let scriptDecision = null;
        beforeRequestHandler({{
            url: `http://127.0.0.1:${{port}}/main.js?v=ab5ba791`,
            resourceType: 'script',
            webContentsId: 7,
        }}, d => {{ scriptDecision = d; }});
        if (scriptDecision?.redirectURL !== `agy-suite://client/${{port}}/main.js?window=7`) {{
            throw new Error('bad redirect: ' + JSON.stringify(scriptDecision));
        }}

        const resp = await schemeHandler({{ url: scriptDecision.redirectURL }});
        const text = await resp.text();
        if (!text.includes('__AGY_SESSION_GUARD_V2__') || !text.includes('/* boot */')) {{
            throw new Error('main.js was not guarded over HTTP');
        }}

        let logoutDecision = null;
        beforeRequestHandler({{
            url: `http://127.0.0.1:${{port}}/exa.language_server_pb.LanguageServerService/AuthLogout`,
            resourceType: 'xhr',
            webContentsId: 7,
        }}, d => {{ logoutDecision = d; }});
        if (!logoutDecision?.cancel) throw new Error('HTTP AuthLogout was not cancelled');
    }} finally {{
        server.close();
    }}
}});
'''
    subprocess.run(['node', '-e', harness], check=True)
