"""Optional Chromium regressions using a disposable local service and dummy accounts."""
import asyncio
import json
import os
import queue
import secrets
import socket
import threading
from pathlib import Path

import pytest
from aiohttp import web

pw = pytest.importorskip('playwright.sync_api', reason='Install requirements-browser.txt for real browser checks')

from config import atomic_json
from server import create_app, session_token
from test_suite import PASSWORD, FakeSupervisor, config, start


@pytest.fixture(scope='module')
def chromium():
    with pw.sync_playwright() as runtime:
        executable = os.environ.get('ANTIGRAVITY_TEST_BROWSER') or None
        # Use the full browser's headless mode for real media capture checks.
        # Headless Shell does not provide the same media-device implementation.
        browser = runtime.chromium.launch(headless=True, executable_path=executable,
                                          channel=None if executable else 'chromium',
                                          args=['--use-fake-device-for-media-stream'])
        yield browser
        browser.close()


@pytest.fixture
def portal(tmp_path, chromium):
    cfg = config(tmp_path)
    app = create_app(cfg, supervisor=FakeSupervisor())
    @web.middleware
    async def delayed_node_details(request, handler):
        if request.path=='/__suite/api/proxies/detail':
            await asyncio.sleep(.15)
        if request.path=='/__suite/api/profiles/import/preview':
            gate=getattr(state,'test_import_gate',None)
            while gate is not None and not gate.is_set():await asyncio.sleep(.02)
        return await handler(request)
    app.middlewares.insert(0, delayed_node_details)
    state = app['state']
    state.updater.controller=dict(kind='test')
    async def fake_update_check():
        state.updater.release=dict(tag_name='v99.0.0',html_url='https://github.com/HANLINGVABCN/antigravity-suite/releases/tag/v99.0.0',body='测试更新说明')
        state.updater.checked_at=1
        return state.updater.status()
    state.updater.check=fake_update_check
    node = state.proxies.add_proxy('节点旧名称 #1', 'socks5h', '2001:db8::1', 1080, 'a@b', 'dummy-password:@ /')
    # A persisted node from an older release must be editable with the single SOCKS5 option.
    node['protocol']='socks5h';state.proxies._save()
    profile = state.profiles.create_profile('测试账号 · ' + '较长名称和备注' * 5, node['id'])
    state.profiles.update_profile(profile['id'], email='dummy-account@example.invalid')
    settings = state.profiles.profile_dir(profile['id'])/'store/Antigravity_config/User/settings.json'
    atomic_json(settings, dict(theme='test'))
    archive = tmp_path/'test-profile.tar.gz'
    state.profiles.export_profile(profile['id'], archive, node)
    ready = queue.Queue()
    stop = threading.Event()

    async def serve():
        # Browser-reserved ports can be returned by a customized ephemeral range.
        sock=None
        for _ in range(100):
            candidate=socket.socket()
            try:
                candidate.bind(('127.0.0.1',20000+secrets.randbelow(30000)))
                sock=candidate;break
            except OSError:candidate.close()
        if sock is None:raise RuntimeError('Could not allocate a browser-safe local test port')
        runner=web.AppRunner(app);await runner.setup()
        site=web.SockSite(runner,sock);await site.start()
        port=sock.getsockname()[1]
        ready.put(port)
        try:
            while not stop.is_set():
                await asyncio.sleep(.02)
        finally:
            await runner.cleanup()

    thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    thread.start()
    url = 'http://127.0.0.1:%d' % ready.get(timeout=10)
    context = chromium.new_context()
    context.add_cookies([dict(name='ag_session', value=session_token(cfg), url=url)])
    page = context.new_page()
    page.set_default_timeout(8000)
    page.goto(url+'/?portal=1')
    pw.expect(page.locator('#profile-container [data-card-id]')).to_have_count(1)
    pw.expect(page.locator('#btn-core-manage')).to_have_text('卸载反重力')
    yield dict(page=page, context=context, url=url, node=node, profile=profile, settings=settings, archive=archive,state=state)
    context.close()
    stop.set()
    thread.join(timeout=10)
    assert not thread.is_alive()


def assert_dialog_reachable(page, mask_id):
    dialog = page.locator('#'+mask_id)
    pw.expect(dialog).to_be_visible()
    assert page.locator('.modal-mask:visible').count()==1
    assert page.locator('#app-page').evaluate('element => element.inert')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    for button in dialog.locator('.dialog-heading button,.dialog-actions button').all():
        if not button.is_visible():
            continue
        box=button.bounding_box()
        viewport=page.viewport_size
        assert box['x']>=0 and box['y']>=0
        assert box['x']+box['width']<=viewport['width']+1
        assert box['y']+box['height']<=viewport['height']+1
        button.click(trial=True)
    body=dialog.locator('.dialog-scroll')
    body.evaluate('element => { element.scrollTop = element.scrollHeight; }')
    for button in dialog.locator('.dialog-actions button').all():
        if button.is_visible():
            button.click(trial=True)
    return dialog


@pytest.mark.parametrize('width,height', [(1280,720),(1024,600),(800,450),(390,844),(390,600),(390,400)])
def test_responsive_layout_and_each_dialog_keep_actions_clickable(portal,width,height):
    page=portal['page']
    page.set_viewport_size(dict(width=width,height=height))
    assert page.locator('.modal-mask:visible').count()==0
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    steps=[
        ('#btn-core-manage','modal-core-install'),
        ('button:has-text("服务设置")','modal-service-settings'),
        ('#proxy-container button:has-text("详情与编辑")','modal-proxy'),
        ('button:has-text("+ 空配置")','modal-create-profile'),
        ('button:has-text("+ 登录 Google 账号")','modal-oauth'),
        ('#profile-container button:has-text("详情与编辑")','modal-edit-profile'),
        ('#profile-container button:has-text("导出")','modal-export-profile'),
    ]
    for selector, mask_id in steps:
        page.locator(selector).click()
        dialog=assert_dialog_reachable(page,mask_id)
        if mask_id=='modal-proxy' and os.environ.get('ANTIGRAVITY_TEST_SCREENSHOTS'):
            output=Path(os.environ['ANTIGRAVITY_TEST_SCREENSHOTS'])
            output.mkdir(parents=True,exist_ok=True)
            page.screenshot(path=str(output/('proxy-dialog-%dx%d.png'%(width,height))))
        dialog.locator('.dialog-close').click()
        pw.expect(dialog).to_be_hidden()
        assert not page.locator('#app-page').evaluate('element => element.inert')
    page.locator('button:has-text("📥 导入")').click()
    sources=assert_dialog_reachable(page,'modal-import-sources')
    sources.get_by_role('button',name='从 CPA 导入',exact=True).click()
    external=assert_dialog_reachable(page,'modal-external-import')
    external.locator('.dialog-close').click()
    page.locator('button:has-text("📥 导入")').click()
    with page.expect_file_chooser() as chooser:
        page.locator('#modal-import-sources').get_by_role('button',name='从本工具导入',exact=True).click()
    chooser.value.set_files(portal['archive'])
    imported=assert_dialog_reachable(page,'modal-import-profile')
    imported.locator('.dialog-close').click()
    pw.expect(imported).to_be_hidden()


