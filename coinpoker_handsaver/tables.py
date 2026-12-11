"""Table window watchdog + record/replay rejoin automation.

Windows-only at runtime (pywin32 / PyAutoGUI / pynput are imported lazily),
but the module imports cleanly anywhere so the rest of the app is testable.

A rejoin sequence is a JSON list of steps, e.g.:
  [
    {"action": "activate", "title_pattern": "CoinPoker.*Lobby"},
    {"action": "click", "x": 640, "y": 360},
    {"action": "wait", "seconds": 1.5},
    {"action": "click", "x": 0.5, "y": 0.6, "relative": "window",
     "title_pattern": "CoinPoker"},
    {"action": "type", "text": "rejoin"},
    {"action": "key", "keys": "enter"},
    {"action": "scroll", "x": 800, "y": 400, "clicks": -3}
  ]
"""
import json
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path


@dataclass
class WindowInfo:
    handle: object
    title: str
    rect: tuple  # (left, top, width, height)


def is_windows():
    import os
    import sys
    return os.name == "nt" or sys.platform == "win32"


def list_windows():
    """Return visible top-level windows with non-empty titles (Windows only)."""
    if not is_windows():
        return []
    try:
        import win32gui
    except ImportError:
        return []

    results = []

    def cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd) or ""
        if not title.strip():
            return
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        results.append(WindowInfo(hwnd, title, (l, t, r - l, b - t)))

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return []
    return results


def matching_windows(patterns):
    """Windows whose title matches any (case-insensitive) substring/regex."""
    out = []
    for w in list_windows():
        title = w.title.lower()
        for pat in patterns or []:
            try:
                hit = re.search(pat, w.title, re.IGNORECASE) is not None
            except re.error:
                hit = pat.lower() in title
            if hit:
                out.append(w)
                break
    return out


def load_sequence(config):
    """Load inline steps, else the recorded file. Returns a list of steps."""
    if config.tables.rejoin_sequence:
        return list(config.tables.rejoin_sequence)
    path = config.rejoin_file
    if path and Path(path).exists():
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            return data.get("steps", data) if isinstance(data, dict) else data
        except (OSError, json.JSONDecodeError):
            return []
    return []


class ActionRunner:
    """Executes individual rejoin steps."""

    def __init__(self, logger):
        self.log = logger
        self._pyautogui = None

    def _gui(self):
        if self._pyautogui is None:
            import pyautogui
            pyautogui.FAILSAFE = True
            pyautogui.PAUSE = 0.05
            self._pyautogui = pyautogui
        return self._pyautogui

    def _window_for(self, pattern):
        for w in list_windows():
            try:
                if re.search(pattern, w.title, re.IGNORECASE):
                    return w
            except re.error:
                if pattern.lower() in w.title.lower():
                    return w
        return None

    def run(self, steps):
        if not is_windows():
            self.log.warning("rejoin automation requires Windows; skipping")
            return False
        for step in steps:
            action = (step.get("action") or "").lower()
            try:
                if action == "activate":
                    self._activate(step)
                elif action == "click":
                    self._click(step)
                elif action == "move":
                    self._move(step)
                elif action == "scroll":
                    self._scroll(step)
                elif action == "type":
                    self._gui().write(step.get("text", ""), interval=0.02)
                elif action == "key":
                    keys = step.get("keys", "")
                    if isinstance(keys, list):
                        self._gui().hotkey(*keys)
                    else:
                        self._gui().press(keys)
                elif action == "hotkey":
                    self._gui().hotkey(*step.get("keys", []))
                elif action == "wait":
                    time.sleep(float(step.get("seconds", 0.5)))
                elif action == "shell":
                    import subprocess
                    subprocess.Popen(step.get("command", ""), shell=True)
                elif action == "screenshot_click":
                    self._screenshot_click(step)
                else:
                    self.log.warning("unknown rejoin action: %s", action)
            except Exception as e:
                self.log.error("rejoin step %s failed: %s", action, e)
                return False
        return True

    def _activate(self, step):
        import win32gui
        pattern = step.get("title_pattern", "")
        w = self._window_for(pattern) if pattern else None
        if not w:
            self.log.warning("no window matched %r", pattern)
            return
        win32gui.ShowWindow(w.handle, 9)  # SW_RESTORE
        try:
            win32gui.SetForegroundWindow(w.handle)
        except Exception:
            self._gui().click(w.rect[0] + 5, w.rect[1] + 5)

    def _resolve_xy(self, step):
        x, y = float(step.get("x", 0)), float(step.get("y", 0))
        rel = step.get("relative")
        if rel in ("window", "screen"):
            w = self._window_for(step.get("title_pattern", "")) if rel == "window" else None
            rect = w.rect if w else self._gui().size()
            if 0 <= x <= 1 and 0 <= y <= 1:
                return rect[0] + x * rect[2], rect[1] + y * rect[3]
            return rect[0] + x, rect[1] + y
        return x, y

    def _click(self, step):
        x, y = self._resolve_xy(step)
        self._gui().click(x, y, button=step.get("button", "left"),
                          clicks=int(step.get("clicks", 1)))

    def _move(self, step):
        x, y = self._resolve_xy(step)
        self._gui().moveTo(x, y)

    def _scroll(self, step):
        x, y = self._resolve_xy(step)
        gui = self._gui()
        gui.moveTo(x, y)
        # PyAutoGUI: positive = scroll up, negative = scroll down.
        gui.scroll(int(step.get("clicks", -3)))

    def _screenshot_click(self, step):
        gui = self._gui()
        image = step.get("image")
        if not image:
            return
        box = gui.locateOnScreen(image, confidence=float(step.get("confidence", 0.8)))
        if box:
            gui.click(gui.center(box))
        else:
            self.log.warning("image not found on screen: %s", image)


