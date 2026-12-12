"""Event study on official free data: J-Quants Free plan (JPX), no scraping.

Question: when a company revises its full-year operating-profit forecast, does buying (or
avoiding) the stock at the next open earn an abnormal return over the following days?

Data, all from https://api.jquants.com/v2 (Free plan: 12-week delay, 2-year window):
  /markets/calendar        trading days                          (1 request)
  /fins/summary?date=      all earnings summaries / forecast revisions disclosed that day,
                           with DiscDate, DiscTime, DocType and forecast fields (FOP etc.)
  /equities/bars/daily?date=  all stocks' OHLC for one day (also the market benchmark)

Politeness / terms: the Free plan allows 5 requests per minute. Every response is cached under
research/cache/ and never fetched twice, and live requests are spaced by --sleep (default 13 s,
about 4.6 per minute). A 429 waits 2 minutes, as the J-Quants rate-limit page recommends.

Auth: the `x-api-key` header, from the JQUANTS_API_KEY environment variable. If the key is
stored as a network secret for api.jquants.com instead, leave the variable unset.

Usage:
  python research/jq_event_study.py                       # defaults: Q1 2026 season
  python research/jq_event_study.py --from 2026-07-21 --to 2026-08-14 --history-from 2026-04-24
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = "https://api.jquants.com/v2"


# ---------------------------------------------------------------- HTTP (cached, rate-limited)

class Client:
    def __init__(self, sleep: float, cache: Path, api_key: str | None):
        self.sleep, self.cache, self.api_key = sleep, cache, api_key
        self.last = 0.0
        self.live_requests = 0

    def _get(self, path: str, params: dict) -> dict:
        url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
        self.cache.mkdir(parents=True, exist_ok=True)
        f = self.cache / (hashlib.sha256(url.encode()).hexdigest()[:24] + ".json")
        if f.exists():
            return json.loads(f.read_text())
        for attempt in range(3):
            wait = self.last + self.sleep - time.time()
            if wait > 0:
                time.sleep(wait)
            headers = {"User-Agent": "disclosure-paper-trader research"}
            if self.api_key:
                headers["x-api-key"] = self.api_key
            try:
                self.live_requests += 1
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                    body = json.loads(r.read())
                break
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 2:
                    print("  429: waiting 120 s", file=sys.stderr)
                    time.sleep(120)
                    continue
                raise SystemExit(f"GET {path} {params} -> {e.code}: {e.read()[:300]!r}")
            finally:
                self.last = time.time()
        f.write_text(json.dumps(body, ensure_ascii=False))
        print(f"  [{self.live_requests}] GET {path} {params}", file=sys.stderr)
        return body

    def paged(self, path: str, params: dict) -> list[dict]:
        out, key = [], None
        while True:
            body = self._get(path, {**params, **({"pagination_key": key} if key else {})})
            out.extend(body.get("data") or [])
            key = body.get("pagination_key")
            if not key:
                return out


# ---------------------------------------------------------------- pure logic (unit-tested)

def num(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def disc_time(r: dict) -> dt.datetime:
    t = (r.get("DiscTime") or "00:00")[:5]
    return dt.datetime.fromisoformat(f"{r['DiscDate'][:10]} {t}")


# Next-FY field names are irregular in the spec (NxFNp, not NxFNP).
METRICS = [("FOP", "NxFOP"), ("FOdP", "NxFOdP"), ("FNP", "NxFNp")]


def forecast_for(r: dict, fy_end: str, cur: str, nxt: str) -> float | None:
    """The forecast for fiscal year ending `fy_end` stated in record r, if any."""
    if (r.get("CurFYEn") or "")[:10] == fy_end:
        return num(r.get(cur))
    if (r.get("NxtFYEn") or "")[:10] == fy_end:
        return num(r.get(nxt))
    return None


def revision_surprise(ev: dict, history: list[dict]) -> dict | None:
    """Compare a revision's new forecast with the latest earlier forecast for the same FY."""
    fy_end = (ev.get("CurFYEn") or "")[:10]
    t = disc_time(ev)
    prior = sorted((h for h in history if h.get("Code") == ev.get("Code") and disc_time(h) < t),
                   key=disc_time, reverse=True)
    for cur, nxt in METRICS:
        new = num(ev.get(cur))
        if new is None:
            continue
        for h in prior:
            old = forecast_for(h, fy_end, cur, nxt)
            if old is None:
                continue
            if abs(old) < 1e6:  # under 1 million yen: a ratio would be meaningless
                return None
            return {"metric": cur, "old": old, "new": new, "surprise": (new - old) / abs(old),
                    "prev_disc": h.get("DiscDate")}
    return None


def entry_index(t: dt.datetime, days: list[dt.date]) -> int | None:
    """First session whose opening auction comes after the disclosure."""
    for i, d in enumerate(days):
        if d > t.date() or (d == t.date() and t.time() < dt.time(9, 0)):
            return i
    return None


def px(bar: dict, k: str) -> float | None:
    # Adjusted prices keep returns right across splits; fall back to raw.
    return num(bar.get("Adj" + k)) or num(bar.get(k))


def hold_return(bars_by_day: list[dict], code: str, i: int, j: int) -> float | None:
    """Buy at the open of session i, sell at the close of session j."""
    if j >= len(bars_by_day):
        return None
    a, b = bars_by_day[i].get(code), bars_by_day[j].get(code)
    if not a or not b:
        return None
    o, c = px(a, "O"), px(b, "C")
    return c / o - 1 if o and c else None


def opened_limit_up(bar: dict) -> bool:
    return str(bar.get("UL")) == "1" and num(bar.get("O")) == num(bar.get("H"))


def stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    m = statistics.fmean(xs)
    sd = statistics.stdev(xs) if len(xs) > 1 else 0.0
    return {"n": len(xs), "mean": m, "median": statistics.median(xs),
            "hit": sum(x > 0 for x in xs) / len(xs),
            "t": m / (sd / len(xs) ** 0.5) if sd else 0.0}


# ---------------------------------------------------------------- study

def weekdays(a: dt.date, b: dt.date, trading: set[dt.date]) -> list[dt.date]:
    out, d = [], a
    while d <= b:
        if d in trading:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", default="2026-07-21")
    ap.add_argument("--to", dest="end", default="2026-08-14")
    ap.add_argument("--history-from", default="2026-04-24",
                    help="start of the window searched for the previous forecast")
    ap.add_argument("--history-to", default="2026-05-22")
    ap.add_argument("--hold-sessions", type=int, default=25, help="sessions of prices after --to")
    ap.add_argument("--horizons", default="1,3,5,10")
    ap.add_argument("--threshold", type=float, default=0.05, help="|surprise| for up/down groups")
    ap.add_argument("--sleep", type=float, default=13.0)
    ap.add_argument("--out", default=str(HERE / "results"))
    a = ap.parse_args()

    c = Client(a.sleep, HERE / "cache", os.environ.get("JQUANTS_API_KEY"))
    start, end = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    hfrom, hto = dt.date.fromisoformat(a.history_from), dt.date.fromisoformat(a.history_to)
    horizons = [int(h) for h in a.horizons.split(",")]

    cal = c.paged("/markets/calendar", {"from": hfrom.isoformat(),
                                        "to": (end + dt.timedelta(days=60)).isoformat()})
    trading = {dt.date.fromisoformat(r["Date"][:10]) for r in cal if str(r.get("HolDiv")) != "0"}

    fin_days = weekdays(hfrom, hto, trading) + weekdays(start, end, trading)
    fins = [r for d in fin_days for r in c.paged("/fins/summary", {"date": d.isoformat()})]
    events = [r for r in fins
              if r.get("DocType") == "EarnForecastRevision"
              and start <= dt.date.fromisoformat(r["DiscDate"][:10]) <= end]
    print(f"{len(fins)} summaries, {len(events)} forecast revisions in window", file=sys.stderr)

    after = [d for d in sorted(trading) if d > end][: a.hold_sessions]
    price_days = weekdays(start, end, trading) + after
    bars_by_day = [{b["Code"]: b for b in c.paged("/equities/bars/daily", {"date": d.isoformat()})}
                   for d in price_days]

    mkt_cache: dict[tuple[int, int], float | None] = {}

    def market(i: int, j: int) -> float | None:
        if (i, j) not in mkt_cache:
            rs = [r for code in bars_by_day[i] if (r := hold_return(bars_by_day, code, i, j)) is not None
                  and abs(r) < 1.0]
            mkt_cache[(i, j)] = statistics.fmean(rs) if rs else None
        return mkt_cache[(i, j)]

    rows = []
    seen = set()
    for ev in sorted(events, key=disc_time):
        if ev["Code"] in seen:  # first revision per company in the window
            continue
        s = revision_surprise(ev, fins)
        i = entry_index(disc_time(ev), price_days)
        if not s or i is None or ev["Code"] not in bars_by_day[i]:
            continue
        seen.add(ev["Code"])
        row = {"code": ev["Code"], "disc": f"{ev['DiscDate'][:10]} {ev.get('DiscTime', '')[:5]}",
               "entry": price_days[i].isoformat(), **s,
               "limit_up_open": opened_limit_up(bars_by_day[i][ev["Code"]])}
        if i > 0 and ev["Code"] in bars_by_day[i - 1]:
            o, pc = px(bars_by_day[i][ev["Code"]], "O"), px(bars_by_day[i - 1][ev["Code"]], "C")
            m_o = [px(b, "O") / px(bars_by_day[i - 1][k], "C") - 1 for k, b in bars_by_day[i].items()
                   if k in bars_by_day[i - 1] and px(b, "O") and px(bars_by_day[i - 1][k], "C")]
            row["gap_ar"] = (o / pc - 1) - statistics.fmean(m_o) if o and pc and m_o else None
        for h in horizons:
            r, m = hold_return(bars_by_day, ev["Code"], i, i + h - 1), market(i, i + h - 1)
            row[f"ar{h}"] = r - m if r is not None and m is not None else None
        rows.append(row)

    def group(r: dict) -> str:
        if r["surprise"] >= a.threshold:
            return "up"
        if r["surprise"] <= -a.threshold:
            return "down"
        return "small"

    keys = ["gap_ar"] + [f"ar{h}" for h in horizons]
    summary = {}
    for g in ("up", "small", "down"):
        sel = [r for r in rows if group(r) == g]
        summary[g] = {k: stats([r[k] for r in sel if r.get(k) is not None]) for k in keys}
        tradable = [r for r in sel if not r["limit_up_open"]]
        summary[g]["limit_up_open"] = len(sel) - len(tradable)

    out = Path(a.out)
    out.mkdir(exist_ok=True)
    (out / "summary.json").write_text(json.dumps({"args": vars(a), "live_requests": c.live_requests,
                                                  "summary": summary}, ensure_ascii=False, indent=1))
    (out / "events.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
    print(f"\nlive requests this run: {c.live_requests}")
    for g, s in summary.items():
        print(f"\n[{g}] (opened limit-up: {s['limit_up_open']})")
        for k in keys:
            v = s[k]
            if v.get("n"):
                print(f"  {k:6s} n={v['n']:4d} mean={v['mean']*100:+6.2f}% "
                      f"median={v['median']*100:+6.2f}% hit={v['hit']*100:4.0f}% t={v['t']:+.2f}")


if __name__ == "__main__":
    main()
