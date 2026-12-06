"""Decision agent: an LLM reads one disclosure and returns a structured judgement.

The model judges whether the disclosure is a surprise relative to what the
market expected. It is not asked to forecast prices, and it is told the
decision time so it treats anything after that as unknown.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

PROMPT_VERSION = "v1"

# USD per million tokens (input, output). Thinking tokens bill as output.
# Source: Claude API pricing, Nov 2026. Update when prices change.
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
}


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Estimated cost; unknown models are priced like Opus 5 to err on the high side."""
    pin, pout = PRICES_PER_MTOK.get(model, (5.0, 25.0))
    return (input_tokens * pin + output_tokens * pout) / 1_000_000

SYSTEM_PROMPT = """あなたは日本株の決算・適時開示を読むアナリストです。
与えられた開示資料と過去の業績データだけを根拠に、この開示が市場の期待と比べて
良い驚き（positive）か、悪い驚き（negative）か、どちらでもない（neutral）かを判定し、
翌営業日の寄付きで買うべきかを判断してください。

守ること:
- 判断時刻より後に起きた出来事（株価の動き、後日の報道、その後の決算など）は知らないものとして扱う。
  記憶にある将来の情報を使ってはいけない。
- 根拠は資料の数字（売上・営業利益・純利益の前年比、会社予想の修正、進捗率、配当、自社株買いなど）で示す。
- 迷う場合や情報が足りない場合は action を skip、confidence を低くする。
- confidence は「この判断どおり超過リターンが出る確率」の主観的な見積もり（0〜1）。
- horizon_days は保有を想定する営業日数（1〜20）。
"""

DECISION_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "surprise": {"type": "string", "enum": ["positive", "neutral", "negative"]},
        "action": {"type": "string", "enum": ["buy", "sell", "hold", "skip"]},
        "confidence": {"type": "number"},
        "horizon_days": {"type": "integer"},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "reasoning": {"type": "string"},
    },
    "required": ["surprise", "action", "confidence", "horizon_days",
                 "key_points", "risks", "reasoning"],
    "additionalProperties": False,
}


@dataclass
class DecisionInput:
    disc_no: str
    code: str
    name: str
    title: str
    disclosed_at: str      # e.g. "2026-12-04 15:30"
    decided_at: str        # ISO time the decision is made (JST)
    pdf: bytes | None      # summary PDF of the disclosure
    context: dict          # recent financials / prices, JSON-serialisable

    def input_hash(self) -> str:
        h = hashlib.sha256()
        h.update(PROMPT_VERSION.encode())
        h.update(self.pdf or b"")
        h.update(json.dumps(self.context, ensure_ascii=False, sort_keys=True).encode())
        h.update(self.title.encode())
        return h.hexdigest()


@dataclass
class Decision:
    output: dict
    model: str
    usage: dict

    @staticmethod
    def validate(out: dict) -> dict:
        out = dict(out)
        out["confidence"] = min(max(float(out.get("confidence", 0.0)), 0.0), 1.0)
        out["horizon_days"] = min(max(int(out.get("horizon_days", 5)), 1), 20)
        if out.get("action") not in ("buy", "sell", "hold", "skip"):
            out["action"] = "skip"
        if out.get("surprise") not in ("positive", "neutral", "negative"):
            out["surprise"] = "neutral"
        return out


class Agent(Protocol):
    model: str

    def decide(self, inp: DecisionInput) -> Decision: ...


def _user_text(inp: DecisionInput) -> str:
    return (
        f"判断時刻: {inp.decided_at}（日本時間）\n"
        f"銘柄: {inp.code} {inp.name}\n"
        f"開示: {inp.title}（{inp.disclosed_at} 開示）\n\n"
        "参考データ（J-Quants から取得した、判断時刻までに公開済みの数値）:\n"
        f"{json.dumps(inp.context, ensure_ascii=False)}\n\n"
        "添付の開示資料を読み、指定の JSON 形式で判断を返してください。"
    )


