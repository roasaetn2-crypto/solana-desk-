"""DualDex strategy profile. Paper and live stay in separate files.

The paper loop reads the paper profile and places paper orders from it.
The live profile is stored for the Trade screen only: the agent never sends
a live order from it. A live buy is an unsigned swap the owner's wallet signs.
"""
from __future__ import annotations

import json
import os
import threading
import time

from desk.ops import data_file

FILE = "dex_strategy.json"
FLAT_SOL = 0.001          # the card's priority fee, per swap
PCT = 0.009               # 0.9% of notional, per swap. Impact is not in the card.
SCANS = ("new", "final", "migrated")
MIGRATED_DEX = {"pumpswap", "raydium", "raydium-clmm", "raydium-cp", "raydium-cpmm"}

# Safety percents the desk already uses (snipers / insiders / bundlers). The
# screenshots name Top10 and dev per preset and leave the rest on one line.
_SAFETY = {"snipers_max": 20.0, "insiders_max": 20.0, "bundlers_max": 25.0,
           "freeze_revoked": True, "not_rugged": True,
           "budget_sol": 5.0, "day_loss_pct": 20.0, "ask": False}

PRESETS = {
    "early": {
        "id": "early", "label": "Early", "scans": ["new"],
        "size_sol": 0.1, "max_positions": 5,
        "tp1_pct": 60.0, "tp1_sell_pct": 50.0, "tp2_pct": 160.0,
        "sl_pct": 25.0, "trail_pct": 22.0, "hold_min": 8.0,
        "min_score": 60.0, "cooldown_s": 8.0,
        "mc_min": 5500.0, "mc_max": 45000.0, "liq_min": 6000.0,
        "top10_max": 38.0, "dev_max": 9.0,
    },
    "final": {
        "id": "final", "label": "Final stretch", "scans": ["final"],
        "size_sol": 0.25, "max_positions": 4,
        "tp1_pct": 35.0, "tp1_sell_pct": 50.0, "tp2_pct": 90.0,
        "sl_pct": 16.0, "trail_pct": 14.0, "hold_min": 20.0,
        "min_score": 62.0, "cooldown_s": 15.0,
        "mc_min": 37500.0, "mc_max": 74300.0, "liq_min": 15000.0,
        "top10_max": 30.0, "dev_max": 6.0,
    },
    "migration": {
        "id": "migration", "label": "Migration", "scans": ["migrated"],
        "size_sol": 0.5, "max_positions": 4,
        "tp1_pct": 25.0, "tp1_sell_pct": 50.0, "tp2_pct": 70.0,
        "sl_pct": 12.0, "trail_pct": 10.0, "hold_min": 45.0,
        "min_score": 64.0, "cooldown_s": 20.0,
        "mc_min": 75000.0, "mc_max": 2_500_000.0, "liq_min": 25000.0,
        "top10_max": 28.0, "dev_max": 5.0,
    },
    "balanced": {
        "id": "balanced", "label": "Balanced", "scans": ["final", "migrated"],
        "size_sol": 0.25, "max_positions": 4,
        "tp1_pct": 35.0, "tp1_sell_pct": 50.0, "tp2_pct": 100.0,
        "sl_pct": 18.0, "trail_pct": 15.0, "hold_min": 20.0,
        "min_score": 62.0, "cooldown_s": 15.0,
        "mc_min": 30000.0, "mc_max": 3_000_000.0, "liq_min": 15000.0,
        "top10_max": 32.0, "dev_max": 6.0,
    },
}

_lock = threading.Lock()
_last_paper_entry = 0.0
_lanes: dict[str, str] = {}
_pending: list[dict] = []


def _num(v, lo, hi, default):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x:
        return default
    return max(lo, min(hi, x))


def _scans(raw, default):
    if not isinstance(raw, (list, tuple)):
        return list(default)
    out = []
    for s in raw:
        if s in SCANS and s not in out:
            out.append(s)
    return out or list(default)


