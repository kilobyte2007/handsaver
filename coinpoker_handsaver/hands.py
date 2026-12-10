"""Hand reconstruction core, ported from the original PoC handsaver.py.

The only change from the PoC is that file I/O is moved out into `storage.py`;
this module is pure parsing/assembly and is safe to unit-test on any OS.
"""
import json
import re
import threading
import time

RANK = {"TWO": "2", "THREE": "3", "FOUR": "4", "FIVE": "5", "SIX": "6",
        "SEVEN": "7", "EIGHT": "8", "NINE": "9", "TEN": "T", "JACK": "J",
        "QUEEN": "Q", "KING": "K", "ACE": "A"}
SUIT = {"DIAMONDS": "d", "HEARTS": "h", "SPADES": "s", "CLUBS": "c"}
ACTION_CAPTIONS = {"sb", "bb", "ante", "straddle", "post", "raise", "call",
                   "fold", "check", "bet", "allin", "all-in", "all in",
                   "bringin", "bring-in"}
# Events after which no more betting happens on the current street.
ROUND_ENDING_CMDS = {"game.dealer_cards", "game.winnerInfo", "game.reveal_cards",
                     "game.reset_data"}
FORCED_BET_CAPTIONS = {"sb", "bb", "ante", "straddle", "post"}
TS_RE = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d:\d{3})")
_DEC = json.JSONDecoder()

# CoinPoker sends the authoritative game type as roomProperties.miniGameTypeId
# inside game.game_alldata. Room names are not reliable — e.g. "14R PLO ..."
# is actually PLO4 — so prefer the id and fall back to parsing the name.
MINI_GAME_TYPES = {
    1: "NLH",            # TEXAS_HOLDEM / HOLD_EM
    2: "PLO4",           # PLO_4
    17: "PLO5",          # PLO_5
    20: "PLO6",          # PLO_6
    21: "SUPER_HOLDEM",  # SUPER_HOLD_EM
    18: "SIX_PLUS",      # TEXAS_SIX_PLUS
}
GAME_FAMILY = {
    "NLH": "NLH", "NL": "NLH", "HOLDEM": "NLH", "HOLD_EM": "NLH",
    "TEXAS_HOLDEM": "NLH", "SUPER_HOLDEM": "NLH", "SIX_PLUS": "NLH",
    "PLO": "PLO", "PLO4": "PLO", "PLO5": "PLO", "PLO6": "PLO",
}
# CoinPoker names hold'em tables "14R NL ..." — the bare NL token is the common
# case in real room names, so it must be recognised (but not inside "NLH").
_ROOM_VARIANT_RE = re.compile(
    r"(PLO[456]?|SUPER[ _]?HOLDEM|TEXAS[ _]?HOLD(?:EM|_EM)|HOLD['_]?EM|NLH|\bNL\b)",
    re.IGNORECASE)
_VARIANT_ALIASES = {
    "NL": "NLH", "HOLDEM": "NLH", "HOLD_EM": "NLH", "HOLD'EM": "NLH",
    "TEXAS_HOLDEM": "NLH", "TEXAS_HOLD_EM": "NLH",
}


def detect_variant(room):
    """Extract a PLO/NLH-style variant token from a room name."""
    m = _ROOM_VARIANT_RE.search(room or "")
    if not m:
        parts = (room or "").split()
        return parts[0] if parts else ""
    token = m.group(1).upper().replace(" ", "_")
    return _VARIANT_ALIASES.get(token, token)


def game_family(variant):
    """Normalise a variant to the broad family: PLO, NLH or OTHER."""
    return GAME_FAMILY.get((variant or "").upper(), "OTHER")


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
        b = line.find("{", i)
        if b == -1:
            return
        try:
            obj, end = _DEC.raw_decode(line, b)
            yield obj
            i = end
        except json.JSONDecodeError:
            i = b + 1


def extract_events(line):
    """From one log line, return [(cmd, bean, room, ts)] for each cmd_bean."""
    if "cmd_bean" not in line:
        return []
    m = TS_RE.search(line)
    ts = m.group(1) if m else None
    events = []
    for obj in iter_json_objects(line):
        data = obj.get("Data") if isinstance(obj, dict) else None
        cb = data.get("cmd_bean") if isinstance(data, dict) else None
        if not isinstance(cb, dict):
            continue
        cmd = cb.get("Cmd")
        bean = cb.get("BeanData")
        if isinstance(bean, str):
            try:
                bean = json.loads(bean)
            except json.JSONDecodeError:
                pass
        room = cb.get("RoomName") or (data.get("room_name") if isinstance(data, dict) else None)
        events.append((cmd, bean, room, ts))
    return events


