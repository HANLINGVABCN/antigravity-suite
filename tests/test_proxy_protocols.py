"""Comprehensive tests for native anti-censorship protocols, chained proxies, and sing-box runtime."""
from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import atomic_json
from outbound_proxy import (
    OutboundProxy,
    ProxyPortBindError,
    STABLE_PROXY_PORT_MAX,
    STABLE_PROXY_PORT_MIN,
    allocate_loopback_port,
    is_port_bind_oserror,
    is_singbox_port_bind_error,
)
from profile_manager import ProfileManager
from proxy_manager import MAX_CHAIN_DEPTH, ProxyManager
from proxy_protocols import (
    SUPPORTED_PROTOCOLS,
    build_link,
    build_singbox_config,
    build_singbox_outbounds,
    chain_signature,
    has_secret,
    node_to_singbox_outbound,
    parse_link,
    public_node,
    redact_config,
    split_import_lines,
    sync_name,
)
from singbox_runtime import SingBoxBridge, SingBoxManager

try:
    import aiohttp
except ImportError:
    aiohttp = None


SAMPLE_UUID = '550e8400-e29b-41d4-a716-446655440000'
SAMPLE_UUID_2 = '11111111-2222-3333-4444-555555555555'


def _make_fake_singbox(tmp_path: Path, version: str = '1.12.4', fail_on_run: bool = False) -> Path:
    """Create a tiny cross-platform Python-backed fake sing-box executable for lifecycle tests."""
    script = tmp_path / 'fake-sing-box.py'
    script.write_text(
        'import json, os, signal, socket, sys, time\n'
        f'VERSION = {version!r}\n'
        f'FAIL = {fail_on_run!r}\n'
        'if len(sys.argv) >= 2 and sys.argv[1] == "version":\n'
        '    print(f"sing-box version {VERSION}")\n'
        '    sys.exit(0)\n'
        'if len(sys.argv) >= 4 and sys.argv[1] == "run" and sys.argv[2] == "-c":\n'
        '    cfg_path = sys.argv[3]\n'
        '    with open(cfg_path, "r", encoding="utf-8") as f:\n'
        '        cfg = json.load(f)\n'
        '    if FAIL:\n'
        '        pwd = ""\n'
        '        for ob in cfg.get("outbounds", []):\n'
        '            pwd = ob.get("password") or ob.get("uuid") or pwd\n'
        '        sys.stderr.write(f"fatal: bad credential {pwd}\\n")\n'
        '        sys.stderr.flush()\n'
        '        sys.exit(2)\n'
        '    marker = os.environ.get("FAKE_SB_CAPTURE")\n'
        '    if marker:\n'
        '        with open(marker, "w", encoding="utf-8") as out:\n'
        '            json.dump({"argv": sys.argv, "cfg": cfg, "mode": os.stat(cfg_path).st_mode & 0o777}, out)\n'
        '    port = int(cfg["inbounds"][0]["listen_port"])\n'
        '    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n'
        '    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n'
        '    srv.bind(("127.0.0.1", port))\n'
        '    srv.listen(8)\n'
        '    srv.settimeout(0.2)\n'
        '    running = True\n'
        '    def stop(*_a):\n'
        '        global running\n'
        '        running = False\n'
        '    signal.signal(signal.SIGTERM, stop)\n'
        '    signal.signal(signal.SIGINT, stop)\n'
        '    try:\n'
        '        while running:\n'
        '            try:\n'
        '                conn, _ = srv.accept()\n'
        '                conn.close()\n'
        '            except socket.timeout:\n'
        '                pass\n'
        '    finally:\n'
        '        srv.close()\n'
        '    sys.exit(0)\n'
        'sys.exit(1)\n',
        encoding='utf-8',
    )
    if os.name == 'nt':
        wrapper = tmp_path / 'sing-box.cmd'
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding='utf-8')
        return wrapper
    wrapper = tmp_path / 'sing-box'
    wrapper.write_text(f'#!{sys.executable}\nimport runpy, sys\nrunpy.run_path({str(script)!r}, run_name="__main__")\n', encoding='utf-8')
    wrapper.chmod(0o755)
    return wrapper


