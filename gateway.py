import asyncio
import logging
import json
import re
from http.cookies import SimpleCookie

from aiohttp import ClientError, ClientTimeout, WSMsgType, web
from multidict import CIMultiDict
from yarl import URL
from privacy import CLIENT_IP_HEADERS, external_link_client_config, inject_privacy, is_telemetry_path, normalize_upstream_headers, privacy_headers
from logout_protection import blocks_logout, blocks_ws_logout, WARNING
from client_assets import ClientAssets,script_response

HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade'}


EMPTY_CSRF_RE = re.compile(br'("csrfToken"\s*:\s*)""')
PAGE_UPSTREAM_TIMEOUT = ClientTimeout(total=12, sock_connect=5, sock_read=10)


async def mint_session_csrf(state, target, ssl_option):
    getter = getattr(state.supervisor, 'csrf_token', None)
    admin_csrf = await asyncio.to_thread(getter) if callable(getter) else None
    if not admin_csrf:
        return None
    timeout = ClientTimeout(total=5, sock_connect=3)
    try:
        async with state.http.post(
            target + '/auth/mint',
            data=b'{}',
            headers={'Content-Type': 'application/json', 'x-codeium-csrf-token': admin_csrf},
            ssl=ssl_option,
            timeout=timeout,
            auto_decompress=True,
        ) as mint_resp:
            if mint_resp.status == 200:
                mint_payload = await mint_resp.json()
                bootstrap_token = mint_payload.get('bootstrapToken') if isinstance(mint_payload, dict) else None
                if isinstance(bootstrap_token, str) and bootstrap_token:
                    async with state.http.post(
                        target + '/auth',
                        json={'bootstrapToken': bootstrap_token},
                        headers={'Origin': target},
                        ssl=ssl_option,
                        timeout=timeout,
                        auto_decompress=True,
                    ) as auth_resp:
                        if auth_resp.status == 200:
                            auth_payload = await auth_resp.json()
                            session_token = auth_payload.get('sessionToken') if isinstance(auth_payload, dict) else None
                            if isinstance(session_token, str) and session_token:
                                return session_token
    except (ClientError, OSError, asyncio.TimeoutError, ValueError):
        pass
    return admin_csrf


def inject_csrf_token(data, token):
    if not token or not EMPTY_CSRF_RE.search(data):
        return data
    encoded = json.dumps(token).encode('utf-8')
    return EMPTY_CSRF_RE.sub(lambda m: m.group(1) + encoded, data, count=1)


def _backend_scheme(state):
    return getattr(state.supervisor, 'active_scheme', None) or state.cfg.get('backend_scheme', 'https')


def _backend_ssl(state, scheme):
    if scheme != 'https':
        return None
    return None if state.cfg.get('backend_verify_tls') else False


async def _refresh_upstream_port(state, failed_port):
    refresh = getattr(state.supervisor, 'refresh_runtime', None)
    if callable(refresh):
        try:
            await asyncio.to_thread(refresh)
        except Exception:
            logging.debug('刷新上游运行端口失败', exc_info=True)
    new_port = getattr(state.supervisor, 'active_port', None)
    if new_port and new_port != failed_port:
        return new_port
    return None


def clean_headers(headers):
    excluded = HOP | {h.strip().lower() for h in headers.get('Connection', '').split(',')}
    return CIMultiDict((k, v) for k, v in headers.items() if k.lower() not in excluded)


