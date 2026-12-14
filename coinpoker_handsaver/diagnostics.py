"""One-click diagnostics bundle for troubleshooting.

Collects the app's own logs, crash reports, a redacted config and a status
snapshot into a zip. The API token is never included.
"""
import json
import os
import platform
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from . import __version__
from .config import app_dir

COINPOKER_LOG_TAIL_LINES = 3000

README = """CoinPoker Hand Saver diagnostics
================================
Created: {created}
Version: {version}

Contents
- handsaver.log*         the app's own log (rotating)
- crashes/               crash reports, if any
- config.json            settings, API token removed
- status.json            live status and health at the time of export
- coinpoker-main-tail.log  the last {tail} lines of CoinPoker's log
                         (table/hand events, incl. player names at those tables)
- coinpoker-screens/     a screenshot of each CoinPoker window and the
                         buttons on it (screens.json), if the client was
                         started by the Hand Saver (debug port open)
"""


def _tail(path, lines):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = min(size, lines * 400)
            f.seek(size - block)
            data = f.read().decode("utf-8", errors="replace")
        return "\n".join(data.splitlines()[-lines:]) + "\n"
    except OSError as e:
        return "could not read {}: {}\n".format(path, e)


def default_folder():
    desktop = Path.home() / "Desktop"
    return desktop if desktop.is_dir() else Path.home()


def build(supervisor=None, config=None, status=None, health=None, folder=None):
    """Write the zip and return its path."""
    config = config or (supervisor.config if supervisor else None)
    folder = Path(folder) if folder else default_folder()
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = folder / "coinpoker-handsaver-diagnostics-{}.zip".format(stamp)
    base = app_dir()

    if status is None and supervisor is not None:
        try:
            status = supervisor.status()
        except Exception as e:
            status = {"error": str(e)}

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", README.format(
            created=time.strftime("%Y-%m-%d %H:%M:%S"), version=__version__,
            tail=COINPOKER_LOG_TAIL_LINES))
        for p in sorted(base.glob("handsaver.log*")):
            z.write(p, p.name)
        crashes = base / "crashes"
        if crashes.is_dir():
            for p in sorted(crashes.glob("*.txt")):
                z.write(p, "crashes/" + p.name)
        if config is not None:
            z.writestr("config.json", json.dumps(config.to_dict(), indent=2))
        info = {
            "version": __version__,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "frozen": bool(getattr(sys, "frozen", False)),
            "status": status,
            "health": ([{"key": p.key, "level": p.level, "message": p.message}
                        for p in health.problems] if health else None),
        }
        z.writestr("status.json", json.dumps(info, indent=2, default=str))
        log_path = (status or {}).get("log_path")
        if log_path and Path(log_path).exists():
            z.writestr("coinpoker-main-tail.log",
                       _tail(log_path, COINPOKER_LOG_TAIL_LINES))
        if config is not None:
            _add_screens(z, config)
    return path


def _add_screens(z, config):
    import base64
    from .cdp import CdpClient, CdpTableOpener
    try:
        opener = CdpTableOpener.__new__(CdpTableOpener)
        opener.client = CdpClient(port=config.tables.cdp_port, timeout=5)
        if not opener.client.available():
            z.writestr("coinpoker-screens/README.txt",
                       "CoinPoker's debug port was not open.\n")
            return
        pages = opener.screens(screenshots=True)
    except Exception as e:
        z.writestr("coinpoker-screens/README.txt", "failed: {}\n".format(e))
        return
    for i, p in enumerate(pages, 1):
        png = p.pop("png", None)
        if png:
            z.writestr("coinpoker-screens/page{}.png".format(i),
                       base64.b64decode(png))
    z.writestr("coinpoker-screens/screens.json", json.dumps(pages, indent=2))


def reveal(path):
    """Show the file in Explorer / Finder."""
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
    except Exception:
        pass
