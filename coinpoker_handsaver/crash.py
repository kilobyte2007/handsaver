"""Crash reports and automatic restart.

Worker threads are already restarted by the supervisor; this covers what is
left: an exception that escapes a thread (logged with its traceback instead
of vanishing) and one that takes down the main thread (reported, then the
app relaunches itself, rate-limited so a crash loop can't spin forever).
"""
import json
import os
import platform
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

MAX_RESTARTS_PER_HOUR = 3
KEEP_REPORTS = 10


def _crash_dir():
    from .config import app_dir
    return app_dir() / "crashes"


def write_report(exc_type, exc, tb, context=""):
    """Write a crash report file; returns its path (or None)."""
    from . import __version__
    try:
        folder = _crash_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "crash-{}.txt".format(time.strftime("%Y%m%d-%H%M%S"))
        with open(path, "w", encoding="utf-8") as f:
            f.write("CoinPoker Hand Saver {} crash report\n".format(__version__))
            f.write("time: {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S")))
            f.write("platform: {} / Python {}\n".format(platform.platform(),
                                                       platform.python_version()))
            if context:
                f.write("context: {}\n".format(context))
            f.write("\n")
            f.write("".join(traceback.format_exception(exc_type, exc, tb)))
        reports = sorted(folder.glob("crash-*.txt"))
        for old in reports[:-KEEP_REPORTS]:
            try:
                old.unlink()
            except OSError:
                pass
        return path
    except Exception:
        return None


def install_hooks(logger):
    """Log (and report) exceptions that escape threads or the main loop."""
    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        name = args.thread.name if args.thread else "?"
        logger.error("unhandled error in thread %s", name,
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        write_report(args.exc_type, args.exc_value, args.exc_traceback,
                     "thread " + name)

    def main_hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return sys.__excepthook__(exc_type, exc, tb)
        logger.critical("unhandled error", exc_info=(exc_type, exc, tb))
        write_report(exc_type, exc, tb, "main")

    threading.excepthook = thread_hook
    sys.excepthook = main_hook


def _history_file():
    from .config import app_dir
    return app_dir() / "restarts.json"


def can_restart(now=None, history_file=None):
    """Rate limit: True if fewer than MAX_RESTARTS_PER_HOUR in the last hour."""
    now = now or time.time()
    path = Path(history_file) if history_file else _history_file()
    try:
        stamps = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stamps = []
    stamps = [t for t in stamps if isinstance(t, (int, float)) and now - t < 3600]
    if len(stamps) >= MAX_RESTARTS_PER_HOUR:
        return False
    stamps.append(now)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stamps), encoding="utf-8")
    except OSError:
        pass
    return True


def relaunch_command(argv):
    """Command line that starts this app again with `argv` (sans program)."""
    args = [a for a in argv if a != "--restarted"]
    if getattr(sys, "frozen", False):
        return [sys.executable, "--restarted"] + args
    main_py = Path(__file__).resolve().parent.parent / "main.py"
    exe = sys.executable
    pythonw = Path(exe).with_name("pythonw.exe")
    if os.name == "nt" and pythonw.exists():
        exe = str(pythonw)
    return [exe, str(main_py), "--restarted"] + args


def relaunch(argv, logger):
    cmd = relaunch_command(argv)
    env = dict(os.environ)
    # A PyInstaller one-file exe must not reuse this (dying) process's
    # unpacked temp folder.
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    kwargs = {"env": env, "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_GROUP
    try:
        subprocess.Popen(cmd, **kwargs)
        logger.warning("restarting after crash: %s", " ".join(cmd))
        return True
    except Exception as e:
        logger.error("could not restart: %s", e)
        return False
