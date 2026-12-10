"""Persistent state and hand storage.

State tracks which hands have been saved and where we are in the log, so a
restart (or a crash) never duplicates hands and never loses the tail position.

The saved-hand index lives in its own append-only file (``saved.idx``) and is
capped, so state.json stays tiny and cheap to rewrite every few seconds even
after hundreds of thousands of hands.
"""
import gzip
import json
import os
import re
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from datetime import date
from pathlib import Path

# Dedup only has to cover hands that can still be re-read from a log on disk;
# this is far more than CoinPoker keeps.
MAX_SAVED = 100_000


class State:
    def __init__(self, path, max_saved=MAX_SAVED):
        self.path = Path(path)
        self.index_path = self.path.with_name("saved.idx")
        self.max_saved = max_saved
        self.lock = threading.RLock()
        self.saved = OrderedDict()   # (room, hand_id) -> None, oldest first
        self.offset = 0
        self.identity = None
        self.last_hand_at = None
        self._dirty = False
        self._index_lines = 0
        self._load()

    # -- load / migrate -----------------------------------------------------
    def _load(self):
        legacy = []
        if self.path.exists():
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                data = {}
            legacy = [tuple(x) for x in data.get("saved", [])
                      if isinstance(x, (list, tuple)) and len(x) == 2]
            self.offset = int(data.get("offset", 0) or 0)
            self.identity = data.get("identity")
            self.last_hand_at = data.get("last_hand_at")

        for key in legacy:
            self.saved[(str(key[0]), str(key[1]))] = None
        if self.index_path.exists():
            try:
                with open(self.index_path, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        room, sep, hand_id = line.rstrip("\n").rpartition("\t")
                        if sep:
                            self._index_lines += 1
                            key = (room, hand_id)
                            self.saved.pop(key, None)
                            self.saved[key] = None
            except OSError:
                pass
        self._trim()
        if legacy or self._index_lines > 2 * self.max_saved:
            # Move the old in-state list into the index / drop stale lines.
            self._compact()
            self._dirty = True

    def _trim(self):
        while len(self.saved) > self.max_saved:
            self.saved.popitem(last=False)

    def _compact(self):
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.index_path.parent),
                                   prefix=".saved-", suffix=".idx")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for room, hand_id in self.saved:
                    f.write("{}\t{}\n".format(room, hand_id))
            os.replace(tmp, self.index_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self._index_lines = len(self.saved)

    # -- API ----------------------------------------------------------------
    def is_saved(self, room, hand_id):
        with self.lock:
            return (room, str(hand_id)) in self.saved

    def mark_saved(self, room, hand_id):
        with self.lock:
            key = (room or "", str(hand_id))
            self.saved[key] = None
            self.last_hand_at = time.time()
            self._dirty = True
            try:
                self.index_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.index_path, "a", encoding="utf-8") as f:
                    f.write("{}\t{}\n".format(key[0].replace("\t", " "), key[1]))
                self._index_lines += 1
            except OSError:
                pass  # still deduped in memory; persisted on next compaction
            self._trim()
            if self._index_lines > 2 * self.max_saved:
                self._compact()

    def set_cursor(self, offset, identity):
        with self.lock:
            if self.offset != offset or self.identity != identity:
                self.offset = offset
                self.identity = identity
                self._dirty = True

    def persist(self, force=False):
        with self.lock:
            if not self._dirty and not force:
                return False
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "offset": self.offset,
                "identity": self.identity,
                "last_hand_at": self.last_hand_at,
                "saved_count": len(self.saved),
            }
            # Atomic replace so a crash can't corrupt the file. Windows can
            # refuse the replace while antivirus/indexers hold the file: retry.
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".state-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False)
                for attempt in range(5):
                    try:
                        os.replace(tmp, self.path)
                        break
                    except PermissionError:
                        if attempt == 4:
                            raise
                        time.sleep(0.2)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            self._dirty = False
            return True