def test_vless_reality_and_transports_roundtrip_and_singbox():
    reality_link = (
        f'vless://{SAMPLE_UUID}@vless.example.com:443'
        '?encryption=none&flow=xtls-rprx-vision&security=reality'
        '&sni=www.microsoft.com&fp=chrome&pbk=PUBKEY12345&sid=a1b2c3&spx=%2F&type=tcp#VLESS-Reality'
    )
    node = parse_link(reality_link)
    assert node['protocol'] == 'vless'
    assert node['name'] == 'VLESS-Reality'
    assert node['host'] == 'vless.example.com'
    assert node['port'] == 443
    assert node['config']['uuid'] == SAMPLE_UUID
    assert node['config']['security'] == 'reality'
    assert node['config']['flow'] == 'xtls-rprx-vision'
    assert node['config']['pbk'] == 'PUBKEY12345'
    assert node['config']['sid'] == 'a1b2c3'

    rebuilt = build_link(node)
    reparsed = parse_link(rebuilt)
    assert reparsed == node

    ob = node_to_singbox_outbound(node, 'hop-0')
    assert ob['type'] == 'vless'
    assert ob['uuid'] == SAMPLE_UUID
    assert ob['flow'] == 'xtls-rprx-vision'
    assert ob['tls']['enabled'] is True
    assert ob['tls']['server_name'] == 'www.microsoft.com'
    assert ob['tls']['utls'] == {'enabled': True, 'fingerprint': 'chrome'}
    assert ob['tls']['reality'] == {'enabled': True, 'public_key': 'PUBKEY12345', 'short_id': 'a1b2c3'}

    ws_link = (
        f'vless://{SAMPLE_UUID}@[2001:db8::9]:8443'
        '?security=tls&sni=cdn.example.com&alpn=h2,http/1.1&allowInsecure=1'
        '&type=ws&host=ws.example.com&path=%2Fray%3Fed%3D2048&packetEncoding=xudp#VLESS-WS'
    )
    ws_node = parse_link(ws_link)
    assert ws_node['host'] == '2001:db8::9'
    assert ws_node['config']['transport'] == 'ws'
    assert ws_node['config']['alpn'] == ['h2', 'http/1.1']
    assert ws_node['config']['insecure'] is True
    ws_ob = node_to_singbox_outbound(ws_node, 'hop-0')
    assert ws_ob['transport']['type'] == 'ws'
    assert ws_ob['transport']['path'] == '/ray'
    assert ws_ob['transport']['max_early_data'] == 2048
    assert ws_ob['transport']['headers'] == {'Host': 'ws.example.com'}
    assert ws_ob['packet_encoding'] == 'xudp'

    grpc_node = parse_link(f'vless://{SAMPLE_UUID}@g.example:443?security=tls&type=grpc&serviceName=mygrpc&mode=multi#G')
    assert node_to_singbox_outbound(grpc_node, 'hop-0')['transport'] == {'type': 'grpc', 'service_name': 'mygrpc'}

    hu_node = parse_link(f'vless://{SAMPLE_UUID}@h.example:443?security=tls&type=httpupgrade&path=%2Fup&host=up.example#HU')
    assert node_to_singbox_outbound(hu_node, 'hop-0')['transport'] == {'type': 'httpupgrade', 'path': '/up', 'host': 'up.example'}

    xhttp_node = parse_link(f'vless://{SAMPLE_UUID}@x.example:443?security=tls&type=xhttp&path=%2Fx&host=x.example&mode=auto#XH')
    assert xhttp_node['config']['transport'] == 'xhttp'
    assert node_to_singbox_outbound(xhttp_node, 'hop-0')['transport']['type'] == 'http'


def test_hysteria2_tuic_trojan_vmess_anytls_shadowsocks_roundtrip_and_singbox():
    # Hysteria2 (hy2 alias + obfs + mport + up/down)
    hy2 = parse_link(
        'hy2://user:superSecret@hy2.example.com:443/'
        '?sni=hy2.example.com&insecure=1&obfs=salamander&obfs-password=OBFS_KEY'
        '&alpn=h3&pinSHA256=AA:BB&up=50&down=300&mport=20000-30000#HY2'
    )
    assert hy2['protocol'] == 'hysteria2'
    assert hy2['password'] == 'user:superSecret'
    assert hy2['config']['obfs'] == 'salamander'
    assert hy2['config']['obfs_password'] == 'OBFS_KEY'
    assert hy2['config']['up_mbps'] == 50 and hy2['config']['down_mbps'] == 300
    assert hy2['config']['mport'] == '20000-30000'
    assert parse_link(build_link(hy2)) == hy2
    hy2_ob = node_to_singbox_outbound(hy2, 'hop-0')
    assert hy2_ob['type'] == 'hysteria2'
    assert hy2_ob['obfs'] == {'type': 'salamander', 'password': 'OBFS_KEY'}
    assert hy2_ob['server_ports'] == ['20000:30000']
    assert hy2_ob['tls']['insecure'] is True

    # TUIC v5
    tuic = parse_link(
        f'tuic://{SAMPLE_UUID}:tuicPass@tuic.example.com:8443'
        '?congestion_control=bbr&udp_relay_mode=native&sni=tuic.example.com'
        '&alpn=h3&allow_insecure=1&disable_sni=1&zero_rtt_handshake=1#TUIC5'
    )
    assert tuic['protocol'] == 'tuic'
    assert tuic['config']['uuid'] == SAMPLE_UUID and tuic['password'] == 'tuicPass'
    assert tuic['config']['zero_rtt_handshake'] is True and tuic['config']['disable_sni'] is True
    assert parse_link(build_link(tuic)) == tuic
    tuic_ob = node_to_singbox_outbound(tuic, 'hop-0')
    assert tuic_ob['type'] == 'tuic' and tuic_ob['zero_rtt_handshake'] is True
    assert tuic_ob['tls']['disable_sni'] is True and 'server_name' not in tuic_ob['tls']

    # Trojan
    trojan = parse_link(
        'trojan://troj%40Pass@trojan.example.com:443'
        '?sni=trojan.example.com&fp=firefox&alpn=h2&allowInsecure=1&type=ws&path=%2Ftr&host=cdn.tr#TrojanWS'
    )
    assert trojan['protocol'] == 'trojan' and trojan['password'] == 'troj@Pass'
    assert parse_link(build_link(trojan)) == trojan
    tr_ob = node_to_singbox_outbound(trojan, 'hop-0')
    assert tr_ob['type'] == 'trojan' and tr_ob['tls']['utls']['fingerprint'] == 'firefox'
    assert tr_ob['transport']['type'] == 'ws'

    # VMess base64 JSON + sync_name + URI form
    vmess_json = {
        'v': '2', 'ps': 'VMess原始名', 'add': 'vmess.example.com', 'port': '443',
        'id': SAMPLE_UUID, 'aid': '0', 'scy': 'aes-128-gcm', 'net': 'ws',
        'type': 'none', 'host': 'vm.cdn', 'path': '/vm', 'tls': 'tls',
        'sni': 'vmess.example.com', 'fp': 'safari', 'alpn': 'http/1.1', 'allowInsecure': True,
    }
    vmess_b64_link = 'vmess://' + base64.b64encode(json.dumps(vmess_json).encode('utf-8')).decode('ascii')
    vmess = parse_link(vmess_b64_link)
    assert vmess['protocol'] == 'vmess' and vmess['name'] == 'VMess原始名'
    assert vmess['config']['uuid'] == SAMPLE_UUID and vmess['config']['cipher'] == 'aes-128-gcm'
    assert parse_link(build_link(vmess)) == vmess
    renamed_vmess_link = sync_name(build_link(vmess), 'VMess原始名', 'VMess新名称')
    assert parse_link(renamed_vmess_link)['name'] == 'VMess新名称'
    # URI form VMess
    vmess_uri = parse_link(f'vmess://{SAMPLE_UUID_2}@vm2.example.com:443?security=tls&scy=chacha20-poly1305&type=grpc&serviceName=vsvc#VMURI')
    assert vmess_uri['config']['uuid'] == SAMPLE_UUID_2 and vmess_uri['config']['transport'] == 'grpc'
    assert node_to_singbox_outbound(vmess_uri, 'hop-0')['security'] == 'chacha20-poly1305'

    # AnyTLS
    anytls = parse_link(
        'anytls://anyPass%231@any.example.com:8443'
        '?sni=any.example.com&alpn=h2&fp=chrome&insecure=1'
        '&idle_session_check_interval=30s&idle_session_timeout=60s&min_idle_session=2#AnyTLS'
    )
    assert anytls['protocol'] == 'anytls' and anytls['password'] == 'anyPass#1'
    assert anytls['config']['min_idle_session'] == 2
    assert parse_link(build_link(anytls)) == anytls
    any_ob = node_to_singbox_outbound(anytls, 'hop-0')
    assert any_ob['type'] == 'anytls' and any_ob['idle_session_timeout'] == '60s' and any_ob['min_idle_session'] == 2

    # Shadowsocks SIP002 base64, plain SS-2022, legacy base64, and invalid rejection
    ss_b64_cred = base64.urlsafe_b64encode(b'aes-256-gcm:ssSecret123').decode('ascii').rstrip('=')
    ss1 = parse_link(f'ss://{ss_b64_cred}@ss1.example.com:8388/?plugin=obfs-local%3Bobfs%3Dhttp&uot=1#SS1')
    assert ss1['protocol'] == 'shadowsocks' and ss1['password'] == 'ssSecret123'
    assert ss1['config']['method'] == 'aes-256-gcm' and ss1['config']['plugin'] == 'obfs-local'
    assert ss1['config']['plugin_opts'] == 'obfs=http' and ss1['config']['uot'] is True
    assert parse_link(build_link(ss1)) == ss1
    ss_ob = node_to_singbox_outbound(ss1, 'hop-0')
    assert ss_ob['type'] == 'shadowsocks' and ss_ob['udp_over_tcp'] is True

    ss2022 = parse_link('ss://2022-blake3-aes-128-gcm:c2VjcmV0a2V5MTIzNDU2Nw%3D%3D@ss2.example.com:9000#SS2022')
    assert ss2022['config']['method'] == '2022-blake3-aes-128-gcm'
    assert ss2022['password'] == 'c2VjcmV0a2V5MTIzNDU2Nw=='

    legacy_b64 = base64.b64encode(b'chacha20-ietf-poly1305:legPass@ss3.example.com:8388').decode('ascii')
    ss3 = parse_link(f'ss://{legacy_b64}#SSLegacy')
    assert ss3['config']['method'] == 'chacha20-ietf-poly1305' and ss3['password'] == 'legPass' and ss3['host'] == 'ss3.example.com'

    with pytest.raises(ValueError):
        parse_link('ss://unsupported')


