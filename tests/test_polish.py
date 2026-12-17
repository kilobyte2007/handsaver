"""Tests for the stability / UX layer (storage, watcher, health, tray logic)."""
import gzip
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import date
from pathlib import Path
from unittest import mock

import coinpoker_handsaver.config as cfgmod
from coinpoker_handsaver import health as H
from coinpoker_handsaver.storage import HandStore, State, ndjson_files


def tmpdir():
    return Path(tempfile.mkdtemp())


class StateIndexTests(unittest.TestCase):
    def test_saved_index_survives_restart_and_stays_out_of_state_json(self):
        d = tmpdir()
        s = State(d / "state.json")
        s.mark_saved("room A", 1)
        s.set_cursor(123, [1, 2])
        s.persist()
        data = json.loads((d / "state.json").read_text())
        self.assertNotIn("saved", data)        # state.json stays tiny
        again = State(d / "state.json")
        self.assertTrue(again.is_saved("room A", "1"))
        self.assertEqual(again.offset, 123)

    def test_legacy_state_is_migrated(self):
        d = tmpdir()
        (d / "state.json").write_text(json.dumps(
            {"saved": [["R", "7"], ["R", "8"]], "offset": 5, "identity": [1, 2]}))
        s = State(d / "state.json")
        self.assertTrue(s.is_saved("R", "8"))
        self.assertTrue((d / "saved.idx").exists())

    def test_index_is_capped_oldest_first(self):
        d = tmpdir()
        s = State(d / "state.json", max_saved=3)
        for i in range(10):
            s.mark_saved("R", i)
        self.assertEqual([k[1] for k in s.saved], ["7", "8", "9"])
        again = State(d / "state.json", max_saved=3)
        self.assertFalse(again.is_saved("R", "0"))
        self.assertTrue(again.is_saved("R", "9"))
        # compacted once the file grew past 2x the cap
        self.assertLessEqual(len((d / "saved.idx").read_text().splitlines()), 6)


class HandStoreTests(unittest.TestCase):
    def make(self, day):
        d = tmpdir()
        cfg = cfgmod.Config.load(d / "config.json")
        cfg.out_dir = str(d / "hands")
        cfg.ndjson_path = str(d / "hands.ndjson")
        state = State(d / "state.json")
        store = HandStore(cfg, state, mock.Mock(), today=lambda: day[0])
        store.compress_old_days_async = lambda: None  # run it explicitly
        return d, store

    def test_daily_files_and_compression(self):
        day = [date(2026, 12, 9)]
        d, store = self.make(day)
        store.save({"hand_id": "1", "room": "R 1"})
        day[0] = date(2026, 12, 10)
        store.save({"hand_id": "2", "room": "R 1"})
        self.assertTrue((d / "hands" / "2026-12-10" / "R_1" / "2.json").exists())
        self.assertEqual(store.compress_old_days(), 1)
        files = [p.name for p in ndjson_files(d / "hands.ndjson")]
        self.assertEqual(files, ["hands-2026-12-09.ndjson.gz",
                                 "hands-2026-12-10.ndjson"])
        with gzip.open(d / "hands-2026-12-09.ndjson.gz", "rt") as f:
            self.assertEqual(json.loads(f.readline())["hand_id"], "1")

    def test_replay_reads_every_day_including_gzipped(self):
        from coinpoker_handsaver.drain import Drain
        day = [date(2026, 12, 9)]
        d, store = self.make(day)
        complete = {"room": "R", "partial": False, "pots": [{"potId": 1}]}
        store.save(dict(complete, hand_id="1"))
        day[0] = date(2026, 12, 10)
        store.save(dict(complete, hand_id="2"))
        store.compress_old_days()
        store.config.drain.queue_dir = str(d / "q")
        drain = Drain(store.config, mock.Mock())
        self.assertEqual(drain.replay_all(store.config.ndjson_file), 2)