def normalize(raw: dict | None, fallback: str = "balanced") -> dict:
    base = dict(PRESETS.get(fallback) or PRESETS["balanced"])
    base.update(_SAFETY)
    src = raw if isinstance(raw, dict) else {}
    pid = src.get("id") if src.get("id") in PRESETS else base["id"]
    # A preset id fills every field, then explicit keys override it.
    if src.get("id") in PRESETS and not src.get("custom"):
        base = dict(PRESETS[src["id"]])
        base.update(_SAFETY)
    out = dict(base)
    out["id"] = pid
    out["label"] = str(src.get("label") or out["label"])[:32]
    out["scans"] = _scans(src.get("scans"), out["scans"])
    out["custom"] = bool(src.get("custom"))
    for key, lo, hi in (
        ("size_sol", 0.01, 5),
        ("max_positions", 1, 10),
        ("tp1_pct", 1, 500),
        ("tp1_sell_pct", 1, 100),
        ("tp2_pct", 1, 1000),
        ("sl_pct", 1, 90),
        ("trail_pct", 1, 90),
        ("hold_min", 1, 1440),
        ("min_score", 0, 100),
        ("cooldown_s", 0, 3600),
        ("mc_min", 0, 1e12),
        ("mc_max", 0, 1e12),
        ("liq_min", 0, 1e12),
        ("top10_max", 1, 100),
        ("dev_max", 0, 100),
        ("snipers_max", 0, 100),
        ("insiders_max", 0, 100),
        ("bundlers_max", 0, 100),
        ("budget_sol", 0.1, 100),
        ("day_loss_pct", 1, 100),
    ):
        if key in src:
            out[key] = _num(src[key], lo, hi, out[key])
        else:
            out[key] = _num(out[key], lo, hi, out[key])
    if "ask" in src:
        out["ask"] = bool(src["ask"])
    out["freeze_revoked"] = bool(src.get("freeze_revoked", out.get("freeze_revoked", True)))
    out["not_rugged"] = bool(src.get("not_rugged", out.get("not_rugged", True)))
    if out["mc_max"] < out["mc_min"]:
        out["mc_max"] = out["mc_min"]
    return out


def preset(name: str) -> dict:
    return normalize({"id": name})


def _blank() -> dict:
    return {"paper": preset("balanced"), "live": preset("balanced")}


def load() -> dict:
    p = data_file(FILE)
    try:
        raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return {
        "paper": normalize(raw.get("paper") or {"id": "balanced"}),
        "live": normalize(raw.get("live") or {"id": "balanced"}),
    }


def save_book(book: str, raw: dict) -> dict:
    """Persist one book. Live settings never touch the paper profile."""
    book = "live" if book == "live" else "paper"
    cur = load()
    cur[book] = normalize(raw)
    cur[book]["saved_at"] = time.time()
    blob = {"paper": cur["paper"], "live": cur["live"]}
    p = data_file(FILE)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(blob, indent=1), encoding="utf-8")
    except Exception as e:
        print(f"[desk] strategy: write failed ({type(e).__name__})", flush=True)
    return cur[book]


def paper() -> dict:
    return load()["paper"]


def live() -> dict:
    return load()["live"]


def armed() -> bool:
    """The paper loop uses the profile. Tests leave this off (DESK_OFFLINE)."""
    if os.environ.get("DESK_OFFLINE") == "1" and os.environ.get("DEX_STRATEGY") != "1":
        return False
    return True


def warnings(p: dict) -> list[str]:
    w = []
    if p["tp1_pct"] >= p["tp2_pct"]:
        w.append("TP1 is at or above TP2")
    if p["max_positions"] * p["size_sol"] > p["budget_sol"] + 1e-9:
        w.append("max positions × size is over the budget")
    if p["tp1_sell_pct"] <= 0 or p["tp1_sell_pct"] > 100:
        w.append("sell at TP1 must be between 1 and 100")
    if p["mc_min"] > p["mc_max"]:
        w.append("market cap range is backwards")
    if p["size_sol"] <= 0:
        w.append("size per entry is empty")
    return w


def _fee(notional: float) -> float:
    return FLAT_SOL + max(0.0, notional) * PCT


