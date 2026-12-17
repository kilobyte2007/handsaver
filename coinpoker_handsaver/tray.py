"""System-tray UI (Windows). Uses pystray + Pillow; imported lazily."""
import copy
import os
import subprocess
import threading
import time

from . import health as healthmod

COLORS = {
    healthmod.OK: (24, 130, 70),
    healthmod.WARN: (214, 150, 20),
    healthmod.ERROR: (200, 45, 45),
    "paused": (120, 120, 120),
}
REFRESH_SECONDS = 5
UPDATE_CHECK_DELAY = 30
UPDATE_CHECK_EVERY = 24 * 3600


def make_image(level=healthmod.OK):
    from PIL import Image, ImageDraw
    fill = COLORS.get(level, COLORS[healthmod.OK]) + (255,)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=12, fill=fill,
                        outline=(255, 255, 255, 255), width=2)
    # A simple playing-card "H" mark, readable at 16px.
    d.rectangle((18, 16, 24, 48), fill=(255, 255, 255, 255))
    d.rectangle((40, 16, 46, 48), fill=(255, 255, 255, 255))
    d.rectangle((24, 29, 40, 35), fill=(255, 255, 255, 255))
    return img


EXIT_DEADLINE_SECONDS = 20


def _exit_deadline(logger, seconds=EXIT_DEADLINE_SECONDS):
    """Kill the process if a clean shutdown hasn't finished in time."""
    def force():
        logger.warning("shutdown took over %ss; forcing exit", seconds)
        for h in logger.handlers:
            try:
                h.flush()
            except Exception:
                pass
        os._exit(0)

    t = threading.Timer(seconds, force)
    t.daemon = True
    t.start()


def _open_path(path):
    try:
        os.startfile(str(path))  # noqa: S606 (Windows only)
    except AttributeError:
        subprocess.Popen(["open", str(path)])
    except OSError:
        subprocess.Popen(["explorer", str(path)])


def status_lines(snap, config):
    """The read-only status block at the top of the menu (pure; tested)."""
    s, h = snap["status"], snap["health"]
    lines = []
    if s.get("paused"):
        lines.append("Saving paused")
    elif h.level == healthmod.OK:
        lines.append("All good")
    for p in h.problems:
        if p.key != "paused":
            lines.append(("Problem: " if p.level == healthmod.ERROR else "Warning: ")
                         + p.message)
    last = s.get("last_hand_at")
    lines.append("Saved {:,} hands this session - last {}".format(
        s.get("session_saved", 0),
        healthmod.ago(time.time() - last) if last else "none yet"))
    t = s.get("tables") or {}
    if config.tables.enabled:
        target = t.get("max_tables") or "all"
        n = s.get("open_tables", t.get("open_windows", 0))
        line = "Tables: {} open (target {})".format(n, target)
        keeper = str(t.get("status") or "")
        if isinstance(target, int) and n < target and keeper not in (
                "", "monitoring", "opened tables"):
            line += " - " + keeper
        lines.append(line)
    else:
        lines.append("Tables: not managed")
    d = s.get("drain") or {}
    if d.get("enabled"):
        lines.append("Log drain: {:,} queued - {:,} sent{}".format(
            d.get("pending", 0), d.get("sent", 0),
            " - PAUSED" if d.get("paused") else ""))
    else:
        lines.append("Log drain: off")
    return lines


def settings_values(config, autostart_on):
    t, d = config.tables, config.drain
    return {
        "autostart": bool(autostart_on),
        "alerts_enabled": config.alerts_enabled,
        "alert_no_hands_minutes": config.alert_no_hands_minutes,
        "update_check": config.update_check,
        "tables_enabled": t.enabled,
        "max_tables": t.max_tables,
        "games": t.games,
        "min_big_blind_plo": t.min_big_blind_plo,
        "min_big_blind_nlh": t.min_big_blind_nlh,
        "auto_open": t.auto_open,
        "reopen_closed": t.reopen_closed,
        "close_dead_tables": t.close_dead_tables,
        "auto_launch": t.auto_launch,
        "client_path": t.client_path or "",
        "drain_enabled": d.enabled,
        "drain_endpoint": d.endpoint or "",
        "drain_token": d.api_token or "",
        "write_per_hand_files": config.write_per_hand_files,
    }


