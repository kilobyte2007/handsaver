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
_TRAFFIC_RE = re.compile(r"TransformToBean - RoomName - (.+?) cmd - (\S+)")
# Events that only happen while hands are being dealt. A table the server
# has closed ("Table is closed") keeps its connection - and its
# server_lag_value pings - but never sends these again.
# The server removing us from a table: sent about a minute after
# "Game room is expired.", after which the window shows "Table is closed".
# (The expiry message alone is not reliable: tables sometimes keep dealing.)
QUIT_CMD = "game.quit_table"
HAND_CMDS = {"game.pre_hand_start_info", "game.seat", "game.user_turn",
             "game.dealer_cards", "game.winnerInfo"}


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
    DEAD_SECONDS = 600     # open, but no hand dealt for this long = dead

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
        self.first_seen = {}   # room -> log time it (re)appeared
        self.last_hand = {}    # room -> log time of the last hand event
        self.quit = {}         # room -> log time the server removed us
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
                self.first_seen.pop(room, None)
                self.last_hand.pop(room, None)
                self.quit.pop(room, None)
                self.exited[room] = ts
                return
            for marker in (_OPENING, _REQUEST):
                if marker in line:
                    room = line.split(marker, 1)[1].strip()
                    self.exited.pop(room, None)
                    self.quit.pop(room, None)
                    self.confirmed[room] = ts
                    self.last_seen[room] = ts
                    self.first_seen.setdefault(room, ts)
                    return
            m = _TRAFFIC_RE.search(line)
            if m:
                room = m.group(1).strip()
                if room not in self.exited:
                    self.last_seen[room] = ts
                    self.first_seen.setdefault(room, ts)
                    if m.group(2) in HAND_CMDS:
                        self.last_hand[room] = ts
                    elif m.group(2) == QUIT_CMD:
                        self.quit[room] = ts

    def mark_requested(self, room):
        with self.lock:
            self.exited.pop(room, None)
            self.quit.pop(room, None)
            self.requested[room] = self.clock()

    def open_confirmed(self, room, since):
        """True if the client logged an open request/traffic for `room` after `since`."""
        with self.lock:
            return (self.confirmed.get(room, 0) >= since - 1 or
                    self.last_seen.get(room, 0) >= since - 1)

    def open_rooms(self):
        now = self.clock()
        with self.lock:
            for d in (self.last_seen, self.requested, self.confirmed, self.exited,
                      self.first_seen, self.last_hand, self.quit):
                for r in [r for r, t in d.items() if now - t > 3600
                          and now - self.last_seen.get(r, 0) > 3600]:
                    del d[r]  # long gone; keep memory flat
            rooms = {r for r, t in self.last_seen.items()
                     if now - t < self.ACTIVE_SECONDS
                     and not self._is_dead(r, now)}
            rooms |= {r for r, t in self.requested.items()
                      if now - t < self.PENDING_SECONDS}
        if self.on_change and rooms != self._last_reported:
            self._last_reported = set(rooms)
            try:
                self.on_change(rooms)
            except Exception:
                pass
        return rooms

    def _is_dead(self, room, now):
        """Connected but not dealing: replace it (caller holds the lock)."""
        if now - self.last_seen.get(room, 0) >= self.ACTIVE_SECONDS:
            return False  # not connected at all; just not open
        quit_at = self.quit.get(room)
        if quit_at is not None and quit_at >= self.last_hand.get(room, 0):
            return True   # removed by the server ("Table is closed")
        since = max(self.last_hand.get(room, 0), self.first_seen.get(room, now))
        return now - since > self.DEAD_SECONDS

    def dead_rooms(self):
        """Tables that are still connected but haven't dealt a hand for
        DEAD_SECONDS (e.g. "Table is closed" by the server)."""
        now = self.clock()
        with self.lock:
            return {r for r in self.last_seen if self._is_dead(r, now)}