def summary(p: dict, sol_usd: float) -> dict:
    """The Strategy card. Dollars need a real SOL price; the SOL lines do not."""
    size = float(p["size_sol"])
    sell = float(p["tp1_sell_pct"]) / 100.0
    half = size * sell
    rest = size - half
    tp1 = float(p["tp1_pct"]) / 100.0
    tp2 = float(p["tp2_pct"]) / 100.0
    sl = float(p["sl_pct"]) / 100.0
    buy_fee = _fee(size)
    win_gross = half * tp1 + rest * tp2
    win_fees = buy_fee + _fee(half * (1 + tp1)) + _fee(rest * (1 + tp2))
    win = win_gross - win_fees
    loss = size * sl + buy_fee + _fee(size * (1 - sl))
    rt = 2 * _fee(size)
    day = float(p["budget_sol"]) * float(p["day_loss_pct"]) / 100.0
    rr = (win / loss) if loss > 0 else None
    be = (loss / (loss + win)) if loss > 0 and win > 0 else None
    stops = (day / loss) if loss > 0 else None
    sol = float(sol_usd) if sol_usd and sol_usd > 0 else None

    def usd(sol_amt):
        if sol is None or sol_amt is None:
            return None
        return round(sol_amt * sol, 2)

    return {
        "sol_usd": None if sol is None else round(sol, 2),
        "per_entry_sol": round(size + FLAT_SOL, 4),
        "per_entry_usd": usd(size + FLAT_SOL),
        "loss_sol": round(loss, 4),
        "loss_usd": usd(loss),
        "win_sol": round(win, 4),
        "win_usd": usd(win),
        "rr": None if rr is None else round(rr, 2),
        "breakeven_pct": None if be is None else round(be * 100),
        "fees_sol": round(rt, 4),
        "fees_pct": round(rt / size * 100, 1) if size else None,
        "day_limit_sol": round(day, 4),
        "stop_losses": None if stops is None else int(round(stops)),
        "tp1_leg_sol": round(half * tp1 - FLAT_SOL, 4),
        "tp1_out_sol": round(half, 4),
        "tp2_leg_sol": round(rest * tp2 - FLAT_SOL, 4),
        "sl_hint_sol": round(loss, 4),
        "trail_floor_pct": round(float(p["tp1_pct"]) - float(p["trail_pct"]), 1),
        "open_sol_max": round(float(p["max_positions"]) * size, 4),
        "size_usd": usd(size),
        "consistent": not warnings(p),
        "warnings": warnings(p),
        "fee_note": "P1 fees 0.001 SOL/tx + 0.9% · impact not included",
    }


def exit_profile(p: dict) -> dict:
    """Exit ladder stamped on a paper position. Multipliers, not percents."""
    hold = float(p["hold_min"])
    return {
        "dex_strategy": True,
        "stop_pct": float(p["sl_pct"]) / 100.0,
        "tp1_at": 1.0 + float(p["tp1_pct"]) / 100.0,
        "tp1_frac": float(p["tp1_sell_pct"]) / 100.0,
        "tp2_at": 1.0 + float(p["tp2_pct"]) / 100.0,
        "tp2_frac": 1.0,
        "trail_pct": float(p["trail_pct"]) / 100.0,
        "max_hold_minutes": hold,
        "timeout_minutes": hold * 10,
        "timeout_min_gain": 0.0,
        "timeout_hours": hold / 60.0,
        "max_hold_hours": hold / 60.0,
    }


def lane_of(token: dict, bonding_pct: float | None = None, migrated: bool = False) -> str | None:
    dex = str((token or {}).get("dex") or "").lower()
    if migrated or dex in MIGRATED_DEX:
        return "migrated"
    if bonding_pct is not None and bonding_pct >= 70:
        return "final"
    if dex in ("pump-fun", "pumpfun", "pump.fun") or (token or {}).get("source") == "pumpportal":
        return "new"
    return None


def watch_lane(mint: str, lane: str | None) -> str | None:
    """Remember the lane. Return 'migrated' the first time a coin arrives there."""
    if not mint or not lane:
        return None
    with _lock:
        prev = _lanes.get(mint)
        _lanes[mint] = lane
        if len(_lanes) > 4000:
            for k in list(_lanes)[:1000]:
                _lanes.pop(k, None)
    if lane == "migrated" and prev in ("new", "final"):
        return "migrated"
    return None


def market_ok(p: dict, token: dict) -> bool:
    mcap = token.get("mcap_usd")
    liq = token.get("liquidity_usd")
    if mcap is None or liq is None:
        return False
    return p["mc_min"] <= float(mcap) <= p["mc_max"] and float(liq) >= p["liq_min"]


