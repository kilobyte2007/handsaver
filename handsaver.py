#!/usr/bin/env python3
"""
CoinPoker hand saver.

Reads the hand data that the CoinPoker desktop client already writes, in
plaintext JSON, to its Electron log (~/Library/Logs/CoinPoker/main.log).
Reconstructs complete hands and saves one lossless JSON file per hand.

No OCR, no process-memory reading, no client modification — purely reads a
log file the app maintains itself. Intended for post-session review of your
own play, NOT for any real-time / in-hand assistance.

Usage:
    python3 handsaver.py watch          # follow the log live (default)
    python3 handsaver.py backfill       # parse whatever is in the log right now
    python3 handsaver.py both           # backfill, then keep watching

Output:
    ~/coinpoker-handsaver/hands/<ROOM>/<handId>.json   one file per hand
    ~/coinpoker-handsaver/hands.ndjson                 append-only stream
"""
import json, os, re, sys, time, signal
from pathlib import Path

HOME = Path.home()
LOG_PATH = HOME / "Library/Logs/CoinPoker/main.log"
OUT_DIR = HOME / "coinpoker-handsaver/hands"
NDJSON = HOME / "coinpoker-handsaver/hands.ndjson"

RANK = {"TWO":"2","THREE":"3","FOUR":"4","FIVE":"5","SIX":"6","SEVEN":"7","EIGHT":"8",
        "NINE":"9","TEN":"T","JACK":"J","QUEEN":"Q","KING":"K","ACE":"A"}
SUIT = {"DIAMONDS":"d","HEARTS":"h","SPADES":"s","CLUBS":"c"}
ACTION_CAPTIONS = {"sb","bb","ante","straddle","post","raise","call","fold",
                   "check","bet","allin","all-in","all in","bringin","bring-in"}
TS_RE = re.compile(r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d:\d{3})')
_dec = json.JSONDecoder()


def fmt_card(c):
    if not isinstance(c, dict) or "value" not in c:
        return None
    return RANK.get(c.get("value"), "?") + SUIT.get(c.get("suit"), "?")


def fmt_cards(lst):
    if not lst:
        return []
    out = [fmt_card(c) for c in lst]
    return [c for c in out if c]


def iter_json_objects(line):
    """Yield every top-level JSON object embedded anywhere in a log line."""
    i = 0
    n = len(line)
    while True:
        b = line.find('{', i)
        if b == -1:
            return
        try:
            obj, end = _dec.raw_decode(line, b)
            yield obj
            i = end
        except json.JSONDecodeError:
            i = b + 1


def extract_events(line):
    """From one log line, return [(cmd, bean, room)] for each game cmd_bean."""
    if 'cmd_bean' not in line:
        return []
    m = TS_RE.search(line)
    ts = m.group(1) if m else None
    events = []
    for obj in iter_json_objects(line):
        data = obj.get('Data') if isinstance(obj, dict) else None
        cb = data.get('cmd_bean') if isinstance(data, dict) else None
        if not isinstance(cb, dict):
            continue
        cmd = cb.get('Cmd')
        bean = cb.get('BeanData')
        if isinstance(bean, str):
            try:
                bean = json.loads(bean)
            except json.JSONDecodeError:
                pass
        room = cb.get('RoomName') or (data.get('room_name') if isinstance(data, dict) else None)
        events.append((cmd, bean, room, ts))
    return events


def sanitize(name):
    return re.sub(r'[^A-Za-z0-9._-]+', '_', name or 'unknown').strip('_')[:120]


