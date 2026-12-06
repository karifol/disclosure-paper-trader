"""Minimal J-Quants API v2 client (auth: `x-api-key` header).

Endpoints used (https://jpx-jquants.com/ja/spec/):
  GET /td/list               TDnet disclosure index (TDnet add-on), cursor-based increments
  GET /td/files              presigned URLs for a disclosure's PDFs/XBRL (valid 15 minutes)
  GET /equities/bars/daily   daily OHLC; `UL`/`LL` flag stop-high/stop-low days
  GET /equities/master       listed issues (market segment etc.)
  GET /markets/calendar      trading calendar (`HolDiv`)
  GET /fins/summary          financial statement summaries
"""

from __future__ import annotations

import time
from typing import Any, Protocol

import httpx


class JQuantsError(RuntimeError):
    pass


class MarketData(Protocol):
    """The subset of J-Quants the trader needs. Tests substitute a fake."""

    def td_list(self, date: str, cursor: str | None) -> tuple[list[dict], str | None]: ...
    def td_files(self, disc_no: str, docs: str = "s") -> dict | None: ...
    def download(self, url: str) -> bytes: ...
    def daily_bars(self, *, date: str | None = None, code: str | None = None,
                   from_: str | None = None, to: str | None = None) -> list[dict]: ...
    def master(self, date: str | None = None, code: str | None = None) -> list[dict]: ...
    def calendar(self, from_: str, to: str) -> list[dict]: ...
    def fins_summary(self, code: str) -> list[dict]: ...


class JQuants:
    def __init__(self, api_key: str, base_url: str = "https://api.jquants.com/v2",
                 timeout: float = 30.0, max_retries: int = 3):
        if not api_key:
            raise JQuantsError("JQUANTS_API_KEY is not set")
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.http = httpx.Client(timeout=timeout, headers={"x-api-key": api_key})

    def _get(self, path: str, params: dict[str, Any]) -> dict:
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(self.max_retries + 1):
            r = self.http.get(f"{self.base_url}{path}", params=params)
            if r.status_code == 429 and attempt < self.max_retries:
                # No Retry-After header; the spec suggests waiting at least a minute.
                time.sleep(70)
                continue
            if r.status_code >= 500 and attempt < self.max_retries:
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise JQuantsError(f"GET {path} -> {r.status_code}: {r.text[:300]}")
            return r.json()
        raise JQuantsError(f"GET {path}: retries exhausted")

    def _paged(self, path: str, params: dict[str, Any]) -> list[dict]:
        out: list[dict] = []
        key = None
        while True:
            body = self._get(path, {**params, "pagination_key": key})
            out.extend(body.get("data") or [])
            key = body.get("pagination_key")
            if not key:
                return out

    # ---- TDnet ----
    def td_list(self, date: str, cursor: str | None) -> tuple[list[dict], str | None]:
        """Disclosures for `date` newer than `cursor`. Returns (records, next_cursor)."""
        out: list[dict] = []
        key = None
        next_cursor = cursor
        while True:
            params: dict[str, Any] = {"date": date}
            if key:
                params["pagination_key"] = key
            elif cursor:
                params["cursor"] = cursor
            body = self._get("/td/list", params)
            out.extend(body.get("data") or [])
            next_cursor = body.get("cursor") or next_cursor
            key = body.get("pagination_key")
            if not key:
                return out, next_cursor

    def td_files(self, disc_no: str, docs: str = "s") -> dict | None:
        body = self._get("/td/files", {"discNo": disc_no, "docs": docs})
        return body.get("files")

    def download(self, url: str) -> bytes:
        r = httpx.get(url, timeout=60.0, follow_redirects=True)
        r.raise_for_status()
        return r.content

    # ---- market data ----
    def daily_bars(self, *, date: str | None = None, code: str | None = None,
                   from_: str | None = None, to: str | None = None) -> list[dict]:
        return self._paged("/equities/bars/daily",
                           {"date": date, "code": code, "from": from_, "to": to})

    def master(self, date: str | None = None, code: str | None = None) -> list[dict]:
        return self._paged("/equities/master", {"date": date, "code": code})

    def calendar(self, from_: str, to: str) -> list[dict]:
        return self._paged("/markets/calendar", {"from": from_, "to": to})

    def fins_summary(self, code: str) -> list[dict]:
        return self._paged("/fins/summary", {"code": code})