def test_prefilled_node_rename_survives_polling_and_real_conflicts_stay_unsaved(portal):
    page=portal['page']
    node=portal['node'];profile=portal['profile']
    page.locator('#proxy-container button:has-text("详情与编辑")').click()
    pw.expect(page.locator('#modal-proxy')).to_be_visible()
    pw.expect(page.locator('#proxy-id')).to_have_value(node['id'])
    pw.expect(page.locator('#proxy-in-proto')).to_have_value('socks5')
    assert page.locator('#proxy-in-proto option').evaluate_all('options=>options.map(option=>option.textContent)')==['SOCKS5','HTTPS','HTTP','VLESS','Hysteria2','TUIC v5','Trojan','VMess','AnyTLS','Shadowsocks']
    pw.expect(page.locator('#proxy-links')).not_to_have_value('')
    link=page.locator('#proxy-links').input_value()
    assert 'dummy-password' in link and '#%E8%8A%82' in link
    with page.expect_response(lambda response:response.url.endswith('/__suite/api/status'),timeout=6500):
        page.locator('#proxy-in-name').fill('新名称 #2')
    assert page.locator('#proxy-in-name').input_value()=='新名称 #2'
    assert page.locator('#proxy-links').input_value().split('#',1)[0]==link.split('#',1)[0]
    page.locator('#proxy-save-button').click()
    pw.expect(page.locator('#modal-proxy')).to_be_hidden()
    saved=page.request.get(portal['url']+'/__suite/api/proxies/detail?id='+node['id']).json()
    assert saved['proxy']['protocol']=='socks5'
    assert saved['proxy']['id']==node['id'] and saved['proxy']['name']=='新名称 #2'
    assert saved['bound_profiles'][0]['id']==profile['id'] and node['password']=='dummy-password:@ /'
    page.locator('#proxy-container button:has-text("详情与编辑")').click()
    page.locator('#proxy-in-host').fill('different.example.invalid')
    page.locator('#proxy-save-button').click()
    error=page.locator('#modal-proxy .dialog-error')
    pw.expect(error).to_contain_text('不一致')
    pw.expect(error).to_contain_text('地址')
    pw.expect(page.locator('#modal-proxy')).to_be_visible()
    assert node['host']=='2001:db8::1' and profile['proxy_id']==node['id']
    page.locator('#modal-proxy .dialog-close').click()
    page.locator('#proxy-container button:has-text("详情与编辑")').click()
    page.locator('#proxy-links').fill(link.split('#',1)[0]+'#ManualRemark')
    page.locator('#proxy-in-name').fill('AnotherName')
    assert page.locator('#proxy-links').input_value().endswith('#ManualRemark')
    page.locator('#proxy-save-button').click()
    pw.expect(page.locator('#modal-proxy .dialog-error')).to_contain_text('节点名称')
    assert node['name']=='新名称 #2'
    page.locator('#modal-proxy .dialog-close').click()


def test_proxy_bidirectional_link_and_form_convert_buttons(portal):
    page=portal['page']
    node=portal['node'];profile=portal['profile']
    page.locator('#proxy-container button:has-text("详情与编辑")').click()
    pw.expect(page.locator('#modal-proxy')).to_be_visible()
    # 1. Paste a brand new link -> click ↓ 链接转表单 -> save cleanly without conflict
    page.locator('#proxy-links').fill('http://newuser:newpass@198.51.100.77:8088#转换后节点')
    page.locator('#btn-proxy-link-to-form').click()
    pw.expect(page.locator('#proxy-in-name')).to_have_value('转换后节点')
    pw.expect(page.locator('#proxy-in-proto')).to_have_value('http')
    pw.expect(page.locator('#proxy-in-host')).to_have_value('198.51.100.77')
    pw.expect(page.locator('#proxy-in-port')).to_have_value('8088')
    pw.expect(page.locator('#proxy-in-user')).to_have_value('newuser')
    pw.expect(page.locator('#proxy-in-pass')).to_have_value('newpass')
    page.locator('#proxy-save-button').click()
    pw.expect(page.locator('#modal-proxy')).to_be_hidden()
    assert node['host']=='198.51.100.77' and node['port']==8088 and node['password']=='newpass'
    assert profile['proxy_id']==node['id']
    # 2. Edit form fields (keeping saved password blank) -> click ↑ 表单转链接 -> save cleanly
    page.locator('#proxy-container button:has-text("详情与编辑")').click()
    pw.expect(page.locator('#modal-proxy')).to_be_visible()
    page.locator('#proxy-in-proto').select_option('socks5')
    page.locator('#proxy-in-host').fill('198.51.100.88')
    page.locator('#proxy-in-port').fill('1088')
    page.locator('#btn-proxy-form-to-link').click()
    pw.expect(page.locator('#proxy-links')).to_have_value('socks5://newuser:newpass@198.51.100.88:1088#%E8%BD%AC%E6%8D%A2%E5%90%8E%E8%8A%82%E7%82%B9')
    page.locator('#proxy-save-button').click()
    pw.expect(page.locator('#modal-proxy')).to_be_hidden()
    assert node['protocol']=='socks5' and node['host']=='198.51.100.88' and node['port']==1088 and node['password']=='newpass'


def test_nested_file_editor_returns_to_unsaved_profile_and_traps_focus(portal):
    page=portal['page']
    page.set_viewport_size(dict(width=390,height=600))
    page.locator('#profile-container button:has-text("详情与编辑")').click()
    pw.expect(page.locator('#edit-prof-name')).to_have_value(portal['profile']['name'])
    page.locator('#edit-prof-name').fill('尚未保存的账号名称')
    edit_button=page.locator('#edit-prof-files button').first
    edit_button.click()
    dialog=assert_dialog_reachable(page,'modal-file-editor')
    pw.expect(page.locator('#modal-edit-profile')).to_be_hidden()
    page.locator('#file-editor-content').fill('{"theme":"changed"}')
    page.locator('#file-editor-save').click()
    pw.expect(dialog).to_be_hidden()
    pw.expect(page.locator('#modal-edit-profile')).to_be_visible()
    pw.expect(page.locator('#edit-prof-name')).to_have_value('尚未保存的账号名称')
    pw.expect(edit_button).to_be_focused()
    assert json.loads(portal['settings'].read_text(encoding='utf-8'))==dict(theme='changed')
    edit_button.click()
    pw.expect(dialog).to_be_visible()
    page.locator('#modal-file-editor .dialog-close').focus()
    pw.expect(page.locator('#modal-file-editor .dialog-close')).to_be_focused()
    page.keyboard.press('Shift+Tab')
    pw.expect(page.locator('#file-editor-save')).to_be_focused()
    page.keyboard.press('Tab')
    pw.expect(page.locator('#modal-file-editor .dialog-close')).to_be_focused()
    page.keyboard.press('Escape')
    pw.expect(page.locator('#modal-edit-profile')).to_be_visible()
    pw.expect(page.locator('#edit-prof-name')).to_have_value('尚未保存的账号名称')
    page.keyboard.press('Escape')
    assert page.locator('.modal-mask:visible').count()==0
    pw.expect(page.locator('#profile-container button:has-text("详情与编辑")')).to_be_focused()


def test_status_updates_keep_keyboard_focus_and_do_not_interrupt_pointer_clicks(portal):
    page=portal['page']
    launch=page.locator('#profile-container [data-launch-id]')
    with page.expect_response(lambda response:response.url.endswith('/__suite/api/status'),timeout=6500):
        launch.focus()
        portal['profile']['email']='first-update@example.invalid'
    pw.expect(page.locator('#profile-container')).to_contain_text('first-update@example.invalid')
    pw.expect(launch).to_be_focused()
    detail=page.locator('#profile-container button:has-text("详情与编辑")')
    detail.hover()
    page.mouse.down()
    with page.expect_response(lambda response:response.url.endswith('/__suite/api/status'),timeout=6500):
        portal['profile']['email']='second-update@example.invalid'
    pw.expect(page.locator('#profile-container')).not_to_contain_text('second-update@example.invalid')
    page.mouse.up()
    pw.expect(page.locator('#modal-edit-profile')).to_be_visible()
    pw.expect(page.locator('#edit-prof-email')).to_have_value('second-update@example.invalid')


