# Changelog

## 0.14.6 — 2026-12-31

- **完整适配 Antigravity v2.43+ 新版 Unified Session 凭据机制（Windows 与 Linux 通用），彻底修复切号后被残留统一凭据“顶号/锁死”的问题**：
  - [platform_support/win_cred.py](platform_support/win_cred.py)、[account_storage.py](account_storage.py)、[native_runtime.py](native_runtime.py)、[profile_manager.py](profile_manager.py)、[session_operations.py](session_operations.py)：同步纳管旧槽位（Windows `gemini:antigravity` / `~/.gemini/jetski-standalone-oauth-token`）与新版统一槽位（Windows `gemini:antigravity-unified` / `~/.gemini/jetski-standalone-oauth-token-unified` + `~/.gemini/antigravity-unified-session`）；读取严格对齐官方 `slottedTokenStorage` 优先级，切换旧版存档时自动清理残留的 `gemini:antigravity-unified` 与 `antigravity-unified-session` 标记，切换新版统一存档时反向清理旧槽位，退出登录时两套槽位一并清空；同账号重新切换时若检测到另一槽位存在冲突残留即触发自动自愈；同时跨平台清理 Windows 与 Linux（`~/.config/antigravity/credential-user-scope`）的 `credential-user-scope` 并同步 `app_storage.json`。
  - [cli_credentials.py](cli_credentials.py)、[discovery.py](discovery.py)、[platform_support/win32.py](platform_support/win32.py)、[oauth_registration.py](oauth_registration.py)：Linux `agy` CLI 共用登录同步维护 `antigravity-oauth-token-unified -> jetski-standalone-oauth-token-unified` 符号链接；本机安装发现识别新版统一凭据；`oauth_registration.py` 支持无密钥动态提取 `UnifiedOAuthConfig` 对应的官方客户端配置以刷新统一会话令牌。
- **修复 TOS 封禁账号「账号检测正常、额度测试正常、仅预热报 403」的误判问题（Windows 与 Linux 通用）**：
  - [quota_service.py](quota_service.py)：新增零消耗推理资格探针 `probe_account_entitlement`（发送空 `contents: []` 至 `v1internal:generateContent`——Google 网关先校验账号级 `TOS_VIOLATION` / `VALIDATION_REQUIRED` 返回 403，正常账号在参数校验阶段即返回 400，0 Token 消耗且绝不提前锁定 5h/周配额周期）与结构化 403 分类器 `classify_cloudcode_forbidden`（提取 `google.rpc.ErrorInfo` 的 `reason`/`appeal_url` 并排除 ÜberProxy HTML 误报）；额度查询接入零消耗资格校验，预热命中 `TOS_VIOLATION`/`VALIDATION_REQUIRED` 403 后立即中止后续分组并将配额状态落盘为 `forbidden` 而不再被 200 配额回刷洗白为 `ready`。
  - [diagnostics.py](diagnostics.py)、[auth_probe.py](auth_probe.py)、[server.py](server.py)：Windows 无窗检测、Windows/Linux 活跃检测与 Linux 隔离检测全部补齐零消耗推理资格校验与 `GetAuthStatus` 的 `tosViolation`/`verificationRequired` 识别；Linux 隔离检测兼容统一会话凭据；检测、额度与预热三处状态双向联动，任一环节确认账号封禁/安全验证后立即同步卡片异常状态与配额状态。
  - [tests/test_unified_cred_and_tos_detection.py](tests/test_unified_cred_and_tos_detection.py)：新增 Windows/Linux 双槽位切号自愈、CLI 统一符号链接、统一 OAuth 客户端提取、零消耗 TOS 403 / 正常 400 探针及三端联动回归测试。

## 0.14.5 — 2026-12-29

- **修复持久化共享代理端口（`shared_proxy_port`）被其他程序或系统保留段占用时导致 `sing-box` 启动失败、整个控制中心无法打开的问题**：
  - [outbound_proxy.py](outbound_proxy.py)、[singbox_runtime.py](singbox_runtime.py)：新增稳定回环端口分配器 `allocate_loopback_port(prefer_stable=True)`，优先在 `22000–31999` 非临时端口区间内分配（彻底避开 Windows/macOS `49152–65535` 与 Linux `32768–60999` 动态临时端口池及常见 Hyper-V/WSL2 排除段）；精准识别 Windows `WSAEACCES`/`WSAEADDRINUSE`（含中英文错误文案）及 POSIX `EADDRINUSE`/`EACCES` 端口绑定失败并触发自动换端口重试，非端口错误继续即时失败不掩盖真实原因；同时清理 `sing-box` 错误输出中的 ANSI 转义色码，修复临时运行目录重试清理竞态。
  - [server.py](server.py)：`prepare_engine_proxy` 优先尝试沿用已有 `shared_proxy_port`（保持自动更新热接管体验），遇到端口被占或权限拒绝时自动切换至新分配的稳定端口并立即持久化覆盖 `config.json`；`resources()` 启动阶段若出站代理桥因非端口原因不可恢复失败，记录错误状态与 CLI 不可用隔离标记而不令控制中心整体崩溃，方便用户直接在大厅排查修复（同时继续严格阻止绑定节点账号走直连）。
  - [tests/test_proxy_protocols.py](tests/test_proxy_protocols.py)：补充端口绑定报错识别、非临时端口分配、`sing-box` / 纯 Python 代理桥冲突自动回退与持久化、非端口错误快速失败及控制中心启动韧性回归测试。

## 0.14.4 — 2026-12-29

- **修复 Linux / Supervisor 网页版在线更新崩溃导致永久卡在「更新中」且无法切换账号的问题**：
  - [update_worker.py](update_worker.py)：移除顶层 `from platform_support.fs import ensure_private_dir` 外部依赖，改为纯标准库自包含实现，并在顶层异常退出时将回溯输出至私有 `worker.log`，彻底杜绝独立更新目录启动报 `ModuleNotFoundError: No module named 'platform_support'`。
  - [suite_updater.py](suite_updater.py)、[service_control.py](service_control.py)：准备更新任务目录时一并复制 `platform_support/`；Supervisor 方式启动更新子进程时检测即时退出并记录真实 `worker_pid`；新增运行期僵尸更新任务自愈逻辑（worker 意外退出后自动落盘错误状态并释放 `update.lock`，不再永久阻塞切号与配置修改）。
- **修复 Windows 本地模式点击查额度、预热与无窗检测频繁报错的问题**：
  - [outbound_proxy.py](outbound_proxy.py)、[quota_service.py](quota_service.py)、[diagnostics.py](diagnostics.py)、[suite_updater.py](suite_updater.py)：新增 `resolve_local_system_proxy` 与统一 `open_request_proxy` 代理上下文，Windows 本地模式下未绑定独立节点的档案自动读取可达的 WinINET 系统代理（排除 Suite 自身 `shared_proxy_port`，严格保持已绑定节点账号零直连/零串流隔离）。
  - [quota_service.py](quota_service.py)、[proxy_manager.py](proxy_manager.py)、[diagnostics.py](diagnostics.py)、[server.py](server.py)：查额度与预热优先复用当前活跃账号已存活的 `OutboundProxy`/`sing-box` 桥接，并将整次预热、校验与回刷合并在同一连接/代理桥内完成（消除重复冷启多个 `sing-box` 与反复请求 `api.ipify.org` 导致的超时误报）；代理测速新增多端点回退并放宽链式代理超时；无窗 OAuth 检测与额度/预热异常透出脱敏后的真实原因并记录服务日志。
  - [tests/test_updater.py](tests/test_updater.py)、[tests/test_quota_warmup.py](tests/test_quota_warmup.py)：新增孤立目录 worker 启动、启动失败释放锁、运行期僵尸任务自愈、WinINET 系统代理识别与单桥复用回归测试。

## 0.14.3 — 2026-12-29

- **修复 `/__suite/*.js` 静态脚本响应头未显式声明 `charset=utf-8` 导致无 `<meta charset>` 页面中外链提示框中文乱码的问题**：
  - [server.py](server.py)、[privacy.py](privacy.py)：为全部 `/__suite/*.js`、`/portal.css`、`portal.html` 显式附加 `charset=utf-8`，并为注入脚本添加 `charset="utf-8"`，确保所有反代与浏览器环境下中文提示 100% 正常渲染。

