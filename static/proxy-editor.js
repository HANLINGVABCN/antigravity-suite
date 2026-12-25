/* Submit both representations so the server can reject conflicts before saving. */
((root) => {
    function normalizeProtocol(protocol) {
        const value = String(protocol || '').trim().toLowerCase();
        return ({ss5: 'socks5', socks: 'socks5', socks5h: 'socks5'})[value] || value;
    }
    function safeDecode(text) {
        try { return decodeURIComponent(text); }
        catch { throw new Error('节点链接包含无效的 URL 编码'); }
    }
    function parseLink(link, fallbackName = '导入节点', options = {}) {
        const allowLegacy = Boolean(options && options.allowLegacy);
        const raw = String(link || '').trim();
        if (!raw) throw new Error('请先在上方填写要转换的节点链接');
        if (/[\r\n]/.test(raw)) {
            throw new Error('当前包含多条链接，无法填入单个表单；请仅保留 1 条链接再转换，或清空下方表单直接批量导入');
        }
        const schemeMatch = /^([A-Za-z][A-Za-z0-9+.-]*):\/\//.exec(raw);
        const rawScheme = schemeMatch ? schemeMatch[1].toLowerCase() : 'http';
        const rest = schemeMatch ? raw.slice(schemeMatch[0].length) : raw;
        const protocol = normalizeProtocol(rawScheme);
        const validProtocols = allowLegacy ? ['http', 'https', 'socks5', 'socks4', 'socks4a'] : ['http', 'https', 'socks5'];
        if (!validProtocols.includes(protocol)) {
            throw new Error('节点链接仅支持 HTTP、HTTPS 和 SOCKS5');
        }
        const hashIndex = rest.indexOf('#');
        const beforeHash = hashIndex >= 0 ? rest.slice(0, hashIndex) : rest;
        const rawFragment = hashIndex >= 0 ? rest.slice(hashIndex + 1) : '';
        if (beforeHash.includes('?')) throw new Error('节点链接无效（不支持查询参数）');
        const slashIndex = beforeHash.indexOf('/');
        const authority = slashIndex >= 0 ? beforeHash.slice(0, slashIndex) : beforeHash;
        const pathPart = slashIndex >= 0 ? beforeHash.slice(slashIndex) : '';
        if (pathPart !== '' && pathPart !== '/') throw new Error('节点链接无效（不支持路径参数）');
        if (!authority) throw new Error('节点链接无效：缺少主机地址');

        const atIndex = authority.lastIndexOf('@');
        const userinfo = atIndex >= 0 ? authority.slice(0, atIndex) : '';
        const hostport = atIndex >= 0 ? authority.slice(atIndex + 1) : authority;
        let username = '', password = '';
        if (atIndex >= 0) {
            const colonIndex = userinfo.indexOf(':');
            username = safeDecode(colonIndex >= 0 ? userinfo.slice(0, colonIndex) : userinfo).trim();
            password = colonIndex >= 0 ? safeDecode(userinfo.slice(colonIndex + 1)) : '';
        }

        let host = '', portStr = '';
        if (hostport.startsWith('[')) {
            const closeBracket = hostport.indexOf(']');
            if (closeBracket < 0) throw new Error('节点链接中的 IPv6 地址格式无效');
            host = hostport.slice(1, closeBracket).trim();
            const remainder = hostport.slice(closeBracket + 1);
            if (remainder) {
                const portMatch = /^:(\d+)$/.exec(remainder);
                if (!portMatch) throw new Error('节点链接中的端口格式无效');
                portStr = portMatch[1];
            }
        } else {
            const colonIndex = hostport.lastIndexOf(':');
            if (colonIndex >= 0) {
                const maybePort = hostport.slice(colonIndex + 1);
                if (!/^\d+$/.test(maybePort)) throw new Error('节点链接中的端口必须是 1–65535 的整数');
                host = hostport.slice(0, colonIndex).trim();
                portStr = maybePort;
            } else {
                host = hostport.trim();
            }
        }
        if (!host || /[\/@?#\s\\]/.test(host)) throw new Error('节点链接中的主机地址无效');
        const port = portStr ? Number(portStr) : (rawScheme === 'https' ? 443 : rawScheme === 'http' ? 8080 : 1080);
        if (!Number.isInteger(port) || port < 1 || port > 65535) {
            throw new Error('端口必须是 1–65535 的整数');
        }
        const remark = rawFragment ? safeDecode(rawFragment).trim() : '';
        const name = remark || String(fallbackName || '').trim() || '导入节点';
        return {name, protocol, host, port, username, password};
    }
    function buildLink(fields, options = {}) {
        const allowLegacy = Boolean(options && options.allowLegacy);
        const name = String(fields?.name || '').trim();
        const protocol = normalizeProtocol(fields?.protocol || 'socks5');
        const host = String(fields?.host || '').trim().replace(/^\[|\]$/g, '');
        const rawPort = String(fields?.port ?? '').trim();
        const username = String(fields?.username || '').trim();
        const clearPassword = Boolean(fields?.clear_password);
        const rawPassword = String(fields?.password ?? '');
        const savedPassword = String(options?.savedPassword ?? '');
        const validProtocols = allowLegacy ? ['http', 'https', 'socks5', 'socks4', 'socks4a'] : ['http', 'https', 'socks5'];
        if (!validProtocols.includes(protocol)) {
            throw new Error('仅支持 HTTP、HTTPS 和 SOCKS5 协议');
        }
        if (!name) throw new Error('请先填写节点名称');
        if (!host || /[\/@?#\s\\]/.test(host)) throw new Error('请先填写有效的服务器 IP 或域名');
        if (!/^\d+$/.test(rawPort)) throw new Error('端口必须是 1–65535 的整数');
        const port = Number(rawPort);
        if (!Number.isInteger(port) || port < 1 || port > 65535) {
            throw new Error('端口必须是 1–65535 的整数');
        }
        const password = clearPassword ? '' : (rawPassword !== '' ? rawPassword : savedPassword);
        let auth = '';
        if (username || password) {
            auth = encodeURIComponent(username) + (password !== '' ? ':' + encodeURIComponent(password) : '') + '@';
        }
        const formattedHost = host.includes(':') ? '[' + host + ']' : host;
        return `${protocol}://${auth}${formattedHost}:${port}#${encodeURIComponent(name)}`;
    }
    function syncName(link, previousName, nextName) {
        const value = String(link || '');
        if (!value.trim() || value.includes('\n')) return value;
        const hash = value.indexOf('#');
        let savedName = '';
        try { savedName = hash >= 0 ? decodeURIComponent(value.slice(hash + 1)) : ''; }
        catch { return value; }
        // Preserve a manually changed remark so conflicting entries still fail.
        if (hash >= 0 && savedName !== String(previousName || '').trim()) return value;
        const connection = hash >= 0 ? value.slice(0, hash) : value;
        return connection + '#' + encodeURIComponent(String(nextName || '').trim());
    }
    function buildUpdate(id, originalLink, link, fields) {
        const editedLink = String(link || '').trim();
        if (editedLink) return {...fields, id, link: editedLink};
        return {...fields, id};
    }
    const api = {buildUpdate, syncName, parseLink, buildLink, normalizeProtocol};
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ProxyEditor = api;
})(typeof window !== 'undefined' ? window : globalThis);