def test_long_authenticator_setup_keeps_footer_reachable_without_changing_credentials(portal):
    page=portal['page']
    page.set_viewport_size(dict(width=390,height=400))
    page.get_by_role('button',name='服务设置',exact=True).click()
    pw.expect(page.locator('#modal-service-settings')).to_be_visible()
    page.locator('#settings-current').fill(PASSWORD)
    page.get_by_role('button',name='绑定并开启验证器',exact=True).click()
    pw.expect(page.locator('#mfa-setup')).to_be_visible()
    assert_dialog_reachable(page,'modal-service-settings')
    page.locator('#modal-service-settings .dialog-close').click()
    status=page.request.get(portal['url']+'/__suite/api/system/security/status').json()
    assert status['enabled'] is False


def test_update_dialog_on_short_mobile_window_checks_version_and_shows_failure(portal):
    page=portal['page'];state=portal['state']
    page.set_viewport_size(dict(width=390,height=400))
    page.get_by_role('button',name='更新项目',exact=True).click()
    pw.expect(page.locator('#update-latest-version')).to_have_text('v99.0.0')
    dialog=assert_dialog_reachable(page,'modal-suite-update')
    pw.expect(page.locator('#suite-start-update')).to_be_enabled()
    async def fake_start():
        atomic_json(state.updater.status_file,dict(job_id='browser-test-job',phase='error',message='可能是下载校验失败；原服务未被修改'))
        return state.updater.status()
    state.updater.start=fake_start
    page.locator('#suite-start-update').click()
    pw.expect(page.locator('#suite-update-status')).to_contain_text('可能是下载校验失败')
    pw.expect(page.locator('#suite-update-status')).to_have_class('diag abnormal')
    assert page.locator('#modal-suite-update:visible').count()==1
    dialog.locator('.dialog-close').click()
    pw.expect(page.locator('#btn-suite-update')).to_be_visible()


def test_legacy_runtime_alias_does_not_create_special_or_duplicate_account_card(portal,tmp_path):
    state=portal['state'];manager=state.profiles;page=portal['page']
    home=tmp_path.parent/(tmp_path.name+'-installed-native');config=home/'.config/Antigravity';config.mkdir(parents=True)
    atomic_json(home/'.gemini/jetski-standalone-oauth-token',dict(token=dict(refresh_token='dummy-existing-login'),id_token_email='dummy-account@example.invalid'))
    spec=dict(home=str(home),config_dir=str(config),uid=0,binary='/opt/antigravity/antigravity',display=':1',session_env={},available=True)
    legacy=manager.register_existing(spec)
    manager.native_runtime.refresh_installations([spec])
    manager.native_runtime.binding=dict(profile_id=portal['profile']['id'],native=manager.native_runtime.installations[0])
    manager.import_installed_accounts_once()
    page.reload()
    pw.expect(page.locator('#profile-container [data-card-id]')).to_have_count(1)
    pw.expect(page.locator('#profile-container')).not_to_contain_text('已有共享配置')
    pw.expect(page.locator('#profile-container')).not_to_contain_text('已有共用运行配置')
    pw.expect(page.locator('#profile-container')).not_to_contain_text('配置位置')
    assert page.locator('#profile-container .existing-item').count()==0
    card=page.locator('#profile-container [data-card-id]')
    assert card.get_attribute('data-card-id')==portal['profile']['id']
    pw.expect(card.get_by_role('button',name='🗑️ 删除',exact=True)).to_be_visible()
    assert manager.get_profile(legacy['id'])['internal_runtime']


def test_logout_notice_keeps_a_card_and_new_b_has_a_different_card(portal):
    page=portal['page'];state=portal['state'];a=portal['profile'];original_name=a['name']
    state.active=None;state.loaded=None;state.cfg['native_logged_out']=True
    page.reload()
    pw.expect(page.locator('#google-auth-notice')).to_contain_text('反重力当前未登录')
    pw.expect(page.locator('#profile-container [data-card-id]')).to_have_count(1)
    pw.expect(page.locator('#profile-container')).to_contain_text(original_name)
    b=state.profiles.create_profile('b@example.invalid',email='b@example.invalid')
    state.active=b['id'];state.cfg['native_logged_out']=False
    page.reload()
    pw.expect(page.locator('#profile-container [data-card-id]')).to_have_count(2)
    ids=page.locator('#profile-container [data-card-id]').evaluate_all('elements => elements.map(element => element.dataset.cardId)')
    assert a['id'] in ids and b['id'] in ids and a['id']!=b['id']
    assert state.profiles.get_profile(a['id'])['name']==original_name and state.profiles.get_profile(a['id'])['email']=='dummy-account@example.invalid'


def test_exit_progress_and_login_entry_are_clear_and_reachable(portal):
    page=portal['page'];state=portal['state'];state.active=portal['profile']['id']
    state.exit_state=dict(phase='saving',message='正在保存登录存档')
    page.reload()
    pw.expect(page.locator('#btn-exit-session')).to_be_disabled()
    assert page.locator('header #btn-exit-session').count()==0
    pw.expect(page.locator('#google-auth-notice')).to_contain_text('正在保存登录存档')
    from test_suite import FakeProcess
    state.active=None;state.cfg['native_logged_out']=True;state.login_environment_open=True;state.supervisor.process=FakeProcess();state.supervisor.active_port=45000
    state.exit_state=dict(phase='ready',message='已退出配置')
    state.session_ops.desktop_status=dict(installed=True,renderer_ready=True)
    page.reload()
    pw.expect(page.locator('#google-auth-notice').get_by_role('button',name='进入登录界面')).to_be_visible()
    page.locator('#google-auth-notice').get_by_role('button',name='进入登录界面').click(trial=True)
    pw.expect(page.locator('#logout-guard-status')).to_contain_text('桌面退出保护已验证')
    pw.expect(page.locator('#profile-container [data-card-id]')).to_have_count(1)


def test_exit_is_only_in_current_card_and_restart_has_header_entry(portal):
    page=portal['page'];state=portal['state'];first=portal['profile']
    second=state.profiles.create_profile('Second',email='second@example.invalid')
    state.active=first['id'];page.reload()
    pw.expect(page.locator('#profile-container [data-exit-profile]')).to_have_count(1)
    current=page.locator('#profile-container [data-card-id="'+first['id']+'"]')
    pw.expect(current.get_by_role('button',name='退出配置',exact=True)).to_be_visible()
    assert page.locator('header [data-exit-profile]').count()==0
    state.active=second['id'];page.evaluate('fetchStatus()')
    pw.expect(page.locator('[data-exit-profile]')).to_have_attribute('data-exit-profile',second['id'])
    header=page.locator('#btn-service-restart-header');pw.expect(header).to_be_enabled()
    accepted=[]
    def restart(route):
        accepted.append(True);route.fulfill(status=202,content_type='application/json',body='{"ok":true,"supported":true,"running_port":18888,"saved_port":18888,"port_pending":false,"job":{"job_id":"header-restart","phase":"queued"}}')
    def restart_status(route):
        job=dict(job_id='header-restart',phase='starting',message='正在重启后台') if accepted else dict(phase='idle',message='尚未重启')
        route.fulfill(status=200,content_type='application/json',body=json.dumps(dict(ok=True,supported=True,running_port=18888,saved_port=18888,port_pending=False,job=job)))
    page.route('**/__suite/api/system/service-restart',restart)
    page.route('**/__suite/api/system/service-restart/status',restart_status)
    header.click();pw.expect(header).to_have_text('后台重启中…');pw.expect(header).to_be_disabled()
    assert page.locator('#modal-service-settings').is_hidden()


