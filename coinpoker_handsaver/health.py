"""Overall health (green / yellow / red) and change-driven alerts.

`evaluate` is a pure function of the supervisor's status, so the tray icon,
the menu and the alerts all agree, and the rules are easy to test.
"""
import time
from dataclasses import dataclass, field

OK, WARN, ERROR = "ok", "warn", "error"
_RANK = {OK: 0, WARN: 1, ERROR: 2}

# Don't warn about missing hands until the app has had a chance to get going.
STARTUP_GRACE_SECONDS = 180
DRAIN_BACKLOG_WARN = 500


@dataclass
class Problem:
    key: str
    level: str
    message: str


@dataclass
class Health:
    level: str = OK
    problems: list = field(default_factory=list)

    def add(self, key, level, message):
        self.problems.append(Problem(key, level, message))
        if _RANK[level] > _RANK[self.level]:
            self.level = level


def ago(seconds):
    """Human-friendly 'x ago' for the menu."""
    if seconds is None:
        return "never"
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "{}s ago".format(seconds)
    if seconds < 3600:
        return "{} min ago".format(seconds // 60)
    if seconds < 86400:
        return "{}h {}m ago".format(seconds // 3600, seconds % 3600 // 60)
    return "{} days ago".format(seconds // 86400)


def evaluate(status, config, now=None):
    """Return a Health for a Supervisor.status() snapshot."""
    now = now or time.time()
    h = Health()

    if status.get("paused"):
        h.add("paused", WARN, "Saving is paused")

    if not status.get("log_path"):
        h.add("log", ERROR, "CoinPoker log not found - is CoinPoker installed?")
    elif status.get("log_error"):
        h.add("log", ERROR, "Can't read the CoinPoker log: {}".format(
            status["log_error"]))

    drain = status.get("drain") or {}
    if drain.get("enabled"):
        if not drain.get("endpoint"):
            h.add("drain_endpoint", WARN, "Log drain is on but has no endpoint")
        elif drain.get("paused"):
            h.add("drain_auth", ERROR,
                  "Log drain paused: the endpoint rejected the API token")
        elif drain.get("pending", 0) >= DRAIN_BACKLOG_WARN:
            h.add("drain_backlog", WARN, "{:,} hands waiting to be sent".format(
                drain["pending"]))

    tables = status.get("tables") or {}
    if "lobby not loaded" in str(tables.get("status") or ""):
        h.add("lobby", WARN, "CoinPoker lobby didn't load - logged out?")

    minutes = int(getattr(config, "alert_no_hands_minutes", 10) or 0)
    if minutes and not status.get("paused") and status.get("log_path"):
        started = status.get("started_at")
        started = now if started is None else started
        last = status.get("last_hand_at")
        reference = max(last or 0, started)
        expecting = (tables.get("open_windows", 0) > 0 or
                     getattr(getattr(config, "tables", None), "enabled", False))
        if (expecting and now - started > STARTUP_GRACE_SECONDS and
                now - reference > minutes * 60):
            h.add("no_hands", WARN, "No hands saved {}".format(
                "since start" if not last or last < started
                else ago(now - last).replace(" ago", "") + " - check tables"))
    return h


class Alerter:
    """Turns health changes into notifications, without repeating itself."""

    REPEAT_SECONDS = 1800

    def __init__(self, notify, clock=time.time):
        self.notify = notify
        self.clock = clock
        self.active = {}       # key -> message
        self.last_sent = {}    # key -> time
        self.had_problem = False

    def update(self, health, enabled=True):
        now = self.clock()
        current = {p.key: p for p in health.problems if p.key != "paused"}
        for key, p in current.items():
            if key in self.active:
                continue
            sent_at = self.last_sent.get(key)
            if sent_at is not None and now - sent_at < self.REPEAT_SECONDS:
                continue  # it flapped; don't nag
            self.last_sent[key] = now
            if enabled:
                self.notify("Needs attention" if p.level == ERROR else "Heads up",
                            p.message)
            self.had_problem = True
        if self.had_problem and not current and self.active:
            if enabled:
                self.notify("All good", "CoinPoker Hand Saver is back to normal")
            self.had_problem = False
        self.active = {k: p.message for k, p in current.items()}
