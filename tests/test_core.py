import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import coinpoker_handsaver.config as cfgmod
from coinpoker_handsaver.hands import Assembler, detect_variant, game_family
from coinpoker_handsaver.storage import State
from coinpoker_handsaver.tables import ActionRunner


def log_line(cmd, bean, room="PLO6 0.01-0.02 (A) 123", ts="2026-01-01 12:00:00:000"):
    obj = {"Data": {"cmd_bean": {"Cmd": cmd, "BeanData": bean, "RoomName": room}}}
    return "{} {}".format(ts, json.dumps(obj))


class ParserTests(unittest.TestCase):
    def test_hand_is_assembled_and_flushed(self):
        emitted = []
        asm = Assembler(emitted.append)
        asm.feed_line(log_line("game.pre_hand_start_info",
                               {"gameHandId": "1", "initTimeStamp": "1",
                                "sbAmount": 0.01, "bbAmount": 0.02}))
        asm.feed_line(log_line("game.seatInfo",
                               {"gameHandId": "1", "initTimeStamp": "2",
                                "seatResponseDataList": [
                                    {"seatId": 1, "userName": "hero", "userChips": 2.0}]}))
        asm.feed_line(log_line("game.seat",
                               {"gameHandId": "1", "initTimeStamp": "3", "seatId": 1,
                                "userName": "hero", "caption": "Raise", "betAmout": 0.06}))
        asm.feed_line(log_line("game.winnerInfo",
                               {"gameHandId": "1", "initTimeStamp": "4",
                                "winnerDataList": [
                                    {"potId": 1, "potAmount": 0.12,
                                     "potAmountAfterRake": 0.10,
                                     "winnerDetails": {"winnerList": [
                                         {"playerName": "hero",
                                          "winAmountFromPot": 0.10,
                                          "actualWinAmount": 0.10}]}}]}))
        asm.feed_line(log_line("game.reset_data", {"gameHandId": "1", "initTimeStamp": "5"}))
        self.assertEqual(len(emitted), 1)
        rec = emitted[0]
        self.assertEqual(rec["hand_id"], "1")
        self.assertFalse(rec["partial"])
        self.assertEqual(rec["stakes"]["sb"], 0.01)
        self.assertEqual(len(rec["players"]), 1)
        self.assertEqual(rec["actions"][0]["action"], "Raise")

    def test_state_dedup(self):
        state = State(str(Path(tempfile.mkdtemp()) / "state.json"))
        state.mark_saved("PLO6 0.01-0.02 (A) 123", "1")
        emitted = []
        asm = Assembler(emitted.append, state.is_saved)
        asm.feed_line(log_line("game.pre_hand_start_info",
                               {"gameHandId": "1", "initTimeStamp": "1"}))
        asm.flush_all()
        self.assertEqual(emitted, [])