class LogWatcherTests(unittest.TestCase):
    def run_watcher(self, path, until):
        from coinpoker_handsaver.logwatch import LogWatcher
        lines = []
        state = State(tmpdir() / "state.json")
        w = LogWatcher(path, lines.append, state, mock.Mock(), poll_interval=0.05)
        w.start()
        deadline = time.time() + 5
        while time.time() < deadline and not until(lines):
            time.sleep(0.05)
        return w, lines

    def test_half_written_line_waits_for_its_newline(self):
        d = tmpdir()
        log = d / "main.log"
        log.write_bytes(b'one\n{"half": ')
        w, lines = self.run_watcher(log, lambda ls: len(ls) >= 1)
        time.sleep(0.2)
        self.assertEqual([l.strip() for l in lines], ["one"])
        with open(log, "ab") as f:
            f.write(b'1}\n')
        deadline = time.time() + 5
        while time.time() < deadline and len(lines) < 2:
            time.sleep(0.05)
        w.stop()
        self.assertEqual(lines[1].strip(), '{"half": 1}')

    @unittest.skipIf(os.name == "nt", "rename of an open file differs on Windows")
    def test_rotation_finishes_the_archived_file(self):
        d = tmpdir()
        log = d / "main.log"
        log.write_text("a\n")
        w, lines = self.run_watcher(log, lambda ls: len(ls) >= 1)
        w.poll_interval = 1.0  # widen the window between polls
        time.sleep(0.1)
        with open(log, "a") as f:
            f.write("b\n")          # written before rotation...
        os.rename(log, d / "main.old.log")
        log.write_text("c\n")       # ...then a fresh main.log
        deadline = time.time() + 5
        while time.time() < deadline and len(lines) < 3:
            time.sleep(0.05)
        w.stop()
        self.assertEqual([l.strip() for l in lines], ["a", "b", "c"])


class AssemblerEvictionTests(unittest.TestCase):
    def test_stale_hand_is_flushed(self):
        from coinpoker_handsaver.hands import Assembler
        now = [1000.0]
        out = []
        asm = Assembler(out.append, clock=lambda: now[0])
        asm.feed("game.seat", {"gameHandId": "9", "initTimeStamp": "1",
                               "seatId": 1, "userName": "u", "caption": "Call",
                               "betAmout": 1}, "R", None)
        self.assertEqual(asm.evict_stale(600), 0)
        now[0] += 601
        self.assertEqual(asm.evict_stale(600), 1)
        self.assertEqual(out[0]["hand_id"], "9")
        self.assertTrue(out[0]["partial"])


class HealthTests(unittest.TestCase):
    def cfg(self, **kw):
        c = cfgmod.Config.load("/nonexistent")
        for k, v in kw.items():
            setattr(c, k, v)
        return c

    def status(self, **kw):
        s = {"paused": False, "log_path": "x", "log_error": None,
             "started_at": 0, "last_hand_at": None, "drain": {"enabled": False},
             "tables": {"open_windows": 2, "status": "monitoring"}}
        s.update(kw)
        return s

    def test_all_good(self):
        h = H.evaluate(self.status(last_hand_at=990), self.cfg(), now=1000)
        self.assertEqual(h.level, H.OK)

    def test_missing_log_is_an_error(self):
        h = H.evaluate(self.status(log_path=None), self.cfg(), now=1000)
        self.assertEqual(h.level, H.ERROR)

    def test_no_hands_warns_after_grace(self):
        now = 10_000
        h = H.evaluate(self.status(last_hand_at=now - 11 * 60), self.cfg(), now=now)
        self.assertEqual([p.key for p in h.problems], ["no_hands"])
        h = H.evaluate(self.status(last_hand_at=now - 5 * 60), self.cfg(), now=now)
        self.assertEqual(h.level, H.OK)
        quiet = self.cfg(alert_no_hands_minutes=0)
        h = H.evaluate(self.status(last_hand_at=now - 99 * 60), quiet, now=now)
        self.assertEqual(h.level, H.OK)

    def test_drain_token_rejected_is_an_error(self):
        h = H.evaluate(self.status(drain={"enabled": True, "endpoint": "https://x",
                                          "paused": True}), self.cfg(), now=1000)
        self.assertEqual(h.problems[0].key, "drain_auth")

    def test_alerter_notifies_once_and_on_recovery(self):
        sent = []
        clock = [0.0]
        a = H.Alerter(lambda t, m: sent.append((t, m)), clock=lambda: clock[0])
        bad = H.Health()
        bad.add("log", H.ERROR, "log missing")
        a.update(bad)
        a.update(bad)
        self.assertEqual(len(sent), 1)
        a.update(H.Health())
        self.assertEqual(sent[-1][0], "All good")
        a.update(bad)  # flapping right back: don't nag
        self.assertEqual(len(sent), 2)

    def test_ago(self):
        self.assertEqual(H.ago(5), "5s ago")
        self.assertEqual(H.ago(125), "2 min ago")
        self.assertEqual(H.ago(3700), "1h 1m ago")


