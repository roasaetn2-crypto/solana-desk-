"""Read-only rows for the DualDex shell. No invented numbers.

A chip is shown only when the desk has the value and a rule to judge it.
Pulse, Discover and the candidate list all read data the scanner, PumpPortal
and the agent already hold.
"""
from __future__ import annotations

from config import CONFIRM, MEME, SCALP

from desk import pumpportal, strategy

GUIDE = [
    {"who": "scanner", "text": "How do I read TP1 and TP2?", "kind": "guide"},
    {"who": "risk", "text": "They're two exit levels.", "kind": "guide"},
    {"who": "scanner", "text": "How much closes at the first one?", "kind": "guide"},
    {"who": "risk", "text": "Look at the share of the position next to TP1.", "kind": "guide"},
]

PERSONAS = {
    "scanner": {"name": "Flux", "role": "Volume", "seat": "Scanner"},
    "risk": {"name": "Mira", "role": "Risk", "seat": "Risk"},
    "analyst": {"name": "Bolt", "role": "Sniper", "seat": "Analyst"},
    "brain": {"name": "Nia", "role": "Brain", "seat": "Brain"},
    "executor": {"name": "Kit", "role": "Executor", "seat": "Executor"},
    "cat": {"name": "Desk", "role": "Cat", "seat": "Mascot"},
}