class CdpTests(unittest.TestCase):
    def test_js_placeholder_substitution(self):
        from coinpoker_handsaver.cdp import _js
        src = r"const room = __ROOM__; const n = __COUNT__;"
        out = _js(src, room="14R NL (A) 42", count=3)
        self.assertIn('const room = "14R NL (A) 42"', out)
        self.assertIn("const n = 3", out)
        self.assertNotIn("__", out)

    def test_find_row_matches_room_or_table_id(self):
        from coinpoker_handsaver.cdp import CdpTableOpener
        rows = [
            {"room": "14R PLO 0.10-0.25 (A) 1822379", "tableId": 1822379,
             "id": "14R PLO 0.10-0.25 (A) 1822379"},
            {"room": "14R NL 0.01-0.02 (A) 1819892", "tableId": 1819892,
             "id": "14R NL 0.01-0.02 (A) 1819892"},
        ]
        opener = CdpTableOpener.__new__(CdpTableOpener)
        self.assertEqual(opener._find_row("1822379", rows)["tableId"], 1822379)
        self.assertEqual(opener._find_row(r"14R\s+NL", rows)["tableId"], 1819892)
        self.assertIsNone(opener._find_row("not present", rows))

    def test_cdp_config_fields_default(self):
        cfg = cfgmod.Config.load("/nonexistent-config-file")
        self.assertEqual(cfg.tables.mode, "cdp")
        self.assertEqual(cfg.tables.cdp_port, 9222)
        self.assertTrue(cfg.tables.cdp_copy_profile)
        self.assertEqual(cfg.tables.targets, [])

    def test_one_click_defaults(self):
        cfg = cfgmod.Config.load("/nonexistent-config-file")
        self.assertTrue(cfg.tables.enabled)
        self.assertEqual(cfg.tables.max_tables, 20)
        self.assertEqual(cfg.tables.games, "both")
        self.assertTrue(cfg.tables.auto_open)
        self.assertTrue(cfg.tables.auto_launch)
        self.assertTrue(cfg.tables.reopen_closed)
        self.assertIsNone(cfg.tables.client_path)

    def test_legacy_config_is_enabled(self):
        raw = json.loads(json.dumps(cfgmod.DEFAULT_CONFIG))
        for key in ("max_tables", "games", "auto_open", "auto_launch",
                    "reopen_closed", "client_path"):
            raw["tables"].pop(key, None)
        raw["tables"]["enabled"] = False
        path = Path(tempfile.mkdtemp()) / "config.json"
        path.write_text(json.dumps(raw))
        cfg = cfgmod.Config.load(path)
        self.assertTrue(cfg.tables.enabled)
        self.assertEqual(cfg.tables.max_tables, 20)
        self.assertEqual(cfg.tables.cooldown_seconds, 15)

    def test_config_save_persists_tray_changes(self):
        path = Path(tempfile.mkdtemp()) / "config.json"
        cfg = cfgmod.Config.load(path)
        cfg.tables.max_tables = 7
        cfg.tables.games = "plo"
        cfg.tables.auto_open = False
        cfg.save()
        again = cfgmod.Config.load(path)
        self.assertEqual(again.tables.max_tables, 7)
        self.assertEqual(again.tables.games, "plo")
        self.assertFalse(again.tables.auto_open)

    def test_open_rooms_derived_from_log(self):
        from coinpoker_handsaver.cdp import CdpTableOpener
        log = Path(tempfile.mkdtemp()) / "main.log"
        log.write_text(
            "[info] [UNITY] [openTable] Opening new table: ROOM A\n"
            "[info] [UNITY] [openTable] Opening new table: ROOM B\n"
            "[info] [UNITY] Game table exited - ROOM A code=0 signal=null\n")
        opener = CdpTableOpener.__new__(CdpTableOpener)
        opener.log_path = log
        self.assertEqual(opener._read_open_rooms(), {"ROOM B"})

    def test_row_game_filter(self):
        from coinpoker_handsaver.cdp import CdpTableOpener
        plo = {"room": "14R PLO 0.10-0.25 (A) 1822379", "variant": "Omaha"}
        nlh = {"room": "14R NL 0.01-0.02 (A) 1819892", "variant": "Holdem"}
        self.assertTrue(CdpTableOpener._row_matches_games(plo, "plo"))
        self.assertFalse(CdpTableOpener._row_matches_games(plo, "nlh"))
        self.assertTrue(CdpTableOpener._row_matches_games(nlh, "nlh"))
        self.assertFalse(CdpTableOpener._row_matches_games(nlh, "plo"))
        self.assertTrue(CdpTableOpener._row_matches_games(plo, "both"))

    def test_expected_count_follows_max_tables(self):
        from coinpoker_handsaver.tables import TableKeeper
        cfg = cfgmod.Config.load("/nonexistent-config-file")
        keeper = TableKeeper.__new__(TableKeeper)
        keeper.config = cfg
        cfg.tables.max_tables = 5
        cfg.tables.targets = []
        self.assertEqual(keeper._expected_count(cfg.tables), 5)
        cfg.tables.targets = [{"room": "a"}, {"room": "b"}]
        self.assertEqual(keeper._expected_count(cfg.tables), 2)
        cfg.tables.max_tables = 1
        self.assertEqual(keeper._expected_count(cfg.tables), 1)
        cfg.tables.max_tables = 0
        self.assertEqual(keeper._expected_count(cfg.tables), 2)