class UpdateTests(unittest.TestCase):
    def test_version_compare(self):
        from coinpoker_handsaver.updates import is_newer
        self.assertTrue(is_newer("v2.10.0", "2.9.9"))
        self.assertFalse(is_newer("v2.1.0", "2.1.0"))

    def test_check_picks_exe_asset(self):
        from coinpoker_handsaver import updates
        body = json.dumps({"tag_name": "v99.0.0", "html_url": "page",
                           "assets": [{"name": "CoinPokerHandSaver.exe",
                                       "browser_download_url": "exe-url"}]})

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        got = updates.check("o/r", opener=lambda req, timeout: Resp(body.encode()))
        self.assertEqual(got, {"version": "99.0.0", "url": "exe-url"})

    def test_check_failure_is_quiet(self):
        from coinpoker_handsaver import updates

        def boom(req, timeout):
            raise OSError("offline")
        self.assertIsNone(updates.check("o/r", opener=boom))


class CrashTests(unittest.TestCase):
    def test_restart_rate_limit(self):
        from coinpoker_handsaver import crash
        f = tmpdir() / "restarts.json"
        results = [crash.can_restart(now=1000 + i, history_file=f) for i in range(4)]
        self.assertEqual(results, [True, True, True, False])
        self.assertTrue(crash.can_restart(now=1000 + 3700, history_file=f))

    def test_relaunch_command_marks_restart(self):
        from coinpoker_handsaver import crash
        cmd = crash.relaunch_command(["run", "--hidden", "--restarted"])
        self.assertEqual(cmd[-3:], ["--restarted", "run", "--hidden"])


class DiagnosticsTests(unittest.TestCase):
    def test_bundle_never_contains_the_token(self):
        from coinpoker_handsaver import diagnostics
        cfg = cfgmod.Config.load("/nonexistent")
        cfg.drain.api_token = "SECRET-TOKEN"
        log = tmpdir() / "main.log"
        log.write_text("line\n" * 10)
        path = diagnostics.build(config=cfg, status={"log_path": str(log)},
                                 folder=tmpdir())
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            blob = b"".join(z.read(n) for n in names)
        self.assertIn("config.json", names)
        self.assertIn("coinpoker-main-tail.log", names)
        self.assertNotIn(b"SECRET-TOKEN", blob)


