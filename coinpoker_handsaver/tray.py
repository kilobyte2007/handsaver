"""System-tray UI (Windows). Uses pystray + Pillow; imported lazily."""
import os
import subprocess
import threading


def make_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=12, fill=(24, 90, 60, 255),
                        outline=(255, 255, 255, 255), width=2)
    d.text((20, 16), "H", fill=(255, 255, 255, 255))
    d.polygon([(32, 38), (24, 48), (40, 48)], fill=(255, 255, 255, 255))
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


def run_tray(supervisor, logger, hidden=False):
    """Run the tray icon; blocks until Exit. `hidden` starts minimized."""
    try:
        import pystray
        from pystray import MenuItem as item
    except ImportError as e:
        logger.error("pystray is required for the tray app: %s", e)
        return False

    from . import autostart, dialogs
    from .config import app_dir

    icon = pystray.Icon("coinpoker-handsaver", make_image(),
                        title="CoinPoker Hand Saver")

    state = {"hidden": hidden}

    def status_text(icon=None, item=None):
        s = supervisor.status()
        mode = "PAUSED" if s["paused"] else ("RUNNING" if s["running"] else "STOPPED")
        tables = s.get("tables", {}).get("open_windows", 0)
        return "{} - {} hands; {} tables".format(mode, s["session_saved"], tables)

    def setup(ic):
        # pystray leaves the icon hidden when a setup callback is given; it is
        # our job to show it. Do it in `finally` so a bug building the menu
        # still leaves a visible (if menu-less) icon instead of a ghost process.
        try:
            _build(ic)
        except Exception:
            logger.exception("tray menu setup failed")
        finally:
            ic.visible = True

    def _build(ic):
        ic.title = status_text()

        def setting(name, value):
            setattr(supervisor.config.tables, name, value)
            try:
                supervisor.config.save()
            except Exception as e:
                logger.error("could not save config: %s", e)
            ic.title = status_text()

        def is_set(name, default):
            return getattr(supervisor.config.tables, name, default) == default

        def in_background(fn):
            """Run a menu action that shows a prompt off the tray's thread.

            Blocking the tray thread with a dialog stalls the icon, and the
            prompt can't take keyboard focus from there.
            """
            def wrapped(*_a):
                def run():
                    try:
                        fn()
                    except Exception:
                        logger.exception("tray dialog failed")
                threading.Thread(target=run, name="tray-dialog",
                                 daemon=True).start()
            return wrapped

        def toggle_saving(_icon, _item):
            supervisor.set_paused(not supervisor.paused)
            ic.title = status_text()

        def toggle_tables(*_a):
            cfg = supervisor.config.tables
            setting("enabled", not cfg.enabled)
            if cfg.enabled:
                supervisor.keeper.start()
            else:
                supervisor.keeper.stop()

        @in_background
        def custom_tables():
            value = dialogs.ask_integer(
                "Max open tables",
                "How many tables should stay open? (0 = uncapped)",
                initial=getattr(supervisor.config.tables, "max_tables", 20),
                minvalue=0, maxvalue=200)
            if value is not None:
                setting("max_tables", int(value))
                ic.notify("Tables", "Target: {}".format(value or "all tables"))

        def max_tables_menu():
            presets = [("All (uncapped)", 0), ("20 (default)", 20),
                       ("12", 12), ("8", 8), ("6", 6), ("4", 4), ("2", 2)]
            entries = [
                item(label, lambda *_a, v=v: setting("max_tables", v),
                     checked=lambda *_a, v=v: is_set("max_tables", v), radio=True)
                for label, v in presets
            ]
            entries.append(item("Custom…", custom_tables))
            return pystray.Menu(*entries)

        def games_menu():
            return pystray.Menu(
                item("Both", lambda *_a: setting("games", "both"),
                     checked=lambda *_a: is_set("games", "both"), radio=True),
                item("PLO only", lambda *_a: setting("games", "plo"),
                     checked=lambda *_a: is_set("games", "plo"), radio=True),
                item("NLH only", lambda *_a: setting("games", "nlh"),
                     checked=lambda *_a: is_set("games", "nlh"), radio=True),
            )

        def toggle_auto_open(*_a):
            setting("auto_open", not getattr(supervisor.config.tables, "auto_open", True))

        def toggle_reopen(*_a):
            setting("reopen_closed",
                    not getattr(supervisor.config.tables, "reopen_closed", True))

        def toggle_auto_launch(*_a):
            setting("auto_launch",
                    not getattr(supervisor.config.tables, "auto_launch", True))

        def refresh(*_a):
            keeper = supervisor.keeper
            cfg = supervisor.config.tables
            if not cfg.enabled:
                setting("enabled", True)
            if not (keeper.thread and keeper.thread.is_alive()):
                keeper.start()
            if keeper._cdp:
                try:
                    keeper._open_via_cdp()
                except Exception as e:
                    logger.error("table refresh failed: %s", e)
                    keeper.error = str(e)
            keeper.open_windows = keeper._count_open_tables(cfg)
            ic.title = status_text()
            ic.notify("Tables", "{} open".format(keeper.open_windows))

        @in_background
        def set_client_path():
            path = dialogs.ask_open_file(
                "Select CoinPoker executable",
                [("CoinPoker", "CoinPoker*.exe"),
                 ("Executables", "*.exe"), ("All files", "*.*")])
            if path:
                setting("client_path", path)
                ic.notify("Client", "Using {}".format(path))

        def save_config():
            try:
                supervisor.config.save()
            except Exception as e:
                logger.error("could not save config: %s", e)

        def toggle_drain(*_a):
            enabled = supervisor.drain.set_enabled(not supervisor.drain.enabled)
            save_config()
            ic.notify("Log drain", "enabled" if enabled else "disabled")

        @in_background
        def set_drain_endpoint():
            value = dialogs.ask_string(
                "Log drain endpoint", "POST URL for saved hands:",
                initial=supervisor.config.drain.endpoint or "")
            if value:
                supervisor.config.drain.endpoint = value.strip()
                save_config()
                if supervisor.config.drain.enabled:
                    # Also clears a pause caused by a bad token/URL.
                    supervisor.drain.start()
                ic.notify("Log drain", "Endpoint updated")

        @in_background
        def set_drain_token():
            value = dialogs.ask_string(
                "Log drain API token", "Bearer token:", show="*",
                initial=supervisor.config.drain.api_token or "")
            if value is not None:
                supervisor.config.drain.api_token = value.strip() or None
                save_config()
                supervisor.drain.resume()  # retry immediately with the new token
                ic.notify("Log drain", "Token updated")

        def drain_test(*_a):
            ok, detail = supervisor.drain.send_test()
            ic.notify("Drain test",
                      "accepted (HTTP {})".format(detail) if ok
                      else "failed: {}".format(detail))

        def drain_replay(*_a):
            n = supervisor.drain.replay_from_ndjson(
                supervisor.config.ndjson_file)
            ic.notify("Drain replay", "{} hands queued".format(n))

        def drain_status(*_a):
            s = supervisor.drain.stats()
            ic.notify("Log drain", "{} pending, {} sent, {} quarantined".format(
                s["pending"], s["sent"], s["quarantined"]))

        def backfill(*_a):
            n = supervisor.backfill_now()
            ic.notify("Backfill complete", "Saved {} new hands".format(n))

        def open_folder(*_a):
            folder = supervisor.config.hands_dir
            folder.mkdir(parents=True, exist_ok=True)
            try:
                os.startfile(str(folder))  # noqa: S606 (Windows only)
            except Exception:
                subprocess.Popen(["explorer", str(folder)])

        def open_log(*_a):
            try:
                os.startfile(str(app_dir() / "handsaver.log"))  # noqa: S606
            except Exception:
                pass

        def toggle_autostart(*_a):
            if autostart.status():
                ok, msg = autostart.uninstall()
            else:
                ok, msg = autostart.install()
            ic.notify("Auto-start", msg)

        def exit_app(*_a):
            # Only stop the icon here: run_tray then returns and the caller
            # shuts the supervisor down off the tray thread. Doing that work
            # here froze the menu, and any exception (swallowed by pystray)
            # skipped ic.stop() so the app never exited.
            logger.info("exit requested from tray")
            _exit_deadline(logger)
            try:
                ic.visible = False
            finally:
                ic.stop()

        ic.menu = pystray.Menu(
            item(status_text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            item("Pause / resume saving", toggle_saving),
            item("Enable / disable table keeper", toggle_tables,
                 checked=lambda *_a: supervisor.config.tables.enabled),
            item("Tables", pystray.Menu(
                item("Max open tables", max_tables_menu()),
                item("Games", games_menu()),
                item("Auto-open on start", toggle_auto_open,
                     checked=lambda *_a: getattr(
                         supervisor.config.tables, "auto_open", True)),
                item("Reopen closed tables", toggle_reopen,
                     checked=lambda *_a: getattr(
                         supervisor.config.tables, "reopen_closed", True)),
                item("Refresh now", refresh),
            )),
            item("Client", pystray.Menu(
                item("Auto-launch CoinPoker", toggle_auto_launch,
                     checked=lambda *_a: getattr(
                         supervisor.config.tables, "auto_launch", True)),
                item("Set executable path…", set_client_path),
            )),
            item("Log drain", pystray.Menu(
                item("Enable / disable", toggle_drain,
                     checked=lambda *_a: supervisor.config.drain.enabled),
                item("Set endpoint…", set_drain_endpoint),
                item("Set API token…", set_drain_token),
                item("Send test hand", drain_test),
                item("Replay all saved hands", drain_replay),
                item("Queue status", drain_status),
            )),
            pystray.Menu.SEPARATOR,
            item("Backfill now", backfill),
            item("Open hands folder", open_folder),
            item("Open log", open_log),
            item("Toggle auto-start at login", toggle_autostart),
            pystray.Menu.SEPARATOR,
            item("Exit", exit_app),
        )

    def refresh_title():
        while not supervisor.stop_event.is_set():
            icon.title = status_text()
            try:
                # pystray (Win32) builds the menu once; without this the
                # status line at the top keeps its first hand count.
                icon.update_menu()
            except Exception:
                pass
            supervisor.stop_event.wait(5)

    threading.Thread(target=refresh_title, name="tray-title", daemon=True).start()
    icon.run(setup=setup)
    return True
