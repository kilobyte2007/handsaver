"""Rotation-safe follower for the CoinPoker Electron log."""
import os
import threading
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


def find_rotated(log_path, identity):
    """The archived copy of a rotated log, found by its file identity.

    electron-log rotates by renaming main.log (e.g. to main.old.log or
    main.1.log). The renamed file keeps its inode, so we can locate it and
    read what was written after our last poll but before the rename.
    """
    folder = Path(log_path).parent
    try:
        entries = list(folder.iterdir())
    except OSError:
        return None
    for p in entries:
        if p == Path(log_path) or p.suffix == ".gz":
            continue
        try:
            if file_identity(p.stat()) == list(identity):
                return p
        except OSError:
            continue
    return None


class LogWatcher:
    # Read at most this much per pass so a huge backlog can't stall shutdown.
    CHUNK = 4 * 1024 * 1024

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

    def _read_from(self, path, pos, to_eof=False):
        """Feed complete lines from byte offset `pos`; return the new offset.

        A trailing line without a newline is still being written: leave it
        for the next pass instead of parsing half a JSON object. `to_eof`
        also flushes such a tail (used for a rotated file nobody writes to).
        """
        with open(path, "rb") as f:
            f.seek(pos)
            while not self.stop_event.is_set():
                data = f.read(self.CHUNK)
                if not data:
                    break
                end = data.rfind(b"\n")
                if end == -1:
                    if to_eof and len(data) < self.CHUNK:
                        end = len(data) - 1
                    else:
                        break
                complete = data[:end + 1]
                for raw in complete.splitlines():
                    if self.stop_event.is_set():
                        break
                    line = raw.decode("utf-8", errors="replace")
                    if line.strip():
                        self.on_line(line)
                        self.lines_seen += 1
                pos += len(complete)
                if len(data) > len(complete):
                    f.seek(pos)  # re-read the partial line next time
                    if not to_eof:
                        break
        return pos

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
            elif ident != identity:
                old = find_rotated(self.log_path, identity)
                if old is not None:
                    try:
                        self._read_from(old, pos, to_eof=True)
                        self.log.info("log rotated; finished %s", old.name)
                    except OSError as e:
                        self.log.warning("log rotated; could not finish %s: %s",
                                         old.name, e)
                else:
                    # CoinPoker gzips its archive straight away (main.1.log.gz),
                    # so only the last fraction of a second can be missed.
                    self.log.info("log rotated (archive already compressed)")
                pos = 0
                identity = ident
            elif st.st_size < pos:
                self.log.warning("log truncated; reading from start")
                pos = 0

            if st.st_size > pos:
                try:
                    pos = self._read_from(self.log_path, pos)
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