def sanitize(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name or "unknown").strip("_")[:120]


class Hand:
    def __init__(self, hand_id, room):
        self.hand_id = hand_id
        self.room = room or ""
        self.variant = detect_variant(self.room)
        self.game_type = game_family(self.variant)
        self._authoritative_variant = None  # set from game.game_alldata
        self.table_id = None
        m = re.search(r"(\d+)\s*$", self.room)
        if m:
            self.table_id = m.group(1)
        self.stakes = {}
        self.dealer_seat = None
        self.partial = True          # flips false once we see pre_hand_start_info
        self.players = {}            # seatId -> player info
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
        self._turn = None            # userName whose turn it is (game.user_turn)
        self._implied_folds = {}     # seatId -> (implied action, amount to call)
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
        its = bean.get("initTimeStamp")
        # Dedup double-logged events on (cmd, initTimeStamp, salient fields)
        key = (cmd, its, bean.get("seatId"), bean.get("caption"), bean.get("betAmout"))
        if self._dedup(key):
            return
        self.raw.append({"ts": ts, "cmd": cmd, "bean": bean})
        if self.started_at is None:
            self.started_at = ts
        self.ended_at = ts

        if cmd in ROUND_ENDING_CMDS or (
                cmd == "game.potInfo" and bean.get("isRoundEnd")):
            self._resolve_timeout(ts)

        if cmd == "game.pre_hand_start_info":
            self.partial = False
            self.stakes = {"sb": bean.get("sbAmount"), "bb": bean.get("bbAmount"),
                           "ante": bean.get("anteAmount")}
            self.dealer_seat = bean.get("dealerSeatId")

        elif cmd == "game.game_alldata":
            # Authoritative PLO/NLH identification from the client itself.
            props = bean.get("roomProperties") or {}
            gid = props.get("miniGameTypeId")
            if gid is None:
                init = bean.get("gameInitResponseData") or {}
                gid = init.get("miniGameTypeId")
            try:
                gid = int(gid)
            except (TypeError, ValueError):
                gid = None
            if gid in MINI_GAME_TYPES:
                self.variant = MINI_GAME_TYPES[gid]
                self.game_type = game_family(self.variant)
                self._authoritative_variant = self.variant

        elif cmd == "game.seatInfo":
            for s in bean.get("seatResponseDataList", []) or []:
                sid = s.get("seatId")
                if sid is None:
                    continue
                if sid not in self.players and s.get("userName"):
                    self.players[sid] = {
                        "seatId": sid,
                        "userName": s.get("userName"),
                        "userId": s.get("userId"),
                        "starting_stack": s.get("userChips"),
                    }

        elif cmd == "game.user_turn":
            who = bean.get("whoseTurn") or None
            if self._turn and who != self._turn:
                # The turn moved on without _turn acting: they timed out.
                self._resolve_timeout(ts)
            self._turn = who

        elif cmd == "game.dealer_cards":
            # The street changes here: CoinPoker deals the board right before
            # the first action of the new street. game.potInfo's roundName is
            # NOT usable for this - it is only sent after that first action,
            # so following it put every street's opening bet on the previous
            # street and left both betting rounds looking unfinished.
            dc = bean.get("dealerCards") or {}
            for street in ("FLOP", "TURN", "RIVER"):
                cards = fmt_cards(dc.get(street))
                if cards:
                    self.board[street] = cards
                    self.street = street

        elif cmd == "game.seat":
            cap = (bean.get("caption") or "")
            if cap.lower() in ACTION_CAPTIONS:
                sid = bean.get("seatId")
                if sid is not None and sid not in self.players and bean.get("userName"):
                    self.players[sid] = {"seatId": sid, "userName": bean.get("userName"),
                                         "userId": None, "starting_stack": None}
                # Antes and blinds belong to preflop (potInfo calls it "ANTE").
                street = ("PREFLOP" if cap.lower() in FORCED_BET_CAPTIONS
                          else self.street)
                if sid in self._implied_folds and cap.lower() not in FORCED_BET_CAPTIONS:
                    # A "timed out" player who acts later didn't fold: their
                    # call just wasn't logged.
                    implied, to_call = self._implied_folds.pop(sid)
                    implied.update(action="Call", amount=to_call,
                                   implied="unlogged call")
                if bean.get("userName") == self._turn:
                    self._turn = None
                elif self._turn and cap.lower() not in FORCED_BET_CAPTIONS:
                    # Someone else acted while it was still _turn's turn:
                    # that player's timer ran out first.
                    self._resolve_timeout(ts)
                self.actions.append({
                    "order": len(self.actions),
                    "street": street,
                    "seatId": sid,
                    "userName": bean.get("userName"),
                    "action": cap,
                    "amount": bean.get("betAmout"),
                    "stack_after": bean.get("userChips"),
                    "ts": ts,
                })

        elif cmd == "game.poker_odds":
            self.equities.append({
                "ts": ts,
                "street": self.street,
                "hands": [{"seatId": h.get("seatId"), "winChance": h.get("winChance"),
                           "tiePer": h.get("tiePer")} for h in bean.get("hands", []) or []],
            })

        elif cmd == "game.winnerInfo":
            for pot in bean.get("winnerDataList", []) or []:
                pid = pot.get("potId")
                self.pots_by_id[pid] = {
                    "potId": pid,
                    "amount": pot.get("potAmount"),
                    "after_rake": pot.get("potAmountAfterRake"),
                }
                wd = pot.get("winnerDetails") or {}
                for w in wd.get("winnerList", []) or []:
                    name = w.get("playerName")
                    pw = {"potId": pid, "userName": name,
                          "won_from_pot": w.get("winAmountFromPot"),
                          "actual_win": w.get("actualWinAmount")}
                    if pw not in self.pot_winners:
                        self.pot_winners.append(pw)
                    bh = w.get("userBestHand") or {}
                    if name and name not in self.winner_hands and bh:
                        self.winner_hands[name] = {
                            "cards_used": fmt_cards(bh.get("userCards")),
                            "best_hand": fmt_cards(bh.get("bestHandCards")),
                            "hand_rank": bh.get("handRank"),
                            "hand_info": bh.get("handInfo"),
                        }

        elif cmd == "game.reveal_cards":
            for entry in bean.get("userCardListMap", []) or []:
                if not isinstance(entry, dict):
                    continue
                sid = entry.get("seatId")
                cards = entry.get("cards") or entry.get("cardList") or entry.get("userCards")
                if sid is not None and cards:
                    self.reveal_by_seat[sid] = fmt_cards(cards)

        elif cmd == "game.cumulativeWinnerInfo":
            for w in bean.get("winnersData", []) or []:
                name = w.get("userName")
                if name in self._result_seen:
                    continue
                self._result_seen.add(name)
                self.results.append({
                    "userName": name,
                    "seatId": w.get("seatId"),
                    "profit_loss": w.get("cumulativeProfitLoss"),
                    "win_type": w.get("winType"),
                })

    def _resolve_timeout(self, ts):
        """Record the action of a player whose turn ran out.

        CoinPoker logs no game.seat event when the action timer expires: the
        round just ends. Without this the hand is left with a betting round
        that never closes. The client checks for the player when nothing is
        owed and folds them otherwise.
        """
        name, self._turn = self._turn, None
        if not name:
            return
        seat = next((sid for sid, p in self.players.items()
                     if p.get("userName") == name), None)
        if seat is None:
            return
        street_acts = [a for a in self.actions if a["street"] == self.street]
        if any(a["seatId"] == seat and a["action"].lower() in ("fold", "allin")
               for a in self.actions):
            return
        committed = {}
        for a in street_acts:
            if a["action"].lower() == "ante":  # dead money, not a street bet
                continue
            committed[a["seatId"]] = a["amount"] or 0
        to_call = max(committed.values() or [0])
        owes = to_call - committed.get(seat, 0) > 1e-9
        action = {
            "order": len(self.actions),
            "street": self.street,
            "seatId": seat,
            "userName": name,
            "action": "Fold" if owes else "Check",
            "amount": committed.get(seat, 0.0),
            "stack_after": None,
            "ts": ts,
            "implied": "timeout",
        }
        self.actions.append(action)
        if owes:
            self._implied_folds[seat] = (action, to_call)

    def _players_in_hand(self):
        """Only seats that posted or acted: someone sitting down mid-hand
        shows up in seatInfo but was never dealt in."""
        acted = {a["seatId"] for a in self.actions}
        if not acted:
            return [self.players[k] for k in sorted(self.players)]
        return [self.players[k] for k in sorted(self.players) if k in acted]

    def _build_showdown(self):
        seat_user = {sid: p.get("userName") for sid, p in self.players.items()}
        by_user = {}
        for sid, cards in sorted(self.reveal_by_seat.items()):
            name = seat_user.get(sid) or "seat{}".format(sid)
            by_user[name] = {"seatId": sid, "userName": seat_user.get(sid),
                             "hole_cards": cards}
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
            "game_type": self.game_type,
            "table_id": self.table_id,
            # A hand flushed before game.winnerInfo has no result at all.
            # Flag it so downstream consumers can tell "incomplete" from a
            # genuinely finished hand (and so the drain can skip it).
            "partial": self.partial or not self.pots_by_id,
            "stakes": self.stakes,
            "dealer_seat": self.dealer_seat,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "players": self._players_in_hand(),
            "board": self.board,
            "actions": self.actions,
            "showdown": self._build_showdown(),
            "pots": self._build_pots(),
            "results": self.results,
            "equities": self.equities,
            "raw_events": self.raw,
        }