## 0.14.2 — 2026-12-29

- **Web IDE 外链拦截升级为「三级分级放行策略」（100% 保持 Google 养号零泄露隔离，解决插件登录按钮与常用外链无法点击的痛点）**：
  - [privacy.py](privacy.py)、[config.py](config.py)、[gateway.py](gateway.py)、[server.py](server.py)：保持严格 CSP 响应头、`Referrer-Policy: no-referrer`、WebRTC/遥测屏蔽及 3xx 外部跳转 403 拦截 100% 原样不变；新增持久化配置 `external_link_policy`（`smart` 默认 / `confirm_all` / `strict`）与 `external_link_allowlist`，硬编码不可绕过的 Google 保护域列表（`*.google.com`、`*.googleapis.com`、`*.gstatic.com`、`antigravity.google`、`*.youtube.com`、`gmail.com` 等）并在后端 API 严格拒收加入白名单；新增 `/__suite/api/system/external-links` 及一键信任接口 `/__suite/api/system/external-links/allow`。
  - [static/privacy.js](static/privacy.js)：仅放行 `http:`/`https:` 且严格校验真实用户点击手势（`event.isTrusted` / `userActivation`），所有外链均强制 `noopener,noreferrer` 打开；Google 保护域永不自动直开并弹出红色风险提示（主操作「📋 复制链接」供粘贴至住宅代理浏览器）；`github.com` 等内置非 Google 开发域在智能模式下直接放行（修复 GitHub 插件登录按钮无法点击，远端检测到 `localhost` 回调时主动提醒）；未知域名弹出真实域名核对框并支持「始终信任该域名并打开」持久化；严格模式提示条亦升级附带完整 URL 与「📋 复制链接」按钮。
  - [static/portal.html](static/portal.html)、[static/portal.js](static/portal.js)、[static/portal.css](static/portal.css)：服务设置面板新增「外链放行策略」管理卡片，支持切换放行模式与增删自定义信任域名。
  - [tests/test_privacy_hardening.py](tests/test_privacy_hardening.py)、[tests/test_portal_browser.py](tests/test_portal_browser.py)：新增 Google 保护域拒入白名单、API 持久化与配置注入、Node.js 分级放行矩阵与 Chromium 端到端回归测试。

## 0.14.1 — 2026-12-29

- **修复 Windows 在线下载/更新 `sing-box.exe` 时临时文件缺少 `.exe` 后缀导致自检失败的问题**：
  - [singbox_runtime.py](singbox_runtime.py)：`_install_binary_atomically` 创建临时落盘文件时保留目标文件扩展名（`suffix=target_path.suffix`），确保 Windows 下执行 `sing-box.exe version` 自检正常通过。
  - [tests/test_proxy_protocols.py](tests/test_proxy_protocols.py)、[tests/test_node_identity.py](tests/test_node_identity.py)：补齐 Windows `.exe` 后缀原子安装回归校验，并消除 `updated_at` 跨秒边界导致的测试偶发抖动。

## 0.14.0 — 2026-12-29

- **原生内置正式翻墙协议与链式代理支持（Linux 与 Windows 本地版通用，告别手动本地转发与 SS 被墙痛点）**：
  - [proxy_protocols.py](proxy_protocols.py)、[singbox_runtime.py](singbox_runtime.py)、[outbound_proxy.py](outbound_proxy.py)：新增原生 `sing-box` 引擎托管与统一回环桥接，直连 HTTP/HTTPS/SOCKS5 保持纯 Python 零开销通道，遇到翻墙协议或链式代理自动按需拉起托管 `sing-box` 并监听 `127.0.0.1` 回环端口，统一覆盖 Antigravity 桌面端、`agy` CLI、OAuth 授权、后台额度探活、节点测速与更新器；前置探活失败绝不回退直连，配置文件以 `0600` 权限管理、不通过命令行暴露密钥，Windows 自动隐藏控制台窗口。
  - **支持协议清单**：原生解析、生成与校验 `vless://`（Reality + XTLS-Vision / TLS / WS / gRPC / HTTPUpgrade / XHTTP）、`hysteria2://` / `hy2://`（含 Salamander 混淆）、`tuic://`（TUIC v5）、`trojan://`、`vmess://`（标准 V2RayN Base64 JSON 及 URI）、`anytls://`、`ss://`（SIP002 与 SS-2022），并支持批量导入混合链接与 Base64 订阅文本。
  - **链式代理（前置跳板 → 落地节点）**：[proxy_manager.py](proxy_manager.py)、[server.py](server.py) 支持为任意节点指定前置抗封跳板（如 `VLESS-Reality` / `Hysteria2` → 家宽 `SOCKS5` 落地），自动防环路、拦截被依赖跳板误删，并对运行中账号上游跳板变更触发 `409` 防断联保护与全链路指纹刷新。
  - **跨平台档案无痛迁移**：[profile_manager.py](profile_manager.py) 导出 `.tar.gz` 档案包时自动将绑定节点与完整 `upstream_chain` 打包进 `profile/proxy.json`，Linux VPS 与 Windows 本机之间一键导入即用，彻底摆脱本机 Clash/v2rayN 端口依赖。
  - **大厅 UI 与 Windows 打包升级**：[static/proxy-editor.js](static/proxy-editor.js)、[static/portal.html](static/portal.html)、[static/portal.js](static/portal.js)、[static/portal.css](static/portal.css) 支持全协议双向转换、协议自适应字段、前置跳板选择器及 `sing-box` 内核状态/一键安装条；[tools/build_windows_package.py](tools/build_windows_package.py)、[.github/workflows/windows-build.yml](.github/workflows/windows-build.yml)、[.github/workflows/release.yml](.github/workflows/release.yml) 自动校验并内嵌官方 `sing-box.exe` 进 Windows 便携包与安装包。

## 0.13.8 — 2026-12-25

- **从悬浮窗进入配置大厅支持全屏浮层模式，未变动配置/代理时点击 `×` 零重载瞬回反重力**：
  - [server.py](server.py)、[session_operations.py](session_operations.py)：在 `/__suite/api/status` 中新增运行态指纹 `runtime_fingerprint`（综合当前活跃档案 ID、当前代理实际连接参数、引擎进程身份与端口、代际计数及登录态），档案改名、代理改名、查额度、预热、检测或增删改非当前配置均不改变指纹，切号、停启/重启引擎或更改当前代理连接信息则会刷新指纹。
  - [privacy.py](privacy.py)：仅对已鉴权且返回 200 的嵌入态 `/__suite/portal?embed=1` 放行同源嵌套（`frame-ancestors 'self'` 与 `X-Frame-Options: SAMEORIGIN`），其余页面、API 与跨站嵌套继续严格禁止。
  - [static/floating.js](static/floating.js)、[static/portal.html](static/portal.html)、[static/portal.css](static/portal.css)、[static/portal.js](static/portal.js)、[static/runtime-watch.js](static/runtime-watch.js)：Web 模式下从悬浮窗打开配置大厅改为全屏同源浮层，保持底层反重力与 WebSocket 存活；顶栏新增 `×` 返回按钮：未变更运行态时点击 `×`（或无二级弹窗时按 `Esc`、或点当前卡片「进入」）直接关闭浮层无感返回原页面；切号/重连代理并启动就绪后 `×` 切为琥珀提示态，点击自动顶层重载进入新环境；引擎停止或切换中时禁用 `×` 并暂停底层误跳页。
  - [static/transfer-feedback.js](static/transfer-feedback.js)、[static/service-restart.js](static/service-restart.js)、[static/update.js](static/update.js)：嵌入模式下退出登录、401 失效、后台重启与自动更新统一跳转顶层窗口，避免 `iframe` 套娃。

## 0.13.7 — 2026-12-25

