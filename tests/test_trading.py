from __future__ import annotations

import sqlite3
from datetime import date

import pytest

from dpt.agent import Decision, StubAgent
from dpt.market import opened_at_limit, price_limits
from dpt.portfolio import replay
from dpt.report import render
from dpt.trading import Trader

CODE = "72030"


def disclosure(no: str, title: str, code: str = CODE, d: str = "2026-12-03", t: str = "15:30"):
    return {"DiscNo": no, "Code": code, "Name": "テスト自動車", "DiscDate": d, "DiscTime": t,
            "Title": title, "DiscStatus": None, "RevNo": 0, "DiscItems": [], "Docs": ["s"]}


def make_trader(settings, db, market, clock, agent=None):
    return Trader(settings, db, market, agent or StubAgent(), clock=clock)


def seed_decision(settings, db, market, clock, title="2027年3月期 業績予想の上方修正に関するお知らせ"):
    market.disclosures["2026-12-03"] = [disclosure("20261203153000", title)]
    market.add_bar("2026-12-02", CODE, 990, 995)
    market.add_bar("2026-12-03", CODE, 995, 1000)
    t = make_trader(settings, db, market, clock)
    t.db.set("td_cursor:2026-12-02", "0")
    assert t.watch() == 1
    assert t.decide_pending() == 1
    return t


def test_price_limits():
    assert price_limits(1000) == (1300, 700)      # base 1,000 -> width 300
    assert price_limits(999) == (1149, 849)       # base < 1,000 -> width 150
    assert price_limits(50) == (80, 20)


def test_opened_at_limit_uses_previous_close():
    bar = {"O": 1300, "H": 1300, "L": 1300, "C": 1300}
    assert opened_at_limit(bar, 1000) == (True, False)
    assert opened_at_limit({"O": 1100, "H": 1200, "L": 1100, "C": 1200}, 1000) == (False, False)
    # without a previous close: fall back to the UL flag + open == high
    assert opened_at_limit({"O": 1300, "H": 1300, "L": 1300, "C": 1300, "UL": "1"}, None) == (True, False)


def test_watch_filters_universe_and_title(settings, db, market, clock):
    market.disclosures["2026-12-03"] = [
        disclosure("1", "2027年3月期 第2四半期決算短信〔日本基準〕(連結)"),
        disclosure("2", "自己株式の取得状況に関するお知らせ"),
        disclosure("3", "2027年3月期 第2四半期決算短信", code="99990"),   # not Prime
        disclosure("4", "（訂正）2027年3月期 第2四半期決算短信"),
    ]
    t = make_trader(settings, db, market, clock)
    t.watch()
    selected = [r["disc_no"] for r in db.conn.execute("SELECT disc_no FROM disclosures WHERE selected=1")]
    assert selected == ["1"]
    # a second poll returns nothing new thanks to the cursor
    assert t.watch() == 0


def test_full_cycle_buy_fill_and_horizon_exit(settings, db, market, clock):
    t = seed_decision(settings, db, market, clock)

    # 08:00 next morning: order placed for 2026-12-04's opening auction
    clock.set(2026, 12, 4, 8, 0)
    orders = t.place_orders(date(2026, 12, 4))
    assert [(o["code"], o["side"]) for o in orders] == [(CODE, "buy")]
    # equity 10,000,000 * 10% * confidence 0.8 / prev close 1,000 = 800 shares
    assert orders[0]["qty"] == 800
    assert t.place_orders(date(2026, 12, 4)) == []   # idempotent

    market.add_bar("2026-12-04", CODE, 1050, 1080)
    clock.set(2026, 12, 4, 18, 30)
    row = t.end_of_day(date(2026, 12, 4))
    pf = replay(db, settings.initial_cash)
    assert pf.positions[CODE].qty == 800
    assert pf.cash == settings.initial_cash - 800 * 1050
    assert row["equity"] == pf.cash + 800 * 1080

    # horizon is 5 trading days: a sell is queued for 2026-12-11
    for d in ("2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"):
        market.add_bar(d, CODE, 1080, 1080)
        dd = date.fromisoformat(d)
        assert t.place_orders(dd) == []
        t.end_of_day(dd)
    sells = t.place_orders(date(2026, 12, 11))
    assert [(o["side"], o["qty"]) for o in sells] == [("sell", 800)]
    market.add_bar("2026-12-11", CODE, 1100, 1090)
    t.end_of_day(date(2026, 12, 11))
    pf = replay(db, settings.initial_cash)
    assert pf.positions == {}
    assert pf.realized_pnl == pytest.approx(800 * (1100 - 1050))

    ok, n, _ = db.verify_ledger()
    assert ok and n == 5   # decision, order, fill, order, fill
    html = render(db, settings.initial_cash, settings.data_dir / "report").read_text()
    assert "ペーパートレード成績" in html


def test_stop_high_open_is_not_filled(settings, db, market, clock):
    t = seed_decision(settings, db, market, clock)
    clock.set(2026, 12, 4, 8, 0)
    t.place_orders(date(2026, 12, 4))
    # previous close 1,000 -> stop-high 1,300; the stock opens there
    market.add_bar("2026-12-04", CODE, 1300, 1300, h=1300, l=1300, ul="1")
    fills = t.fill(date(2026, 12, 4))
    assert fills[0]["status"] == "unfilled"
    assert "ストップ高" in fills[0]["reason"]
    assert replay(db, settings.initial_cash).positions == {}


