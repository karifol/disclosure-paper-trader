"""The daily cycle: watch -> decide -> place orders -> fill at the open -> mark to market."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from datetime import date, datetime, timedelta

from .agent import PROMPT_VERSION, Agent, DecisionInput, UsageLimited
from .config import Settings
from .db import DB
from .jquants import MarketData
from .market import Calendar, bar_close, bar_open, bar_volume, opened_at_limit
from .portfolio import replay
from .timeutil import JST, at_jst, now_jst, parse_date

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
MARKET_OPEN = "09:00"
EOD_TIME = "18:30"   # J-Quants daily bars are out by then


class Trader:
    def __init__(self, settings: Settings, db: DB, md: MarketData, agent: Agent | None = None,
                 clock=now_jst):
        self.s = settings
        self.db = db
        self.md = md
        self.agent = agent
        self.clock = clock
        self._title_re = re.compile(settings.title_pattern)

    # ------------------------------------------------------------------ helpers
    def calendar(self, around: date) -> Calendar:
        return Calendar(self.md, around - timedelta(days=60), around + timedelta(days=30))

    def universe(self, d: date) -> set[str]:
        """Codes in the configured market segment (cached per day)."""
        key = f"universe:{d.isoformat()}"
        cached = self.db.get(key)
        if cached is not None:
            return set(json.loads(cached))
        rows = self.md.master(date=d.isoformat())
        f = self.s.market_filter
        codes = sorted(r["Code"] for r in rows if not f or f in str(r.get("MktNm", "")))
        self.db.set(key, json.dumps(codes))
        return set(codes)

    def bars_on(self, d: date) -> dict[str, dict]:
        """All daily bars for a date, cached in SQLite once fetched."""
        ds = d.isoformat()
        rows = self.db.conn.execute("SELECT code, raw FROM daily_bars WHERE date=?", (ds,)).fetchall()
        if rows:
            return {r["code"]: json.loads(r["raw"]) for r in rows}
        bars = self.md.daily_bars(date=ds)
        with self.db.conn:
            self.db.conn.executemany(
                "INSERT OR REPLACE INTO daily_bars(date, code, raw) VALUES (?,?,?)",
                [(ds, b["Code"], json.dumps(b, ensure_ascii=False)) for b in bars],
            )
        return {b["Code"]: b for b in bars}

    # ------------------------------------------------------------------ 1. watch
    def watch(self) -> int:
        """Fetch new disclosures since the last poll (up to 7 days back). Returns rows stored.

        The PC may have been off; every day since the last poll is fetched so the
        gap is recorded. Disclosures found too late to trade are marked by decide_pending.
        """
        now = self.clock()
        today = now.date()
        last = self.db.get("last_watch_date")
        start = max(parse_date(last), today - timedelta(days=7)) if last else today
        stored = 0
        d = start
        while d <= today:
            key = f"td_cursor:{d.isoformat()}"
            records, next_cursor = self.md.td_list(d.isoformat(), self.db.get(key))
            uni = self.universe(d) if records else set()
            for r in records:
                stored += self._store_disclosure(r, uni, now)
            if next_cursor:
                self.db.set(key, next_cursor)
            d += timedelta(days=1)
        self.db.set("last_watch_date", today.isoformat())
        return stored

    def _store_disclosure(self, r: dict, universe: set[str], now: datetime) -> int:
        disc_no = str(r["DiscNo"])
        status = r.get("DiscStatus")
        title = r.get("Title") or ""
        selected = int(
            status is None
            and bool(self._title_re.search(title))
            and "訂正" not in title
            and r.get("Code") in universe
        )
        with self.db.conn:
            cur = self.db.conn.execute(
                """INSERT INTO disclosures(disc_no, code, name, disc_date, disc_time, title, status,
                                           raw, received_at, selected)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(disc_no) DO UPDATE SET status=excluded.status, raw=excluded.raw""",
                (disc_no, r.get("Code"), r.get("Name"), r.get("DiscDate"), r.get("DiscTime"),
                 title, status, json.dumps(r, ensure_ascii=False),
                 now.isoformat(timespec="seconds"), selected),
            )
        return cur.rowcount

    # ------------------------------------------------------------------ 2. decide
    def month_spend_usd(self, when: datetime | None = None) -> float:
        """Estimated LLM spend for the calendar month of `when` (JST)."""
        month = (when or self.clock()).strftime("%Y-%m")
        return sum(
            float(e["payload"].get("usage", {}).get("cost_usd", 0) or 0)
            for e in self.db.entries("decision")
            if e["payload"]["decided_at"].startswith(month)
        )

    def _liquidity_rank(self) -> dict[str, float]:
        """Trading value (Va) on the latest cached trading day, used to prioritise work."""
        row = self.db.conn.execute("SELECT MAX(date) AS d FROM daily_bars").fetchone()
        if not row or not row["d"]:
            return {}
        out: dict[str, float] = {}
        for r in self.db.conn.execute("SELECT code, raw FROM daily_bars WHERE date=?", (row["d"],)):
            try:
                out[r["code"]] = float(json.loads(r["raw"]).get("Va") or 0)
            except (TypeError, ValueError):
                pass
        return out

    def decide_pending(self, limit: int = 50) -> int:
        assert self.agent is not None, "decide needs an agent"
        rows = [dict(r) for r in self.db.conn.execute(
            "SELECT * FROM disclosures WHERE selected=1 AND processed=0 ORDER BY disc_date, disc_time"
        ).fetchall()]
        # Most liquid names first, so a budget stop drops the smallest ones.
        rank = self._liquidity_rank()
        rows.sort(key=lambda r: -rank.get(r["code"], 0.0))
        done = 0
        spend = self.month_spend_usd()
        now = self.clock()
        cal = self.calendar(now.date()) if rows else None
        for row in rows[:limit]:
            deadline = self.order_deadline(row, cal)
            if deadline is not None and now >= deadline:
                # Found after the order cutoff it belonged to (the PC was off, or a
                # backlog). Deciding now could use news of the market's reaction, so
                # it is recorded as missed and not traded or evaluated.
                with self.db.conn:
                    self.db.conn.execute(
                        "UPDATE disclosures SET processed=-3, error=? WHERE disc_no=?",
                        (f"missed: found after the {deadline:%Y-%m-%d %H:%M} order cutoff",
                         row["disc_no"]),
                    )
                continue
            if spend >= self.s.monthly_budget_usd:
                with self.db.conn:
                    self.db.conn.execute(
                        "UPDATE disclosures SET processed=-2, error=? WHERE disc_no=?",
                        (f"monthly LLM budget reached (${spend:.2f})", row["disc_no"]),
                    )
                continue
            try:
                spend += self._decide_one(row)
                done += 1
            except UsageLimited as exc:
                # Plan limit reached: leave the rest pending for a later tick. Anything
                # that passes its order cutoff meanwhile becomes "missed" above.
                log.warning("usage limit reached, pausing decisions: %s", exc)
                break
            except Exception as exc:  # keep going; retry on a later run
                log.exception("decision failed for %s", row["disc_no"])
                attempts = row["attempts"] + 1
                with self.db.conn:
                    self.db.conn.execute(
                        "UPDATE disclosures SET attempts=?, error=?, processed=? WHERE disc_no=?",
                        (attempts, str(exc)[:500], -1 if attempts >= MAX_ATTEMPTS else 0,
                         row["disc_no"]),
                    )
        return done

    def order_deadline(self, row: dict, cal: Calendar | None) -> datetime | None:
        """Cutoff of the first opening auction the disclosure could be traded at."""
        if cal is None:
            return None
        try:
            disclosed = datetime.fromisoformat(
                f"{row['disc_date']}T{row.get('disc_time') or '00:00'}").replace(tzinfo=JST)
        except (TypeError, ValueError):
            return None
        d = disclosed.date()
        if not (cal.is_trading_day(d) and disclosed < at_jst(d, self.s.order_cutoff)):
            d = cal.next_trading_day(d)
        return at_jst(d, self.s.order_cutoff)

    def _fetch_pdf(self, disc_no: str) -> tuple[bytes | None, str | None]:
        for docs, field in (("s", "summaryPdf"), ("g", "pdf")):
            files = self.md.td_files(disc_no, docs=docs)
            url = (files or {}).get(field)
            if url:
                data = self.md.download(url)
                path = self.s.pdf_dir / f"{disc_no}_{docs}.pdf"
                path.write_bytes(data)
                return data, str(path)
        return None, None

    def build_context(self, code: str, disc_date: date) -> dict:
        """Financial history and recent prices, keeping only data dated on/before disc_date."""
        cutoff = disc_date.isoformat()

        def known(rec: dict) -> bool:
            for k, v in rec.items():
                if "Date" in k and isinstance(v, str) and len(v) >= 10 and v[:10] > cutoff:
                    return False
            return True

        fins = [r for r in self.md.fins_summary(code) if known(r)][-8:]
        bars = self.md.daily_bars(code=code, from_=(disc_date - timedelta(days=45)).isoformat(),
                                  to=cutoff)
        prices = [{k: b.get(k) for k in ("Date", "O", "H", "L", "C", "Vo", "Va")}
                  for b in bars if known(b)][-20:]
        return {"financial_summaries": fins, "daily_prices": prices}

    def _decide_one(self, row: dict) -> float:
        """Decide one disclosure; returns the estimated LLM cost in USD."""
        disc_no = row["disc_no"]
        decision_id = f"{disc_no}:{self.agent.model}:{PROMPT_VERSION}"
        if self.db.has_ref("decision", decision_id):
            with self.db.conn:
                self.db.conn.execute("UPDATE disclosures SET processed=1 WHERE disc_no=?", (disc_no,))
            return 0.0
        pdf, pdf_path = self._fetch_pdf(disc_no)
        if pdf is None:
            raise RuntimeError("no PDF available yet")
        context = self.build_context(row["code"], parse_date(row["disc_date"]))
        decided_at = self.clock()
        inp = DecisionInput(
            disc_no=disc_no, code=row["code"], name=row["name"] or "", title=row["title"] or "",
            disclosed_at=f"{row['disc_date']} {row['disc_time'] or ''}".strip(),
            decided_at=decided_at.isoformat(timespec="seconds"), pdf=pdf, context=context,
        )
        dec = self.agent.decide(inp)
        payload = {
            "decision_id": decision_id,
            "disc_no": disc_no,
            "code": row["code"],
            "title": row["title"],
            "disclosed_at": inp.disclosed_at,
            "received_at": row["received_at"],
            "decided_at": inp.decided_at,
            "model": dec.model,
            "prompt_version": PROMPT_VERSION,
            "input_hash": inp.input_hash(),
            "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
            "output": dec.output,
            "usage": dec.usage,
        }
        self.db.append("decision", decision_id, payload, created_at=decided_at)
        with self.db.conn:
            self.db.conn.execute(
                "UPDATE disclosures SET processed=1, pdf_path=?, pdf_sha256=?, error=NULL WHERE disc_no=?",
                (pdf_path, payload["pdf_sha256"], disc_no),
            )
        return float(dec.usage.get("cost_usd", 0) or 0)

    # ------------------------------------------------------------------ 3. orders
    def place_orders(self, trade_date: date) -> list[dict]:
        """Turn decisions made before the cutoff into market-on-open orders for trade_date."""
        cal = self.calendar(trade_date)
        if not cal.is_trading_day(trade_date):
            log.info("%s is not a trading day", trade_date)
            return []
        done_key = f"orders_placed:{trade_date.isoformat()}"
        if self.db.get(done_key):
            return []
        if self.clock() >= at_jst(trade_date, MARKET_OPEN):
            # The PC was off through the cutoff: that session's opening auction is gone.
            self.db.append("missed_session", trade_date.isoformat(),
                           {"trade_date": trade_date.isoformat(),
                            "reason": "orders not placed before the open"})
            self.db.set(done_key, "missed")
            return []
        cutoff = at_jst(trade_date, self.s.order_cutoff)
        prev_day = cal.prev_trading_day(trade_date)
        window_start = at_jst(prev_day, self.s.order_cutoff)

        decisions = [
            e["payload"] for e in self.db.entries("decision")
            if window_start < datetime.fromisoformat(e["payload"]["decided_at"]) <= cutoff
        ]
        pf = replay(self.db, self.s.initial_cash)
        prev_bars = self.bars_on(prev_day)
        pending_codes = {o["code"] for o in pf.pending.values()}
        orders: list[dict] = []

        # Exits: horizon reached, or a negative/sell decision on a held code.
        bad_news = {d["code"] for d in decisions
                    if d["output"]["surprise"] == "negative" or d["output"]["action"] == "sell"}
        for code, pos in pf.positions.items():
            held = cal.trading_days_between(parse_date(pos.entry_date), trade_date)
            reason = None
            if code in bad_news:
                reason = "negative disclosure"
            elif held >= pos.horizon_days:
                reason = f"horizon {pos.horizon_days}d reached"
            if reason and code not in pending_codes:
                orders.append(self._order(trade_date, code, "sell", pos.qty, None, reason, 0))

        # Entries.
        equity = pf.cash + sum(
            pos.qty * (bar_close(prev_bars.get(c, {})) or pos.cost / pos.qty)
            for c, pos in pf.positions.items()
        )
        slots = self.s.max_positions - len(pf.positions)
        buys = sorted(
            (d for d in decisions
             if d["output"]["action"] == "buy" and d["output"]["surprise"] == "positive"
             and d["output"]["confidence"] >= self.s.min_confidence
             and d["code"] not in pf.positions and d["code"] not in pending_codes),
            key=lambda d: -d["output"]["confidence"],
        )
        seen: set[str] = set()
        for d in buys:
            if slots <= 0:
                break
            if d["code"] in seen:
                continue
            bar = prev_bars.get(d["code"])
            ref = bar_close(bar) if bar else None
            if not ref:
                continue
            budget = equity * self.s.max_position_pct * d["output"]["confidence"]
            qty = math.floor(budget / ref / self.s.lot_size) * self.s.lot_size
            vol = bar_volume(bar) or 0
            vol_cap = math.floor(vol * self.s.max_volume_participation / self.s.lot_size) * self.s.lot_size
            qty = min(qty, vol_cap)
            if qty <= 0:
                continue
            orders.append(self._order(trade_date, d["code"], "buy", qty, d["decision_id"],
                                      "positive surprise", d["output"]["horizon_days"]))
            seen.add(d["code"])
            slots -= 1

        for o in orders:
            self.db.append("order", o["order_id"], o)
        self.db.set(done_key, self.clock().isoformat(timespec="seconds"))
        return orders

    @staticmethod
    def _order(trade_date: date, code: str, side: str, qty: int, decision_id: str | None,
               reason: str, horizon_days: int) -> dict:
        return {
            "order_id": f"{trade_date.isoformat()}:{code}:{side}",
            "trade_date": trade_date.isoformat(),
            "code": code,
            "side": side,
            "qty": int(qty),
            "type": "market_on_open",
            "decision_id": decision_id,
            "horizon_days": horizon_days,
            "reason": reason,
        }

    # ------------------------------------------------------------------ 4. fills
    def fill(self, trade_date: date) -> list[dict]:
        """Fill pending orders for trade_date at that day's opening price."""
        cal = self.calendar(trade_date)
        if not cal.is_trading_day(trade_date):
            return []
        pf = replay(self.db, self.s.initial_cash)
        todays = [o for o in pf.pending.values() if o["trade_date"] == trade_date.isoformat()]
        if not todays:
            return []
        bars = self.bars_on(trade_date)
        prev = self.bars_on(cal.prev_trading_day(trade_date))
        cash = pf.cash
        fills: list[dict] = []
        # Sells first so their proceeds can fund the day's buys.
        for o in sorted(todays, key=lambda o: o["side"] != "sell"):
            bar = bars.get(o["code"])
            prev_close = bar_close(prev.get(o["code"], {})) if prev.get(o["code"]) else None
            f = {"order_id": o["order_id"], "trade_date": o["trade_date"], "qty": 0,
                 "price": None, "commission": 0, "status": "unfilled", "reason": ""}
            o_px = bar_open(bar) if bar else None
            if o_px is None:
                f["reason"] = "no opening trade"
            else:
                stop_high, stop_low = opened_at_limit(bar, prev_close)
                if o["side"] == "buy" and stop_high:
                    f["reason"] = "opened at stop-high (ストップ高)"
                elif o["side"] == "sell" and stop_low:
                    f["reason"] = "opened at stop-low (ストップ安)"
                else:
                    qty = o["qty"]
                    fee = self.s.commission_yen
                    if o["side"] == "buy" and qty * o_px + fee > cash:
                        qty = math.floor((cash - fee) / o_px / self.s.lot_size) * self.s.lot_size
                    if qty <= 0:
                        f["reason"] = "insufficient cash"
                    else:
                        f.update(status="filled", qty=qty, price=o_px, commission=fee,
                                 reason="opening auction")
                        cash += (-1 if o["side"] == "buy" else 1) * qty * o_px - fee
            self.db.append("fill", o["order_id"], f)
            fills.append(f)
        return fills

    # ------------------------------------------------------------------ 5. mark
    def apply_corporate_actions(self, d: date) -> int:
        """Scale share counts on split / reverse-split days (J-Quants AdjFactor != 1)."""
        pf = replay(self.db, self.s.initial_cash)
        bars = self.bars_on(d)
        n = 0
        for code in list(pf.positions):
            bar = bars.get(code) or {}
            try:
                factor = float(bar.get("AdjFactor") or 1)
            except (TypeError, ValueError):
                factor = 1.0
            ref = f"{d.isoformat()}:{code}"
            if factor != 1.0 and factor > 0 and not self.db.has_ref("adjust", ref):
                self.db.append("adjust", ref, {"code": code, "date": d.isoformat(),
                                               "qty_multiplier": 1 / factor,
                                               "adj_factor": factor})
                n += 1
        return n

    def mark(self, d: date) -> dict:
        pf = replay(self.db, self.s.initial_cash)
        bars = self.bars_on(d)
        value = 0.0
        for code, pos in pf.positions.items():
            px = bar_close(bars.get(code, {})) if bars.get(code) else None
            if px is None:
                px = self._last_close(code, d) or pos.cost / pos.qty
            value += pos.qty * px
        row = {"date": d.isoformat(), "cash": pf.cash, "positions": value,
               "equity": pf.cash + value}
        with self.db.conn:
            self.db.conn.execute(
                "INSERT OR REPLACE INTO equity_curve(date,cash,positions,equity,computed_at) VALUES (?,?,?,?,?)",
                (row["date"], row["cash"], row["positions"], row["equity"],
                 self.clock().isoformat(timespec="seconds")),
            )
        return row

    def _last_close(self, code: str, d: date) -> float | None:
        row = self.db.conn.execute(
            "SELECT raw FROM daily_bars WHERE code=? AND date<=? ORDER BY date DESC LIMIT 1",
            (code, d.isoformat()),
        ).fetchone()
        return bar_close(json.loads(row["raw"])) if row else None

    # ------------------------------------------------------------------ end of day
    def end_of_day(self, d: date) -> dict | None:
        cal = self.calendar(d)
        if not cal.is_trading_day(d):
            return None
        if not self.bars_on(d):
            return None  # J-Quants has not published this day's bars yet
        self.fill(d)
        self.apply_corporate_actions(d)
        return self.mark(d)


    def catch_up_eod(self) -> list[dict]:
        """Run end_of_day for every trading day since the last one processed."""
        now = self.clock()
        cal = self.calendar(now.date())
        last_done = self.db.get("last_eod_date")
        upto = now.date() if now >= at_jst(now.date(), EOD_TIME) else now.date() - timedelta(days=1)
        if last_done:
            last = parse_date(last_done)
        else:
            # Fresh install: nothing before the previous trading day can hold orders.
            # Persist the start so that a day whose bars are late is not skipped later.
            last = cal.prev_trading_day(now.date())
            self.db.set("last_eod_date", last.isoformat())
        rows = []
        day = last + timedelta(days=1)
        while day <= upto:
            if cal.is_trading_day(day):
                row = self.end_of_day(day)
                if row is None:
                    break  # daily bars not published yet; retry on a later tick
                rows.append(row)
                self.db.set("last_eod_date", day.isoformat())
            day += timedelta(days=1)
        return rows

    def tick(self) -> dict:
        """Do whatever is due now. Safe to run every few minutes and right after boot."""
        now = self.clock()
        out = {"new_disclosures": self.watch(), "decisions": 0, "orders": [], "eod": []}
        if self.agent is not None:
            out["decisions"] = self.decide_pending()
        cal = self.calendar(now.date())
        if cal.is_trading_day(now.date()) and \
                at_jst(now.date(), self.s.order_cutoff) <= now < at_jst(now.date(), MARKET_OPEN):
            out["orders"] = self.place_orders(now.date())
        out["eod"] = self.catch_up_eod()
        return out


def today_jst() -> date:
    return datetime.now(JST).date()