- **移除「开机默认」配置功能，永远保持并自启当前所选账号**：
  - [config.py](config.py)、[server.py](server.py)、[native_control.py](native_control.py)、[update_worker.py](update_worker.py)、[windows_app.py](windows_app.py)、[windows_overlay.py](windows_overlay.py)：删除 `default_profile_id` 与 `/__suite/api/profiles/set-default` 接口，加载旧配置时自动清理遗留字段；自启与启动按钮统一跟随当前选中的 `active_profile_id`。
  - [static/portal.js](static/portal.js)、[static/portal.css](static/portal.css)、[static/core-toggle.js](static/core-toggle.js)：移除卡片「开机默认」标签与「设为开机默认 / 取消默认」按钮。
- **代理编辑弹窗新增「链接 ↔ 表单」双向转换工具条**：
  - [static/portal.html](static/portal.html)、[static/portal.css](static/portal.css)、[static/portal.js](static/portal.js)、[static/proxy-editor.js](static/proxy-editor.js)：在链接输入框与下方表单之间增加 `↓ 链接转表单`、`↑ 表单转链接` 双向转换按钮及说明注释，编辑已有节点粘贴新链接或改字段后一键同步，彻底解决因上下不一致导致无法保存的问题。
- **适配 Antigravity v2.43.1 并修复 Linux root 模式下本体误报未安装**：
  - [platform_support/fs.py](platform_support/fs.py)、[discovery.py](discovery.py)、[core_installer.py](core_installer.py)、[server.py](server.py)：修复 `managed_dir` 透传缺失，新增精确的属主/权限不信任诊断信息，明确指出具体不合规路径而不误报「未安装」。
  - [desktop_guard.py](desktop_guard.py)、[logout_protection.py](logout_protection.py)、[static/native-main.js](static/native-main.js)、[static/client-transform.js](static/client-transform.js)：适配 Antigravity v2.40/v2.43.1 主进程本地守护通信与新版多行登录态拦截格式。

## 0.13.6 — 2026-12-23

- **修复配额预热未真实锁住重置周期、以及查额度将未计时占位时间误显为 `6d 23h` 的问题**：
  - [quota_service.py](quota_service.py)：将 `agentModelSorts` 正式计费模型与 `tieredModelIds` 内部轻量别名分离，不再误选 `gemini-3.5-flash-lite` / `gemini-3.8-flash-tiered` 等未计入 Gemini 配额桶的模型，改为严格优先正式轻量档位（如 `gemini-4-carbon-low`、`claude-sonnet-5-5-low`），并自动刷新残留旧选模缓存。
  - [quota_service.py](quota_service.py)：将预热请求输出预算从易被忽略的 `1` token 提升至轻量 `64` token（thinking 模型回退 `128`），预热后等待入账并重新查询校验 `remaining_fraction < 1.0` 与 `reset_time` 锁定；若上游返回 200 但周期未启动，自动尝试同组下一个候选模型，全部未锁定则诚实报「预热未生效」而不再假报成功。
  - [quota_service.py](quota_service.py)、[static/portal.js](static/portal.js)：过滤 `remainingFraction == 1.0` 且贴近满 5H/7D 窗口的未锁定滑动占位时间，周配额未计时直接标示「未计时 · 满7天」；已锁定倒计时改为按分钟向上取整并保留具体重置时间提示，避免刚启动周期就被向下截断显示成 `6d 23h`。

## 0.13.5 — 2026-12-22

- **优化项目自动更新体验：更新控制中心期间保持反重力运行不中断、实时进度条与安装包加速**：
  - [process_supervisor.py](process_supervisor.py)、[server.py](server.py)、[suite_updater.py](suite_updater.py)：Windows 桌面端自动更新退出旧版控制中心时仅执行 `detach()`，不再关闭正在运行的 `Antigravity.exe`；启动前落盘 `restart_resume_profile_id` 并在新版重启后先预备出站代理桥（复用 `shared_proxy_port`）再热接管运行中实例，避免误杀或重复拉起反重力。
  - [suite_updater.py](suite_updater.py)、[portal.html](static/portal.html)、[update.js](static/update.js)：点击「一键下载并更新」时复用 5 分钟内刚检查过的版本缓存（消除重复请求 GitHub 导致的按钮卡顿），前端点击瞬间立即切换状态与进度条，并以 600ms 轮询实时展示下载百分比、已下载/总大小（MB）与下载速率。
  - [packaging/windows/AntigravitySuite.iss](packaging/windows/AntigravitySuite.iss)、[suite_updater.py](suite_updater.py)：Windows 安装包改为 `lzma2/fast` + `SolidCompression=no` 显著提速解压覆盖，自动更新（`/RELAUNCH`）时跳过重复执行开机自启与快捷方式接管子进程，并将覆盖参数由 `/VERYSILENT` 调整为 `/SILENT` 以显示原生安装进度条窗口。

## 0.13.4 — 2026-12-22

- **切换并启动官方账号时检测外部第三方中转模型配置并弹窗确认备份退出**（Windows 本地版与 Linux 端统一生效）：
  - [third_party_config.py](third_party_config.py)、[server.py](server.py)、[native_control.py](native_control.py)：实时检测 Antigravity 配置目录 `.gemini/config/config.json` 中是否启用外部工具（如 CC Switch）写入的 `"gateway"` 第三方中转配置（对外状态自动脱敏，不暴露任何密钥）；新增切号参数 `clear_third_party_config`，确认退出前先将原 `"gateway"` 与完整 `config.json` 私有备份到数据目录 `third-party-backups/`，再仅移除 `"gateway"` 字段（完整保留 `plugins`、`sidecars`、`userSettings` 等其他设置），若引擎启动失败回滚则自动恢复原文件。
  - [portal.html](static/portal.html)、[portal.js](static/portal.js)、[core-toggle.js](static/core-toggle.js)、[floating.js](static/floating.js)、[windows_overlay.py](windows_overlay.py)：点击「切换并启动」（及顶栏启动与悬浮窗切号）且检测到第三方配置时，弹窗提示中转配置概览与明确备份目录，由用户选择「退出第三方配置并切换启动」「保留第三方配置继续」或「取消」（不增加独立的恢复官方按钮）；[tools/build_windows_package.py](tools/build_windows_package.py) 同步补充打包隐藏导入。
- **修复配额预热误用内部模型枚举并回退至内部 Sandbox 导致假性 403「账号受限」误报**（[quota_service.py](quota_service.py)）：
  - 解析 `fetchAvailableModels` 时优先取真实 API 模型名（dict key，如 `gemini-4-carbon-low`、`claude-sonnet-5-5-low`），不再误取 `MODEL_GOOGLE_*` / `MODEL_PLACEHOLDER_*` 内部枚举；优先选择 `agentModelSorts` 推荐列表中的轻量活跃模型，遇到 400/404 自动顺延尝试同组候选模型，并自动刷新残留旧枚举缓存。
  - 预热请求补齐 `requestType: 'agent'`，移除会被 Google 内部 ÜberProxy 拦截的 `sandbox` 回退；遇到 ÜberProxy / HTML 403 时明确区分网关拦截与真实账号风控，不再误报为「账号受限或需安全验证」。

## 0.13.3 — 2026-12-17

- **修复删除配置后同邮箱重新登录无法自动扫入，并新增「🔄 提取当前登录」一键保存功能**（Windows 本地版与 Linux 端统一生效）：
  - [native_runtime.py](native_runtime.py)：收窄 `observe_login()` 的删除忽略规则，仅忽略与被删档案完全相同的旧 `refresh_token` 指纹，不再按邮箱一刀切拦截；删除配置后重新登录同一邮箱拿到新凭据时可立即自动扫入项目配置。
  - [server.py](server.py)、[portal.html](static/portal.html)、[portal.js](static/portal.js)：新增后端接口 `POST /__suite/api/profiles/capture-native` 与大厅顶栏按钮「🔄 提取当前登录」，点击后立即清除内存与磁盘上的登录忽略标记，从当前本机 Antigravity 登录环境（Windows 凭据管理器 / Linux token 文件）把正在登录的账号凭据提取并保存到项目配置（已存在的同指纹账号则自动同步最新凭据而不重复建卡）。
  - [login_sessions.py](login_sessions.py) 与 [server.py](server.py)：删除当前激活配置时同步清理 `s.loaded` 及 `login-session-state.json` 中残留的已删 `profile_id` 引用。