def test_late_decision_waits_for_the_following_open(settings, db, market, clock):
    market.disclosures["2026-12-04"] = [disclosure("X", "業績予想の上方修正", d="2026-12-04", t="08:30")]
    market.add_bar("2026-12-03", CODE, 995, 1000)
    clock.set(2026, 12, 4, 8, 30)
    t = make_trader(settings, db, market, clock)
    t.db.set("td_cursor:2026-12-03", "0")
    t.watch()
    t.decide_pending()
    assert t.place_orders(date(2026, 12, 4)) == []          # decided after the 08:00 cutoff
    market.add_bar("2026-12-04", CODE, 1000, 1010)
    orders = t.place_orders(date(2026, 12, 7))               # next trading day (Monday)
    assert [o["code"] for o in orders] == [CODE]


def test_monthly_budget_stops_decisions(settings, db, market, clock):
    from dataclasses import replace

    class Costly(StubAgent):
        def decide(self, inp):
            d = super().decide(inp)
            return Decision(d.output, d.model, {"cost_usd": 50.0})

    s = replace(settings, monthly_budget_usd=95)
    market.disclosures["2026-12-03"] = [disclosure(str(i), "業績予想の上方修正") for i in range(3)]
    t = Trader(s, db, market, Costly(), clock=clock)
    t.watch()
    assert t.decide_pending() == 2      # $50 + $50 reaches the $95 cap
    skipped = db.conn.execute("SELECT COUNT(*) AS n FROM disclosures WHERE processed=-2").fetchone()["n"]
    assert skipped == 1
    assert t.month_spend_usd() == 100.0


def test_ledger_is_append_only(settings, db, market, clock):
    seed_decision(settings, db, market, clock)
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute("UPDATE ledger SET payload='{}'")
    with pytest.raises(sqlite3.IntegrityError):
        db.conn.execute("DELETE FROM ledger")


def test_verify_detects_tampering(settings, db, market, clock):
    seed_decision(settings, db, market, clock)
    db.conn.execute("DROP TRIGGER ledger_no_update")
    db.conn.execute("UPDATE ledger SET payload=replace(payload, 'positive', 'negative')")
    ok, _, msg = db.verify_ledger()
    assert not ok and "hash mismatch" in msg


def test_split_scales_position(settings, db, market, clock):
    t = seed_decision(settings, db, market, clock)
    clock.set(2026, 12, 4, 8, 0)
    t.place_orders(date(2026, 12, 4))
    market.add_bar("2026-12-04", CODE, 1050, 1080)
    t.end_of_day(date(2026, 12, 4))
    market.add_bar("2026-12-07", CODE, 540, 545, adj=0.5)    # 2-for-1 split
    t.end_of_day(date(2026, 12, 7))
    assert replay(db, settings.initial_cash).positions[CODE].qty == 1600


def test_context_drops_future_data(settings, db, market, clock):
    market.fins[CODE] = [{"DiscDate": "2026-08-05", "Sales": 1}, {"DiscDate": "2027-02-05", "Sales": 2}]
    market.add_bar("2026-12-03", CODE, 995, 1000)
    market.add_bar("2026-12-04", CODE, 1000, 1010)
    t = make_trader(settings, db, market, clock)
    ctx = t.build_context(CODE, date(2026, 12, 3))
    assert [f["Sales"] for f in ctx["financial_summaries"]] == [1]
    assert [p["Date"] for p in ctx["daily_prices"]] == ["2026-12-03"]


def test_disclosure_found_after_cutoff_is_missed(settings, db, market, clock):
    # Disclosed Thursday 15:30; the PC only comes back Friday 10:00, after Friday's open.
    market.disclosures["2026-12-03"] = [disclosure("L", "業績予想の上方修正")]
    clock.set(2026, 12, 4, 10, 0)
    t = make_trader(settings, db, market, clock)
    t.db.set("last_watch_date", "2026-12-03")
    t.watch()
    assert t.decide_pending() == 0
    row = db.conn.execute("SELECT processed, error FROM disclosures WHERE disc_no='L'").fetchone()
    assert row["processed"] == -3 and "missed" in row["error"]
    assert not db.has_ref("decision", "L:stub:v1")


def test_orders_after_the_open_are_a_missed_session(settings, db, market, clock):
    seed_decision(settings, db, market, clock)
    clock.set(2026, 12, 4, 9, 30)               # PC was off at 08:00
    assert t_orders(settings, db, market, clock, date(2026, 12, 4)) == []
    assert db.has_ref("missed_session", "2026-12-04")


def t_orders(settings, db, market, clock, d):
    return make_trader(settings, db, market, clock).place_orders(d)


def test_tick_runs_whatever_is_due(settings, db, market, clock):
    market.disclosures["2026-12-03"] = [disclosure("T", "業績予想の上方修正")]
    market.add_bar("2026-12-03", CODE, 995, 1000)
    t = make_trader(settings, db, market, clock)
    out = t.tick()                               # Thu 16:00: watch + decide
    assert out["decisions"] == 1 and out["orders"] == []
    clock.set(2026, 12, 4, 8, 5)                 # Fri 08:05: orders
    assert [o["code"] for o in t.tick()["orders"]] == [CODE]
    clock.set(2026, 12, 4, 19, 0)                # Fri 19:00: bars not out yet -> nothing
    assert t.tick()["eod"] == []
    market.add_bar("2026-12-04", CODE, 1010, 1020)
    clock.set(2026, 12, 7, 12, 0)                # Mon noon: catches up Friday's fill
    eod = t.tick()["eod"]
    assert [r["date"] for r in eod] == ["2026-12-04"]
    assert replay(db, settings.initial_cash).positions[CODE].qty == 800
