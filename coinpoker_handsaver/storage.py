"""Persistent state and hand storage.

State tracks which hands have been saved and where we are in the log, so a
restart (or a crash) never duplicates hands and never loses the tail position.
"""
import json
import os
import tempfile
import threading
import time
from pathlib import Path


class State:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.saved = set()          # (room, hand_id)
        self.offset = 0
        self.identity = None
        self.last_hand_at = None
        self._dirty = False
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return
        self.saved = {tuple(x) for x in data.get("saved", []) if isinstance(x, (list, tuple)) and len(x) == 2}
        self.offset = int(data.get("offset", 0) or 0)
        self.identity = data.get("identity")
        self.last_hand_at = data.get("last_hand_at")

    def is_saved(self, room, hand_id):
        with self.lock:
            return (room, str(hand_id)) in self.saved

    def mark_saved(self, room, hand_id):
        with self.lock:
            self.saved.add((room, str(hand_id)))
            self.last_hand_at = time.time()
            self._dirty = True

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
                "saved": [list(x) for x in sorted(self.saved, key=lambda k: (str(k[0]), str(k[1])))],
                "offset": self.offset,
                "identity": self.identity,
                "last_hand_at": self.last_hand_at,
            }
            # Atomic replace so a crash can't corrupt the file.
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".state-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False)
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            self._dirty = False
            return True


class HandStore:
    def __init__(self, config, state, logger, drain=None):
        self.config = config
        self.state = state
        self.log = logger
        self.drain = drain
        self.count = 0
        self.last_record = None
        self.lock = threading.RLock()

    def save(self, rec):
        with self.lock:
            room = rec.get("room") or ""
            hand_id = rec.get("hand_id")
            if hand_id is None:
                return False
            if self.state.is_saved(room, hand_id):
                return False

            if self.config.write_per_hand_files:
                room_dir = self.config.hands_dir / _sanitize(room)
                room_dir.mkdir(parents=True, exist_ok=True)
                path = room_dir / "{}.json".format(hand_id)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(rec, f, indent=2, ensure_ascii=False)

            if self.config.write_ndjson:
                self.config.ndjson_file.parent.mkdir(parents=True, exist_ok=True)
                with open(self.config.ndjson_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")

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

    def stats(self):
        with self.lock:
            return {"session_saved": self.count,
                    "total_saved": len(self.state.saved),
                    "last_hand": (self.last_record or {}).get("hand_id"),
                    "last_ended_at": (self.last_record or {}).get("ended_at")}


def _sanitize(name):
    import re
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name or "unknown").strip("_")[:120]
