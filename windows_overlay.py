"""Native Windows floating pill & quick-switcher overlay (zero modification to app.asar)."""
import json
import logging
import threading
import time
import urllib.request
from pathlib import Path

from config import atomic_json
from platform_support.win32 import is_pid_running, open_in_default_browser

BG_DARK = '#0f172a'
BG_CARD = '#1e293b'
BG_HOVER = '#273549'
BORDER_ACCENT = '#38bdf8'
BORDER_SUBTLE = '#334155'
TEXT_MAIN = '#f1f5f9'
TEXT_SUB = '#94a3b8'
GREEN = '#34d399'
AMBER = '#fbbf24'
BLUE = '#38bdf8'
RED = '#f87171'


def truncate_label(text, limit=14):
    text = str(text or '').strip()
    if len(text) <= limit:
        return text
    return text[:limit - 1] + '…'


def load_overlay_prefs(data_dir):
    path = Path(data_dir) / 'overlay-prefs.json'
    defaults = dict(x=None, y=None, only_when_running=False)
    if not path.is_file():
        return defaults
    try:
        saved = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(saved, dict):
            defaults.update({k: saved[k] for k in defaults if k in saved})
    except (OSError, ValueError):
        pass
    return defaults


def save_overlay_prefs(data_dir, prefs):
    try:
        atomic_json(Path(data_dir) / 'overlay-prefs.json', prefs)
    except OSError:
        pass


def _overlay_api(url, method='GET', payload=None, timeout=1.5):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    headers = {'Content-Type': 'application/json'} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read(1024 * 1024).decode('utf-8'))


