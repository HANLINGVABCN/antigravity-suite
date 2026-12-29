/* Loaded before the native application. CSP is the primary network boundary. */
((root) => {
    'use strict';

    const PROTECTED_GOOGLE_DOMAINS = [
        'google.com', 'googleapis.com', 'gstatic.com', 'googleusercontent.com',
        'antigravity.google', 'deepmind.google', 'youtube.com', 'youtu.be',
        'gmail.com', 'googlemail.com', 'g.co', 'goo.gl', 'withgoogle.com',
        'googlesource.com', 'firebaseapp.com', 'web.app', 'googleblog.com',
        'android.com', 'chromium.org', 'chrome.com', 'google.dev',
        'gvt1.com', 'gvt2.com', 'ggpht.com', 'doubleclick.net',
        'googleadservices.com', 'googlesyndication.com', 'googletagmanager.com',
        'google-analytics.com', 'recaptcha.net',
    ];
    const GOOGLE_CCTLD_RE = /^(?:[a-z0-9-]+\.)*google(?:\.(?:co|com)\.[a-z]{2,3}|\.[a-z]{2,3})?$/i;
    const DEFAULT_TRUSTED_DOMAINS = [
        'github.com', '*.github.com', 'gist.github.com', 'gitlab.com', '*.gitlab.com',
        'bitbucket.org', 'npmjs.com', 'www.npmjs.com', 'pypi.org', 'open-vsx.org',
        'marketplace.visualstudio.com', 'stackoverflow.com', 'developer.mozilla.org',
        'hub.docker.com', 'cloudflare.com', 'dash.cloudflare.com', 'vercel.com',
        '*.vercel.com', 'huggingface.co',
    ];
    const CALLBACK_PARAMS = ['redirect_uri', 'callback', 'callback_url', 'return_to', 'next'];
    const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);

    function normalizeHost(host) {
        return String(host || '').trim().toLowerCase().replace(/\.+$/, '');
    }

    function isProtectedGoogleHost(host, extraProtected) {
        const clean = normalizeHost(host).replace(/^\*\./, '');
        if (!clean) return false;
        const list = Array.isArray(extraProtected) && extraProtected.length
            ? PROTECTED_GOOGLE_DOMAINS.concat(extraProtected)
            : PROTECTED_GOOGLE_DOMAINS;
        for (const domain of list) {
            const d = normalizeHost(domain);
            if (d && (clean === d || clean.endsWith('.' + d))) return true;
        }
        return GOOGLE_CCTLD_RE.test(clean);
    }

    function matchesAllowlist(host, patterns) {
        const clean = normalizeHost(host);
        if (!clean || !Array.isArray(patterns)) return false;
        for (const raw of patterns) {
            const p = normalizeHost(raw);
            if (!p) continue;
            if (p.startsWith('*.')) {
                const base = p.slice(2);
                if (base && (clean === base || clean.endsWith('.' + base))) return true;
            } else if (clean === p) {
                return true;
            }
        }
        return false;
    }

    function hasRemoteLocalhostCallback(parsedUrl, isLocalAccess) {
        if (isLocalAccess || !parsedUrl || !parsedUrl.searchParams) return false;
        for (const key of CALLBACK_PARAMS) {
            const val = parsedUrl.searchParams.get(key);
            if (!val) continue;
            try {
                const cb = new URL(val);
                if ((cb.protocol === 'http:' || cb.protocol === 'https:') && LOOPBACK_HOSTS.has(normalizeHost(cb.hostname))) {
                    return true;
                }
            } catch {}
        }
        return false;
    }

    function classifyExternalUrl(rawUrl, policyState, currentLocation) {
        const baseHref = currentLocation?.href || 'http://127.0.0.1/';
        const baseOrigin = currentLocation?.origin || new URL(baseHref).origin;
        const baseHost = normalizeHost(currentLocation?.hostname || new URL(baseHref).hostname);
        let parsed;
        try {
            parsed = new URL(String(rawUrl ?? ''), baseHref);
        } catch {
            return { tier: 'unsafe_scheme', action: 'block_silent', host: '', href: String(rawUrl ?? ''), remoteLocalhostCallback: false };
        }
        if (parsed.origin === baseOrigin || parsed.protocol === 'blob:' || parsed.protocol === 'data:') {
            return { tier: 'own', action: 'pass', host: normalizeHost(parsed.hostname), href: parsed.href, remoteLocalhostCallback: false };
        }
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
            return { tier: 'unsafe_scheme', action: 'block_silent', host: normalizeHost(parsed.hostname), href: parsed.href, remoteLocalhostCallback: false };
        }

        const host = normalizeHost(parsed.hostname);
        const cfg = policyState && typeof policyState === 'object' ? policyState : {};
        const policy = ['smart', 'confirm_all', 'strict'].includes(cfg.policy) ? cfg.policy : 'smart';
        const isLocalAccess = Boolean(cfg.local_mode) || LOOPBACK_HOSTS.has(baseHost);
        const remoteCb = hasRemoteLocalhostCallback(parsed, isLocalAccess);

        // Tier 1: Hardcoded Google protected domains ALWAYS take priority over any allowlist.
        if (isProtectedGoogleHost(host, cfg.protected_domains)) {
            return {
                tier: 'google',
                action: 'warn_google',
                host,
                href: parsed.href,
                remoteLocalhostCallback: remoteCb,
                allowDirectOverride: policy !== 'strict',
            };
        }

        // Tier 2: Built-in trusted non-Google developer domains + user custom allowlist.
        const defaults = Array.isArray(cfg.default_allowlist) ? cfg.default_allowlist : DEFAULT_TRUSTED_DOMAINS;
        const custom = Array.isArray(cfg.allowlist) ? cfg.allowlist : [];
        const trusted = matchesAllowlist(host, defaults) || matchesAllowlist(host, custom);

        if (trusted) {
            if (policy === 'strict') {
                return { tier: 'trusted', action: 'strict_block', host, href: parsed.href, remoteLocalhostCallback: remoteCb };
            }
            if (policy === 'confirm_all') {
                return { tier: 'trusted', action: 'confirm_trusted', host, href: parsed.href, remoteLocalhostCallback: remoteCb };
            }
            if (remoteCb) {
                return { tier: 'trusted', action: 'warn_remote_callback', host, href: parsed.href, remoteLocalhostCallback: true };
            }
            return { tier: 'trusted', action: 'open', host, href: parsed.href, remoteLocalhostCallback: false };
        }

        // Tier 3: Unknown external domains.
        if (policy === 'strict') {
            return { tier: 'unknown', action: 'strict_block', host, href: parsed.href, remoteLocalhostCallback: remoteCb };
        }
        return { tier: 'unknown', action: 'confirm_unknown', host, href: parsed.href, remoteLocalhostCallback: remoteCb };
    }

    // Export pure helpers when loaded under Node.js for unit testing.
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {
            PROTECTED_GOOGLE_DOMAINS,
            DEFAULT_TRUSTED_DOMAINS,
            isProtectedGoogleHost,
            matchesAllowlist,
            hasRemoteLocalhostCallback,
            classifyExternalUrl,
        };
        if (typeof window === 'undefined') return;
    }

    const profile = window.__SUITE_PROFILE_ID__ || 'none';
    const prefix = '__suite_profile_' + profile + ':';
    const cookiePrefix = 'agp_' + profile + '_';

    const rawPolicy = window.__SUITE_LINK_POLICY__ && typeof window.__SUITE_LINK_POLICY__ === 'object'
        ? window.__SUITE_LINK_POLICY__
        : {};
    const linkState = {
        policy: ['smart', 'confirm_all', 'strict'].includes(rawPolicy.policy) ? rawPolicy.policy : 'smart',
        default_allowlist: Array.isArray(rawPolicy.default_allowlist) ? rawPolicy.default_allowlist.slice() : DEFAULT_TRUSTED_DOMAINS.slice(),
        allowlist: Array.isArray(rawPolicy.allowlist)
            ? rawPolicy.allowlist.filter(d => !isProtectedGoogleHost(d))
            : [],
        protected_domains: Array.isArray(rawPolicy.protected_domains) ? rawPolicy.protected_domains.slice() : PROTECTED_GOOGLE_DOMAINS.slice(),
        local_mode: Boolean(rawPolicy.local_mode),
    };

    const originalOpen = window.open.bind(window);
    const originalFetchRef = window.fetch ? window.fetch.bind(window) : null;
    let strictToastTimer = null;

    function openSafe(href) {
        return originalOpen(href, '_blank', 'noopener,noreferrer');
    }

    function copyTextToClipboard(text, button) {
        const done = ok => {
            if (!button) return;
            const prev = button.dataset.origLabel || button.textContent;
            button.dataset.origLabel = prev;
            button.textContent = ok ? '✅ 已复制链接' : '⚠️ 请手动选中复制';
            setTimeout(() => { button.textContent = prev; }, 2200);
        };
        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            navigator.clipboard.writeText(text).then(() => done(true), () => fallbackCopy(text, done));
        } else {
            fallbackCopy(text, done);
        }
    }

    function fallbackCopy(text, done) {
        try {
            const ta = document.createElement('textarea');
            ta.value = text;
            ta.setAttribute('readonly', '');
            ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
            document.body.appendChild(ta);
            ta.select();
            const ok = document.execCommand('copy');
            ta.remove();
            done(Boolean(ok));
        } catch {
            done(false);
        }
    }

    function persistTrustedDomain(domain) {
        const clean = normalizeHost(domain);
        if (!clean || isProtectedGoogleHost(clean, linkState.protected_domains)) return;
        if (!linkState.allowlist.includes(clean)) {
            linkState.allowlist.push(clean);
        }
        if (!originalFetchRef) return;
        try {
            originalFetchRef('/__suite/api/system/external-links/allow', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ domain: clean }),
                keepalive: true,
            }).catch(() => {});
        } catch {}
    }

    function showStrictNotice(decision) {
        if (!document.body) return;
        let box = document.getElementById('ag-privacy-blocked');
        if (box) box.remove();
        if (strictToastTimer) { clearTimeout(strictToastTimer); strictToastTimer = null; }

        box = document.createElement('div');
        box.id = 'ag-privacy-blocked';
        box.setAttribute('role', 'alert');
        box.style.cssText = (
            'position:fixed;bottom:74px;right:18px;max-width:420px;padding:12px 14px;' +
            'background:#131d31;color:#fde68a;border:1px solid #f59e0b;border-radius:10px;' +
            'box-shadow:0 12px 32px rgba(0,0,0,.5);z-index:2147483646;' +
            'font:13px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;'
        );

        const header = document.createElement('div');
        header.style.cssText = 'display:flex;align-items:center;justify-content:space-between;gap:8px;font-weight:600;margin-bottom:6px;';
        const title = document.createElement('span');
        title.textContent = '🛡️ 隐私保护（严格模式）已拦截外部链接';
        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.textContent = '×';
        closeBtn.setAttribute('aria-label', '关闭提示');
        closeBtn.style.cssText = 'background:transparent;border:none;color:#cbd5e1;font-size:18px;line-height:1;cursor:pointer;padding:0 4px;';
        closeBtn.onclick = () => box.remove();
        header.append(title, closeBtn);

        const urlBox = document.createElement('div');
        urlBox.style.cssText = (
            'background:#0a1120;color:#cbd5e1;border:1px solid rgba(148,163,184,.25);' +
            'border-radius:6px;padding:6px 8px;margin-bottom:8px;font:11.5px/1.4 monospace;' +
            'word-break:break-all;max-height:76px;overflow:auto;user-select:all;'
        );
        urlBox.textContent = decision.href;

        const actions = document.createElement('div');
        actions.style.cssText = 'display:flex;align-items:center;justify-content:space-between;gap:8px;';
        const hint = document.createElement('span');
        hint.style.cssText = 'font-size:11.5px;color:#94a3b8;';
        hint.textContent = '目标域名：' + (decision.host || '未知');
        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.textContent = '📋 复制链接';
        copyBtn.style.cssText = (
            'padding:5px 10px;border-radius:6px;border:1px solid rgba(56,189,248,.45);' +
            'background:rgba(14,165,233,.2);color:#bae6fd;font-size:12px;font-weight:600;cursor:pointer;'
        );
        copyBtn.onclick = () => copyTextToClipboard(decision.href, copyBtn);
        actions.append(hint, copyBtn);

        box.append(header, urlBox, actions);
        document.body.appendChild(box);
        strictToastTimer = setTimeout(() => { box.remove(); strictToastTimer = null; }, 12000);
    }

    function showLinkModal(decision) {
        if (!document.body) return;
        const existing = document.getElementById('ag-privacy-link-modal');
        if (existing) existing.remove();

        const isGoogle = decision.action === 'warn_google';
        const isRemoteCb = decision.action === 'warn_remote_callback';
        const isUnknown = decision.action === 'confirm_unknown';

        const overlay = document.createElement('div');
        overlay.id = 'ag-privacy-link-modal';
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.style.cssText = (
            'position:fixed;inset:0;z-index:2147483647;display:flex;align-items:center;justify-content:center;' +
            'padding:16px;background:rgba(2,6,18,.78);backdrop-filter:blur(4px);' +
            'font:13.5px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;color:#f1f5f9;'
        );

        const panel = document.createElement('div');
        const borderColor = isGoogle ? '#ef4444' : isRemoteCb ? '#f59e0b' : '#38bdf8';
        panel.style.cssText = (
            'width:min(100%,500px);background:#131d31;border:1px solid ' + borderColor + ';' +
            'border-radius:12px;padding:18px 20px;box-shadow:0 24px 64px rgba(0,0,0,.6);'
        );

        const heading = document.createElement('div');
        heading.style.cssText = 'font-size:15.5px;font-weight:700;margin-bottom:10px;color:' +
            (isGoogle ? '#fca5a5' : isRemoteCb ? '#fde68a' : '#7dd3fc') + ';';
        heading.textContent = isGoogle
            ? '⚠️ Google 受保护域名风险提示'
            : isRemoteCb
                ? '⚠️ 检测到本机回调地址（远程访问提示）'
                : '🔗 即将打开外部链接';

        const hostBadge = document.createElement('div');
        hostBadge.style.cssText = 'margin-bottom:8px;font-size:12.5px;color:#cbd5e1;';
        const hostLabel = document.createElement('span');
        hostLabel.textContent = '真实目标域名：';
        const hostVal = document.createElement('strong');
        hostVal.style.cssText = 'color:' + (isGoogle ? '#f87171' : '#38bdf8') + ';font-family:monospace;';
        hostVal.textContent = decision.host || '未知域名';
        hostBadge.append(hostLabel, hostVal);

        const desc = document.createElement('p');
        desc.style.cssText = 'margin:0 0 10px;font-size:12.5px;color:#cbd5e1;';
        if (isGoogle) {
            desc.textContent = '此链接指向 Google 受保护域名。若在当前浏览器直接打开，会向 Google 暴露本机真实 IP 与浏览器指纹，可能触发养号风控。建议复制链接到住宅代理浏览器打开，或返回配置大厅授权。';
        } else if (isRemoteCb) {
            desc.textContent = '此授权链接的回调地址指向本机回环（localhost / 127.0.0.1）。当前为远程 Web 访问，在当前设备打开完成授权后回调可能无法直达远端服务。建议复制链接到服务器/容器本地浏览器打开，或在跳转后手动复制回调地址。';
        } else if (isUnknown) {
            desc.textContent = '该域名不在默认可信开发域白名单内。请核对上方真实目标域名，确认安全后再打开（新标签页将强制 noopener,noreferrer，且不发送 Referer）。';
        } else {
            desc.textContent = '当前为「全部弹窗确认」模式。确认无误后将在新标签页安全打开（强制 noopener,noreferrer，不发送 Referer）。';
        }

        const urlBox = document.createElement('div');
        urlBox.style.cssText = (
            'background:#0a1120;color:#e2e8f0;border:1px solid rgba(148,163,184,.28);' +
            'border-radius:8px;padding:8px 10px;margin-bottom:12px;font:12px/1.45 monospace;' +
            'word-break:break-all;max-height:110px;overflow:auto;user-select:all;'
        );
        urlBox.textContent = decision.href;

        panel.append(heading, hostBadge, desc, urlBox);

        if (!isGoogle && !isRemoteCb && decision.remoteLocalhostCallback) {
            const cbNote = document.createElement('div');
            cbNote.style.cssText = (
                'margin-bottom:12px;padding:8px 10px;border-radius:8px;font-size:12px;' +
                'background:rgba(245,158,11,.12);border:1px solid rgba(251,191,36,.38);color:#fde68a;'
            );
            cbNote.textContent = '提示：该链接包含 localhost / 127.0.0.1 回调参数，远程访问时可能无法直接回调到服务器。';
            panel.appendChild(cbNote);
        }

        const btnRow = document.createElement('div');
        btnRow.style.cssText = 'display:flex;flex-wrap:wrap;justify-content:flex-end;gap:8px;margin-top:4px;';

        function makeBtn(label, styleKind, onClick) {
            const b = document.createElement('button');
            b.type = 'button';
            b.textContent = label;
            const styles = {
                primary: 'background:#0ea5e9;color:#041322;border:1px solid rgba(125,211,252,.5);',
                success: 'background:rgba(16,185,129,.2);color:#6ee7b7;border:1px solid rgba(52,211,153,.45);',
                danger: 'background:rgba(239,68,68,.18);color:#fecaca;border:1px solid rgba(248,113,113,.45);',
                secondary: 'background:#1e293b;color:#e2e8f0;border:1px solid rgba(148,163,184,.3);',
            };
            b.style.cssText = 'padding:7px 12px;border-radius:8px;font-size:12.5px;font-weight:600;cursor:pointer;' + (styles[styleKind] || styles.secondary);
            b.onclick = onClick;
            return b;
        }

        const cleanup = () => {
            document.removeEventListener('keydown', onKey, true);
            overlay.remove();
        };
        const onKey = e => {
            if (e.key === 'Escape') { e.preventDefault(); cleanup(); }
        };

        if (isGoogle) {
            const copyBtn = makeBtn('📋 复制链接', 'primary', () => copyTextToClipboard(decision.href, copyBtn));
            btnRow.appendChild(copyBtn);
            if (decision.allowDirectOverride) {
                btnRow.appendChild(makeBtn('仍在新标签页打开', 'danger', () => { openSafe(decision.href); cleanup(); }));
            }
            btnRow.appendChild(makeBtn('取消', 'secondary', cleanup));
        } else if (isRemoteCb) {
            const copyBtn = makeBtn('📋 复制链接', 'primary', () => copyTextToClipboard(decision.href, copyBtn));
            btnRow.appendChild(copyBtn);
            btnRow.appendChild(makeBtn('↗️ 仍在新标签页打开', 'secondary', () => { openSafe(decision.href); cleanup(); }));
            btnRow.appendChild(makeBtn('取消', 'secondary', cleanup));
        } else {
            btnRow.appendChild(makeBtn('↗️ 在新标签页打开', 'primary', () => { openSafe(decision.href); cleanup(); }));
            if (isUnknown && decision.host) {
                btnRow.appendChild(makeBtn('✅ 始终信任该域名并打开', 'success', () => {
                    persistTrustedDomain(decision.host);
                    openSafe(decision.href);
                    cleanup();
                }));
            }
            const copyBtn = makeBtn('📋 复制链接', 'secondary', () => copyTextToClipboard(decision.href, copyBtn));
            btnRow.appendChild(copyBtn);
            btnRow.appendChild(makeBtn('取消', 'secondary', cleanup));
        }

        panel.appendChild(btnRow);
        overlay.appendChild(panel);
        overlay.addEventListener('click', e => { if (e.target === overlay) cleanup(); });
        document.addEventListener('keydown', onKey, true);
        document.body.appendChild(overlay);
    }

    function handleExternalNavigation(rawUrl, isUserGesture) {
        const decision = classifyExternalUrl(rawUrl, linkState, location);
        if (decision.action === 'pass') return { passThrough: true, decision };
        if (decision.action === 'block_silent') return { passThrough: false, decision };
        // Non-user-triggered script popups / synthetic clicks are silently blocked.
        if (!isUserGesture) return { passThrough: false, decision };

        if (decision.action === 'open') {
            const win = openSafe(decision.href);
            return { passThrough: false, openedWindow: win, decision };
        }
        if (decision.action === 'strict_block') {
            showStrictNotice(decision);
            return { passThrough: false, decision };
        }
        showLinkModal(decision);
        return { passThrough: false, decision };
    }

    window.open = function(url, ...args) {
        const hasGesture = (typeof navigator !== 'undefined' && navigator.userActivation)
            ? Boolean(navigator.userActivation.isActive)
            : true;
        const result = handleExternalNavigation(url, hasGesture);
        if (result.passThrough) return originalOpen(url, ...args);
        return result.openedWindow || null;
    };

    function findAnchor(event) {
        const path = typeof event.composedPath === 'function' ? event.composedPath() : null;
        if (path) {
            const match = path.find(node => node && typeof node.matches === 'function' && node.matches('a[href]'));
            if (match) return match;
        }
        return event.target?.closest?.('a[href]') || null;
    }

    function onAnchorActivation(event) {
        if (event.type === 'auxclick' && event.button !== 1) return;
        const anchor = findAnchor(event);
        if (!anchor) return;
        const decision = classifyExternalUrl(anchor.href, linkState, location);
        if (decision.action === 'pass') return;
        event.preventDefault();
        event.stopImmediatePropagation();
        handleExternalNavigation(anchor.href, Boolean(event.isTrusted));
    }

    document.addEventListener('click', onAnchorActivation, true);
    document.addEventListener('auxclick', onAnchorActivation, true);

    // WebRTC can bypass HTTP proxy settings and reveal network addresses.
    for (const key of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'mozRTCPeerConnection']) {
        try { Object.defineProperty(window, key, { value: undefined, configurable: false }); } catch {}
    }
    try {
        const descriptor = Object.getOwnPropertyDescriptor(Document.prototype, 'cookie');
        if (descriptor?.get && descriptor?.set) Object.defineProperty(document, 'cookie', {
            get: () => descriptor.get.call(document).split(';').map(v => v.trim()).filter(v => v.startsWith(cookiePrefix)).map(v => v.slice(cookiePrefix.length)).join('; '),
            set: value => descriptor.set.call(document, cookiePrefix + value)
        });
    } catch {}
    // Keep browser-side account data separate on an arbitrary reverse-proxy origin.
    for (const type of ['localStorage', 'sessionStorage']) {
        try {
            const backing = window[type];
            const keys = () => Array.from({ length: backing.length }, (_, i) => backing.key(i)).filter(k => k?.startsWith(prefix));
            const api = {
                getItem: key => backing.getItem(prefix + key),
                setItem: (key, value) => backing.setItem(prefix + key, String(value)),
                removeItem: key => backing.removeItem(prefix + key),
                clear: () => keys().forEach(k => backing.removeItem(k)),
                key: index => keys()[index]?.slice(prefix.length) ?? null
            };
            Object.defineProperty(api, 'length', { get: () => keys().length });
            const facade = new Proxy(api, {
                get: (obj, key) => key in obj || typeof key === 'symbol' ? obj[key] : api.getItem(key),
                set: (_, key, value) => { api.setItem(key, value); return true; },
                deleteProperty: (_, key) => { api.removeItem(key); return true; }
            });
            Object.defineProperty(window, type, { get: () => facade });
        } catch { /* Storage unavailable in restrictive browser modes. */ }
    }
    if (window.indexedDB) {
        for (const method of ['open', 'deleteDatabase']) {
            const original = indexedDB[method].bind(indexedDB);
            indexedDB[method] = (name, ...args) => original(prefix + name, ...args);
        }
        if (indexedDB.databases) {
            const original = indexedDB.databases.bind(indexedDB);
            indexedDB.databases = async () => (await original()).filter(d => d.name?.startsWith(prefix)).map(d => ({ ...d, name: d.name.slice(prefix.length) }));
        }
    }
    if (window.caches) {
        for (const method of ['open', 'has', 'delete']) {
            const original = caches[method].bind(caches);
            caches[method] = (name, ...args) => original(prefix + name, ...args);
        }
        const originalKeys = caches.keys.bind(caches);
        caches.keys = async () => (await originalKeys()).filter(k => k.startsWith(prefix)).map(k => k.slice(prefix.length));
        const originalMatch = caches.match.bind(caches);
        caches.match = (request, options = {}) => originalMatch(request, { ...options, cacheName: prefix + (options.cacheName || 'default') });
    }
    if (typeof window.BroadcastChannel === 'function') {
        try {
            const NativeBC = window.BroadcastChannel;
            const ScopedBC = function(name) {
                return new NativeBC(prefix + String(name));
            };
            ScopedBC.prototype = NativeBC.prototype;
            Object.setPrototypeOf(ScopedBC, NativeBC);
            Object.defineProperty(window, 'BroadcastChannel', { value: ScopedBC, configurable: true, writable: true });
        } catch {}
    }
    window.__SUITE_PRIVACY__ = {
        enabled: true,
        profile,
        linkPolicy: linkState,
        classifyExternalUrl: url => classifyExternalUrl(url, linkState, location),
        isProtectedGoogleHost: host => isProtectedGoogleHost(host, linkState.protected_domains),
    };
})(typeof window !== 'undefined' ? window : globalThis);