def test_sign_out_warning_dismissal_never_runs_original_ui_handler(portal):
    page=portal['page']
    page.add_script_tag(url=portal['url']+'/__suite/logout-guard.js')
    page.evaluate('''()=>{
        window.logoutFixture={signedIn:true,handlerRuns:0,drawerOpens:0};
        const panel=document.createElement('section');panel.innerHTML='<div>Email <span>dummy@example.invalid</span><button id="native-signout">Sign Out</button></div><button id="plugin-disconnect">Disconnect</button><button id="ag-floating-btn">Panel</button>';
        document.body.append(panel);
        document.getElementById('native-signout').onclick=async()=>{logoutFixture.handlerRuns++;try{await fetch('/exa.language_server_pb.LanguageServerService/AuthLogout',{method:'POST'})}finally{logoutFixture.signedIn=false}};
        document.getElementById('ag-floating-btn').onclick=()=>{logoutFixture.drawerOpens++};
        document.getElementById('plugin-disconnect').onclick=()=>{logoutFixture.pluginClicked=true};
    }''')
    dialogs=[]
    def dismiss(dialog):dialogs.append(dialog.message);dialog.accept()
    page.on('dialog',dismiss)
    page.locator('#native-signout').click()
    page.locator('#native-signout').focus();page.keyboard.press('Enter')
    page.locator('#plugin-disconnect').click()
    actual=page.evaluate('logoutFixture')
    assert actual==dict(signedIn=True,handlerRuns=0,drawerOpens=0,pluginClicked=True)
    assert len(dialogs)==2 and all('请返回配置面板' in d for d in dialogs)
    assert page.url.endswith('/?portal=1')


def test_slow_import_keeps_feedback_visible_and_failure_remains_visible(portal):
    page=portal['page'];state=portal['state'];gate=threading.Event();state.test_import_gate=gate
    page.clock.install()
    try:
        page.get_by_role('button',name='📥 导入',exact=True).click()
        with page.expect_file_chooser() as chooser:
            page.get_by_role('button',name='从本工具导入',exact=True).click()
        chooser.value.set_files(portal['archive'])
        notice=page.locator('#transfer-status')
        pw.expect(notice).to_have_attribute('data-phase','working')
        page.clock.fast_forward(9000)
        pw.expect(notice).to_be_visible();pw.expect(notice).to_contain_text('秒')
        gate.set()
        pw.expect(page.locator('#modal-import-profile')).to_be_visible()
        pw.expect(notice).to_have_attribute('data-phase','waiting')
        page.route('**/__suite/api/profiles/import/confirm',lambda route:route.fulfill(status=500,content_type='application/json',body='{"ok":false,"error":"可能是磁盘写入失败"}'))
        page.locator('#import-profile-button').click()
        pw.expect(notice).to_have_attribute('data-phase','error')
        page.clock.fast_forward(30000)
        pw.expect(notice).to_be_visible();pw.expect(notice).to_contain_text('可能是磁盘写入失败')
        pw.expect(page.locator('#profile-container [data-card-id]')).to_have_count(1)
    finally:gate.set()


def test_core_button_stops_and_starts_the_same_profile_with_three_states(portal):
    page=portal['page'];state=portal['state'];identifier=portal['profile']['id']
    state.active=identifier;state.loaded=identifier;state.supervisor.active_port=45000
    from test_suite import FakeProcess
    state.supervisor.process=FakeProcess()
    page.reload();button=page.locator('#btn-engine-toggle')
    pw.expect(button).to_have_text('停止反重力')
    def stop_route(route):
        state.supervisor.process=None;state.supervisor.active_port=None
        route.fulfill(status=200,content_type='application/json',body='{"ok":true}')
    page.route('**/__suite/api/system/stop',stop_route)
    page.once('dialog',lambda dialog:dialog.accept())
    button.click();pw.expect(button).to_have_text('启动反重力')
    def start_route(route):
        assert route.request.post_data_json['profile_id']==identifier
        state.starting_profile_id=identifier
        route.fulfill(status=202,content_type='application/json',body='{"ok":true}')
    page.route('**/__suite/api/profiles/switch',start_route)
    button.click();pw.expect(button).to_have_text('启动中…');pw.expect(button).to_be_disabled()
    state.starting_profile_id=None;state.supervisor.process=FakeProcess();state.supervisor.active_port=45000
    page.evaluate('fetchStatus()');pw.expect(button).to_have_text('停止反重力')


def test_core_button_follows_manual_process_changes_without_assuming_web_ready(portal):
    page=portal['page'];state=portal['state'];state.active=portal['profile']['id']
    from test_suite import FakeProcess
    button=page.locator('#btn-engine-toggle')
    state.supervisor.process=None;state.supervisor.active_port=None
    page.evaluate('fetchStatus()');pw.expect(button).to_have_text('启动反重力')
    state.supervisor.process=FakeProcess()
    page.evaluate('fetchStatus()');pw.expect(button).to_have_text('停止反重力');pw.expect(button).to_be_enabled()
    state.supervisor.active_port=45000
    page.evaluate('fetchStatus()');pw.expect(button).to_have_text('停止反重力')
    state.supervisor.process=None
    page.evaluate('fetchStatus()');pw.expect(button).to_have_text('启动反重力');pw.expect(button).to_be_enabled()
    assert state.cfg['engine_stopped']


def test_native_page_returns_to_panel_only_after_confirmed_stop(portal):
    page=portal['page'];state=portal['state']
    from test_suite import FakeProcess
    state.supervisor.process=FakeProcess();state.supervisor.active_port=45000
    page.route('**/__suite/api/status',lambda route:route.abort())
    page.add_script_tag(url=portal['url']+'/__suite/runtime-watch.js')
    page.wait_for_timeout(2200)
    assert page.url.endswith('/?portal=1')
    # Use a different native-page route to verify replacement navigation.
    page.unroute('**/__suite/api/status')
    page.route('**/native-fixture',lambda route:route.fulfill(status=200,content_type='text/html',
        body='<html><body>Native fixture<script src="/__suite/runtime-watch.js"></script></body></html>'))
    page.goto(portal['url']+'/native-fixture')
    state.busy=True;state.supervisor.process=None
    page.wait_for_timeout(2200);assert page.url.endswith('/native-fixture')
    state.busy=False
    page.wait_for_url(portal['url']+'/?portal=1')
    pw.expect(page.locator('#btn-engine-toggle')).to_have_text('启动反重力')


def test_export_two_independent_choices_are_visible_and_explain_contents(portal):
    page=portal['page'];page.locator('#profile-container button:has-text("导出")').click()
    history=page.locator('#export-include-history');proxy=page.locator('#export-include-proxy')
    pw.expect(history).to_be_visible();pw.expect(proxy).to_be_visible()
    pw.expect(history).not_to_be_checked();pw.expect(proxy).not_to_be_checked()
    pw.expect(page.locator('#export-format-description')).to_contain_text('不含聊天记录')
    history.check();pw.expect(page.locator('#export-format-description')).to_contain_text('本地全部聊天记录')
    pw.expect(proxy).not_to_be_checked();proxy.check()
    pw.expect(page.locator('#export-format-description')).to_contain_text('对应代理')
    history.uncheck();pw.expect(proxy).to_be_checked()
    page.locator('#export-format-cpa').click();pw.expect(history).to_be_hidden()
    pw.expect(page.locator('#export-format-description')).to_contain_text('不含代理和聊天记录')


