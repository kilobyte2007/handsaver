"""Windows auto-start registration (HKCU Run key). Safe no-op elsewhere."""
import os
import sys

from .config import is_windows

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "CoinPokerHandSaver"


def _launch_command():
    exe = sys.executable
    if getattr(sys, "frozen", False):
        return '"{}" run --hidden'.format(exe)
    # Running from source: launch pythonw if available (no console window).
    candidate = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(candidate):
        return '"{}" "{}" run --hidden'.format(
            candidate, os.path.abspath(sys.argv[0]))
    return '"{}" "{}" run --hidden'.format(exe, os.path.abspath(sys.argv[0]))


def install():
    if not is_windows():
        return False, "Auto-start is only supported on Windows"
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, _launch_command())
        winreg.CloseKey(key)
        return True, "Auto-start installed: {}".format(_launch_command())
    except Exception as e:
        return False, "Failed to install auto-start: {}".format(e)


def uninstall():
    if not is_windows():
        return False, "Auto-start is only supported on Windows"
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE)
        winreg.DeleteValue(key, VALUE_NAME)
        winreg.CloseKey(key)
        return True, "Auto-start removed"
    except FileNotFoundError:
        return True, "Auto-start was not installed"
    except Exception as e:
        return False, "Failed to remove auto-start: {}".format(e)


def status():
    if not is_windows():
        return None
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ)
        value, _ = winreg.QueryValueEx(key, VALUE_NAME)
        winreg.CloseKey(key)
        return value
    except FileNotFoundError:
        return None
    except Exception:
        return None