class Hand:
    def __init__(self, hand_id, room):
        self.hand_id = hand_id
        self.room = room or ""
        self.variant = (self.room.split() or [""])[0]
        self.table_id = None
        m = re.search(r'(\d+)\s*$', self.room)
        if m:
            self.table_id = m.group(1)
        self.stakes = {}
        self.dealer_seat = None
        self.partial = True          # flips false once we see pre_hand_start_info
        self.players = {}            # seatId -> {seatId,userName,userId,starting_stack}
        self.board = {"FLOP": [], "TURN": [], "RIVER": []}
        self.actions = []
        self.reveal_by_seat = {}     # seatId -> full hole cards (from reveal_cards)
        self.winner_hands = {}       # userName -> best-hand info (from winnerInfo)
        self.pots_by_id = {}         # potId -> {amount, after_rake}
        self.pot_winners = []        # {potId, userName, won_from_pot, actual_win}
        self.results = []            # from cumulativeWinnerInfo
        self._result_seen = set()
        self.equities = []
        self.started_at = None
        self.ended_at = None
        self.street = "PREFLOP"
        self._seen = set()           # dedup keys
        self.raw = []

    def _dedup(self, key):
        if key in self._seen:
            return True
        self._seen.add(key)
        return False

    def add(self, cmd, bean, ts):
        if not isinstance(bean, dict):
            return
        its = bean.get('initTimeStamp')
        # Dedup double-logged events on (cmd, initTimeStamp, salient fields)
        key = (cmd, its, bean.get('seatId'), bean.get('caption'), bean.get('betAmout'))
        if self._dedup(key):
            return
        self.raw.append({"ts": ts, "cmd": cmd, "bean": bean})
        if self.started_at is None:
            self.started_at = ts
        self.ended_at = ts

        if cmd == "game.pre_hand_start_info":
            self.partial = False
            self.stakes = {"sb": bean.get('sbAmount'), "bb": bean.get('bbAmount'),
                           "ante": bean.get('anteAmount')}
            self.dealer_seat = bean.get('dealerSeatId')

        elif cmd == "game.seatInfo":
            for s in bean.get('seatResponseDataList', []) or []:
                sid = s.get('seatId')
                if sid is None:
                    continue
                # Record players + starting stack the first time we see each seat.
                if sid not in self.players and s.get('userName'):
                    self.players[sid] = {
                        "seatId": sid,
                        "userName": s.get('userName'),
                        "userId": s.get('userId'),
                        "starting_stack": s.get('userChips'),
                    }

        elif cmd == "game.potInfo":
            rn = bean.get('roundName')
            if rn:
                self.street = rn

        elif cmd == "game.dealer_cards":
            dc = bean.get('dealerCards') or {}
            for street in ("FLOP", "TURN", "RIVER"):
                cards = fmt_cards(dc.get(street))
                if cards:
                    self.board[street] = cards

        elif cmd == "game.seat":
            cap = (bean.get('caption') or "")
            if cap.lower() in ACTION_CAPTIONS:
                sid = bean.get('seatId')
                # ensure player known
                if sid is not None and sid not in self.players and bean.get('userName'):
                    self.players[sid] = {"seatId": sid, "userName": bean.get('userName'),
                                         "userId": None, "starting_stack": None}
                self.actions.append({
                    "order": len(self.actions),
                    "street": self.street,
                    "seatId": sid,
                    "userName": bean.get('userName'),
                    "action": cap,
                    "amount": bean.get('betAmout'),
                    "stack_after": bean.get('userChips'),
                    "ts": ts,
                })

        elif cmd == "game.poker_odds":
            self.equities.append({
                "ts": ts,
                "street": self.street,
                "hands": [{"seatId": h.get('seatId'), "winChance": h.get('winChance'),
                           "tiePer": h.get('tiePer')} for h in bean.get('hands', []) or []],
            })

        elif cmd == "game.winnerInfo":
            for pot in bean.get('winnerDataList', []) or []:
                pid = pot.get('potId')
                # Source can list the same potId twice; keep one entry per id.
                self.pots_by_id[pid] = {
                    "potId": pid,
                    "amount": pot.get('potAmount'),
                    "after_rake": pot.get('potAmountAfterRake'),
                }
                wd = pot.get('winnerDetails') or {}
                for w in wd.get('winnerList', []) or []:
                    name = w.get('playerName')
                    pw = {"potId": pid, "userName": name,
                          "won_from_pot": w.get('winAmountFromPot'),
                          "actual_win": w.get('actualWinAmount')}
                    if pw not in self.pot_winners:
                        self.pot_winners.append(pw)
                    bh = w.get('userBestHand') or {}
                    if name and name not in self.winner_hands and bh:
                        self.winner_hands[name] = {
                            "cards_used": fmt_cards(bh.get('userCards')),
                            "best_hand": fmt_cards(bh.get('bestHandCards')),
                            "hand_rank": bh.get('handRank'),
                            "hand_info": bh.get('handInfo'),
                        }

        elif cmd == "game.reveal_cards":
            for entry in bean.get('userCardListMap', []) or []:
                if not isinstance(entry, dict):
                    continue
                sid = entry.get('seatId')
                cards = entry.get('cards') or entry.get('cardList') or entry.get('userCards')
                if sid is not None and cards:
                    self.reveal_by_seat[sid] = fmt_cards(cards)

        elif cmd == "game.cumulativeWinnerInfo":
            for w in bean.get('winnersData', []) or []:
                name = w.get('userName')
                if name in self._result_seen:
                    continue
                self._result_seen.add(name)
                self.results.append({
                    "userName": name,
                    "seatId": w.get('seatId'),
                    "profit_loss": w.get('cumulativeProfitLoss'),
                    "win_type": w.get('winType'),
                })

    def _build_showdown(self):
        seat_user = {sid: p.get('userName') for sid, p in self.players.items()}
        by_user = {}
        # Full hole cards revealed at showdown, keyed by seat -> resolve name.
        for sid, cards in sorted(self.reveal_by_seat.items()):
            name = seat_user.get(sid) or f"seat{sid}"
            by_user[name] = {"seatId": sid, "userName": seat_user.get(sid),
                             "hole_cards": cards}
        # Merge winner hand-strength info (and any winner not in reveal map).
        for name, wh in self.winner_hands.items():
            entry = by_user.setdefault(name, {"userName": name})
            entry.update(wh)
        return list(by_user.values())

    def _build_pots(self):
        pots = []
        for pid in sorted(self.pots_by_id, key=lambda x: (x is None, x)):
            p = dict(self.pots_by_id[pid])
            p["winners"] = [w for w in self.pot_winners if w["potId"] == pid]
            pots.append(p)
        return pots

    def to_record(self):
        return {
            "hand_id": self.hand_id,
            "room": self.room,
            "variant": self.variant,
            "table_id": self.table_id,
            "partial": self.partial,
            "stakes": self.stakes,
            "dealer_seat": self.dealer_seat,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "players": [self.players[k] for k in sorted(self.players)],
            "board": self.board,
            "actions": self.actions,
            "showdown": self._build_showdown(),
            "pots": self._build_pots(),
            "results": self.results,
            "equities": self.equities,
            "raw_events": self.raw,
        }