def ndjson_files(base):
    """All ndjson files for a configured base path, oldest first.

    Covers the legacy single file, daily files and their gzipped archives.
    """
    base = Path(base)
    out = [base] if base.exists() else []
    pattern = re.compile(r"^{}-(\d{{4}}-\d\d-\d\d){}(\.gz)?$".format(
        re.escape(base.stem), re.escape(base.suffix)))
    dated = []
    if base.parent.exists():
        for p in base.parent.iterdir():
            m = pattern.match(p.name)
            if m:
                dated.append((m.group(1), p))
    return out + [p for _, p in sorted(dated)]


def open_ndjson(path):
    path = Path(path)
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


class HandStore:
    def __init__(self, config, state, logger, drain=None, today=date.today):
        self.config = config
        self.state = state
        self.log = logger
        self.drain = drain
        self.today = today
        self.count = 0
        self.last_record = None
        self.lock = threading.RLock()
        self._compressed_through = None

    # -- paths --------------------------------------------------------------
    def ndjson_path(self, day=None):
        base = self.config.ndjson_file
        if not getattr(self.config, "ndjson_daily", True):
            return base
        day = day or self.today()
        return base.with_name("{}-{}{}".format(base.stem, day.isoformat(), base.suffix))

    def hand_path(self, rec, day=None):
        room_dir = _sanitize(rec.get("room") or "")
        base = self.config.hands_dir
        if getattr(self.config, "ndjson_daily", True):
            base = base / (day or self.today()).isoformat()
        return base / room_dir / "{}.json".format(rec.get("hand_id"))

    # -- save ---------------------------------------------------------------
    def save(self, rec):
        with self.lock:
            room = rec.get("room") or ""
            hand_id = rec.get("hand_id")
            if hand_id is None:
                return False
            if self.state.is_saved(room, hand_id):
                return False

            day = self.today()
            if self.config.write_per_hand_files:
                path = self.hand_path(rec, day)
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(rec, f, ensure_ascii=False)

            if self.config.write_ndjson:
                path = self.ndjson_path(day)
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if self._compressed_through != day:
                    self._compressed_through = day
                    self.compress_old_days_async()

            # Spool for the HTTP drain before marking saved: the outbox is
            # durable, so the worker can deliver it later even after a crash.
            if self.drain and self.drain.enabled:
                try:
                    self.drain.enqueue(rec)
                except Exception as e:
                    # Local saving is the primary job; never let a drain problem
                    # block it. `drain-replay` can rebuild the outbox from ndjson.
                    self.log.error("drain enqueue failed: %s", e)

            self.state.mark_saved(room, hand_id)
            self.count += 1
            self.last_record = rec
            self.log.info("saved hand %s [%s] %d actions, %d players%s",
                          hand_id, rec.get("variant"), len(rec.get("actions", [])),
                          len(rec.get("players", [])),
                          " (partial)" if rec.get("partial") else "")
            return True

    # -- housekeeping -------------------------------------------------------
    def compress_old_days_async(self):
        if not getattr(self.config, "compress_old_days", True):
            return
        threading.Thread(target=self.compress_old_days, name="ndjson-gzip",
                         daemon=True).start()

    def compress_old_days(self):
        """gzip daily ndjson files from before today (about 10x smaller)."""
        today_file = self.ndjson_path()
        done = 0
        for p in ndjson_files(self.config.ndjson_file):
            if p.suffix == ".gz" or p == today_file or p == self.config.ndjson_file:
                continue
            gz = p.with_name(p.name + ".gz")
            try:
                tmp = gz.with_name(gz.name + ".tmp")
                with open(p, "rb") as src, gzip.open(tmp, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(tmp, gz)
                p.unlink()
                done += 1
            except OSError as e:
                self.log.warning("could not compress %s: %s", p.name, e)
        if done:
            self.log.info("compressed %d old hand file(s)", done)
        return done

    def stats(self):
        with self.lock:
            return {"session_saved": self.count,
                    "total_saved": len(self.state.saved),
                    "last_hand": (self.last_record or {}).get("hand_id"),
                    "last_ended_at": (self.last_record or {}).get("ended_at"),
                    "last_hand_at": self.state.last_hand_at}


def _sanitize(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name or "unknown").strip("_")[:120]