def test_base64_subscription_batch_import_and_redaction(tmp_path):
    raw_lines = '\n'.join([
        f'vless://{SAMPLE_UUID}@v.example:443?security=reality&pbk=PUBKEY&sni=www.bing.com#SubVLESS',
        'hy2://hySecret@h.example:443/?obfs=salamander&obfs-password=obfsSecret&sni=h.example#SubHY2',
        'socks5://u:p@s.example:1080#SubSocks',
    ])
    sub_blob = base64.b64encode(raw_lines.encode('utf-8')).decode('ascii')
    assert len(split_import_lines(sub_blob)) == 3

    mgr = ProxyManager(tmp_path)
    nodes = mgr.import_links(sub_blob)
    assert len(nodes) == 3

    # Verify secret redaction strips password, uuid, obfs_password, private_key
    for node in nodes:
        pub = mgr.public_proxy(node, reveal_password=False)
        dumped = json.dumps(pub, ensure_ascii=False)
        assert SAMPLE_UUID not in dumped
        assert 'hySecret' not in dumped
        assert 'obfsSecret' not in dumped
        assert 'password' not in pub
        assert pub['has_secret'] is True
    hy2_pub = mgr.public_proxy(nodes[1], reveal_password=False)
    assert hy2_pub['config']['obfs'] == 'salamander'
    assert hy2_pub['config'].get('has_obfs_password') is True
    assert 'obfs_password' not in hy2_pub['config']
    # Nested secret redaction check (e.g. reality.private_key)
    redacted = redact_config({'sni': 'ok.com', 'auth': 'topsecret', 'reality': {'public_key': 'PUB', 'private_key': 'PRIV'}})
    assert redacted == {'sni': 'ok.com', 'reality': {'public_key': 'PUB'}}