def test_management_restart_is_explicit_and_keeps_progress_until_response(portal):
    page=portal['page']
    page.get_by_role('button',name='服务设置',exact=True).click()
    pw.expect(page.locator('label[for="settings-port"]')).to_contain_text('重启后台服务生效')
    button=page.locator('#btn-service-restart');pw.expect(button).to_be_enabled()
    accepted=[]
    def restart_route(route):
        accepted.append(True)
        route.fulfill(status=202,content_type='application/json',body='{"ok":true,"supported":true,"running_port":18888,"saved_port":18888,"port_pending":false,"job":{"job_id":"browser-restart","phase":"queued"}}')
    def restart_status(route):
        job=dict(job_id='browser-restart',phase='starting',message='正在启动后台服务') if accepted else dict(phase='idle',message='尚未重启后台服务')
        route.fulfill(status=200,content_type='application/json',body=json.dumps(dict(ok=True,supported=True,running_port=18888,saved_port=18888,port_pending=False,job=job)))
    page.route('**/__suite/api/system/service-restart',restart_route)
    page.route('**/__suite/api/system/service-restart/status',restart_status)
    button.click();pw.expect(button).to_have_text('后台重启中…');pw.expect(button).to_be_disabled()
    pw.expect(page.locator('#service-restart-status')).to_contain_text('正在启动后台服务')


def test_logged_out_login_entry_survives_refresh_and_starts_before_entering(portal):
    page=portal['page'];state=portal['state'];state.active=None;state.cfg['native_logged_out']=True
    state.sessions.exited();page.reload()
    button=page.locator('#btn-open-login');pw.expect(button).to_be_visible();pw.expect(button).to_have_text('打开登录界面')
    identity=button.evaluate('element=>{element.dataset.identity="same-button";return element.dataset.identity}')
    page.evaluate('fetchStatus()');assert button.get_attribute('data-identity')==identity
    def start_route(route):
        state.opening_login=True
        route.fulfill(status=202,content_type='application/json',body='{"ok":true}')
    page.route('**/__suite/api/system/start',start_route)
    with page.expect_response(lambda response:response.url.endswith('/__suite/api/system/start')):
        button.click()
    pw.expect(button).to_have_text('正在打开登录界面…');pw.expect(button).to_be_disabled()
    page.reload();pw.expect(button).to_be_visible();pw.expect(button).to_have_text('正在打开登录界面…')
    from test_suite import FakeProcess
    state.opening_login=False;state.login_environment_open=True;state.supervisor.process=FakeProcess();state.supervisor.active_port=45000
    page.evaluate('fetchStatus()');pw.expect(button).to_have_text('进入登录界面')
    pw.expect(button).to_be_enabled();assert page.url.endswith('/?portal=1')


def test_ready_profile_button_receives_click_after_pointer_release_without_refresh(portal):
    page=portal['page'];state=portal['state'];identifier=portal['profile']['id']
    from test_suite import FakeProcess
    state.active=identifier;state.supervisor.process=FakeProcess();state.supervisor.active_port=45000
    state.engine_proxy_url=state.supervisor.current_proxy_url='http://127.0.0.1:49999'
    state.native_runtime_proxy_id=portal['node']['id'];page.evaluate('fetchStatus()')
    running_btn=page.locator('[data-running-id="'+identifier+'"]');pw.expect(running_btn).to_have_text('运行中');pw.expect(running_btn).to_be_disabled()
    button=page.locator('[data-launch-id="'+identifier+'"]');pw.expect(button).to_have_text('进入')
    # Simulate a status change landing while the pointer is down.
    button.hover();page.mouse.down();state.profiles.get_profile(identifier)['name']='Changed while pressed'
    page.evaluate('fetchStatus()')
    page.route('**/',lambda route:route.fulfill(status=200,content_type='text/html',body='<html><body>Native entered</body></html>'))
    page.mouse.up();page.wait_for_url(portal['url']+'/')
    pw.expect(page.locator('body')).to_have_text('Native entered')



def test_initialization_notice_waits_for_state_and_history_instead_of_showing_empty_chat(portal):
    page=portal['page'];page.add_script_tag(url=portal['url']+'/__suite/ide-ready.js')
    notice=page.locator('#agy-ide-initializing');pw.expect(notice).to_be_visible()
    page.evaluate("window.dispatchEvent(new CustomEvent('agy-native-stream',{detail:{method:'JetboxSubscribeToState',error:false}}))")
    pw.expect(notice).to_contain_text('正在读取本地聊天列表');pw.expect(notice).to_be_visible()
    page.evaluate("window.dispatchEvent(new CustomEvent('agy-native-stream',{detail:{method:'JetboxSubscribeToSummaries',error:false}}))")
    pw.expect(notice).to_contain_text('正在等待账号状态')
    page.evaluate("window.dispatchEvent(new CustomEvent('agy-native-stream',{detail:{method:'GetAuthStatus',error:false}}))")
    pw.expect(notice).to_be_hidden()


def test_current_site_microphone_works_with_consent_while_camera_remains_blocked(portal,chromium):
    context=chromium.new_context(permissions=['microphone'])
    context.add_cookies(portal['context'].cookies())
    page=context.new_page()
    try:
        response=page.goto(portal['url']+'/?portal=1')
        assert response.headers['permissions-policy']=='camera=(), microphone=(self), geolocation=(), display-capture=()'
        assert "connect-src 'self'" in response.headers['content-security-policy']
        result=page.evaluate('''async()=>{
            const policy=document.featurePolicy;
            const stream=await navigator.mediaDevices.getUserMedia({audio:true});
            const audioTracks=stream.getAudioTracks().length;stream.getTracks().forEach(track=>track.stop());
            return {audioTracks,micAllowed:policy.allowsFeature('microphone'),cameraAllowed:policy.allowsFeature('camera'),
                    otherOriginAllowed:policy.allowsFeature('microphone','https://example.invalid')};
        }''')
        assert result==dict(audioTracks=1,micAllowed=True,cameraAllowed=False,otherOriginAllowed=False)
    finally:context.close()


def floating_fixture(portal):
    page=portal['page']
    page.route('**/floating-fixture',lambda route:route.fulfill(status=200,content_type='text/html',body='''
        <html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body style="margin:0">
        <textarea style="position:fixed;bottom:12px;left:24px;width:calc(100vw - 80px);height:64px"></textarea>
        <button id="fixture-microphone" style="position:fixed;bottom:25px;right:56px;width:28px;height:28px">Mic</button>
        <script src="/__suite/floating.js"></script></body></html>'''))
    page.goto(portal['url']+'/floating-fixture')
    return page


def test_floating_dock_drags_remembers_position_and_collapses_after_one_click(portal):
    page=floating_fixture(portal);dock=page.locator('#ag-floating-btn')
    pw.expect(dock).to_have_attribute('data-side','right')
    assert dock.bounding_box()['width']==18
    box=dock.bounding_box();page.mouse.move(box['x']+8,box['y']+24);page.mouse.down()
    page.mouse.move(60,150,steps=12);page.mouse.up()
    pw.expect(dock).to_have_attribute('data-side','left')
    assert not page.locator('#ag-drawer').evaluate('e=>e.classList.contains("active")')
    top=dock.bounding_box()['y']
    assert top<200
    page.reload()
    pw.expect(dock).to_have_attribute('data-side','left')
    assert abs(dock.bounding_box()['y']-top)<2
    dock.click()
    pw.expect(dock).to_have_attribute('aria-expanded','true')
    assert page.locator('#ag-drawer').evaluate('e=>e.classList.contains("active")')
    page.locator('#ag-drawer .ag-close-btn').click()
    pw.expect(dock).to_have_attribute('aria-expanded','false')
    assert dock.bounding_box()['width']==18
    dock.focus();page.keyboard.press('Enter')
    pw.expect(dock).to_have_attribute('aria-expanded','true')
    page.keyboard.press('Escape');pw.expect(dock).to_have_attribute('aria-expanded','false')


