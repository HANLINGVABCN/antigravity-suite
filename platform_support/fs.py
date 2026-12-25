"""Safe filesystem primitives: symlink-resistant POSIX ownership and Windows lock-retry."""
import errno
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

IS_WINDOWS = sys.platform == 'win32'


def atomic_replace(src, dst, retries=8):
    """Replace dst with src; retry transiently on Windows file-lock contention."""
    src_str, dst_str = str(src), str(dst)
    if not IS_WINDOWS:
        os.replace(src_str, dst_str)
        return
    delay = 0.05
    for attempt in range(retries):
        try:
            os.replace(src_str, dst_str)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 1.6, 0.5)


def unlink_with_retry(path, retries=8):
    """Remove a file safely, retrying transient Windows sharing violations."""
    target = Path(path)
    if not IS_WINDOWS:
        target.unlink(missing_ok=True)
        return
    delay = 0.05
    for attempt in range(retries):
        try:
            target.unlink(missing_ok=True)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 1.6, 0.5)


def _gid_for(uid):
    import pwd
    return pwd.getpwuid(uid).pw_gid


def safe_chown_nofollow(path, uid, gid=None):
    """Change ownership without following symlinks (prevents root symlink escalation)."""
    if not hasattr(os, 'chown') or uid is None:
        return
    target = Path(path)
    if target.is_symlink():
        raise ValueError('目标路径不能是符号链接：' + str(target))
    if gid is None:
        gid = _gid_for(uid)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    if hasattr(os, 'O_CLOEXEC'):
        flags |= os.O_CLOEXEC
    try:
        fd = os.open(str(target), flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError('目标路径不能是符号链接：' + str(target)) from error
        raise
    try:
        os.fchown(fd, uid, gid)
    finally:
        os.close(fd)


def ensure_private_dir(path, mode=0o700):
    """Create a directory safely without triggering Windows Python 3.11.9+ protected DACL lockout."""
    target = Path(path)
    if IS_WINDOWS:
        # Python 3.11.9+/3.13+ interprets mode=0o700 on Windows as a protected DACL
        # (D:P granting only SYSTEM, Administrators, and OWNER RIGHTS), stripping inherited
        # per-user ACEs. If created while UAC-elevated (owner=Administrators), standard
        # user runs are permanently locked out with WinError 5 (Access is denied).
        target.mkdir(parents=True, exist_ok=True)
    else:
        target.mkdir(parents=True, exist_ok=True, mode=mode)
    return target


def safe_ensure_dir(path, mode=0o700, uid=None):
    """Ensure a real (non-symlink) directory exists and optionally set ownership safely."""
    target = Path(path)
    if target.is_symlink():
        raise ValueError('目录不能是符号链接：' + str(target))
    if target.exists() and not target.is_dir():
        raise ValueError('目标路径不是目录：' + str(target))
    created = not target.exists()
    ensure_private_dir(target, mode=mode)
    if target.is_symlink():
        raise ValueError('目录不能是符号链接：' + str(target))
    if uid is not None and hasattr(os, 'geteuid') and hasattr(os, 'fchown'):
        gid = _gid_for(uid)
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0)
        try:
            fd = os.open(str(target), flags)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise ValueError('目录不能是符号链接：' + str(target)) from error
            raise
        try:
            info = os.fstat(fd)
            if created or info.st_uid == os.geteuid():
                os.fchown(fd, uid, gid)
        finally:
            os.close(fd)
    return created


def safe_own_tree(path, uid):
    """Recursively chown a path tree without following symlinks."""
    if not hasattr(os, 'chown') or uid is None:
        return
    root = Path(path)
    if root.is_symlink():
        raise ValueError('目标路径不能是符号链接：' + str(root))
    gid = _gid_for(uid)
    items = [root] + list(root.rglob('*')) if root.is_dir() else [root]
    for item in items:
        if item.is_symlink():
            continue
        try:
            safe_chown_nofollow(item, uid, gid)
        except FileNotFoundError:
            continue


def open_log_nofollow(path, mode=0o600):
    """Open an append log file without following symlinks."""
    target = Path(path)
    if target.is_symlink():
        raise ValueError('日志路径不能是符号链接：' + str(target))
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        return os.open(str(target), flags, mode)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError('日志路径不能是符号链接：' + str(target)) from error
        raise


def atomic_write_bytes(path, value, mode=0o600, uid=None):
    """Write bytes atomically, setting permissions/ownership on the temp fd before replace."""
    target = Path(path)
    if target.is_symlink() or any(parent.is_symlink() for parent in target.parents):
        raise ValueError('目标文件路径不能经过符号链接')
    ensure_private_dir(target.parent, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix='.' + target.name + '.')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
            if hasattr(os, 'fchmod'):
                os.fchmod(stream.fileno(), mode)
            if uid is not None and hasattr(os, 'fchown') and hasattr(os, 'geteuid') and uid != os.geteuid():
                os.fchown(stream.fileno(), uid, _gid_for(uid))
        if not hasattr(os, 'fchmod'):
            os.chmod(tmp, mode)
        atomic_replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            unlink_with_retry(tmp)


def sqlite_ro_uri(path):
    """Build a cross-platform RFC 8089 file:// URI for read-only SQLite connections."""
    return Path(path).resolve().as_uri() + '?mode=ro'


def _owner_label(uid):
    try:
        import pwd
        return f'{pwd.getpwuid(uid).pw_name} (UID {uid})'
    except (ImportError, KeyError):
        return f'UID {uid}'


def root_binary_trust_issue(path, managed_dir=None):
    """When running as root on POSIX, return why a binary path is not root-trusted, or None if trusted."""
    if not hasattr(os, 'geteuid') or os.geteuid() != 0:
        return None
    try:
        resolved = Path(path).resolve()
        if not resolved.is_file():
            return '本体文件不存在或不是普通文件'
        stop_at = None
        if managed_dir is not None:
            managed = Path(managed_dir).resolve()
            if resolved.is_relative_to(managed):
                stop_at = managed
        current = resolved
        while True:
            info = current.stat()
            if info.st_uid != 0:
                return (
                    f'路径 {current} 属主为 {_owner_label(info.st_uid)}，非 root，'
                    f'已拒绝以特权身份验证（可执行 sudo chown root:root "{current}" 修复）'
                )
            if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                mode = oct(stat.S_IMODE(info.st_mode))[2:]
                return (
                    f'路径 {current} 权限包含组或其他用户可写位（{mode}），'
                    f'已拒绝以特权身份验证（可执行 sudo chmod go-w "{current}" 修复）'
                )
            if stop_at is not None and current == stop_at:
                break
            parent = current.parent
            if parent == current:
                break
            current = parent
        return None
    except OSError as error:
        return f'无法读取本体路径权限信息：{error}'


def is_trusted_root_binary(path, managed_dir=None):
    """When running as root on POSIX, ensure a discovered binary is not user-writable."""
    return root_binary_trust_issue(path, managed_dir=managed_dir) is None
