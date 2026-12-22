"""Tests for detecting, backing up, and clearing third-party gateway configs on profile switch."""
import asyncio
import json
from pathlib import Path

import aiohttp
import pytest

from server import create_app
from test_suite import FakeSupervisor, config, login, start
import third_party_config


def _write_config_json(home, payload):
    path = Path(home) / '.gemini' / 'config' / 'config.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return path


def test_inspect_and_backup_clear_gateway_preserves_other_settings(tmp_path):
    home = tmp_path / 'home'
    data_dir = tmp_path / 'data'

    # No config.json -> inactive
    empty = third_party_config.inspect_third_party_config(home, data_dir)
    assert empty['active'] is False
    assert empty['backup_dir'] == str(data_dir / 'third-party-backups')

    # Explicitly disabled gateway -> inactive
    _write_config_json(home, {
        'plugins': {'swarm': {'enabled': True}},
        'gateway': {'enabled': False, 'url': 'https://relay.example/v1'},
    })
    assert third_party_config.inspect_third_party_config(home, data_dir)['active'] is False

    # Active third-party gateway (CC Switch style)
    cfg_path = _write_config_json(home, {
        'plugins': {'swarm': {'enabled': True}},
        'sidecars': {'swarm/swarm_board': {'projectId': 'p1'}},
        'userSettings': {'themeMode': 'THEME_MODE_DARK'},
        'gateway': {
            'enabled': True,
            'url': 'https://user:secret@anyrouter.top/v1?api_key=leak-me',
            'wireProtocol': 'openai',
            'apiKey': 'sk-super-secret-value',
            'defaultModel': 'gemini-4-neon',
            'models': ['gemini-4-neon', 'gemini-4-carbon'],
            'customHeaders': {'Authorization': 'Bearer super-secret'},
        },
    })

    info = third_party_config.inspect_third_party_config(home, data_dir)
    assert info['active'] is True
    assert info['url'] == 'https://anyrouter.top/v1'
    assert info['wire_protocol'] == 'openai'
    assert info['default_model'] == 'gemini-4-neon'
    assert info['models'] == ['gemini-4-neon', 'gemini-4-carbon']
    assert info['model_count'] == 2
    # Never expose credentials or secrets in status payload
    serialized = json.dumps(info)
    assert 'sk-super-secret-value' not in serialized
    assert 'leak-me' not in serialized
    assert 'secret' not in serialized

    # Backup and clear removes ONLY gateway and saves full backup under third-party-backups
    result = third_party_config.backup_and_clear_third_party_config(home, data_dir)
    assert result is not None
    backup_file = Path(result['path'])
    assert backup_file.is_file()
    assert backup_file.parent == data_dir / 'third-party-backups'
    backup_doc = json.loads(backup_file.read_text(encoding='utf-8'))
    assert backup_doc['gateway']['apiKey'] == 'sk-super-secret-value'
    assert backup_doc['original_config']['userSettings']['themeMode'] == 'THEME_MODE_DARK'

    cleaned = json.loads(cfg_path.read_text(encoding='utf-8'))
    assert 'gateway' not in cleaned
    assert cleaned['plugins'] == {'swarm': {'enabled': True}}
    assert cleaned['sidecars'] == {'swarm/swarm_board': {'projectId': 'p1'}}
    assert cleaned['userSettings'] == {'themeMode': 'THEME_MODE_DARK'}
    assert third_party_config.inspect_third_party_config(home, data_dir)['active'] is False


def test_switch_api_respects_clear_third_party_flag_and_rolls_back_on_error(tmp_path):
    async def scenario():
        cfg = config(tmp_path)
        sup = FakeSupervisor()
        app = create_app(cfg, supervisor=sup)
        st = app['state']
        p1 = st.profiles.create_profile('Account1', '', 'a1@gmail.com')
        p2 = st.profiles.create_profile('Account2', '', 'a2@gmail.com')

        home = st.third_party_home(p1['id'])
        cfg_path = _write_config_json(home, {
            'userSettings': {'voiceSpeed': 1.25},
            'gateway': {
                'enabled': True,
                'url': 'https://ai.hybgzs.com',
                'wireProtocol': 'openai',
                'models': ['gemini-4-neon'],
            },
        })

        runner, port = await start(app)
        base = f'http://127.0.0.1:{port}'
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                await login(client, base)

                # Status reports active third-party config with backup_dir
                st1 = await (await client.get(base + '/__suite/api/status')).json()
                assert st1['third_party_config']['active'] is True
                assert st1['third_party_config']['url'] == 'https://ai.hybgzs.com'
                assert st1['third_party_config']['backup_dir'].endswith('third-party-backups')

                # 1. Switch with clear_third_party_config=False preserves gateway
                r_keep = await client.post(
                    base + '/__suite/api/profiles/switch',
                    json={'profile_id': p1['id'], 'clear_third_party_config': False},
                )
                assert r_keep.status == 202
                await st.launch_task
                assert 'gateway' in json.loads(cfg_path.read_text(encoding='utf-8'))

                # 2. Switch with clear_third_party_config=True backs up and clears gateway
                st.last_switch = 0
                r_clear = await client.post(
                    base + '/__suite/api/profiles/switch',
                    json={'profile_id': p2['id'], 'clear_third_party_config': True},
                )
                assert r_clear.status == 202
                await st.launch_task
                assert 'gateway' not in json.loads(cfg_path.read_text(encoding='utf-8'))
                assert json.loads(cfg_path.read_text(encoding='utf-8'))['userSettings']['voiceSpeed'] == 1.25

                st2 = await (await client.get(base + '/__suite/api/status')).json()
                assert st2['third_party_config']['active'] is False
                bk = st2['third_party_config']['last_backup']
                assert bk and Path(bk['path']).is_file()

                # 3. Activation failure rolls back config.json while keeping backup file
                _write_config_json(home, {
                    'userSettings': {'voiceSpeed': 1.25},
                    'gateway': {'enabled': True, 'url': 'https://rollback.example/v1'},
                })
                orig_start = sup.start_antigravity

                def fail_once(proxy_url=None):
                    sup.start_antigravity = orig_start
                    raise RuntimeError('simulated launch failure')

                sup.start_antigravity = fail_once
                st.last_switch = 0
                r_fail = await client.post(
                    base + '/__suite/api/profiles/switch',
                    json={'profile_id': p1['id'], 'clear_third_party_config': True},
                )
                assert r_fail.status == 202
                await st.launch_task
                restored = json.loads(cfg_path.read_text(encoding='utf-8'))
                assert restored['gateway']['url'] == 'https://rollback.example/v1'
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_portal_html_has_third_party_modal_and_no_standalone_restore_button():
    html = (Path(__file__).resolve().parents[1] / 'static' / 'portal.html').read_text(encoding='utf-8')
    assert 'id="modal-third-party-confirm"' in html
    assert 'id="tp-backup-dir"' in html
    assert '退出第三方配置并切换启动' in html
    assert '恢复官方' not in html
