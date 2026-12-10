#!/usr/bin/env python3
"""CoinPoker Hand Saver - always-on Windows edition.

Usage:
    main.py                       start with tray icon (default)
    main.py run --hidden          start minimized to tray
    main.py headless              no tray (console/service mode)
    main.py backfill              parse current log once
    main.py drain-status          show log-drain config and queue state
    main.py drain-test            send a test hand to the drain endpoint
    main.py drain-replay          re-enqueue hands from ndjson
    main.py record                record a table-rejoin click sequence
    main.py install-autostart     run at Windows login
    main.py uninstall-autostart
    main.py autostart-status
    main.py show-config           print effective config + detected log
"""
import argparse
import json
import os
import signal
import sys
from pathlib import Path

from coinpoker_handsaver import __version__
from coinpoker_handsaver.config import (Config, app_dir, detect_log_paths,
                                        detect_client_paths, resolve_client_path,
                                        resolve_log_path, write_default_config)
from coinpoker_handsaver.logging_setup import setup_logger
from coinpoker_handsaver.supervisor import Supervisor


def build_parser():
    p = argparse.ArgumentParser(description="CoinPoker Hand Saver v" + __version__)
    p.add_argument("--config", help="path to config.json")
    p.add_argument("--restarted", action="store_true", help=argparse.SUPPRESS)
    # Top-level too, so older "exe --hidden" auto-start entries still work.
    p.add_argument("--hidden", action="store_true", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="command")

    run = sub.add_parser("run", help="run with system-tray icon")
    run.add_argument("--hidden", action="store_true", help="start minimized to tray")

    sub.add_parser("headless", help="run without tray (console/service mode)")
    sub.add_parser("backfill", help="parse the current log once and exit")

    sub.add_parser("drain-status", help="show HTTP drain config and queue state")
    sub.add_parser("drain-test", help="send one synthetic hand to the drain endpoint")
    replay = sub.add_parser("drain-replay",
                            help="re-enqueue hands from ndjson for delivery")
    replay.add_argument("--file", help="one ndjson file (default: every saved day)")

    rec = sub.add_parser("record", help="record a rejoin sequence")
    rec.add_argument("--finish-key", default="f10", help="key that stops recording (default: f10)")
    rec.add_argument("--output", help="where to save the sequence")

    cdp = sub.add_parser("cdp-status", help="check the DevTools connection and lobby")
    cdp.add_argument("--rows", action="store_true", help="list lobby table rows")

    op = sub.add_parser("open-tables", help="open tables via CDP (observe mode)")
    op.add_argument("--room", action="append", default=[],
                    help="room-name pattern to open (repeatable; overrides config targets)")
    op.add_argument("--filter", help="lobby filter tab, e.g. PLO or NLH")
    op.add_argument("--games", choices=["both", "plo", "nlh"],
                    help="which game types to open (default: config)")
    op.add_argument("--limit", type=int,
                    help="max tables to open; 0 = uncapped (default: config)")

    sub.add_parser("install-autostart")
    sub.add_parser("uninstall-autostart")
    sub.add_parser("autostart-status")
    sub.add_parser("show-config")
    return p


def _logger(cfg):
    return setup_logger(cfg.log_level)


def cmd_run(args, cfg, log):
    from coinpoker_handsaver.tray import run_tray
    sup = Supervisor(cfg, log)
    sup.start()
    try:
        if run_tray(sup, log, hidden=args.hidden):
            return 0
        log.warning("tray icon unavailable; staying alive in headless mode")
        while not sup.stop_event.wait(1):
            pass
        return 0
    finally:
        sup.stop()


def cmd_headless(args, cfg, log):
    sup = Supervisor(cfg, log)
    sup.start()

    def on_signal(*_):
        log.info("shutdown signal received")
        sup.stop()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    log.info("running headless; press Ctrl-C to stop")
    try:
        while not sup.stop_event.wait(1):
            pass
    finally:
        sup.stop()
    return 0


def cmd_backfill(args, cfg, log):
    sup = Supervisor(cfg, log)
    n = sup.backfill_now()
    log.info("done (%d hands saved)", n)
    return 0


def cmd_drain_status(args, cfg, log):
    from coinpoker_handsaver.drain import Drain
    print(json.dumps(Drain(cfg, log).stats(), indent=2))
    return 0


def cmd_drain_test(args, cfg, log):
    from coinpoker_handsaver.drain import Drain
    ok, detail = Drain(cfg, log).send_test()
    log.info("drain test: %s (HTTP %s)", "accepted" if ok else "rejected", detail)
    return 0 if ok else 1


def cmd_drain_replay(args, cfg, log):
    from coinpoker_handsaver.drain import Drain
    drain = Drain(cfg, log)
    if args.file:
        path = Path(args.file)
        if not path.exists():
            log.error("no such file: %s", path)
            return 1
        n = drain.replay_from_ndjson(path)
    else:
        n = drain.replay_all(cfg.ndjson_file)
    log.info("re-enqueued %d hands; start the app (or run drain-status) to send",
             n)
    return 0