class SettingsTests(unittest.TestCase):
    def test_validation(self):
        from coinpoker_handsaver.dialogs import validate_settings
        ok = {"max_tables": "8", "alert_no_hands_minutes": "10",
              "drain_enabled": True, "drain_endpoint": "https://x/hands"}
        self.assertEqual(validate_settings(ok), {})
        bad = dict(ok, max_tables="eight", drain_endpoint="x.com")
        self.assertEqual(set(validate_settings(bad)), {"max_tables", "drain_endpoint"})
        self.assertIn("drain_endpoint",
                      validate_settings(dict(ok, drain_endpoint="")))

    def test_apply_settings_updates_running_app(self):
        from coinpoker_handsaver.tray import apply_settings, settings_values
        cfg = cfgmod.Config.load(tmpdir() / "config.json")
        sup = mock.Mock()
        sup.config = cfg
        values = settings_values(cfg, autostart_on=False)
        values.update(max_tables=8, games="plo", drain_enabled=True,
                      drain_endpoint="https://x/hands", drain_token="t")
        changed = apply_settings(sup, values)
        self.assertEqual((cfg.tables.max_tables, cfg.tables.games), (8, "plo"))
        sup.drain.set_enabled.assert_called_once_with(True)
        self.assertEqual(cfg.drain.api_token, "t")
        self.assertIn("drain", changed)
        saved = json.loads(Path(cfg._path).read_text())
        self.assertEqual(saved["tables"]["max_tables"], 8)

    def test_status_lines_explain_short_tables(self):
        from coinpoker_handsaver.tray import status_lines
        cfg = cfgmod.Config.load("/nonexistent")
        snap = {"health": H.Health(), "status": {
            "session_saved": 1234, "last_hand_at": time.time() - 30,
            "open_tables": 6,
            "tables": {"max_tables": 8, "status": "waiting 20s between opens"},
            "drain": {"enabled": True, "pending": 3, "sent": 1000}}}
        lines = status_lines(snap, cfg)
        self.assertEqual(lines[0], "All good")
        self.assertIn("1,234 hands", lines[1])
        self.assertEqual(lines[2], "Tables: 6 open (target 8) - waiting 20s between opens")
        self.assertEqual(lines[3], "Log drain: 3 queued - 1,000 sent")


class BalancedOpenTests(unittest.TestCase):
    def test_quota_split(self):
        from coinpoker_handsaver.cdp import CdpTableOpener as C
        self.assertEqual(C.game_quotas(8, {}), {"plo": 4, "nlh": 4})
        self.assertEqual(C.game_quotas(8, {"nlh": 8}), {"plo": 4, "nlh": 0})
        self.assertEqual(C.game_quotas(7, {"plo": 1}), {"plo": 3, "nlh": 3})

    def opener(self, lobby, open_rooms=()):
        """Fake lobby: tab name -> rows; _open_row always succeeds."""
        from coinpoker_handsaver.cdp import CdpTableOpener
        o = CdpTableOpener.__new__(CdpTableOpener)
        o.cfg = mock.Mock(max_tables=8, games="both")
        o.opened, o.tracker, o.last_open_sent = [], None, False
        o._read_open_rooms = lambda: set(open_rooms)
        o._open_row = lambda row: (setattr(o, "last_open_sent", True), row["room"])[1]

        def walk(games, handle, max_scrolls=200):
            for row in lobby.get(games, []):
                if handle(row, games):
                    return True
        o._walk = walk
        return o

    def test_both_opens_half_of_each(self):
        lobby = {"plo": [{"room": "14R PLO 0.1-0.25 (A) %d" % i} for i in range(10)],
                 "nlh": [{"room": "14R NL 0.01-0.02 (A) %d" % i} for i in range(10)]}
        with mock.patch("time.sleep"):
            opened = self.opener(lobby).open_all(limit=8, games="both")
        games = [("PLO" in r) for r in opened]
        self.assertEqual((games.count(True), games.count(False)), (4, 4))

    def test_short_game_is_filled_by_the_other(self):
        lobby = {"plo": [{"room": "14R PLO 0.1-0.25 (A) 1"}],
                 "nlh": [{"room": "14R NL 0.01-0.02 (A) %d" % i} for i in range(10)]}
        with mock.patch("time.sleep"):
            opened = self.opener(lobby).open_all(limit=8, games="both")
        self.assertEqual(len(opened), 8)
        self.assertEqual(sum("PLO" in r for r in opened), 1)