@pytest.mark.parametrize('width,height',[(1400,900),(700,800),(390,600),(390,400)])
def test_collapsed_dock_leaves_microphone_clickable_and_stays_inside_small_viewport(portal,width,height):
    page=floating_fixture(portal);page.set_viewport_size(dict(width=width,height=height))
    dock=page.locator('#ag-floating-btn');box=dock.bounding_box()
    assert box['x']>=0 and box['y']>=0 and box['x']+box['width']<=width and box['y']+box['height']<=height
    page.locator('#fixture-microphone').click(trial=True)
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    dock.click();page.locator('#ag-drawer .ag-close-btn').click(trial=True)


def test_floating_dock_touch_drag_does_not_open_and_invalid_saved_position_is_safe(portal):
    page=portal['page']
    page.evaluate('localStorage.setItem("__agy_suite_dock_position_v1",JSON.stringify({side:"right",y:1e9}))')
    page=floating_fixture(portal);page.set_viewport_size(dict(width=390,height=600))
    dock=page.locator('#ag-floating-btn')
    box=dock.bounding_box();session=page.context.new_cdp_session(page)
    try:
        session.send('Input.dispatchTouchEvent',{'type':'touchStart','touchPoints':[{'x':box['x']+8,'y':box['y']+20}]})
        session.send('Input.dispatchTouchEvent',{'type':'touchMove','touchPoints':[{'x':32,'y':180}]})
        session.send('Input.dispatchTouchEvent',{'type':'touchEnd','touchPoints':[]})
    finally:session.detach()
    pw.expect(dock).to_have_attribute('data-side','left')
    assert not page.locator('#ag-drawer').evaluate('e=>e.classList.contains("active")')


def test_history_only_import_offers_merge_or_replace_and_requires_confirmation(portal):
    page=portal['page'];state=portal['state'];profile=portal['profile']
    root=state.profiles.history.root
    (root/'conversations/incoming.pb').write_bytes(b'incoming chat')
    archive=portal['archive'].with_name('with-chat.tar.gz')
    state.profiles.export_profile(profile['id'],archive,include_history=True)
    page.get_by_role('button',name='📥 导入',exact=True).click()
    with page.expect_file_chooser() as chooser:
        page.get_by_role('button',name='从本工具导入',exact=True).click()
    chooser.value.set_files(archive)
    pw.expect(page.locator('#modal-import-profile')).to_be_visible()
    pw.expect(page.locator('#import-include-proxy')).to_be_hidden()
    pw.expect(page.locator('#import-proxy-detail')).to_have_text('无代理文件')
    include=page.locator('#import-include-history');pw.expect(include).not_to_be_checked()
    pw.expect(page.locator('#import-history-mode')).to_be_hidden()
    include.check();pw.expect(page.locator('#import-history-mode')).to_be_visible()
    page.locator('input[name="history-mode"][value="replace"]').check()
    pw.expect(page.locator('#import-history-warning')).to_be_visible()
    sent=[]
    def confirm_route(route):
        sent.append(route.request.post_data_json)
        route.fulfill(status=200,content_type='application/json',body=json.dumps(dict(ok=True,proxy_message='无代理文件',history_message='已覆盖聊天',profile=profile)))
    page.route('**/__suite/api/profiles/import/confirm',confirm_route)
    page.once('dialog',lambda dialog:dialog.dismiss())
    page.locator('#import-profile-button').click()
    assert not sent;pw.expect(page.locator('#modal-import-profile')).to_be_visible()
    page.once('dialog',lambda dialog:dialog.accept())
    page.locator('#import-profile-button').click()
    pw.expect(page.locator('#modal-import-profile')).to_be_hidden()
    assert len(sent)==1 and sent[0]['include_history'] and sent[0]['history_mode']=='replace' and sent[0]['confirm_replace']


def test_no_chat_attachment_says_no_chat_and_does_not_offer_history_modes(portal):
    page=portal['page']
    page.get_by_role('button',name='📥 导入',exact=True).click()
    with page.expect_file_chooser() as chooser:
        page.get_by_role('button',name='从本工具导入',exact=True).click()
    chooser.value.set_files(portal['archive'])
    pw.expect(page.locator('#modal-import-profile')).to_be_visible()
    pw.expect(page.locator('#import-history-detail')).to_have_text('无聊天文件')
    pw.expect(page.locator('#import-include-history')).to_be_hidden()
    pw.expect(page.locator('#import-history-mode')).to_be_hidden()


def test_oauth_modal_shows_copyable_link_and_adds_proxy_inline(portal):
    page=portal['page'];state=portal['state']
    page.set_viewport_size(dict(width=390,height=600))
    page.evaluate('''()=>{
        window.__openedUrls=[];
        window.open=(url,target,features)=>{window.__openedUrls.push({url,target,features});return null;};
    }''')
    page.get_by_role('button',name='+ 登录 Google 账号',exact=True).click()
    dialog=assert_dialog_reachable(page,'modal-oauth')
    pw.expect(page.locator('#oauth-link-box')).to_be_hidden()
    pw.expect(page.locator('#oauth-step-2')).to_be_hidden()

    page.locator('#btn-oauth-open').click()
    pw.expect(page.locator('#oauth-link-box')).to_be_visible()
    pw.expect(page.locator('#oauth-step-2')).to_be_visible()
    first_url=page.locator('#oauth-auth-url').input_value()
    assert first_url.startswith('https://accounts.google.com/o/oauth2/v2/auth?')
    assert 'code_challenge_method=S256' in first_url
    assert page.evaluate('window.__openedUrls')==[]
    assert_dialog_reachable(page,'modal-oauth')

    page.locator('#btn-oauth-copy').click()
    pw.expect(page.locator('#oauth-copy-status')).to_contain_text('复制')
    page.locator('#btn-oauth-direct-open').click()
    opened=page.evaluate('window.__openedUrls')
    assert len(opened)==1 and opened[0]['url']==first_url and 'noopener' in (opened[0]['features'] or '')

    page.locator('#btn-oauth-refresh').click()
    pw.expect(page.locator('#oauth-auth-url')).not_to_have_value(first_url)
    second_url=page.locator('#oauth-auth-url').input_value()
    assert second_url.startswith('https://accounts.google.com/o/oauth2/v2/auth?')

    page.locator('#oauth-code-input').fill('4/0A-dummy-callback-code')
    page.locator('#oauth-prof-name').fill('自定义新账号')

    # Canceling nested proxy modal returns to OAuth modal without losing state or inputs.
    page.locator('#btn-oauth-add-proxy').click()
    assert_dialog_reachable(page,'modal-proxy')
    pw.expect(dialog).to_be_hidden()
    page.keyboard.press('Escape')
    pw.expect(page.locator('#modal-proxy')).to_be_hidden()
    pw.expect(dialog).to_be_visible()
    pw.expect(page.locator('#oauth-auth-url')).to_have_value(second_url)
    pw.expect(page.locator('#oauth-code-input')).to_have_value('4/0A-dummy-callback-code')
    pw.expect(page.locator('#oauth-prof-name')).to_have_value('自定义新账号')

    # Adding a proxy via link inside OAuth modal selects it automatically upon return.
    page.locator('#btn-oauth-add-proxy').click()
    pw.expect(page.locator('#modal-proxy')).to_be_visible()
    page.locator('#proxy-links').fill('socks5://198.51.100.10:1080#新建住宅节点')
    page.locator('#proxy-save-button').click()
    pw.expect(page.locator('#modal-proxy')).to_be_hidden()
    pw.expect(dialog).to_be_visible()
    added=next(p for p in state.proxies.list_proxies() if p['name']=='新建住宅节点')
    pw.expect(page.locator('#oauth-prof-proxy')).to_have_value(added['id'])
    pw.expect(page.locator('#oauth-auth-url')).to_have_value(second_url)
    pw.expect(page.locator('#oauth-code-input')).to_have_value('4/0A-dummy-callback-code')
    pw.expect(page.locator('#oauth-prof-name')).to_have_value('自定义新账号')

    submitted=[]
    def complete_route(route):
        submitted.append(route.request.post_data_json)
        route.fulfill(status=200,content_type='application/json',body=json.dumps(dict(ok=True,email='new@example.invalid',profile=portal['profile'])))
    page.route('**/__suite/api/auth/google/complete',complete_route)
    page.once('dialog',lambda d:d.accept())
    page.locator('#btn-oauth-complete').click()
    pw.expect(dialog).to_be_hidden()
    assert len(submitted)==1
    assert submitted[0]['code']=='4/0A-dummy-callback-code'
    assert submitted[0]['name']=='自定义新账号'
    assert submitted[0]['proxy_id']==added['id']
    assert submitted[0]['state'] in second_url


