# Windows 本地版使用指南

Antigravity Suite 现已支持直接在 **Windows 10 / 11 本机**运行，与 Linux VPS 版共享同一套账号档案、节点池、共享聊天库和 CPA / Sub2API 互通格式。

## 核心特性（Windows 本地模式）

- **零密码摩擦（`local_mode`）**：默认仅监听 `127.0.0.1:18888`，本机访问管理大厅免登录，同时强制校验 `Host` 白名单与跨源 `Origin`/`Sec-Fetch-Site` 防止 DNS Rebinding；若将监听地址改为局域网/公网 IP，`local_mode` 自动失效并强制恢复密码 + 可选 2FA 门禁。
- **系统托盘快捷切号**：右下角托盘图标支持一键查看当前账号、快速切换账号、启停 Antigravity、打开管理大厅以及设置当前用户开机自启（写 `HKCU`，无需管理员权限 / UAC）。
- **独立原生桌面悬浮球（零侵入 `app.asar`）**：自带可拖动、置顶的深色胶囊悬浮球，单击即可展开账号列表一键切号、启停反重力或打开管理大厅，支持“仅在反重力运行时显示”选项，永不随官方更新失效。
- **强制经由本套件启动（快捷方式接管 + 防直连裸奔守护）**：
  - 支持一键接管桌面与开始菜单中的 `Antigravity.lnk`（保留原版图标、原始快捷方式完整备份、随时一键还原）：双击桌面图标时自动先拉起后台套件，再通过本套件带上当前账号和绑定代理启动反重力（若已在运行则直接把窗口置顶）。
  - 托盘后台默认启用「防直连裸奔守护」：若从其他途径误触发了未携带绑定代理的直连 `Antigravity.exe`，守护会自动将其关闭并由本套件带上绑定代理重新启动，同时弹出 Windows 通知提示。
- **无窗账号探活**：非活跃账号检测默认走纯 HTTP OAuth 刷新探活，不弹出多余的 Electron 桌面窗口。
- **原生体验保留**：Windows 上直接以原生 GUI 启动 `%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe`（保留 GPU 加速与系统沙箱），默认**不修改官方 `app.asar`**，避免与官方自动更新或文件锁冲突。
- **安全停机与文件锁保护**：切号前通过 `WM_CLOSE` 通知窗口优雅刷盘 SQLite WAL，完整清理残留子进程（包括 2.40+ 的 `sidecar_sdk`、`language_server.exe` 及运行中的 `agy.exe`），等待 `lockfile` 释放后再切换凭据。
- **一键 OAuth 自动回填**：在本地模式下点击“在新标签页打开”完成 Google 授权后，回调页面会自动将回调地址回传填入配置大厅，选好代理节点点击完成即可。
- **TUN 虚拟网卡感知**：若电脑开启了 Clash / Mihomo / Wintun 等系统 TUN 模式，管理大厅顶部状态栏会自动提示当前直连账号将沿用系统 TUN 出口，方便区分“走 TUN 的号”和“走独立绑定代理的号”。

---

## 独立 `.exe` 安装包与便携压缩包（云端自动编译）

本项目支持通过 GitHub Actions `windows-latest` 云端自动编译出**无需安装 Python** 的 Windows x64 独立分发包（方案 `--onedir`，秒开且低误报），同时产出两种形态：

1. **Windows 安装包（`AntigravitySuite-v<版本>-win64-setup.exe`）**
   - 免管理员权限（免 UAC），默认安装到 `%LOCALAPPDATA%\Programs\AntigravitySuite\`。
   - 安装向导内置勾选：创建桌面快捷方式、当前用户开机自启、接管桌面/开始菜单 Antigravity 快捷方式。
   - 卸载时自动运行 `--restore-shortcuts` 与 `--uninstall-autostart`，无痕恢复官方快捷方式。
2. **便携压缩包（`AntigravitySuite-v<版本>-win64-portable.zip`）**
   - 解压后直接双击文件夹内的 `AntigravitySuite.exe` 即可运行，适合便携或放固定目录。

### 如何触发云端构建（不耗本机流量与编译算力）
- **正式发版自动产出**：推送新版本标签触发 `.github/workflows/release.yml` 时，会自动编译并把 `.zip`、`-setup.exe` 与 `.sha256` 挂到 GitHub Releases。
- **任意分支按需编译**：在 GitHub 仓库的 **Actions → Build Windows Packages → Run workflow** 点击触发（或执行 `gh workflow run windows-build.yml --ref <分支名>`），几分钟后直接从 Artifact 下载成品包。

---

## 从源码快速安装与启动

需要 **Python 3.10+**（推荐 3.11 或 3.14）：

```powershell
git clone https://github.com/HANLINGVABCN/antigravity-suite.git
cd antigravity-suite
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-windows.txt
```

### 启动本地托盘与控制大厅

```powershell
.\.venv\Scripts\python.exe windows_app.py
```

### 常用启动参数

```powershell
# 仅在终端运行（不启托盘图标）
.\.venv\Scripts\python.exe windows_app.py --no-tray

# 启动时不显示桌面悬浮窗
.\.venv\Scripts\python.exe windows_app.py --no-overlay

# 自定义端口且启动时不自动弹出浏览器
.\.venv\Scripts\python.exe windows_app.py --port 19999 --no-browser

# 一键接管 / 恢复桌面与开始菜单的 Antigravity 快捷方式（无需管理员权限）
.\.venv\Scripts\python.exe windows_app.py --takeover-shortcuts
.\.venv\Scripts\python.exe windows_app.py --restore-shortcuts

# 确保先起套件再启动/置顶 Antigravity（被接管的快捷方式即调用此参数）
.\.venv\Scripts\python.exe windows_app.py --launch-antigravity

# 强制启用管理员密码登录（关闭本地免登录）
.\.venv\Scripts\python.exe windows_app.py --require-login

# 注册 / 取消当前用户开机自启动（无需管理员权限）
.\.venv\Scripts\python.exe windows_app.py --install-autostart
.\.venv\Scripts\python.exe windows_app.py --uninstall-autostart
```

### 数据目录与跨平台档案互通

- Windows 默认私有数据目录：`%APPDATA%\AntigravitySuite`（可通过环境变量 `ANTIGRAVITY_SUITE_DATA` 覆盖）。
- 导出格式（`.tar.gz` / CPA / Sub2API）只包含标准 OAuth JSON，不含 Windows DPAPI 本机加密状态，可与 Linux VPS 版 **100% 互相导入导出**。