class FloatingOverlay:
    """Borderless topmost Tk floating pill + expandable account switcher."""

    def __init__(self, server_thread, cfg, portal_url, api_base_url=None, parent_pid=None, on_open_window=None):
        self.server_thread = server_thread
        self.cfg = cfg
        self.portal_url = portal_url
        self.base_url = (api_base_url or portal_url.split('/?', 1)[0]).rstrip('/')
        self.parent_pid = int(parent_pid) if parent_pid else None
        self.on_open_window = on_open_window
        self.data_dir = Path(cfg['data_dir'])
        self.prefs = load_overlay_prefs(self.data_dir)

        self._stop_requested = threading.Event()
        self._visible_requested = bool(cfg.get('overlay_enabled', True))
        self._expanded = False
        self._drag_origin = None
        self._dragged = False
        self._last_render_key = None
        self._remote_snap = None
        self._remote_lock = threading.Lock()
        self._poll_thread = None

        self.root = None
        self.pill_frame = None
        self.panel_frame = None
        self.dot_label = None
        self.title_label = None
        self.arrow_label = None
        self.panel_subtitle = None
        self.list_container = None
        self.toggle_engine_btn = None
        self.only_running_var = None

    def request_close(self):
        self._stop_requested.set()

    def set_enabled(self, enabled):
        self._visible_requested = bool(enabled)

    def is_enabled(self):
        return self._visible_requested

    def _start_remote_poller(self):
        if self.server_thread is not None or self._poll_thread is not None:
            return
        def _loop():
            consecutive_failures = 0
            while not self._stop_requested.is_set():
                if self.parent_pid and not is_pid_running(self.parent_pid):
                    self._stop_requested.set()
                    return
                try:
                    code, data = _overlay_api(self.base_url + '/__suite/api/status', timeout=1.5)
                    if code == 200 and isinstance(data, dict):
                        consecutive_failures = 0
                        profiles = [
                            p for p in (data.get('profiles') or [])
                            if not p.get('internal_runtime') and p.get('kind') != 'existing'
                        ]
                        active_prof = data.get('active_profile')
                        proxy = data.get('active_proxy')
                        snap = dict(
                            active_id=data.get('active_profile_id'),
                            active_profile=active_prof,
                            profiles=profiles,
                            running=bool(data.get('engine_running')),
                            ready=bool(data.get('antigravity_ready')),
                            busy=bool(data.get('busy')),
                            starting_id=data.get('starting_profile_id'),
                            proxy_name=proxy.get('name') if isinstance(proxy, dict) else None,
                            last_error=data.get('last_error') or '',
                        )
                        with self._remote_lock:
                            self._remote_snap = snap
                    else:
                        consecutive_failures += 1
                except Exception:
                    consecutive_failures += 1
                if consecutive_failures >= 5:
                    self._stop_requested.set()
                    return
                self._stop_requested.wait(0.8)

        self._poll_thread = threading.Thread(target=_loop, name='ag-overlay-poll', daemon=True)
        self._poll_thread.start()

    def _snapshot(self):
        if self.server_thread is None:
            with self._remote_lock:
                return dict(self._remote_snap) if self._remote_snap else None
        st = self.server_thread.state
        if not st:
            return None
        try:
            active_id = st.active
            profiles = [
                p for p in st.profiles.list_profiles()
                if not p.get('internal_runtime') and p.get('kind') != 'existing'
            ]
            active_profile = next((p for p in profiles if p['id'] == active_id), None)
            proc = st.supervisor.process
            running = bool(proc and proc.poll() is None)
            ready = bool(running and st.supervisor.active_port and not st.busy and not st.starting_profile_id)
            starting_id = st.starting_profile_id
            proxy = st.proxies.get_proxy(active_profile['proxy_id']) if active_profile and active_profile.get('proxy_id') else None
            return dict(
                active_id=active_id,
                active_profile=active_profile,
                profiles=profiles,
                running=running,
                ready=ready,
                busy=bool(st.busy),
                starting_id=starting_id,
                proxy_name=proxy['name'] if proxy else None,
                last_error=st.last_error or '',
            )
        except Exception:
            return None

    def _open_window(self, path='/?portal=1'):
        if callable(self.on_open_window):
            try:
                if self.on_open_window(path):
                    return
            except Exception as exc:
                logging.warning('悬浮窗唤起主窗口失败：%s', exc)
        def _req():
            try:
                _, res = _overlay_api(
                    self.base_url + '/__suite/api/system/window',
                    method='POST',
                    payload={'action': 'show', 'path': path},
                    timeout=2.0,
                )
                if res.get('handled'):
                    return
            except Exception:
                pass
            open_in_default_browser(self.base_url + path)
        threading.Thread(target=_req, daemon=True).start()

    def _focus_antigravity(self):
        """Bring the running native Windows Antigravity window to the foreground (never open web proxy)."""
        self._collapse()
        if self.server_thread is None:
            def _req():
                try:
                    _overlay_api(
                        self.base_url + '/__suite/api/system/focus',
                        method='POST',
                        payload={},
                        timeout=3.0,
                    )
                except Exception as exc:
                    logging.warning('悬浮窗唤起官方反重力窗口失败：%s', exc)
            threading.Thread(target=_req, daemon=True).start()
            return
        st = self.server_thread.state
        if not st:
            return
        proc = st.supervisor.process
        if proc and proc.poll() is None and getattr(proc, 'pid', None):
            from platform_support.win32 import focus_process_window
            threading.Thread(target=focus_process_window, args=(proc.pid,), daemon=True).start()

    def _confirm_third_party_on_switch(self, tp):
        if not isinstance(tp, dict) or not tp.get('active'):
            return False, True
        from tkinter import messagebox
        lines = [
            '检测到当前 Antigravity 启用了外部第三方中转模型配置。',
        ]
        if tp.get('url'):
            lines.append('中转地址：' + str(tp['url']))
        lines.append('如果不退出，切换官方账号后仍会继续使用第三方模型。')
        lines.append('选择“是”会先备份到：' + str(tp.get('backup_dir') or '') + '，再退出第三方配置并切换启动。')
        lines.append('选择“否”将保留第三方配置继续切换；选择“取消”放弃本次切换。')
        choice = messagebox.askyesnocancel('检测到第三方中转配置', '\n'.join(lines), parent=self.root)
        if choice is None:
            return False, False
        return bool(choice), True

    def _dispatch_switch(self, profile_id):
        tp = None
        if self.server_thread is None:
            try:
                st = _overlay_api(self.base_url + '/__suite/api/status', method='GET', timeout=2.0)
                if isinstance(st, dict):
                    tp = st.get('third_party_config')
            except Exception:
                tp = None
            clear_tp, proceed = self._confirm_third_party_on_switch(tp)
            if not proceed:
                return
            def _req():
                try:
                    _overlay_api(
                        self.base_url + '/__suite/api/profiles/switch',
                        method='POST',
                        payload={'profile_id': profile_id, 'clear_third_party_config': clear_tp},
                        timeout=3.0,
                    )
                except Exception as exc:
                    logging.warning('悬浮窗切号失败：%s', exc)
            threading.Thread(target=_req, daemon=True).start()
            return
        st = self.server_thread.state
        if not st:
            return
        try:
            tp = st.third_party_status(profile_id)
        except Exception:
            tp = None
        clear_tp, proceed = self._confirm_third_party_on_switch(tp)
        if not proceed:
            return
        def _go():
            try:
                st.request_start(profile_id, clear_third_party_config=clear_tp)
            except Exception as exc:
                logging.warning('悬浮窗切号失败：%s', exc)
        self.server_thread.call_soon(_go)

    def _dispatch_toggle_engine(self):
        snap = self._snapshot()
        if self.server_thread is None:
            endpoint = '/__suite/api/system/stop' if (snap and snap['running']) else '/__suite/api/system/start'
            def _req():
                try:
                    _overlay_api(self.base_url + endpoint, method='POST', payload={}, timeout=4.0)
                except Exception as exc:
                    logging.warning('悬浮窗切换引擎失败：%s', exc)
            threading.Thread(target=_req, daemon=True).start()
            return
        st = self.server_thread.state
        if not st:
            return
        if snap and snap['running']:
            async def _stop():
                async with st.lock:
                    await st.stop_and_save()
                    st.cfg['engine_stopped'] = True
                    st.persist()
            self.server_thread.submit(_stop())
        else:
            def _start():
                try:
                    target = st.active or st.cfg.get('default_profile_id')
                    if target:
                        st.request_start(target)
                    else:
                        st.request_open_login()
                except Exception as exc:
                    logging.warning('悬浮窗启动反重力失败：%s', exc)
            self.server_thread.call_soon(_start)

    def _toggle_expanded(self):
        self._expanded = not self._expanded
        self._apply_layout()
        self._last_render_key = None
        self._refresh_ui()

    def _collapse(self):
        if self._expanded:
            self._expanded = False
            self._apply_layout()

    def _apply_layout(self):
        if not self.root:
            return
        if self._expanded:
            self.panel_frame.pack(fill='both', expand=True)
            self.arrow_label.config(text='▴')
        else:
            self.panel_frame.pack_forget()
            self.arrow_label.config(text='▾')
        self.root.update_idletasks()
        self._clamp_to_screen()

    def _clamp_to_screen(self):
        if not self.root:
            return
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w = max(self.root.winfo_reqwidth(), 184)
        h = max(self.root.winfo_reqheight(), 36)
        x = self.prefs.get('x')
        y = self.prefs.get('y')
        if x is None or y is None:
            x = sw - w - 24
            y = 72
        x = max(8, min(int(x), max(8, sw - w - 8)))
        y = max(8, min(int(y), max(8, sh - h - 48)))
        self.root.geometry(f'+{x}+{y}')

    def _on_press(self, event):
        self._drag_origin = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())
        self._dragged = False

    def _on_drag(self, event):
        if not self._drag_origin:
            return
        ox, oy, wx, wy = self._drag_origin
        dx = event.x_root - ox
        dy = event.y_root - oy
        if abs(dx) > 4 or abs(dy) > 4:
            self._dragged = True
        if self._dragged:
            self.root.geometry(f'+{wx + dx}+{wy + dy}')

    def _on_release(self, _event):
        if self._dragged:
            self.prefs['x'] = self.root.winfo_x()
            self.prefs['y'] = self.root.winfo_y()
            save_overlay_prefs(self.data_dir, self.prefs)
        else:
            self._toggle_expanded()
        self._drag_origin = None
        self._dragged = False

    def _on_only_running_toggle(self):
        self.prefs['only_when_running'] = bool(self.only_running_var.get())
        save_overlay_prefs(self.data_dir, self.prefs)

    def _refresh_ui(self):
        if self._stop_requested.is_set():
            self.root.quit()
            return

        snap = self._snapshot()
        if snap:
            should_show = self._visible_requested and (
                not self.prefs.get('only_when_running') or snap['running'] or bool(snap['starting_id'])
            )
            if should_show:
                if self.root.state() == 'withdrawn':
                    self.root.deiconify()
                    self.root.attributes('-topmost', True)
                    self._clamp_to_screen()
            else:
                if self.root.state() != 'withdrawn':
                    self._expanded = False
                    self.panel_frame.pack_forget()
                    self.root.withdraw()

            # Update pill header
            if snap['starting_id'] or snap['busy']:
                dot_color = BLUE
                pill_text = '切换启动中…'
            elif snap['ready']:
                dot_color = GREEN
                pill_text = truncate_label(snap['active_profile']['name'] if snap['active_profile'] else '运行中')
            elif snap['active_profile']:
                dot_color = AMBER
                pill_text = truncate_label(snap['active_profile']['name'])
            else:
                dot_color = TEXT_SUB
                pill_text = '未选账号'

            self.dot_label.config(fg=dot_color)
            self.title_label.config(text=pill_text)

            if self._expanded:
                render_key = (
                    snap['active_id'],
                    snap['running'],
                    snap['ready'],
                    snap['busy'],
                    snap['starting_id'],
                    snap['proxy_name'],
                    tuple((p['id'], p['name'], p.get('email', ''), p.get('proxy_id', '')) for p in snap['profiles']),
                )
                if render_key != self._last_render_key:
                    self._last_render_key = render_key
                    self._render_panel(snap)

        self.root.after(700, self._refresh_ui)

    def _render_panel(self, snap):
        import tkinter as tk

        proxy_text = f"🛡️ {snap['proxy_name']}" if snap['proxy_name'] else '🌐 本机直连 / TUN'
        state_text = '运行中' if snap['ready'] else ('启动中…' if snap['starting_id'] else '已停止')
        self.panel_subtitle.config(text=f'{state_text} · {proxy_text}')

        for child in self.list_container.winfo_children():
            child.destroy()

        if not snap['profiles']:
            tk.Label(
                self.list_container, text='暂无账号配置，请打开管理大厅添加',
                bg=BG_DARK, fg=TEXT_SUB, font=('Microsoft YaHei UI', 9), pady=10,
            ).pack(fill='x')
        else:
            for p in snap['profiles'][:10]:
                pid = p['id']
                is_cur = snap['active_id'] == pid
                is_starting = snap['starting_id'] == pid
                is_ready = is_cur and snap['ready'] and not is_starting

                row = tk.Frame(
                    self.list_container, bg=BG_CARD,
                    highlightbackground=BORDER_ACCENT if is_cur else BORDER_SUBTLE,
                    highlightthickness=1, padx=8, pady=6,
                )
                row.pack(fill='x', pady=3)

                left = tk.Frame(row, bg=BG_CARD)
                left.pack(side='left', fill='x', expand=True)

                name_line = truncate_label(p['name'], 16)
                if is_ready:
                    name_line += '  ●'
                elif is_cur:
                    name_line += '  (已选)'
                tk.Label(
                    left, text=name_line, bg=BG_CARD,
                    fg=GREEN if is_ready else (BLUE if is_cur else TEXT_MAIN),
                    font=('Microsoft YaHei UI', 9, 'bold'), anchor='w',
                ).pack(fill='x')

                email = p.get('email') or '未登录'
                tk.Label(
                    left, text=truncate_label(email, 26), bg=BG_CARD, fg=TEXT_SUB,
                    font=('Microsoft YaHei UI', 8), anchor='w',
                ).pack(fill='x')

                if is_ready:
                    tk.Button(
                        row, text='进入', width=5, relief='flat', bd=0,
                        bg='#10b981', fg='#042016', activebackground='#34d399', activeforeground='#042016',
                        font=('Microsoft YaHei UI', 8, 'bold'), cursor='hand2',
                        command=self._focus_antigravity,
                    ).pack(side='right', padx=(4, 0))
                    tk.Button(
                        row, text='运行中', width=6, relief='flat', bd=0,
                        bg='#065f46', fg='#a7f3d0', disabledforeground='#a7f3d0',
                        font=('Microsoft YaHei UI', 8, 'bold'), cursor='arrow', state='disabled',
                    ).pack(side='right', padx=(6, 0))
                else:
                    if is_starting:
                        btn_text, btn_bg, btn_fg, enabled = '启动中', BG_HOVER, TEXT_SUB, False
                    elif is_cur:
                        btn_text, btn_bg, btn_fg, enabled = '启动', '#0284c7', '#ffffff', not snap['starting_id']
                    else:
                        btn_text, btn_bg, btn_fg, enabled = '切换', '#2563eb', '#ffffff', not snap['starting_id']

                    btn = tk.Button(
                        row, text=btn_text, width=6, relief='flat', bd=0,
                        bg=btn_bg, fg=btn_fg, activebackground='#0369a1', activeforeground='#ffffff',
                        disabledforeground=btn_fg,
                        font=('Microsoft YaHei UI', 8, 'bold'),
                        cursor='hand2' if enabled else 'arrow',
                        state='normal' if enabled else 'disabled',
                        command=lambda target=pid: self._dispatch_switch(target),
                    )
                    btn.pack(side='right', padx=(6, 0))

        self.toggle_engine_btn.config(
            text='停止反重力' if snap['running'] else '启动反重力',
            bg='#7f1d1d' if snap['running'] else '#0369a1',
        )
        self.root.update_idletasks()
        self._clamp_to_screen()

    def run(self):
        import tkinter as tk

        self.root = tk.Tk()
        self.root.title('Antigravity Suite 悬浮窗')
        self.root.overrideredirect(True)
        self.root.attributes('-topmost', True)
        try:
            self.root.attributes('-alpha', 0.95)
        except tk.TclError:
            pass
        self.root.configure(bg=BG_DARK)

        outer = tk.Frame(
            self.root, bg=BG_DARK,
            highlightbackground=BORDER_ACCENT, highlightthickness=1,
        )
        outer.pack(fill='both', expand=True)

        # Compact draggable pill header
        self.pill_frame = tk.Frame(outer, bg=BG_DARK, padx=10, pady=6, cursor='fleur')
        self.pill_frame.pack(fill='x')

        self.dot_label = tk.Label(self.pill_frame, text='●', bg=BG_DARK, fg=AMBER, font=('Segoe UI', 10))
        self.dot_label.pack(side='left')

        self.title_label = tk.Label(
            self.pill_frame, text='Antigravity', bg=BG_DARK, fg=TEXT_MAIN,
            font=('Microsoft YaHei UI', 9, 'bold'), padx=6,
        )
        self.title_label.pack(side='left', fill='x', expand=True)

        self.arrow_label = tk.Label(self.pill_frame, text='▾', bg=BG_DARK, fg=TEXT_SUB, font=('Segoe UI', 10))
        self.arrow_label.pack(side='right')

        for widget in (self.pill_frame, self.dot_label, self.title_label, self.arrow_label):
            widget.bind('<ButtonPress-1>', self._on_press)
            widget.bind('<B1-Motion>', self._on_drag)
            widget.bind('<ButtonRelease-1>', self._on_release)

        # Expandable switcher panel
        self.panel_frame = tk.Frame(outer, bg=BG_DARK, padx=10, pady=8, width=300)

        top_bar = tk.Frame(self.panel_frame, bg=BG_DARK)
        top_bar.pack(fill='x', pady=(0, 6))
        self.panel_subtitle = tk.Label(top_bar, text='就绪', bg=BG_DARK, fg=TEXT_SUB, font=('Microsoft YaHei UI', 8), anchor='w')
        self.panel_subtitle.pack(side='left', fill='x', expand=True)
        tk.Button(
            top_bar, text='收起', relief='flat', bd=0, bg=BG_DARK, fg=TEXT_SUB,
            activebackground=BG_CARD, activeforeground=TEXT_MAIN,
            font=('Microsoft YaHei UI', 8), cursor='hand2', command=self._collapse,
        ).pack(side='right')

        self.list_container = tk.Frame(self.panel_frame, bg=BG_DARK)
        self.list_container.pack(fill='both', expand=True)

        footer = tk.Frame(self.panel_frame, bg=BG_DARK, pady=6)
        footer.pack(fill='x')

        self.toggle_engine_btn = tk.Button(
            footer, text='启动反重力', relief='flat', bd=0, bg='#0369a1', fg='#ffffff',
            font=('Microsoft YaHei UI', 8, 'bold'), padx=10, pady=4, cursor='hand2',
            command=self._dispatch_toggle_engine,
        )
        self.toggle_engine_btn.pack(side='left')

        tk.Button(
            footer, text='打开管理大厅', relief='flat', bd=0, bg=BG_CARD, fg=TEXT_MAIN,
            font=('Microsoft YaHei UI', 8), padx=10, pady=4, cursor='hand2',
            command=lambda: self._open_window('/?portal=1'),
        ).pack(side='right')

        self.only_running_var = tk.BooleanVar(value=bool(self.prefs.get('only_when_running', False)))
        tk.Checkbutton(
            self.panel_frame, text='仅在反重力运行时显示悬浮窗',
            variable=self.only_running_var, command=self._on_only_running_toggle,
            bg=BG_DARK, fg=TEXT_SUB, selectcolor=BG_CARD,
            activebackground=BG_DARK, activeforeground=TEXT_MAIN,
            font=('Microsoft YaHei UI', 8), anchor='w',
        ).pack(fill='x', pady=(2, 0))

        self.root.update_idletasks()
        self._clamp_to_screen()
        if not self._visible_requested:
            self.root.withdraw()

        self._start_remote_poller()
        self.root.after(200, self._refresh_ui)
        try:
            self.root.mainloop()
        finally:
            try:
                self.root.destroy()
            except Exception:
                pass
