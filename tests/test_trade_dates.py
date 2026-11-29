"""Offline regression against the repository's frozen Nov 26–28 2026 JSONL files."""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import collect
import news
import publish
import report
from asset_sessions import INSTRUMENTS, KST, NY, UTC, close_at, window
from observations import pack
from report_data import build_view, can_review, chart_path, fact_table, model_data, verified_moves

RAW = ROOT / "snapshots"
D = date.fromisoformat
T = datetime.fromisoformat
HASHES = ("38c4f57eaaf8e96a90aadb91b24a61b3dec7251f",
          "6483f38c3f622e4008d220afdaba021e4b564238",
          "6572d5b7cbe34f21cdedcc9de668ead47b73dd13")
NO_IO = AssertionError("offline regression attempted a network connection")


def raw(day):
    return json.loads((RAW / f"2026-11-{day}.jsonl").read_text(encoding="utf-8"))


def series(pairs, zone=NY):
    labels, values = zip(*pairs)
    return pd.Series(values, index=pd.DatetimeIndex(labels, tz=zone), dtype=float)


def quote(at, price, *, end=None):
    return {"regularMarketTime": at, "regularMarketPrice": price,
            "currentTradingPeriod": {"regular": {"end": end}}}


def replay_feed(kst_day):
    """Dated daily closes cross-checked against Yahoo's public history, not guessed
    by the production reader. Same-feed quote metadata is controlled test input.
    Emit only observations available by this collection, including the live BTC bar.
    """
    original = raw(kst_day)["data"]
    cutoff_date = "2026-11-27" if kst_day == 28 else "2026-11-25"
    feed = {}
    for key in ("S&P500", "NASDAQ", "US10Y"):
        symbol, rule = INSTRUMENTS[key]
        rows = [("2026-11-24", raw(26)["data"][key]["prev_close"]),
                ("2026-11-25", (original[key]["prev_close"] if kst_day == 28 else original[key]["last"]))]
        if kst_day == 28:
            rows.append((cutoff_date, original[key]["last"]))
        end = close_at(rule, D(cutoff_date))
        # Friday quote-clock samples from Yahoo's public close display. Wednesday
        # close timestamps are simulated at the calendar cutoff for this replay.
        clock = end
        if kst_day == 28:
            clock = T({"S&P500":"2026-11-27T13:38:39-05:00",
                       "NASDAQ":"2026-11-27T14:15:59-05:00",
                       "US10Y":"2026-11-27T14:59:54-05:00"}[key])
            if key == "US10Y":
                end = T("2026-11-27T15:00:00-05:00")
        feed[symbol] = series(rows), quote(clock, rows[-1][1], end=end)
    utc_day = T(raw(kst_day)["ts_kst"]).astimezone(UTC).date()
    closes = [(D("2026-11-23"), 61210.98), (D("2026-11-24"), 59747.7656),
              (D("2026-11-25"), 60378.1992), (D("2026-11-26"), 60494.7109)]
    bars = [(str(d), v) for d, v in closes if d < utc_day]
    bars.append((str(utc_day), original["BTC"]["last"]))
    feed["BTC-USD"] = series(bars, UTC), {}
    return lambda sym: feed.get(sym, (None, {}))


def replay(directory):
    saved = []
    for day in (26, 27, 28):
        when = T(raw(day)["ts_kst"])
        with contextlib.redirect_stdout(io.StringIO()):
            rec = collect.main(read=replay_feed(day), clock=lambda: when, delays=(), directory=directory)
        saved.append(rec)
    return saved


def write(directory, stored, data, *, filename=None):
    record = {"ts_kst": stored.isoformat(), "schema_version": 2, "data": data}
    path = directory / (filename or f"{stored.astimezone(KST):%Y-%m-%d}.jsonl")
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