def test_edit_and_create_profile_modals_add_proxy_without_losing_edits(portal):
    page=portal['page'];state=portal['state'];profile=portal['profile']
    page.locator('#profile-container button:has-text("详情与编辑")').click()
    pw.expect(page.locator('#edit-prof-name')).to_have_value(profile['name'])
    page.locator('#edit-prof-name').fill('未保存的档案新名')
    page.locator('#btn-edit-prof-add-proxy').click()
    assert_dialog_reachable(page,'modal-proxy')
    page.locator('#proxy-in-name').fill('档案弹窗新增节点')
    page.locator('#proxy-in-proto').select_option('http')
    page.locator('#proxy-in-host').fill('203.0.113.20')
    page.locator('#proxy-in-port').fill('8080')
    page.locator('#proxy-save-button').click()
    pw.expect(page.locator('#modal-proxy')).to_be_hidden()
    pw.expect(page.locator('#modal-edit-profile')).to_be_visible()
    created=next(p for p in state.proxies.list_proxies() if p['name']=='档案弹窗新增节点')
    pw.expect(page.locator('#edit-prof-name')).to_have_value('未保存的档案新名')
    pw.expect(page.locator('#edit-prof-proxy')).to_have_value(created['id'])
    page.once('dialog',lambda d:d.accept())
    page.locator('#modal-edit-profile button:has-text("保存档案修改")').click()
    pw.expect(page.locator('#modal-edit-profile')).to_be_hidden()
    saved=state.profiles.get_profile(profile['id'])
    assert saved['name']=='未保存的档案新名' and saved['proxy_id']==created['id']

    page.get_by_role('button',name='+ 空配置',exact=True).click()
    pw.expect(page.locator('#modal-create-profile')).to_be_visible()
    page.locator('#prof-in-name').fill('空配置测试')
    page.locator('#btn-create-prof-add-proxy').click()
    pw.expect(page.locator('#modal-proxy')).to_be_visible()
    page.locator('#modal-proxy button:has-text("取消")').click()
    pw.expect(page.locator('#modal-proxy')).to_be_hidden()
    pw.expect(page.locator('#modal-create-profile')).to_be_visible()
    pw.expect(page.locator('#prof-in-name')).to_have_value('空配置测试')
    page.locator('#btn-create-prof-add-proxy').click()
    page.locator('#proxy-links').fill('http://198.51.100.30:8080#空配置节点')
    page.locator('#proxy-save-button').click()
    pw.expect(page.locator('#modal-proxy')).to_be_hidden()
    pw.expect(page.locator('#modal-create-profile')).to_be_visible()
    second=next(p for p in state.proxies.list_proxies() if p['name']=='空配置节点')
    pw.expect(page.locator('#prof-in-proxy')).to_have_value(second['id'])
    pw.expect(page.locator('#prof-in-name')).to_have_value('空配置测试')


def test_floating_portal_overlay_returns_without_reload_when_unchanged_and_reloads_when_changed(portal):
    page=portal['page'];state=portal['state'];profile=portal['profile'];node=portal['node']
    other=state.profiles.create_profile('备用切换账号','')
    state.proxies.test_proxy=lambda _pid:dict(ok=True,ip='198.51.100.2',latency_ms=12)

    # Standalone portal hides the embedded close button; launch profile cleanly through its proxy.
    page.goto(portal['url']+'/?portal=1')
    pw.expect(page.locator('#btn-portal-close')).to_be_hidden()
    page.locator(f'#profile-container [data-card-id="{profile["id"]}"] button:has-text("切换并启动")').click()
    pw.expect(page.locator(f'#profile-container [data-card-id="{profile["id"]}"] button.btn-enter')).to_be_visible()

    # Load a mock IDE page containing runtime-watch.js + floating.js and mark its live DOM.
    ide_loads=[]
    def serve_ide(route):
        if '?' in route.request.url and 'portal=' in route.request.url:
            route.continue_();return
        ide_loads.append(route.request.url)
        route.fulfill(status=200,content_type='text/html',body='''<!doctype html>
            <html><head><meta name="viewport" content="width=device-width,initial-scale=1">
            <script src="/__suite/runtime-watch.js"></script></head>
            <body style="margin:0"><textarea id="ide-draft"></textarea>
            <script>window.__ide_alive_marker = Math.random();</script>
            <script src="/__suite/floating.js"></script></body></html>''')
    page.route(portal['url']+'/',serve_ide)
    page.goto(portal['url']+'/')
    page.locator('#ide-draft').fill('未发送的聊天草稿')
    marker=page.evaluate('window.__ide_alive_marker')
    assert len(ide_loads)==1

    # Open embedded portal from floating dock.
    page.locator('#ag-floating-btn').click()
    page.locator('#ag-btn-portal').click()
    pw.expect(page.locator('#ag-portal-overlay')).to_be_visible()
    pw.expect(page.locator('#ag-floating-btn')).to_be_hidden()
    frame=page.frame_locator('#ag-portal-frame')
    close_btn=frame.locator('#btn-portal-close')
    pw.expect(close_btn).to_be_visible()
    pw.expect(close_btn).to_be_enabled()
    pw.expect(close_btn).to_have_attribute('data-return-mode','seamless')

    # Renaming the active profile is harmless: close button stays in seamless mode.
    frame.locator(f'#profile-container [data-card-id="{profile["id"]}"] button:has-text("详情与编辑")').click()
    pw.expect(frame.locator('#modal-edit-profile')).to_be_visible()
    frame.locator('#edit-prof-name').fill('改名后的主力账号')
    page.once('dialog',lambda d:d.accept())
    frame.locator('#modal-edit-profile button:has-text("保存档案修改")').click()
    pw.expect(frame.locator('#modal-edit-profile')).to_be_hidden()
    pw.expect(close_btn).to_have_attribute('data-return-mode','seamless')

    # Renaming the active proxy node is also harmless: close button stays in seamless mode.
    frame.locator(f'#proxy-container [data-card-id="{node["id"]}"] button:has-text("详情与编辑")').click()
    pw.expect(frame.locator('#modal-proxy')).to_be_visible()
    frame.locator('#proxy-in-name').fill('改名后的节点')
    frame.locator('#proxy-save-button').click()
    pw.expect(frame.locator('#modal-proxy')).to_be_hidden()
    pw.expect(close_btn).to_have_attribute('data-return-mode','seamless')

    # Clicking × closes the overlay without reloading the underlying IDE page.
    close_btn.click()
    pw.expect(page.locator('#ag-portal-overlay')).to_be_hidden()
    pw.expect(page.locator('#ag-floating-btn')).to_be_visible()
    assert page.evaluate('window.__ide_alive_marker')==marker
    pw.expect(page.locator('#ide-draft')).to_have_value('未发送的聊天草稿')
    assert len(ide_loads)==1

    # Re-open, open a sub-modal, press Escape: closes sub-modal first, second Escape closes overlay seamlessly.
    page.locator('#ag-floating-btn').click()
    page.locator('#ag-btn-portal').click()
    pw.expect(page.locator('#ag-portal-overlay')).to_be_visible()
    frame=page.frame_locator('#ag-portal-frame')
    frame.get_by_role('button',name='+ 空配置',exact=True).click()
    pw.expect(frame.locator('#modal-create-profile')).to_be_visible()
    page.keyboard.press('Escape')
    pw.expect(frame.locator('#modal-create-profile')).to_be_hidden()
    pw.expect(page.locator('#ag-portal-overlay')).to_be_visible()
    page.keyboard.press('Escape')
    pw.expect(page.locator('#ag-portal-overlay')).to_be_hidden()
    assert page.evaluate('window.__ide_alive_marker')==marker
    assert len(ide_loads)==1

    # Re-open and click the green "进入" button when unchanged: also closes seamlessly without reload.
    page.locator('#ag-floating-btn').click()
    page.locator('#ag-btn-portal').click()
    pw.expect(page.locator('#ag-portal-overlay')).to_be_visible()
    frame=page.frame_locator('#ag-portal-frame')
    frame.locator(f'#profile-container [data-card-id="{profile["id"]}"] button.btn-enter').click()
    pw.expect(page.locator('#ag-portal-overlay')).to_be_hidden()
    assert page.evaluate('window.__ide_alive_marker')==marker
    assert len(ide_loads)==1

    # Re-open, stop engine (runtime-watch must NOT redirect away while overlay is open),
    # verify × is disabled, then switch profile and verify × reloads top window to enter new profile.
    page.locator('#ag-floating-btn').click()
    page.locator('#ag-btn-portal').click()
    pw.expect(page.locator('#ag-portal-overlay')).to_be_visible()
    frame=page.frame_locator('#ag-portal-frame')
    close_btn=frame.locator('#btn-portal-close')
    page.once('dialog',lambda d:d.accept())
    frame.locator('#btn-engine-toggle').click()
    pw.expect(close_btn).to_be_disabled()
    pw.expect(close_btn).to_have_attribute('data-return-mode','blocked')
    pw.expect(page.locator('#ag-portal-overlay')).to_be_visible()

    state.last_switch=0
    frame.locator(f'#profile-container [data-card-id="{other["id"]}"] button:has-text("切换并启动")').click()
    pw.expect(close_btn).to_be_enabled()
    pw.expect(close_btn).to_have_attribute('data-return-mode','reload')
    assert 'is-reload-return' in (close_btn.get_attribute('class') or '')

    close_btn.click()
    page.wait_for_function('m => window.__ide_alive_marker !== m',arg=marker)
    assert len(ide_loads)==2
    assert state.active==other['id']
    page.unroute(portal['url']+'/',serve_ide)