class Assembler:
    """Feeds log events into Hand objects and emits completed records.

    Args:
        on_hand: callable(record) invoked for each completed hand.
        is_saved: callable(room, hand_id) -> bool, used to skip already-saved hands.
    """

    def __init__(self, on_hand, is_saved=None, clock=time.monotonic):
        self.open = {}            # (room, hand_id) -> Hand
        # Keys emitted recently, so late duplicate events for a just-flushed
        # hand don't start a new one. Bounded: the persistent State is the
        # long-term dedup.
        self.saved = {}
        self.clock = clock
        self.lock = threading.RLock()
        self.count = 0
        self.on_hand = on_hand
        self._is_saved = is_saved or (lambda room, hid: False)
        # game_alldata is usually logged only for the first hand after a table
        # opens. Remember its authoritative variant per room so later hands
        # from the same table are typed correctly too.
        self.room_variants = {}

    def feed(self, cmd, bean, room, ts):
        with self.lock:
            self._feed(cmd, bean, room, ts)

    def _feed(self, cmd, bean, room, ts):
        if not isinstance(bean, dict):
            return
        hand_id = (bean.get("gameHandId") or bean.get("gameId")
                   or bean.get("handId"))
        if hand_id is None:
            return
        hand_id = str(hand_id)
        key = (room, hand_id)
        if key in self.saved or self._is_saved(room, hand_id):
            return

        # A new hand starting in this room flushes any earlier open hand there.
        if cmd == "game.pre_hand_start_info":
            for k in list(self.open):
                if k[0] == room and k[1] != hand_id:
                    self.flush(k)

        h = self.open.get(key)
        if h is None:
            h = Hand(hand_id, room)
            known = self.room_variants.get(room)
            if known:
                h.variant, h.game_type = known
            self.open[key] = h
        h._touched = self.clock()
        h.add(cmd, bean, ts)
        if h._authoritative_variant:
            self.room_variants[room] = (h.variant, h.game_type)

        if cmd == "game.reset_data":
            self.flush(key)

    def feed_line(self, line):
        for cmd, bean, room, ts in extract_events(line):
            self.feed(cmd, bean, room, ts)

    def flush(self, key):
        with self.lock:
            h = self.open.pop(key, None)
            if h is None or not h.raw:
                return
            rec = h.to_record()
            self.on_hand(rec)
            self.saved[key] = None
            while len(self.saved) > 5000:
                self.saved.pop(next(iter(self.saved)))
            self.count += 1
            return rec

    def flush_all(self):
        with self.lock:
            for key in list(self.open):
                self.flush(key)

    def evict_stale(self, max_idle_seconds=600):
        """Flush hands that stopped receiving events (table closed mid-hand,
        missed reset_data). They're saved, flagged partial if incomplete,
        instead of sitting in memory forever. Returns how many."""
        with self.lock:
            now = self.clock()
            stale = [k for k, h in self.open.items()
                     if now - getattr(h, "_touched", now) > max_idle_seconds]
            for key in stale:
                self.flush(key)
            return len(stale)


def rebuild_record(rec):
    """Re-parse a saved hand from its raw_events with the current parser.

    Lets hands saved by an older, buggier version be fixed on replay. Records
    without raw_events are returned unchanged.
    """
    raw = rec.get("raw_events")
    if not raw or rec.get("hand_id") is None:
        return rec
    h = Hand(str(rec["hand_id"]), rec.get("room"))
    for ev in raw:
        h.add(ev.get("cmd"), ev.get("bean"), ev.get("ts"))
    if not h._authoritative_variant and rec.get("variant"):
        # The variant may have come from an earlier hand at the same table.
        h.variant, h.game_type = rec["variant"], rec.get("game_type", h.game_type)
    return h.to_record()