def test_chained_proxies_detour_cycle_and_depth_validation(tmp_path):
    mgr = ProxyManager(tmp_path)
    jump = mgr.add_proxy('日本跳板', 'vless', 'jp.example.com', 443, config={
        'uuid': SAMPLE_UUID, 'security': 'reality', 'pbk': 'PUB1', 'sni': 'www.microsoft.com',
    })
    mid = mgr.add_proxy('香港中转', 'trojan', 'hk.example.com', 443, password='hkPwd', config={'sni': 'hk.example.com'}, upstream_proxy_id=jump['id'])
    landing = mgr.add_proxy('台湾家宽落地', 'socks5', 'tw.example.com', 1080, 'twUser', 'twPass', upstream_proxy_id=mid['id'])

    chain = mgr.resolve_chain(landing['id'])
    assert [n['id'] for n in chain] == [jump['id'], mid['id'], landing['id']]

    target = mgr.resolve_target(landing['id'])
    assert target['requires_singbox'] is True
    outbounds = target['singbox_outbounds']
    assert [ob['tag'] for ob in outbounds] == ['hop-0', 'hop-1', 'hop-2']
    assert 'detour' not in outbounds[0]
    assert outbounds[1]['detour'] == 'hop-0'
    assert outbounds[2]['detour'] == 'hop-1'
    assert outbounds[2]['type'] == 'socks' and outbounds[2]['username'] == 'twUser'

    # Self-reference & cycle detection
    with pytest.raises(ValueError, match='自身'):
        mgr.update_proxy(jump['id'], {'upstream_proxy_id': jump['id']})
    with pytest.raises(ValueError, match='循环'):
        mgr.update_proxy(jump['id'], {'upstream_proxy_id': landing['id']})
    with pytest.raises(ValueError, match='不存在'):
        mgr.add_proxy('坏跳板', 'http', 'x.example', 8080, upstream_proxy_id='nonexistent')

    # Max depth enforcement (MAX_CHAIN_DEPTH == 4)
    hop4 = mgr.add_proxy('第4跳', 'http', 'h4.example', 8080, upstream_proxy_id=landing['id'])
    assert len(mgr.resolve_chain(hop4['id'])) == MAX_CHAIN_DEPTH
    with pytest.raises(ValueError, match='跳'):
        mgr.add_proxy('第5跳', 'http', 'h5.example', 8080, upstream_proxy_id=hop4['id'])

    # Transitive membership & signature sensitivity to jump edits
    assert mgr.chain_contains(landing['id'], jump['id']) is True
    assert mgr.chain_contains(jump['id'], landing['id']) is False
    sig_before = mgr.resolve_target(landing['id'])['signature']
    mgr.update_proxy(jump['id'], {'host': 'jp2.example.com'})
    sig_after = mgr.resolve_target(landing['id'])['signature']
    assert sig_before != sig_after


def test_profile_export_import_preserves_chained_advanced_proxy(tmp_path):
    src_data = tmp_path / 'src'
    src_profiles = ProfileManager(src_data, src_data / 'profiles')
    src_proxies = ProxyManager(src_data)
    jump = src_proxies.add_proxy('日本VLESS跳板', 'vless', 'jp.example', 443, config={
        'uuid': SAMPLE_UUID, 'security': 'reality', 'pbk': 'PUBKEY', 'sni': 'www.microsoft.com',
    })
    landing = src_proxies.add_proxy('台湾家宽SOCKS5', 'socks5', 'tw.example', 1080, 'twu', 'twSecret', upstream_proxy_id=jump['id'])
    prof = src_profiles.create_profile('台湾主力号', landing['id'])
    (src_profiles.profile_dir(prof['id']) / 'store/jetski-standalone-oauth-token').write_text('{"ok":true}')

    archive_path = tmp_path / 'chained.tar.gz'
    payload = src_proxies.export_node_payload(landing)
    src_profiles.export_profile(prof['id'], archive_path, payload)

    # Archive still uses single profile/proxy.json
    with tarfile.open(archive_path, 'r:gz') as tf:
        assert 'profile/proxy.json' in tf.getnames()
        raw_proxy = json.load(tf.extractfile('profile/proxy.json'))
        assert len(raw_proxy['upstream_chain']) == 1 and raw_proxy['upstream_chain'][0]['id'] == jump['id']

    dst_data = tmp_path / 'dst'
    dst_profiles = ProfileManager(dst_data, dst_data / 'profiles')
    dst_proxies = ProxyManager(dst_data)

    # Preview redacts ALL secrets and shows chain_names
    preview = dst_profiles.inspect_import(archive_path)
    preview_str = json.dumps(preview, ensure_ascii=False)
    assert SAMPLE_UUID not in preview_str and 'twSecret' not in preview_str
    assert preview['proxy']['chain_names'] == ['日本VLESS跳板', '台湾家宽SOCKS5']

    # Import remaps and preserves full chain
    imported = dst_profiles.import_profile(archive_path, dst_proxies, include_proxy=True)
    chain = dst_proxies.resolve_chain(imported['proxy_id'])
    assert [h['name'] for h in chain] == ['日本VLESS跳板', '台湾家宽SOCKS5']
    assert chain[0]['config']['uuid'] == SAMPLE_UUID
    assert chain[1]['password'] == 'twSecret'

    # Re-importing the exact same package reuses nodes without duplicating
    again = dst_profiles.import_profile(archive_path, dst_proxies, include_proxy=True)
    assert again['proxy_id'] == imported['proxy_id']
    assert len(dst_proxies.list_proxies()) == 2


