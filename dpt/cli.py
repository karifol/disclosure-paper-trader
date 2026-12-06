"""Command line entry point. Each command is one step that cron runs.

  dpt tick                 do whatever is due now, catching up after boot (every 5 min, local PC)
  dpt poll                 fetch new disclosures, then decide on them   (every 5 min)
  dpt orders [--date D]    place market-on-open orders for D            (08:00 JST)
  dpt eod [--date D]       fill D's orders at the open, mark to market  (after 18:00 JST)
  dpt report               write the HTML dashboard
  dpt verify               check the ledger hash chain
  dpt head                 print the latest ledger hash (for daily publishing)
  dpt status               spend this month, pending work, positions
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from . import config
from .agent import make_agent
from .db import DB
from .jquants import JQuants
from .portfolio import replay
from .report import render
from .timeutil import now_jst, parse_date
from .trading import Trader


def _trader(s: config.Settings, with_agent: bool = False) -> Trader:
    db = DB(s.db_path)
    md = JQuants(s.jquants_api_key, s.jquants_base_url)
    agent = make_agent(s.agent_mode, s.model, s.effort) if with_agent else None
    return Trader(s, db, md, agent)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dpt")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tick")
    sub.add_parser("poll")
    for name in ("orders", "eod"):
        p = sub.add_parser(name)
        p.add_argument("--date", help="YYYY-MM-DD (default: today JST)")
    sub.add_parser("report")
    sub.add_parser("verify")
    sub.add_parser("head")
    sub.add_parser("status")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = config.load()

    if args.cmd in ("verify", "head", "status", "report"):
        db = DB(s.db_path)
        if args.cmd == "verify":
            ok, n, msg = db.verify_ledger()
            print(f"{'OK' if ok else 'BROKEN'} rows={n} {msg}")
            return 0 if ok else 1
        if args.cmd == "head":
            ok, n, h = db.verify_ledger()
            print(json.dumps({"ok": ok, "rows": n, "head": h, "at": now_jst().isoformat(timespec="seconds")}))
            return 0 if ok else 1
        if args.cmd == "report":
            print(render(db, s.initial_cash, s.data_dir / "report"))
            return 0
        # status
        t = Trader(s, db, md=None)  # type: ignore[arg-type]
        pf = replay(db, s.initial_cash)
        pending = db.conn.execute(
            "SELECT COUNT(*) AS n FROM disclosures WHERE selected=1 AND processed=0").fetchone()["n"]
        print(json.dumps({
            "month_spend_usd": round(t.month_spend_usd(), 2),
            "budget_usd": s.monthly_budget_usd,
            "pending_disclosures": pending,
            "cash": round(pf.cash),
            "positions": {c: p.qty for c, p in pf.positions.items()},
            "open_orders": list(pf.pending),
        }, ensure_ascii=False, indent=2))
        return 0

    d = parse_date(args.date) if getattr(args, "date", None) else now_jst().date()
    if args.cmd == "tick":
        t = _trader(s, with_agent=True)
        out = t.tick()
        logging.info("tick: %d new, %d decisions, orders %s, eod %s", out["new_disclosures"],
                     out["decisions"], [(o["code"], o["side"], o["qty"]) for o in out["orders"]],
                     [r["date"] for r in out["eod"]])
        if out["eod"]:
            render(t.db, s.initial_cash, s.data_dir / "report")
    elif args.cmd == "poll":
        t = _trader(s, with_agent=True)
        n_new = t.watch()
        n_dec = t.decide_pending()
        logging.info("poll: %d new disclosures, %d decisions", n_new, n_dec)
    elif args.cmd == "orders":
        orders = _trader(s).place_orders(d)
        logging.info("orders for %s: %s", d, [(o["code"], o["side"], o["qty"]) for o in orders])
    elif args.cmd == "eod":
        t = _trader(s)
        row = t.end_of_day(d)
        logging.info("eod %s: %s", d, row)
        render(t.db, s.initial_cash, s.data_dir / "report")
    return 0


if __name__ == "__main__":
    sys.exit(main())
