"""Settings, read from environment variables (see deploy/env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(_env("DPT_DATA_DIR", "./data")))
    jquants_api_key: str = field(default_factory=lambda: _env("JQUANTS_API_KEY", ""))
    jquants_base_url: str = field(
        default_factory=lambda: _env("JQUANTS_BASE_URL", "https://api.jquants.com/v2")
    )
    # LLM
    model: str = field(default_factory=lambda: _env("DPT_MODEL", "claude-opus-5-5"))
    effort: str = field(default_factory=lambda: _env("DPT_EFFORT", "medium"))
    agent_mode: str = field(default_factory=lambda: _env("DPT_AGENT", "claude"))  # claude (API) | claude-code (claude -p) | stub
    # Stop making decisions for the rest of the calendar month once estimated
    # LLM spend reaches this (USD). Max-plan API credits are $100/month.
    monthly_budget_usd: float = field(
        default_factory=lambda: float(_env("DPT_MONTHLY_BUDGET_USD", "95"))
    )
    # Universe / disclosure filter
    market_filter: str = field(default_factory=lambda: _env("DPT_MARKET", "プライム"))
    title_pattern: str = field(
        default_factory=lambda: _env("DPT_TITLE_PATTERN", r"決算短信|業績予想.*修正")
    )
    # Portfolio rules
    initial_cash: int = field(default_factory=lambda: int(_env("DPT_INITIAL_CASH", "10000000")))
    max_position_pct: float = field(
        default_factory=lambda: float(_env("DPT_MAX_POSITION_PCT", "0.10"))
    )
    max_positions: int = field(default_factory=lambda: int(_env("DPT_MAX_POSITIONS", "20")))
    min_confidence: float = field(default_factory=lambda: float(_env("DPT_MIN_CONFIDENCE", "0.5")))
    max_volume_participation: float = field(
        default_factory=lambda: float(_env("DPT_MAX_VOLUME_PCT", "0.01"))
    )
    lot_size: int = 100
    commission_yen: int = field(default_factory=lambda: int(_env("DPT_COMMISSION_YEN", "0")))
    # Decisions made before this JST time go to that day's opening auction.
    order_cutoff: str = field(default_factory=lambda: _env("DPT_ORDER_CUTOFF", "08:00"))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "dpt.sqlite3"

    @property
    def pdf_dir(self) -> Path:
        return self.data_dir / "pdf"


def load() -> Settings:
    s = Settings()
    s.data_dir.mkdir(parents=True, exist_ok=True)
    s.pdf_dir.mkdir(parents=True, exist_ok=True)
    return s