class GameTypeTests(unittest.TestCase):
    def test_variant_detected_from_room_name(self):
        self.assertEqual(detect_variant("PLO6 0.01-0.02 (A) 123"), "PLO6")
        self.assertEqual(detect_variant("16th-PLO5 0.05-0.10 (D) 1819617"), "PLO5")
        self.assertEqual(detect_variant("14R PLO 0.50-1 NOLP(A) 1818209"), "PLO")
        self.assertEqual(detect_variant("NLH 0.01-0.02 (A) 42"), "NLH")
        # Real CoinPoker hold'em rooms use the bare "NL" token.
        self.assertEqual(
            detect_variant("14R NL 0.01-0.02 EV-INRIT-(A) 1819892"), "NLH")
        self.assertEqual(game_family(detect_variant(
            "14R NL 0.01-0.02 EV-INRIT-(A) 1819892")), "NLH")
        self.assertEqual(detect_variant("Texas Hold'em 0.05-0.10 99"), "NLH")
        self.assertEqual(game_family("PLO5"), "PLO")
        self.assertEqual(game_family("NLH"), "NLH")
        self.assertEqual(game_family("something else"), "OTHER")

    def test_mini_game_id_overrides_room_name(self):
        emitted = []
        asm = Assembler(emitted.append)
        asm.feed_line(log_line(
            "game.game_alldata",
            {"gameHandId": "9", "initTimeStamp": "1",
             "roomProperties": {"miniGameTypeId": 2}},
            room="14R PLO 0.50-1 NOLP(A) 1818209"))
        h = asm.open[("14R PLO 0.50-1 NOLP(A) 1818209", "9")]
        self.assertEqual(h.variant, "PLO4")
        self.assertEqual(h.game_type, "PLO")

    def test_game_id_propagates_to_later_hands_in_same_room(self):
        """game_alldata is logged once per table, not once per hand."""
        emitted = []
        asm = Assembler(emitted.append)
        room = "14R NL 0.01-0.02 EV-INRIT-(A) 1819892"
        asm.feed_line(log_line(
            "game.game_alldata",
            {"gameHandId": "1", "initTimeStamp": "1",
             "roomProperties": {"miniGameTypeId": 1}}, room=room))
        asm.feed_line(log_line("game.reset_data",
                               {"gameHandId": "1", "initTimeStamp": "2"}, room=room))
        # No game_alldata for hand 2 — it must still be typed NLH.
        asm.feed_line(log_line(
            "game.pre_hand_start_info",
            {"gameHandId": "2", "initTimeStamp": "3", "sbAmount": 0.01,
             "bbAmount": 0.02}, room=room))
        asm.feed_line(log_line("game.reset_data",
                               {"gameHandId": "2", "initTimeStamp": "4"}, room=room))
        self.assertEqual(len(emitted), 2)
        for rec in emitted:
            self.assertEqual(rec["variant"], "NLH")
            self.assertEqual(rec["game_type"], "NLH")

    def test_nlh_hand_is_saved(self):
        emitted = []
        asm = Assembler(emitted.append)
        room = "NLH 0.01-0.02 (A) 555"
        asm.feed_line(log_line(
            "game.game_alldata",
            {"gameHandId": "100", "initTimeStamp": "1",
             "roomProperties": {"miniGameTypeId": 1}}, room=room))
        asm.feed_line(log_line(
            "game.pre_hand_start_info",
            {"gameHandId": "100", "initTimeStamp": "2", "sbAmount": 0.01,
             "bbAmount": 0.02}, room=room))
        asm.feed_line(log_line(
            "game.seatInfo",
            {"gameHandId": "100", "initTimeStamp": "3",
             "seatResponseDataList": [
                 {"seatId": 2, "userName": "hero", "userChips": 2.0}]}, room=room))
        asm.feed_line(log_line(
            "game.winnerInfo",
            {"gameHandId": "100", "initTimeStamp": "4",
             "winnerDataList": [
                 {"potId": 1, "potAmount": 0.12, "potAmountAfterRake": 0.10,
                  "winnerDetails": {"winnerList": [
                      {"playerName": "hero", "winAmountFromPot": 0.10,
                       "actualWinAmount": 0.10}]}}]}, room=room))
        asm.feed_line(log_line("game.reset_data",
                               {"gameHandId": "100", "initTimeStamp": "5"}, room=room))
        self.assertEqual(len(emitted), 1)
        rec = emitted[0]
        self.assertEqual(rec["variant"], "NLH")
        self.assertEqual(rec["game_type"], "NLH")
        self.assertFalse(rec["partial"])
        self.assertEqual(rec["stakes"]["bb"], 0.02)

    def test_window_patterns_cover_both_game_types(self):
        pats = cfgmod.DEFAULT_CONFIG["tables"]["window_title_patterns"]
        for pat in ("plo", "nlh", "holdem"):
            with self.subTest(pat=pat):
                self.assertTrue(any(pat in p.lower() for p in pats))

    def test_existing_config_gains_nlh_pattern(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            path.write_text(json.dumps({
                "tables": {"window_title_patterns": ["coinpoker", "plo"]}}))
            conf = cfgmod.Config.load(path)
            self.assertIn("plo", conf.tables.window_title_patterns)
            self.assertIn("nlh", conf.tables.window_title_patterns)


class TableScrollTests(unittest.TestCase):
    def test_scroll_step_moves_then_scrolls(self):
        logger = mock.Mock()
        runner = ActionRunner(logger)
        gui = mock.Mock()
        with mock.patch("coinpoker_handsaver.tables.is_windows", return_value=True), \
                mock.patch.object(runner, "_gui", return_value=gui):
            ok = runner.run([{"action": "scroll", "x": 800, "y": 400, "clicks": -3}])
        self.assertTrue(ok)
        gui.moveTo.assert_called_once_with(800.0, 400.0)
        gui.scroll.assert_called_once_with(-3)

    def test_scroll_includes_positive_direction(self):
        logger = mock.Mock()
        runner = ActionRunner(logger)
        gui = mock.Mock()
        with mock.patch("coinpoker_handsaver.tables.is_windows", return_value=True), \
                mock.patch.object(runner, "_gui", return_value=gui):
            runner.run([{"action": "scroll", "x": 10, "y": 20, "clicks": 2}])
        gui.scroll.assert_called_once_with(2)

    def test_unknown_action_does_not_abort(self):
        logger = mock.Mock()
        runner = ActionRunner(logger)
        with mock.patch("coinpoker_handsaver.tables.is_windows", return_value=True):
            ok = runner.run([{"action": "no_such_action"}])
        self.assertTrue(ok)
        logger.warning.assert_called()


class DrainTests(unittest.TestCase):
    def _drain(self, **overrides):
        import coinpoker_handsaver.drain as drainmod
        cfg = cfgmod.Config.load("/nonexistent-config-file")
        for k, v in overrides.items():
            setattr(cfg.drain, k, v)
        cfg.drain.queue_dir = str(Path(tempfile.mkdtemp()) / "queue")
        return drainmod.Drain(cfg, mock.Mock()), cfg

    def test_drain_defaults_and_token_redaction(self):
        cfg = cfgmod.Config.load("/nonexistent-config-file")
        self.assertFalse(cfg.drain.enabled)
        self.assertIsNone(cfg.drain.endpoint)
        cfg.drain.api_token = "super-secret"
        self.assertNotIn("super-secret", json.dumps(cfg.to_dict()))
        path = Path(tempfile.mkdtemp()) / "config.json"
        cfg.save(path)
        self.assertIn("super-secret", path.read_text())  # real config keeps it

    def test_envelope_shape(self):
        d, _ = self._drain()
        env = d.envelope({"hand_id": "42", "room": "R"})
        self.assertEqual(env["schema"], "coinpoker-hand.v1")
        self.assertEqual(env["event_id"], "42")
        self.assertEqual(env["hand"]["room"], "R")
        self.assertTrue(env["emitted_at"].endswith("Z"))

    def test_enqueue_writes_durable_spool(self):
        d, _ = self._drain()
        path = d.enqueue({"hand_id": "42", "pots": [{"potId": 1}]})
        self.assertTrue(path.exists())
        self.assertEqual(len(d._pending_files()), 1)
        self.assertEqual(json.loads(path.read_text())["event_id"], "42")

    def test_post_sends_bearer_token_and_idempotency_key(self):
        from urllib.error import HTTPError
        d, cfg = self._drain(endpoint="https://example.test/hooks",
                             api_token="tok")
        env = d.envelope({"hand_id": "42"})
        class Resp:
            status = 204
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                        return_value=Resp()) as m:
            result = d._post(env)
        self.assertTrue(result.ok)
        req = m.call_args[0][0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.headers.get("Authorization"), "Bearer tok")
        self.assertEqual(json.loads(req.data.decode())["event_id"], "42")
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                        side_effect=HTTPError("u", 503, "x", {}, None)):
            result = d._post(env)
        self.assertFalse(result.ok)
        self.assertTrue(result.retryable)
        self.assertIn("503", result.detail)

    def test_worker_deletes_on_success_and_retries_on_failure(self):
        from urllib.error import HTTPError
        d, cfg = self._drain(endpoint="https://example.test/hooks",
                             max_attempts=2)
        envpath = d.enqueue({"hand_id": "42", "pots": [{"potId": 1}]})
        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                        return_value=Resp()):
            d._process()
        self.assertFalse(envpath.exists())
        self.assertEqual(d.sent, 1)
        # Second hand fails, is renamed with an attempt counter, then quarantined.
        p = d.enqueue({"hand_id": "43", "pots": [{"potId": 1}]})
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                        side_effect=HTTPError("u", 500, "x", {}, None)):
            d._process()
        retried = p.with_name(p.name + ".1")
        self.assertTrue(retried.exists())
        import os
        import time
        old = time.time() - 10
        os.utime(str(retried), (old, old))
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                        side_effect=HTTPError("u", 500, "x", {}, None)):
            d._process()
        self.assertTrue((d.failed_dir / (p.name + ".1")).exists())
        self.assertEqual(d.stats()["quarantined"], 1)

    def test_replay_from_ndjson(self):
        d, _ = self._drain()
        path = Path(tempfile.mkdtemp()) / "hands.ndjson"
        path.write_text('\n'.join([
            json.dumps({"hand_id": "1", "pots": [{"potId": 1}]}),
            "not json",
            json.dumps({"hand_id": "2", "pots": [{"potId": 1}]}),
        ]))
        self.assertEqual(d.replay_from_ndjson(path), 2)
        self.assertEqual(len(d._pending_files()), 2)

    def test_409_counts_as_delivered(self):
        from urllib.error import HTTPError
        d, _ = self._drain(endpoint="https://example.test/hooks")
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                        side_effect=HTTPError("u", 409, "x", {}, None)):
            result = d._post(d.envelope({"hand_id": "42"}))
        self.assertTrue(result.ok)
        self.assertIn("409", result.detail)
        self.assertFalse(result.retryable)

    def test_400_and_422_are_quarantined_immediately(self):
        from urllib.error import HTTPError
        for code in (400, 422):
            d, _ = self._drain(endpoint="https://example.test/hooks",
                               max_attempts=8)
            path = d.enqueue({"hand_id": str(code), "pots": [{"potId": 1}]})
            with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                            side_effect=HTTPError("u", code, "x", {}, None)):
                d._process()
            self.assertFalse(path.exists())
            self.assertTrue((d.failed_dir / path.name).exists())
            self.assertEqual(d.failed_attempts, 1)

    def test_401_pauses_and_keeps_every_queued_hand(self):
        from urllib.error import HTTPError
        d, _ = self._drain(endpoint="https://example.test/hooks")
        p1 = d.enqueue({"hand_id": "1", "pots": [{"potId": 1}]})
        p2 = d.enqueue({"hand_id": "2", "pots": [{"potId": 1}]})
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                        side_effect=HTTPError("u", 401, "x", {}, None)):
            d._process()
        self.assertTrue(d.paused)
        self.assertTrue(p1.exists() and p2.exists())
        self.assertEqual(len(d._pending_files()), 2)
        self.assertTrue(d.stats()["paused"])
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen") as m:
            d._process()
        m.assert_not_called()
        d.resume()
        self.assertFalse(d.paused)
        class Resp:
            status = 204
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch("coinpoker_handsaver.drain.urllib.request.urlopen",
                        return_value=Resp()):
            d._process()
        self.assertEqual(d.sent, 2)
        self.assertEqual(d.stats()["pending"], 0)

    def test_partial_hands_are_not_queued(self):
        d, _ = self._drain()
        self.assertIsNone(d.enqueue({"hand_id": "1", "partial": True,
                                     "pots": [{"potId": 1}]}))
        self.assertEqual(len(d._pending_files()), 0)
        path = Path(tempfile.mkdtemp()) / "hands.ndjson"
        path.write_text('\n'.join([
            json.dumps({"hand_id": "1", "partial": True,
                        "pots": [{"potId": 1}]}),
            json.dumps({"hand_id": "2", "partial": False,
                        "pots": [{"potId": 1}]}),
        ]))
        self.assertEqual(d.replay_from_ndjson(path), 1)
        self.assertEqual(len(d._pending_files()), 1)

    def test_legacy_no_pots_hand_is_not_queued(self):
        """Older records can say partial:false yet have no pots/result."""
        d, _ = self._drain()
        self.assertIsNone(d.enqueue({"hand_id": "1", "partial": False,
                                     "pots": []}))
        self.assertEqual(len(d._pending_files()), 0)
        path = Path(tempfile.mkdtemp()) / "hands.ndjson"
        path.write_text('\n'.join([
            json.dumps({"hand_id": "1", "partial": False, "pots": []}),
            json.dumps({"hand_id": "2", "partial": False,
                        "pots": [{"potId": 1}]}),
        ]))
        self.assertEqual(d.replay_from_ndjson(path), 1)
        self.assertEqual(len(d._pending_files()), 1)


