"""Static HTML report: equity curve, positions, recent decisions and their outcomes."""

from __future__ import annotations

import html
import json
from datetime import date
from pathlib import Path

from .db import DB
from .market import bar_close, bar_open
from .portfolio import replay


def _decision_outcomes(db: DB, horizons=(1, 5, 20)) -> list[dict]:
    """Raw return from the next open after the decision to the close N trading days later.

    Uses only bars already cached in SQLite. Every decision is scored, including
    skipped ones, so the judgement itself can be evaluated, not just the trades.
    """
    dates = [r["date"] for r in db.conn.execute("SELECT DISTINCT date FROM daily_bars ORDER BY date")]
    out = []
    for e in db.entries("decision"):
        p = e["payload"]
        decided = p["decided_at"][:10]
        later = [d for d in dates if d > decided]
        row = {"decided_at": p["decided_at"], "code": p["code"], "title": p.get("title", ""),
               "surprise": p["output"]["surprise"], "action": p["output"]["action"],
               "confidence": p["output"]["confidence"],
               "cost_usd": p.get("usage", {}).get("cost_usd")}
        entry = None
        if later:
            b = _bar(db, later[0], p["code"])
            entry = bar_open(b) if b else None
        for h in horizons:
            ret = None
            if entry and len(later) >= h:
                b = _bar(db, later[h - 1], p["code"])
                c = bar_close(b) if b else None
                ret = (c / entry - 1) if c else None
            row[f"r{h}"] = ret
        out.append(row)
    return out


def _bar(db: DB, d: str, code: str) -> dict | None:
    r = db.conn.execute("SELECT raw FROM daily_bars WHERE date=? AND code=?", (d, code)).fetchone()
    return json.loads(r["raw"]) if r else None


def _pct(x) -> str:
    return "" if x is None else f"{x * 100:+.1f}%"


def _svg_curve(points: list[tuple[str, float]], w=720, h=200) -> str:
    if len(points) < 2:
        return "<p>評価額の推移は、2営業日分たまると表示されます。</p>"
    vals = [v for _, v in points]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    xy = [(20 + i * (w - 40) / (len(points) - 1), h - 20 - (v - lo) / span * (h - 40))
          for i, (_, v) in enumerate(points)]
    path = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(xy))
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="評価額の推移">'
            f'<path d="{path}" fill="none" stroke="#2563eb" stroke-width="2"/>'
            f'<text x="20" y="14" font-size="12">{hi:,.0f}円</text>'
            f'<text x="20" y="{h - 4}" font-size="12">{lo:,.0f}円 ({points[0][0]}〜{points[-1][0]})</text>'
            "</svg>")


def render(db: DB, initial_cash: float, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    curve = [(r["date"], r["equity"]) for r in
             db.conn.execute("SELECT date, equity FROM equity_curve ORDER BY date")]
    pf = replay(db, initial_cash)
    outcomes = _decision_outcomes(db)
    ok, n, head = db.verify_ledger()
    spend = {}
    for o in outcomes:
        spend[o["decided_at"][:7]] = spend.get(o["decided_at"][:7], 0) + (o["cost_usd"] or 0)

    def hit_rate(h: int) -> str:
        scored = [o for o in outcomes if o[f"r{h}"] is not None and o["surprise"] != "neutral"]
        if not scored:
            return "–"
        hits = sum((o[f"r{h}"] > 0) == (o["surprise"] == "positive") for o in scored)
        return f"{hits}/{len(scored)} ({hits / len(scored):.0%})"

    esc = html.escape
    rows_pos = "".join(
        f"<tr><td>{esc(c)}</td><td>{p.qty:,}</td><td>{p.cost / p.qty:,.1f}</td><td>{esc(p.entry_date)}</td>"
        f"<td>{p.horizon_days}</td></tr>" for c, p in sorted(pf.positions.items()))
    rows_dec = "".join(
        f"<tr><td>{esc(o['decided_at'][:16])}</td><td>{esc(o['code'])}</td><td>{esc(o['title'][:40])}</td>"
        f"<td>{o['surprise']}</td><td>{o['action']}</td><td>{o['confidence']:.2f}</td>"
        f"<td>{_pct(o['r1'])}</td><td>{_pct(o['r5'])}</td><td>{_pct(o['r20'])}</td></tr>"
        for o in reversed(outcomes[-100:]))
    rows_spend = "".join(f"<tr><td>{m}</td><td>${v:,.2f}</td></tr>" for m, v in sorted(spend.items()))
    equity = curve[-1][1] if curve else initial_cash

    page = f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ペーパートレード成績</title>
<style>body{{font-family:system-ui,sans-serif;max-width:960px;margin:24px auto;padding:0 16px;color:#111}}
table{{border-collapse:collapse;width:100%;font-size:13px;margin-bottom:24px}}
td,th{{border-bottom:1px solid #ddd;padding:4px 6px;text-align:left}}
.kpi{{display:flex;gap:24px;flex-wrap:wrap}} .kpi div{{min-width:140px}} .kpi b{{font-size:20px;display:block}}</style>
</head><body>
<h1>ペーパートレード成績</h1>
<p>更新: {date.today().isoformat()} ・ 台帳 {n} 件 {'(改ざんなし)' if ok else '(検証エラー: ' + esc(head) + ')'} ・ 最終ハッシュ <code>{esc(head[:16]) if ok else ''}</code></p>
<div class="kpi">
<div>評価額<b>{equity:,.0f}円</b></div>
<div>損益率<b>{(equity / initial_cash - 1) * 100:+.2f}%</b></div>
<div>現金<b>{pf.cash:,.0f}円</b></div>
<div>保有銘柄<b>{len(pf.positions)}</b></div>
</div>
<h2>評価額の推移</h2>{_svg_curve(curve)}
<h2>判断の的中率（驚きの向きと翌日以降の値動きが一致した割合）</h2>
<p>1日後 {hit_rate(1)} ・ 5日後 {hit_rate(5)} ・ 20日後 {hit_rate(20)}（TOPIX比ではなく生の値動き）</p>
<h2>保有銘柄</h2><table><tr><th>コード</th><th>株数</th><th>平均取得単価</th><th>取得日</th><th>想定保有日数</th></tr>{rows_pos}</table>
<h2>直近の判断（最大100件）</h2>
<table><tr><th>判断時刻</th><th>コード</th><th>開示</th><th>驚き</th><th>行動</th><th>確信度</th><th>1日</th><th>5日</th><th>20日</th></tr>{rows_dec}</table>
<h2>LLM費用（推定）</h2><table><tr><th>月</th><th>費用</th></tr>{rows_spend}</table>
</body></html>"""
    path = out_dir / "index.html"
    path.write_text(page, encoding="utf-8")
    return path