## 0.13.2 — 2026-12-15

- **修复 Windows 本地版点击「进入」按钮把控制大厅跳成网页版反重力的问题**：
  - [portal.js](static/portal.js) 与 [windows_overlay.py](windows_overlay.py) 在 Windows 本地模式下点击运行中账号的「进入」按钮时，改为调用 `POST /__suite/api/system/focus` 直接唤起并聚焦本机正在运行的官方 `Antigravity.exe` 桌面窗口，不再将 Antigravity Suite 窗口跳转到 `/` 网页反代界面；Linux 网页模式仍保持进入 `/` Web 界面。
  - [platform_support/win32.py](platform_support/win32.py) 强化 `focus_process_window` / `focus_hwnd`：优先匹配有标题的 Electron 主窗口并借助 `AllowSetForegroundWindow` 与 `AttachThreadInput` 可靠恢复最小化/后台窗口到前台。

## 0.13.1 — 2026-12-15

- **Windows 本地版「更新项目」正式支持真正的一键自动更新**（[suite_updater.py](suite_updater.py)、[windows_app.py](windows_app.py)、[AntigravitySuite.iss](packaging/windows/AntigravitySuite.iss)、[update.js](static/update.js)）：
  - **安装版**：在控制大厅点击「更新项目 → 一键下载并更新」后，自动从 GitHub Releases 下载新版 `AntigravitySuite-vX.Y.Z-win64-setup.exe` 与 `.sha256`（优先直连/系统代理，失败时自动尝试当前账号绑定代理），强校验 SHA-256，随后以 `/VERYSILENT /RELAUNCH` 静默覆盖安装并自动重启新版本，完全保留所有账号、代理、设置与聊天记录。
  - **绿色便携版**：自动下载并校验 `AntigravitySuite-vX.Y.Z-win64-portable.zip`，安全解压校验后自动替换程序目录并重启。
  - 修复 `AntigravitySuite.iss` 覆盖安装 `taskkill` 参数（移除 `/T` 避免误杀由旧版本拉起的自更新安装程序），并新增 `/RELAUNCH` 静默升级后自动重启开关。
  - 新版本启动时自动识别已达标更新任务，将状态置为成功并清理临时安装包。

## 0.13.0 — 2026-12-15

- **新增多账号实时额度查看与极少 Token 预热刷新周期功能**（[quota_service.py](quota_service.py)，Linux 与 Windows 本地版统一支持）：
  - **官方配额查询**：自动从本机已安装的 Antigravity 本体（`app.asar` 与 `language_server`）提取同源官方 Hub 版本号与 Piper CL 构造出站指纹（支持基准兜底），通过各账号独立绑定的出站代理（`OutboundProxy`，绝不回退直连）调用 `loadCodeAssist`、`daily-cloudcode-pa` 的 `retrieveUserQuotaSummary` 与 `fetchAvailableModels`（规避生产端点 Gemini 额度反转问题）。
  - **直观额度进度条与订阅标识**：账号卡片实时展示订阅等级标签（`PRO` / `ULTRA` / `PLUS` / `FREE`）及各模型组 5H / 周配额进度条、剩余百分比与重置倒计时（如 `Gemini 5H`、`Gemini 周配额`、`Claude/GPT 5H`、`Claude/GPT 周配额`），本地持久化非敏感配额缓存（`quota-cache.json`）打开即显；顶栏新增「📊 刷新全部额度」一键批量刷新。
  - **极少 Token 预热刷新周期（一键预热）**：每张账号卡片新增「🔥 预热周期」按钮（各 5H 模型组亦支持单独点击「预热」），顶栏新增「🔥 一键预热」批量预热；严格从该账号实时可用模型列表中挑选最轻量的活跃模型，通过账号绑定代理发送 `maxOutputTokens: 1` 的极简请求（若思考模型要求则自动退回最小思考预算）提前启动 5H / 周配额倒计时，并在预热完成后立即回刷最新倒计时；批量「一键预热」会自动跳过已在计时中的周期避免多余消耗。
- **大幅提速 Windows 安装收尾与覆盖升级体验**：
  - [platform_support/win_shortcuts.py](platform_support/win_shortcuts.py) 新增单次 PowerShell 批量快捷方式扫描（`read_shortcuts_batch`），将安装收尾阶段扫描桌面/开始菜单快捷方式的耗时从 **2–3 分钟** 压缩至 **1 秒以内**。
  - [packaging/windows/AntigravitySuite.iss](packaging/windows/AntigravitySuite.iss) 新增 `PrepareToInstall` 自动清理正在运行的旧版 `AntigravitySuite.exe` 进程，覆盖升级不再弹出 `unable to automatically close all applications` 错误窗。

## 0.12.2 — 2026-12-15

- **彻底修复 Windows 本地版切换账号无效（重启后始终仍是旧账号）的核心根因**：
  - 新增纯 `ctypes` Windows 凭据管理器模块（[platform_support/win_cred.py](platform_support/win_cred.py)），通过 `advapi32.dll` 的 `CredReadW` / `CredWriteW` / `CredDeleteW` 读写 Windows 版反重力（`language_server.exe`）实际使用的主凭据项 `gemini:antigravity`（`CRED_TYPE_GENERIC` / `CRED_PERSIST_LOCAL_MACHINE`，写入后强制回读校验），不再仅修改 `~/.gemini/jetski-standalone-oauth-token` 回退文件。
  - 切换或退出账号时，同步清理 `%APPDATA%\Antigravity\credential-user-scope` 作用域缓存，并同步更新（或退出时清除）`%APPDATA%\Antigravity\app_storage.json` 中的 `agy.onboarding.lastLoginUsername` / `jetski.onboarding.lastLoginUsername`。
  - 停止反重力进程时在 Windows 本地模式下自动清理同一安装目录残留的 `Antigravity.exe` 与 `language_server*.exe` 凭据写入进程（`win_stop_credential_writers`），杜绝旧进程在切换窗口期把旧凭据回写到凭据管理器。
  - 修复从 `v0.12.1` 及更早版本升级后可能出现的「面板显示新账号、系统凭据仍是旧账号」失步状态：`sync_native_login` 会按 `refresh_token` 指纹自动精准对齐到已有账号卡片（不产生重复卡片），且 `native_runtime.activate()` 在绑定卡片不变时也会主动校验并修正失步的 Windows 凭据。

## 0.12.1 — 2026-12-15

- **兼容 Agy Powertools 插件与原有快捷方式启动参数**：
  - `ProcessSupervisor` 启动 Antigravity 时自动保留已接管官方快捷方式备份中的兼容参数（如 `--remote-debugging-port=0`）；同时在检测到用户目录已安装 `~/.gemini/config/plugins/agy-powertools` 插件时自动补上 `--remote-debugging-port=0`（并支持通过配置项 `antigravity_extra_args` 追加安全附加参数，严格禁止覆盖代理与隔离参数）。
  - 解决通过 Antigravity Suite 启动反重力时 Agy Powertools 每次弹出「Powertools 这次没有随 Antigravity 一起加载」重启提示的问题，实现绑定代理与 Powertools 插件共存。

## 0.12.0 — 2026-12-15

- **彻底重构 Windows 控制管理大厅为原生嵌入式 WebView2 单窗口（完全弃用 `msedge.exe --app=` 外部浏览器方案）**：
  - 通过 `pywebview` 接入 Windows 系统自带 Microsoft Edge WebView2 运行时（[windows_portal_window.py](windows_portal_window.py)），主界面完全运行在 `AntigravitySuite.exe` 自身窗口内：**不再启动 `msedge.exe`，绝不创建新的浏览器用户配置文件，绝不带入浏览器微软账号登录**。
  - **严格单窗口 + 防连点去抖 + Windows 命名互斥锁**：无论单击、双击托盘图标、重复双击快捷方式，还是从桌面悬浮窗点「打开管理大厅 / 进入」，永远只唤起并聚焦这唯一一个主窗口，彻底杜绝弹出双窗口。
  - **窗口与悬浮窗生命周期严格绑定主程序**：点击主窗口右上角关闭（×）自动最小化隐藏到系统托盘；托盘右键点击「退出 Antigravity Suite」时，同步销毁 WebView2 主窗口、立即结束托管的悬浮窗子进程（并内置父进程存活看门狗防止孤儿悬浮窗）并停止后台服务，桌面不留任何残余窗口。