class ResultIntegrityTests(unittest.TestCase):
    def test_hand_without_pots_is_partial(self):
        from coinpoker_handsaver.hands import Hand
        h = Hand("1", "PLO 0.01-0.02 (A) 1")
        h.add("game.pre_hand_start_info", {"initTimeStamp": "1"}, "ts")
        self.assertTrue(h.to_record()["partial"])  # arrived, but no result
        h.pots_by_id[None] = {"potId": None, "amount": 1.0}
        self.assertFalse(h.to_record()["partial"])  # winnerInfo arrived


class LogPathTests(unittest.TestCase):
    """CoinPoker launched with --user-data-dir writes main.log in that profile."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.default_log = self.tmp / "CoinPoker" / "logs" / "main.log"
        self.profile = self.tmp / "cdp-profile"
        self.profile_log = self.profile / "logs" / "main.log"
        for p in (self.default_log, self.profile_log):
            p.parent.mkdir(parents=True)
            p.write_text("x\n")
        self.cfg = cfgmod.Config.load(self.tmp / "config.json")
        self.cfg.tables.cdp_profile_dir = str(self.profile)
        patcher = mock.patch.object(cfgmod, "detect_log_paths",
                                    return_value=[self.default_log])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _age(self, path, seconds_ago):
        import os, time
        t = time.time() - seconds_ago
        os.utime(path, (t, t))

    def test_active_cdp_profile_log_beats_stale_default(self):
        self._age(self.default_log, 3600)
        self._age(self.profile_log, 1)
        self.assertEqual(cfgmod.resolve_log_path(self.cfg), self.profile_log)

    def test_default_log_used_when_it_is_the_active_one(self):
        self._age(self.default_log, 1)
        self._age(self.profile_log, 3600)
        self.assertEqual(cfgmod.resolve_log_path(self.cfg), self.default_log)

    def test_explicit_log_path_always_wins(self):
        self._age(self.default_log, 3600)
        self.cfg.log_path = str(self.default_log)
        self.assertEqual(cfgmod.resolve_log_path(self.cfg), self.default_log)

    def test_cdp_opener_uses_same_profile_dir(self):
        from coinpoker_handsaver.cdp import CdpTableOpener
        opener = CdpTableOpener(self.cfg.tables, None, mock.Mock())
        self.assertEqual(opener.profile_dir(), self.profile)

    def test_supervisor_switches_only_when_new_log_is_clearly_fresher(self):
        from coinpoker_handsaver.supervisor import Supervisor
        sup = Supervisor.__new__(Supervisor)
        sup.log_path = self.default_log
        self._age(self.default_log, 5)
        self._age(self.profile_log, 1)
        self.assertFalse(sup._should_switch(self.profile_log))  # both live
        self._age(self.default_log, 3600)
        self.assertTrue(sup._should_switch(self.profile_log))   # old one stale
        self.assertFalse(sup._should_switch(self.default_log))  # same file


class ShutdownTests(unittest.TestCase):
    def test_failing_step_does_not_skip_the_rest(self):
        import threading
        from coinpoker_handsaver.supervisor import Supervisor
        sup = Supervisor.__new__(Supervisor)
        sup.stop_event = threading.Event()
        sup.log = mock.Mock()
        sup.watcher = mock.Mock()
        sup.keeper = mock.Mock()
        sup.keeper.stop.side_effect = RuntimeError("CDP hung up")
        sup.asm = mock.Mock()
        sup.state = mock.Mock()
        sup.state.persist.side_effect = PermissionError("file in use")
        sup.drain = mock.Mock()
        sup.store = mock.Mock(count=3)
        sup.stop()
        sup.asm.flush_all.assert_called_once()
        sup.drain.stop.assert_called_once()
        sup.stop()  # second call (tray exit + cmd_run finally) is a no-op
        sup.drain.stop.assert_called_once()


class SingleInstanceTests(unittest.TestCase):
    def test_second_instance_is_refused(self):
        import subprocess, sys
        from coinpoker_handsaver import singleinstance
        d = tempfile.mkdtemp()
        self.assertTrue(singleinstance.acquire(lock_dir=d))
        code = ("import sys; from coinpoker_handsaver import singleinstance as s;"
                "sys.exit(0 if s.acquire(lock_dir=sys.argv[1]) else 3)")
        r = subprocess.run([sys.executable, "-c", code, d],
                           cwd=str(Path(__file__).resolve().parent.parent))
        self.assertEqual(r.returncode, 3)


class BettingRoundTests(unittest.TestCase):
    """Event order as CoinPoker logs it (checked against a real main.log)."""

    def play(self, events, seats=("a", "b", "c")):
        emitted = []
        asm = Assembler(emitted.append)
        n = [0]

        def ev(cmd, **bean):
            n[0] += 1
            bean.update(gameHandId="7", initTimeStamp=str(n[0]))
            asm.feed_line(log_line(cmd, bean))

        ev("game.pre_hand_start_info", sbAmount=0.1, bbAmount=0.25)
        ev("game.seatInfo", seatResponseDataList=[
            {"seatId": i + 1, "userName": u, "userChips": 10.0}
            for i, u in enumerate(seats + ("late",))])  # "late" sits down, not dealt
        for e in events:
            if e[0] == "seat":
                _, user, cap, amt = e
                ev("game.seat", seatId=seats.index(user) + 1, userName=user,
                   caption=cap, betAmout=amt)
            elif e[0] == "turn":
                ev("game.user_turn", whoseTurn=e[1])
            elif e[0] == "board":
                ev("game.dealer_cards", dealerCards={"FLOP": [
                    {"suit": "SPADES", "value": "ACE"}] * 3})
            elif e[0] == "pot":
                ev("game.potInfo", roundName=e[1], isRoundEnd=e[2])
        ev("game.winnerInfo", winnerDataList=[{"potId": 1, "potAmount": 1.0}])
        ev("game.reset_data")
        return emitted[0]

    def streets(self, rec):
        return [(a["street"], a["userName"], a["action"], a.get("implied"))
                for a in rec["actions"]]

    def test_flop_opening_bet_is_on_the_flop(self):
        # potInfo(FLOP) arrives only AFTER the flop's first action.
        rec = self.play([
            ("seat", "a", "Ante", 0.06), ("pot", "ANTE", False),
            ("seat", "a", "SB", 0.1), ("pot", "PREFLOP", False),
            ("seat", "b", "BB", 0.25),
            ("seat", "a", "Call", 0.25), ("seat", "b", "Check", 0.25),
            ("pot", "PREFLOP", True), ("board",),
            ("seat", "a", "Raise", 0.5), ("pot", "FLOP", False),
            ("seat", "b", "Call", 0.5)], seats=("a", "b"))
        self.assertEqual(self.streets(rec), [
            ("PREFLOP", "a", "Ante", None), ("PREFLOP", "a", "SB", None),
            ("PREFLOP", "b", "BB", None), ("PREFLOP", "a", "Call", None),
            ("PREFLOP", "b", "Check", None),
            ("FLOP", "a", "Raise", None), ("FLOP", "b", "Call", None)])

    def test_player_who_sat_down_mid_hand_is_not_listed(self):
        rec = self.play([("seat", "a", "SB", 0.1), ("seat", "b", "BB", 0.25),
                         ("seat", "a", "Fold", 0.1)], seats=("a", "b"))
        self.assertEqual([p["userName"] for p in rec["players"]], ["a", "b"])

    def test_timeout_at_end_of_round_is_a_check(self):
        rec = self.play([
            ("seat", "a", "SB", 0.1), ("seat", "b", "BB", 0.25),
            ("seat", "a", "Call", 0.25), ("seat", "b", "Check", 0.25),
            ("board",), ("turn", "a"), ("seat", "a", "Check", 0.0),
            ("turn", "b"), ("pot", "FLOP", True)], seats=("a", "b"))
        self.assertEqual(self.streets(rec)[-1], ("FLOP", "b", "Check", "timeout"))

    def test_timeout_shown_by_turn_moving_on(self):
        rec = self.play([
            ("seat", "a", "SB", 0.1), ("seat", "b", "BB", 0.25),
            ("turn", "c"), ("seat", "c", "Raise", 1.0),
            ("turn", "a"), ("turn", "b"), ("seat", "b", "Fold", 0.25)])
        self.assertIn(("PREFLOP", "a", "Fold", "timeout"), self.streets(rec))

    def test_timed_out_player_who_acts_later_had_called(self):
        rec = self.play([
            ("seat", "a", "SB", 0.1), ("seat", "b", "BB", 0.25),
            ("turn", "c"), ("seat", "c", "Raise", 1.0),
            ("turn", "a"), ("seat", "b", "Call", 1.0),   # a's call not logged
            ("board",), ("seat", "a", "Check", 0.0)])
        acts = rec["actions"]
        a_pre = [x for x in acts if x["userName"] == "a" and x.get("implied")][0]
        self.assertEqual((a_pre["action"], a_pre["amount"], a_pre["implied"]),
                         ("Call", 1.0, "unlogged call"))


class OpenTablesTests(unittest.TestCase):
    """Counting open tables must survive main.log rotation."""

    def setUp(self):
        import time as _t
        from coinpoker_handsaver.opentables import OpenTables
        self.now = _t.mktime((2026, 11, 21, 23, 50, 0, 0, 0, -1))
        self.t = OpenTables(clock=lambda: self.now)

    def line(self, secs_ago, text):
        import time as _t
        ts = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(self.now - secs_ago))
        self.t.feed_line("{}:000 [info]  [UNITY] {}".format(ts, text))

    def traffic(self, secs_ago, room):
        self.line(secs_ago, "Stdout: [Method] -> TransformToBean - RoomName - "
                            "{} cmd - server_lag_value".format(room))

    def test_traffic_counts_without_an_opening_line(self):
        # After rotation the "Opening new table" lines are in the archive.
        self.traffic(5, "14R PLO 0.10-0.25 (A) 1")
        self.traffic(3, "14R NL 0.01-0.02 (A) 2")
        self.assertEqual(len(self.t.open_rooms()), 2)

    def test_exited_and_silent_tables_are_not_open(self):
        self.traffic(10, "A 1")
        self.line(5, "Game table exited - A 1 code=null signal=SIGTERM")
        self.traffic(600, "B 2")  # silent for 10 minutes
        self.assertEqual(self.t.open_rooms(), set())

    def test_requested_table_counts_before_any_traffic(self):
        self.t.mark_requested("C 3")
        self.assertEqual(self.t.open_rooms(), {"C 3"})

    def test_late_messages_after_exit_do_not_reopen(self):
        self.traffic(30, "A 1")
        self.line(20, "Game table exited - A 1 code=0 signal=null")
        self.traffic(15, "A 1")  # in-flight / wait-list message after close
        self.assertEqual(self.t.open_rooms(), set())
        self.line(10, "[openTable] Request for: A 1")  # really reopened
        self.traffic(5, "A 1")
        self.assertEqual(self.t.open_rooms(), {"A 1"})

    def test_open_is_confirmed_by_request_line(self):
        self.line(0, "[openTable] Request for: D 4")
        self.assertTrue(self.t.open_confirmed("D 4", self.now - 2))
        self.assertFalse(self.t.open_confirmed("E 5", self.now - 2))


if __name__ == "__main__":
    unittest.main()