def _f(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x != x:
        return None
    return x


def _usd(n):
    n = _f(n)
    if n is None:
        return None
    sign = "-" if n < 0 else ""
    a = abs(n)
    if a >= 1_000_000:
        return f"{sign}${a / 1_000_000:.1f}M"
    if a >= 1000:
        return f"{sign}${a / 1000:.1f}K"
    return f"{sign}${a:.0f}"


def _pct(n):
    n = _f(n)
    if n is None:
        return None
    return f"{n:.1f}%"


def _age(minutes=None, seconds=None):
    if seconds is not None:
        s = int(seconds)
        if s < 90:
            return f"{s}s"
        minutes = s / 60.0
    m = _f(minutes)
    if m is None:
        return None
    if m < 90:
        return f"{int(m)}m"
    if m < 60 * 36:
        return f"{m / 60:.0f}h"
    return f"{m / 1440:.0f}d"


def _chip(out, label, value, ok):
    if value is None or value == "" or ok is None:
        return
    out.append({"label": label, "value": str(value), "ok": bool(ok)})


def chips(token: dict, facts: dict | None = None, dev: dict | None = None,
          links: dict | None = None, ds: dict | None = None,
          profile: dict | None = None) -> list[dict]:
    """Pass/fail chips from real fields. Unsourced checks are left out."""
    t, f, d = token or {}, facts or {}, dev or {}
    p = profile or {}
    out: list[dict] = []
    mcap = _f(t.get("mcap_usd"))
    if mcap is not None and p.get("mc_min") is not None and p.get("mc_max") is not None:
        _chip(out, "Market cap", _usd(mcap), p["mc_min"] <= mcap <= p["mc_max"])
    liq = _f(t.get("liquidity_usd"))
    if liq is not None and p.get("liq_min") is not None:
        _chip(out, "Liquidity", _usd(liq), liq >= p["liq_min"])
    holders = f.get("holder_count")
    if holders is not None and MEME.get("min_holders"):
        # Only when the desk has a holder floor. The strategy presets do not
        # add a second one, so this uses the meme score's own minimum.
        try:
            h = int(holders)
        except (TypeError, ValueError):
            h = None
        if h is not None:
            _chip(out, "Holders", str(h), h >= int(MEME["min_holders"]))
    top = _f(f.get("top_10_pct"))
    if top is not None and p.get("top10_max") is not None:
        _chip(out, "Top 10", _pct(top * 100), top * 100 <= float(p["top10_max"]))
    dev_pct = _f(d.get("creator_hold_pct"))
    if dev_pct is not None and p.get("dev_max") is not None:
        _chip(out, "Dev", _pct(dev_pct * 100), dev_pct * 100 <= float(p["dev_max"]))
    sn = _f(d.get("sniper_pct"))
    if sn is not None and p.get("snipers_max") is not None:
        _chip(out, "Snipers", _pct(sn * 100), sn * 100 <= float(p["snipers_max"]))
    ins = _f(f.get("insider_rate") if f.get("insider_rate") is not None else d.get("insider_rate"))
    if ins is not None and p.get("insiders_max") is not None:
        shown = ins * 100 if ins <= 1 else ins
        _chip(out, "Insiders", _pct(shown), shown <= float(p["insiders_max"]))
    bun = _f(f.get("bundler_rate") if f.get("bundler_rate") is not None else d.get("bundler_rate"))
    if bun is not None and p.get("bundlers_max") is not None:
        shown = bun * 100 if bun <= 1 else bun
        _chip(out, "Bundlers", _pct(shown), shown <= float(p["bundlers_max"]))
    social = _social(links, ds, t)
    if social is not None:
        _chip(out, "Socials", "Yes" if social else "No", bool(social))
    age = _age(t.get("age_minutes"))
    if age:
        _chip(out, "Age", age, True)
    buys, sells = _buys_sells(t, f)
    if buys is not None and sells is not None and (buys + sells) > 0:
        ratio = buys / max(sells, 1e-9)
        share = buys / (buys + sells) * 100
        floor = _f((CONFIRM.get("min_buy_sell"))) or 1.2
        _chip(out, "Buy ratio 5m", f"{share:.0f}%", ratio >= floor or sells == 0)
    vol = _f(t.get("volume_m5"))
    vmin = _f(SCALP.get("min_volume_m5_usd"))
    if vol is not None and vmin is not None:
        _chip(out, "Volume 5m", _usd(vol), vol >= vmin)
    ch = _f(t.get("change_m5"))
    cap = _f(CONFIRM.get("max_run_5m"))
    if ch is not None and cap is not None:
        _chip(out, "Change 5m", f"{ch:+.0f}%", ch <= cap * 100)
    if p.get("not_rugged"):
        if d.get("hard_no"):
            _chip(out, "Not rugged", "No", False)
        elif d.get("legit") is True:
            _chip(out, "Not rugged", "OK", True)
    if p.get("freeze_revoked"):
        if d.get("freeze_renounced") is True or (
                "freeze_authority" in f and not f.get("freeze_authority")):
            _chip(out, "Freeze revoked", "Yes", True)
        elif d.get("freeze_renounced") is False or f.get("freeze_authority"):
            _chip(out, "Freeze revoked", "No", False)
    cc = (f.get("confirm") or {}).get("checks") or {}
    extra = (("trend", "Trend"), ("turnover", "Turnover"), ("knife", "Knife"))
    for key, label in extra:
        c = cc.get(key) or {}
        if c.get("ok") is True or c.get("ok") is False:
            _chip(out, label, "pass" if c["ok"] else "fail", c["ok"])
    return out


def _social(links, ds, token):
    """True/False when we looked, None when nobody reported socials."""
    if isinstance(links, dict) and any(links.get(k) for k in ("x", "telegram", "website")):
        return True
    if isinstance(ds, dict) and any(k in ds for k in ("has_x", "has_telegram", "has_website")):
        return bool(ds.get("has_x") or ds.get("has_telegram") or ds.get("has_website"))
    if isinstance(token, dict) and any(k in token for k in ("has_x", "has_telegram")):
        return bool(token.get("has_x") or token.get("has_telegram"))
    return None


def _buys_sells(token, facts):
    tx = (facts or {}).get("tx_m5") or {}
    b, s = tx.get("buys_m5"), tx.get("sells_m5")
    if b is None and s is None:
        b, s = token.get("buys_m5"), token.get("sells_m5")
    if b is None or s is None:
        return None, None
    try:
        return int(b), int(s)
    except (TypeError, ValueError):
        return None, None


def candidate_row(decision: dict, profile: dict) -> dict:
    t = decision.get("token") if isinstance(decision.get("token"), dict) else {}
    facts = decision.get("facts") if isinstance(decision.get("facts"), dict) else {}
    dev = decision.get("dev") if isinstance(decision.get("dev"), dict) else {}
    links = decision.get("links") if isinstance(decision.get("links"), dict) else {}
    ds = decision.get("dexscreener") if isinstance(decision.get("dexscreener"), dict) else {}
    row_chips = chips(t, facts, dev, links, ds, profile)
    sc = decision.get("scorecard") if isinstance(decision.get("scorecard"), dict) else {}
    th = decision.get("thesis") if isinstance(decision.get("thesis"), dict) else {}
    score = sc.get("total")
    if score is None and th.get("score") is not None:
        score = round(float(th["score"]) * 10)
    fails = sum(1 for c in row_chips if c["ok"] is False)
    return {
        "mint": decision.get("mint") or t.get("mint"),
        "symbol": decision.get("symbol") or t.get("symbol") or "",
        "title": t.get("title") or "",
        "icon": t.get("icon") or "",
        "mcap": _usd(t.get("mcap_usd")),
        "age": _age(t.get("age_minutes")),
        "score": score,
        "fails": fails,
        "chips": row_chips,
    }


def _window(token: dict, tf: str) -> dict:
    """Numbers for one Discover timeframe. Missing keys stay absent."""
    key = {"5m": "m5", "1h": "h1", "6h": "h6", "24h": "h24"}.get(tf, "h1")
    vol = token.get(f"volume_{key}")
    ch = token.get(f"change_{key}")
    if key == "h1":
        b, s = token.get("buys_h1"), token.get("sells_h1")
        tx = None
        if b is not None and s is not None:
            try:
                tx = int(b) + int(s)
            except (TypeError, ValueError):
                tx = None
    elif key == "m5":
        b, s = token.get("buys_m5"), token.get("sells_m5")
        tx = None
        if b is not None and s is not None:
            try:
                tx = int(b) + int(s)
            except (TypeError, ValueError):
                tx = None
    else:
        tx = None
    return {"volume": vol, "change": ch, "txns": tx}


def discover_row(token: dict, spark: list | None = None) -> dict:
    title = token.get("title") or ""
    if title and title.upper() == str(token.get("symbol") or "").upper():
        title = ""
    lane = strategy.lane_of(token)
    return {
        "mint": token.get("mint"),
        "symbol": token.get("symbol") or "",
        "title": title,
        "icon": token.get("icon") or "",
        "age": _age(token.get("age_minutes")),
        "age_minutes": token.get("age_minutes"),
        "dex": token.get("dex") or "",
        "lane": lane,
        "mcap_usd": token.get("mcap_usd"),
        "liquidity_usd": token.get("liquidity_usd"),
        "holders": token.get("holder_count"),
        "windows": {tf: _window(token, tf) for tf in ("5m", "1h", "6h", "24h")},
        "spark": spark or None,
        "socials": {
            "x": bool(token.get("has_x")),
            "telegram": bool(token.get("has_telegram")),
        } if ("has_x" in token or "has_telegram" in token) else None,
    }


def sparkline(mint: str) -> list | None:
    """Closes from ticks the desk already stored. No network."""
    if not mint:
        return None
    try:
        from desk import chart
        candles = chart.bucket_ticks(chart.ticks(mint), 60)
    except Exception:
        return None
    closes = [c.get("c") for c in candles if c.get("c")]
    if len(closes) < 2:
        return None
    return closes[-24:]


def pulse(tokens: list[dict]) -> dict:
    by = {t.get("mint"): t for t in tokens if t.get("mint")}
    board = pumpportal.pulse_board()
    for group in ("new", "stretch", "migrated"):
        for rec in board.get(group) or []:
            t = by.get(rec.get("mint")) or {}
            if t.get("dex") in strategy.MIGRATED_DEX:
                pumpportal.note_migrated(rec["mint"])
    board = pumpportal.pulse_board()
    for group in ("new", "stretch", "migrated"):
        rows = []
        for rec in board.get(group) or []:
            t = by.get(rec.get("mint")) or {}
            row = dict(rec)
            if not row.get("symbol") and t.get("symbol") and t.get("symbol") != "?":
                row["symbol"] = str(t["symbol"])[:16]
            for k in ("mcap_usd", "liquidity_usd", "volume_m5", "volume_h1", "price_usd"):
                if t.get(k) is not None:
                    row[k] = t[k]
            b, s = t.get("buys_h1"), t.get("sells_h1")
            if b is not None and s is not None:
                try:
                    row["buys"] = int(b)
                    row["sells"] = int(s)
                    row["tx"] = int(b) + int(s)
                except (TypeError, ValueError):
                    pass
            if t.get("holder_count") is not None:
                row["holders"] = t["holder_count"]
            rows.append(row)
        board[group] = rows
    return board


def chat(events: list[dict]) -> list[dict]:
    """Guide lines first (canned), then real events. Guide is tagged."""
    out = []
    for g in GUIDE:
        who = PERSONAS[g["who"]]
        out.append({**g, "name": who["name"], "role": who["role"], "seat": who["seat"],
                    "time": None})
    for ev in reversed(list(events or [])[:60]):
        line = _chat_line(ev)
        if line:
            out.append(line)
    return out[-80:]


def _who_for(ev: dict) -> str:
    kind = ev.get("kind") or ""
    msg = (ev.get("message") or "").lower()
    if ev.get("persona") in PERSONAS:
        return ev["persona"]
    if "moved to migrated" in msg:
        return "analyst"
    if kind in ("entry", "exit"):
        return "executor"
    if kind in ("reject", "warn") or "stop" in msg or "veto" in msg:
        return "risk"
    if kind == "brain":
        return "brain"
    if kind == "scan":
        return "scanner"
    return "cat"


def _chat_line(ev: dict) -> dict | None:
    msg = (ev.get("message") or "").strip()
    if not msg:
        return None
    # Skip the noisy per-cycle scan line. Real trades, vetoes and migrations stay.
    if ev.get("kind") == "scan":
        return None
    who = PERSONAS[_who_for(ev)]
    return {
        "who": _who_for(ev),
        "name": who["name"],
        "role": who["role"],
        "seat": who["seat"],
        "text": msg[:280],
        "time": ev.get("time"),
        "kind": ev.get("kind") or "info",
        "symbol": ev.get("symbol"),
        "mint": ev.get("mint"),
    }


def positions(rows: list[dict]) -> list[dict]:
    out = []
    for p in rows or []:
        out.append({
            "mint": p.get("mint"),
            "symbol": p.get("symbol"),
            "entry": p.get("entry"),
            "last": p.get("last"),
            "pnl_pct": p.get("pnl_pct"),
            "cost": p.get("cost"),
            "value": p.get("value"),
            "stage": p.get("stage"),
            "stop_price": p.get("stop_price"),
            "opened": p.get("opened"),
        })
    return out


def closed_rows(rows: list[dict], events: list[dict]) -> list[dict]:
    entry = {}
    for ev in events or []:
        if ev.get("kind") == "entry" and ev.get("mint") and ev.get("fill"):
            entry.setdefault(ev["mint"], ev.get("fill"))
    out = []
    for c in rows or []:
        reason = c.get("reason") or ""
        out.append({
            "mint": c.get("mint"),
            "symbol": c.get("symbol"),
            "pnl_usd": c.get("pnl_usd"),
            "reason": reason,
            "entry": entry.get(c.get("mint")),
            "closed": c.get("closed"),
            "tp": "TP" in reason.upper(),
            "sl": "stop" in reason.lower(),
        })
    return out