def apply_settings(supervisor, new, autostart=None, logger=None):
    """Apply edited settings to the running app and save them.

    Returns a list of short descriptions of what changed.
    """
    cfg = supervisor.config
    t, d = cfg.tables, cfg.drain
    changed = []

    if autostart is not None and bool(new["autostart"]) != bool(autostart.status()):
        ok, msg = autostart.install() if new["autostart"] else autostart.uninstall()
        changed.append(msg)

    for key in ("alerts_enabled", "alert_no_hands_minutes", "update_check",
                "write_per_hand_files"):
        if getattr(cfg, key) != new[key]:
            setattr(cfg, key, new[key])
            changed.append(key)

    table_map = {"max_tables": "max_tables", "games": "games",
                 "min_big_blind_plo": "min_big_blind_plo",
                 "min_big_blind_nlh": "min_big_blind_nlh",
                 "auto_open": "auto_open", "reopen_closed": "reopen_closed",
                 "auto_launch": "auto_launch",
                 "close_dead_tables": "close_dead_tables"}
    for src, dst in table_map.items():
        if getattr(t, dst) != new[src]:
            setattr(t, dst, new[src])
            changed.append(dst)
    client = new["client_path"] or None
    if t.client_path != client:
        t.client_path = client
        changed.append("client_path")
    if t.enabled != bool(new["tables_enabled"]):
        t.enabled = bool(new["tables_enabled"])
        changed.append("tables_enabled")
        if t.enabled:
            supervisor.keeper.start()
        else:
            supervisor.keeper.stop()

    endpoint, token = new["drain_endpoint"] or None, new["drain_token"] or None
    drain_changed = (d.endpoint != endpoint or d.api_token != token)
    d.endpoint, d.api_token = endpoint, token
    if d.enabled != bool(new["drain_enabled"]):
        supervisor.drain.set_enabled(bool(new["drain_enabled"]))
        changed.append("drain_enabled")
    elif drain_changed and d.enabled:
        supervisor.drain.start()   # starts the worker or wakes it
        supervisor.drain.resume()  # clears a token-rejection pause
    if drain_changed:
        changed.append("drain")

    try:
        cfg.save()
    except Exception as e:
        if logger:
            logger.error("could not save config: %s", e)
    return changed