- **扩展 Windows 权限自检与全目录一键修复（彻底根治普通权限启动报 `WinError 5`）**：
  - 将目录权限检查与 `--repair-permissions` 修复范围扩展覆盖全部用户态运行目录（`%APPDATA%\AntigravitySuite`、`%USERPROFILE%\.cache\antigravity-suite` 及内部关键文件如 `native-control.json`、`config.json`），一次性解除旧版 `v0.11.0` 管理员模式遗留的所有 ACL 锁定；安装程序升级时自动修复，运行期亦支持一键 UAC 解锁，之后完全免管理员权限运行。
- **新增后端窗口控制回环接口** `POST /__suite/api/system/window`（严格校验仅接受站内相对路径）及冻结可执行文件 `--check-webview` 云端冒烟验证。

## 0.11.2 — 2026-12-15

- **统一 Linux 与 Windows 本地版账号卡片及悬浮窗按钮格式**：
  - 当前运行中的账号卡片与桌面悬浮窗在禁用态「运行中」按钮右侧统一新增可点击的「进入」按钮（点击即可进入反重力 Web 界面）；已选中但已停止显示「启动」与 `● 已选中 · 已停止`，未选中显示「切换并启动」，Linux 与 Windows 本地版视觉与交互完全一致。

## 0.11.1 — 2026-12-15

- **修复 Windows 快捷方式点击无反应与必须「以管理员身份运行」才能打开反重力的根因**：
  - 修复 Python 3.11.9+（CVE-2024-4030）在 Windows 上调用 `mkdir(..., mode=0o700)` 生成受保护 DACL（`D:P` 仅限 `SYSTEM / Administrators / OWNER RIGHTS`）导致安装器或管理员模式创建 `%APPDATA%\AntigravitySuite` 后将普通用户永久锁死（`Access is denied`）的致命问题，统一通过 `platform_support.fs.ensure_private_dir()` 在 Windows 上保留继承的当前用户私有 ACL（Linux/POSIX 仍保持 `0o700`）。
  - 修复 Inno Setup 安装脚本 `[Run]` 条目缺少 `runasoriginaluser` 的问题，并在管理员升级安装时自动先执行 `--repair-permissions` 解除旧版 v0.11.0 遗留的目录权限锁定，随后以当前普通用户身份配置自启、接管快捷方式并启动套件。
  - 新增启动前目录权限自检与一键 UAC 修复弹窗（即使直接运行绿色便携版也能自动修复旧版遗留权限锁定），并为 `--noconsole` 模式补齐端口占用及启动异常的原生提示弹窗，不再静默闪退。
- **修复双击快捷方式无反应（单实例唤起）与快捷启动反馈**：
  - 当后台已有 Antigravity Suite 实例运行时，再次双击桌面/开始菜单快捷方式会直接唤起或聚焦控制管理大厅窗口并正常退出，不再因端口占用静默崩溃。
  - 增强 `--launch-antigravity`：支持识别「正在启动中」状态避免误报错；若启动失败则自动弹出控制大厅并提示明确错误；窗口聚焦支持匹配 Electron 子进程树。
- **控制管理大厅改为独立桌面应用窗口打开**：
  - 在 Windows 上优先使用系统自带 Microsoft Edge / Chrome 的 `--app=` 独立应用窗口模式（搭配独立窗口配置目录、`First Run` 静默跳过与内置应用图标，无标签栏/地址栏/书签栏），再次点击优先聚焦已有窗口；托盘菜单保留「在默认浏览器中打开」备选项。
- **加固防直连守护安全条件**：仅在反重力本体有效且当前账号存在有效绑定代理节点时才触发自动重启拦截，并在后台启动失败时主动发出托盘通知。

## 0.11.0 — 2026-12-15

- 新增 **Windows 本地桌面版**（`windows_app.py`、`windows_overlay.py`、`platform_support/`）：原生系统托盘、桌面无边框原生悬浮切号胶囊（不修改 `app.asar`）、可逆的桌面/开始菜单官方快捷方式接管（`--takeover-shortcuts` / `--restore-shortcuts`）、防直连裸奔后台守护（`enforce_managed_launch`）、本机 TUN 网卡感知与回环免登录模式（`local_mode`，带 DNS Rebinding 防护）。
- 新增 **Windows x64 独立打包与云端发布**（`tools/build_windows_package.py`、`packaging/windows/AntigravitySuite.iss`）：GitHub Actions 自动构建并通过实机冒烟自检产出 `AntigravitySuite-v0.11.0-win64-setup.exe`（标准安装包，免管理员权限、卸载自动还原快捷方式）和 `AntigravitySuite-v0.11.0-win64-portable.zip`（免安装绿色压缩包）及对应 `.sha256` 校验文件。
- 优化控制管理大厅账号卡片运行状态区分：本地桌面版运行中显示禁用的「运行中」，已选中但已停止显示「启动」与 `● 已选中 · 已停止` 标签，未选中显示「切换并启动」，Linux 网页模式继续保留「进入」。
- 全面安全加固与隐患修复：防 symlink 越权与 root 受信任路径校验、`X-Forwarded-For` 可信代理守卫、OAuth/Cookie/会话吊销强化、带密码代理检测不再经命令行明文传参、跨平台 UTF-8/英文 Windows（`cp1252`）与独立 `.exe` `--data-dir` 兼容，以及 Python 3.9–3.14 全版本依赖升级兼容。

## 0.10.6 — 2026-12-13

- 适配 Antigravity v2.40.0+ 本地 Web Hub 入口协议由 `https://` 切换为 `http://` 的变更：`process_supervisor.py` 端口识别同时支持匹配 `http://` 与 `https://` 日志地址并自动记录 `active_scheme`，同时过滤 `Host bridge` 行防止误抓桥接端口；进程停止、退出或未就绪时自动重置协议状态。
- 网关反代（`gateway.py`）、账号探活（`auth_probe.py`）与原生订阅隧道（`stream_transport.py`）均优先采用实际检测到的 `active_scheme` 并动态调整 TLS 选项，在配置仍保持默认 `backend_scheme: https` 的情况下自动兼容新版 `http://` 与旧版 `https://` 引擎，修复升级到 Antigravity 2.40.0 后启动超时报「未检测到 Web IDE 端口」的问题。

## 0.10.5 — 2026-11-28

- 将控制管理大厅主界面、弹窗与状态提示条统一按 80% 比例缩放，提升信息密度与同屏展示数量，并同步适配窄屏与弹窗高度边界。

## 0.10.4 — 2026-11-28

- 优化控制管理大厅整体视觉配色与排版密度：收敛顶部状态栏、通知条与脚注为紧凑统一区域；修正顶栏「卸载反重力」不再误用高亮主按钮样式。
- 强化「当前运行」账号卡片视觉区分度：增加左侧蓝光指示条、柔和渐变高亮背景、`● 当前运行` 状态标签及翠绿色「进入」主按钮；重构卡片内检测结果框为紧凑柔和的左边框状态条，优化按钮高度、间距与主次层级。

## 0.10.3 — 2026-11-28

- 大幅加速网页自动更新：取消更新前将整个数据目录（含数百 MB 反重力本体 `core/` 与全部聊天记录 `shared-history/`）全量压缩为 `private-data.tar.gz` 的冗余步骤，改为仅轻量备份旧源码与核心配置元数据；更新成功后自动清理临时解包文件与过期历史任务目录，并将最低可用磁盘要求降至 256MB。
- 优化 Python 依赖准备：`requirements.txt` 无变化且现有 `.venv` 依赖完整时直接复用现有虚拟环境，跳过重建 `.venv` 与重新联网 `pip install`。
- 修复自动更新后当前运行配置退出的问题：更新前自动记录正在运行的配置 ID（`restart_resume_profile_id`），新版启动或失败回滚后自动恢复更新前正在运行的账号配置，不再要求必须先设为“开机默认”。