def test_singbox_bridge_lifecycle_config_security_and_error_redaction(tmp_path, monkeypatch):
    fake_bin = _make_fake_singbox(tmp_path, version='1.12.4', fail_on_run=False)
    capture_file = tmp_path / 'captured.json'
    monkeypatch.setenv('FAKE_SB_CAPTURE', str(capture_file))

    mgr = ProxyManager(tmp_path)
    jump = mgr.add_proxy('Jump', 'hysteria2', 'jp.example', 443, password='hy2SecretPassword', config={'sni': 'jp.example'})
    landing = mgr.add_proxy('Land', 'socks5', 'tw.example', 1080, 'u', 'socksSecretPwd', upstream_proxy_id=jump['id'])
    target = mgr.resolve_target(landing['id'])

    sb_mgr = SingBoxManager(tmp_path, {'sing_box_bin': str(fake_bin)})
    st = sb_mgr.status()
    assert st['available'] is True and st['source'] == 'config' and st['version'] == '1.12.4'

    async def run_bridge():
        bridge = OutboundProxy(target, data_dir=tmp_path, config={'sing_box_bin': str(fake_bin)})
        async with bridge:
            assert bridge.url and bridge.url.startswith('http://127.0.0.1:')
            assert bridge.is_alive() is True
            cfg_path = bridge._singbox._config_path
            assert cfg_path is not None and cfg_path.is_file()
        # After close: process dead and temp config removed
        assert bridge.is_alive() is False
        assert not cfg_path.exists()

    asyncio.run(run_bridge())

    captured = json.loads(capture_file.read_text(encoding='utf-8'))
    # Secrets MUST NOT appear in argv
    argv_joined = ' '.join(captured['argv'])
    assert 'hy2SecretPassword' not in argv_joined and 'socksSecretPwd' not in argv_joined
    if os.name == 'posix':
        assert captured['mode'] == 0o600
    assert captured['cfg']['route']['final'] == 'hop-1'
    assert captured['cfg']['route']['default_domain_resolver'] == 'local-dns'
    assert captured['cfg']['outbounds'][1]['detour'] == 'hop-0'

    # Failure stderr redacts secrets
    fail_dir = tmp_path / 'fail'
    fail_dir.mkdir()
    fail_bin = _make_fake_singbox(fail_dir, version='1.12.4', fail_on_run=True)

    async def run_fail():
        with pytest.raises(ValueError) as exc:
            async with SingBoxBridge(target, data_dir=tmp_path, config={'sing_box_bin': str(fail_bin)}):
                pass
        assert 'hy2SecretPassword' not in str(exc.value)
        assert '***' in str(exc.value)

    asyncio.run(run_fail())

    # 1.11 config omits 1.12-only dns/default_domain_resolver
    cfg_111 = build_singbox_config(target['chain'], 18080, singbox_version=(1, 11, 8))
    assert 'dns' not in cfg_111 and 'default_domain_resolver' not in cfg_111['route']


def test_singbox_manager_archive_extraction_and_install_atomicity(tmp_path, monkeypatch):
    """Verify safe tar.gz/zip extraction, symlink rejection, and atomic version-checked install."""
    import singbox_runtime

    src_dir = tmp_path / 'src'
    src_dir.mkdir()
    fake_bin = _make_fake_singbox(src_dir, version='1.12.5')
    bin_bytes = fake_bin.read_bytes()
    bin_name = 'sing-box.exe' if os.name == 'nt' else 'sing-box'

    # Build a tar.gz archive containing a symlink trap + real binary
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tf:
        sym = tarfile.TarInfo('sing-box-1.12.5-linux-amd64/evil-link')
        sym.type = tarfile.SYMTYPE
        sym.linkname = '/etc/passwd'
        tf.addfile(sym)
        info = tarfile.TarInfo(f'sing-box-1.12.5-linux-amd64/{bin_name}')
        info.size = len(bin_bytes)
        tf.addfile(info, io.BytesIO(bin_bytes))

    extracted = SingBoxManager._extract_binary_bytes(buf.getvalue(), 'tar.gz', bin_name)
    assert extracted == bin_bytes

    if os.name == 'nt':
        # On Windows _make_fake_singbox creates a .cmd script rather than a PE .exe;
        # assert the installer preserves the .exe suffix on the staged temp file during self-check.
        probed_paths = []

        def fake_probe(path):
            p = Path(path)
            probed_paths.append(p)
            assert p.suffix.lower() == '.exe'
            return '1.12.5' if p.read_bytes() == bin_bytes else ''

        monkeypatch.setattr(singbox_runtime, '_probe_binary_version', fake_probe)

    # Atomic install into managed <data_dir>/bin/
    data_dir = tmp_path / 'data'
    mgr = SingBoxManager(data_dir)
    mgr._install_binary_atomically(extracted, mgr.managed_dir / bin_name)
    st = mgr.status()
    assert st['available'] is True and st['source'] == 'managed' and st['version'] == '1.12.5'

    # Corrupt binary fails self-check and does NOT overwrite existing working binary
    with pytest.raises(ValueError, match='自检失败'):
        mgr._install_binary_atomically(b'not-a-valid-binary', mgr.managed_dir / bin_name)
    assert mgr.status()['version'] == '1.12.5'


