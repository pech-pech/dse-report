"""Shared with pnf-desktop (pnfdesk/dayend.py, 2026-12-01): keep the two copies in step.

DSE's own day-end prices, for the days the engine's AmarStock refresh could not fetch.

The engine's refresh (pnf_app.jobs) reads AmarStock's daily CSV. When that fails, or leaves sessions
missing, ``refresh.refresh`` calls ``fill`` after it: the missing sessions are read from DSE's day-end
archive (the JSON behind the "Day End Archive" tab of dse.com.bd/data-archives) and its market summary
(DSEX and DS30), and stored with the source ``dse:dayend``.

Order matters: the engine's refresh only fetches days after the newest stored one, so a day stored ahead
of an earlier missing one would leave that earlier day missing for good. ``fill`` therefore reads the
whole span (every page) before it stores anything, stores nothing if any page fails or the pages do not
add up, and the span always starts the day after the newest stored session. A weekday with no rows in a
complete reply is a holiday: DSE's archive has a row for every listed instrument on each trading day.

Only traded rows are stored (as AmarStock's file has them). Prices are as traded, not adjusted for
later corporate actions, like AmarStock's for the same recent days.
"""
from __future__ import annotations

import json
import math
import urllib.error
import urllib.parse
import urllib.request
from datetime import date as Date, timedelta

from dse_pnf import amarstock, db
from pnf_app.jobs import MAX_GAP_DAYS

from .dse_feed import FEED_HOST, USER_AGENT, safe_opener

BASE = "https://www.dse.com.bd/api/live/data-archive/"
DAY_END = BASE + "day-end"
SUMMARY = BASE + "market-summary"
SOURCE = "dse:dayend"
TIMEOUT = 30
MAX_BYTES = 4 * 1024 * 1024       # one page of 500 rows is about 45 KB
MAX_PAGES = 200                   # 60 days x ~630 instruments / 500 a page is about 76
MAX_PRICE = 1_000_000
MAX_SKIPPED = 10            # malformed rows left out before the whole read counts as failed
INDICES = {"dsex": "00DSEX", "ds30": "00DS30"}


class DayEndError(Exception):
    """DSE's day-end archive could not be read; nothing was stored."""


def http_get(url, opener=None):
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with (opener or safe_opener().open)(req, timeout=TIMEOUT) as resp:
            final = getattr(resp, "geturl", lambda: url)()
            if urllib.parse.urlsplit(final).hostname != FEED_HOST:
                raise DayEndError("DSE's day-end reply came from somewhere else (a redirect)")
            body = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise DayEndError(f"DSE's day-end archive answered HTTP {e.code}") from e
    except (urllib.error.URLError, OSError) as e:
        raise DayEndError(f"could not reach DSE's day-end archive ({e})") from e
    if len(body) > MAX_BYTES:
        raise DayEndError("DSE's day-end reply is too large")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise DayEndError("DSE's day-end reply is not JSON") from e


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and 0 <= x <= MAX_PRICE


def _count(x):
    if isinstance(x, float) and math.isfinite(x) and x.is_integer():
        x = int(x)
    return isinstance(x, int) and not isinstance(x, bool) and x >= 0


class BadRow(DayEndError):
    """One malformed instrument row: skipped and named in the message, unless there are many."""


def _iso(x):
    try:
        return Date.fromisoformat(x).isoformat() if isinstance(x, str) else None
    except ValueError:
        return None


def _bar(r, start, end):
    """One archive row as a db.Bar, or None when it did not trade; DayEndError when it is malformed."""
    if not isinstance(r, dict):
        raise DayEndError("a day-end row is not an object")
    day, code = _iso(r.get("date")), r.get("tradingCode")
    if day is None or not start <= day <= end or not isinstance(code, str) or not code.strip():
        raise DayEndError("a day-end row has no valid date or trading code")
    if not all(_num(r.get(f)) for f in ("high", "low", "openp", "closep", "ycp")) \
            or not isinstance(r.get("value"), (int, float)) or not _count(r.get("volume")) or not _count(r.get("trade")):
        raise BadRow(code.strip().upper())
    if not int(r["volume"]) or not int(r["trade"]) or r["closep"] <= 0:
        return None
    if r["high"] < r["low"]:
        raise DayEndError(f"a day-end row for {code} has its high under its low")
    return db.Bar(code.strip().upper(), day, close=r["closep"], open=r["openp"] or None, high=r["high"] or None,
                  low=r["low"] or None, ycp=r["ycp"] or None, volume=int(r["volume"]), value=r["value"],
                  trades=int(r["trade"]))


