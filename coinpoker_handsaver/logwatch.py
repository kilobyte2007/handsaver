"""Rotation-safe follower for the CoinPoker Electron log."""
import os
import threading
import time
from pathlib import Path


def file_identity(st):
    """Identity used to detect log rotation.

    Only device + inode are stable while a file is appended to.  mtime and
    ctime both change on every write on macOS (and often on Windows too), so
    including them makes every poll look like a rotation and re-reads the log
    from offset 0.  A real rotation still changes the inode; an in-place
    truncation is caught by the ``st_size < pos`` check in ``_run``.
    """
    return [st.st_dev, st.st_ino]


class LogWatcher:
    def __init__(self, log_path, on_line, state, logger, poll_interval=0.5,
                 backfill_on_first_run=True):
        self.log_path = Path(log_path)
        self.on_line = on_line
        self.state = state
        self.log = logger
        self.poll_interval = poll_interval
        self.backfill_on_first_run = backfill_on_first_run
        self.stop_event = threading.Event()
        self.thread = None
        self.status = "stopped"
        self.error = None
        self.lines_seen = 0

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="log-watcher", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=5)

    def _run(self):
        self.status = "starting"
        pos = None
        identity = None
        first = True
        self.log.info("watching %s", self.log_path)
        while not self.stop_event.is_set():
            try:
                st = self.log_path.stat()
            except FileNotFoundError:
                self.status = "waiting for log file"
                self.stop_event.wait(1.0)
                continue
            except OSError as e:
                self.error = str(e)
                self.status = "error"
                self.stop_event.wait(1.0)
                continue

            ident = file_identity(st)
            if first:
                saved_offset = self.state.offset if self.state.identity == ident else 0
                if saved_offset > 0 and st.st_size >= saved_offset:
                    pos = saved_offset
                    self.log.info("resuming log at offset %d", pos)
                elif self.backfill_on_first_run:
                    pos = 0
                    self.log.info("backfilling log from start")
                else:
                    pos = st.st_size
                    self.log.info("starting at end of log")
                identity = ident
                first = False
            elif ident != identity or st.st_size < pos:
                self.log.warning("log rotated or truncated; reopening from start")
                pos = 0
                identity = ident

            if st.st_size > pos:
                try:
                    with open(self.log_path, encoding="utf-8", errors="replace") as f:
                        f.seek(pos)
                        for line in f:
                            if self.stop_event.is_set():
                                break
                            if line.strip():
                                self.on_line(line)
                                self.lines_seen += 1
                        pos = f.tell()
                    self.state.set_cursor(pos, identity)
                    self.status = "watching"
                    self.error = None
                except OSError as e:
                    self.error = str(e)
                    self.status = "error"
            else:
                self.status = "watching"

            self.stop_event.wait(self.poll_interval)
        self.status = "stopped"
