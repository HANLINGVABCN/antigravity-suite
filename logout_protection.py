"""Guard the verified native auth service, without blocking unrelated plugin sign-outs."""
import re
from urllib.parse import unquote,urlsplit

WARNING='退出登录可能使已保存的登录凭据失效。请返回配置面板，使用“退出配置”。'
LOGIN_ANCHOR='async loginWithRedirect('
LOGOUT_ANCHOR='async logout(){'
LOGIN_ANCHOR_RE=re.compile(r'async\s+loginWithRedirect\s*\(')
LOGOUT_ANCHOR_RE=re.compile(r'async\s+logout\s*\(\s*\)\s*\{')
AUTH_LOGOUT_CALL_RE=re.compile(r'\.\s*authLogout\s*\(\s*\{\s*\}\s*\)')
LOGIN_CALL_RE=re.compile(r'\.\s*login\s*\(\s*\{')
AUTH_RESULT_RE=re.compile(r'var\s+([A-Za-z_$][\w$]*)\s*=\s*([A-Za-z_$][\w$]*)\s*\.\s*authResult\s*;')
GUARD_MARKER='__AGY_SESSION_GUARD_V2__'


def blocks_logout(url):
    path=unquote(urlsplit(str(url)).path).rstrip('/')
    return bool(re.fullmatch(r'/exa\.language_server_pb\.LanguageServerService/AuthLogout',path,re.I))


_WS_LOGOUT_RE = re.compile(rb'exa\.language_server_pb\.LanguageServerService/AuthLogout', re.I)


def blocks_ws_logout(payload):
    if isinstance(payload, str):
        data = payload.encode('utf-8', 'ignore')
    elif isinstance(payload, (bytes, bytearray, memoryview)):
        data = bytes(payload)
    else:
        return False
    return bool(_WS_LOGOUT_RE.search(data))


def method_end(source,start):
    opening=source.index('{',start);depth=0;quote=None;escape=False;i=opening
    while i<len(source):
        char=source[i]
        if quote:
            if escape:escape=False
            elif char=='\\':escape=True
            elif char==quote:quote=None
        elif char in ('"',"'",'`'):quote=char
        elif char=='{':depth+=1
        elif char=='}':
            depth-=1
            if not depth:return i+1
        i+=1
    raise ValueError('无法识别客户端认证方法')


def transform_client(source, bootstrap='', dock=''):
    if GUARD_MARKER in source:return source,True
    if '__AGY_SESSION_GUARD_V1__' in source:return source,False
    logout_matches=list(LOGOUT_ANCHOR_RE.finditer(source))
    login_matches=list(LOGIN_ANCHOR_RE.finditer(source))
    if len(logout_matches)!=1 or len(login_matches)!=1:return source,False
    logout_match=logout_matches[0]
    logout_start=logout_match.start();logout_end=method_end(source,logout_start)
    logout_body=source[logout_start:logout_end]
    if not AUTH_LOGOUT_CALL_RE.search(logout_body) or 'isLoggingOut' not in logout_body:return source,False
    login_start=login_matches[0].start();login_end=method_end(source,login_start)
    login=source[login_start:login_end]
    results=list(AUTH_RESULT_RE.finditer(login))
    if not LOGIN_CALL_RE.search(login) or len(results)!=1:return source,False
    result=results[0]
    if not re.search(r'(?:^|[^A-Za-z0-9_$])'+re.escape(result.group(1))+r'\s*\?\.\s*hasValidAuth(?![A-Za-z0-9_$])',login):return source,False
    opening=login.index('{')
    login=login[:opening+1]+'let __agyLoginEvent=await globalThis.__AGY_SESSION__.begin();let __agyLoginFinished=false;try{'+login[opening+1:]
    login=login.replace(result.group(0),result.group(0)+'__agyLoginFinished=true;await globalThis.__AGY_SESSION__.complete(__agyLoginEvent,!!'+result.group(1)+'?.hasValidAuth);',1)
    login=login[:-1]+'}finally{if(!__agyLoginFinished)await globalThis.__AGY_SESSION__.complete(__agyLoginEvent,false);}}'
    # Replace the entire verified method: no original catch/finally can clear the actor.
    replacements=[(login_start,login_end,login),(logout_start,logout_end,logout_match.group(0)+'await globalThis.__AGY_SESSION__.warn();}')]
    for start,end,text in sorted(replacements,reverse=True):source=source[:start]+text+source[end:]
    tail=''
    if dock:tail='\n(()=>{const install=()=>{'+dock+'};document.readyState==="loading"?document.addEventListener("DOMContentLoaded",install,{once:true}):install();})();'
    return '/* '+GUARD_MARKER+' */\n'+bootstrap+'\n'+source+tail,True