def test_external_link_policy_settings_and_tiered_ide_interception(portal):
    page=portal['page'];state=portal['state']
    page.goto(portal['url']+'/?portal=1')

    # 1. Configure external link settings in Service Settings modal
    page.locator('button:has-text("服务设置")').click()
    pw.expect(page.locator('#modal-service-settings')).to_be_visible()
    pw.expect(page.locator('#settings-link-policy')).to_have_value('smart')
    # Google domain must be rejected
    page.locator('#settings-link-domain-input').fill('accounts.google.com')
    page.locator('#btn-add-link-domain').click()
    pw.expect(page.locator('#settings-link-status')).to_contain_text('Google')
    # Non-Google domain succeeds and renders removable chip
    page.locator('#settings-link-domain-input').fill('docs.custom-dev.org')
    page.locator('#btn-add-link-domain').click()
    pw.expect(page.locator('#settings-link-allowlist')).to_contain_text('docs.custom-dev.org')
    assert 'docs.custom-dev.org' in state.cfg.get('external_link_allowlist',[])
    page.locator('#modal-service-settings .dialog-close').click()
    pw.expect(page.locator('#modal-service-settings')).to_be_hidden()

    # 2. Verify live tiered interception inside IDE page loaded with privacy.js
    state.cfg['external_link_policy']='smart'
    ide_html='''<!doctype html><html><head>
        <script>
            window.__opened = [];
            window.open = function(u, t, f){ window.__opened.push({u,t,f}); return {closed:false}; };
            window.__SUITE_PROFILE_ID__ = "test";
            window.__SUITE_LINK_POLICY__ = {
                policy: "smart",
                default_allowlist: ["github.com","*.github.com"],
                allowlist: ["docs.custom-dev.org"],
                protected_domains: ["google.com","googleapis.com","antigravity.google"],
                local_mode: true
            };
        </script>
        <script src="/__suite/privacy.js"></script>
    </head><body>
        <button id="btn-gh" onclick="window.open('https://github.com/login/device','_blank')">GitHub OAuth</button>
        <a id="a-google" href="https://accounts.google.com/o/oauth2/v2/auth">Google</a>
        <a id="a-unknown" href="https://unknown.example.org/auth">Unknown</a>
    </body></html>'''
    page.route(portal['url']+'/mock-ide-links',lambda r: r.fulfill(status=200,content_type='text/html; charset=utf-8',body=ide_html))
    page.goto(portal['url']+'/mock-ide-links')

    # GitHub OAuth button opens directly with noopener,noreferrer
    page.locator('#btn-gh').click()
    opened=page.evaluate('window.__opened')
    assert len(opened)==1 and opened[0]['u']=='https://github.com/login/device' and 'noopener' in opened[0]['f'] and 'noreferrer' in opened[0]['f']

    # Google link NEVER auto-opens; opens red warning modal with Copy Link button
    page.locator('#a-google').click()
    pw.expect(page.locator('#ag-privacy-link-modal')).to_be_visible()
    pw.expect(page.locator('#ag-privacy-link-modal')).to_contain_text('accounts.google.com')
    pw.expect(page.locator('#ag-privacy-link-modal')).to_contain_text('📋 复制链接')
    assert len(page.evaluate('window.__opened'))==1
    page.locator('#ag-privacy-link-modal button:has-text("取消")').click()
    pw.expect(page.locator('#ag-privacy-link-modal')).to_be_hidden()

    # Unknown link opens confirmation modal; clicking "始终信任该域名并打开" persists via API and opens with noopener,noreferrer
    page.locator('#a-unknown').click()
    pw.expect(page.locator('#ag-privacy-link-modal')).to_be_visible()
    pw.expect(page.locator('#ag-privacy-link-modal')).to_contain_text('unknown.example.org')
    with page.expect_response(lambda resp: resp.url.endswith('/__suite/api/system/external-links/allow') and resp.status==200):
        page.locator('#ag-privacy-link-modal button:has-text("始终信任该域名并打开")').click()
    pw.expect(page.locator('#ag-privacy-link-modal')).to_be_hidden()
    assert 'unknown.example.org' in state.cfg.get('external_link_allowlist',[])
    opened=page.evaluate('window.__opened')
    assert len(opened)==2 and opened[1]['u']=='https://unknown.example.org/auth' and 'noopener' in opened[1]['f']
    page.unroute(portal['url']+'/mock-ide-links')