def admit(p: dict, *, token: dict, facts: dict, dev: dict, score, lane: str | None,
          now: float, last_entry: float, open_positions: int, open_cost_usd: float,
          sol_usd: float, day_pnl: float, chips: list[dict], picked: bool = False) -> dict:
    """Whether this paper candidate may be bought under the profile.

    `picked` is a tap on a specific coin. The scan pills still bound the loop.
    """
    if not picked and lane not in p["scans"]:
        return {"ok": False, "reason": "scan source"}
    if not market_ok(p, token):
        return {"ok": False, "reason": "outside market filters"}
    red = [c for c in chips if c.get("ok") is False]
    if red:
        return {"ok": False, "reason": "checks failed: " + ", ".join(c["label"] for c in red[:4])}
    if not chips:
        return {"ok": False, "reason": "no checks to pass"}
    if score is None:
        return {"ok": False, "reason": "no score"}
    if float(score) < float(p["min_score"]):
        return {"ok": False, "reason": f"score {score} below {p['min_score']:g}"}
    if p.get("ask"):
        return {"ok": False, "reason": "ask before entry", "ask": True}
    if open_positions >= int(p["max_positions"]):
        return {"ok": False, "reason": "max positions"}
    if last_entry and now - last_entry < float(p["cooldown_s"]):
        return {"ok": False, "reason": "cooldown"}
    sol = float(sol_usd or 0)
    if sol <= 0:
        return {"ok": False, "reason": "no SOL price"}
    budget = float(p["budget_sol"]) * sol
    if day_pnl <= -budget * float(p["day_loss_pct"]) / 100.0:
        return {"ok": False, "reason": "day loss limit"}
    ticket = round(float(p["size_sol"]) * sol, 2)
    if open_cost_usd + ticket > budget + 0.01:
        return {"ok": False, "reason": "over budget"}
    # Safety that is present on the coin. Missing fields are not a pass and not a fail.
    top = (facts or {}).get("top_10_pct")
    if top is not None and float(top) > float(p["top10_max"]) / 100.0:
        return {"ok": False, "reason": "top 10 over the cap"}
    dev_pct = (dev or {}).get("creator_hold_pct")
    if dev_pct is not None and float(dev_pct) > float(p["dev_max"]) / 100.0:
        return {"ok": False, "reason": "dev over the cap"}
    sn = (dev or {}).get("sniper_pct")
    if sn is not None and float(sn) > float(p["snipers_max"]) / 100.0:
        return {"ok": False, "reason": "snipers over the cap"}
    if p.get("not_rugged") and (dev or {}).get("hard_no"):
        return {"ok": False, "reason": "rugged"}
    if p.get("freeze_revoked"):
        if (dev or {}).get("freeze_renounced") is False:
            return {"ok": False, "reason": "freeze still live"}
        if "freeze_authority" in (facts or {}) and (facts or {}).get("freeze_authority"):
            return {"ok": False, "reason": "freeze still live"}
    return {"ok": True, "reason": "checks passed", "ticket_usd": ticket}


def size_for_fill(p: dict, *, score_0_to_10, open_positions: int, now: float,
                  last_entry: float, cash: float, sol_usd: float, floor: float
                  ) -> tuple[bool, float, str]:
    """Turn a desk-approved paper setup into the strategy's ticket.

    The analyst score is 0-10. The profile's minimum is 0-100, so a 7 is 70.
    The SOL size is capped by the cash on the paper book. Live is not handled
    here.
    """
    if p.get("ask"):
        return False, 0.0, "ask before entry"
    score = (float(score_0_to_10) if score_0_to_10 is not None else 0.0) * 10.0
    if score < float(p["min_score"]):
        return False, 0.0, f"score {score:.0f} below {float(p['min_score']):g}"
    if int(open_positions) >= int(p["max_positions"]):
        return False, 0.0, "max positions"
    if last_entry and now - float(last_entry) < float(p["cooldown_s"]):
        return False, 0.0, "cooldown"
    sol = float(sol_usd or 0)
    if sol <= 0:
        return False, 0.0, "no SOL price"
    want = round(float(p["size_sol"]) * sol, 2)
    sized = min(want, round(float(cash) * 0.9, 2))
    if sized < float(floor):
        return False, 0.0, f"paper cash ${float(cash):.2f} cannot cover the ${float(floor):.2f} floor"
    return True, sized, "strategy size"


def mark_entry(now: float | None = None) -> None:
    global _last_paper_entry
    _last_paper_entry = now if now is not None else time.time()


def last_entry() -> float:
    return _last_paper_entry


def set_pending(rows: list[dict]) -> None:
    global _pending
    with _lock:
        _pending = list(rows)[:8]


def pending() -> list[dict]:
    with _lock:
        return list(_pending)