async def proxy(request, _retried=False):
    state = request.app['state']
    if blocks_logout(request.raw_path):return web.json_response(dict(ok=False,blocked_logout=True,error=WARNING),status=403)
    if is_telemetry_path(request.raw_path):return web.json_response({})
    port = state.supervisor.active_port
    if state.busy or not port:
        if request.path == '/' and request.method == 'GET':
            raise web.HTTPFound('/?portal=1')
        return web.json_response({'ok': False, 'error': '核心引擎尚未就绪'}, status=503)
    scheme = _backend_scheme(state)
    target = '%s://127.0.0.1:%d' % (scheme, port)
    url = URL(target + request.raw_path, encoded=True)
    headers = clean_headers(request.headers)
    normalize_upstream_headers(headers)
    headers['Host'] = '127.0.0.1:%d' % port
    for k in ['Origin', 'Referer', 'X-Forwarded-Host']:
        if k in headers: headers[k] = target + ('/' if k == 'Referer' else '')
    cookies = SimpleCookie()
    cookies.load(headers.get('Cookie', ''))
    cookie_prefix='agp_'+str(state.active or 'none')+'_'
    native=[k[len(cookie_prefix):]+'='+v.coded_value for k,v in cookies.items() if k.startswith(cookie_prefix)]
    if native: headers['Cookie'] = '; '.join(native)
    else: headers.pop('Cookie', None)
    ssl_option = _backend_ssl(state, scheme)
    if request.headers.get('Upgrade', '').lower() == 'websocket':
        return await websocket(request, url, headers, ssl_option)
    inject = request.method == 'GET' and (request.path == '/' or 'text/html' in request.headers.get('Accept', ''))
    client_script=request.method=='GET' and request.path=='/main.js'
    if inject:headers['Accept-Encoding']='identity'
    if client_script:
        headers['Accept-Encoding']='gzip'
        # Browser validators refer to the guarded body, never the original vendor script.
        for key in ('If-None-Match','If-Modified-Since','Range','If-Range'):headers.popall(key,None)
    body = request.content.iter_chunked(65536) if request.can_read_body else None
    response = None
    try:
        req_timeout = PAGE_UPSTREAM_TIMEOUT if inject else None
        async with state.http.request(request.method, url, headers=headers, data=body,
                                      ssl=ssl_option, allow_redirects=False,
                                      timeout=req_timeout,
                                      auto_decompress=inject or client_script) as upstream:
            out = clean_headers(upstream.headers)
            out['X-Accel-Buffering']='no'
            out.popall('Link',None)  # Prevent origin-supplied external preconnect/preload hints.
            locations=out.popall('Location',[])
            if locations:
                location=locations[0]
                destination=URL(target).join(URL(location))
                if destination.origin()!=URL(target).origin() or destination.raw_path_qs.startswith(('//','/\\')):
                    return web.json_response({'ok':False,'error':'隐私保护已阻止外部跳转，请在配置大厅授权账号'},status=403)
                out['Location']=destination.raw_path_qs
            out.popall('Refresh',None)
            if client_script and upstream.status==200:
                chunks=bytearray()
                async for chunk in upstream.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks)>32*1024*1024:raise ValueError('客户端脚本超过大小限制')
                bootstrap=(state.static/'logout-guard.js').read_text(encoding='utf-8')
                cache=getattr(state,'client_assets',None)
                if cache is None:cache=state.client_assets=ClientAssets()
                process=state.supervisor.process
                context=(state.active,port,getattr(process,'pid',None),getattr(process,'identity',None))
                entry=await cache.guarded_script(bytes(chunks),bootstrap,context)
                state.session_ops.desktop_status['web_verified']=entry['supported']
                return script_response(request,entry,out)
            # Namespace browser cookies too; switching profiles must not reuse them.
            values=out.popall('Set-Cookie',[])
            for value in values:
                parsed_cookie=SimpleCookie();parsed_cookie.load(value)
                for name,morsel in parsed_cookie.items():
                    if name=='ag_session':continue
                    renamed=SimpleCookie();renamed[cookie_prefix+name]=morsel.value
                    for attr,attribute_value in morsel.items():
                        if attr!='domain' and attribute_value:renamed[cookie_prefix+name][attr]=attribute_value
                    out.add('Set-Cookie',renamed[cookie_prefix+name].OutputString())
            if inject and upstream.status == 200 and 'text/html' in out.get('Content-Type', ''):
                chunks = bytearray()
                async for chunk in upstream.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks) > 16 * 1024 * 1024: raise ValueError('IDE 首页超过大小限制')
                data = bytes(chunks)
                if EMPTY_CSRF_RE.search(data):
                    session_csrf = await mint_session_csrf(state, target, ssl_option)
                    if session_csrf:
                        data = inject_csrf_token(data, session_csrf)
                version=(state.static.parent/'VERSION').read_text(encoding='utf-8').strip()
                # Old cached client bundles may have only the request-level fallback guard.
                # Version the native entry script so a refresh loads the full action guard.
                data=re.sub(br'(<script\b[^>]*\bsrc=["\x27])(/main\.js)(?:\?[^"\x27]*)?(["\x27])',
                    lambda match:match[1]+match[2]+b'?agy_suite='+version.encode()+match[3],data,flags=re.I)
                data = inject_privacy(data, state.active, link_config=external_link_client_config(state.cfg))
                scripts=b'<script src="/__suite/stream-transport.js"></script><script src="/__suite/ide-ready.js"></script><script src="/__suite/runtime-watch.js"></script>'
                head=re.search(br'<head\b[^>]*>',data,re.I)
                data=data[:head.end()]+scripts+data[head.end():] if head else scripts+data
                guard=b'<script src="/__suite/logout-guard.js"></script>'
                if guard not in data:
                    head=re.search(br'<head\b[^>]*>',data,re.I)
                    data=data[:head.end()]+guard+data[head.end():] if head else guard+data
                marker = b'<script src="/__suite/floating.js"></script>'
                if marker not in data:
                    pos = data.lower().rfind(b'</body>')
                    data = data[:pos] + marker + data[pos:] if pos >= 0 else data + marker
                for k in ['Content-Length', 'Content-Encoding', 'ETag', 'Content-MD5']:
                    out.popall(k, None)
                out['Cache-Control'] = 'no-store'
                return web.Response(body=data, status=upstream.status, headers=out)
            response = web.StreamResponse(status=upstream.status, headers=out)
            response.headers.update(privacy_headers(request))
            await response.prepare(request)
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
            return response
    except (ClientError, OSError, asyncio.TimeoutError, AttributeError) as error:
        if response is not None and response.prepared:
            if request.transport: request.transport.close()
            return response
        logging.warning('代理请求 %s %s 到端口 %s 失败: %s: %s', request.method, request.path, port, type(error).__name__, error)
        new_port = await _refresh_upstream_port(state, port)
        if not _retried and new_port and request.method in ('GET', 'HEAD'):
            return await proxy(request, _retried=True)
        if inject:
            raise web.HTTPFound('/?portal=1')
        return web.json_response({'ok': False, 'error': '无法连接核心引擎'}, status=502)


