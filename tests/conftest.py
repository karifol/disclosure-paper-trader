from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from dpt.config import Settings
from dpt.db import DB
from dpt.timeutil import JST


class FakeMarket:
    """In-memory stand-in for the J-Quants client."""

    def __init__(self):
        self.disclosures: dict[str, list[dict]] = {}   # date -> records
        self.bars: dict[str, dict[str, dict]] = {}     # date -> code -> bar
        self.master_rows = [
            {"Code": "72030", "CoName": "テスト自動車", "MktNm": "プライム"},
            {"Code": "99990", "CoName": "スタンダード社", "MktNm": "スタンダード"},
        ]
        self.fins: dict[str, list[dict]] = {}
        self.files_calls: list[str] = []

    # calendar: weekdays of Nov-Dec 2026 are trading days
    def calendar(self, from_: str, to: str) -> list[dict]:
        d, end = date.fromisoformat(from_), date.fromisoformat(to)
        out = []
        while d <= end:
            out.append({"Date": d.isoformat(), "HolDiv": "1" if d.weekday() < 5 else "0"})
            d += timedelta(days=1)
        return out

    def td_list(self, date: str, cursor: str | None):
        recs = self.disclosures.get(date, [])
        start = int(cursor) if cursor else 0
        return recs[start:], str(len(recs))

    def td_files(self, disc_no: str, docs: str = "s"):
        self.files_calls.append(disc_no)
        return {"summaryPdf": f"https://example.invalid/{disc_no}.pdf"}

    def download(self, url: str) -> bytes:
        return b"%PDF-1.4 fake"

    def daily_bars(self, *, date=None, code=None, from_=None, to=None):
        if date:
            return list(self.bars.get(date, {}).values())
        out = []
        for d, by_code in sorted(self.bars.items()):
            if (from_ is None or d >= from_) and (to is None or d <= to) and code in by_code:
                out.append(by_code[code])
        return out

    def master(self, date=None, code=None):
        return self.master_rows

    def fins_summary(self, code: str):
        return self.fins.get(code, [])

    # helpers
    def add_bar(self, d: str, code: str, o, c, vo=1_000_000, h=None, l=None, ul="0", ll="0", adj=1):
        self.bars.setdefault(d, {})[code] = {
            "Date": d, "Code": code, "O": o, "H": h if h is not None else max(o, c),
            "L": l if l is not None else min(o, c), "C": c, "Vo": vo, "Va": vo * c,
            "UL": ul, "LL": ll, "AdjFactor": adj,
        }


class Clock:
    def __init__(self, dt: datetime):
        self.dt = dt

    def __call__(self) -> datetime:
        return self.dt

    def set(self, y, m, d, hh, mm=0):
        self.dt = datetime(y, m, d, hh, mm, tzinfo=JST)


@pytest.fixture
def settings(tmp_path):
    s = replace(Settings(), data_dir=tmp_path, agent_mode="stub", jquants_api_key="x")
    s.pdf_dir.mkdir(parents=True, exist_ok=True)
    return s


@pytest.fixture
def db(settings):
    d = DB(settings.db_path)
    yield d
    d.close()


@pytest.fixture
def market():
    return FakeMarket()


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 3, 16, 0, tzinfo=JST))
