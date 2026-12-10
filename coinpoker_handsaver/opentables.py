"""Live view of which tables are open, built from the log as it streams by.

Counting "[openTable] Opening new table" lines in main.log breaks as soon as
the client rotates the log: the lines for tables that are still open move to
the archive, the count drops to zero and the keeper opens more tables - over
hours, dozens. Every open table produces traffic every few seconds
(server_lag_value, game events), so "heard from recently" is a count that
survives rotation and restarts.
"""
import re
import threading
import time
from datetime import datetime

TS_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d):(\d{3})")
_OPENING = "[openTable] Opening new table:"
_REQUEST = "[openTable] Request for:"
_EXITED = "Game table exited -"
_TRAFFIC_RE = re.compile(r"TransformToBean - RoomName - (.+?) cmd - ")


def _parse_ts(line):
    m = TS_RE.match(line)
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return time.mktime(dt.timetuple()) + int(m.group(2)) / 1000.0


class OpenTables:
    ACTIVE_SECONDS = 120   # a table silent this long is treated as closed
    PENDING_SECONDS = 90   # a requested table counts as open while it loads

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.last_seen = {}    # room -> log time of last traffic
        self.requested = {}    # room -> wall time we asked the client to open it
        self.confirmed = {}    # room -> log time of the client's open request
        # Rooms whose table process exited. Late messages for them (in-flight
        # game events, wait-list updates) keep arriving for a while and must
        # not mark them open again; only a new open request does.
        self.exited = {}       # room -> log time of exit
        self.on_change = None  # optional callback(set_of_rooms) for logging
        self._last_reported = None
        self._last_ts = None
        # Set by the supervisor: True once the watcher has read up to the end
        # of the log, so the counts reflect now rather than a backfill.
        self.is_caught_up = lambda: True

    def feed_line(self, line):
        if "Room" not in line and "Table" not in line and "table" not in line:
            return
        ts = _parse_ts(line)
        if ts is None:
            ts = self._last_ts
        else:
            self._last_ts = ts
        if ts is None:
            return
        with self.lock:
            if _EXITED in line:
                room = line.split(_EXITED, 1)[1].rsplit(" code=", 1)[0].strip()
                self.last_seen.pop(room, None)
                self.requested.pop(room, None)
                self.exited[room] = ts
                return
            for marker in (_OPENING, _REQUEST):
                if marker in line:
                    room = line.split(marker, 1)[1].strip()
                    self.exited.pop(room, None)
                    self.confirmed[room] = ts
                    self.last_seen[room] = ts
                    return
            m = _TRAFFIC_RE.search(line)
            if m:
                room = m.group(1).strip()
                if room not in self.exited:
                    self.last_seen[room] = ts

    def mark_requested(self, room):
        with self.lock:
            self.exited.pop(room, None)
            self.requested[room] = self.clock()

    def open_confirmed(self, room, since):
        """True if the client logged an open request/traffic for `room` after `since`."""
        with self.lock:
            return (self.confirmed.get(room, 0) >= since - 1 or
                    self.last_seen.get(room, 0) >= since - 1)

    def open_rooms(self):
        now = self.clock()
        with self.lock:
            for d in (self.last_seen, self.requested, self.confirmed, self.exited):
                for r in [r for r, t in d.items() if now - t > 3600]:
                    del d[r]  # long gone; keep memory flat
            rooms = {r for r, t in self.last_seen.items()
                     if now - t < self.ACTIVE_SECONDS}
            rooms |= {r for r, t in self.requested.items()
                      if now - t < self.PENDING_SECONDS}
        if self.on_change and rooms != self._last_reported:
            self._last_reported = set(rooms)
            try:
                self.on_change(rooms)
            except Exception:
                pass
        return rooms
