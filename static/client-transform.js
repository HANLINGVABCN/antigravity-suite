/* Native and gateway transformations are checked against the same fixture. */
function endOfMethod(source, start) {
    let depth = 0, quote = null, escaped = false;
    for (let i = source.indexOf('{', start); i < source.length; i++) {
        const char = source[i];
        if (quote) {
            if (escaped) escaped = false;
            else if (char === '\\') escaped = true;
            else if (char === quote) quote = null;
        } else if (['"', "'", '`'].includes(char)) quote = char;
        else if (char === '{') depth++;
        else if (char === '}' && --depth === 0) return i + 1;
    }
    throw new Error('无法识别客户端认证方法');
}
function escapeRegex(value) {
    return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}
function transform(source, bootstrap = '', dock = '') {
    if (source.includes('__AGY_SESSION_GUARD_V2__')) return {source,supported:true};
    if (source.includes('__AGY_SESSION_GUARD_V1__')) return {source,supported:false};
    const logoutMatches = [...source.matchAll(/async\s+logout\s*\(\s*\)\s*\{/g)];
    const loginMatches = [...source.matchAll(/async\s+loginWithRedirect\s*\(/g)];
    if (logoutMatches.length !== 1 || loginMatches.length !== 1) return {source,supported:false};
    const logoutMatch = logoutMatches[0];
    const a = logoutMatch.index, aEnd = endOfMethod(source,a);
    const logoutBody = source.slice(a,aEnd);
    if (!/\.\s*authLogout\s*\(\s*\{\s*\}\s*\)/.test(logoutBody) || !logoutBody.includes('isLoggingOut')) return {source,supported:false};
    const b = loginMatches[0].index, bEnd = endOfMethod(source,b);
    let method = source.slice(b,bEnd);
    const results=[...method.matchAll(/var\s+([A-Za-z_$][\w$]*)\s*=\s*([A-Za-z_$][\w$]*)\s*\.\s*authResult\s*;/g)];
    if (!/\.\s*login\s*\(\s*\{/.test(method) || results.length!==1) return {source,supported:false};
    const result=results[0];
    const hasValidAuthRe = new RegExp('(?:^|[^A-Za-z0-9_$])'+escapeRegex(result[1])+'\\s*\\?\\.\\s*hasValidAuth(?![A-Za-z0-9_$])');
    if(!hasValidAuthRe.test(method))return {source,supported:false};
    const opening = method.indexOf('{');
    method = method.slice(0,opening+1)+'let __agyLoginEvent=await globalThis.__AGY_SESSION__.begin();let __agyLoginFinished=false;try{'+method.slice(opening+1);
    method = method.replace(result[0],()=>result[0]+'__agyLoginFinished=true;await globalThis.__AGY_SESSION__.complete(__agyLoginEvent,!!'+result[1]+'?.hasValidAuth);');
    method=method.slice(0,-1)+'}finally{if(!__agyLoginFinished)await globalThis.__AGY_SESSION__.complete(__agyLoginEvent,false);}}';
    const replacements = [[b,bEnd,method],[a,aEnd,logoutMatch[0]+'await globalThis.__AGY_SESSION__.warn();}']].sort((x,y)=>y[0]-x[0]);
    for (const [start,end,value] of replacements) source=source.slice(0,start)+value+source.slice(end);
    const tail=dock?'\n(()=>{const install=()=>{'+dock+'};document.readyState==="loading"?document.addEventListener("DOMContentLoaded",install,{once:true}):install();})();':'';
    return {source:'/* __AGY_SESSION_GUARD_V2__ */\n'+bootstrap+'\n'+source+tail,supported:true};
}
function blockedLogout(url) {
    try { return /^\/exa\.language_server_pb\.LanguageServerService\/AuthLogout\/?$/i.test(decodeURIComponent(new URL(url).pathname)); }
    catch { return false; }
}
module.exports={transform,blockedLogout};