class Assembler:
    def __init__(self):
        self.open = {}            # (room, hand_id) -> Hand
        self.saved = set()
        self.count = 0

    def feed(self, cmd, bean, room, ts):
        if not isinstance(bean, dict):
            return
        hand_id = bean.get('gameHandId') or bean.get('gameId')
        if hand_id is None:
            return
        hand_id = str(hand_id)
        key = (room, hand_id)
        if key in self.saved:
            return

        # A new hand starting in this room flushes any earlier open hand there.
        if cmd == "game.pre_hand_start_info":
            for k in list(self.open):
                if k[0] == room and k[1] != hand_id:
                    self.flush(k)

        h = self.open.get(key)
        if h is None:
            h = Hand(hand_id, room)
            self.open[key] = h
        h.add(cmd, bean, ts)

        # reset_data is the clean end-of-hand boundary.
        if cmd == "game.reset_data":
            self.flush(key)

    def flush(self, key):
        h = self.open.pop(key, None)
        if h is None:
            return
        # Skip empty shells (e.g. a lone reset_data with no real content).
        if not h.raw:
            return
        rec = h.to_record()
        room_dir = OUT_DIR / sanitize(h.room)
        room_dir.mkdir(parents=True, exist_ok=True)
        path = room_dir / f"{h.hand_id}.json"
        with open(path, "w") as f:
            json.dump(rec, f, indent=2, ensure_ascii=False)
        with open(NDJSON, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.saved.add(key)
        self.count += 1
        print(f"saved hand {h.hand_id} [{h.variant}]  "
              f"{len(h.actions)} actions, {len(h.players)} players, "
              f"{len(h.reveal_by_seat)} hole-hands shown"
              f"{'  (partial)' if h.partial else ''}  -> {path.name}",
              flush=True)

    def flush_all(self):
        for key in list(self.open):
            self.flush(key)


def feed_line(asm, line):
    for cmd, bean, room, ts in extract_events(line):
        asm.feed(cmd, bean, room, ts)


def backfill(asm):
    if not LOG_PATH.exists():
        print(f"log not found: {LOG_PATH}", file=sys.stderr)
        return
    with open(LOG_PATH, errors="replace") as f:
        for line in f:
            feed_line(asm, line)
    asm.flush_all()
    print(f"backfill complete: {asm.count} hands saved", flush=True)


def watch(asm, from_start=False):
    print(f"watching {LOG_PATH} (Ctrl-C to stop)", flush=True)
    pos = 0
    inode = None
    while True:
        try:
            st = LOG_PATH.stat()
        except FileNotFoundError:
            time.sleep(1.0)
            continue
        if inode is None:
            inode = st.st_ino
            pos = 0 if from_start else st.st_size
        # rotation / truncation detection
        if st.st_ino != inode or st.st_size < pos:
            print("log rotated; reopening from start of new file", flush=True)
            inode = st.st_ino
            pos = 0
        if st.st_size > pos:
            with open(LOG_PATH, errors="replace") as f:
                f.seek(pos)
                for line in f:
                    feed_line(asm, line)
                pos = f.tell()
        time.sleep(0.5)


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    mode = sys.argv[1] if len(sys.argv) > 1 else "watch"
    asm = Assembler()

    def on_term(*_):
        print("\nstopping; flushing open hands...", flush=True)
        asm.flush_all()
        print(f"total hands saved this run: {asm.count}", flush=True)
        sys.exit(0)
    signal.signal(signal.SIGINT, on_term)
    signal.signal(signal.SIGTERM, on_term)

    if mode == "backfill":
        backfill(asm)
    elif mode == "both":
        backfill(asm)
        watch(asm, from_start=False)
    elif mode == "watch":
        watch(asm, from_start=False)
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
