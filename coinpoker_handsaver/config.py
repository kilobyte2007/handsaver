"""Configuration loading, defaults and path discovery."""
import json
import os
import sys
from pathlib import Path
from dataclasses import dataclass, field, asdict

APP_NAME = "coinpoker-handsaver"

DEFAULT_CONFIG = {
    # Leave null to auto-detect. On Windows electron-log writes to
    # %APPDATA%\CoinPoker\logs\main.log
    "log_path": None,
    "extra_log_paths": [],          # additional candidate paths, first existing wins
    "out_dir": None,                # default ~/coinpoker-handsaver/hands
    "ndjson_path": None,            # default ~/coinpoker-handsaver/hands.ndjson
    "poll_interval_seconds": 0.5,
    "backfill_on_first_run": True,
    "write_per_hand_files": True,
    "write_ndjson": True,
    # One ndjson (and per-hand folder) per day; older days are gzipped.
    "ndjson_daily": True,
    "compress_old_days": True,
    "log_level": "INFO",
    # Tray notifications when something needs attention.
    "alerts_enabled": True,
    "alert_no_hands_minutes": 10,   # 0 = never warn about a quiet stream
    # Relaunch automatically after a crash (at most 3 times an hour).
    "restart_on_crash": True,
    # Look for a newer release on GitHub at startup (no data is sent).
    "update_check": True,
    "update_repo": "kilobyte2007/handsaver",
    # Durable HTTP drain: every saved hand is POSTed to `endpoint` with a
    # Bearer token. See DRAIN_SPEC.md for the wire format.
    "drain": {
        "enabled": False,
        "endpoint": None,
        "api_token": None,          # sent as "Authorization: Bearer <token>"
        "timeout_seconds": 10,
        "max_attempts": 8,          # then moved to <queue_dir>/failed/
        "queue_dir": None,          # default <app_dir>/drain-queue
    },
    "tables": {
        "enabled": True,            # one-click mode: manage client/tables automatically
        "expected_count": 1,
        # How many tables to keep open. 0 = uncapped (open every lobby table).
        "max_tables": 20,
        # "both" | "plo" | "nlh" — which game types to open.
        "games": "both",
        # Skip tables whose big blind is below this (0 = any stakes).
        "min_big_blind_plo": 0,
        "min_big_blind_nlh": 0,
        "auto_open": True,          # open tables automatically on launch
        "auto_launch": True,        # launch CoinPoker with CDP when it is not running
        "reopen_closed": True,      # top tables back up when one closes
        # A table that is still connected but deals no hand for this long
        # (e.g. "Table is closed" by the server) is replaced; its window is
        # closed too when close_dead_tables is on.
        "dead_table_minutes": 10,
        "close_dead_tables": True,
        "client_path": None,        # CoinPoker executable; auto-detected when null
        "window_title_patterns": ["coinpoker", "plo", "nlh", "holdem",
                                  "hold'em", "texas", "table"],
        "check_interval_seconds": 15,
        "quiet_timeout_seconds": 0,  # 0 = disabled; >0 treats no hands as stuck
        "cooldown_seconds": 60,
        "max_rejoins_per_hour": 60,
        "rejoin_sequence_path": None,   # default <app_dir>/rejoin_sequence.json
        "rejoin_sequence": [],          # inline steps; overrides file when non-empty
        "start_rejoin_on_launch": True,
        # Fallback auto-open: relaunch the client if no client window exists.
        "client_launch_command": None,   # e.g. "C:\\Program Files\\CoinPoker\\CoinPoker.exe"
        "client_window_patterns": ["coinpoker"],
        "launch_cooldown_seconds": 120,
        # Primary opener: Electron DevTools Protocol.  "cdp" tries CDP first
        # and falls back to the recorded click sequence; "replay" skips CDP.
        "mode": "cdp",
        "cdp_port": 9222,
        "cdp_profile_dir": None,        # default <app_dir>/coinpoker-cdp-profile
        "cdp_source_profile_dir": None, # default CoinPoker user-data dir (copied once)
        "cdp_copy_profile": True,       # copy the logged-in profile on first run
        "cdp_launch_command": None,     # alternative to client_launch_command
        "cdp_foreground": False,
        "cdp_start_timeout": 40,
        "cdp_lobby_timeout": 40,
        # Tables to open, in order. Entries are room-name regexes/substrings,
        # or objects like {"room": "14R PLO 0.10-0.25", "filter": "PLO"}.
        # Empty = open the first `expected_count` tables in the lobby.
        "targets": [],
    },
}