@pytest.mark.skipif(aiohttp is None, reason='Requires aiohttp for HTTP server API integration tests')
def test_api_chain_delete_protection_transitive_409_and_secret_redaction(tmp_path):
    from server import create_app
    from test_suite import FakeProcess, FakeSupervisor, config, login, start

    async def scenario():
        supervisor = FakeSupervisor()
        app = create_app(config(tmp_path), supervisor=supervisor)
        state = app['state']
        runner, port = await start(app)
        url = f'http://127.0.0.1:{port}'
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, url)

                # Create VLESS jump proxy via API
                r1 = await client.post(url + '/__suite/api/proxies', json={
                    'name': '日本VLESS跳板',
                    'protocol': 'vless',
                    'host': 'jp.example.com',
                    'port': 443,
                    'config': {'uuid': SAMPLE_UUID, 'security': 'reality', 'pbk': 'PUBKEY', 'sni': 'www.microsoft.com'},
                })
                assert r1.status == 200
                d1 = await r1.json()
                assert SAMPLE_UUID not in json.dumps(d1)
                jump_id = d1['proxy']['id']

                # Create landing SOCKS5 chained through jump
                r2 = await client.post(url + '/__suite/api/proxies', json={
                    'name': '台湾落地',
                    'protocol': 'socks5',
                    'host': 'tw.example.com',
                    'port': 1080,
                    'username': 'twuser',
                    'password': 'twSecretPassword',
                    'upstream_proxy_id': jump_id,
                })
                assert r2.status == 200
                d2 = await r2.json()
                assert 'twSecretPassword' not in json.dumps(d2)
                assert d2['proxy']['upstream_proxy_id'] == jump_id
                assert d2['proxy']['upstream_proxy_name'] == '日本VLESS跳板'
                land_id = d2['proxy']['id']

                # GET /proxies and GET /status redact ALL secrets
                for ep in ('/__suite/api/proxies', '/__suite/api/status'):
                    body = await (await client.get(url + ep)).text()
                    assert SAMPLE_UUID not in body and 'twSecretPassword' not in body

                # Deleting jump proxy blocked while landing references it
                r_del = await client.delete(url + f'/__suite/api/proxies?id={jump_id}')
                assert r_del.status == 400
                del_json = await r_del.json()
                assert '台湾落地' in del_json['error']

                # Bind profile to landing and simulate running IDE
                prof = state.profiles.create_profile('主力账号', land_id)
                state.active = prof['id']
                state.diagnostics[prof['id']] = {'status': 'normal', 'reason': 'ok'}
                supervisor.process = FakeProcess()
                supervisor.active_port = 45000
                fp_before = state.runtime_fingerprint()

                # Editing JUMP proxy host while running IDE uses LANDING must return 409 requires_stop=True!
                r_upd = await client.post(url + '/__suite/api/proxies/update', json={'id': jump_id, 'host': 'jp-new.example.com'})
                assert r_upd.status == 409
                assert (await r_upd.json())['requires_stop'] is True

                # Renaming jump proxy while running is allowed (connection_changed=False)
                r_ren = await client.post(url + '/__suite/api/proxies/update', json={'id': jump_id, 'name': '日本VLESS新名'})
                assert r_ren.status == 200
                assert (await r_ren.json())['connection_changed'] is False

                # Stop IDE -> editing jump succeeds, clears transitively bound profile diagnostics, changes fingerprint
                await client.post(url + '/__suite/api/system/stop')
                r_upd2 = await client.post(url + '/__suite/api/proxies/update', json={'id': jump_id, 'host': 'jp-new.example.com'})
                assert r_upd2.status == 200
                assert prof['id'] not in state.diagnostics

                supervisor.process = FakeProcess()
                supervisor.active_port = 45000
                fp_after = state.runtime_fingerprint()
                assert fp_after != fp_before

                # GET /proxies/core returns sing-box status structure
                core_res = await client.get(url + '/__suite/api/proxies/core')
                assert core_res.status == 200
                core_data = await core_res.json()
                assert 'available' in core_data and 'vless' in core_data['supported_protocols']
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


@pytest.mark.skipif(shutil.which('node') is None, reason='Requires Node.js to test static/proxy-editor.js')
def test_js_proxy_editor_all_protocols_and_vmess_sync():
    editor = Path(__file__).parents[1] / 'static/proxy-editor.js'
    script = r'''
const {parseLink, buildLink, syncName} = require(process.argv[1]);
const links = [
  'vless://550e8400-e29b-41d4-a716-446655440000@v.example:443?encryption=none&flow=xtls-rprx-vision&security=reality&sni=www.microsoft.com&fp=chrome&pbk=PUBKEY&sid=abcd&type=tcp#VL',
  'hy2://authPass@h.example:443/?sni=h.example&insecure=1&obfs=salamander&obfs-password=obfsPwd&up=100&down=500&mport=20000-30000#HY2',
  'tuic://550e8400-e29b-41d4-a716-446655440000:tPass@t.example:8443?congestion_control=bbr&udp_relay_mode=native&sni=t.example&alpn=h3&zero_rtt_handshake=1#TUIC',
  'trojan://trPass@tr.example:443?sni=tr.example&fp=chrome&type=ws&path=%2Fws&host=cdn.tr#TR',
  'anytls://anyPass@a.example:8443?sni=a.example&fp=chrome&idle_session_check_interval=30s&min_idle_session=1#ANY',
  'ss://2022-blake3-aes-128-gcm:c2VjcmV0a2V5MTIzNDU2Nw%3D%3D@s.example:9000/?uot=1#SS',
];
const parsed = links.map(l => parseLink(l));
const rebuilt = parsed.map(n => buildLink(n));
const reparsed = rebuilt.map(l => parseLink(l));
const vmessObj = {v:'2',ps:'OldVM',add:'vm.example',port:'443',id:'550e8400-e29b-41d4-a716-446655440000',aid:'0',scy:'auto',net:'ws',type:'none',host:'cdn.vm',path:'/vm',tls:'tls',sni:'vm.example'};
const vmessLink = 'vmess://' + Buffer.from(JSON.stringify(vmessObj), 'utf8').toString('base64');
const vmessSynced = syncName(vmessLink, 'OldVM', 'NewVM');
const vmessParsed = parseLink(vmessSynced);
let badSsErr = '';
try { parseLink('ss://unsupported'); } catch (e) { badSsErr = e.message; }
process.stdout.write(JSON.stringify({parsed, reparsed, vmessName: vmessParsed.name, badSsErr}));
'''
    res = subprocess.run(['node', '-e', script, str(editor)], capture_output=True, encoding='utf-8', check=True)
    data = json.loads(res.stdout)
    assert data['parsed'] == data['reparsed']
    assert data['vmessName'] == 'NewVM'
    assert data['badSsErr'] != ''


