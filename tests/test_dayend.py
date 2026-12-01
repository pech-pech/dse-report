"""DSE's day-end archive as the fallback for sessions the AmarStock refresh left missing (dsereport/dayend.py, and
its call in refresh.refresh). Copied from pnf-desktop tests/test_dayend.py (2026-12-01) without its Desk-specific
tests. Never the network: every reply comes from a fake reader."""
import os
import sqlite3
import tempfile
import unittest
import urllib.parse
from datetime import date

from dse_pnf import amarstock
from pnf_app import demo
from pnf_app.store import Store

from dsereport import dayend

LAST = "2026-09-24"                 # the demo's last session (a Thursday)
DAYS = ["2026-09-27", "2026-09-28"]  # the next two sessions (Friday and Saturday are the weekend)


def row(day, code, close, vol=1000, trade=10, **kw):
    r = {"serial": 1, "date": day, "tradingCode": code, "ltp": close, "high": close + 1, "low": close - 1,
         "openp": close, "closep": close, "ycp": close, "trade": trade, "value": 0.5, "volume": vol}
    r.update(kw)
    return r


def reader(rows, page_size=2, summary=None, fail_page=None, total=None):
    """A fake reader for ``rows``: pages of ``page_size``, the market summary, a failing page on request."""
    calls = []

    def get(url):
        calls.append(url)
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        inside = [r for r in rows if q["from"] <= r["date"] <= q["to"]]
        if u.path.endswith("market-summary"):
            if summary is None:
                raise dayend.DayEndError("no summary")
            return {"rows": [s for s in summary if q["from"] <= s["date"] <= q["to"]]}
        page = int(q["page"])
        if page == fail_page:
            raise dayend.DayEndError("DSE's day-end archive answered HTTP 403")
        part = inside[(page - 1) * page_size: page * page_size]
        return {"rows": part, "total": len(inside) if total is None else total, "page": page, "pageSize": page_size}
    get.calls = calls
    return get


class DayEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = demo.build(os.path.join(self.tmp, "demo.sqlite3"), sessions=60, end=date(2026, 9, 24))
        self.store = Store(self.db)
        self.rows = [row(DAYS[1], "BNK1", 22.0), row(DAYS[0], "BNK1", 21.0), row(DAYS[0], "TEX3", 10.0),
                     row(DAYS[1], "TEX3", 10.5), row(DAYS[0], "IDLE", 5.0, vol=0, trade=0)]
        self.summary = [{"date": d, "dsex": 5560.37722 + i, "ds30": 2099.48839 + i} for i, d in enumerate(DAYS)]

    def q(self, sql, *args):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def test_the_span_starts_the_day_after_the_newest_stored_session(self):
        self.assertEqual(dayend.span(LAST, DAYS[1]), ("2026-09-25", DAYS[1]))
        self.assertIsNone(dayend.span(DAYS[1], DAYS[1]))
        self.assertIsNone(dayend.span(None, DAYS[1]))
        self.assertIsNone(dayend.span("2026-09-24", "2026-09-26"))     # only the weekend is missing
        start, _ = dayend.span("2020-01-01", DAYS[1])
        self.assertEqual(start, "2026-07-30")                          # at most MAX_GAP_DAYS, as a refresh

    def test_fill_stores_every_traded_row_of_every_page_and_the_indices(self):
        msg = dayend.fill(self.store, latest=DAYS[1], get=reader(self.rows, summary=self.summary))
        self.assertIn("2 sessions", msg)
        got = self.q("SELECT ticker, date, open, high, low, close, volume, trades, source FROM prices WHERE date > ?"
                     " AND ticker NOT LIKE '00%' ORDER BY date, ticker", LAST)
        self.assertEqual(got, [("BNK1", DAYS[0], 21.0, 22.0, 20.0, 21.0, 1000, 10, dayend.SOURCE),
                               ("TEX3", DAYS[0], 10.0, 11.0, 9.0, 10.0, 1000, 10, dayend.SOURCE),
                               ("BNK1", DAYS[1], 22.0, 23.0, 21.0, 22.0, 1000, 10, dayend.SOURCE),
                               ("TEX3", DAYS[1], 10.5, 11.5, 9.5, 10.5, 1000, 10, dayend.SOURCE)])
        idx = self.q("SELECT ticker, date, close FROM prices WHERE date > ? AND ticker LIKE '00%' ORDER BY date, ticker", LAST)
        self.assertEqual(idx, [("00DS30", DAYS[0], 2099.48839), ("00DSEX", DAYS[0], 5560.37722),
                               ("00DS30", DAYS[1], 2100.48839), ("00DSEX", DAYS[1], 5561.37722)])
        self.assertEqual(self.store.data_version()[1], DAYS[1])

    def test_a_failed_page_stores_nothing_so_no_later_day_is_stored_ahead_of_a_missing_one(self):
        with self.assertRaises(dayend.DayEndError):
            dayend.fill(self.store, latest=DAYS[1], get=reader(self.rows, fail_page=2))
        self.assertEqual(self.q("SELECT COUNT(*) FROM prices WHERE date > ?", LAST), [(0,)])

    def test_pages_that_do_not_add_up_store_nothing(self):
        with self.assertRaises(dayend.DayEndError):
            dayend.fill(self.store, latest=DAYS[1], get=reader(self.rows, total=9))
        self.assertEqual(self.q("SELECT COUNT(*) FROM prices WHERE date > ?", LAST), [(0,)])

    def test_a_row_with_a_bad_number_is_left_out_and_named(self):
        for bad in ({"closep": "21"}, {"volume": -1}, {"openp": None}, {"value": None}):
            with self.subTest(bad=bad):
                rows = self.rows[:-1] + [row(DAYS[0], "ODD", 5.0, **bad)]
                msg = dayend.fill(self.store, latest=DAYS[1], get=reader(rows))
                self.assertIn("left out 1 row with a bad number (ODD)", msg)
                self.assertEqual(self.q("SELECT COUNT(*) FROM prices WHERE ticker = 'ODD'"), [(0,)])
                self.assertEqual(self.q("SELECT COUNT(*) FROM prices WHERE ticker = 'BNK1' AND date > ?", LAST), [(2,)])
                con = sqlite3.connect(self.db)
                con.execute("DELETE FROM prices WHERE date > ?", (LAST,))
                con.commit()
                con.close()

    def test_whole_number_counts_sent_as_decimals_are_read(self):
        rows = self.rows[:-1] + [row(DAYS[0], "DEC", 5.0, vol=1000.0, trade=3.0)]
        dayend.fill(self.store, latest=DAYS[1], get=reader(rows))
        self.assertEqual(self.q("SELECT volume FROM prices WHERE ticker = 'DEC'"), [(1000,)])

    def test_many_bad_rows_store_nothing(self):
        rows = self.rows[:-1] + [row(DAYS[0], f"ODD{i}", 5.0, closep=None) for i in range(dayend.MAX_SKIPPED + 1)]
        with self.assertRaises(dayend.DayEndError):
            dayend.fill(self.store, latest=DAYS[1], get=reader(rows, page_size=50))
        self.assertEqual(self.q("SELECT COUNT(*) FROM prices WHERE date > ?", LAST), [(0,)])

    def test_a_malformed_row_stores_nothing(self):
        for bad in ({"date": "2026-09-27x"}, {"high": 1.0, "low": 2.0}, {"tradingCode": ""}):
            with self.subTest(bad=bad):
                rows = self.rows[:-1] + [row(DAYS[0], "ODD", 5.0, **bad)]
                with self.assertRaises(dayend.DayEndError):
                    dayend.fill(self.store, latest=DAYS[1], get=reader(rows))
                self.assertEqual(self.q("SELECT COUNT(*) FROM prices WHERE date > ?", LAST), [(0,)])

    def test_without_the_summary_the_stocks_are_still_stored(self):
        dayend.fill(self.store, latest=DAYS[1], get=reader(self.rows))
        self.assertEqual(self.q("SELECT COUNT(*) FROM prices WHERE date > ? AND ticker LIKE '00%'", LAST), [(0,)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM prices WHERE date > ?", LAST), [(4,)])

    def test_nothing_missing_reads_nothing(self):
        get = reader(self.rows)
        self.assertIsNone(dayend.fill(self.store, latest=LAST, get=get))
        self.assertEqual(get.calls, [])

    def test_a_span_of_holidays_stores_nothing_and_says_so(self):
        msg = dayend.fill(self.store, latest=DAYS[1], get=reader([]))
        self.assertIn("no sessions", msg)

    def test_rows_already_stored_are_kept(self):
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO prices (ticker, date, close, source) VALUES ('BNK1', ?, 99.0, 'amarstock:adj')", (DAYS[0],))
        con.commit()
        con.close()
        dayend.fill(self.store, latest=DAYS[1], get=reader(self.rows))
        self.assertEqual(self.q("SELECT close, source FROM prices WHERE ticker = 'BNK1' AND date = ?", DAYS[0]),
                         [(99.0, "amarstock:adj")])


class RefreshFallbackTest(unittest.TestCase):
    """refresh.refresh: AmarStock first; the archive fills what it left, and the run counts as done."""

    def setUp(self):
        from pnf_app import server
        from dsereport import refresh
        self.tmp = tempfile.mkdtemp()
        self.db = demo.build(os.path.join(self.tmp, "demo.sqlite3"), sessions=60, end=date(2026, 9, 24))
        self.rows = [row(d, c, 10.0 + i) for i, d in enumerate(DAYS) for c in ("BNK1", "TEX3")]
        summary = [{"date": d, "dsex": 5560.0 + i, "ds30": 2099.0} for i, d in enumerate(DAYS)]
        real_fill = dayend.fill
        self.get = reader(self.rows, summary=summary)
        fakes = {"fill": lambda store, latest=None, get=None: real_fill(store, latest=DAYS[1], get=self.get),
                 "_run": lambda app, kind, **kw: {"ok": False, "detail": "AmarStock: HTTP Error 400"},
                 "App": lambda path, scheduler=False: type("A", (), {"store": Store(path)})()}
        self.saved = (dayend.fill, refresh._run, server.App)
        dayend.fill, refresh._run, server.App = fakes["fill"], fakes["_run"], fakes["App"]
        self.addCleanup(self._restore, server, refresh)
        self.refresh = refresh

    def _restore(self, server, refresh):
        dayend.fill, refresh._run, server.App = self.saved

    def test_when_amarstock_fails_the_archive_fills_the_gap_and_the_refresh_counts_as_done(self):
        r = self.refresh.refresh(self.db, today=date(2026, 9, 29))
        self.assertTrue(r["ok"])
        self.assertEqual((r["before"], r["after"]), (LAST, DAYS[1]))
        self.assertIn("AmarStock: HTTP Error 400", r["detail"])
        self.assertIn("DSE day-end: 2 sessions", r["detail"])

    def test_when_both_fail_the_refresh_fails_with_both_reasons_and_stores_nothing(self):
        self.get = reader(self.rows, fail_page=1)
        r = self.refresh.refresh(self.db, today=date(2026, 9, 29))
        self.assertFalse(r["ok"])
        self.assertEqual(r["after"], LAST)
        self.assertIn("AmarStock: HTTP Error 400", r["detail"])
        self.assertIn("DSE day-end fallback failed: DSE's day-end archive answered HTTP 403", r["detail"])