def is_windows():
    return os.name == "nt" or sys.platform == "win32"


def app_dir():
    """Per-user directory for config/state/logs (roaming on Windows)."""
    if is_windows():
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    return Path.home() / ".coinpoker-handsaver"


def default_data_dir():
    return Path.home() / APP_NAME


def detect_log_paths():
    """Candidate CoinPoker log locations, most likely first."""
    candidates = []
    if is_windows():
        appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        localappdata = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        for root in (appdata, localappdata):
            for name in ("CoinPoker", "coinpoker", "CoinPokerClient"):
                candidates.append(root / name / "logs" / "main.log")
                candidates.append(root / name / "main.log")
        # Shortcut-based discovery: read the desktop/start-menu .lnk target folder.
        candidates.extend(_logs_from_shortcuts())
    else:
        candidates.append(Path.home() / "Library" / "Logs" / "CoinPoker" / "main.log")
        candidates.append(Path.home() / ".config" / "CoinPoker" / "logs" / "main.log")
    # Preserve order, drop duplicates.
    seen = set()
    out = []
    for p in candidates:
        s = str(p)
        if s not in seen:
            seen.add(s)
            out.append(p)
    return out


def _logs_from_shortcuts():
    """Best-effort: find a CoinPoker shortcut and look beside its target."""
    found = []
    try:
        import win32com.client  # noqa: F401  (only present on Windows)
        shell = win32com.client.Dispatch("WScript.Shell")
        folders = [
            Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" /
            "Start Menu" / "Programs",
            Path.home() / "Desktop",
            Path(os.environ.get("PUBLIC", Path.home() / "Public")) / "Desktop",
        ]
        for folder in folders:
            if not folder.exists():
                continue
            for lnk in folder.rglob("*.lnk"):
                if "coinpoker" not in lnk.name.lower():
                    continue
                try:
                    target = Path(shell.CreateShortCut(str(lnk)).Targetpath)
                except Exception:
                    continue
                if target.exists():
                    found.append(target.parent / "logs" / "main.log")
                    found.append(target.parent / "main.log")
    except Exception:
        pass
    return found


def cdp_profile_dir(tables_config=None):
    """The dedicated --user-data-dir the CDP opener launches CoinPoker with."""
    raw = getattr(tables_config, "cdp_profile_dir", None)
    if raw:
        return Path(os.path.expandvars(os.path.expanduser(raw)))
    return app_dir() / "coinpoker-cdp-profile"


def resolve_log_path(config):
    """Return an existing Path for the configured/detected log, or None.

    An explicit ``log_path`` always wins. Otherwise the most recently written
    candidate is used: when the CDP opener launches CoinPoker with its own
    ``--user-data-dir``, electron-log writes ``main.log`` inside that profile
    and the default ``%APPDATA%\\CoinPoker\\logs\\main.log`` goes stale.
    """
    if config.log_path:
        explicit = Path(os.path.expandvars(os.path.expanduser(config.log_path)))
        if explicit.exists():
            return explicit
    candidates = [Path(os.path.expandvars(os.path.expanduser(p)))
                  for p in config.extra_log_paths]
    profile = cdp_profile_dir(getattr(config, "tables", None))
    candidates += [profile / "logs" / "main.log", profile / "main.log"]
    candidates.extend(detect_log_paths())

    best, best_mtime = None, None
    for p in candidates:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if best is None or mtime > best_mtime:  # ties keep the earlier candidate
            best, best_mtime = p, mtime
    return best