def _make_port_rejecting_singbox(tmp_path: Path, blocked_ports, *, version: str = '1.12.4', count_file: Path = None) -> Path:
    """Create a fake sing-box binary that simulates Windows WSAEACCES on specific ports."""
    script = tmp_path / 'fake-sing-box-port.py'
    script.write_text(
        'import json, os, signal, socket, sys\n'
        f'VERSION = {version!r}\n'
        f'BLOCKED = set({list(blocked_ports)!r})\n'
        f'COUNT_FILE = {str(count_file) if count_file else ""!r}\n'
        'if len(sys.argv) >= 2 and sys.argv[1] == "version":\n'
        '    print(f"sing-box version {VERSION}")\n'
        '    sys.exit(0)\n'
        'if len(sys.argv) >= 4 and sys.argv[1] == "run" and sys.argv[2] == "-c":\n'
        '    if COUNT_FILE:\n'
        '        with open(COUNT_FILE, "a", encoding="utf-8") as cf:\n'
        '            cf.write("1\\n")\n'
        '    with open(sys.argv[3], "r", encoding="utf-8") as f:\n'
        '        cfg = json.load(f)\n'
        '    port = int(cfg["inbounds"][0]["listen_port"])\n'
        '    if port in BLOCKED:\n'
        '        sys.stderr.write(\n'
        '            f"\\x1b[31mFATAL\\x1b[0m[0000] start service: start inbound: start inbound/mixed[mixed-in]: "\n'
        '            f"listen tcp 127.0.0.1:{port}: bind: An attempt was made to access a socket in a way "\n'
        '            "forbidden by its access permissions.\\n"\n'
        '        )\n'
        '        sys.stderr.flush()\n'
        '        sys.exit(1)\n'
        '    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n'
        '    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n'
        '    srv.bind(("127.0.0.1", port))\n'
        '    srv.listen(8)\n'
        '    srv.settimeout(0.2)\n'
        '    running = True\n'
        '    def stop(*_a):\n'
        '        global running\n'
        '        running = False\n'
        '    signal.signal(signal.SIGTERM, stop)\n'
        '    signal.signal(signal.SIGINT, stop)\n'
        '    try:\n'
        '        while running:\n'
        '            try:\n'
        '                conn, _ = srv.accept()\n'
        '                conn.close()\n'
        '            except socket.timeout:\n'
        '                pass\n'
        '    finally:\n'
        '        srv.close()\n'
        '    sys.exit(0)\n'
        'sys.exit(1)\n',
        encoding='utf-8',
    )
    if os.name == 'nt':
        wrapper = tmp_path / 'sing-box-port.cmd'
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding='utf-8')
        return wrapper
    wrapper = tmp_path / 'sing-box-port'
    wrapper.write_text(f'#!{sys.executable}\nimport runpy\nrunpy.run_path({str(script)!r}, run_name="__main__")\n', encoding='utf-8')
    wrapper.chmod(0o755)
    return wrapper


def test_singbox_port_bind_error_detection_and_stable_port_allocation():
    assert is_singbox_port_bind_error(
        'FATAL[0000] start service: start inbound: start inbound/mixed[mixed-in]: '
        'listen tcp 127.0.0.1:51405: bind: An attempt was made to access a socket in a way forbidden by its access permissions.'
    )
    assert is_singbox_port_bind_error('listen tcp 127.0.0.1:51405: bind: address already in use')
    assert is_singbox_port_bind_error('listen tcp 127.0.0.1:51405: bind: Only one usage of each socket address')
    assert is_singbox_port_bind_error('以一种访问权限不允许的方式做了一个访问套接字的尝试')
    assert not is_singbox_port_bind_error('fatal: bad credential ***')
    assert not is_singbox_port_bind_error('dial tcp 20.46.177.232:443: connect: connection refused')
    assert not is_singbox_port_bind_error('')

    assert is_port_bind_oserror(PermissionError('WinError 10013'))
    assert is_port_bind_oserror(ProxyPortBindError('blocked', port=51405))
    assert not is_port_bind_oserror(ValueError('invalid config'))

    port = allocate_loopback_port(prefer_stable=True, exclude_ports=(18888,))
    assert STABLE_PROXY_PORT_MIN <= port <= STABLE_PROXY_PORT_MAX
    assert port != 18888


def test_singbox_bridge_port_fallback_and_non_bind_fast_fail(tmp_path):
    count_file = tmp_path / 'runs.txt'
    fake_bin = _make_port_rejecting_singbox(tmp_path, [51405], count_file=count_file)

    mgr = ProxyManager(tmp_path)
    ss_node = mgr.add_proxy(
        'SS2022',
        'shadowsocks',
        'ss.example.com',
        32802,
        password='c2VjcmV0a2V5MTIzNDU2Nw==',
        config={'method': '2022-blake3-aes-128-gcm'},
    )
    target = mgr.resolve_target(ss_node['id'])

    async def scenario():
        # Strict mode (allow_port_fallback=False): raises ProxyPortBindError and strips ANSI escapes
        with pytest.raises(ProxyPortBindError) as exc:
            async with SingBoxBridge(
                target,
                data_dir=tmp_path,
                port=51405,
                config={'sing_box_bin': str(fake_bin)},
                allow_port_fallback=False,
            ):
                pass
        assert exc.value.port == 51405
        assert '\x1b[' not in str(exc.value)
        assert len(count_file.read_text(encoding='utf-8').splitlines()) == 1

        # Fallback mode (allow_port_fallback=True, prefer_stable_port=True): switches to a free port in 22000-31999
        count_file.unlink()
        async with SingBoxBridge(
            target,
            data_dir=tmp_path,
            port=51405,
            config={'sing_box_bin': str(fake_bin)},
            allow_port_fallback=True,
            prefer_stable_port=True,
        ) as bridge:
            assert bridge.is_alive() is True
            assert bridge.port != 51405
            assert STABLE_PROXY_PORT_MIN <= bridge.port <= STABLE_PROXY_PORT_MAX
            assert bridge.url == f'http://127.0.0.1:{bridge.port}'
        assert len(count_file.read_text(encoding='utf-8').splitlines()) == 2

        # Non-bind failure must fail immediately on first attempt without retrying fallback ports
        fail_dir = tmp_path / 'nonbind'
        fail_dir.mkdir()
        fail_bin = _make_fake_singbox(fail_dir, version='1.12.4', fail_on_run=True)
        with pytest.raises(ValueError) as nonbind_exc:
            async with SingBoxBridge(
                target,
                data_dir=None,
                port=0,
                config={'sing_box_bin': str(fail_bin)},
                allow_port_fallback=True,
                prefer_stable_port=True,
            ):
                pass
        assert not isinstance(nonbind_exc.value, ProxyPortBindError)

    asyncio.run(scenario())


