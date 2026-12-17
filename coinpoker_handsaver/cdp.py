"""Drive the CoinPoker Electron lobby over the DevTools Protocol.

This is the primary table opener.  It finds a table by its room name (the same
string that appears as ``RoomName`` in the log), scrolls the lobby list if
needed, and opens the table in **observe** mode so no money is ever committed.
The recorded click/replay flow in :mod:`tables` remains the fallback.

The module imports with only the Python standard library.  ``websockets`` is
imported lazily, when a connection is actually made, so the core/tests work
without it installed.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CDP_HOST = "http://127.0.0.1"


class CdpError(Exception):
    """Raised when the DevTools endpoint is unavailable or a call fails."""


# ---------------------------------------------------------------------------
# Small CDP client
# ---------------------------------------------------------------------------
class CdpClient:
    def __init__(self, port=9222, logger=None, timeout=10):
        self.port = int(port)
        self.log = logger
        self.timeout = timeout
        self._base = "{}:{}".format(CDP_HOST, self.port)

    def available(self):
        try:
            with urllib.request.urlopen(self._base + "/json/version",
                                        timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def targets(self):
        try:
            with urllib.request.urlopen(self._base + "/json/list",
                                        timeout=self.timeout) as r:
                return json.load(r)
        except Exception as e:
            raise CdpError("cannot read CDP targets: {}".format(e))

    def page_targets(self):
        return [t for t in self.targets() if t.get("type") == "page"]

    def lobby_target(self):
        for t in self.targets():
            if t.get("type") == "page" and "lobby" in (t.get("url") or ""):
                return t
        for t in self.targets():
            if t.get("type") == "page":
                return t
        raise CdpError("no lobby page target found")

    def call(self, method, params=None, target=None):
        """Send one DevTools command to a page and return its result."""
        try:
            from websockets.sync.client import connect
        except ImportError as e:
            raise CdpError("websockets package is required for CDP: {}".format(e))
        t = target or self.lobby_target()
        url = t.get("webSocketDebuggerUrl")
        if not url:
            raise CdpError("lobby target has no webSocketDebuggerUrl")
        try:
            with connect(url, open_timeout=self.timeout,
                         max_size=64 * 1024 * 1024) as ws:
                ws.send(json.dumps({"id": 1, "method": method,
                                    "params": params or {}}))
                while True:
                    msg = json.loads(ws.recv())
                    if msg.get("id") == 1:
                        break
        except CdpError:
            raise
        except Exception as e:
            raise CdpError("CDP {} failed: {}".format(method, e))
        if "error" in msg:
            raise CdpError("CDP {}: {}".format(method, msg["error"]))
        return msg.get("result") or {}

    def evaluate(self, expression, target=None):
        """Evaluate JS in the lobby and return its JSON value."""
        result = self.call("Runtime.evaluate",
                           {"expression": expression, "returnByValue": True,
                            "awaitPromise": True, "userGesture": True},
                           target=target)
        if "exceptionDetails" in result:
            raise CdpError("JS exception: {}".format(
                result["exceptionDetails"].get("text", "unknown")))
        return (result.get("result") or {}).get("value")


# ---------------------------------------------------------------------------
# JavaScript fragments used by the opener
# ---------------------------------------------------------------------------
_JS_TAB = r"""(() => {
  const name = __NAME__;
  const els = [...document.querySelectorAll('span,div,button')].filter(
    x => x.children.length === 0 && (x.textContent||'').trim() === name);
  if (!els.length) return 'not found';
  els[0].click();
  return 'clicked';
})()"""

_JS_ROWS = r"""(() => [...document.querySelectorAll('.table-row')].map(r => {
  const k = Object.keys(r).find(k => k.indexOf('__reactFiber') === 0);
  let f = r[k] || null, d = null;
  while (f) {
    const p = f.memoizedProps || {};
    if (p.data && p.data.roomName) { d = p.data; break; }
    f = f.return;
  }
  return {
    id: r.getAttribute('data-table-id') || '',
    room: d ? d.roomName : (r.getAttribute('data-table-id') || ''),
    tableId: d ? d.tableId : null,
    variant: d ? d.gameVarient : null,
    miniGameTypeId: d ? d.miniGameTypeId : null
  };
}))()"""

_JS_SCROLL = r"""(() => {
  const c = document.querySelector('.game-table-listing');
  if (!c) return 'no listing';
  c.scrollTop = c.scrollTop + __DELTA__;
  return String(c.scrollTop);
})()"""

# Open via the lobby's own handler (respects its open-window bookkeeping).
_JS_OPEN_HANDLER = r"""(async () => {
  const room = __ROOM__;
  const rows = [...document.querySelectorAll('.table-row')];
  const r = rows.find(x => (x.getAttribute('data-table-id')||'') === room);
  if (!r) return {ok:false, error:'row not found'};
  const k = Object.keys(r).find(k => k.indexOf('__reactFiber') === 0);
  let f = r[k] || null, fn = null;
  while (f) {
    const p = f.memoizedProps || {};
    if (typeof p.handleTableJoin === 'function') { fn = p.handleTableJoin; break; }
    f = f.return;
  }
  if (!fn) return {ok:false, error:'handler not found'};
  try {
    await fn(room, 'observe');
    return {ok:true, method:'handler', room:room};
  } catch (e) {
    return {ok:false, error:String(e)};
  }
})()"""

# Fallback: the lobby handler can silently gate some rooms (e.g. NLH).  Talk
# straight to the main process with the payload the lobby itself sends.
_JS_OPEN_IPC = r"""(() => {
  const room = __ROOM__;
  const rows = [...document.querySelectorAll('.table-row')];
  const r = rows.find(x => (x.getAttribute('data-table-id')||'') === room);
  if (!r) return {ok:false, error:'row not found'};
  const k = Object.keys(r).find(k => k.indexOf('__reactFiber') === 0);
  let f = r[k] || null, d = null;
  while (f) {
    const p = f.memoizedProps || {};
    if (p.data && p.data.roomName) { d = p.data; break; }
    f = f.return;
  }
  if (!d) return {ok:false, error:'table data not found'};
  const user = (__USER__ || '');
  const api = window.electronAPI;
  if (!api || typeof api.send !== 'function')
    return {ok:false, error:'electronAPI unavailable'};
  const payload = {
    serverIp: (d.serverAddress||'').split(';').pop(),
    roomName: d.roomName,
    username: user,
    fbToken: '',
    isSuspectedFraud: false,
    tableSize: d.tableSize,
    theme: '',
    lobbyId: d.lobbyId,
    isStateBanned: false,
    startTime: 0,
    endTime: 5,
    sessionId: '',
    openIntent: 'observe',
    isKPoker: false
  };
  api.send('UNITY_OPEN_GAME_TABLE', payload);
  return {ok:true, method:'ipc', room:d.roomName};
})()"""

# CoinPoker sometimes starts on an "update available" screen and waits
# there. Click its "later" button, but only inside a box that talks about
# an update, so nothing else in the lobby is ever clicked.
_JS_DISMISS_UPDATE = r"""(() => {
  // CoinPoker's update screen (any language): .update-container with
  // "Download Later" as the secondary button next to "Download Now".
  const visible = e => { const r = e.getBoundingClientRect(); return r.width && r.height; };
  const later = [...document.querySelectorAll(
      '.update-action-container button[class*="secondary"]')].filter(visible);
  if (later.length === 1) {
    later[0].click();
    return (later[0].innerText || '').trim() || 'Download Later';
  }
  const want = /^(download later|update later|remind me later|maybe later|later|not now|скачать позже|обновить позже|напомнить позже|позже|не сейчас)$/i;
  const text = el => (el.innerText || el.textContent || '').trim();
  const els = [...document.querySelectorAll('button, a, [role="button"], div, span')];
  for (const el of els) {
    const t = text(el);
    if (!t || t.length > 30 || !want.test(t)) continue;
    if ([...el.children].some(c => want.test(text(c)))) continue; // innermost
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    let box = el.parentElement, about = false;
    for (let i = 0; box && i < 8 && !about; i++, box = box.parentElement)
      about = /update|new version|обновлен|новая версия/i.test(text(box));
    if (!about) continue;
    el.click();
    return t;
  }
  return null;
})()"""

# What is clickable on screen: for diagnosing screens we get stuck on.
_JS_SCREEN = r"""(() => {
  const t = el => (el.innerText || el.textContent || '').trim();
  const desc = e => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') +
    (typeof e.className === 'string' && e.className.trim()
       ? '.' + e.className.trim().split(/\s+/).join('.') : '');
  const out = [];
  for (const el of document.querySelectorAll('*')) {
    if (out.length >= 80) break;
    if (el.closest('.table-row')) continue;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    const text = t(el);
    const clickable = el.matches('button, a, [role="button"]') ||
      getComputedStyle(el).cursor === 'pointer';
    if (!clickable || !text || text.length > 40) continue;
    if (el.parentElement && getComputedStyle(el.parentElement).cursor === 'pointer'
        && t(el.parentElement) === text) continue;  // same button, outer part
    const chain = [];
    for (let e = el; e && e !== document.body && chain.length < 8; e = e.parentElement)
      chain.push(desc(e));
    out.push({text, chain, html: el.outerHTML.slice(0, 300)});
  }
  return {url: location.href, title: document.title, clickable: out};
})()"""

_JS_USERNAME = r"""(() => {
  const el = [...document.querySelectorAll('*')].find(
    x => x.children.length === 0 &&
         (x.className||'').toString().indexOf('username') >= 0);
  return el ? (el.textContent||'').trim() : '';
})()"""


def _js(template, **values):
    out = template
    for key, value in values.items():
        out = out.replace("__{}__".format(key.upper()), json.dumps(value))
    return out


# ---------------------------------------------------------------------------
# High-level opener
# ---------------------------------------------------------------------------
class CdpTableOpener:
    """Open configured tables in observe mode through Electron DevTools."""

    def __init__(self, tables_config, log_path, logger, app_dir=None):
        self.cfg = tables_config
        self.log_path = Path(log_path) if log_path else None
        self.log = logger
        self.app_dir = Path(app_dir) if app_dir else None
        self.client = CdpClient(getattr(self.cfg, "cdp_port", 9222), logger)
        self.last_error = None
        self.opened = []
        # Live open-table tracker fed from the streamed log (see opentables.py).
        # None when run standalone (CLI): fall back to scanning main.log.
        self.tracker = None
        self._open_started = 0.0
        self.last_open_sent = False
        # Rooms not to (re)open, e.g. tables that went dead: room -> time.
        self.skip_rooms = {}

    # -- profile / launch ---------------------------------------------------
    def profile_dir(self):
        raw = getattr(self.cfg, "cdp_profile_dir", None)
        if raw or not self.app_dir:
            from .config import cdp_profile_dir
            return cdp_profile_dir(self.cfg)
        return Path(self.app_dir) / "coinpoker-cdp-profile"

    def source_profile_dir(self):
        raw = getattr(self.cfg, "cdp_source_profile_dir", None)
        if raw:
            return Path(os.path.expandvars(os.path.expanduser(raw)))
        if os.name == "nt":
            return Path(os.environ.get("APPDATA", "")) / "CoinPoker"
        return Path.home() / "Library" / "Application Support" / "CoinPoker"

    def prepare_profile(self):
        """Copy the logged-in profile once so the debug instance is signed in."""
        dest = self.profile_dir()
        if (dest / "Cookies").exists():
            return dest
        src = self.source_profile_dir()
        if not getattr(self.cfg, "cdp_copy_profile", True) or not src.exists():
            self.log.info("using dedicated CDP profile at %s (log in once)", dest)
            dest.mkdir(parents=True, exist_ok=True)
            return dest
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            ignore = shutil.ignore_patterns("Singleton*", "Crashpad", "*Cache*")
            shutil.copytree(src, dest, ignore=ignore, dirs_exist_ok=True)
            self.log.info("copied CoinPoker profile to %s", dest)
        except Exception as e:
            self.log.warning("could not copy profile (%s); using empty one", e)
            dest.mkdir(parents=True, exist_ok=True)
        return dest

    def launch_command(self):
        """Return the launch command with CDP flags, or None.

        Uses the configured client_path (or launch command), then falls back to
        auto-detecting the installed CoinPoker executable.
        """
        cmd = getattr(self.cfg, "client_path", None) or \
              getattr(self.cfg, "client_launch_command", None) or \
              getattr(self.cfg, "cdp_launch_command", None)
        if not cmd:
            try:
                from .config import resolve_client_path
                found = resolve_client_path(self.cfg)
                cmd = str(found) if found else None
            except Exception:
                cmd = None
        if not cmd:
            return None
        cmd = str(cmd)
        if "--remote-debugging-port" in cmd:
            return cmd
        # A path (not a shell command with args) must stay one argv element so
        # spaces such as "Program Files" are not split.
        if os.path.isfile(cmd) or cmd.lower().endswith(".exe") or \
                os.sep + "Contents" + os.sep + "MacOS" + os.sep in cmd:
            parts = [cmd]
        else:
            try:
                import shlex
                parts = shlex.split(cmd)
            except Exception:
                parts = cmd.split()
        parts.append("--remote-debugging-port={}".format(self.cfg.cdp_port))
        parts.append("--user-data-dir={}".format(self.profile_dir()))
        if getattr(self.cfg, "cdp_foreground", False):
            parts.append("--foreground")
        return parts

    def ensure_client(self):
        """Launch a CDP-enabled client if the debug port is not up."""
        if self.client.available():
            return True
        if not getattr(self.cfg, "auto_launch", True):
            self.log.info("auto-launch is off; not starting the CoinPoker client")
            return False
        parts = self.launch_command()
        if not parts:
            self.log.warning("CDP port %s is down and no CoinPoker executable "
                             "was found (set client_path in the tray menu)",
                             self.cfg.cdp_port)
            return False
        self.prepare_profile()
        try:
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "DETACHED_PROCESS", 0)
            # Detach all stdio: inherited pipes keep the launching CLI alive
            # after it exits (and a tray app has no console to write to).
            subprocess.Popen(parts, creationflags=creationflags,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            self.log.info("launched CoinPoker with CDP on port %s", self.cfg.cdp_port)
        except Exception as e:
            self.last_error = str(e)
            self.log.error("failed to launch CoinPoker: %s", e)
            return False
        for _ in range(int(getattr(self.cfg, "cdp_start_timeout", 40))):
            if self.client.available():
                return True
            time.sleep(1)
        self.log.warning("CDP port did not come up after launch")
        return False

    # -- lobby navigation ---------------------------------------------------
    def _wait_for_lobby(self, timeout=None):
        timeout = timeout or getattr(self.cfg, "cdp_lobby_timeout", 40)
        deadline = time.time() + timeout
        expr = r"""(() => ({rows: document.querySelectorAll('.table-row').length,
                      text: (document.body.innerText||'').slice(0,500)}))()"""
        while time.time() < deadline:
            self.dismiss_update_prompt()
            try:
                v = self.client.evaluate(expr) or {}
                if v.get("rows"):
                    return True
                text = str(v.get("text") or "").lower()
                if "forgot password" in text:
                    self.last_error = ("CoinPoker is showing its login screen; "
                                       "log in once in the opened window")
                    self.log.warning("CDP: %s", self.last_error)
                    return False
                if time.time() + 1.5 >= deadline:
                    self._log_screen("lobby did not load")
                # Newer lobbies need the Cash Games tab clicked first.
                for tab in ("Cash Games", "Poker"):
                    try:
                        self.client.evaluate(_js(_JS_TAB, name=tab))
                    except CdpError:
                        pass
            except CdpError as e:
                self.last_error = str(e)
            time.sleep(1)
        return False

    def screens(self, screenshots=False):
        """What every CoinPoker page shows: clickable texts and, optionally,
        a PNG screenshot (base64)."""
        out = []
        for t in self.client.page_targets():
            item = {"url": t.get("url"), "title": t.get("title")}
            try:
                item.update(self.client.evaluate(_JS_SCREEN, target=t) or {})
            except CdpError as e:
                item["error"] = str(e)
            if screenshots:
                try:
                    item["png"] = self.client.call(
                        "Page.captureScreenshot", {"format": "png"},
                        target=t).get("data")
                except CdpError as e:
                    item["screenshot_error"] = str(e)
            out.append(item)
        return out

    def _log_screen(self, why):
        try:
            pages = self.screens()
        except CdpError:
            return
        for p in pages:
            self.log.warning("%s; CoinPoker page %s shows buttons: %s", why,
                             p.get("url"),
                             [c["text"] for c in p.get("clickable") or []][:25])

    def dismiss_update_prompt(self):
        """Click "Download later" on CoinPoker's update screen, if shown."""
        try:
            pages = self.client.page_targets()
        except CdpError:
            return None
        for t in pages:
            try:
                clicked = self.client.evaluate(_JS_DISMISS_UPDATE, target=t)
            except CdpError:
                continue
            if clicked:
                self.log.info("CoinPoker showed an update prompt; clicked %r",
                              clicked)
                time.sleep(2)
                return clicked
        return None

    def _rows(self):
        return self.client.evaluate(_JS_ROWS) or []

    def _find_row(self, pattern, rows):
        """Match a room by regex (or literal substring) against room/id."""
        for r in rows:
            room = r.get("room") or ""
            rid = str(r.get("tableId") or "")
            try:
                hit = re.search(pattern, room, re.IGNORECASE) or \
                      re.search(pattern, rid, re.IGNORECASE)
            except re.error:
                hit = pattern.lower() in room.lower() or pattern in rid
            if hit:
                return r
        return None

    def _scroll_until_found(self, pattern, max_scrolls=12):
        rows = self._rows()
        row = self._find_row(pattern, rows)
        if row:
            return row
        for _ in range(max_scrolls):
            res = self.client.evaluate(_js(_JS_SCROLL, delta=1200))
            if res in (None, "no listing"):
                break
            time.sleep(0.5)
            rows = self._rows()
            row = self._find_row(pattern, rows)
            if row:
                return row
        # Wrap back to the top for the next attempt.
        self.client.evaluate(_js(_JS_SCROLL, delta=-100000))
        return None

    def _log_has_open_request(self, room, since_pos):
        if getattr(self, "tracker", None) is not None:
            return self.tracker.open_confirmed(room, self._open_started)
        if not self.log_path or not self.log_path.exists():
            return False
        try:
            with self.log_path.open(encoding="utf-8", errors="replace") as f:
                f.seek(since_pos)
                tail = f.read()
            return "[openTable] Request for: {}".format(room) in tail or \
                   room in tail and "[openTable]" in tail
        except OSError:
            return False

    def _log_pos(self):
        if self.log_path and self.log_path.exists():
            return self.log_path.stat().st_size
        return 0

    def _read_open_rooms(self):
        """Derive the currently open tables from the client's log.

        The client logs ``[openTable] Opening new table: <room>`` and
        ``Game table exited - <room> code=...``, which is a reliable,
        platform-independent way to know what is open right now.
        """
        if getattr(self, "tracker", None) is not None:
            return self.tracker.open_rooms()
        if not self.log_path or not self.log_path.exists():
            return set()
        rooms = set()
        try:
            with self.log_path.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "[openTable] Opening new table:" in line:
                        rooms.add(line.split("[openTable] Opening new table:", 1)[1].strip())
                    elif "Game table exited -" in line:
                        tail = line.split("Game table exited -", 1)[1]
                        rooms.discard(tail.rsplit(" code=", 1)[0].strip())
        except OSError:
            return set()
        return rooms

    @staticmethod
    def _tabs_to_collect(games):
        """Lobby tabs to visit for a game selection (None = current tab)."""
        if games in ("plo", "nlh"):
            return [games.upper(), None]
        return [None]

    _BB_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)(?![\d.])")

    @classmethod
    def big_blind(cls, room):
        """Big blind from a table name ('... 0.25-0.50 ...' -> 0.5), or None."""
        m = cls._BB_RE.search(room or "")
        return float(m.group(2)) if m else None

    def _minimum_for(self, game):
        try:
            return float(getattr(self.cfg, "min_big_blind_" + game, 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def _row_game(self, row, games):
        """'plo'/'nlh' from the name, the lobby's game type or the tab."""
        room = str(row.get("room") or row.get("id") or "")
        game = self.room_game(room)
        if game:
            return game
        variant = str(row.get("variant") or "").lower()
        if "omaha" in variant or "plo" in variant:
            return "plo"
        if "hold" in variant or "nlh" in variant:
            return "nlh"
        return games if games in ("plo", "nlh") else None

    def _stakes_ok(self, room, game):
        if game:
            minimum = self._minimum_for(game)
        else:  # game unknown: the lower of the two minimums
            minimum = min(self._minimum_for("plo"), self._minimum_for("nlh"))
        if minimum <= 0:
            return True
        bb = self.big_blind(room)
        return bb is not None and bb >= minimum - 1e-9

    def _row_wanted(self, row, games):
        if not self._row_matches_games(row, games):
            return False
        room = str(row.get("room") or row.get("id") or "")
        return self._stakes_ok(room, self._row_game(row, games))

    @staticmethod
    def _row_matches_games(row, games):
        """Lenient game-type check; unknown rows are kept (the tab filters)."""
        if games == "both":
            return True
        room = str(row.get("room") or row.get("id") or "")
        text = "{} {}".format(room, row.get("variant") or "").lower()
        is_plo = "plo" in text or "omaha" in text
        is_nlh = ("holdem" in text or "hold'em" in text or "nlh" in text or
                  " nl " in " {} ".format(room.lower()))
        if games == "plo":
            return is_plo or not is_nlh
        if games == "nlh":
            return is_nlh or not is_plo
        return True

    def _walk(self, games, handle_row, max_scrolls=200):
        """Visit every lobby row once; ``handle_row`` may return True to stop."""
        seen = set()
        for tab in self._tabs_to_collect(games):
            if tab:
                try:
                    res = self.client.evaluate(_js(_JS_TAB, name=tab))
                except CdpError:
                    res = None
                if res == "not found":
                    continue
                time.sleep(1.0)
            try:
                self.client.evaluate(_js(_JS_SCROLL, delta=-100000))
            except CdpError:
                pass
            time.sleep(0.3)
            prev = None
            for _ in range(max_scrolls):
                try:
                    rows = self._rows()
                except CdpError:
                    break
                for row in rows:
                    room = row.get("room") or row.get("id")
                    if not room or room in seen:
                        continue
                    seen.add(room)
                    if handle_row(row, games):
                        return True
                try:
                    res = self.client.evaluate(_js(_JS_SCROLL, delta=400))
                except CdpError:
                    break
                if res in (None, "no listing"):
                    break
                try:
                    cur = int(res)
                except (TypeError, ValueError):
                    break
                if prev is not None and cur == prev:
                    break
                prev = cur
                time.sleep(0.25)
        try:
            self.client.evaluate(_js(_JS_SCROLL, delta=-100000))
        except CdpError:
            pass
        return False

    def collect_all_rows(self, games=None, max_scrolls=200):
        """Scroll the whole lobby and return every unique table row."""
        games = (games or getattr(self.cfg, "games", "both")).lower()
        rows = []

        def handle(row, g):
            if self._row_wanted(row, g):
                rows.append(row)
            return False

        self._walk(games, handle, max_scrolls)
        return rows

    @staticmethod
    def room_game(room):
        """'plo', 'nlh' or None for a room/table name."""
        from .hands import detect_variant, game_family
        fam = game_family(detect_variant(room or ""))
        return {"PLO": "plo", "NLH": "nlh"}.get(fam)

    @staticmethod
    def game_quotas(limit, current_by_game):
        """How many more PLO and NLH tables to open for "both" with a limit.

        The limit is split evenly (PLO gets the odd one); tables already open
        count toward their own game.
        """
        plo_target = (limit + 1) // 2
        nlh_target = limit // 2
        return {"plo": max(0, plo_target - current_by_game.get("plo", 0)),
                "nlh": max(0, nlh_target - current_by_game.get("nlh", 0))}

    def open_all(self, limit=None, games=None, max_scrolls=200):
        """Open tables until ``limit`` are open (0 = uncapped).

        Opens rows in observe mode as they come into view, so no extra
        scrolling pass is needed. With games="both" and a limit, PLO and NLH
        are balanced (see game_quotas); if one game runs short, the other
        fills the remaining slots. Returns the rooms opened in this call.
        """
        games = (games or getattr(self.cfg, "games", "both")).lower()
        limit = getattr(self.cfg, "max_tables", 20) if limit is None else int(limit)
        current = set(self._read_open_rooms())
        opened = []
        sent = [0]

        def make_handler(cap_for):
            def handle(row, g):
                if not self._row_wanted(row, g):
                    return False
                if limit and len(current) >= limit:
                    return True
                if cap_for is not None and quota[cap_for] <= 0:
                    return True
                room = row.get("room") or row.get("id")
                if not room or room in current or self._skipped(room):
                    return False
                got = self._open_row(row)
                if got or self.last_open_sent:
                    sent[0] += 1
                    # Unconfirmed opens count too: the client often did open
                    # them, and not counting them is how we overshoot.
                    current.add(got or room)
                    if got:
                        opened.append(got)
                    if cap_for is not None:
                        quota[cap_for] -= 1
                    time.sleep(0.8)  # don't hammer the client with opens
                return False
            return handle

        quota = {}
        if games == "both" and limit:
            by_game = {}
            for room in current:
                g = self.room_game(room)
                by_game[g] = by_game.get(g, 0) + 1
            quota = self.game_quotas(limit, by_game)
            for g in ("plo", "nlh"):
                if quota[g] > 0 and len(current) < limit:
                    self._walk(g, make_handler(g), max_scrolls)
        if not limit or len(current) < limit:
            # Uncapped, a single game, or one game ran short: fill up.
            for g in (("plo", "nlh") if games == "both" and limit else (games,)):
                if not limit or len(current) < limit:
                    self._walk(g, make_handler(None), max_scrolls)
        self.opened.extend(opened)
        self.last_open_sent = bool(sent[0])  # any open request went out
        return opened

    # -- public API ---------------------------------------------------------
    def open_table(self, pattern, game_filter=None):
        """Open one table matching ``pattern`` in observe mode.

        Returns the room name that was opened, or None.
        """
        if game_filter:
            self.client.evaluate(_js(_JS_TAB, name=game_filter))
            time.sleep(1.5)
        row = self._scroll_until_found(pattern)
        if not row:
            self.last_error = "table not found in lobby: {}".format(pattern)
            self.log.info("CDP: %s", self.last_error)
            return None
        return self._open_row(row)

    def _open_row(self, row):
        """Open a known lobby row in observe mode and confirm it in the log."""
        room = row.get("room") or row.get("id")
        since = self._log_pos()
        self._open_started = time.time()
        self.last_open_sent = False

        # Primary: the lobby's own handler.
        res = self.client.evaluate(_js(_JS_OPEN_HANDLER, room=room)) or {}
        ok = bool(res.get("ok"))
        if ok:
            self._sent(room)
            deadline = time.time() + 8
            while time.time() < deadline and not self._log_has_open_request(room, since):
                time.sleep(0.5)
            if self._log_has_open_request(room, since):
                self.log.info("CDP opened %s (handler)", room)
                self.opened.append(room)
                return room
            self.log.info("CDP handler did not open %s; trying direct IPC", room)

        # Fallback: direct IPC (works even when the lobby gates the click).
        user = self.client.evaluate(_JS_USERNAME) or ""
        res = self.client.evaluate(_js(_JS_OPEN_IPC, room=room, user=user)) or {}
        if not res.get("ok"):
            self.last_error = "open failed: {}".format(res.get("error"))
            self.log.warning("CDP: %s", self.last_error)
            return None
        self._sent(room)
        deadline = time.time() + 12
        while time.time() < deadline and not self._log_has_open_request(room, since):
            time.sleep(0.5)
        if self._log_has_open_request(room, since):
            self.log.info("CDP opened %s (ipc)", room)
            self.opened.append(room)
            return room
        self.last_error = "no open confirmation for {}".format(room)
        self.log.warning("CDP: %s", self.last_error)
        return None

    SKIP_SECONDS = 1800

    def _skipped(self, room):
        skip = getattr(self, "skip_rooms", None) or {}
        t = skip.get(room)
        if t is None:
            return False
        if time.time() - t > self.SKIP_SECONDS:
            skip.pop(room, None)
            return False
        return True

    def _sent(self, room):
        """An open request went to the client: count it as open from now on,
        confirmed or not, so a missed confirmation can't cause extra opens."""
        self.last_open_sent = True
        if getattr(self, "tracker", None) is not None:
            self.tracker.mark_requested(room)

    def open_targets(self, targets, game_filter=None):
        """Open every target pattern that is not already open."""
        opened = []
        for spec in targets or []:
            pattern = spec.get("room") if isinstance(spec, dict) else spec
            filt = spec.get("filter", game_filter) if isinstance(spec, dict) else game_filter
            if not pattern:
                continue
            room = self.open_table(pattern, filt)
            if room:
                opened.append(room)
        return opened

    def status(self):
        return {
            "available": self.client.available(),
            "port": self.cfg.cdp_port,
            "profile": str(self.profile_dir()),
            "client_path": str(self.launch_command()[0]) if self.launch_command() else None,
            "max_tables": getattr(self.cfg, "max_tables", 20),
            "games": getattr(self.cfg, "games", "both"),
            "open_tables": sorted(self._read_open_rooms()),
            "last_error": self.last_error,
            "opened": list(self.opened),
        }