def cmd_record(args, cfg, log):
    from coinpoker_handsaver.tables import record_sequence
    path = args.output or str(cfg.rejoin_file)
    try:
        record_sequence(path, finish_key=args.finish_key, logger=log)
    except RuntimeError as e:
        log.error("%s", e)
        return 1
    return 0


def _cdp_opener(cfg, log):
    from coinpoker_handsaver.cdp import CdpTableOpener
    from coinpoker_handsaver.config import app_dir, resolve_log_path
    return CdpTableOpener(cfg.tables, resolve_log_path(cfg), log, app_dir=app_dir())


def cmd_cdp_status(args, cfg, log):
    from coinpoker_handsaver.cdp import CdpError
    opener = _cdp_opener(cfg, log)
    try:
        status = opener.status()
        print(json.dumps(status, indent=2))
        if args.rows and opener.client.available():
            if not opener._wait_for_lobby():
                print("lobby not loaded")
                return 1
            print(json.dumps(opener._rows(), indent=2))
    except CdpError as e:
        log.error("CDP error: %s", e)
        return 1
    return 0


def cmd_open_tables(args, cfg, log):
    from coinpoker_handsaver.cdp import CdpError
    opener = _cdp_opener(cfg, log)
    try:
        if not opener.ensure_client():
            log.error("no CDP client on port %s", cfg.tables.cdp_port)
            return 1
        if not opener._wait_for_lobby():
            log.error("lobby did not load")
            return 1
        targets = args.room or cfg.tables.targets
        if targets:
            opened = opener.open_targets(targets, args.filter or args.games)
        else:
            games = args.games or getattr(cfg.tables, "games", "both")
            limit = args.limit if args.limit is not None else getattr(cfg.tables, "max_tables", 20)
            opened = opener.open_all(limit=limit, games=games)
        log.info("opened %d table(s): %s", len(opened), ", ".join(opened) or "none")
        log.info("currently open: %d", len(opener._read_open_rooms()))
        return 0 if opened else 1
    except CdpError as e:
        log.error("CDP error: %s", e)
        return 1


def cmd_autostart(args, cfg, log):
    from coinpoker_handsaver import autostart
    cmd = args.command
    if cmd == "install-autostart":
        ok, msg = autostart.install()
    elif cmd == "uninstall-autostart":
        ok, msg = autostart.uninstall()
    else:
        value = autostart.status()
        print(value or "not installed")
        return 0
    print(msg)
    return 0 if ok else 1


def cmd_show_config(args, cfg, log):
    lines = []

    def emit(s=""):
        lines.append(s)
        print(s)

    found = resolve_log_path(cfg)
    emit("config paths:")
    emit("  config:      {}".format(app_dir() / "config.json"))
    emit("  state:       {}".format(cfg.state_file))
    emit("  hands:       {}".format(cfg.hands_dir))
    emit("  ndjson:      {}".format(cfg.ndjson_file))
    emit("  rejoin:      {}".format(cfg.rejoin_file))
    emit("  drain queue: {}".format(app_dir() / "drain-queue"))
    emit("log file:     {}".format(found or "NOT FOUND"))
    emit("client exe:   {}".format(resolve_client_path(cfg) or "NOT FOUND"))
    emit("candidates:")
    for p in detect_log_paths():
        emit("  {}{}".format(p, "  <-- exists" if p.exists() else ""))
    emit("effective config:")
    emit(json.dumps(cfg.to_dict(), indent=2))
    # Also write to the log file so the output is visible in a --noconsole build.
    for line in lines:
        log.info("%s", line)
    return 0


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        args.command = "run"

    write_default_config(getattr(args, "config", None))
    cfg = Config.load(getattr(args, "config", None))
    log = _logger(cfg)

    # Two always-on copies would tail the same log, race on state.json and
    # double-post to the drain. One-shot commands may run alongside.
    if args.command in ("run", "headless"):
        from coinpoker_handsaver import singleinstance
        # After a crash restart the old process may still be exiting.
        if not singleinstance.acquire(wait_seconds=20 if args.restarted else 0):
            log.warning("another instance is already running; exiting")
            if args.command == "run":
                singleinstance.notify_already_running()
            return 0

    log.info("CoinPoker Hand Saver v%s starting", __version__)

    handlers = {
        "run": cmd_run,
        "headless": cmd_headless,
        "backfill": cmd_backfill,
        "drain-status": cmd_drain_status,
        "drain-test": cmd_drain_test,
        "drain-replay": cmd_drain_replay,
        "record": cmd_record,
        "cdp-status": cmd_cdp_status,
        "open-tables": cmd_open_tables,
        "install-autostart": cmd_autostart,
        "uninstall-autostart": cmd_autostart,
        "autostart-status": cmd_autostart,
        "show-config": cmd_show_config,
    }
    from coinpoker_handsaver import crash
    crash.install_hooks(log)
    try:
        return handlers[args.command](args, cfg, log)
    except Exception:
        log.critical("fatal error in %s", args.command, exc_info=True)
        crash.write_report(*sys.exc_info(), context=args.command)
        if (args.command in ("run", "headless") and cfg.restart_on_crash
                and crash.can_restart()):
            crash.relaunch(sys.argv[1:] if argv is None else list(argv), log)
        return 1


if __name__ == "__main__":
    sys.exit(main())