## 0.10.2 — 2026-11-28

- 改进 Google OAuth 登录流程：点击「获取 Google 授权链接」后直接在弹窗内展示可复制的完整授权网址（不再自动弹出跳转），提供一键复制、按需在新标签页打开与重新生成链接，方便在任意浏览器或设备上自行完成登录；档案名称留空时默认使用登录邮箱。
- 在「登录并添加 Google 账号」、「账号档案详细配置与编辑」与「新建配置档案」界面的代理选择旁新增「+ 添加代理」入口，以嵌套弹窗方式添加节点并自动返回选中，保留未提交输入与当前授权会话。
- 修复 Antigravity 2.35+ 初始化遮罩卡死与上游端口变更后的 `504` 自愈，网页入口增加上游读取超时与假死自动回退配置中心。
- 强化隐私与风控防护：增加多端设备指纹归一化、网关层前端遥测静音、`/connect-websocket` 通道原生退出拦截与跨标签 `BroadcastChannel` 账号隔离。

## 0.10.1 — 2026-11-24

- 适配 Antigravity v2.34.0+ 的 AuthBootstrap 本地鉴权机制：当引擎首页返回空 `"csrfToken":""` 时，从本机 `language_server` 进程环境读取 `ANTIGRAVITY_SERVER_CSRF_TOKEN`，并通过 `/auth/mint` 与 `/auth` 换取会话令牌注入受鉴权的网页入口，修复远程 Web IDE 因 `401 missing CSRF token` 持续卡在加载界面的问题。
- 账号状态探测（`auth_probe.py`）同步支持空 `csrfToken` 页面回退至进程环境令牌；对旧版在首页直接内嵌非空 `csrfToken` 的引擎保持完全兼容。

## 0.10.0 — 2026-11-10

- 账号存档只读写固定目录内的登录凭据，切换只载入官方客户端固定工作文件并调整代理，不移动配置卡目录或 ID，不再复制软件配置、聊天库及整份 HOME。
- 普通保存、续期和退出配置不新增凭据备份；退出只清除工作凭据，失败从当前存档或临时内存恢复。软件设置和原聊天目录保持共用。
- 首次升级一次性核对合并旧共享库及旧账号目录里的独有聊天；原账号目录、ID、绑定和旧文件保留。后续保存、切换和重启不重复合并或迁移。
- 导出只包含账号凭据，聊天和代理附件独立勾选，默认不附带；聊天正文、过程文件和索引只打包一份，不夹带旧快照和工作目录。导出不再关闭桌面客户端。
- 导入聊天默认不勾选，有附件时可选合并或覆盖；覆盖需明确二次确认并替换全部共用聊天，失败回滚，进程意外中断后在下次启动恢复。导入聊天前自动停止对应桌面及 CLI，原运行桌面在完成后恢复。
- 无聊天或代理附件时只显示“无聊天文件／无代理文件”；第三方账号 JSON 继续只导入凭据。兼容旧包内的聊天位置，但未勾选时不会偷偷导入。支持最大 512MB 上传、1GiB 解包的本工具配置包。
- 未使用配置的检测改用临时隔离目录，不改当前工作凭据，不复制聊天，结束后只更新对应账号的有效续期凭据并清除临时环境。

## 0.9.11 — 2026-11-10

- 修复保存原生账号配置时先完整复制聊天记录、再重复迁移到共享库的流程；配置快照只复制运行元数据，聊天正文、过程文件与索引保持共享链接，不再为每次停止或重启生成整份迁移备份。
- 原生及私有目录中已有的历史先合并到共享库；索引通过 SQLite 读取已提交 WAL，正常复制时不重复存档索引旁文件。元数据复制失败时保留原私有目录和历史链接。
- 保留首次迁移备份、原账号配置、固定 ID 与节点绑定，不自动删除既有备份、旧源码或用户历史。新增重复保存、已有私有记录、WAL 索引及复制失败的回归检查。

## 0.9.10 — 2026-11-09

- 麦克风权限策略由完全禁用改为仅当前网站可请求，恢复兼容官方客户端的网页语音输入；浏览器仍需用户授权，其他来源、摄像头和屏幕共享继续受限制，外部连接策略不放开。
- 悬浮控制按钮可拖动并记住左右边缘及高度，松开后贴边缩成小入口，点击展开、关闭后收回，默认避开输入框。适配窄窗口、触摸和键盘操作，拖动不误触打开面板；桌面和网页使用同样行为。
- 补充语音需要 HTTPS、浏览器麦克风及虚拟桌面音频设备的说明，区别网页本地采集和远程桌面麦克风转发。

## 0.9.9 — 2026-11-09

- 反重力进程退出后不再被监控线程自动拉起；手动关闭最后一个桌面窗口会结束本体，即使官方“后台运行”设置已开启。停止状态保留，已保存登录及聊天记录不清除。
- 手动打开同一本体与原配置时重新观察并接管，停止标记不会阻止发现；面板每两秒读取实际进程状态，启动只在实际进程出现后显示停止按钮，不把未就绪实例或旧端口当成已退出。
- 读取原运行用户的代理环境，识别手动启动实例的真实代理状态；接管要求同一本体、用户、HOME 与配置路径，不选择其他实例。
- 未运行时访问网址跳转控制面板；已打开的原生网页检测到停止也返回面板，临时网络断开不等同于停止，不因此自动跳转或启动。
- 文档澄清官方 Electron 桌面窗口与浏览器 Web 布局的差异，以及不同窗口的当前对话选择互相独立；不通过伪造 Electron 接口改变浏览器权限。

## 0.9.8 — 2026-11-09

- 代理选项精简为 HTTP、HTTPS 和 SOCKS5，移除 SOCKS4/4a 及重复的“SOCKS5（远程 DNS）”选项；SOCKS5 默认交由代理端解析域名。
- 新建、导入与编辑统一识别 SOCKS5，旧 `socks5h://` 链接作为兼容输入，不因与下方 SOCKS5 名称不同而误报冲突。节点连通性检测也使用代理端 DNS，与桌面及 CLI 运行一致。
- 原有节点和固定 ID 不自动改写或删除；旧 SOCKS4/4a 节点仍按原连接运行，编辑可保留原协议或更换为常用协议。新建或导入不再支持 SOCKS4/4a。

## 0.9.7 — 2026-11-08

- 识别同一 Linux 用户安装的官方 `agy`，将 CLI 文件回退入口 `~/.gemini/antigravity-cli/antigravity-oauth-token` 链接到当前桌面登录文件。CLI 续期和桌面原子替换都使用同一份工作凭据，切换账号不生成第二套账号存档。
- CLI 启动入口可恢复地接管为启动器，SSH 直接运行 `agy` 自动使用桌面同一个本机代理桥，清除冲突的调用者代理环境。绑定节点时先检查代理连接，失败或后台未就绪时拒绝启动，不回退直连。入口及运行状态权限受控，状态文件不包含节点密码。
- 代理桥端口在后台重启后复用，停止桌面仍保留代理桥；已有可运行配置的代理初始化无需启动桌面进程。卸载后台时恢复原官方 CLI 入口，用户对启动入口的额外修改不会被静默覆盖。
- 兼容已有 CLI 登录：同一授权保留较新的访问令牌，只有 CLI 已登录时可提取到面板；不同授权不会静默覆盖，明确从面板切换后统一，原文件以权限 600 私下备份。
- 切换或退出账号时自动关闭使用同一用户、同一运行目录登录的 CLI，再更换凭据；先正常关闭，超时才结束仍匹配的进程，不关闭终端窗口和其他环境的 CLI。检测到其他管理器重新启动 CLI 时停止更换，避免旧会话覆盖新配置。
- 链接及备份仅处理两个登录文件，拒绝指向其他目录的链接；不安装 CLI，不改变聊天目录、历史记录、配置 ID、代理节点或系统密钥环。
- Windows 原生客户端继续使用官方系统密钥环共用登录；此兼容处理针对 Linux 容器无 D-Bus 时的文件存储。CLI 自身的 `/logout` 不在图形客户端退出保护范围内，建议使用面板“退出配置”。