class DeadTableTests(unittest.TestCase):
    """Real pattern from a Windows session: "Table is closed" tables keep
    pinging (server_lag_value) but deal no hands."""

    def setUp(self):
        from coinpoker_handsaver.opentables import OpenTables
        self.now = time.mktime((2026, 12, 11, 5, 0, 0, 0, 0, -1))
        self.t = OpenTables(clock=lambda: self.now)

    def ev(self, secs_ago, room, cmd):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.now - secs_ago))
        self.t.feed_line("{}:000 [info]  [UNITY] Stdout: [Method] -> TransformToBean"
                         " - RoomName - {} cmd - {}".format(ts, room, cmd))

    def test_server_quit_makes_a_table_dead_immediately(self):
        self.ev(70, "R 1", "game.pre_hand_start_info")
        self.ev(60, "R 1", "game.winnerInfo")
        self.ev(5, "R 1", "game.quit_table")
        self.ev(1, "R 1", "server_lag_value")
        self.assertEqual(self.t.dead_rooms(), {"R 1"})
        self.assertEqual(self.t.open_rooms(), set())   # so it gets replaced

    def test_pings_without_hands_for_10_minutes_is_dead(self):
        for s in range(900, 0, -30):
            self.ev(s, "R 2", "server_lag_value")
        self.assertEqual(self.t.dead_rooms(), {"R 2"})

    def test_briefly_empty_table_is_not_dead(self):
        self.ev(400, "R 3", "game.pre_hand_start_info")
        for s in range(390, 0, -30):
            self.ev(s, "R 3", "game.wait_list_data")   # players left for ~6 min
        self.assertEqual(self.t.dead_rooms(), set())
        self.assertEqual(self.t.open_rooms(), {"R 3"})

    def test_hands_after_a_quit_revive_the_table(self):
        self.ev(30, "R 4", "game.quit_table")
        self.ev(10, "R 4", "game.pre_hand_start_info")
        self.assertEqual(self.t.dead_rooms(), set())

    def test_match_process_by_room_argument(self):
        from coinpoker_handsaver.winclose import match_process
        exe = r'"C:\Program Files\CoinPoker\resources\unity-resources-win-x64\CoinPoker Game\CoinPoker.exe"'
        def cmd(room, tid):
            return (exe + ' "serverIp=x:7001" "roomName={0}" "pipeName={0}" -logFile'
                    ' "C:\\x\\logs\\table_{1}.log"').format(room, tid)
        procs = [(10, r'"C:\Program Files\CoinPoker\CoinPoker.exe" --type=renderer'),
                 (11, cmd("14R NL 0.01-0.02 EV-INRIT-(A) 1943808", "1943808")),
                 (12, cmd("PLO6 0.05-0.10 BPF-RC-TB (D) 1945219", "1945219"))]
        self.assertEqual(match_process("PLO6 0.05-0.10 BPF-RC-TB (D) 1945219", procs), 12)
        self.assertEqual(match_process("Renamed table 1943808", procs), 11)  # by log file
        self.assertIsNone(match_process("Unknown 1111111", procs))
        self.assertIsNone(match_process("14R NL 0.01-0.02 EV-INRIT-(A) 1943808",
                                        procs + [(13, procs[1][1])]))     # ambiguous

    def test_keeper_replaces_closes_and_skips_dead_tables(self):
        from coinpoker_handsaver.tables import TableKeeper
        cfg = cfgmod.Config.load("/nonexistent")
        keeper = TableKeeper.__new__(TableKeeper)
        keeper.log = mock.Mock()
        keeper.dead_replaced, keeper._dead_handled = 0, {}
        keeper._cdp = mock.Mock(skip_rooms={}, tracker=self.t)
        self.ev(5, "R 1", "game.quit_table")
        self.ev(1, "R 1", "server_lag_value")
        with mock.patch("coinpoker_handsaver.winclose.close_table") as close:
            keeper._handle_dead_tables(cfg.tables)
            keeper._handle_dead_tables(cfg.tables)   # acts once per table
        close.assert_called_once_with("R 1", keeper.log)
        self.assertIn("R 1", keeper._cdp.skip_rooms)
        self.assertEqual(keeper.dead_replaced, 1)


