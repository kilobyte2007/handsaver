"""Close a CoinPoker table the way clicking its X does (Windows only).

Every table is its own process, launched as
  ...\\CoinPoker Game\\CoinPoker.exe "roomName=<room>" ... -logFile ...\\table_<id>.log
All table windows are titled just "CoinPoker", so we find the process by
its command line, post WM_CLOSE to its windows (the client then logs
"Game table exited" like a manual close) and, if it is still running a few
seconds later, end the process.
"""
import json
import os
import re
import subprocess
import threading

TABLE_EXE_HINT = "coinpoker game"   # folder of the per-table Unity exe
WM_CLOSE = 0x0010
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
CLOSE_GRACE_SECONDS = 10

_PS = ("Get-CimInstance Win32_Process -Filter \"Name='CoinPoker.exe'\" | "
       "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
_ROOM_ARG = re.compile(r'roomName=([^"]+?)"')


def table_id(room):
    """The trailing table number of a room name ('... (A) 1945708')."""
    m = re.search(r"(\d{5,})\s*$", room or "")
    return m.group(1) if m else None


def match_process(room, procs):
    """Pick the pid for `room` from [(pid, command_line)]; None if unsure."""
    tables = [(pid, cmd) for pid, cmd in procs
              if cmd and TABLE_EXE_HINT in cmd.lower()]
    exact = [pid for pid, cmd in tables
             if any(r.strip() == room for r in _ROOM_ARG.findall(cmd))]
    if len(exact) == 1:
        return exact[0]
    tid = table_id(room)
    by_log = [pid for pid, cmd in tables
              if tid and "table_{}.log".format(tid) in cmd]
    if len(exact) == 0 and len(by_log) == 1:
        return by_log[0]
    return None  # none or ambiguous: never close the wrong table


def table_processes():
    """[(pid, command_line)] of running CoinPoker.exe processes."""
    if os.name != "nt":
        return []
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    if not out:
        return []
    data = json.loads(out)
    if isinstance(data, dict):
        data = [data]
    return [(int(p["ProcessId"]), p.get("CommandLine") or "") for p in data]


def _windows_of(pid):
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def on_window(hwnd, _lparam):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(on_window, 0)
    return found


def _close_pid(pid, room, logger):
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    for hwnd in _windows_of(pid):
        ctypes.windll.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    h = kernel32.OpenProcess(SYNCHRONIZE | PROCESS_TERMINATE, False, pid)
    if not h:
        return
    try:
        # WAIT_TIMEOUT (0x102): still running after the polite close.
        if kernel32.WaitForSingleObject(h, CLOSE_GRACE_SECONDS * 1000) == 0x102:
            kernel32.TerminateProcess(h, 0)
            if logger:
                logger.info("table %s did not close; ended its process", room)
    finally:
        kernel32.CloseHandle(h)


def close_table(room, logger=None):
    """Close the table's process. Returns True if it was found."""
    if os.name != "nt":
        return False
    procs = table_processes()
    pid = match_process(room, procs)
    if pid is None:
        if logger:
            logger.warning("could not find the process for table %s "
                           "(%d CoinPoker processes running)", room, len(procs))
        return False
    if logger:
        logger.info("closing dead table %s (pid %d)", room, pid)
    threading.Thread(target=_close_pid, args=(pid, room, logger),
                     daemon=True, name="close-table").start()
    return True
