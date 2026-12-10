"""Make sure only one copy of the app runs per user session.

Windows uses a named mutex (released by the OS when the process dies, even if
it is killed). Elsewhere an flock'd file in the app directory does the same.

Note: a PyInstaller --onefile exe always shows two processes in Task Manager
(the bootloader and the app it unpacks); that is one instance, not two.
"""
import os

MUTEX_NAME = "Local\\coinpoker-handsaver-single-instance"
ERROR_ALREADY_EXISTS = 183

_handle = None  # kept alive for the life of the process


def acquire(lock_dir=None, wait_seconds=0):
    """Return True if this is the only running instance.

    `wait_seconds` keeps retrying, e.g. while a crashed copy is exiting.
    """
    import time
    deadline = time.time() + wait_seconds
    while True:
        if _try_acquire(lock_dir):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.5)


def _try_acquire(lock_dir=None):
    global _handle
    if _handle is not None:
        return True
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return True  # can't tell; don't block startup
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
            return False
        _handle = handle
        return True

    import fcntl
    from pathlib import Path
    if lock_dir is None:
        from .config import app_dir
        lock_dir = app_dir()
    Path(lock_dir).mkdir(parents=True, exist_ok=True)
    f = open(Path(lock_dir) / "instance.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _handle = f
    return True


def notify_already_running():
    """Tell the user, since a --noconsole build has nowhere to print."""
    if os.name != "nt":
        return
    try:
        import ctypes
        MB_ICONINFORMATION, MB_TOPMOST = 0x40, 0x40000
        ctypes.windll.user32.MessageBoxW(
            None,
            "CoinPoker Hand Saver is already running.\n\n"
            "Look for its icon in the system tray (you may need to click the "
            "^ arrow to see hidden icons).",
            "CoinPoker Hand Saver", MB_ICONINFORMATION | MB_TOPMOST)
    except Exception:
        pass