class TableKeeper:
    """Watches table windows; opens missing ones via CDP, replay as fallback."""

    def __init__(self, config, state, logger, log_path=None):
        self.config = config
        self.state = state
        self.log = logger
        self.stop_event = threading.Event()
        self.thread = None
        self.status = "stopped"
        self.error = None
        self.runner = ActionRunner(logger)
        self.rejoin_times = deque()
        self.last_rejoin = None
        self.last_launch = None
        self.open_windows = 0
        self.rejoins_done = 0
        self.launches_done = 0
        self.log_path = log_path
        self.cdp_opens = 0
        self.dead_replaced = 0
        self._dead_handled = {}   # room -> time we acted on it
        self._cdp = None
        if (getattr(config.tables, "mode", "cdp") == "cdp" and
                not getattr(config.tables, "cdp_no_auto", False)):
            try:
                from .cdp import CdpTableOpener
                from .config import app_dir
                self._cdp = CdpTableOpener(config.tables, log_path, logger,
                                           app_dir=app_dir())
            except Exception as e:
                self.log.warning("CDP opener unavailable: %s", e)

    def start(self):
        if not self.config.tables.enabled:
            self.status = "disabled"
            return
        if not is_windows() and not self._cdp:
            self.log.warning("table keeper disabled: CDP unavailable and not on Windows")
            self.status = "unsupported"
            return
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="table-keeper", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=5)
        self.status = "stopped"

    def _allowed(self):
        cfg = self.config.tables
        now = time.time()
        while self.rejoin_times and now - self.rejoin_times[0] > 3600:
            self.rejoin_times.popleft()
        if len(self.rejoin_times) >= cfg.max_rejoins_per_hour:
            retry = int(3600 - (now - self.rejoin_times[0])) // 60 + 1
            self.status = "hourly open limit reached; retrying in {} min".format(retry)
            if not getattr(self, "_rate_warned", False):
                self._rate_warned = True
                self.log.warning("table keeper: opened tables %d times in the last "
                                 "hour (max_rejoins_per_hour); retrying in %d min",
                                 cfg.max_rejoins_per_hour, retry)
            return False
        self._rate_warned = False
        if self.last_rejoin and now - self.last_rejoin < cfg.cooldown_seconds:
            self.status = "waiting {}s between opens".format(
                int(cfg.cooldown_seconds - (now - self.last_rejoin)) + 1)
            return False
        return True

    def _expected_count(self, cfg):
        """How many tables to keep open, per the tray setting."""
        targets = getattr(cfg, "targets", None) or []
        expected = len(targets) if targets else int(cfg.expected_count or 1)
        limit = getattr(cfg, "max_tables", 20)
        if limit:
            expected = min(expected, limit) if targets else int(limit)
        return expected

    def _count_open_tables(self, cfg):
        """Prefer the client log (works everywhere); fall back to window titles."""
        if self._cdp and self._cdp.client.available():
            return len(self._cdp._read_open_rooms())
        return len(matching_windows(cfg.window_title_patterns))

    def _run(self):
        cfg = self.config.tables
        self.status = "monitoring"
        steps = load_sequence(self.config)
        if not steps and not self._cdp:
            self.log.warning("no CDP and no rejoin sequence; table keeper will only monitor")

        if cfg.start_rejoin_on_launch and getattr(cfg, "auto_open", True):
            self.stop_event.wait(5)
            self._recover("launch", steps)

        while not self.stop_event.is_set():
            try:
                self._handle_dead_tables(cfg)
                self.open_windows = self._count_open_tables(cfg)
                expected = self._expected_count(cfg)
                if (self.open_windows < expected and
                        getattr(cfg, "auto_open", True) and
                        getattr(cfg, "reopen_closed", True)):
                    if self.open_windows != getattr(self, "_last_short", None):
                        self._last_short = self.open_windows
                        self.log.info("tables: %d open, target %d; opening more",
                                      self.open_windows, expected)
                    self._recover("missing window", steps)
                else:
                    self._last_short = None
                    self.status = "monitoring"
            except Exception as e:
                self.error = str(e)
                self.log.error("table keeper error: %s", e)
            self.stop_event.wait(cfg.check_interval_seconds)

    DEAD_SKIP_SECONDS = 1800  # don't reopen a dead table for 30 minutes

    def _handle_dead_tables(self, cfg):
        """Replace tables that are connected but no longer deal hands."""
        tracker = self._cdp.tracker if self._cdp else None
        if tracker is None:
            return
        tracker.DEAD_SECONDS = max(60, int(getattr(cfg, "dead_table_minutes", 10)) * 60)
        now = time.time()
        dead = tracker.dead_rooms()
        for room in dead:
            if room in self._dead_handled:
                continue
            self._dead_handled[room] = now
            self.dead_replaced += 1
            self._cdp.skip_rooms[room] = now
            self.log.info("table %s dealt no hand for %d min (closed by the "
                          "server?); replacing it", room,
                          tracker.DEAD_SECONDS // 60)
            if getattr(cfg, "close_dead_tables", True):
                from .winclose import close_table
                try:
                    close_table(room, self.log)
                except Exception as e:
                    self.log.warning("closing %s failed: %s", room, e)
        for room in [r for r, t in self._dead_handled.items()
                     if r not in dead and now - t > self.DEAD_SKIP_SECONDS]:
            del self._dead_handled[room]

    def _recover(self, reason, steps):
        """Try CDP first, then fall back to the recorded click sequence."""
        cfg = self.config.tables
        if not self._allowed():
            return
        if self._cdp:
            try:
                result = self._open_via_cdp()
                if result == "at limit":
                    return  # nothing to do: don't spend the hourly budget
                if result:
                    self.last_rejoin = time.time()
                    self.rejoin_times.append(self.last_rejoin)
                    self.status = "opened tables"
                    return
            except Exception as e:
                self.error = str(e)
                self.log.error("CDP table open failed: %s", e)
        if steps:
            self._rejoin(steps, reason)
        elif not self._cdp:
            self.status = "monitoring (no sequence)"

    def _open_via_cdp(self):
        cfg = self.config.tables
        if not self._cdp.ensure_client():
            return False
        tracker = self._cdp.tracker
        if tracker is not None and not tracker.is_caught_up():
            # Still reading the log: tables that are already open haven't
            # been seen yet, so the count would be too low.
            self.status = "waiting for log"
            return False
        if not self._cdp._wait_for_lobby():
            self.log.warning("CDP lobby did not load")
            self.status = "lobby not loaded"
            return False
        limit = getattr(cfg, "max_tables", 20)
        if limit and len(self._cdp._read_open_rooms()) >= limit:
            self.status = "at table limit ({})".format(limit)
            return "at limit"
        targets = getattr(cfg, "targets", None) or []
        if targets:
            opened = self._cdp.open_targets(targets)
        else:
            opened = self._cdp.open_all(limit=limit, games=getattr(cfg, "games", "both"))
        if opened or self._cdp.last_open_sent:
            # Unconfirmed opens count as an attempt too, so the cooldown and
            # hourly limit still apply to them.
            self.cdp_opens += len(opened)
            self.log.info("CDP opened %d table(s)", len(opened))
            return True
        self.status = "no unopened tables found in the lobby"
        self.log.info("table keeper: no unopened %s tables found in the lobby",
                      getattr(cfg, "games", "both"))
        return False

    def _launch_client(self, cfg):
        import subprocess
        now = time.time()
        if self.last_launch and now - self.last_launch < cfg.launch_cooldown_seconds:
            return
        self.log.info("no CoinPoker window found; launching client")
        try:
            subprocess.Popen(cfg.client_launch_command, shell=True)
            self.last_launch = now
            self.launches_done += 1
        except Exception as e:
            self.log.error("failed to launch client: %s", e)

    def _rejoin(self, steps, reason):
        self.log.info("rejoining tables (%s; %d windows open)", reason, self.open_windows)
        ok = self.runner.run(steps)
        self.last_rejoin = time.time()
        self.rejoin_times.append(self.last_rejoin)
        self.rejoins_done += 1
        self.status = "rejoined" if ok else "rejoin failed"

    def stats(self):
        cfg = self.config.tables
        s = {"status": self.status,
             "open_windows": self.open_windows,
             "max_tables": getattr(cfg, "max_tables", 20),
             "games": getattr(cfg, "games", "both"),
             "auto_open": getattr(cfg, "auto_open", True),
             "rejoins_done": self.rejoins_done,
             "launches_done": self.launches_done,
             "cdp_opens": self.cdp_opens,
             "dead_replaced": self.dead_replaced,
             "last_rejoin": self.last_rejoin,
             "error": self.error}
        if self._cdp:
            s["cdp"] = self._cdp.status()
        return s


def record_sequence(output_path, finish_key="f10", logger=None):
    """Record mouse clicks and key presses until `finish_key` is pressed.

    Run this on the Windows PC while performing the rejoin flow once. The
    resulting file is what TableKeeper replays.
    """
    if not is_windows():
        raise RuntimeError("recording is only supported on Windows")
    try:
        from pynput import keyboard, mouse
    except ImportError as e:
        raise RuntimeError("pynput is required for recording: {}".format(e))

    steps = []
    last = {"t": time.time()}
    finished = threading.Event()

    def gap():
        now = time.time()
        dt = now - last["t"]
        last["t"] = now
        if dt > 0.35:
            steps.append({"action": "wait", "seconds": round(min(dt, 10), 2)})

    def on_click(x, y, button, pressed):
        if pressed:
            gap()
            steps.append({"action": "click", "x": int(x), "y": int(y),
                          "button": "left" if button == mouse.Button.left else "right"})
        return True

    def on_scroll(x, y, dx, dy):
        gap()
        clicks = int(dy) if abs(dy) >= 1 else (1 if dy > 0 else -1)
        steps.append({"action": "scroll", "x": int(x), "y": int(y), "clicks": clicks})
        return True

    def on_press(key):
        try:
            name = key.char
        except AttributeError:
            name = getattr(key, "name", str(key))
        if name == finish_key:
            finished.set()
            return False
        gap()
        if name and len(name) == 1:
            steps.append({"action": "type", "text": name})
        elif name:
            steps.append({"action": "key", "keys": name})
        return True

    if logger:
        logger.info("recording rejoin sequence; press %s to finish", finish_key.upper())

    def message_box(text):
        try:
            import win32api
            win32api.MessageBox(0, text, "Hand Saver - Rejoin Recording", 0x40)
        except Exception:
            pass

    message_box("Recording started.\n\nPerform your table-rejoin clicks now, "
                "then press {} to finish.".format(finish_key.upper()))
    time.sleep(1)  # don't capture the click that dismisses the message box

    with mouse.Listener(on_click=on_click, on_scroll=on_scroll) as ml, \
            keyboard.Listener(on_press=on_press) as kl:
        finished.wait()
        ml.stop()
        kl.stop()

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump({"steps": steps}, f, indent=2)
        f.write("\n")
    if logger:
        logger.info("saved %d steps to %s", len(steps), output_path)
    message_box("Recorded {} steps to:\n{}\n\nEnable the table keeper in config.json "
                "to use them.".format(len(steps), output_path))
    return steps