def test_prepare_engine_proxy_auto_fallback_and_startup_resilience(tmp_path):
    import socket
    from server import SuiteState

    fake_bin = _make_port_rejecting_singbox(tmp_path, [51405])
    pm = ProxyManager(tmp_path)
    ss_node = pm.add_proxy(
        'SS2022',
        'shadowsocks',
        'ss.example.com',
        32802,
        password='c2VjcmV0a2V5MTIzNDU2Nw==',
        config={'method': '2022-blake3-aes-128-gcm'},
    )
    basic_node = pm.add_proxy('BasicHTTP', 'http', '127.0.0.1', 31399)

    persisted = []
    state = SuiteState.__new__(SuiteState)
    state.data = tmp_path
    state.cfg = {'shared_proxy_port': 51405, 'listen_port': 18888, 'sing_box_bin': str(fake_bin)}
    state.profiles = SimpleNamespace(cli_proxy=None)
    state.proxies = pm
    state.outbound_bridge = None
    state.engine_proxy_url = None
    state.session_ops = SimpleNamespace(runtime=lambda: None)
    state.persist = lambda: persisted.append(dict(state.cfg))

    async def scenario():
        # 1. sing-box bound to blocked 51405 auto-migrates to stable port and persists shared_proxy_port
        url_sb = await state.prepare_engine_proxy({'id': 'p1', 'proxy_id': ss_node['id']})
        try:
            new_port = state.cfg['shared_proxy_port']
            assert new_port != 51405
            assert STABLE_PROXY_PORT_MIN <= new_port <= STABLE_PROXY_PORT_MAX
            assert url_sb == f'http://127.0.0.1:{new_port}'
            assert persisted and persisted[-1]['shared_proxy_port'] == new_port
        finally:
            if state.outbound_bridge:
                await state.outbound_bridge.close()
                state.outbound_bridge = None
                state.engine_proxy_url = None

        # 2. Pure-Python basic OutboundProxy also falls back cleanly when shared_proxy_port is occupied
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(('127.0.0.1', 0))
        blocker.listen(1)
        occupied_port = blocker.getsockname()[1]
        try:
            state.cfg['shared_proxy_port'] = occupied_port
            persisted.clear()
            url_basic = await state.prepare_engine_proxy({'id': 'p2', 'proxy_id': basic_node['id']})
            migrated_port = state.cfg['shared_proxy_port']
            assert migrated_port != occupied_port
            assert STABLE_PROXY_PORT_MIN <= migrated_port <= STABLE_PROXY_PORT_MAX
            assert url_basic == f'http://127.0.0.1:{migrated_port}'
            assert persisted and persisted[-1]['shared_proxy_port'] == migrated_port
        finally:
            blocker.close()
            if state.outbound_bridge:
                await state.outbound_bridge.close()
                state.outbound_bridge = None
                state.engine_proxy_url = None

    asyncio.run(scenario())


@pytest.mark.skipif(aiohttp is None, reason='Requires aiohttp for startup resilience test')
def test_resources_startup_survives_unrecoverable_proxy_bridge_error(tmp_path):
    from server import create_app
    from test_suite import FakeSupervisor, config, start

    async def scenario():
        cfg = config(tmp_path)
        cfg['shared_proxy_port'] = 51405
        supervisor = FakeSupervisor()
        app = create_app(cfg, supervisor=supervisor)
        state = app['state']
        state.discovery_enabled = True

        # Add an active profile bound to a sing-box protocol while forcing sing-box lookup to fail
        ss_node = state.proxies.add_proxy(
            'SS2022',
            'shadowsocks',
            'ss.example.com',
            32802,
            password='c2VjcmV0a2V5MTIzNDU2Nw==',
            config={'method': '2022-blake3-aes-128-gcm'},
        )
        prof = state.profiles.create_profile('测试账号', ss_node['id'])
        state.active = prof['id']
        state.cfg['engine_stopped'] = True
        state.persist()
        state.singbox_manager().find_binary = lambda: (None, 'missing')

        async def _noop(*_a, **_kw):
            return None

        state.refresh_existing = _noop
        state.session_ops.protect_existing = _noop
        state.initialize_account_layout = _noop

        # Patch prepare_engine_proxy to simulate missing sing-box binary
        orig_prepare = state.prepare_engine_proxy

        async def failing_prepare(profile):
            state.cfg['sing_box_bin'] = str(tmp_path / 'nonexistent-sing-box')
            from singbox_runtime import SingBoxManager
            orig_find = SingBoxManager.find_binary
            SingBoxManager.find_binary = lambda self: (None, 'missing')
            try:
                return await orig_prepare(profile)
            finally:
                SingBoxManager.find_binary = orig_find

        state.prepare_engine_proxy = failing_prepare

        runner, port = await start(app)
        try:
            assert port > 0
            assert 'sing-box' in state.last_error
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