class Offline(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        for name in ("socket.socket.connect", "socket.socket.connect_ex"):
            blocked = patch(name, side_effect=NO_IO)
            blocked.start()
            self.addCleanup(blocked.stop)


class FrozenSnapshots(Offline):
    def test_git_blob_ids_and_three_recorded_timestamps(self):
        for day, digest in zip((26, 27, 28), HASHES):
            b = (RAW / f"2026-11-{day}.jsonl").read_bytes()
            self.assertEqual(hashlib.sha1(b"blob " + str(len(b)).encode() + b"\0" + b).hexdigest(), digest)
        self.assertEqual([raw(d)["ts_kst"] for d in (26,27,28)],
                         ["2026-11-26T08:23+09:00","2026-11-27T08:23+09:00","2026-11-28T08:03+09:00"])

    def test_legacy_duplicate_returns_never_enter_moves_or_history(self):
        for day in (26, 27, 28):
            v = build_view(T(raw(day)["ts_kst"]), RAW)
            self.assertFalse(can_review(v))
            self.assertEqual(verified_moves(v), {})
            self.assertEqual(v["history"], {})
            self.assertTrue(all(r["observation_date"] is None for r in v["rows"].values()))
        self.assertEqual(raw(26)["data"]["S&P500"], raw(27)["data"]["S&P500"])
        self.assertEqual(raw(27)["data"]["US10Y"]["chg_pct"], -1.142)
        self.assertIn("휴장 · 이전 수집값 · 관측일 미확인", fact_table(build_view(T(raw(27)["ts_kst"]), RAW)))

    def test_dated_collector_to_report_ordinary_holiday_and_early_close(self):
        rows = replay(self.dir)
        expected = [(25,7182.7798,-0.254,4.848,-5.6),(25,7182.7798,None,4.848,None),
                    (27,7297.4902,1.597,4.936,8.8)]
        for n, (day, sp, pct, rate, bp) in enumerate(expected):
            v = build_view(T(rows[n]["ts_kst"]), self.dir)
            e, y = (v["rows"][k] for k in ("S&P500","US10Y"))
            self.assertEqual((e["observation_date"],e["last"],e.get("chg_pct"),y["last"],y.get("chg_bp")),
                             (f"2026-11-{day}",sp,pct,rate,bp))
            self.assertNotIn("chg_pct", y)
            self.assertEqual(can_review(v), n != 1)
        self.assertEqual(rows[2]["data"]["US10Y"]["prev_observation_date"], "2026-11-25")
        self.assertNotIn("chg_bp", rows[1]["data"]["US10Y"])
        self.assertNotIn("chg_pct", rows[1]["data"]["S&P500"])

    def test_holiday_skipped_once_in_trend_but_btc_has_daily_observations(self):
        replay(self.dir)
        v = build_view(T(raw(28)["ts_kst"]), self.dir)
        for key in ("S&P500", "NASDAQ", "US10Y"):
            self.assertEqual([r["observation_date"] for r in v["history"][key]], ["2026-11-25", "2026-11-27"])
        self.assertEqual([r["observation_date"] for r in v["history"]["BTC"]],
                         ["2026-11-24", "2026-11-25", "2026-11-26"])
        h = build_view(T(raw(27)["ts_kst"]), self.dir)
        self.assertEqual(set(verified_moves(h)), {"BTC"})
        self.assertAlmostEqual(h["rows"]["BTC"]["chg_pct"], 1.055, places=3)
        self.assertEqual(h["rows"]["BTC"]["provisional"]["value"], 60392.4492)
        self.assertEqual(v["rows"]["BTC"]["provisional"]["value"], 59803.2695)

    def test_later_error_and_replayed_lines_do_not_erase_a_close_or_double_count(self):
        rec = replay(self.dir)[-1]
        t = T(rec["ts_kst"])
        write(self.dir, t, rec["data"])
        write(self.dir, t + timedelta(minutes=5), {"S&P500": {"error": "timed out"}})
        v = build_view(t + timedelta(minutes=6), self.dir)
        self.assertEqual(v["rows"]["S&P500"]["chg_pct"], 1.597)
        self.assertEqual(len(v["history"]["S&P500"]), 2)
        # A legitimate revision replaces the one observation for that day.
        corrected = dict(rec["data"]["S&P500"], last=7300.0, fetched_at=(t+timedelta(minutes=7)).isoformat())
        write(self.dir, t+timedelta(minutes=7), {"S&P500":corrected})
        v = build_view(t+timedelta(minutes=8), self.dir)
        self.assertEqual(v["history"]["S&P500"][-1]["last"], 7300.0)
        self.assertEqual(len(v["history"]["S&P500"]), 2)

    def test_missing_file_and_cutoff_inside_file_cannot_borrow_future_data(self):
        replay(self.dir)
        t = T("2026-11-28T07:10:00+09:00")  # the 08:03 snapshot is still in the future
        v = build_view(t, self.dir)
        self.assertFalse(can_review(v))
        self.assertEqual(v["rows"]["S&P500"]["status"], "pending")
        self.assertEqual(v["rows"]["S&P500"]["observation_date"], "2026-11-25")
        self.assertNotIn("chg_bp", v["rows"]["US10Y"])
        (self.dir / "2026-11-28.jsonl").unlink()
        self.assertEqual(build_view(T(raw(28)["ts_kst"]), self.dir)["rows"]["S&P500"]["status"], "pending")

    def test_normal_cli_preview_without_credentials(self):
        env = {k:v for k,v in os.environ.items() if not k.startswith(("TELEGRAM_", "GEMINI_", "BLOGGER_"))}
        args = [sys.executable, str(ROOT/"scripts/report.py"), "--preview", "--as-of", raw(27)["ts_kst"],
                "--snapshots", str(RAW)]
        result = subprocess.run(args, cwd=self.dir, env=env, text=True, capture_output=True, check=True)
        output = json.loads(result.stdout)
        self.assertFalse(output["review"])
        self.assertEqual(output["us_phase"], "holiday")
        self.assertIsNone(output["rows"]["US10Y"]["observation_date"])


class MarketClocks(Offline):
    def test_all_seventeen_symbols_have_rules(self):
        self.assertEqual(len(INSTRUMENTS), 17)
        t = T(raw(27)["ts_kst"])
        self.assertEqual({r for _,r in INSTRUMENTS.values()},
                         {"XNYS","CBOE_RTH","US_YIELD","ICE_DXY","YAHOO_FX","CME_ENERGY_METALS","UTC_24_7"})
        for _, rule in INSTRUMENTS.values():
            self.assertIsInstance(window(rule, t).expected, date)

    def test_equity_black_friday_boundary_and_post_midnight_report(self):
        self.assertEqual(window("XNYS", T("2026-11-27T17:59:59Z")).phase, "before_close")
        self.assertEqual(window("XNYS", T("2026-11-27T18:00:00Z")).phase, "due")
        self.assertEqual(window("XNYS", T("2026-11-28T05:30:00Z")).target, D("2026-11-27"))

    def test_bond_holiday_and_half_day_differ_from_equities(self):
        self.assertIsNone(close_at("US_YIELD", D("2026-11-11")))
        self.assertIsNotNone(close_at("XNYS", D("2026-11-11")))
        self.assertEqual(window("US_YIELD", T("2026-11-27T18:59:59Z")).phase, "before_close")
        self.assertEqual(close_at("US_YIELD", D("2026-11-27")), T("2026-11-27T19:00:00Z"))
        self.assertEqual(close_at("US_YIELD", D("2026-04-03")), T("2026-04-03T16:00:00Z"))

    def test_cme_holiday_trades_and_black_friday_close(self):
        self.assertIsNone(close_at("CME_ENERGY_METALS", D("2026-11-26")))
        self.assertEqual(close_at("CME_ENERGY_METALS", D("2026-11-27")), T("2026-11-27T19:45:00Z"))
        s = series([("2026-11-24",81),("2026-11-25",82),("2026-11-26",83),("2026-11-27",85)])
        t = T("2026-11-27T20:00:00Z")
        row = pack("CME_ENERGY_METALS",s,dict(quote(t,85),symbol="CLF27.NYM"),t)
        self.assertEqual((row["prev_observation_date"],row["prev_close"]),("2026-11-25",82))

    def test_vix_regular_close_excludes_holiday_global_hours(self):
        self.assertEqual(close_at("CBOE_RTH", D("2026-11-27")), T("2026-11-27T18:15:00Z"))
        t = T(raw(27)["ts_kst"])
        s = series([("2026-11-24",26.36),("2026-11-25",28.29),("2026-11-26",26.8)])
        row = pack("CBOE_RTH",s,{},t)
        self.assertEqual(row["provisional"], {"source_date":"2026-11-26","value":26.8})
        self.assertNotIn("chg_pct",row)

    def test_fx_dxy_and_london_bar_have_different_closes(self):
        day = D("2026-11-26")
        self.assertEqual(close_at("ICE_DXY", day), T("2026-11-27T00:15:00Z"))
        self.assertEqual(close_at("YAHOO_FX", day), T("2026-11-27T00:00:00Z"))
        self.assertEqual(close_at("YAHOO_FX", D("2026-11-27")), T("2026-11-27T22:00:00Z"))
        self.assertIsNone(close_at("ICE_DXY", D("2026-12-25")))
        self.assertIsNone(close_at("YAHOO_FX", D("2027-01-01")))
        t = T("2026-11-27T00:06:00Z")
        self.assertEqual(window("ICE_DXY",t).phase,"before_close")
        self.assertEqual(window("YAHOO_FX",t).phase,"due")
        s = series([("2026-11-25",1342),("2026-11-26",1340),("2026-11-27",1350)],"Europe/London")
        self.assertEqual(pack("YAHOO_FX",s,{},t)["observation_date"],"2026-11-26")

    def test_btc_utc_midnight_saturday_sunday_and_ongoing_bar(self):
        before = T("2026-11-28T23:59:59Z")
        after = before + timedelta(seconds=1)
        self.assertEqual(window("UTC_24_7",before).target,D("2026-11-27"))
        self.assertEqual(window("UTC_24_7",after).target,D("2026-11-28"))
        s = series([("2026-11-27",5),("2026-11-28",6),("2026-11-29",7)],UTC)
        row = pack("UTC_24_7",s,{},after)
        self.assertEqual((row["chg_pct"],row["provisional"]["value"]),(20.0,7.0))
        self.assertEqual(window("XNYS",after).phase,"holiday")

    def test_daily_0935_kst_collection_captures_both_weekend_btc_closes(self):
        prices = [("2026-11-27",100),("2026-11-28",105),("2026-11-29",106),("2026-11-30",107)]
        for kst_day in (29,30):
            t = T(f"2026-11-{kst_day}T09:35:00+09:00")
            visible = [(d,v) for d,v in prices if d <= str(t.astimezone(UTC).date())]
            def provider(sym):
                return (series(visible,UTC),{}) if sym == "BTC-USD" else (None,{})
            with contextlib.redirect_stdout(io.StringIO()):
                collect.main(read=provider, clock=lambda:t, delays=(), directory=self.dir)
            view = build_view(t,self.dir)
            self.assertEqual(view["us_phase"],"holiday")
            self.assertEqual(view["rows"]["BTC"]["observation_date"],f"2026-11-{kst_day-1}")
            self.assertEqual(set(verified_moves(view)),{"BTC"})

    def test_dst_applies_to_calendar_boundaries(self):
        self.assertEqual(close_at("XNYS",D("2026-03-06")),T("2026-03-06T21:00:00Z"))
        self.assertEqual(close_at("XNYS",D("2026-03-09")),T("2026-03-09T20:00:00Z"))
        self.assertEqual(close_at("UTC_24_7",D("2026-03-09")),T("2026-03-10T00:00:00Z"))


class DataQuality(Offline):
    def test_late_same_date_intraday_bar_is_not_promoted_by_wall_clock(self):
        t = T("2026-11-27T18:30:00Z")
        s = series([("2026-11-24",99),("2026-11-25",100),("2026-11-27",105)])
        row = pack("XNYS",s,quote(T("2026-11-27T17:00:00Z"),105),t)
        self.assertEqual((row["status"],row["observation_date"]),("pending","2026-11-25"))
        self.assertEqual(row["provisional"]["source_date"],"2026-11-27")
        self.assertNotIn("chg_pct",row)
        early = T("2026-11-27T17:30:00Z")
        write(self.dir,early,{"S&P500":pack("XNYS",s,quote(early,105),early)})
        self.assertEqual(build_view(t,self.dir)["rows"]["S&P500"]["status"],"pending")

    def test_later_trading_period_can_accompany_a_valid_prior_close(self):
        t = T(raw(27)["ts_kst"])
        q = T("2026-11-25T21:00:00Z")
        md = quote(q,100)
        md["currentTradingPeriod"]["regular"] = {"start":T("2026-11-27T14:30:00Z"),
                                                 "end":T("2026-11-27T18:00:00Z")}
        s = series([("2026-11-24",101),("2026-11-25",100)])
        row = pack("XNYS",s,md,t)
        self.assertEqual((row["status"],row["observation_date"]),("holiday","2026-11-25"))
        self.assertNotIn("chg_pct",row)

    def test_yield_feed_can_finish_later_than_sifma(self):
        s = series([("2026-11-25",4.848),("2026-11-27",4.936)])
        end = T("2026-11-27T20:00:00Z")
        meta = quote(T("2026-11-27T19:59:54Z"),4.936,end=end)
        self.assertEqual(pack("US_YIELD",s,meta,T("2026-11-27T19:30:00Z"))["status"],"pending")
        self.assertEqual(pack("US_YIELD",s,meta,T("2026-11-27T20:00:01Z"))["status"],"pending")
        self.assertEqual(pack("US_YIELD",s,meta,T("2026-11-27T20:16:00Z"))["chg_bp"],8.8)

    def test_missing_meta_and_mismatched_quote_do_not_confirm_latest(self):
        t = T("2026-11-27T21:00:00Z")
        s = series([("2026-11-25",100),("2026-11-27",107)])
        for meta in ({},quote(t,109),quote(t+timedelta(minutes=3),107)):
            with self.subTest(meta=meta):
                self.assertEqual(pack("XNYS",s,meta,t)["observation_date"],"2026-11-25")

    def test_future_rows_and_invalid_observations_are_never_used(self):
        t = T("2026-11-25T23:23:00Z")
        s = series([("2026-11-24",100),("2026-11-24",float("inf")),("2026-11-24",101),
                    ("2026-11-25",105),("2026-11-26",777),("2026-11-27",9000)])
        row = pack("XNYS",s,quote(t,105),t)
        self.assertEqual((row["last"],row["prev_close"],row["chg_pct"]),(105,101,3.96))
        self.assertNotIn("provisional",row)
        self.assertEqual(pack("XNYS",s,{},t)["observation_date"],"2026-11-24")
        with self.assertRaises(ValueError):
            pack("UTC_24_7",s,{},t)

    def test_true_zero_move_on_a_distinct_session_and_missing_previous(self):
        t = T("2026-11-27T21:00:00Z")
        eq = pack("XNYS",series([("2026-11-25",100),("2026-11-27",100)]),quote(t,100),t)
        self.assertEqual(eq["chg_pct"],0)
        for pairs in ([("2026-11-24",90),("2026-11-27",100)], [("2026-11-27",100)]):
            row = pack("XNYS",series(pairs),quote(t,100),t)
            self.assertEqual(row["status"],"confirmed")
            self.assertIsNone(row["prev_observation_date"])
            self.assertNotIn("chg_pct",row)
        fx = pack("CME_ENERGY_METALS",series([("2026-11-25",0),("2026-11-27",10)]),dict(quote(t,10),symbol="CLF27.NYM"),t)
        self.assertNotIn("chg_pct",fx)

    def test_selective_retry_preserves_good_symbol_and_prior_value(self):
        t = T(raw(28)["ts_kst"])
        good = replay_feed(28)
        late = series([("2026-11-24",4.904),("2026-11-25",4.848)])
        responses = iter([(late,quote(T("2026-11-25T20:00:00Z"),4.848)), (None,{}),good("^TNX")])
        def fetch(sym):
            return next(responses) if sym == "^TNX" else good(sym)
        read, wait = Mock(side_effect=fetch), Mock()
        rows = collect.fetch_all(read,lambda:t,(45,90),wait,
                                 {k:INSTRUMENTS[k] for k in ("S&P500","US10Y")})
        self.assertEqual([c.args[0] for c in read.call_args_list],["^GSPC","^TNX","^TNX","^TNX"])
        self.assertEqual([c.args[0] for c in wait.call_args_list],[45,90])
        self.assertEqual(rows["US10Y"]["chg_bp"],8.8)
        self.assertEqual(rows["S&P500"]["observation_date"],"2026-11-27")

    def test_retry_exhaustion_and_partial_failure_preserve_dated_reference(self):
        t = T(raw(28)["ts_kst"])
        wednesday = replay_feed(26)("^TNX")
        read = Mock(side_effect=[wednesday, TimeoutError(), (None,{})])
        rows = collect.fetch_all(read,lambda:t,(0,0),lambda _:None,{"US10Y":INSTRUMENTS["US10Y"]})
        y = rows["US10Y"]
        self.assertEqual((y["status"],y["last"],y["observation_date"]),("pending",4.848,"2026-11-25"))
        self.assertNotIn("chg_bp",y)

    def test_raw_adapter_uses_unadjusted_tz_aware_daily_frame_and_metadata(self):
        t = T(raw(28)["ts_kst"])
        s, meta = replay_feed(28)("^GSPC")
        ticker = Mock()
        ticker.history.return_value = pd.DataFrame({"Close":s})
        ticker.get_history_metadata.return_value = meta
        yf = SimpleNamespace(Ticker=Mock(return_value=ticker))
        with patch.dict(sys.modules, {"yfinance":yf}):
            actual, md = collect.read_yahoo("^GSPC")
            self.assertEqual(pack("XNYS",actual,md,t)["observation_date"],"2026-11-27")
            ticker.history.assert_called_once_with(period="1mo",interval="1d",auto_adjust=False,actions=False)
            ticker.get_history_metadata.side_effect = ValueError()
            self.assertEqual(collect.read_yahoo("^GSPC")[1],{})

    def test_skip_corrupt_jsonl_and_future_nested_fetch(self):
        rec = replay(self.dir)[-1]
        t = T(rec["ts_kst"])
        row = dict(rec["data"]["S&P500"],last=999,fetched_at=(t+timedelta(hours=1)).isoformat())
        write(self.dir,t,{"S&P500":row})
        with (self.dir/"2026-11-28.jsonl").open("a") as stream:
            stream.write('{"partial":')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(build_view(t,self.dir)["rows"]["S&P500"]["last"],7297.4902)


class FuturesAndFx(Offline):
    def test_actual_gold_roll_does_not_pair_february_with_december(self):
        t = T(raw(28)["ts_kst"])
        g = raw(28)["data"]["GOLD"]
        self.assertEqual((g["last"],g["prev_close"],g["chg_pct"]),(3668.5,3535.8,3.753))
        mixed = series([("2026-11-25",g["prev_close"]),("2026-11-27",g["last"])])
        base_meta = dict(quote(t,3668.5),symbol="GC=F")
        ref = pack("CME_ENERGY_METALS",mixed,base_meta,t)
        self.assertIsNone(ref["last"])
        self.assertNotIn("chg_pct",ref)
        self.assertEqual(ref["provisional"]["value"],3668.5)
        for month, contract, prior, last in (
                ("Dec 26","GCZ26.CMX",3535.8,3639.6), ("Feb 27","GCG27.CMX",3564.6,3668.5)):
            underlying = series([("2026-11-25",prior),("2026-11-27",last)])
            end = T("2026-11-27T19:45:00Z")
            tick = end - timedelta(seconds=53 if contract == "GCZ26.CMX" else 2)
            md = dict(quote(tick,last,end=end),symbol=contract)
            with patch.object(collect,"daily_history",side_effect=[
                    (mixed,dict(base_meta,shortName="Gold "+month)),(underlying,md)]) as fetch:
                bars, meta = collect.read_yahoo("GC=F")
            self.assertEqual([c.args[0] for c in fetch.call_args_list],["GC=F",contract])
            row = pack("CME_ENERGY_METALS",bars,meta,t)
            self.assertEqual((row["contract"],row["prev_close"],row["last"]),(contract,prior,last))
            self.assertEqual(row["chg_pct"],round(100*(last/prior-1),3))
            self.assertNotEqual(row["chg_pct"],g["chg_pct"])

    def test_unresolvable_contract_falls_back_to_reference_price_only(self):
        t = T(raw(28)["ts_kst"])
        s = series([("2026-11-25",3535.8),("2026-11-27",3668.50)])
        base = dict(quote(t,3668.5),symbol="GC=F")
        yf = SimpleNamespace(Ticker=Mock(return_value=SimpleNamespace(get_info=lambda:{})))
        with patch.dict(sys.modules,{"yfinance":yf}), patch.object(collect,"daily_history",return_value=(s,base)):
            bars,meta=collect.read_yahoo("GC=F")
        r=pack("CME_ENERGY_METALS",bars,meta,t)
        self.assertEqual((r["status"],r["last"]),("pending",None))
        self.assertNotIn("chg_pct",r)

    def test_actual_wti_black_friday_uses_one_contract_with_holiday_skipped(self):
        t = T(raw(28)["ts_kst"])
        wti = raw(28)["data"]["WTI"]
        s = series([("2026-11-24",82.05),("2026-11-25",wti["prev_close"]),
                    ("2026-11-26",raw(27)["data"]["WTI"]["last"]),("2026-11-27",wti["last"])])
        end = T("2026-11-27T19:45:00Z")
        meta = dict(quote(end-timedelta(seconds=1),83.08,end=end),symbol="CLF27.NYM")
        row = pack("CME_ENERGY_METALS",s,meta,t)
        self.assertEqual((row["prev_observation_date"],row["chg_pct"]),("2026-11-25",-0.717))

    def test_holiday_evening_cme_trade_date_can_be_two_labels_ahead(self):
        # Wed 17:10 Chicago: actual trades already belong to Friday's trade date.
        t = T("2026-11-25T23:10:00Z")
        s = series([("2026-11-24",82.05),("2026-11-25",83.68),("2026-11-27",84.50)])
        md = dict(quote(t,84.50),symbol="CLF27.NYM")
        row = pack("CME_ENERGY_METALS",s,md,t)
        self.assertEqual(row["provisional"],{"source_date":"2026-11-27","trade_date":"2026-11-27","value":84.5})
        self.assertEqual(row["observation_date"],"2026-11-25")
        early = T("2026-11-25T22:10:00Z")
        other = pack("CME_ENERGY_METALS",s,dict(quote(early,84.5),symbol="CLF27.NYM"),early)
        self.assertNotEqual(other.get("provisional",{}).get("source_date"),"2026-11-27")

    def test_krw_thanksgiving_snapshot_is_provisional_until_london_day_rolls(self):
        t = T(raw(27)["ts_kst"])
        fx = raw(27)["data"]["USDKRW"]
        # Controlled London daily labels and the original captured levels.
        bars = series([("2026-11-24",raw(26)["data"]["USDKRW"]["prev_close"]),
                       ("2026-11-25",fx["prev_close"]),("2026-11-26",fx["last"])],"Europe/London")
        row = pack("YAHOO_FX",bars,{},t)
        self.assertEqual((row["status"],row["observation_date"],row["last"]),
                         ("before_close","2026-11-25",1342.65))
        self.assertEqual(row["provisional"]["value"],1343.13)
        self.assertNotIn("chg_pct",row)
        self.assertEqual(fx["chg_pct"],0.036)

    def test_missing_dxy_thanksgiving_bar_is_a_gap_even_with_a_friday_close(self):
        # ICE publishes on Thanksgiving; Yahoo history jumps from Wed to Fri.
        # The source snapshot's +0.332% is not a verified one-session return.
        t = T(raw(28)["ts_kst"])
        src = raw(28)["data"]["DXY"]
        end = T("2026-11-27T22:00:00Z")
        s = series([("2026-11-24",103.81),("2026-11-25",src["prev_close"]),("2026-11-27",src["last"])])
        r = pack("ICE_DXY",s,quote(end-timedelta(seconds=1),src["last"],end=end),t)
        self.assertEqual((r["status"],r["observation_date"]),("confirmed","2026-11-27"))
        self.assertNotIn("chg_pct",r)
        self.assertEqual(src["chg_pct"],0.332)

    def test_switch_in_contract_breaks_multi_day_comparison(self):
        t1,t2=T(raw(26)["ts_kst"]),T(raw(28)["ts_kst"])
        for t,day,previous,contract,price,base in (
                (t1,"2026-11-25","2026-11-24","GCZ26.CMX",3535.80,3561.90),
                (t2,"2026-11-27","2026-11-25","GCG27.CMX",3668.50,3564.60)):
            s = series([(previous,base),(day,price)])
            md = dict(quote(close_at("CME_ENERGY_METALS",D(day)),price),symbol=contract)
            write(self.dir,t,{"GOLD":pack("CME_ENERGY_METALS",s,md,t)})
        v=build_view(t2,self.dir)
        self.assertEqual(v["rows"]["GOLD"]["contract"],"GCG27.CMX")
        self.assertEqual(model_data(v)["과거_관측일별_추이"]["GOLD"],[])
        self.assertIn("GCG27.CMX",fact_table(v))


class ReportPaths(Offline):
    def test_both_entrypoints_block_holiday_market_commentary(self):
        replay(self.dir)
        v = build_view(T(raw(27)["ts_kst"]),self.dir)
        stories = {"items":[{"title":"어제 보도", "when":T("2026-11-25T23:30:00Z"),"source":"예시"},
                            {"title":"future", "when":T("2026-12-01T10:00:00Z")}]}
        with patch.object(report,"generate",side_effect=NO_IO), patch.object(publish,"try_generate",side_effect=NO_IO), \
             patch.object(publish.news_mod,"collect",return_value=stories) as collected:
            a = report.compose(v,"unused")
            b,market = publish.compose(v,"unused")
        self.assertFalse(market)
        self.assertEqual(set(collected.call_args.args[0][0]["data"]),{"BTC"})
        for item in (a,b):
            self.assertIn("휴장",item["title"])
            self.assertNotIn("-0.254%",item["html"])
            self.assertNotIn("-5.6bp",item["html"])
            self.assertIn("2026-11-25",item["html"])
            self.assertIn("UTC 일봉",item["html"])
        self.assertIn("어제 보도",b["html"])
        self.assertNotIn("future",b["html"])

    def test_incomplete_trading_day_has_no_market_narrative_and_no_false_holiday(self):
        v = build_view(T(raw(28)["ts_kst"]),RAW)
        with patch.object(publish.news_mod,"collect",side_effect=NO_IO):
            for result in (report.compose(v,None),publish.compose(v,None)[0]):
                self.assertIn("확인 대기",result["title"])
                self.assertNotIn("휴장",result["title"])
                self.assertNotIn("+1.597%",result["html"])
                self.assertIn("관측일 미확인",result["html"])

    def test_complete_core_works_with_single_snapshot_filters_unverified_and_cuts_news_at_close(self):
        replay(self.dir)
        v = build_view(T(raw(28)["ts_kst"]),self.dir)
        allowed = {"S&P500","NASDAQ","US10Y","BTC"}
        self.assertEqual(set(model_data(v)["확인된_일별_등락"]),allowed)
        answer={"html":"<p>확인된 시장 내용</p>","summary3":["검증"],"title":"마감"}
        with patch.object(report,"list_models",return_value=("v",["m"])), \
             patch.object(report,"generate",return_value=dict(answer)) as gen, \
             patch.object(publish,"list_models",return_value=("v",["m"])), \
             patch.object(publish,"try_generate",return_value=(dict(answer),"m")) as pgen, \
             patch.object(publish,"previous_post_text",side_effect=NO_IO), \
             patch.object(news,"collect",return_value={"items":[]}), \
             patch.object(news,"as_prompt",return_value="") as headlines:
            a=report.compose(v,"x")
            b,market=publish.compose(v,"x")
        self.assertTrue(market)
        for body in (a["html"],b["html"]):
            self.assertIn("+1.597%",body)
            self.assertIn("+8.8bp",body)
        for prompt in (gen.call_args.args[-1],pgen.call_args.args[-1]):
            self.assertNotIn("WTI",prompt)
            self.assertNotIn("59803.2695",prompt)
            self.assertIn("2026-11-27",prompt)
        self.assertEqual(headlines.call_args.kwargs["cutoff"],T("2026-11-27T18:00:00Z"))
        self.assertEqual(news.session_tag(T("2026-11-27T18:01:00Z"),v["us_close"]),"마감후")
        self.assertEqual(news.session_tag(T("2026-11-26T20:00:00Z"),v["us_close"],
                                          headlines.call_args.kwargs["opened"]),"개장전")

    def test_chart_is_pinned_to_validated_endpoints(self):
        replay(self.dir)
        friday=build_view(T(raw(28)["ts_kst"]),self.dir)
        holiday=build_view(T(raw(27)["ts_kst"]),self.dir)
        self.assertIsNone(chart_path("equity",holiday))
        path=chart_path("equity",friday)
        self.assertIn("2026-11-27",path.name)
        with patch.dict(sys.modules,{"yfinance":SimpleNamespace()}):
            import charts
            idx=pd.date_range("2026-09-01","2026-11-30",freq="B")
            frame=pd.DataFrame({"^GSPC":range(len(idx))},index=idx,dtype=float)
            self.assertIsNone(charts.series(frame,"S&P500",friday))
            frame.loc["2026-11-27","^GSPC"]=friday["rows"]["S&P500"]["last"]
            s=charts.series(frame,"S&P500",friday)
            self.assertEqual(s.index[-1].date(),D("2026-11-27"))
            self.assertNotIn(pd.Timestamp("2026-11-26"),s.index)
        friday["rows"]["NASDAQ"]["last"]+=1
        self.assertNotEqual(path,chart_path("equity",friday))


if __name__ == "__main__":
    unittest.main()