## 0.9.6 — 2026-11-08

- 修复原生长期订阅占满浏览器 HTTP/1.1 六个连接后，账号、项目和页面操作请求排队甚至超时。固定的本地状态、聊天列表及插件订阅使用鉴权 WebSocket，保留原 Connect 数据帧与取消行为，不新增登录或模型请求。
- 长期订阅与普通请求使用独立连接池，网关响应禁用反代缓冲，避免订阅增长或缓冲导致普通接口迟迟收不到响应。
- 初始化页等待原生状态、聊天列表及账号响应，未完成时显示明确阶段、耗时和返回配置中心，不把空壳页面当作已经可用，避免误以为聊天记录丢失。
- 保存用户手动停止的运行状态，后台重启不自动重新打开空登录界面或默认账号；主动启动或退出配置打开登录环境时解除停止标记。
- 延迟卡片 DOM 刷新至完整点击事件之后，避免鼠标抬起时替换“进入”按钮而丢失点击。
- 增加订阅鉴权、方法限制、帧转发、六连接并发、断开取消、停止后启动限制、初始化等待和实际鼠标进入回归。

## 0.9.5 — 2026-11-08

- 修复退出保护网关将原生约 10 MB 主脚本改为未压缩、每次重新下载的问题；向浏览器协商 gzip 传输，保留完整退出拦截。
- 主脚本采用私有 ETag 强制重新校验，内容不变时返回 304，所有访问继续经过管理员鉴权；首页与账号状态仍不缓存，共享反代不可缓存该脚本。
- 只保留一份当前脚本的内存转换和 gzip 结果，按原生内容、保护代码和运行配置失效；转换、哈希与压缩移至工作线程，避免长脚本处理阻塞后台接口。
- 增加压缩协商、304、源内容更新、保护与运行配置变化、未登录校验拒绝以及后台事件循环响应的回归检查，完善加载速度及缓存边界说明。

## 0.9.4 — 2026-11-08

- 原生退出在账号按钮处理前捕获并阻止，已验证的认证服务退出方法整体替换，不保留请求失败后的登录状态清理分支。警告“确定”只关闭提示，不跳转、不自动打开配置面板；登录和当前页面保持原状。
- 原生主脚本增加版本参数，刷新加载完整退出保护，避免旧缓存只通过拒绝网络请求拦截而让原生清理仍执行。桌面和网关转换同步更新，未知结构不误报兼容。
- “退出配置”从顶部移至当前选中配置卡片和悬浮面板对应行，其他卡片不显示；请求携带配置 ID 并核对仍为当前配置，避免旧页面误退出其他账号。
- 配置面板顶部新增“重启后台服务”，与服务设置入口共享实际重启操作和状态，顶部使用已保存设置。
- 增加真实点击、键盘退出、关闭警告后状态保留、当前卡片位置、旧卡片拒绝及顶部后台重启测试，并验证原生 Electron 副本。

## 0.9.3 — 2026-11-08

- 安装向导前检测运行中的原生反重力，显示进程、配置目录及可能的独占锁原因，询问是否关闭后继续。默认不关闭并取消安装，非交互需明确添加 `--close-antigravity`。
- 同意关闭后先准备依赖，再停止管理后台保存配置、关闭确认范围内的原生进程并等待锁释放；安装前再次检查，不删除锁文件、不执行退出登录。新配置目录的实例或自动重启导致的占用会明确报错。
- 安装失败统一显示具体阶段及退出码，保留上方错误和恢复流程，避免启动失败却无明显提示。
- 增加拒绝关闭、显式非交互授权、进程身份、未授权新环境、重新启动占用及真实终端／文件锁释放测试；完善中文使用说明。

## 0.9.2 — 2026-11-08

- 安装脚本支持 Debian/Ubuntu 容器，自动识别 systemd、已有 Supervisor 或独立 Supervisor；同一向导选择端口与账号密码，复用已运行项目路径，避免创建重复后台。无管理器时配置私有控制 socket 和启动脚本，兼容 LinuxServer s6 启动钩子。
- 安装先准备依赖，再停止并备份现有数据及源码，通过实际 HTTP 启动检查后报告成功；失败恢复原源码和服务。卸载识别对应管理器，只移除本项目并恢复原生保护，账号和聊天库保留。
- 导出本工具格式增加“导出本地全部聊天记录”与“导出对应代理”两个独立选项，默认不勾选，界面说明本次内容；不选聊天时过滤共享库、存档和 HOME 中的正文、过程文件及索引。旧 API 未指定选项仍兼容含聊天导出。
- 服务设置增加“重启后台服务”，保存端口后可直接应用；独立工作进程停止、启动及检查后台，失败尝试恢复原端口，保留管理员认证和配置节点。页面说明后台重启与反重力重启的区别及反代目标调整。
- 修复未登录状态与旧登录存档标记不一致时打开登录界面返回“档案不存在”：入口保持可见，先通过安全本地退出备份清理工作登录，再打开未登录界面，存档保留。
- 完善容器持久化、无启动钩子处理、导出内容和端口生效说明，新增管理器识别、独立导出选项及后台重启回归。

## 0.9.1 — 2026-11-08

- 登录保护识别原生脚本的局部变量重命名，兼容同一上游版本的不同压缩产物；仍核对认证方法与有效授权字段，未知结构不误报已验证。
- 导入持续显示上传进度、检查和保存阶段及耗时，处理中不再 7 秒后消失；失败提示保留，阻止重复提交。
- 配置包预检查只读取元数据并验证路径和大小，不再完整写盘后删除；保存时正常解压并合并聊天记录，减少小内存 VPS 的重复磁盘处理。
- 账号检测显示当前阶段和耗时，临时接口超时／端口变化自动重试；等待权限响应默认 30 秒，保留已经确认的 Token 状态及具体失败阶段，原因仍使用“可能是”表述，不将检测未完成等同于节点或账号失效。
- 顶部启动／停止按钮按运行状态切换，停止后可以启动同一配置；启动中禁用，退出配置后的启动继续打开未登录界面。“退出配置”继续保留在顶部与悬浮面板。
- 已停止的配置执行退出时，未登录环境保留该配置的代理绑定，避免服务重启后丢失当前进程代理信息而使用直连。
- 增加慢导入反馈、持久错误、预检查不落盘、超时重试、HTTP 异常阶段及启动停止状态的回归测试；已有旧部署补丁不替代完整版本更新，升级保留配置和节点 ID、账号密码及验证器。

## 0.9.0 — 2026-11-08

- 成功重新登录时生成独立登录存档，即使邮箱相同也生成新 ID；取消或失败不生成成功存档。登录操作编号与凭据哈希分开记录，正常续期、重启、切换旧配置不重复建卡，也不覆盖其他会话。
- 每 3 秒检查稳定的当前登录变化，续期只更新当前存档，登录成功回调立即尝试保存并自动检测；部署时已有登录仍只提取一次，普通卡片和已有 ID 保留。
- 网页顶部和桌面／网页悬浮窗增加“退出配置”，先停止并存档，仅清理工作登录，再打开未登录界面；不调用 Google／原生撤销授权，未能确认清理时异常提示并尝试恢复，保留备份和全部聊天记录。
- 兼容 Linux Electron 本体增加可恢复的保护，原生退出在改动认证状态之前提示并拦截；网页和原生请求层同时拒绝 AuthLogout。使用内联沙箱预加载与客户端弹窗，兼容受限桌面容器；首次接管保护更新需要重启被管理实例。
- 桌面控制使用本机能力令牌与精简接口，不分享管理员密码／验证器／会话，不允许导出凭据、任意文件或命令；网页明确显示保护等待验证或已验证状态。
- 增加登录代次、同账号重登、续期、恢复、退出回滚、权限边界、请求拦截和 ASAR 原样恢复测试；真实 Electron 副本配合模拟授权服务验证沙箱、前置拦截、警告弹窗和原文件不变。
- 完善登录存档、卸载恢复、兼容性及授权可能共同失效的说明；上游本体变化仍需检查保护兼容性，不保证登录存档长期独立有效。