class ClaudeAgent:
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium"):
        import anthropic

        self.client = anthropic.Anthropic()
        self.model = model
        self.effort = effort

    def decide(self, inp: DecisionInput) -> Decision:
        content: list[dict] = []
        if inp.pdf:
            content.append({
                "type": "document",
                "source": {
                    "type": "base64",
                    "media_type": "application/pdf",
                    "data": base64.standard_b64encode(inp.pdf).decode("ascii"),
                },
            })
        content.append({"type": "text", "text": _user_text(inp)})

        with self.client.beta.messages.stream(
            model=self.model,
            max_tokens=32000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": content}],
            thinking={"type": "adaptive"},
            output_config={
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": DECISION_SCHEMA},
            },
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            msg = stream.get_final_message()

        if msg.stop_reason == "refusal":
            out = {"surprise": "neutral", "action": "skip", "confidence": 0.0,
                   "horizon_days": 1, "key_points": [], "risks": [],
                   "reasoning": "model refused"}
        else:
            text = next(b.text for b in msg.content if b.type == "text")
            out = json.loads(text)
        u = msg.usage
        input_tokens = (u.input_tokens or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0) \
            + (getattr(u, "cache_read_input_tokens", 0) or 0)
        usage = {
            "input_tokens": input_tokens,
            "output_tokens": u.output_tokens,
            "stop_reason": msg.stop_reason,
            "cost_usd": round(estimate_cost_usd(msg.model, input_tokens, u.output_tokens), 6),
        }
        return Decision(output=Decision.validate(out), model=msg.model, usage=usage)


class StubAgent:
    """Deterministic agent for tests and dry runs: buys when the title says 上方修正."""

    model = "stub"

    def decide(self, inp: DecisionInput) -> Decision:
        positive = "上方修正" in inp.title or "増配" in inp.title
        out = {
            "surprise": "positive" if positive else "neutral",
            "action": "buy" if positive else "skip",
            "confidence": 0.8 if positive else 0.2,
            "horizon_days": 5,
            "key_points": [inp.title],
            "risks": [],
            "reasoning": "stub",
        }
        return Decision(output=Decision.validate(out), model=self.model, usage={"cost_usd": 0.0})


class UsageLimited(RuntimeError):
    """The subscription's usage limit was hit: stop deciding for now, retry later."""


NEWS_RULES = """
追加の手順（Web 検索あり）:
- 開示資料 disclosure.pdf を Read で読む。
- WebSearch / WebFetch で、この銘柄について判断時刻より前に出た報道・アナリスト予想・会社予想・
  市場コンセンサスを調べ、「市場が何を期待していたか」を把握する。検索は数回までに絞る。
- 公開日時が判断時刻より後の記事や、公開日時が分からない記事は使わない。
  特に、この開示を受けた株価の反応（ストップ高、急落、PTS など）を伝える記事は読んでも根拠にしない。
- 使った記事は sources に URL・タイトル・公開日時を記録する。
"""

SOURCES_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "title": {"type": "string"},
            "published_at": {"type": "string"},
        },
        "required": ["url", "title", "published_at"],
        "additionalProperties": False,
    },
}
CC_DECISION_SCHEMA: dict = {
    **DECISION_SCHEMA,
    "properties": {**DECISION_SCHEMA["properties"], "sources": SOURCES_SCHEMA},
    "required": [*DECISION_SCHEMA["required"], "sources"],
}

LIMIT_MARKERS = ("usage limit", "rate limit", "limit reached", "5-hour limit", "weekly limit")


class ClaudeCodeAgent:
    """Runs the local Claude Code CLI headless (`claude -p`) with the user's plan login.

    Tools are limited to Read (the disclosure PDF in a scratch folder) plus
    WebSearch/WebFetch. Each call runs in a fresh empty folder so no project
    CLAUDE.md, hooks or MCP servers are loaded.
    """

    def __init__(self, model: str = "opus", effort: str = "medium", claude_bin: str = "claude",
                 max_turns: int = 12, timeout_s: int = 900):
        self.model = model
        self.effort = effort
        self.claude_bin = shutil.which(claude_bin) or claude_bin
        self.max_turns = max_turns
        self.timeout_s = timeout_s

    def command(self, work: str) -> list[str]:
        return [
            self.claude_bin, "-p",
            "--model", self.model,
            "--output-format", "json",
            "--json-schema", json.dumps(CC_DECISION_SCHEMA, ensure_ascii=False),
            "--append-system-prompt-file", str(Path(work, "instructions.md")),
            "--permission-mode", "dontAsk",
            "--tools", "Read,WebSearch,WebFetch",
            "--allowedTools", "Read", "WebSearch", "WebFetch(domain:*)",
            "--strict-mcp-config",
            "--max-turns", str(self.max_turns),
        ]

    def decide(self, inp: DecisionInput) -> Decision:
        with tempfile.TemporaryDirectory(prefix="dpt-") as work:
            if inp.pdf:
                Path(work, "disclosure.pdf").write_bytes(inp.pdf)
            Path(work, "instructions.md").write_text(SYSTEM_PROMPT + NEWS_RULES, encoding="utf-8")
            prompt = _user_text(inp).replace("添付の開示資料", "disclosure.pdf の開示資料")
            env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}  # use the plan login
            proc = subprocess.run(
                self.command(work), input=prompt, capture_output=True, text=True,
                encoding="utf-8", cwd=work, env=env, timeout=self.timeout_s,
            )
        return self.parse(proc.returncode, proc.stdout, proc.stderr)

    def parse(self, returncode: int, stdout: str, stderr: str) -> Decision:
        try:
            res = json.loads(stdout)
        except json.JSONDecodeError:
            res = {}
        text = f"{res.get('result', '')} {stderr}".lower()
        if any(m in text for m in LIMIT_MARKERS):
            raise UsageLimited(text.strip()[:300])
        if returncode != 0 or res.get("is_error") or "structured_output" not in res:
            raise RuntimeError(f"claude -p failed (exit {returncode}): {(stderr or stdout)[:500]}")
        out = Decision.validate(res["structured_output"])
        usage = {
            "num_turns": res.get("num_turns"),
            "duration_ms": res.get("duration_ms"),
            "session_id": res.get("session_id"),
            "usage": res.get("usage"),
            # What the same tokens would cost on the API. Plan login does not bill this.
            "api_equiv_usd": res.get("total_cost_usd"),
            "cost_usd": 0.0,
        }
        model = next(iter(res.get("modelUsage") or {}), None) or self.model
        return Decision(output=out, model=f"claude-code:{model}", usage=usage)


def make_agent(mode: str, model: str, effort: str) -> Agent:
    if mode == "stub":
        return StubAgent()
    if mode == "claude-code":
        return ClaudeCodeAgent(model=model, effort=effort)
    return ClaudeAgent(model=model, effort=effort)
