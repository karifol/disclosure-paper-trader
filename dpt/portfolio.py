"""Portfolio state, rebuilt by replaying the ledger."""

from __future__ import annotations

from dataclasses import dataclass, field

from .db import DB


@dataclass
class Position:
    code: str
    qty: int
    cost: float              # total cost basis in yen (incl. commission)
    entry_date: str
    horizon_days: int
    decision_id: str | None


@dataclass
class Portfolio:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    pending: dict[str, dict] = field(default_factory=dict)   # order_id -> order payload
    realized_pnl: float = 0.0


def replay(db: DB, initial_cash: float) -> Portfolio:
    pf = Portfolio(cash=float(initial_cash))
    orders: dict[str, dict] = {}
    for e in db.entries():
        p = e["payload"]
        if e["kind"] == "order":
            orders[p["order_id"]] = p
            pf.pending[p["order_id"]] = p
        elif e["kind"] == "fill":
            o = orders.get(p["order_id"])
            pf.pending.pop(p["order_id"], None)
            if not o or p["status"] != "filled":
                continue
            qty, price, fee = int(p["qty"]), float(p["price"]), float(p.get("commission", 0))
            code = o["code"]
            if o["side"] == "buy":
                pf.cash -= qty * price + fee
                pos = pf.positions.get(code)
                if pos:
                    pos.qty += qty
                    pos.cost += qty * price + fee
                else:
                    pf.positions[code] = Position(code, qty, qty * price + fee, p["trade_date"],
                                                  int(o.get("horizon_days", 5)), o.get("decision_id"))
            else:
                pos = pf.positions.get(code)
                if not pos:
                    continue
                qty = min(qty, pos.qty)
                proceeds = qty * price - fee
                cost_part = pos.cost * qty / pos.qty
                pf.cash += proceeds
                pf.realized_pnl += proceeds - cost_part
                pos.qty -= qty
                pos.cost -= cost_part
                if pos.qty == 0:
                    del pf.positions[code]
        elif e["kind"] == "adjust":
            pos = pf.positions.get(p["code"])
            if pos:
                pos.qty = int(round(pos.qty * float(p["qty_multiplier"])))
    return pf