## 0.8.1 — 2026-11-08

- 原生退出只解除当前会话，保留原账号存档；重新登录不同账号时新增或复用该账号的独立卡片，保存前核对身份，避免新账号覆盖旧账号。

- 移除账号列表的特殊标签、紫色边框、原目录说明及重复运行目录卡片，所有账号统一显示为普通配置。
- 首次部署/接管时读取一次已有反重力登录，提取账号和配置快照；复用相同账号的原 ID 与绑定，未登录不生成占位卡片，后续扫描不持续导入。
- 运行目录登记与账号列表分开，原桌面和网页继续使用同一份当前运行配置；旧重复卡片身份和文件留在私有数据中。
- 旧独立登录卡片转换为普通账号时保留原 ID，快照包含已提交 SQLite/WAL 数据；删除普通账号后不在重启时重新生成。
- 增加已登录导入、未登录无卡片、去重、稳定身份、SQLite 快照、删除重启及实际界面回归检查。

## 0.8.0 — 2026-11-08

- 网页增加项目版本、检查更新和自动更新入口，读取项目 GitHub 正式版并显示完整进度。
- 使用独立更新进程兼容 systemd 和 Supervisor，先准备依赖、保存并备份，再替换及重启；保留账号、验证器、ID、节点、端口和聊天记录，失败恢复原源码和环境。
- 校验发布来源、SHA256、附件摘要和包内版本，拒绝不安全路径及私有数据；更新期间暂停管理写操作。
- 修正网页和桌面各自读取不同配置的问题：发现唯一可用原配置时，两个入口使用同一份当前运行配置；账号切换保存独立存档和固定身份。
- 当前账号在原目录更新的登录凭据会被保存，重启不以旧快照覆盖；原图标保持不变，原目录按所属用户运行。
- 增加下载校验、失败回滚、数据保留、实际页面按钮和原运行目录跨账号切换测试。

## 0.7.0 — 2026-11-08

- 增加终端安装向导：首次选择后台端口、管理员用户名、自定义或随机密码；隐藏输入并确认自定义密码，随机凭据只写入私有文件。
- 升级默认保留设置，可仅调整端口；保留当前密码、验证器、档案与节点身份，配置损坏时拒绝重新初始化。支持明确的非交互安装选项和容器独立配置向导。
- 重排网页状态栏、操作区及手机列表，修正短窗口下长弹窗超出屏幕、隐藏弹窗和提示遮挡操作的问题，固定标题及操作区并支持内容滚动。
- 仅修改节点名称时自动同步原链接备注，保留连接认证和固定 ID；真正的链接/字段冲突仍在弹窗内提示并拒绝保存。
- 状态刷新保留卡片元素及键盘焦点，鼠标按下或弹窗打开时延后更新卡片，避免点击被刷新打断。
- 嵌套文件编辑返回原档案窗口并保留未保存输入，支持焦点返回、Tab 限制和 Escape 关闭。
- 增加安装配置、改名一致性和真实 Chromium 浏览器回归检查，覆盖短窗口、手机、长表单、刷新及嵌套编辑；后台通过启动检查后才报告安装成功。

## 0.6.0 — 2026-11-07

- 新增已有反重力本体、配置和运行实例发现，检查资源、运行架构及依赖，不再固定使用套件复制本体。
- 已有配置以固定 ID 和特殊标签显示，网页直接使用原目录；原生登录后的状态可以被后台发现。
- 本体按钮按实际发现结果仅显示“卸载反重力”或“安装反重力”。
- 通过 PID 与启动时间、用户、配置目录和所属端口接管实例，处理跨用户容器读取限制并清理旧套件孤儿进程。
- 特殊配置保持原凭据，保留已有普通配置与共享聊天记录；卸载本体以可恢复备份方式处理，不删除账号数据。
- 增加发现、固定身份、无覆盖恢复、实例复用、端口归属和 PID 重用的回归验证及使用影响说明。

## 0.5.0 — 2026-11-07

- 新增三种导入入口：本工具配置包、CPA Antigravity JSON、Sub2API 账号数据 JSON；支持选择文件或粘贴第三方 JSON。
- CPA/Sub2API 仅转换账号登录凭据，所有第三方代理数据均忽略，节点由用户自行配置。
- 新增 CPA 和 Sub2API 格式导出，保留账号凭据及已知项目字段，不导出代理、聊天记录或模型调度设置。
- 处理 CPA 的 expired/timestamp 和 Sub2API 的 expires_at，过滤其他服务及已停用账号，保留真实过期状态并安排导入后自动检测。
- 导入前完整验证并在写入失败时回滚，既有配置 ID、代理绑定和共享聊天库不变。
- 增加格式及往返回归测试、兼容范围说明和中文发布说明。

## 0.4.0 — 2026-11-07

- Added optional authenticator-app two-factor login, configured entirely in the web service settings.
- Password-verified setup uses a locally generated QR/secret and a real TOTP confirmation before enabling.
- Added ten hashed, single-use recovery codes and verified disable/regeneration flows.
- Reject replayed TOTP codes and concurrent reuse of recovery codes; commit consumption before granting a session.
- Enabling, disabling, changing credentials or regenerating recovery codes revoke prior sessions and existing IDE connections.
- Existing deployments keep their password and authenticator setting; new installs leave it off until explicitly enabled.

## 0.3.0 — 2026-11-07

- Added an export option to include the profile's associated proxy, including its credentials, as a separate proxy.json file.
- Added validated, session-bound import previews and an optional proxy import choice only when the package actually contains a proxy file.
- Packages without proxy data show “无代理文件” and import the profile directly without a proxy question.
- Imported proxies are bound automatically when selected; colliding node IDs never overwrite different existing nodes.
- Added transfer, rollback, preview expiry and compatibility regression tests.

## 0.2.1 — 2026-11-07

- Prefill the node editor with its current complete, importable URI, including encoded credentials and its name.
- Reject saves when both a URI and manual fields are supplied but conflict; report the differing fields without echoing passwords.
- Keep existing values, IDs and bindings on conflicts; blank passwords still retain the saved value during edits.
- Apply the same consistency check when creating a single node; batch links are imported without manual fields.

## 0.2.0 — 2026-11-07

- Added proxy-node details and editing, including a read-only ID, timestamps, bound profiles and explicit password viewing/clearing.
- Connection fields and single-link replacements update the existing node; proxy bindings and node/profile IDs stay unchanged.
- Reject ID/creation-time edits and roll back in-memory updates when persistence fails.
- Require stopping the active IDE before changing its node connection, while allowing label-only edits.
- Added regression coverage for stable IDs, persisted edits, binding preservation, password semantics and atomic failures.

## 0.1.0 — 2026-11-07

First public release.

- Administrator authentication with random initial credentials, password hashing and session validation.
- Streaming HTTP/gRPC-Web and WebSocket gateway with an IDE management overlay.
- Separate per-profile runtime directories and credentials, with a shared conversation library and indexes.
- Explicit switch/start/enter flow, manual diagnostics and automatic checks after OAuth/launch.
- Visible abnormal results with possible causes, including region and account eligibility failures.
- HTTP/HTTPS/SOCKS proxy support, authentication bridge and batch link import.
- Browser CSP privacy restrictions, external redirect blocking, IP-header removal and per-profile browser storage.
- Independent core installation/uninstallation, profile import/export and configuration editing with backups.
- Runtime OAuth registration lookup from an installed compatible official client, with private configuration/environment overrides; no bundled client secret.
- Linux CI across Python 3.9, 3.11 and 3.14, deployment examples and public-tree checks.

Known limits: shared history paths depend on Antigravity versions; profile directories are not OS tenant sandboxes; browser policy does not control other apps; server proxy enforcement is not a network-level firewall. Google authorization/region eligibility is outside this project's control.