async def websocket(request, url, headers, ssl_option):
    from urllib.parse import urlsplit
    origin = request.headers.get('Origin')
    if origin and urlsplit(origin).netloc != request.host:
        return web.json_response({'ok': False, 'error': 'WebSocket 请求来源不匹配'}, status=403)
    if request.headers.get('Sec-Fetch-Site', '').lower() == 'cross-site':
        return web.json_response({'ok': False, 'error': '已阻止跨站 WebSocket 连接'}, status=403)
    state = request.app['state']
    protocols = [p.strip() for p in request.headers.get('Sec-WebSocket-Protocol', '').split(',') if p.strip()]
    for k in ['Sec-WebSocket-Key', 'Sec-WebSocket-Version', 'Sec-WebSocket-Extensions', 'Sec-WebSocket-Protocol']:
        headers.popall(k, None)
    ws_ssl = True if ssl_option is None else ssl_option
    try:
        remote = await state.http.ws_connect(url, headers=headers, protocols=protocols, ssl=ws_ssl,
                                            autoping=False, max_msg_size=0)
    except (ClientError, OSError, asyncio.TimeoutError, AttributeError) as error:
        logging.warning('WebSocket 连接 %s 失败: %s: %s', url.path, type(error).__name__, error)
        new_port = await _refresh_upstream_port(state, url.port)
        if new_port:
            scheme = _backend_scheme(state)
            retry_ssl = _backend_ssl(state, scheme)
            retry_ws_ssl = True if retry_ssl is None else retry_ssl
            target = '%s://127.0.0.1:%d' % (scheme, new_port)
            retry_url = URL(target + request.raw_path, encoded=True)
            headers['Host'] = '127.0.0.1:%d' % new_port
            for k in ['Origin', 'Referer', 'X-Forwarded-Host']:
                if k in headers: headers[k] = target + ('/' if k == 'Referer' else '')
            try:
                remote = await state.http.ws_connect(retry_url, headers=headers, protocols=protocols, ssl=retry_ws_ssl,
                                                    autoping=False, max_msg_size=0)
            except (ClientError, OSError, asyncio.TimeoutError, AttributeError):
                return web.json_response({'ok': False, 'error': 'WebSocket 连接失败'}, status=502)
        else:
            return web.json_response({'ok': False, 'error': 'WebSocket 连接失败'}, status=502)
    client = web.WebSocketResponse(protocols=[remote.protocol] if remote.protocol else [],
                                   autoping=False, max_msg_size=0)
    await client.prepare(request)
    check_ws_logout = url.path == '/connect-websocket'
    async def relay(source, dest, inspect_logout=False):
        async for msg in source:
            if msg.type == WSMsgType.TEXT:
                if inspect_logout and blocks_ws_logout(msg.data):
                    logging.warning('已通过 WebSocket 拦截原生退出登录请求')
                    continue
                await dest.send_str(msg.data)
            elif msg.type == WSMsgType.BINARY:
                if inspect_logout and blocks_ws_logout(msg.data):
                    logging.warning('已通过 WebSocket 拦截原生退出登录请求')
                    continue
                await dest.send_bytes(msg.data)
            elif msg.type == WSMsgType.PING: await dest.ping(msg.data)
            elif msg.type == WSMsgType.PONG: await dest.pong(msg.data)
            else: break
    tasks = [asyncio.create_task(relay(client, remote, inspect_logout=check_ws_logout)), asyncio.create_task(relay(remote, client))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await remote.close()
        await client.close()
    return client
