"""Close a CoinPoker table window the way clicking its X does (Windows only).

Each table is its own process: ...\\CoinPoker Game\\CoinPoker.exe. We look for
visible top-level windows owned by such processes and send WM_CLOSE to the
one whose title names the table, so the client shuts it down cleanly (it
logs "Game table exited" like a manual close).
"""
import os
import re

TABLE_EXE_HINT = "coinpoker game"   # folder of the per-table Unity exe
WM_CLOSE = 0x0010
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def table_id(room):
    """The trailing table number of a room name ('... (A) 1945708')."""
    m = re.search(r"(\d{5,})\s*$", room or "")
    return m.group(1) if m else None


def match_window(room, windows):
    """Pick the window for `room` from [(hwnd, title)]; None if unsure."""
    tid = table_id(room)
    exact = [w for w in windows if room and room in w[1]]
    if len(exact) == 1:
        return exact[0]
    by_id = [w for w in windows if tid and tid in w[1]]
    if len(by_id) == 1:
        return by_id[0]
    return None  # zero or ambiguous: never close the wrong table


def table_windows():
    """[(hwnd, title)] of visible windows belonging to table processes."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    found = []
    exe_cache = {}

    def exe_of(pid):
        if pid in exe_cache:
            return exe_cache[pid]
        path = ""
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if h:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                path = buf.value
            kernel32.CloseHandle(h)
        exe_cache[pid] = path
        return path

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def on_window(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if TABLE_EXE_HINT in exe_of(pid.value).lower():
            found.append((hwnd, title))
        return True

    user32.EnumWindows(on_window, 0)
    return found


def close_table(room, logger=None):
    """Send WM_CLOSE to the table's window. Returns True if one was found."""
    if os.name != "nt":
        return False
    windows = table_windows()
    hit = match_window(room, windows)
    if hit is None:
        if logger:
            logger.warning("could not find the window for %s; table windows: %s",
                           room, [t for _, t in windows] or "none")
        return False
    import ctypes
    ctypes.windll.user32.PostMessageW(hit[0], WM_CLOSE, 0, 0)
    if logger:
        logger.info("closed dead table window %r", hit[1])
    return True
