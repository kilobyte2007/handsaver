"""Ties the watcher, storage and table keeper together and keeps them alive."""
import logging
import os
import threading
import time
from pathlib import Path

from .config import app_dir, resolve_log_path
from .drain import Drain
from .hands import Assembler
from .logwatch import LogWatcher
from .opentables import OpenTables
from .storage import HandStore, State
from .tables import TableKeeper


class Supervisor:
    def __init__(self, config, logger=None):
        self.config = config
        self.log = logger or logging.getLogger("handsaver")
        self.state = State(config.state_file)
        self.drain = Drain(config, self.log)
        self.store = HandStore(config, self.state, self.log, drain=self.drain)
        self.asm = Assembler(self.store.save, self.state.is_saved)
        self.log_path = None
        self.watcher = None
        self.keeper = TableKeeper(config, self.state, self.log,
                                  log_path=self.config.log_path)
        self.open_tables = OpenTables()
        self.open_tables.is_caught_up = (
            lambda: bool(self.watcher and self.watcher.status == "watching"))
        self.open_tables.on_change = lambda rooms: self.log.info(
            "open tables (%d): %s", len(rooms), "; ".join(sorted(rooms)) or "none")
        if self.keeper._cdp:
            self.keeper._cdp.tracker = self.open_tables
        self.stop_event = threading.Event()
        self.monitor_thread = None
        self.paused = False
        self._persist_thread = None

    def start(self):
        self.started_at = time.time()
        app_dir().mkdir(parents=True, exist_ok=True)
        self.config.hands_dir.mkdir(parents=True, exist_ok=True)
        self.config.ndjson_file.parent.mkdir(parents=True, exist_ok=True)

        found = resolve_log_path(self.config)
        if not found:
            self.log.error("CoinPoker log not found. Set log_path in config.json.")
            self.log.error("Candidates checked include %%APPDATA%%\\CoinPoker\\logs\\main.log")
        elif not self._resume_open_hand():
            self._use_log(found)

        self.keeper.start()
        self.drain.start()

        self._persist_thread = threading.Thread(target=self._persist_loop,
                                                name="state-persist", daemon=True)
        self._persist_thread.start()
        self.monitor_thread = threading.Thread(target=self._monitor_loop,
                                               name="supervisor", daemon=True)
        self.monitor_thread.start()

    # A log must be this much fresher than the one being watched before we
    # switch, so two clients writing at once don't make us flip-flop.
    LOG_SWITCH_GRACE_SECONDS = 60

    def _should_switch(self, found):
        if not self.log_path:
            return True
        if Path(found) == Path(self.log_path):
            return False
        try:
            current = os.stat(self.log_path).st_mtime
        except OSError:
            return True  # the watched log is gone
        try:
            newer = os.stat(found).st_mtime
        except OSError:
            return False
        return newer - current > self.LOG_SWITCH_GRACE_SECONDS

    def _use_log(self, path):
        """Point the watcher (and the CDP open-confirmation) at ``path``."""
        path = Path(path)
        if self.watcher:
            self.watcher.stop()
            # Hands half-read from the old log would never complete.
            self.asm.flush_all()
            self.log.info("switching to newer CoinPoker log: %s (was %s)",
                          path, self.log_path)
        else:
            self.log.info("using log: %s", path)
        self.log_path = path
        self.keeper.log_path = str(path)
        if self.keeper._cdp:
            self.keeper._cdp.log_path = path
        self.watcher = LogWatcher(
            path, self._on_line, self.state, self.log,
            poll_interval=self.config.poll_interval_seconds,
            backfill_on_first_run=self.config.backfill_on_first_run,
        )
        self.watcher.start()

    def _on_line(self, line):
        try:
            self.open_tables.feed_line(line)  # even when paused
        except Exception as e:
            self.log.debug("open-table tracking failed: %s", e)
        if self.paused:
            return
        try:
            self.asm.feed_line(line)
        except Exception as e:
            self.log.exception("failed to process log line: %s", e)

    def _resume_open_hand(self):
        """No-op placeholder: open-but-unfinished hands are flushed at shutdown.

        Keeping partially assembled hands across restarts is unnecessary because
        the log backfill (or stored offset) replays them on the next start.
        """
        return False

    def _persist_loop(self):
        while not self.stop_event.wait(5):
            try:
                self.state.persist()
            except Exception as e:
                self.log.error("state persist failed: %s", e)

    def _monitor_loop(self):
        """Restart worker threads and keep looking for a log that wasn't there."""
        while not self.stop_event.wait(10):
            if self.paused:
                continue
            try:
                # CoinPoker may start writing a different main.log (e.g. once
                # the CDP opener relaunches it with its own profile): follow it.
                found = resolve_log_path(self.config)
                if found and self._should_switch(found):
                    self._use_log(found)
                elif not self._watcher_alive() and self.watcher:
                    self.log.warning("starting/restarting log watcher")
                    self.watcher.start()
                if (self.config.tables.enabled and self.keeper.thread and
                        not self.keeper.thread.is_alive()):
                    self.log.warning("table keeper stopped unexpectedly; restarting")
                    self.keeper.start()
                if (self.drain.enabled and self.drain.thread and
                        not self.drain.thread.is_alive()):
                    self.log.warning("log drain stopped unexpectedly; restarting")
                    self.drain.thread = None
                    self.drain.start()
                evicted = self.asm.evict_stale(self.STALE_HAND_SECONDS)
                if evicted:
                    self.log.info("flushed %d hand(s) that stopped receiving "
                                  "events", evicted)
                self._maybe_log_summary()
            except Exception as e:
                self.log.error("supervisor monitor error: %s", e)

    STALE_HAND_SECONDS = 600
    SUMMARY_SECONDS = 300

    def _maybe_log_summary(self, now=None):
        """One line every 5 minutes instead of a log line per delivered hand."""
        now = now or time.time()
        last = getattr(self, "_summary_at", None)
        if last is None:
            self._summary_at, self._summary_base = now, self._summary_counts()
            return
        if now - last < self.SUMMARY_SECONDS:
            return
        saved, sent = self._summary_counts()
        d = self.drain.stats() if self.drain.enabled else None
        self.log.info(
            "last %d min: %d hands saved%s; %d tables open",
            round((now - last) / 60), saved - self._summary_base[0],
            "; drain sent {}, {} queued, {} quarantined".format(
                sent - self._summary_base[1], d["pending"], d["quarantined"])
            if d else "",
            len(self.open_tables.open_rooms()))
        self._summary_at, self._summary_base = now, (saved, sent)

    def _summary_counts(self):
        return self.store.count, self.drain.sent

    def stop(self):
        """Shut everything down; one failing step must not skip the rest."""
        if self.stop_event.is_set() and getattr(self, "_stopped", False):
            return
        self.stop_event.set()
        steps = [
            ("log watcher", lambda: self.watcher and self.watcher.stop()),
            ("table keeper", self.keeper.stop),
            ("final flush", self.asm.flush_all),
            ("state save", lambda: self.state.persist(force=True)),
            # Stop last: the flush may have spooled more hands for the worker.
            ("log drain", self.drain.stop),
        ]
        for name, step in steps:
            try:
                step()
            except Exception:
                self.log.exception("%s failed during shutdown", name)
        self._stopped = True
        self.log.info("stopped. hands saved this session: %d", self.store.count)

    def set_paused(self, paused):
        self.paused = bool(paused)
        self.log.info("saving %s", "paused" if self.paused else "resumed")

    def backfill_now(self):
        """One-shot parse of the current log (uses the same dedup state)."""
        if not self.log_path:
            self.log_path = resolve_log_path(self.config)
        if not self.log_path or not os.path.exists(self.log_path):
            self.log.error("log not found: %s", self.log_path)
            return 0
        before = self.store.count
        with open(self.log_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip():
                    self._on_line(line)
        self.asm.flush_all()
        self.state.persist(force=True)
        saved = self.store.count - before
        self.log.info("backfill saved %d hands", saved)
        return saved

    def status(self):
        s = self.store.stats()
        s.update({
            "running": not self.stop_event.is_set(),
            "started_at": getattr(self, "started_at", None),
            "open_tables": len(self.open_tables.open_rooms()),
            "paused": self.paused,
            "log_path": str(self.log_path) if self.log_path else None,
            "log_status": self.watcher.status if self.watcher else "no log",
            "log_error": self.watcher.error if self.watcher else None,
            "lines_seen": self.watcher.lines_seen if self.watcher else 0,
            "tables": self.keeper.stats(),
            "drain": self.drain.stats(),
        })
        return s

    # Convenience for the monitor thread.
    def _watcher_alive(self):
        return bool(self.watcher and self.watcher.thread and self.watcher.thread.is_alive())
