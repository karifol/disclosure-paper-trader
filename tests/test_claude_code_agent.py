from __future__ import annotations

import json

import pytest

from dpt.agent import CC_DECISION_SCHEMA, ClaudeCodeAgent, UsageLimited
from dpt.trading import Trader

from .test_trading import disclosure

OUT = {"surprise": "positive", "action": "buy", "confidence": 1.4, "horizon_days": 5,
       "key_points": ["営業利益 +20%"], "risks": [], "reasoning": "r",
       "sources": [{"url": "https://example.invalid/a", "title": "t", "published_at": "2026-12-01"}]}


def test_command_is_locked_down(tmp_path):
    cmd = ClaudeCodeAgent(model="opus").command(str(tmp_path))
    assert cmd[1] == "-p"
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--tools") + 1] == "Read,WebSearch,WebFetch"
    assert "--bare" not in cmd          # --bare would ignore the plan login
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == CC_DECISION_SCHEMA


def test_parse_structured_output():
    res = {"type": "result", "is_error": False, "structured_output": OUT, "num_turns": 4,
           "total_cost_usd": 0.31, "modelUsage": {"claude-opus-5-5": {}}}
    d = ClaudeCodeAgent().parse(0, json.dumps(res), "")
    assert d.output["confidence"] == 1.0
    assert d.output["sources"][0]["url"].startswith("https://")
    assert d.model == "claude-code:claude-opus-5-5"
    assert d.usage["cost_usd"] == 0.0 and d.usage["api_equiv_usd"] == 0.31


def test_parse_usage_limit():
    res = {"type": "result", "is_error": True, "result": "Claude usage limit reached. Resets at 3pm"}
    with pytest.raises(UsageLimited):
        ClaudeCodeAgent().parse(1, json.dumps(res), "")


def test_usage_limit_pauses_without_burning_attempts(settings, db, market, clock):
    class Limited:
        model = "x"

        def decide(self, inp):
            raise UsageLimited("weekly limit")

    market.disclosures["2026-12-03"] = [disclosure(str(i), "業績予想の上方修正") for i in range(2)]
    t = Trader(settings, db, market, Limited(), clock=clock)
    t.watch()
    assert t.decide_pending() == 0
    rows = db.conn.execute("SELECT processed, attempts FROM disclosures WHERE selected=1").fetchall()
    assert [(r["processed"], r["attempts"]) for r in rows] == [(0, 0), (0, 0)]
