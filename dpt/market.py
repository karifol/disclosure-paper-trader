"""Market rules: TSE daily price limits, trading calendar and bar helpers."""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, timedelta

from .jquants import MarketData
from .timeutil import parse_date

# TSE standard daily price limits (制限値幅): (base price upper bound, limit width).
# A base price below the bound uses the width. Source: JPX 「制限値幅」 table.
_LIMIT_TABLE: list[tuple[float, float]] = [
    (100, 30), (200, 50), (500, 80), (700, 100), (1_000, 150), (1_500, 300),
    (2_000, 400), (3_000, 500), (5_000, 700), (7_000, 1_000), (10_000, 1_500),
    (15_000, 3_000), (20_000, 4_000), (30_000, 5_000), (50_000, 7_000),
    (70_000, 10_000), (100_000, 15_000), (150_000, 30_000), (200_000, 40_000),
    (300_000, 50_000), (500_000, 70_000), (700_000, 100_000), (1_000_000, 150_000),
    (1_500_000, 300_000), (2_000_000, 400_000), (3_000_000, 500_000),
    (5_000_000, 700_000), (7_000_000, 1_000_000), (10_000_000, 1_500_000),
    (15_000_000, 3_000_000), (20_000_000, 4_000_000), (30_000_000, 5_000_000),
    (50_000_000, 7_000_000), (float("inf"), 10_000_000),
]
_BOUNDS = [b for b, _ in _LIMIT_TABLE]


def limit_width(base_price: float) -> float:
    return _LIMIT_TABLE[bisect_right(_BOUNDS, base_price)][1] if base_price < _BOUNDS[-1] \
        else _LIMIT_TABLE[-1][1]


def price_limits(base_price: float) -> tuple[float, float]:
    w = limit_width(base_price)
    return base_price + w, max(base_price - w, 1.0)


def _num(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def bar_open(bar: dict) -> float | None:
    return _num(bar.get("O"))


def bar_close(bar: dict) -> float | None:
    return _num(bar.get("C"))


def bar_volume(bar: dict) -> float | None:
    return _num(bar.get("Vo"))


def opened_at_limit(bar: dict, prev_close: float | None) -> tuple[bool, bool]:
    """Return (opened_at_stop_high, opened_at_stop_low) for the session in `bar`.

    Uses the previous close as the base price when known (exact). Otherwise falls
    back to J-Quants' `UL`/`LL` day flags: a stop-high day whose open equals its
    high is treated as having opened at the limit.
    """
    o = bar_open(bar)
    if o is None:
        return False, False
    if prev_close:
        up, down = price_limits(prev_close)
        return o >= up, o <= down
    hi, lo = _num(bar.get("H")), _num(bar.get("L"))
    return (str(bar.get("UL")) == "1" and o == hi), (str(bar.get("LL")) == "1" and o == lo)


class Calendar:
    """Trading days from J-Quants /markets/calendar. HolDiv: 0 = closed."""

    def __init__(self, md: MarketData, start: date, end: date):
        rows = md.calendar(start.isoformat(), end.isoformat())
        self.days = sorted(parse_date(r["Date"]) for r in rows if str(r.get("HolDiv")) != "0")
        self._set = set(self.days)

    def is_trading_day(self, d: date) -> bool:
        return d in self._set

    def next_trading_day(self, d: date) -> date:
        """First trading day strictly after d."""
        i = bisect_right(self.days, d)
        if i >= len(self.days):
            raise ValueError(f"calendar does not cover the day after {d}")
        return self.days[i]

    def prev_trading_day(self, d: date) -> date:
        i = bisect_right(self.days, d - timedelta(days=1))
        if i == 0:
            raise ValueError(f"calendar does not cover the day before {d}")
        return self.days[i - 1]

    def trading_days_between(self, start: date, end: date) -> int:
        """Number of trading days in (start, end]."""
        return bisect_right(self.days, end) - bisect_right(self.days, start)