class UpdatePromptTests(unittest.TestCase):
    def test_clicks_later_on_whichever_page_shows_the_prompt(self):
        from coinpoker_handsaver import cdp
        opener = cdp.CdpTableOpener.__new__(cdp.CdpTableOpener)
        opener.log = mock.Mock()
        opener.client = mock.Mock()
        opener.client.page_targets.return_value = [{"id": "lobby"}, {"id": "updater"}]
        opener.client.evaluate.side_effect = [None, "Download later"]
        with mock.patch.object(cdp.time, "sleep"):
            self.assertEqual(opener.dismiss_update_prompt(), "Download later")
        self.assertEqual(opener.client.evaluate.call_args[1]["target"], {"id": "updater"})

    def test_no_client_is_harmless(self):
        from coinpoker_handsaver import cdp
        opener = cdp.CdpTableOpener.__new__(cdp.CdpTableOpener)
        opener.log = mock.Mock()
        opener.client = mock.Mock()
        opener.client.page_targets.side_effect = cdp.CdpError("down")
        self.assertIsNone(opener.dismiss_update_prompt())


class MinBlindTests(unittest.TestCase):
    def opener(self, plo=0, nlh=0):
        from coinpoker_handsaver.cdp import CdpTableOpener
        o = CdpTableOpener.__new__(CdpTableOpener)
        o.cfg = mock.Mock(min_big_blind_plo=plo, min_big_blind_nlh=nlh)
        return o

    def test_big_blind_from_real_table_names(self):
        from coinpoker_handsaver.cdp import CdpTableOpener as O
        self.assertEqual(O.big_blind("16th-PLO5 0.25-0.50-BPF-RC-TR (D) 1947862"), 0.5)
        self.assertEqual(O.big_blind("14R NL 0.10-0.25 EV-INRIT-ANTE (A) 1948732"), 0.25)
        self.assertEqual(O.big_blind("16th-PLO5 1-2-BPF-RC-TR (D) 1949756"), 2)
        self.assertEqual(O.big_blind("14R NL 0.01-0.02 EV-INRIT-(A) 1943808"), 0.02)
        self.assertIsNone(O.big_blind("Mystery table 1234567"))

    def test_minimum_is_per_game(self):
        o = self.opener(plo=0.5, nlh=0.25)
        row = lambda room: {"room": room}
        self.assertTrue(o._row_wanted(row("16th-PLO5 0.25-0.50-BPF-RC-TR (D) 1"), "both"))
        self.assertFalse(o._row_wanted(row("PLO6 0.05-0.10 BPF-RC-TB (D) 2"), "both"))
        self.assertTrue(o._row_wanted(row("14R NL 0.10-0.25 EV-INRIT-ANTE (A) 3"), "both"))
        self.assertFalse(o._row_wanted(row("14R NL 0.01-0.02 EV-INRIT-(A) 4"), "both"))

    def test_game_from_lobby_type_or_tab_when_the_name_does_not_say(self):
        o = self.opener(plo=1, nlh=0.25)
        room = "14R 0.05-0.10 EV-INRIT-BPR-RC-TB (B) 1946237"
        self.assertFalse(o._row_wanted({"room": room, "variant": "Texas Holdem"}, "both"))
        self.assertFalse(o._row_wanted({"room": room}, "nlh"))
        room2 = "14R 1-2 RIT-ANTE NOLP (A) 1949775"
        self.assertTrue(o._row_wanted({"room": room2}, "nlh"))
        self.assertTrue(o._row_wanted({"room": room2}, "both"))  # 2 >= lower min

    def test_zero_means_any_and_unknown_stakes_are_skipped_only_with_a_minimum(self):
        self.assertTrue(self.opener()._row_wanted({"room": "PLO6 0.05-0.10 (D) 2"}, "both"))
        self.assertFalse(self.opener(plo=1)._row_wanted({"room": "PLO weird 5"}, "both"))

    def test_settings_accept_decimal_comma(self):
        from coinpoker_handsaver.dialogs import validate_settings
        ok = {"max_tables": "8", "alert_no_hands_minutes": "10",
              "min_big_blind_plo": "0,5", "min_big_blind_nlh": "0"}
        self.assertEqual(validate_settings(ok), {})
        self.assertIn("min_big_blind_nlh",
                      validate_settings(dict(ok, min_big_blind_nlh="cheap")))


if __name__ == "__main__":
    unittest.main()
