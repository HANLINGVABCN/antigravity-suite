"""Native embedded WebView2 single-window desktop container for Antigravity Suite.

Uses Windows' built-in Microsoft Edge WebView2 runtime via pywebview so the Control Center
runs strictly inside AntigravitySuite.exe itself:
  - Never launches msedge.exe or creates any browser user profile
  - Enforces a single reusable window (rapid/double tray clicks never pop up duplicates)
  - Clicking window close (X) hides to the system tray; tray Quit destroys the window cleanly
"""
import logging
import os
import threading
import time
from pathlib import Path

from platform_support.fs import ensure_private_dir
from platform_support.win32 import IS_WINDOWS, focus_hwnd, focus_process_window

WINDOW_TITLE = 'Antigravity 控制管理中心'


def webview_available():
    """Return True if pywebview (and pythonnet on Windows) can be imported cleanly."""
    try:
        import webview  # noqa: F401
        if IS_WINDOWS:
            import clr  # noqa: F401
        return True
    except Exception:
        return False


def verify_webview_bundle():
    """Verify pywebview & WebView2 runtime bindings are present (safe for headless CI smoke tests)."""
    import webview
    info = {'webview_version': getattr(webview, '__version__', 'unknown')}
    if IS_WINDOWS:
        import clr  # noqa: F401
        from webview.platforms import edgechromium, winforms  # noqa: F401
        webview_dir = Path(webview.__file__).resolve().parent
        dlls = [p.name for p in webview_dir.rglob('*.dll')]
        info['dll_count'] = len(dlls)
        info['has_webview2_dll'] = any('webview2' in name.lower() for name in dlls)
    return info


def _extract_hwnd(window):
    hwnd = getattr(window, 'handle', None)
    if hwnd:
        return int(hwnd)
    native = getattr(window, 'native', None)
    if native is not None and hasattr(native, 'Handle'):
        for method in ('ToInt64', 'ToInt32'):
            fn = getattr(native.Handle, method, None)
            if callable(fn):
                try:
                    return int(fn())
                except Exception:
                    pass
    try:
        from webview.platforms.winforms import BrowserView
        form = BrowserView.instances.get(getattr(window, 'uid', None))
        if form is not None and hasattr(form, 'Handle'):
            return int(form.Handle.ToInt64())
    except Exception:
        pass
    return None


def _raise_window_foreground(window):
    hwnd = _extract_hwnd(window)
    if hwnd and focus_hwnd(hwnd):
        return True
    return focus_process_window(os.getpid())


class PortalWindowController:
    """Owns the single embedded WebView2 desktop window and binds its lifecycle to the app."""

    def __init__(self, base_url, data_dir, start_hidden=False, on_ready=None):
        self.base_url = str(base_url).rstrip('/')
        self.portal_url = self.base_url + '/?portal=1'
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.storage_dir = self.data_dir / 'webview2-data'
        self.start_hidden = bool(start_hidden)
        self.on_ready = on_ready

        self._lock = threading.RLock()
        self._started = threading.Event()
        self._quitting = False
        self._window = None
        self._current_path = '/?portal=1'
        self._last_show_at = 0.0
        self._pending_show = None

    def normalize_path(self, path=None):
        if not path:
            return None
        text = str(path).strip()
        if not text.startswith('/'):
            return None
        return text

    def target_url(self, path=None):
        norm = self.normalize_path(path)
        return self.base_url + (norm if norm is not None else '/?portal=1')

    def handle_action(self, action, path=None):
        if action == 'show':
            return self.show(path=path)
        if action == 'hide':
            return self.hide()
        return False

    def show(self, path=None):
        """Show and focus the single window; coalesces rapid double-clicks cleanly."""
        norm_path = self.normalize_path(path)
        with self._lock:
            if self._quitting:
                return False
            now = time.monotonic()
            # Coalesce duplicate left-clicks (e.g. double-clicking pystray icon) when path is unchanged.
            if (now - self._last_show_at) < 0.35 and (norm_path is None or norm_path == self._current_path):
                if self._window is not None and self._started.is_set():
                    _raise_window_foreground(self._window)
                return True
            self._last_show_at = now

            if not self._started.is_set() or self._window is None:
                self._pending_show = norm_path or self._current_path
                return True

            window = self._window
            should_navigate = norm_path is not None and norm_path != self._current_path
            if norm_path is not None:
                self._current_path = norm_path

        try:
            current_url = None
            try:
                current_url = window.get_current_url()
            except Exception:
                current_url = None
            target = self.target_url(norm_path) if norm_path is not None else None
            if target is not None and current_url != target:
                window.load_url(target)
            window.show()
            try:
                window.restore()
            except Exception:
                pass
            if not _raise_window_foreground(window):
                try:
                    window.on_top = True
                    window.on_top = False
                except Exception:
                    pass
            return True
        except Exception as exc:
            logging.warning('唤起原生控制管理窗口失败：%s', exc)
            return False

    def hide(self):
        with self._lock:
            window = self._window
            if not window or not self._started.is_set():
                return False
        try:
            window.hide()
            return True
        except Exception as exc:
            logging.warning('隐藏原生控制管理窗口失败：%s', exc)
            return False

    def quit(self):
        """Destroy the native WebView2 window so webview.start() exits cleanly."""
        with self._lock:
            if self._quitting:
                return
            self._quitting = True
            window = self._window
            started = self._started.is_set()
        if window is not None and started:
            try:
                window.destroy()
            except Exception as exc:
                logging.warning('关闭原生控制管理窗口失败：%s', exc)

    def _on_closing(self):
        with self._lock:
            if self._quitting:
                return True
            window = self._window
        if window is not None:
            try:
                window.hide()
            except Exception:
                pass
        return False

    def _on_started(self):
        self._started.set()
        if callable(self.on_ready):
            try:
                self.on_ready()
            except Exception as exc:
                logging.warning('原生窗口就绪回调异常：%s', exc)
        with self._lock:
            quitting = self._quitting
            pending = self._pending_show
            self._pending_show = None
            window = self._window
        if quitting:
            if window is not None:
                try:
                    window.destroy()
                except Exception:
                    pass
            return
        if pending is not None:
            self.show(path=pending)
        elif not self.start_hidden and window is not None:
            _raise_window_foreground(window)

    def run(self):
        """Start the WinForms + Edge WebView2 GUI loop on the main thread (blocks until quit())."""
        import webview

        ensure_private_dir(self.storage_dir, mode=0o700)
        webview.settings['ALLOW_DOWNLOADS'] = True
        webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = True

        window = webview.create_window(
            title=WINDOW_TITLE,
            url=self.portal_url,
            width=1240,
            height=820,
            min_size=(900, 620),
            resizable=True,
            hidden=self.start_hidden,
            background_color='#0b0f19',
        )
        window.events.closing += self._on_closing
        with self._lock:
            self._window = window

        start_kwargs = dict(
            debug=False,
            private_mode=False,
            storage_path=str(self.storage_dir),
        )
        if IS_WINDOWS:
            start_kwargs['gui'] = 'edgechromium'
        webview.start(self._on_started, **start_kwargs)