def _bars(rows, start, end, skipped):
    out = []
    for r in rows:
        try:
            b = _bar(r, start, end)
        except BadRow as e:
            skipped.append(str(e))
            continue
        if b:
            out.append(b)
    return out


def read_span(start, end, get=http_get, skipped=None):
    """Every traded bar from ``start`` to ``end`` (ISO dates), all pages read; DayEndError on any problem.
    A few rows with a bad number are left out and their codes added to ``skipped``; more than MAX_SKIPPED fail."""
    skipped = [] if skipped is None else skipped
    q = lambda page: f"{DAY_END}?{urllib.parse.urlencode({'from': start, 'to': end, 'page': page})}"
    bars, page, total, seen = [], 1, None, 0
    while True:
        d = get(q(page))
        if not isinstance(d, dict) or not isinstance(d.get("rows"), list) or not _count(d.get("total")):
            raise DayEndError("DSE's day-end reply is not in the expected shape")
        total = d["total"] if total is None else total
        if d["total"] != total:
            raise DayEndError("DSE's day-end archive changed while it was read")
        seen += len(d["rows"])
        bars += _bars(d["rows"], start, end, skipped)
        if seen >= total or not d["rows"]:
            break
        page += 1
        if page > MAX_PAGES:
            raise DayEndError("DSE's day-end archive has more pages than expected")
    if seen != total:
        raise DayEndError(f"DSE's day-end archive gave {seen} rows of {total}")
    if len(skipped) > max(MAX_SKIPPED, seen // 50):
        raise DayEndError(f"{len(skipped)} day-end rows have a bad number (first: {skipped[0]})")
    return bars + _indices(start, end, {b.date for b in bars}, get)


def _indices(start, end, days, get):
    """DSEX and DS30 closes for the trading ``days``, from the market summary (indices are not in the day-end
    rows). A missing or odd summary leaves the indices out: the stocks are still stored."""
    try:
        d = get(f"{SUMMARY}?{urllib.parse.urlencode({'from': start, 'to': end})}")
    except DayEndError:
        return []
    out = []
    for r in d.get("rows", []) if isinstance(d, dict) and isinstance(d.get("rows"), list) else []:
        day = _iso(r.get("date")) if isinstance(r, dict) else None
        if day not in days:
            continue
        for key, code in INDICES.items():
            v = r.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
                out.append(db.Bar(code, day, close=round(v, 5)))
    return out


def span(last, latest):
    """(start, end) of the sessions after ``last`` up to ``latest`` that a refresh would fetch, or None."""
    if not last or last >= latest:
        return None
    start = max(Date.fromisoformat(last) + timedelta(days=1), Date.fromisoformat(latest) - timedelta(days=MAX_GAP_DAYS))
    if not amarstock.weekdays(start.isoformat(), latest):
        return None
    return start.isoformat(), latest


def fill(store, latest=None, get=http_get):
    """Store DSE's day-end bars for the sessions after the newest stored one. Returns a short message, or
    None when nothing was missing. DayEndError when DSE could not be read (nothing is stored then)."""
    latest = latest or amarstock.latest_session()
    s = span(store.data_version()[1], latest)
    if s is None:
        return None
    skipped = []
    bars = read_span(*s, get=get, skipped=skipped)
    days = sorted({b.date for b in bars})
    if not days:
        return f"DSE day-end: no sessions from {s[0]} to {s[1]}"
    bars.sort(key=lambda b: (b.date, b.ticker))     # oldest day first
    with store.connect() as con:
        saved = db.upsert_bars(con, bars, SOURCE, overwrite=False)
    left = f"; left out {len(skipped)} row{'s' if len(skipped) > 1 else ''} with a bad number ({', '.join(sorted(set(skipped)))})" \
        if skipped else ""
    return f"DSE day-end: {len(days)} session{'s' if len(days) > 1 else ''} ({', '.join(days)}), {saved} rows{left}"