def run_tray(supervisor, logger, hidden=False):
    """Run the tray icon; blocks until Exit."""
    try:
        import pystray
        from pystray import MenuItem as item
    except ImportError as e:
        logger.error("pystray is required for the tray app: %s", e)
        return False

    from . import __version__, autostart, diagnostics, dialogs, updates
    from .config import app_dir

    cfg = supervisor.config
    icon = pystray.Icon("coinpoker-handsaver", make_image(),
                        title="CoinPoker Hand Saver")
    snap = {"status": supervisor.status(), "health": healthmod.Health(),
            "level": None, "update": None}
    snap_lock = threading.Lock()

    def notify(title, message):
        try:
            icon.notify(message, title)  # pystray: notify(message, title)
        except Exception:
            pass

    alerter = healthmod.Alerter(notify)

    def in_background(fn):
        """Run a menu action off the tray's thread (dialogs, slow calls)."""
        def wrapped(*_a):
            def run():
                try:
                    fn()
                except Exception:
                    logger.exception("tray action failed")
            threading.Thread(target=run, name="tray-action", daemon=True).start()
        return wrapped

    # -- live state ---------------------------------------------------------
    def refresh():
        status = supervisor.status()
        h = healthmod.evaluate(status, cfg)
        level = "paused" if status.get("paused") else h.level
        with snap_lock:
            snap.update(status=status, health=h)
            changed_level = level != snap["level"]
            snap["level"] = level
        if changed_level:
            icon.icon = make_image(level)
        tables = status.get("open_tables", 0)
        icon.title = "Hand Saver - {:,} hands - {} tables{}".format(
            status.get("session_saved", 0), tables,
            "" if h.level == healthmod.OK else " - needs attention")[:127]
        alerter.update(h, enabled=cfg.alerts_enabled)
        try:
            # pystray (Win32) builds the menu once; rebuild for live numbers.
            icon.update_menu()
        except Exception:
            pass

    def refresh_loop():
        while not supervisor.stop_event.is_set():
            try:
                refresh()
            except Exception:
                logger.exception("tray refresh failed")
            supervisor.stop_event.wait(REFRESH_SECONDS)

    def update_loop():
        if supervisor.stop_event.wait(UPDATE_CHECK_DELAY):
            return
        while not supervisor.stop_event.is_set():
            if cfg.update_check:
                found = updates.check(cfg.update_repo)
                if found and (snap["update"] or {}).get("version") != found["version"]:
                    snap["update"] = found
                    notify("Update available",
                           "Version {} is available".format(found["version"]))
                    icon.update_menu()
            if supervisor.stop_event.wait(UPDATE_CHECK_EVERY):
                return

    # -- actions ------------------------------------------------------------
    def toggle_pause(*_a):
        supervisor.set_paused(not supervisor.paused)
        refresh()

    @in_background
    def open_tables_now():
        keeper = supervisor.keeper
        if not cfg.tables.enabled:
            cfg.tables.enabled = True
            cfg.save()
        if not (keeper.thread and keeper.thread.is_alive()):
            keeper.start()
        if keeper._cdp:
            keeper._open_via_cdp()
        refresh()
        notify("Tables", "{} open".format(supervisor.status().get("open_tables", 0)))

    def test_drain(endpoint, token):
        from .drain import Drain
        trial = copy.deepcopy(cfg)
        trial.drain.endpoint, trial.drain.api_token = endpoint or None, token or None
        trial.drain.enabled = True
        return Drain(trial, logger).send_test()

    @in_background
    def open_settings():
        new = dialogs.settings_window(
            settings_values(cfg, autostart.status()), test_drain=test_drain,
            version=__version__)
        if new is None:
            return
        changed = apply_settings(supervisor, new, autostart=autostart,
                                 logger=logger)
        refresh()
        notify("Settings", "Saved" if changed else "No changes")

    @in_background
    def drain_test():
        ok, detail = supervisor.drain.send_test()
        notify("Log drain test",
               "Accepted (HTTP {})".format(detail) if ok else "Failed: {}".format(detail))

    @in_background
    def drain_replay():
        n = supervisor.drain.replay_all(cfg.ndjson_file)
        notify("Log drain", "{:,} saved hands queued to send again".format(n))

    def drain_resume(*_a):
        supervisor.drain.resume()
        refresh()

    @in_background
    def backfill():
        n = supervisor.backfill_now()
        notify("Backfill complete", "Saved {:,} new hands".format(n))

    def open_folder(*_a):
        folder = cfg.hands_dir
        folder.mkdir(parents=True, exist_ok=True)
        _open_path(folder)

    def open_log(*_a):
        _open_path(app_dir() / "handsaver.log")

    @in_background
    def export_diagnostics():
        path = diagnostics.build(supervisor, health=snap["health"])
        notify("Diagnostics saved", str(path))
        diagnostics.reveal(path)

    @in_background
    def check_updates():
        found = updates.check(cfg.update_repo)
        snap["update"] = found
        notify("Updates", "Version {} is available".format(found["version"])
               if found else "You have the latest version ({})".format(__version__))
        icon.update_menu()

    def open_update(*_a):
        import webbrowser
        if snap["update"]:
            webbrowser.open(snap["update"]["url"])

    def exit_app(*_a):
        # Only stop the icon here: run_tray then returns and the caller
        # shuts the supervisor down off the tray thread.
        logger.info("exit requested from tray")
        _exit_deadline(logger)
        try:
            icon.visible = False
        finally:
            icon.stop()

    # -- menu ---------------------------------------------------------------
    def build_menu():
        with snap_lock:
            lines = status_lines(snap, cfg)
            update = snap["update"]
            drain_paused = (snap["status"].get("drain") or {}).get("paused")
        entries = [item(line, None, enabled=False) for line in lines]
        entries.append(pystray.Menu.SEPARATOR)
        entries.append(item("Resume saving" if supervisor.paused else "Pause saving",
                            toggle_pause))
        entries.append(item("Open tables now", open_tables_now,
                            enabled=lambda *_a: bool(supervisor.keeper._cdp)))
        entries.append(item("Settings...", open_settings, default=True))
        entries.append(pystray.Menu.SEPARATOR)
        entries.append(item("Open hands folder", open_folder))
        entries.append(item("Open app log", open_log))
        drain_items = [item("Send test hand", drain_test),
                       item("Resend all saved hands", drain_replay)]
        if drain_paused:
            drain_items.insert(0, item("Resume sending", drain_resume))
        entries.append(item("Log drain", pystray.Menu(*drain_items)))
        entries.append(item("Help", pystray.Menu(
            item("Export diagnostics...", export_diagnostics),
            item("Re-read the whole CoinPoker log", backfill),
            item("Check for updates", check_updates),
            item("Version {}".format(__version__), None, enabled=False),
        )))
        if update:
            entries.append(item("Download version {}".format(update["version"]),
                                open_update))
        entries.append(pystray.Menu.SEPARATOR)
        entries.append(item("Exit", exit_app))
        return entries

    def setup(ic):
        # pystray leaves the icon hidden when a setup callback is given.
        try:
            ic.menu = pystray.Menu(build_menu)
            refresh()
        except Exception:
            logger.exception("tray menu setup failed")
        finally:
            ic.visible = True
        # Start live updates only once the icon exists.
        for target, name in ((refresh_loop, "tray-refresh"),
                             (update_loop, "update-check")):
            threading.Thread(target=target, name=name, daemon=True).start()

    icon.run(setup=setup)
    return True