def _shortcut_targets():
    """Executable targets from Desktop / Start Menu CoinPoker shortcuts."""
    found = []
    try:
        import win32com.client  # noqa: F401  (only present on Windows)
        shell = win32com.client.Dispatch("WScript.Shell")
        folders = [
            Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" /
            "Start Menu" / "Programs",
            Path.home() / "Desktop",
            Path(os.environ.get("PUBLIC", Path.home() / "Public")) / "Desktop",
        ]
        for folder in folders:
            if not folder.exists():
                continue
            for lnk in folder.rglob("*.lnk"):
                if "coinpoker" not in lnk.name.lower():
                    continue
                try:
                    target = Path(shell.CreateShortCut(str(lnk)).Targetpath)
                except Exception:
                    continue
                if target.exists():
                    found.append(target)
    except Exception:
        pass
    return found


def detect_client_paths():
    """Best-effort discovery of the CoinPoker executable (most likely first)."""
    paths = []
    if is_windows():
        try:
            import winreg
            roots = [
                (winreg.HKEY_LOCAL_MACHINE,
                 r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE,
                 r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_CURRENT_USER,
                 r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            ]
            for hive, sub in roots:
                try:
                    key = winreg.OpenKey(hive, sub)
                except OSError:
                    continue
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(key, i)
                    except OSError:
                        break
                    i += 1
                    try:
                        sk = winreg.OpenKey(key, name)
                        display = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                        if "coinpoker" not in display.lower():
                            continue
                        for field in ("DisplayIcon", "InstallLocation"):
                            try:
                                raw = str(winreg.QueryValueEx(sk, field)[0]).strip('"')
                            except OSError:
                                continue
                            if raw.lower().endswith(".exe"):
                                paths.append(Path(raw))
                                break
                            if raw:
                                paths.append(Path(raw) / "CoinPoker.exe")
                                break
                    except OSError:
                        continue
        except Exception:
            pass
        for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            root = os.environ.get(env)
            if not root:
                continue
            for rel in ("CoinPoker/CoinPoker.exe",
                        "CoinPoker Client/CoinPoker.exe",
                        "Programs/CoinPoker/CoinPoker.exe"):
                paths.append(Path(root) / rel)
        paths.extend(_shortcut_targets())
    else:
        for base in (Path("/Applications"), Path.home() / "Applications"):
            paths.append(base / "CoinPoker.app" / "Contents" / "MacOS" / "CoinPoker")

    seen = set()
    out = []
    for p in paths:
        s = str(p)
        if s not in seen and p.exists():
            seen.add(s)
            out.append(p)
    return out


def resolve_client_path(config):
    """Configured executable if it exists, else the first auto-detected one."""
    tables = getattr(config, "tables", config)
    raw = getattr(tables, "client_path", None)
    if raw:
        p = Path(os.path.expandvars(os.path.expanduser(raw)))
        if p.exists():
            return p
    found = detect_client_paths()
    return found[0] if found else None


@dataclass
class TablesConfig:
    enabled: bool = True
    expected_count: int = 1
    max_tables: int = 20
    min_big_blind_plo: float = 0
    min_big_blind_nlh: float = 0
    games: str = "both"
    auto_open: bool = True
    auto_launch: bool = True
    reopen_closed: bool = True
    dead_table_minutes: int = 10
    close_dead_tables: bool = True
    client_path: str = None
    window_title_patterns: list = field(default_factory=list)
    check_interval_seconds: int = 15
    quiet_timeout_seconds: int = 0
    cooldown_seconds: int = 60
    max_rejoins_per_hour: int = 60
    rejoin_sequence_path: str = None
    rejoin_sequence: list = field(default_factory=list)
    start_rejoin_on_launch: bool = True
    client_launch_command: str = None
    client_window_patterns: list = field(default_factory=list)
    launch_cooldown_seconds: int = 120
    mode: str = "cdp"
    cdp_port: int = 9222
    cdp_profile_dir: str = None
    cdp_source_profile_dir: str = None
    cdp_copy_profile: bool = True
    cdp_launch_command: str = None
    cdp_foreground: bool = False
    cdp_start_timeout: int = 40
    cdp_lobby_timeout: int = 40
    targets: list = field(default_factory=list)


@dataclass
class DrainConfig:
    enabled: bool = False
    endpoint: str = None
    api_token: str = None
    timeout_seconds: float = 10
    max_attempts: int = 8
    queue_dir: str = None


@dataclass
class Config:
    log_path: str = None
    extra_log_paths: list = field(default_factory=list)
    out_dir: str = None
    ndjson_path: str = None
    poll_interval_seconds: float = 0.5
    backfill_on_first_run: bool = True
    write_per_hand_files: bool = True
    write_ndjson: bool = True
    ndjson_daily: bool = True
    compress_old_days: bool = True
    log_level: str = "INFO"
    alerts_enabled: bool = True
    alert_no_hands_minutes: int = 10
    restart_on_crash: bool = True
    update_check: bool = True
    update_repo: str = "kilobyte2007/handsaver"
    drain: DrainConfig = field(default_factory=DrainConfig)
    tables: TablesConfig = field(default_factory=TablesConfig)

    @property
    def hands_dir(self):
        return Path(os.path.expandvars(os.path.expanduser(
            self.out_dir or str(default_data_dir() / "hands"))))

    @property
    def ndjson_file(self):
        return Path(os.path.expandvars(os.path.expanduser(
            self.ndjson_path or str(default_data_dir() / "hands.ndjson"))))

    @property
    def state_file(self):
        return app_dir() / "state.json"

    @property
    def rejoin_file(self):
        if self.tables.rejoin_sequence_path:
            return Path(os.path.expandvars(os.path.expanduser(
                self.tables.rejoin_sequence_path)))
        return app_dir() / "rejoin_sequence.json"

    @classmethod
    def load(cls, path=None):
        path = Path(path) if path else app_dir() / "config.json"
        if path.exists():
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        else:
            raw = {}
        merged = _deep_merge(DEFAULT_CONFIG, raw)
        t = merged.pop("tables")
        d = merged.pop("drain")
        # Existing configs predate NLH support. Always include the built-in
        # patterns (preserving any the user added) so both game types are seen.
        base_patterns = DEFAULT_CONFIG["tables"]["window_title_patterns"]
        user_patterns = t.get("window_title_patterns") or []
        t["window_title_patterns"] = list(dict.fromkeys(
            list(base_patterns) + list(user_patterns)))
        # Configs written before the one-click fields existed had the table
        # keeper off by default. Turn it on so "just start the app" works.
        raw_tables = raw.get("tables", {})
        if isinstance(raw_tables, dict) and not any(
                k in raw_tables for k in ("max_tables", "games", "auto_open",
                                          "client_path")):
            t["enabled"] = True
            t["cooldown_seconds"] = 15
            t["max_rejoins_per_hour"] = 120
        # 20/hour was the old default; with overshoot fixed it only got in
        # the way of reopening closed tables.
        if t.get("max_rejoins_per_hour") == 20:
            t["max_rejoins_per_hour"] = 60
        obj = cls(drain=DrainConfig(**d), tables=TablesConfig(**t), **merged)
        obj._path = path
        return obj

    def save(self, path=None):
        """Persist current settings (used by the tray menu)."""
        path = Path(path) if path else getattr(self, "_path", None) or app_dir() / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2)
            f.write("\n")
        return path

    def to_dict(self):
        d = asdict(self)
        d["out_dir"] = str(self.hands_dir)
        d["ndjson_path"] = str(self.ndjson_file)
        # Never echo the token into show-config output or the log file.
        if d.get("drain", {}).get("api_token"):
            d["drain"]["api_token"] = "***"
        return d


def _deep_merge(base, override):
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def write_default_config(path=None):
    path = Path(path) if path else app_dir() / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with open(path, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
            f.write("\n")
    return path
