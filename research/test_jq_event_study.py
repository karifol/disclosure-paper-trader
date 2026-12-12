import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jq_event_study as s  # noqa: E402


def rec(code, date, time, **kw):
    return {"Code": code, "DiscDate": date, "DiscTime": time, **kw}


def test_surprise_uses_latest_prior_forecast_for_same_fy():
    hist = [
        rec("1111", "2026-05-10", "15:00", CurFYEn="2026-03-31", NxtFYEn="2027-03-31", NxFOP="100000000"),
        rec("1111", "2026-05-20", "15:00", CurFYEn="2027-03-31", FOP="110000000"),
        rec("2222", "2026-05-20", "15:00", CurFYEn="2027-03-31", FOP="999000000"),
    ]
    ev = rec("1111", "2026-08-05", "15:30", CurFYEn="2027-03-31", FOP="132000000",
             DocType="EarnForecastRevision")
    out = s.revision_surprise(ev, hist + [ev])
    assert out["old"] == 110000000 and abs(out["surprise"] - 0.2) < 1e-9


def test_surprise_falls_back_to_next_fy_field():
    hist = [rec("1111", "2026-05-10", "15:00", CurFYEn="2026-03-31", NxtFYEn="2027-03-31",
                NxFOP="100000000")]
    ev = rec("1111", "2026-08-05", "15:30", CurFYEn="2027-03-31", FOP="80000000")
    assert abs(s.revision_surprise(ev, hist)["surprise"] + 0.2) < 1e-9


def test_surprise_none_without_history_or_tiny_base():
    ev = rec("1111", "2026-08-05", "15:30", CurFYEn="2027-03-31", FOP="80000000")
    assert s.revision_surprise(ev, []) is None
    hist = [rec("1111", "2026-05-10", "15:00", CurFYEn="2027-03-31", FOP="1000")]
    assert s.revision_surprise(ev, hist) is None


def test_entry_index_before_and_after_open():
    days = [dt.date(2026, 8, 5), dt.date(2026, 8, 6)]
    assert s.entry_index(dt.datetime(2026, 8, 5, 8, 0), days) == 0
    assert s.entry_index(dt.datetime(2026, 8, 5, 9, 0), days) == 1
    assert s.entry_index(dt.datetime(2026, 8, 5, 15, 30), days) == 1
    assert s.entry_index(dt.datetime(2026, 8, 6, 15, 30), days) is None


def test_hold_return_prefers_adjusted_prices():
    bars = [{"1111": {"O": "1000", "AdjO": "500"}}, {"1111": {"C": "1100", "AdjC": "550"}}]
    assert abs(s.hold_return(bars, "1111", 0, 1) - 0.1) < 1e-9
    assert s.hold_return(bars, "1111", 0, 2) is None


def test_limit_up_open():
    assert s.opened_limit_up({"UL": "1", "O": "500", "H": "500"})
    assert not s.opened_limit_up({"UL": "1", "O": "480", "H": "500"})
