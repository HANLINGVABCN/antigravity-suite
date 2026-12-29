/* Bidirectional link parser, builder, and remark sync for all supported proxy protocols. */
((root) => {
    const BASIC_PROTOCOLS = ['http', 'https', 'socks5'];
    const LEGACY_PROTOCOLS = ['socks4', 'socks4a'];
    const ADVANCED_PROTOCOLS = ['vless', 'hysteria2', 'tuic', 'trojan', 'vmess', 'anytls', 'shadowsocks'];
    const SUPPORTED_PROTOCOLS = BASIC_PROTOCOLS.concat(ADVANCED_PROTOCOLS);
    const PROTOCOL_ALIASES = {
        ss5: 'socks5',
        socks: 'socks5',
        socks5h: 'socks5',
        hy2: 'hysteria2',
        ss: 'shadowsocks',
    };
    const TRANSPORT_ALIASES = {
        '': 'tcp',
        raw: 'tcp',
        tcp: 'tcp',
        ws: 'ws',
        websocket: 'ws',
        grpc: 'grpc',
        httpupgrade: 'httpupgrade',
        http: 'http',
        h2: 'http',
        xhttp: 'xhttp',
        splithttp: 'xhttp',
    };
    const SS_METHODS = new Set([
        '2022-blake3-aes-128-gcm',
        '2022-blake3-aes-256-gcm',
        '2022-blake3-chacha20-poly1305',
        'aes-128-gcm',
        'aes-192-gcm',
        'aes-256-gcm',
        'chacha20-ietf-poly1305',
        'xchacha20-ietf-poly1305',
        'aes-128-ctr',
        'aes-192-ctr',
        'aes-256-ctr',
        'aes-128-cfb',
        'aes-192-cfb',
        'aes-256-cfb',
        'rc4-md5',
        'chacha20-ietf',
        'xchacha20',
        'none',
        'plain',
    ]);

    function normalizeProtocol(protocol) {
        const value = String(protocol || '').trim().toLowerCase();
        return PROTOCOL_ALIASES[value] || value;
    }

    function safeDecode(text) {
        try { return decodeURIComponent(text); }
        catch { throw new Error('节点链接包含无效的 URL 编码'); }
    }

    function decodeBase64Utf8(raw) {
        let cleaned = String(raw || '').trim().replace(/\s+/g, '');
        if (!cleaned) throw new Error('Base64 内容为空');
        cleaned = cleaned.replace(/-/g, '+').replace(/_/g, '/');
        while (cleaned.length % 4 !== 0) cleaned += '=';
        try {
            if (typeof Buffer !== 'undefined') {
                return Buffer.from(cleaned, 'base64').toString('utf8');
            }
            const bin = atob(cleaned);
            const bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
            return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
        } catch {
            throw new Error('Base64 解码失败');
        }
    }

    function encodeBase64Utf8(text, urlSafe = false) {
        let out;
        if (typeof Buffer !== 'undefined') {
            out = Buffer.from(String(text), 'utf8').toString('base64');
        } else {
            const bytes = new TextEncoder().encode(String(text));
            let bin = '';
            for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
            out = btoa(bin);
        }
        if (urlSafe) out = out.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
        return out;
    }

    function parseBool(value) {
        if (typeof value === 'boolean') return value;
        const low = String(value ?? '').trim().toLowerCase();
        return low === '1' || low === 'true' || low === 'yes' || low === 'on';
    }

    function parseAlpn(value) {
        if (Array.isArray(value)) {
            return value.map(s => String(s || '').trim()).filter(Boolean);
        }
        return String(value || '').split(',').map(s => s.trim()).filter(Boolean);
    }

    function parseNonNegInt(value) {
        if (value === undefined || value === null || value === '') return 0;
        const m = /^(\d+)\s*(?:mbps|m)?$/i.exec(String(value).trim());
        if (!m) throw new Error('数值参数格式无效');
        return Number(m[1]);
    }

    function splitHostPort(hostport, defaultPort) {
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
        const port = portStr ? Number(portStr) : defaultPort;
        if (!Number.isInteger(port) || port < 1 || port > 65535) {
            throw new Error('端口必须是 1–65535 的整数');
        }
        return { host, port };
    }

    function parseQueryMap(queryStr) {
        const map = {};
        if (!queryStr) return map;
        for (const part of queryStr.split('&')) {
            if (!part) continue;
            const eq = part.indexOf('=');
            const rawK = eq >= 0 ? part.slice(0, eq) : part;
            const rawV = eq >= 0 ? part.slice(eq + 1) : '';
            const k = safeDecode(rawK.replace(/\+/g, '%20'));
            const v = safeDecode(rawV.replace(/\+/g, '%20'));
            if (!(k in map)) map[k] = v;
            const low = k.toLowerCase();
            if (!(low in map)) map[low] = v;
        }
        return map;
    }

    function qget(qs, ...keys) {
        for (const k of keys) {
            if (qs[k] !== undefined && qs[k] !== '') return qs[k];
            const low = k.toLowerCase();
            if (qs[low] !== undefined && qs[low] !== '') return qs[low];
        }
        return '';
    }

    function parseUriParts(rest) {
        const hashIdx = rest.indexOf('#');
        const beforeHash = hashIdx >= 0 ? rest.slice(0, hashIdx) : rest;
        const fragment = hashIdx >= 0 ? safeDecode(rest.slice(hashIdx + 1)).trim() : '';
        const qIdx = beforeHash.indexOf('?');
        const beforeQuery = qIdx >= 0 ? beforeHash.slice(0, qIdx) : beforeHash;
        const queryStr = qIdx >= 0 ? beforeHash.slice(qIdx + 1) : '';
        const slashIdx = beforeQuery.indexOf('/');
        const authority = slashIdx >= 0 ? beforeQuery.slice(0, slashIdx) : beforeQuery;
        const pathPart = slashIdx >= 0 ? beforeQuery.slice(slashIdx) : '';
        const atIdx = authority.lastIndexOf('@');
        const userinfo = atIdx >= 0 ? authority.slice(0, atIdx) : '';
        const hostport = atIdx >= 0 ? authority.slice(atIdx + 1) : authority;
        return { userinfo, hostport, pathPart, qs: parseQueryMap(queryStr), fragment };
    }

    function cleanTransportFields(qs, defaultType = 'tcp') {
        const out = {};
        const rawT = (qget(qs, 'type', 'net') || defaultType).toLowerCase();
        const tr = TRANSPORT_ALIASES[rawT] || rawT;
        if (tr !== 'tcp') out.transport = tr;
        const path = qget(qs, 'path');
        const host = qget(qs, 'host');
        const serviceName = qget(qs, 'serviceName', 'service_name');
        const mode = qget(qs, 'mode');
        const headerType = qget(qs, 'headerType', 'header_type');
        if (path) out.path = path;
        if (host) out.host = host;
        if (serviceName) out.service_name = serviceName;
        if (mode) out.mode = mode;
        if (headerType && headerType.toLowerCase() !== 'none') out.header_type = headerType;
        return out;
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
        const validProtocols = allowLegacy ? SUPPORTED_PROTOCOLS.concat(LEGACY_PROTOCOLS) : SUPPORTED_PROTOCOLS;
        if (!validProtocols.includes(protocol)) {
            throw new Error('仅支持 HTTP、HTTPS、SOCKS5、VLESS、Hysteria2、TUIC、Trojan、VMess、AnyTLS 和 Shadowsocks 协议');
        }

        // Basic / legacy protocols (preserve exact 6-key return object for backward compatibility)
        if (BASIC_PROTOCOLS.includes(protocol) || LEGACY_PROTOCOLS.includes(protocol)) {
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
            const defaultPort = rawScheme === 'https' ? 443 : rawScheme === 'http' ? 8080 : 1080;
            const { host, port } = splitHostPort(hostport, defaultPort);
            const remark = rawFragment ? safeDecode(rawFragment).trim() : '';
            const name = remark || String(fallbackName || '').trim() || '导入节点';
            return { name, protocol, host, port, username, password };
        }

        const fallback = String(fallbackName || '').trim() || '导入节点';

        if (protocol === 'vmess') {
            const hashIdx = rest.indexOf('#');
            const beforeHash = hashIdx >= 0 ? rest.slice(0, hashIdx) : rest;
            const fragName = hashIdx >= 0 ? safeDecode(rest.slice(hashIdx + 1)).trim() : '';
            if (beforeHash.split('?')[0].includes('@')) {
                const { userinfo, hostport, pathPart, qs, fragment } = parseUriParts(rest);
                if (pathPart !== '' && pathPart !== '/') throw new Error('VMess 节点链接路径无效');
                const { host, port } = splitHostPort(hostport, 443);
                const uuid = safeDecode(userinfo).split(':')[0].trim();
                if (!uuid) throw new Error('VMess 缺少 UUID');
                const config = { uuid };
                const aid = parseNonNegInt(qget(qs, 'aid', 'alterId', 'alter_id'));
                if (aid) config.alter_id = aid;
                const scy = (qget(qs, 'scy', 'cipher', 'encryption') || 'auto').toLowerCase();
                if (scy !== 'auto') config.cipher = scy;
                const secRaw = (qget(qs, 'security', 'tls') || 'none').toLowerCase();
                if (secRaw === 'tls' || secRaw === '1' || secRaw === 'true') config.security = 'tls';
                const sni = qget(qs, 'sni', 'servername');
                const fp = qget(qs, 'fp', 'fingerprint');
                const alpn = parseAlpn(qget(qs, 'alpn'));
                if (sni) config.sni = sni;
                if (fp) config.fp = fp;
                if (alpn.length) config.alpn = alpn;
                if (parseBool(qget(qs, 'allowInsecure', 'insecure', 'allow_insecure'))) config.insecure = true;
                Object.assign(config, cleanTransportFields(qs));
                return { name: fragment || fallback, protocol: 'vmess', host, port, username: '', password: '', config };
            }
            let payload;
            try { payload = JSON.parse(decodeBase64Utf8(beforeHash)); }
            catch { throw new Error('VMess Base64 链接格式无效'); }
            if (!payload || typeof payload !== 'object') throw new Error('VMess 链接 JSON 内容无效');
            const host = String(payload.add || '').trim().replace(/^\[|\]$/g, '');
            const port = Number(payload.port);
            if (!host || !Number.isInteger(port) || port < 1 || port > 65535) throw new Error('VMess 节点地址或端口无效');
            const uuid = String(payload.id || '').trim();
            if (!uuid) throw new Error('VMess 缺少 UUID');
            const config = { uuid };
            const aid = parseNonNegInt(payload.aid || 0);
            if (aid) config.alter_id = aid;
            const scy = String(payload.scy || 'auto').trim().toLowerCase();
            if (scy && scy !== 'auto') config.cipher = scy;
            const tlsVal = String(payload.tls || '').trim().toLowerCase();
            if (tlsVal === 'tls' || tlsVal === '1' || tlsVal === 'true' || tlsVal === 'xtls') config.security = 'tls';
            const netRaw = String(payload.net || 'tcp').trim().toLowerCase();
            const tr = TRANSPORT_ALIASES[netRaw] || netRaw;
            if (tr !== 'tcp') config.transport = tr;
            const htype = String(payload.type || '').trim();
            if (htype && htype.toLowerCase() !== 'none') config.header_type = htype;
            if (payload.host) config.host = String(payload.host).trim();
            const rawPath = String(payload.path || '').trim();
            const svc = String(payload.serviceName || '').trim();
            if (tr === 'grpc' && !svc && rawPath) config.service_name = rawPath;
            else {
                if (rawPath) config.path = rawPath;
                if (svc) config.service_name = svc;
            }
            if (payload.sni) config.sni = String(payload.sni).trim();
            if (payload.fp) config.fp = String(payload.fp).trim();
            const alpn = parseAlpn(payload.alpn);
            if (alpn.length) config.alpn = alpn;
            if (parseBool(payload.allowInsecure ?? payload['skip-cert-verify'])) config.insecure = true;
            const name = fragName || String(payload.ps || '').trim() || fallback;
            return { name, protocol: 'vmess', host, port, username: '', password: '', config };
        }

        if (protocol === 'shadowsocks') {
            const { userinfo, hostport, pathPart, qs, fragment } = parseUriParts(rest);
            if (pathPart !== '' && pathPart !== '/') throw new Error('Shadowsocks 链接路径无效');
            let method = '', password = '', host = '', port = 0;
            if (userinfo) {
                const hp = splitHostPort(hostport, 0);
                host = hp.host; port = hp.port;
                const rawUi = safeDecode(userinfo);
                const colon = rawUi.indexOf(':');
                if (colon > 0 && SS_METHODS.has(rawUi.slice(0, colon).trim().toLowerCase())) {
                    method = rawUi.slice(0, colon).trim().toLowerCase();
                    password = rawUi.slice(colon + 1);
                } else {
                    const dec = decodeBase64Utf8(rawUi);
                    const c = dec.indexOf(':');
                    if (c < 0) throw new Error('Shadowsocks 认证信息格式无效');
                    method = dec.slice(0, c).trim().toLowerCase();
                    password = dec.slice(c + 1);
                }
            } else {
                if (!hostport) throw new Error('Shadowsocks 链接缺少节点信息');
                const decAll = decodeBase64Utf8(safeDecode(hostport));
                const at = decAll.lastIndexOf('@');
                if (at < 0) throw new Error('Shadowsocks 链接格式无效');
                const creds = decAll.slice(0, at);
                const c = creds.indexOf(':');
                if (c < 0) throw new Error('Shadowsocks 链接缺少加密方式或密码');
                method = creds.slice(0, c).trim().toLowerCase();
                password = creds.slice(c + 1);
                const hp = splitHostPort(decAll.slice(at + 1), 0);
                host = hp.host; port = hp.port;
            }
            if (!SS_METHODS.has(method)) throw new Error('不支持的 Shadowsocks 加密方式：' + (method || '未指定'));
            if (method !== 'none' && method !== 'plain' && !password) throw new Error('Shadowsocks 必须填写密码');
            const config = { method };
            const rawPlugin = qget(qs, 'plugin');
            if (rawPlugin) {
                const semi = rawPlugin.indexOf(';');
                if (semi >= 0) {
                    config.plugin = rawPlugin.slice(0, semi).trim();
                    const opts = rawPlugin.slice(semi + 1).trim();
                    if (opts) config.plugin_opts = opts;
                } else {
                    config.plugin = rawPlugin.trim();
                }
            }
            if (parseBool(qget(qs, 'uot', 'udp_over_tcp'))) config.uot = true;
            return { name: fragment || fallback, protocol: 'shadowsocks', host, port, username: '', password, config };
        }

        const { userinfo, hostport, pathPart, qs, fragment } = parseUriParts(rest);
        if (pathPart !== '' && pathPart !== '/') throw new Error('节点链接路径无效');
        const { host, port } = splitHostPort(hostport, 443);
        const name = fragment || fallback;

        if (protocol === 'vless') {
            const uuid = safeDecode(userinfo).split(':')[0].trim();
            if (!uuid) throw new Error('VLESS 缺少 UUID');
            const config = { uuid };
            const sec = (qget(qs, 'security') || 'none').toLowerCase();
            if (sec !== 'none') config.security = sec;
            const enc = qget(qs, 'encryption');
            if (enc && enc !== 'none') config.encryption = enc;
            const flow = qget(qs, 'flow');
            if (flow) config.flow = flow;
            const sni = qget(qs, 'sni', 'servername');
            const fp = qget(qs, 'fp', 'fingerprint');
            const alpn = parseAlpn(qget(qs, 'alpn'));
            if (sni) config.sni = sni;
            if (fp) config.fp = fp;
            if (alpn.length) config.alpn = alpn;
            if (parseBool(qget(qs, 'allowInsecure', 'insecure', 'allow_insecure'))) config.insecure = true;
            if (sec === 'reality') {
                const pbk = qget(qs, 'pbk');
                if (!pbk) throw new Error('VLESS Reality 必须填写公钥 (pbk)');
                config.pbk = pbk;
                const sid = qget(qs, 'sid');
                const spx = qget(qs, 'spx');
                if (sid) config.sid = sid;
                if (spx) config.spx = spx;
            }
            const pkt = qget(qs, 'packetEncoding', 'packet_encoding');
            if (pkt) config.packet_encoding = pkt;
            Object.assign(config, cleanTransportFields(qs));
            return { name, protocol: 'vless', host, port, username: '', password: '', config };
        }

        if (protocol === 'hysteria2') {
            const password = safeDecode(userinfo);
            if (!password) throw new Error('Hysteria2 必须填写认证密码');
            const config = {};
            const sni = qget(qs, 'sni', 'servername');
            const alpn = parseAlpn(qget(qs, 'alpn'));
            if (sni) config.sni = sni;
            if (alpn.length) config.alpn = alpn;
            if (parseBool(qget(qs, 'insecure', 'allowInsecure', 'allow_insecure'))) config.insecure = true;
            const obfs = qget(qs, 'obfs').toLowerCase();
            const obfsPwd = qget(qs, 'obfs-password', 'obfs_password');
            if (obfs) {
                config.obfs = obfs;
                if (obfsPwd) config.obfs_password = obfsPwd;
            }
            const pin = qget(qs, 'pinSHA256', 'pin_sha256');
            if (pin) config.pin_sha256 = pin;
            const up = parseNonNegInt(qget(qs, 'up', 'upmbps', 'up_mbps'));
            const down = parseNonNegInt(qget(qs, 'down', 'downmbps', 'down_mbps'));
            if (up > 0) config.up_mbps = up;
            if (down > 0) config.down_mbps = down;
            const mport = qget(qs, 'mport');
            if (mport) config.mport = mport;
            return { name, protocol: 'hysteria2', host, port, username: '', password, config };
        }

        if (protocol === 'tuic') {
            const colon = userinfo.indexOf(':');
            const uuid = safeDecode(colon >= 0 ? userinfo.slice(0, colon) : userinfo).trim();
            const password = colon >= 0 ? safeDecode(userinfo.slice(colon + 1)) : '';
            if (!uuid) throw new Error('TUIC 缺少 UUID');
            const config = {
                uuid,
                congestion_control: (qget(qs, 'congestion_control') || 'bbr').toLowerCase(),
                udp_relay_mode: (qget(qs, 'udp_relay_mode') || 'native').toLowerCase(),
            };
            const sni = qget(qs, 'sni', 'servername');
            const alpn = parseAlpn(qget(qs, 'alpn'));
            if (sni) config.sni = sni;
            if (alpn.length) config.alpn = alpn;
            if (parseBool(qget(qs, 'allow_insecure', 'insecure', 'allowInsecure'))) config.insecure = true;
            if (parseBool(qget(qs, 'disable_sni'))) config.disable_sni = true;
            if (parseBool(qget(qs, 'zero_rtt_handshake'))) config.zero_rtt_handshake = true;
            return { name, protocol: 'tuic', host, port, username: '', password, config };
        }

        if (protocol === 'trojan') {
            const password = safeDecode(userinfo);
            if (!password) throw new Error('Trojan 必须填写密码');
            const config = {};
            const sni = qget(qs, 'sni', 'servername');
            const fp = qget(qs, 'fp', 'fingerprint');
            const alpn = parseAlpn(qget(qs, 'alpn'));
            if (sni) config.sni = sni;
            if (fp) config.fp = fp;
            if (alpn.length) config.alpn = alpn;
            if (parseBool(qget(qs, 'allowInsecure', 'insecure', 'allow_insecure'))) config.insecure = true;
            Object.assign(config, cleanTransportFields(qs));
            return { name, protocol: 'trojan', host, port, username: '', password, config };
        }

        if (protocol === 'anytls') {
            const password = safeDecode(userinfo);
            if (!password) throw new Error('AnyTLS 必须填写密码');
            const config = {};
            const sni = qget(qs, 'sni', 'servername');
            const fp = qget(qs, 'fp', 'fingerprint');
            const alpn = parseAlpn(qget(qs, 'alpn'));
            if (sni) config.sni = sni;
            if (fp) config.fp = fp;
            if (alpn.length) config.alpn = alpn;
            if (parseBool(qget(qs, 'insecure', 'allowInsecure', 'allow_insecure'))) config.insecure = true;
            const checkInterval = qget(qs, 'idle_session_check_interval');
            const idleTimeout = qget(qs, 'idle_session_timeout');
            const minIdle = qget(qs, 'min_idle_session');
            if (checkInterval) config.idle_session_check_interval = checkInterval;
            if (idleTimeout) config.idle_session_timeout = idleTimeout;
            if (minIdle !== '') config.min_idle_session = parseNonNegInt(minIdle);
            return { name, protocol: 'anytls', host, port, username: '', password, config };
        }

        throw new Error('仅支持 HTTP、HTTPS、SOCKS5、VLESS、Hysteria2、TUIC、Trojan、VMess、AnyTLS 和 Shadowsocks 协议');
    }

    function encodeQuery(pairs) {
        const items = pairs.filter(([, v]) => v !== undefined && v !== null && String(v) !== '');
        if (!items.length) return '';
        return '?' + items.map(([k, v]) => encodeURIComponent(k) + '=' + encodeURIComponent(String(v))).join('&');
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
        const validProtocols = allowLegacy ? SUPPORTED_PROTOCOLS.concat(LEGACY_PROTOCOLS) : SUPPORTED_PROTOCOLS;
        if (!validProtocols.includes(protocol)) {
            throw new Error('仅支持 HTTP、HTTPS、SOCKS5、VLESS、Hysteria2、TUIC、Trojan、VMess、AnyTLS 和 Shadowsocks 协议');
        }
        if (!name) throw new Error('请先填写节点名称');
        if (!host || /[\/@?#\s\\]/.test(host)) throw new Error('请先填写有效的服务器 IP 或域名');
        if (!/^\d+$/.test(rawPort)) throw new Error('端口必须是 1–65535 的整数');
        const port = Number(rawPort);
        if (!Number.isInteger(port) || port < 1 || port > 65535) {
            throw new Error('端口必须是 1–65535 的整数');
        }
        const password = clearPassword ? '' : (rawPassword !== '' ? rawPassword : savedPassword);
        const formattedHost = host.includes(':') ? '[' + host + ']' : host;
        const frag = '#' + encodeURIComponent(name);

        if (BASIC_PROTOCOLS.includes(protocol) || LEGACY_PROTOCOLS.includes(protocol)) {
            let auth = '';
            if (username || password) {
                auth = encodeURIComponent(username) + (password !== '' ? ':' + encodeURIComponent(password) : '') + '@';
            }
            return `${protocol}://${auth}${formattedHost}:${port}${frag}`;
        }

        const cfg = Object.assign({}, fields?.config || {});
        const savedUuid = String(options?.savedUuid ?? '');
        const savedObfsPwd = String(options?.savedObfsPassword ?? '');
        const alpnList = parseAlpn(cfg.alpn);

        if (protocol === 'vless') {
            const uid = String(cfg.uuid || '').trim() || savedUuid;
            if (!uid) throw new Error('VLESS 必须填写 UUID');
            const sec = String(cfg.security || 'none').toLowerCase();
            const pairs = [['encryption', String(cfg.encryption || 'none')]];
            if (cfg.flow) pairs.push(['flow', String(cfg.flow)]);
            pairs.push(['security', sec]);
            if (cfg.sni) pairs.push(['sni', String(cfg.sni)]);
            if (cfg.fp) pairs.push(['fp', String(cfg.fp)]);
            if (alpnList.length) pairs.push(['alpn', alpnList.join(',')]);
            if (cfg.insecure) pairs.push(['allowInsecure', '1']);
            if (sec === 'reality') {
                if (!cfg.pbk) throw new Error('VLESS Reality 必须填写公钥 (pbk)');
                pairs.push(['pbk', String(cfg.pbk)]);
                if (cfg.sid) pairs.push(['sid', String(cfg.sid)]);
                if (cfg.spx) pairs.push(['spx', String(cfg.spx)]);
            }
            pairs.push(['type', String(cfg.transport || 'tcp')]);
            if (cfg.host) pairs.push(['host', String(cfg.host)]);
            if (cfg.path) pairs.push(['path', String(cfg.path)]);
            if (cfg.service_name) pairs.push(['serviceName', String(cfg.service_name)]);
            if (cfg.mode) pairs.push(['mode', String(cfg.mode)]);
            if (cfg.packet_encoding) pairs.push(['packetEncoding', String(cfg.packet_encoding)]);
            return `vless://${encodeURIComponent(uid)}@${formattedHost}:${port}${encodeQuery(pairs)}${frag}`;
        }

        if (protocol === 'hysteria2') {
            if (!password) throw new Error('Hysteria2 必须填写认证密码');
            const auth = encodeURIComponent(password).replace(/%3A/gi, ':');
            const pairs = [];
            if (cfg.sni) pairs.push(['sni', String(cfg.sni)]);
            if (cfg.insecure) pairs.push(['insecure', '1']);
            if (alpnList.length) pairs.push(['alpn', alpnList.join(',')]);
            if (cfg.obfs) {
                const opwd = String(cfg.obfs_password || '').trim() || savedObfsPwd;
                if (!opwd) throw new Error('启用 salamander 混淆时必须填写混淆密码');
                pairs.push(['obfs', String(cfg.obfs)]);
                pairs.push(['obfs-password', opwd]);
            }
            if (cfg.pin_sha256) pairs.push(['pinSHA256', String(cfg.pin_sha256)]);
            if (cfg.up_mbps) pairs.push(['up', String(cfg.up_mbps)]);
            if (cfg.down_mbps) pairs.push(['down', String(cfg.down_mbps)]);
            if (cfg.mport) pairs.push(['mport', String(cfg.mport)]);
            return `hysteria2://${auth}@${formattedHost}:${port}/${encodeQuery(pairs)}${frag}`;
        }

        if (protocol === 'tuic') {
            const uid = String(cfg.uuid || '').trim() || savedUuid;
            if (!uid) throw new Error('TUIC 必须填写 UUID');
            const auth = password !== '' ? `${encodeURIComponent(uid)}:${encodeURIComponent(password)}` : encodeURIComponent(uid);
            const pairs = [
                ['congestion_control', String(cfg.congestion_control || 'bbr')],
                ['udp_relay_mode', String(cfg.udp_relay_mode || 'native')],
            ];
            if (cfg.sni) pairs.push(['sni', String(cfg.sni)]);
            if (alpnList.length) pairs.push(['alpn', alpnList.join(',')]);
            if (cfg.insecure) pairs.push(['allow_insecure', '1']);
            if (cfg.disable_sni) pairs.push(['disable_sni', '1']);
            if (cfg.zero_rtt_handshake) pairs.push(['zero_rtt_handshake', '1']);
            return `tuic://${auth}@${formattedHost}:${port}${encodeQuery(pairs)}${frag}`;
        }

        if (protocol === 'trojan') {
            if (!password) throw new Error('Trojan 必须填写密码');
            const pairs = [];
            if (cfg.sni) pairs.push(['sni', String(cfg.sni)]);
            if (cfg.fp) pairs.push(['fp', String(cfg.fp)]);
            if (alpnList.length) pairs.push(['alpn', alpnList.join(',')]);
            if (cfg.insecure) pairs.push(['allowInsecure', '1']);
            const tr = String(cfg.transport || 'tcp');
            if (tr !== 'tcp') pairs.push(['type', tr]);
            if (cfg.host) pairs.push(['host', String(cfg.host)]);
            if (cfg.path) pairs.push(['path', String(cfg.path)]);
            if (cfg.service_name) pairs.push(['serviceName', String(cfg.service_name)]);
            if (cfg.mode) pairs.push(['mode', String(cfg.mode)]);
            return `trojan://${encodeURIComponent(password)}@${formattedHost}:${port}${encodeQuery(pairs)}${frag}`;
        }

        if (protocol === 'vmess') {
            const uid = String(cfg.uuid || '').trim() || savedUuid;
            if (!uid) throw new Error('VMess 必须填写 UUID');
            const tr = String(cfg.transport || 'tcp');
            const payload = {
                v: '2',
                ps: name,
                add: host,
                port: String(port),
                id: uid,
                aid: String(Number(cfg.alter_id || 0)),
                scy: String(cfg.cipher || 'auto'),
                net: tr,
                type: String(cfg.header_type || 'none'),
                host: String(cfg.host || ''),
                path: String(tr === 'grpc' && cfg.service_name ? cfg.service_name : (cfg.path || '')),
                tls: cfg.security === 'tls' ? 'tls' : '',
                sni: String(cfg.sni || ''),
                alpn: alpnList.join(','),
                fp: String(cfg.fp || ''),
            };
            if (cfg.insecure) payload.allowInsecure = true;
            return 'vmess://' + encodeBase64Utf8(JSON.stringify(payload), false);
        }

        if (protocol === 'anytls') {
            if (!password) throw new Error('AnyTLS 必须填写密码');
            const pairs = [];
            if (cfg.sni) pairs.push(['sni', String(cfg.sni)]);
            if (cfg.fp) pairs.push(['fp', String(cfg.fp)]);
            if (alpnList.length) pairs.push(['alpn', alpnList.join(',')]);
            if (cfg.insecure) pairs.push(['insecure', '1']);
            if (cfg.idle_session_check_interval) pairs.push(['idle_session_check_interval', String(cfg.idle_session_check_interval)]);
            if (cfg.idle_session_timeout) pairs.push(['idle_session_timeout', String(cfg.idle_session_timeout)]);
            if (cfg.min_idle_session !== undefined && cfg.min_idle_session !== '') pairs.push(['min_idle_session', String(cfg.min_idle_session)]);
            return `anytls://${encodeURIComponent(password)}@${formattedHost}:${port}${encodeQuery(pairs)}${frag}`;
        }

        if (protocol === 'shadowsocks') {
            const method = String(cfg.method || '').trim().toLowerCase();
            if (!SS_METHODS.has(method)) throw new Error('请选择有效的 Shadowsocks 加密方式');
            if (method !== 'none' && method !== 'plain' && !password) throw new Error('Shadowsocks 必须填写密码');
            const userinfoB64 = encodeBase64Utf8(`${method}:${password}`, true);
            const pairs = [];
            if (cfg.plugin) {
                pairs.push(['plugin', cfg.plugin_opts ? `${cfg.plugin};${cfg.plugin_opts}` : String(cfg.plugin)]);
            }
            if (cfg.uot) pairs.push(['uot', '1']);
            const query = encodeQuery(pairs);
            const slash = query ? '/' : '';
            return `ss://${userinfoB64}@${formattedHost}:${port}${slash}${query}${frag}`;
        }

        throw new Error('仅支持 HTTP、HTTPS、SOCKS5、VLESS、Hysteria2、TUIC、Trojan、VMess、AnyTLS 和 Shadowsocks 协议');
    }

    function syncName(link, previousName, nextName) {
        const value = String(link || '');
        if (!value.trim() || value.includes('\n')) return value;
        const prevClean = String(previousName || '').trim();
        const nextClean = String(nextName || '').trim();
        if (/^vmess:\/\//i.test(value.trim())) {
            const body = value.trim().slice(8);
            if (!body.includes('#') && !body.split('?')[0].includes('@')) {
                try {
                    const payload = JSON.parse(decodeBase64Utf8(body));
                    if (payload && typeof payload === 'object') {
                        const savedPs = String(payload.ps || '').trim();
                        if (savedPs && savedPs !== prevClean) return value;
                        payload.ps = nextClean;
                        return 'vmess://' + encodeBase64Utf8(JSON.stringify(payload), false);
                    }
                } catch {
                    return value;
                }
            }
        }
        const hash = value.indexOf('#');
        let savedName = '';
        try { savedName = hash >= 0 ? decodeURIComponent(value.slice(hash + 1)) : ''; }
        catch { return value; }
        // Preserve a manually changed remark so conflicting entries still fail.
        if (hash >= 0 && savedName !== prevClean) return value;
        const connection = hash >= 0 ? value.slice(0, hash) : value;
        return connection + '#' + encodeURIComponent(nextClean);
    }

    function buildUpdate(id, originalLink, link, fields) {
        const editedLink = String(link || '').trim();
        if (editedLink) return { ...fields, id, link: editedLink };
        return { ...fields, id };
    }

    const api = {
        buildUpdate,
        syncName,
        parseLink,
        buildLink,
        normalizeProtocol,
        SUPPORTED_PROTOCOLS,
        BASIC_PROTOCOLS,
        ADVANCED_PROTOCOLS,
    };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ProxyEditor = api;
})(typeof window !== 'undefined' ? window : globalThis);
