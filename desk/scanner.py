"""Seat 1: the scanner. Pulls fresh Solana pools and kills everything a comparison can kill.

GeckoTerminal is free and needs no key, but the public cap is about 30 calls
a minute (we stay at <= 10, and only 1-2 calls per cycle). DexScreener is the
second source. Endpoints are rotated, cached, and cooled on 429 so a cycle
never sleeps on a rate limit. A rolling mint-keyed pool keeps candidates
alive when one source is cooling.

Jupiter's free, keyless token API (tokens/v2) is the third host. It serves
two jobs: a rotated discovery list (top trending / top traded, 1h), and
hydrating the mints the PumpPortal websocket saw launch (one batched search
call, up to 100 mints). Rows from that second job carry source="pumpportal".
Render's shared outbound IP gets 429s from GeckoTerminal and DexScreener for
hours at a time, so these two keep the candidate pool filled. Every host has
its own token bucket and its own jittered 429 cooldown.
"""
from __future__ import annotations

import logging
import random
import re
import time
from collections import OrderedDict
from datetime import datetime

import requests

from collections import Counter

from config import ESTABLISHED, SCALP, SCAN, SCAN_FETCH, SWING

log = logging.getLogger("desk.scanner")

GT = "https://api.geckoterminal.com/api/v2"
DS = "https://api.dexscreener.com"
DEX = "https://api.dexscreener.com/latest/dex/tokens"
DS_TOKENS_V1 = "https://api.dexscreener.com/tokens/v1/solana"
# Jupiter tokens v2: free, no key. lite-api first; api.jup.ag if lite-api is retired.
JUP_BASES = ("https://lite-api.jup.ag/tokens/v2", "https://api.jup.ag/tokens/v2")
_jup_base = [0]
SOURCES = ("geckoterminal", "dexscreener", "jupiter", "pumpportal")
# Which HTTP host a source's calls go to (pumpportal rows are hydrated through Jupiter).
_SOURCE_HOST = {"geckoterminal": "geckoterminal", "dexscreener": "dexscreener",
                "jupiter": "jupiter", "pumpportal": "jupiter"}
# Same-mint precedence inside the pool TTL: a higher number is not replaced by a lower one.
_RANK = {"geckoterminal": 3, "dexscreener": 2, "jupiter": 1, "pumpportal": 1}
HEADERS = {
    "Accept": "application/json",
    "User-Agent": "solana-trading-desk/1.1 (paper-scanner; +https://github.com/roasaetn2-crypto/solana-desk-)",
}

# Base mints we never treat as a tradable pool (the quote side of a pair).
_QUOTE_MINTS = {
    "So11111111111111111111111111111111111111112",  # wrapped SOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "USD1ttGY1N17mxyTXcFmcrzJJPDZX1apYe0NAKwrpump",  # USD1 (sometimes)
}

# DexScreener dexId -> the names GeckoTerminal / SCAN["pump_dexes"] use.
_DEX_ALIAS = {
    "pumpfun": "pump-fun",
    "pump-fun": "pump-fun",
    "pumpswap": "pumpswap",
}

# Fetch outcome of the last new_tokens() call. The agent prints this.
LAST: dict = {name: {"pools": 0, "calls": 0, "errors": []} for name in SOURCES}

# Cumulative HTTP counters (not reset each cycle) for simulations and tests.
CALLS: dict = {"geckoterminal": 0, "dexscreener": 0, "jupiter": 0, "429": 0}
CALLS_429: dict = {}                 # 429s per provider since boot (diagnostics)

# ---------- rate limit / cache / cooldown state ----------


class TokenBucket:
    """Refills `per_min` tokens per minute, up to `burst`. Never blocks."""

    def __init__(self, per_min: float, burst: int):
        self.per_min = float(per_min)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.t = time.time()

    def reset(self, now: float | None = None) -> None:
        self.tokens = self.burst
        self.t = time.time() if now is None else now

    def peek(self, now: float | None = None) -> float:
        """Tokens available now (after refill), without spending any."""
        now = time.time() if now is None else now
        return min(self.burst, self.tokens + max(0.0, now - self.t) * (self.per_min / 60.0))

    def allow(self, n: float = 1, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        elapsed = max(0.0, now - self.t)
        self.tokens = min(self.burst, self.tokens + elapsed * (self.per_min / 60.0))
        self.t = now
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False


def _new_buckets() -> dict[str, TokenBucket]:
    return {
        "geckoterminal": TokenBucket(SCAN_FETCH["gt_per_min"], SCAN_FETCH["gt_burst"]),
        "dexscreener": TokenBucket(SCAN_FETCH["ds_per_min"], SCAN_FETCH["ds_burst"]),
        "jupiter": TokenBucket(SCAN_FETCH["jup_per_min"], SCAN_FETCH["jup_burst"]),
        # Open-position prices get their OWN budget so discovery can never starve them.
        # A held coin showing Last == Entry for minutes was this: the scanner had spent
        # the shared DexScreener budget, the refresh was refused, and the stale entry
        # quote was served instead.
        "dexscreener_pos": TokenBucket(SCAN_FETCH.get("pos_per_min", 12), 4),
    }


_BUCKETS = _new_buckets()
_cycle = 0
_gt_cursor = [0]           # next GeckoTerminal rotation slot; advances only when a slot was served
# endpoint id -> {"until": ts, "strikes": int}  (non-429 errors only)
_COOL: dict[str, dict] = {}
# host ("geckoterminal" | "dexscreener") -> {"until": ts, "strikes": int}
# A 429 is a per-IP limit, so it cools the whole host, not one endpoint.
_HOST_COOL: dict[str, dict] = {}
# endpoint id -> {"exp": ts, "body": ...}
_EP_CACHE: dict[str, dict] = {}
# mint -> {"token": dict, "at": ts}  (rolling candidate pool, ~10 min)
_POOL: dict[str, dict] = {}
# mint -> {"exp": ts, "pairs": list}
_PAIR_CACHE: dict[str, dict] = {}
# mint -> {"exp": ts, "q": dict}
_QUOTE_CACHE: dict[str, dict] = {}
# mint -> {"exp": ts, "row": raw Jupiter token}  (socials / quote fallback)
_JUP_ROWS: dict[str, dict] = {}
# mint -> ts of the last Jupiter hydrate (PumpPortal mints), so we rotate through them
_JUP_HYDRATED: dict[str, float] = {}
_HYDRATE_AT = [0.0]       # when the last PumpPortal hydrate went out
# pool address -> {"exp": ts, "c": (buys, sells) | None}  (5m tx-count fallback, bounded)
_TX_CACHE: "OrderedDict[str, dict]" = OrderedDict()
GT_TX_TTL_S = 60            # a pool's 5m counts are reused this long
GT_TX_MAX = 500
# Own cap on top of the shared GT bucket so this fallback can never starve discovery.
_TX_BUCKET = TokenBucket(3, 1)
# Own cap on targeted Jupiter searches for gate finalists (on top of the shared Jupiter bucket).
_FIN_BUCKET = TokenBucket(6, 2)
JUP_TX_MAX_AGE_S = 180.0    # a Jupiter row we fetched this recently can supply 5m buy/sell counts
JUP_UPDATED_MAX_S = 300.0   # ... and Jupiter itself must have refreshed that token this recently


def _host_of(source: str) -> TokenBucket:
    return _BUCKETS[_SOURCE_HOST.get(source, source)]


# ---------- finalist priority on the shared budgets ----------
# Discovery (new pools, trending lists, the PumpPortal hydrate) and the gate finalists (a coin that
# already passed the scanner and is waiting on tx counts / candles) draw on the SAME per-host bucket.
# Discovery used to win every time, so a finalist found the bucket empty. Now, while finalists have
# asked for data in the last FINALIST_WAIT_S, discovery leaves RESERVE tokens in the bucket for them.
# Discovery is never starved outright: after MAX_DENY consecutive refusals it gets one call through.
FINALIST_WAIT_S = 90.0
RESERVE = {"geckoterminal": 1.0, "jupiter": 1.0}
MAX_DENY = 3
_WAIT: dict[str, float] = {}
_DENIED: dict[str, int] = {}
PRIORITY_STATS = {"finalist_calls": 0, "discovery_yielded": 0, "discovery_forced": 0}


def note_finalist_wait(source: str, now: float | None = None) -> None:
    """A gate finalist needs this host: reserve budget for it for the next FINALIST_WAIT_S."""
    _WAIT[source] = (time.time() if now is None else now) + FINALIST_WAIT_S


def _budget_ok(source: str, now: float, priority: bool) -> bool:
    """Spend one token of the host bucket. Finalists (priority) may take the whole bucket;
    discovery keeps the reserve while finalists are waiting, but is never starved."""
    b = _host_of(source)
    host = _SOURCE_HOST.get(source, source)
    if priority:
        PRIORITY_STATS["finalist_calls"] += 1
        return b.allow(1, now=now)
    reserve = RESERVE.get(host, 0.0)
    if reserve <= 0 or now >= _WAIT.get(host, 0.0):
        _DENIED[host] = 0
        return b.allow(1, now=now)
    if b.peek(now) - 1.0 >= reserve - 1e-9:
        _DENIED[host] = 0
        return b.allow(1, now=now)
    if _DENIED.get(host, 0) >= MAX_DENY:
        _DENIED[host] = 0
        PRIORITY_STATS["discovery_forced"] += 1
        return b.allow(1, now=now)
    _DENIED[host] = _DENIED.get(host, 0) + 1
    PRIORITY_STATS["discovery_yielded"] += 1
    return False


# endpoint id -> last non-200 HTTP status (None once it succeeds): lets callers name the cause
_LAST_STATUS: "OrderedDict[str, int | None]" = OrderedDict()


def last_status(endpoint_id: str):
    return _LAST_STATUS.get(endpoint_id)


def _set_status(endpoint_id: str, status) -> None:
    _LAST_STATUS[endpoint_id] = status
    _LAST_STATUS.move_to_end(endpoint_id)
    while len(_LAST_STATUS) > 1500:
        _LAST_STATUS.popitem(last=False)


def _jup_enabled() -> bool:
    """Jupiter discovery / PumpPortal hydrate. Off under DESK_OFFLINE=1 like other optional lookups."""
    from desk.netutil import offline
    return bool(SCAN_FETCH.get("jup_enabled", True)) and not offline()


def _jitter(seconds: float) -> float:
    """Spread retries so probes never sync up. Only ever lengthens: a server's
    Retry-After is a floor we must not undercut."""
    j = float(SCAN_FETCH.get("cooldown_jitter", 0.15))
    return seconds * random.uniform(1.0, 1.0 + j)


def cache_stats() -> dict:
    """Sizes of the module-level caches. Diagnostics only; cheap and read-only."""
    return {
        "ep": len(_EP_CACHE), "pool": len(_POOL), "pair": len(_PAIR_CACHE),
        "quote": len(_QUOTE_CACHE), "jup": len(_JUP_ROWS),
        "cool": len(_COOL), "host_cool": len(_HOST_COOL),
    }


def reset_runtime() -> None:
    """Clear limiter / cache / cooldown / cycle state. Used by tests."""
    global _cycle, _BUCKETS
    _cycle = 0
    _gt_cursor[0] = 0
    _BUCKETS = _new_buckets()
    _jup_base[0] = 0
    _JUP_ROWS.clear()
    _JUP_HYDRATED.clear()
    _HYDRATE_AT[0] = 0.0
    _COOL.clear()
    _HOST_COOL.clear()
    _EP_CACHE.clear()
    _POOL.clear()
    _PAIR_CACHE.clear()
    _QUOTE_CACHE.clear()
    _TX_CACHE.clear()
    _TX_BUCKET.reset()
    _WAIT.clear()
    _DENIED.clear()
    _LAST_STATUS.clear()
    _FIN_BUCKET.reset()
    for k in PRIORITY_STATS:
        PRIORITY_STATS[k] = 0
    CALLS["geckoterminal"] = 0
    CALLS["dexscreener"] = 0
    CALLS["jupiter"] = 0
    CALLS["429"] = 0
    CALLS_429.clear()
    _reset_last()
    from desk import chart, marketdata
    chart.reset()
    marketdata.reset()


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _i(x) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0


def _created_at_iso(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _age_minutes(iso: str | None) -> float:
    created = _created_at_iso(iso)
    if created is None:
        return 0.0
    return max(0.0, (time.time() - created) / 60)


def _reset_last() -> None:
    for name in SOURCES:
        LAST[name] = {"pools": 0, "calls": 0, "errors": []}


def _note(source: str, message: str) -> None:
    """Record a visible, secret-free failure and log it (once per message)."""
    log.warning("%s: %s", source, message)
    errs = LAST[source]["errors"]
    if message not in errs and len(errs) < 12:
        errs.append(message)


def fetch_report() -> dict:
    """Last fetch, for the agent log: per-source counts and status reasons."""
    warnings = []
    for name, row in LAST.items():
        for err in row["errors"]:
            warnings.append(f"{name} {err}")
    return {
        **{name: dict(LAST[name]) for name in SOURCES},
        "cooling": {h: round(host_cooling_until(h) - time.time())
                    for h in ("geckoterminal", "dexscreener", "jupiter") if host_cooling(h)},
        "warnings": warnings,
        "calls_total": dict(CALLS),
        "cycle": _cycle,
    }


def source_label(tokens: list[dict]) -> str:
    counts = source_counts(tokens)
    parts = [name for name in SOURCES if counts[name]]
    if parts:
        return "+".join(parts)
    return "all-sources-empty"


def source_counts(tokens: list[dict]) -> dict[str, int]:
    return {name: sum(1 for t in tokens if t.get("source") == name) for name in SOURCES}


def _host_name(endpoint_id: str) -> str:
    if endpoint_id.startswith("gt:"):
        return "geckoterminal"
    if endpoint_id.startswith("jup:"):
        return "jupiter"
    return "dexscreener"


def host_cooling_until(source: str, now: float | None = None) -> float:
    now = time.time() if now is None else now
    until = float((_HOST_COOL.get(source) or {}).get("until") or 0)
    return until if until > now else 0.0


def host_cooling(source: str, now: float | None = None) -> bool:
    """True while a 429 cooldown is active for the whole host."""
    return host_cooling_until(source, now) > 0


def cooling_until(endpoint_id: str, now: float | None = None) -> float:
    now = time.time() if now is None else now
    until = float((_COOL.get(endpoint_id) or {}).get("until") or 0)
    until = until if until > now else 0.0
    return max(until, host_cooling_until(_host_name(endpoint_id), now))


def is_cooling(endpoint_id: str, now: float | None = None) -> bool:
    return cooling_until(endpoint_id, now) > 0


def _probe_blocked(source: str, now: float) -> bool:
    """After a 429 cooldown ends the host is still "struck" until a call succeeds. Let ONE probe
    through (then hold the rest for probe_gap_s) instead of releasing every queued call at once into
    a limit that may still be active. True = hold this call."""
    rec = _HOST_COOL.get(source)
    if not rec or not rec.get("strikes") or float(rec.get("until") or 0) > now:
        return False
    if float(rec.get("probing") or 0) > now:
        return True
    rec["probing"] = now + float(SCAN_FETCH.get("probe_gap_s", 10))
    return False


# ---------- parsers (unchanged shapes) ----------

def parse_pool(pool: dict, symbols: dict[str, str]) -> dict | None:
    """One GeckoTerminal pool -> the desk's token dict. Field names are fixed here, once."""
    a = pool.get("attributes", {})
    rel = pool.get("relationships", {})
    base_id = ((rel.get("base_token") or {}).get("data") or {}).get("id", "")
    dex_id = ((rel.get("dex") or {}).get("data") or {}).get("id", "")
    if not base_id.startswith("solana_"):
        return None
    mint = base_id.split("_", 1)[1]
    tx_h1 = (a.get("transactions") or {}).get("h1") or {}
    vol = a.get("volume_usd") or {}
    chg = a.get("price_change_percentage") or {}
    return {
        "mint": mint,
        "symbol": symbols.get(base_id, a.get("name", "?").split(" / ")[0]),
        "name": a.get("name", "?"),
        "pool": a.get("address"),
        "dex": dex_id,
        "price_usd": _f(a.get("base_token_price_usd")),
        "mcap_usd": _f(a.get("market_cap_usd")) or _f(a.get("fdv_usd")),
        "liquidity_usd": _f(a.get("reserve_in_usd")),
        "volume_m5": _f(vol.get("m5")), "volume_h1": _f(vol.get("h1")),
        "volume_h6": _f(vol.get("h6")), "volume_h24": _f(vol.get("h24")),
        "buys_h1": int(tx_h1.get("buys") or 0), "sells_h1": int(tx_h1.get("sells") or 0),
        "buyers_h1": int(tx_h1.get("buyers") or 0),
        "change_m5": _f(chg.get("m5")), "change_h1": _f(chg.get("h1")),
        "change_h6": _f(chg.get("h6")),
        "age_minutes": round(_age_minutes(a.get("pool_created_at")), 1),
        "created_at": _created_at_iso(a.get("pool_created_at")),
        "source": "geckoterminal",
    }


def parse_dex_pair(pair: dict) -> dict | None:
    """One DexScreener pair -> the same token dict the rest of the desk already uses."""
    if (pair.get("chainId") or "").lower() != "solana":
        return None
    base = pair.get("baseToken") or {}
    quote = pair.get("quoteToken") or {}
    mint = base.get("address") or ""
    if not mint or mint in _QUOTE_MINTS:
        return None
    tx_h1 = (pair.get("txns") or {}).get("h1") or {}
    vol = pair.get("volume") or {}
    chg = pair.get("priceChange") or {}
    created_ms = pair.get("pairCreatedAt")
    created_at = (float(created_ms) / 1000.0) if created_ms else None
    age = round((time.time() - created_at) / 60.0, 1) if created_at else 0.0
    dex = (pair.get("dexId") or "").lower()
    dex = _DEX_ALIAS.get(dex, dex)
    buys = _i(tx_h1.get("buys"))
    symbol = base.get("symbol") or "?"
    quote_sym = quote.get("symbol") or "SOL"
    return {
        "mint": mint,
        "symbol": symbol,
        "name": f"{symbol} / {quote_sym}",
        "pool": pair.get("pairAddress"),
        "dex": dex,
        "price_usd": _f(pair.get("priceUsd")),
        "mcap_usd": _f(pair.get("marketCap")) or _f(pair.get("fdv")),
        "liquidity_usd": _f((pair.get("liquidity") or {}).get("usd")),
        "volume_m5": _f(vol.get("m5")), "volume_h1": _f(vol.get("h1")),
        "volume_h6": _f(vol.get("h6")), "volume_h24": _f(vol.get("h24")),
        "buys_h1": buys, "sells_h1": _i(tx_h1.get("sells")),
        "buyers_h1": buys,  # DexScreener has no unique-buyer count; buys is the stand-in
        "change_m5": _f(chg.get("m5")), "change_h1": _f(chg.get("h1")),
        "change_h6": _f(chg.get("h6")),
        "age_minutes": age,
        "created_at": created_at,
        "source": "dexscreener",
    }


def _jup_stats_vol(st: dict) -> float:
    return _f(st.get("buyVolume")) + _f(st.get("sellVolume"))


def parse_jup_token(row: dict, source: str = "jupiter") -> dict | None:
    """One Jupiter tokens/v2 row -> the desk's token dict (same keys as parse_pool)."""
    if not isinstance(row, dict):
        return None
    mint = row.get("id")
    if not isinstance(mint, str) or not (30 <= len(mint) <= 50) or mint in _QUOTE_MINTS:
        return None
    s5 = row.get("stats5m") or {}
    s1 = row.get("stats1h") or {}
    s6 = row.get("stats6h") or {}
    s24 = row.get("stats24h") or {}
    first = row.get("firstPool") or {}
    created_at = _created_at_iso(first.get("createdAt") or row.get("createdAt"))
    age = round(max(0.0, (time.time() - created_at) / 60.0), 1) if created_at else 0.0
    launchpad = (row.get("launchpad") or "").lower()
    if launchpad == "pump.fun":
        dex = "pumpswap" if row.get("graduatedPool") else "pump-fun"
    else:
        dex = launchpad or "jupiter"
    symbol = str(row.get("symbol") or "?")[:24]
    title = "".join(ch for ch in str(row.get("name") or "") if ch.isprintable()).strip()[:32]
    icon = row.get("icon") if isinstance(row.get("icon"), str) else ""
    buys = _i(s1.get("numBuys"))
    return {
        "mint": mint,
        "symbol": symbol,
        "title": title,
        "icon": icon if icon.startswith("https://") and len(icon) < 200 else "",
        "name": f"{symbol} / SOL",
        "pool": row.get("graduatedPool") or first.get("id") or mint,
        "dex": dex,
        "price_usd": _f(row.get("usdPrice")),
        "mcap_usd": _f(row.get("mcap")) or _f(row.get("fdv")),
        "liquidity_usd": _f(row.get("liquidity")),
        "volume_m5": _jup_stats_vol(s5), "volume_h1": _jup_stats_vol(s1),
        "volume_h6": _jup_stats_vol(s6), "volume_h24": _jup_stats_vol(s24),
        "buys_h1": buys, "sells_h1": _i(s1.get("numSells")),
        "buyers_h1": _i(s1.get("numTraders")) or buys,
        "change_m5": _f(s5.get("priceChange")), "change_h1": _f(s1.get("priceChange")),
        "change_h6": _f(s6.get("priceChange")),
        "age_minutes": age,
        "created_at": created_at,
        "source": source,
    }


# ---------- HTTP: one shot, no in-cycle sleep ----------

def _parse_retry_after(raw, default: float) -> float:
    if not raw:
        return default
    try:
        return max(1.0, float(raw))
    except (TypeError, ValueError):
        return default


def _retry_after(r: requests.Response, default: float) -> float:
    raw = r.headers.get("Retry-After") or r.headers.get("retry-after")
    return _parse_retry_after(raw, default)


def _cool(endpoint_id: str, source: str, wait: float, label: str, status: int, reason: str) -> None:
    """Start a cooldown and log it once.

    429 is per client IP, so it cools the whole host (every endpoint on it) with
    one exponential backoff that persists across cycles until a call succeeds.
    While the host is already cooling, further 429s are silent. Other errors
    cool only their own endpoint.
    """
    cap = SCAN_FETCH["cooldown_cap_s"]
    now = time.time()
    if status == 429:
        if host_cooling(source, now):
            return                      # one log line per cooldown start
        rec = _HOST_COOL.get(source) or {"until": 0.0, "strikes": 0}
        rec["strikes"] = int(rec.get("strikes") or 0) + 1
        base = max(wait, SCAN_FETCH["cooldown_floor_s"]) * (2 ** (rec["strikes"] - 1))
        exp = _jitter(max(min(cap, base), wait))         # a Retry-After beyond the cap is honoured in full
        rec["until"] = now + exp
        rec["probing"] = 0.0
        _HOST_COOL[source] = rec
        CALLS["429"] += 1
        CALLS_429[source] = CALLS_429.get(source, 0) + 1
        _note(source, f"{label} -> 429 {reason}, cooling {source} for {exp:.0f}s")
        return
    floor = min(10.0, wait)
    rec = _COOL.get(endpoint_id) or {"until": 0.0, "strikes": 0}
    rec["strikes"] = int(rec.get("strikes") or 0) + 1
    exp = _jitter(min(cap, max(wait, floor) * (2 ** max(0, rec["strikes"] - 1))))
    rec["until"] = now + exp
    _COOL[endpoint_id] = rec
    _note(source, f"{label} -> {status} {reason}, cooling {exp:.0f}s")


def note_429(source: str, label: str, retry_after=None) -> None:
    """For other modules that call a scanner host directly (promo, dexscreener)."""
    wait = _parse_retry_after(retry_after, SCAN_FETCH["cooldown_floor_s"])
    prefix = {"geckoterminal": "gt", "jupiter": "jup"}.get(source, "ds")
    _cool(f"{prefix}:external", source, wait, label,
          429, "Too Many Requests")


def _get_once(s: requests.Session, url: str, params: dict | None, source: str,
              label: str, endpoint_id: str):
    """Single GET. Never sleeps. On 429, cools the endpoint and returns None."""
    LAST[source]["calls"] += 1
    CALLS[source] += 1
    try:
        r = s.get(url, params=params, headers=HEADERS, timeout=20)
    except requests.RequestException as e:
        _note(source, f"{label} request failed ({type(e).__name__})")
        _cool(endpoint_id, source, 10.0, label, 0, type(e).__name__)
        return None
    if r.status_code != 200:
        _set_status(endpoint_id, r.status_code)
    if r.status_code == 429:
        wait = _retry_after(r, SCAN_FETCH["cooldown_floor_s"])
        _cool(endpoint_id, source, wait, label, 429, r.reason or "Too Many Requests")
        return None
    if r.status_code >= 500:
        _cool(endpoint_id, source, 8.0, label, r.status_code, r.reason or "server error")
        return None
    if r.status_code != 200:
        if source == "jupiter" and r.status_code in (401, 403, 404, 410):
            _jup_base[0] = (_jup_base[0] + 1) % len(JUP_BASES)   # try the other Jupiter base next
        if r.status_code in (401, 403, 408):
            _cool(endpoint_id, source, 30.0, label, r.status_code, r.reason or "error")
        else:
            _note(source, f"{label} -> {r.status_code} {r.reason or 'error'}")
        return None
    _set_status(endpoint_id, None)
    if endpoint_id in _COOL:
        _COOL[endpoint_id]["strikes"] = 0
        _COOL[endpoint_id]["until"] = 0.0
    if source in _HOST_COOL:
        _HOST_COOL[source]["strikes"] = 0
        _HOST_COOL[source]["until"] = 0.0
    return r


def _cached_body(endpoint_id: str, now: float):
    row = _EP_CACHE.get(endpoint_id)
    if row and row["exp"] > now:
        return row["body"], True
    if row:
        return row["body"], False  # stale, usable as a fallback
    return None, False


def _store_cache(endpoint_id: str, body, now: float) -> None:
    _EP_CACHE[endpoint_id] = {"exp": now + SCAN_FETCH["cache_ttl_s"], "body": body}


def _fetch_endpoint(s: requests.Session, ep: dict, now: float, priority: bool = False):
    """Return (body, fresh). Uses cache, rate budget, and cooldown. Never sleeps.
    priority=True is the finalist lane (see _budget_ok)."""
    endpoint_id = ep["id"]
    source = ep["source"]
    label = ep["label"]
    cached, fresh = _cached_body(endpoint_id, now)
    if cached is not None and fresh:
        return cached, True
    if is_cooling(endpoint_id, now):
        return cached, False
    if _probe_blocked(source, now):
        return cached, False
    if not _budget_ok(source, now, priority):
        return cached, False
    r = _get_once(s, ep["url"], ep.get("params"), source, label, endpoint_id)
    if r is None:
        return cached, False
    try:
        body = r.json()
    except ValueError:
        _note(source, f"{label} -> 200 but body was not JSON")
        return cached, False
    _store_cache(endpoint_id, body, now)
    return body, True


def _fetch_live(s: requests.Session, ep: dict, now: float, positions: bool = False,
                priority: bool = False):
    """Like _fetch_endpoint but never serves a cached body (the URL varies per call).

    positions=True is the open-position price lane: its own token bucket, and it ignores
    the host-wide cooldown that scanner discovery calls cause (it still honours a cooldown
    on this exact endpoint, and a 429 it triggers itself still cools the host).
    """
    source = ep["source"]
    if positions:
        until = float((_COOL.get(ep["id"]) or {}).get("until") or 0)
        if until > now or not _BUCKETS["dexscreener_pos"].allow(1, now=now):
            return None
    elif is_cooling(ep["id"], now) or _probe_blocked(source, now) or not _budget_ok(source, now, priority):
        return None
    r = _get_once(s, ep["url"], ep.get("params"), source, ep["label"], ep["id"])
    if r is None:
        return None
    try:
        return r.json()
    except ValueError:
        _note(source, f"{ep['label']} -> 200 but body was not JSON")
        return None


# ---------- 5m buy/sell counts: GeckoTerminal fallback for the rulebook ----------

def _gt_m5_counts(body) -> tuple[int, int] | None:
    try:
        m5 = body["data"]["attributes"]["transactions"]["m5"]
        return int(m5["buys"]), int(m5["sells"])
    except (KeyError, TypeError, ValueError):
        return None


def _gt_tx_ep(pool: str) -> dict:
    # one endpoint id PER POOL: a 404 / error on one young pool must not cool the lookup for every other
    return {"id": f"gt:pooltx:{pool}", "source": "geckoterminal", "label": "pool 5m txns",
            "url": f"{GT}/networks/solana/pools/{pool}"}


def _real_pool(t: dict) -> str | None:
    pool = t.get("pool")
    # a Jupiter / PumpPortal token with no pool of its own carries the mint as its "pool"
    return pool if pool and pool != t.get("mint") else None


def gt_tx_m5(t: dict, s: requests.Session | None = None, now: float | None = None) -> dict | None:
    """5m buy/sell counts for t's pool from GeckoTerminal, for when DexScreener has none.

    One call to /networks/solana/pools/{pool}, cached GT_TX_TTL_S per pool. It honours the
    GT 429 cooldown and the shared GT bucket (as a finalist: see _budget_ok), plus its own small
    cap. Returns a gate-shaped dict ({"available": True, "buys_m5", "sells_m5", "source"}) or None
    when there is no data (offline, cooling, throttled, no pool, failed call): the caller then
    skips as unknown, and gt_tx_cause() names why.
    """
    from desk.netutil import offline
    pool = _real_pool(t)
    if not pool or offline():
        return None
    now = time.time() if now is None else now
    hit = _TX_CACHE.get(pool)
    if hit and hit["exp"] > now:
        c = hit["c"]
    else:
        ep = _gt_tx_ep(pool)
        note_finalist_wait("geckoterminal", now)
        if is_cooling(ep["id"], now) or not _TX_BUCKET.allow(1, now=now):
            return None
        body = _fetch_live(s or requests.Session(), ep, now, priority=True)
        if body is None:
            return None
        c = _gt_m5_counts(body)
        _TX_CACHE[pool] = {"exp": now + GT_TX_TTL_S, "c": c}
        _TX_CACHE.move_to_end(pool)
        while len(_TX_CACHE) > GT_TX_MAX:
            _TX_CACHE.popitem(last=False)
    if c is None:
        return None
    return {"available": True, "source": "geckoterminal", "buys_m5": c[0], "sells_m5": c[1]}


def gt_tx_cause(t: dict, now: float | None = None) -> str:
    """Why gt_tx_m5 had no data for t, read from the limiter / cooldown state (no request)."""
    from desk.netutil import offline
    now = time.time() if now is None else now
    if offline():
        return "offline"
    pool = _real_pool(t)
    if not pool:
        return "no_pool"
    hit = _TX_CACHE.get(pool)
    if hit and hit["exp"] > now and hit["c"] is None:
        return "gt_empty"
    ep_id = _gt_tx_ep(pool)["id"]
    st = last_status(ep_id)
    if st == 404:
        return "gt_404"
    if host_cooling("geckoterminal", now):
        return "gt_cooling"
    if st:
        return f"gt_{st}"
    if is_cooling(ep_id, now):
        return "gt_error"
    if _TX_BUCKET.peek(now) < 1.0:
        return "gt_cap"
    return "gt_budget"


# ---------- Jupiter tokens v2: a second, GeckoTerminal-free source for 5m counts and volume ----------

def _jup_row_fresh(mint: str, now: float, max_age: float = JUP_TX_MAX_AGE_S):
    """(row, None) for a Jupiter row we fetched within max_age whose token Jupiter refreshed recently,
    else (None, cause)."""
    hit = _JUP_ROWS.get(mint)
    if not hit:
        return None, "jup_none"
    if now - hit["at"] > max_age:
        return None, "jup_stale"
    row = hit["row"]
    upd = row.get("updatedAt")
    if upd:
        ts = _created_at_iso(re.sub(r"(\.\d{6})\d+", r"\1", str(upd)))   # old Pythons choke on 9-digit fractions
        if ts and now - ts > JUP_UPDATED_MAX_S:
            return None, "jup_stale"
    return row, None


def jup_tx_m5(mint: str, now: float | None = None) -> tuple[dict | None, str | None]:
    """5m buys / sells from a cached Jupiter row: ({"available", "buys_m5", "sells_m5", "source",
    "age_s"}, None) or (None, cause). No request."""
    now = time.time() if now is None else now
    row, cause = _jup_row_fresh(mint, now)
    if row is None:
        return None, cause
    s5 = row.get("stats5m") or {}
    if s5.get("numBuys") is None or s5.get("numSells") is None:
        return None, "jup_no_stats"
    return ({"available": True, "source": "jupiter", "buys_m5": _i(s5["numBuys"]),
             "sells_m5": _i(s5["numSells"]), "age_s": round(now - _JUP_ROWS[mint]["at"], 1)}, None)


def jup_volume_ratio(mint: str, now: float | None = None) -> tuple[float | None, str | None]:
    """(5m volume / the hour's average 5m volume, None) from a cached Jupiter row, else (None, cause)."""
    now = time.time() if now is None else now
    row, cause = _jup_row_fresh(mint, now)
    if row is None:
        return None, cause
    v5 = _jup_stats_vol(row.get("stats5m") or {})
    h1 = _jup_stats_vol(row.get("stats1h") or {})
    if h1 <= 0:
        return None, "jup_no_volume"
    return round(v5 / (h1 / 12.0), 2), None


def jup_refresh(mints: list[str], s: requests.Session | None = None,
                now: float | None = None) -> str | None:
    """One Jupiter search for gate finalists (finalist lane: own cap + priority on the Jupiter bucket).
    Refreshes _JUP_ROWS and the price tape. Returns None on success, else the cause."""
    now = time.time() if now is None else now
    mints = [m for m in dict.fromkeys(mints) if m][:20]
    if not mints:
        return "jup_none"
    if not _jup_enabled():
        return "jup_off"
    note_finalist_wait("jupiter", now)
    if host_cooling("jupiter", now):
        return "jup_cooling"
    if not _FIN_BUCKET.allow(1, now=now):
        return "jup_cap"
    body = _fetch_live(s or requests.Session(),
                       _jup_search_ep(mints, "jup:finalists", "jupiter search (finalists)"), now,
                       priority=True)
    if not isinstance(body, list):
        return "jup_cooling" if host_cooling("jupiter", now) else "jup_error"
    _remember_jup(body, now)
    return None


# ---------- rolling pool ----------

def _stamp(t: dict, now: float) -> dict:
    row = dict(t)
    row["_age_at"] = now
    return row


def _view(t: dict, now: float) -> dict:
    origin = t.get("_age_at", now)
    view = {k: v for k, v in t.items() if not k.startswith("_")}
    created = t.get("created_at")
    if created:
        view["created_at"] = created
        view["age_minutes"] = round(max(0.0, (now - float(created)) / 60.0), 1)
    else:
        view["age_minutes"] = round(float(t.get("age_minutes") or 0) + (now - origin) / 60.0, 1)
    return view


def _keep(t: dict | None) -> dict | None:
    if not t:
        return None
    if SCAN["pump_only"] and t["dex"] not in SCAN["pump_dexes"]:
        return None
    return t


def _put_pool(t: dict, now: float) -> None:
    """Insert into the rolling pool. For the same mint, inside the pool TTL, a
    GeckoTerminal row beats DexScreener, which beats Jupiter / PumpPortal."""
    mint = t["mint"]
    prev = _POOL.get(mint)
    if (prev and _RANK.get(prev["token"].get("source"), 0) > _RANK.get(t.get("source"), 0)
            and now - prev["at"] < SCAN_FETCH["pool_ttl_s"]):
        return
    _POOL[mint] = {"token": _stamp(t, now), "at": now}


def _prune_pool(now: float) -> None:
    expired = [m for m, row in _POOL.items() if now - row["at"] > SCAN_FETCH["pool_ttl_s"]]
    for m in expired:
        _POOL.pop(m, None)


def pooled(now: float | None = None) -> list[dict]:
    """Tokens already in the rolling pool. No network."""
    return _pool_tokens(time.time() if now is None else now)


def _pool_tokens(now: float) -> list[dict]:
    _prune_pool(now)
    return [_view(row["token"], now) for row in _POOL.values()]


# ---------- endpoint schedules ----------

# GeckoTerminal feeds the rotation walks through: (id part, path, extra params).
# new_pools page 1 is fetched every cycle; everything else takes turns, one slot per cycle,
# so the desk sees more than the same 20 newest pools without spending more GT calls.
GT_FEEDS = (
    ("new_pools", "new_pools", {}),
    ("trending_5m", "trending_pools", {"duration": "5m"}),
    ("trending_1h", "trending_pools", {"duration": "1h"}),
)


def _gt_ep(feed: str, path: str, extra: dict, page: int) -> dict:
    q = "".join(f" {k}={v}" for k, v in extra.items())
    return {"id": f"gt:{feed}:{page}", "source": "geckoterminal",
            "url": f"{GT}/networks/solana/{path}",
            "params": {**extra, "page": page, "include": "base_token,dex"},
            "label": f"/networks/solana/{path}{q} page={page}",
            # trending lists mix in old pools: only launch-window rows enter the pool
            "kind": "gt_pools", "age_cut": path != "new_pools"}


def _gt_endpoints() -> list[dict]:
    """[new_pools page 1] + the rotation (page-major: every feed's page 1, then page 2, ...)."""
    first = _gt_ep(*GT_FEEDS[0], 1)
    rot = []
    for page in range(1, int(SCAN_FETCH.get("gt_max_page", 3)) + 1):
        for feed, path, extra in GT_FEEDS:
            if feed == "new_pools" and page == 1:
                continue
            rot.append(_gt_ep(feed, path, extra, page))
    return [first] + rot


def _gt_rotation() -> list[dict]:
    return _gt_endpoints()[1:]


def _jup_endpoints() -> list[dict]:
    base = JUP_BASES[_jup_base[0]]
    return [
        {"id": "jup:toptrending:1h", "source": "jupiter",
         "url": f"{base}/toptrending/1h", "params": {"limit": 100},
         "label": "jupiter toptrending/1h", "kind": "jup_tokens"},
        {"id": "jup:toptraded:1h", "source": "jupiter",
         "url": f"{base}/toptraded/1h", "params": {"limit": 100},
         "label": "jupiter toptraded/1h", "kind": "jup_tokens"},
    ]


def _jup_search_ep(mints: list[str], ep_id: str, label: str) -> dict:
    return {"id": ep_id, "source": "jupiter",
            "url": f"{JUP_BASES[_jup_base[0]]}/search",
            "params": {"query": ",".join(mints)},
            "label": f"{label} n={len(mints)}", "kind": "jup_tokens"}


def _remember_jup(rows, now: float, fresh: bool = True) -> None:
    """Keep Jupiter rows. A row from a stale cached body is stored as OLD (never overwriting a newer
    one), so its 5m stats are not mistaken for a fresh read. Fresh rows also feed the price tape."""
    from desk import pricetape
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            m = row["id"]
            if fresh:
                _JUP_ROWS[m] = {"at": now, "row": row}
                pricetape.record(m, row.get("usdPrice"), now)
            elif m not in _JUP_ROWS:
                _JUP_ROWS[m] = {"at": now - 3600.0, "row": row}
    if len(_JUP_ROWS) > 4000:                       # bounded: drop the oldest quarter
        for m, _ in sorted(_JUP_ROWS.items(), key=lambda kv: kv[1]["at"])[:1000]:
            _JUP_ROWS.pop(m, None)


def _absorb_jup(body, now: float, source: str = "jupiter", fresh: bool = True) -> int:
    rows = body if isinstance(body, list) else []
    _remember_jup(rows, now, fresh)
    n = 0
    max_age_min = age_cut_minutes()
    for row in rows:
        t = _keep(parse_jup_token(row, source))
        # The trending lists are mostly months-old tokens; the age cut would reject them
        # every bench period and flood the log, so only launch-window rows enter the pool.
        if t and t["created_at"] and t["age_minutes"] <= max_age_min:
            _put_pool(t, now)
            n += 1
    return n


def _is_hot(t: dict | None) -> bool:
    """A launch with some real trading: worth re-pricing every minute."""
    if not t:
        return False
    return (t["buys_h1"] + t["sells_h1"] >= SCAN_FETCH["pp_hot_trades"]
            or t["volume_h1"] >= SCAN_FETCH["pp_hot_volume_usd"])


def _hydrate_order(mints: list[str], now: float) -> list[str]:
    """Hot launches due a refresh first, then never-priced ones (newest first), then cold ones."""
    hot, fresh, cold = [], [], []
    for m in mints:
        row = _JUP_HYDRATED.get(m)
        if row is None:
            fresh.append(m)
        elif row["hot"]:
            if now - row["at"] >= SCAN_FETCH["jup_rehydrate_s"]:
                hot.append(m)
        elif now - row["at"] >= SCAN_FETCH["pp_cold_recheck_s"]:
            cold.append(m)
    return hot + fresh + cold


def _hydrate_pumpportal(s: requests.Session, now: float) -> int:
    """One Jupiter search call for up to 100 mints PumpPortal saw launch."""
    from desk import pumpportal
    gap = float(SCAN_FETCH.get("jup_hydrate_gap_s", 0))
    if gap and now - _HYDRATE_AT[0] < gap:
        return 0                                   # one hydrate per gap: not one per cycle
    if host_cooling("jupiter", now):
        return 0                                   # no request possible: keep the slot for later
    mints = pumpportal.recent_mints(now, min_age_s=SCAN["min_age_minutes"] * 60,
                                    max_age_s=SCAN_FETCH["pp_max_age_s"], limit=3000)
    rehydrate = float(SCAN_FETCH["jup_rehydrate_s"])
    # dedupe: a mint Jupiter already priced inside the rehydrate window (a discovery list, a finalist
    # search or the last hydrate) is not asked for again
    pick = [m for m in _hydrate_order(mints, now)
            if not ((_JUP_ROWS.get(m) or {}).get("at", 0.0) > now - rehydrate)][:int(SCAN_FETCH["jup_batch"])]
    if not pick:
        return 0
    _HYDRATE_AT[0] = now
    body = _fetch_live(s, _jup_search_ep(pick, "jup:pumpportal", "jupiter search (pumpportal mints)"), now)
    if not isinstance(body, list):
        return 0
    _remember_jup(body, now)
    parsed = {}
    for row in body:
        t = parse_jup_token(row, "pumpportal")
        if t:
            parsed[t["mint"]] = t
    n = 0
    for m in pick:
        t = parsed.get(m)
        hot = _is_hot(t)
        _JUP_HYDRATED[m] = {"at": now, "hot": hot}
        t = _keep(t) if hot else None       # dead launches never reach the agent (no reject spam)
        if t:
            _put_pool(t, now)
            n += 1
    if len(_JUP_HYDRATED) > 6000:
        for m in [m for m, r in _JUP_HYDRATED.items() if now - r["at"] > SCAN_FETCH["pp_max_age_s"]]:
            _JUP_HYDRATED.pop(m, None)
    return n


def _ds_rotation() -> list[dict]:
    # One search query per slot — never both SOL and pump in the same cycle.
    return [
        {"id": "ds:search:pump", "source": "dexscreener",
         "url": f"{DS}/latest/dex/search", "params": {"q": "pump"},
         "label": "search q=pump", "kind": "ds_pairs"},
        {"id": "ds:search:sol", "source": "dexscreener",
         "url": f"{DS}/latest/dex/search", "params": {"q": "SOL"},
         "label": "search q=SOL", "kind": "ds_pairs"},
        {"id": "ds:profiles", "source": "dexscreener",
         "url": f"{DS}/token-profiles/latest/v1", "params": None,
         "label": "token-profiles/latest", "kind": "ds_mints"},
        {"id": "ds:boosts-latest", "source": "dexscreener",
         "url": f"{DS}/token-boosts/latest/v1", "params": None,
         "label": "token-boosts/latest", "kind": "ds_mints"},
        {"id": "ds:boosts-top", "source": "dexscreener",
         "url": f"{DS}/token-boosts/top/v1", "params": None,
         "label": "token-boosts/top", "kind": "ds_mints"},
    ]


def _absorb_gt(body: dict, now: float, age_cut: bool = False) -> int:
    if not isinstance(body, dict):
        return 0
    symbols = {i["id"]: i["attributes"].get("symbol", "?")
               for i in body.get("included", []) if i.get("type") == "token"}
    max_age_min = age_cut_minutes()
    n = 0
    for pool in body.get("data") or []:
        t = _keep(parse_pool(pool, symbols))
        if not t:
            continue
        if age_cut and t["age_minutes"] > max_age_min:
            continue
        _put_pool(t, now)
        n += 1
    return n


def _best_solana_pairs_by_mint(pairs: list[dict]) -> list[dict]:
    """Deepest Solana pair per mint, already parsed and pump-filtered."""
    best: dict[str, dict] = {}
    for raw in pairs or []:
        t = parse_dex_pair(raw)
        if not _keep(t):
            continue
        prev = best.get(t["mint"])
        if prev is None or t["liquidity_usd"] > prev["liquidity_usd"]:
            best[t["mint"]] = t
    return list(best.values())


def _pairs_from_body(body) -> list[dict]:
    if isinstance(body, dict):
        return list(body.get("pairs") or [])
    if isinstance(body, list) and body and isinstance(body[0], dict) and (
            "pairAddress" in body[0] or "priceUsd" in body[0]):
        return list(body)
    return []


def _absorb_pairs(body, now: float) -> int:
    tokens = _best_solana_pairs_by_mint(_pairs_from_body(body))
    for t in tokens:
        _put_pool(t, now)
    _remember_pairs(_pairs_from_body(body), now)
    return len(tokens)


def _mints_from_profiles(body) -> list[str]:
    rows = body if isinstance(body, list) else []
    out, seen = [], set()
    for row in rows:
        if (row.get("chainId") or "").lower() != "solana":
            continue
        addr = row.get("tokenAddress") or ""
        if addr and addr not in seen and addr not in _QUOTE_MINTS:
            seen.add(addr)
            out.append(addr)
    return out


def _remember_pairs(pairs: list[dict], now: float) -> None:
    ttl = max(SCAN_FETCH["quote_ttl_s"], 30)
    by_mint: dict[str, list] = {}
    for p in pairs or []:
        if (p.get("chainId") or "").lower() != "solana":
            continue
        mint = ((p.get("baseToken") or {}).get("address")) or ""
        if not mint:
            continue
        by_mint.setdefault(mint, []).append(p)
    for mint, group in by_mint.items():
        _PAIR_CACHE[mint] = {"exp": now + ttl, "pairs": group, "at": now}


def cached_raw_pairs(mint: str, now: float | None = None) -> list[dict] | None:
    """Raw DexScreener pairs for a mint, if a recent fetch is still warm."""
    now = time.time() if now is None else now
    row = _PAIR_CACHE.get(mint)
    if not row or row["exp"] <= now:
        return None
    return row["pairs"]


def _hydrate_mints(s: requests.Session, mints: list[str], now: float) -> int:
    """One batch (max 30) via /tokens/v1/solana/{mints}. Skip mints already in the pool."""
    need, seen = [], set()
    for m in mints:
        if m in seen or m in _POOL:
            continue
        seen.add(m)
        need.append(m)
        if len(need) >= 30:
            break
    if not need:
        return 0
    ep = {
        "id": "ds:tokens-v1",
        "source": "dexscreener",
        "url": f"{DS_TOKENS_V1}/{','.join(need)}",
        "params": None,
        "label": f"tokens/v1 batch n={len(need)}",
        "kind": "ds_pairs",
    }
    body, _fresh = _fetch_endpoint(s, ep, now)
    if body is None:
        return 0
    return _absorb_pairs(body, now)


def _schedule(cycle: int) -> list[dict]:
    """GeckoTerminal: new_pools page 1 plus SCAN["pages"] rotated feed/page slots (the cursor
    moves on only after a slot was actually served), and exactly one DexScreener slot."""
    planned: list[dict] = []
    gt = _gt_endpoints()
    planned.append(gt[0])                    # new_pools page 1 every cycle (freshest launches; cached)
    rot_gt = gt[1:]
    every = max(1, int(SCAN_FETCH.get("gt_rot_every", 1)))
    if cycle % every == 0:
        for i in range(max(0, int(SCAN.get("pages", 1)))):
            if rot_gt:
                ep = dict(rot_gt[(_gt_cursor[0] + i) % len(rot_gt)])
                ep["rot"] = True
                planned.append(ep)
    if (cycle // every) % 2 and len(planned) > 1:
        # GT is often cooling and grants one call at a time: on alternate rotation turns the rotated
        # slot goes first, so page 1 cannot take every call and starve the rest of the feed.
        planned = planned[1:] + planned[:1]
    ds_every = max(1, int(SCAN_FETCH.get("ds_every", 1)))
    if cycle % ds_every:
        return planned                       # a quiet DexScreener cycle: no discovery slot
    rot = _ds_rotation()
    turn = cycle // ds_every
    # If the rotated slot is cooling, try the next ones rather than skip DS entirely.
    for i in range(len(rot)):
        slot = rot[(turn + i) % len(rot)]
        if not is_cooling(slot["id"]):
            planned.append(slot)
            break
    else:
        planned.append(rot[turn % len(rot)])  # all cooling: still try (will use cache)
    return planned


def new_tokens(session: requests.Session | None = None) -> list[dict]:
    """Solana pools worth looking at, deduplicated by mint.

    Each cycle spends at most 1 + SCAN["pages"] GeckoTerminal calls (new_pools page 1 always,
    plus the next slot of a feed/page rotation: new_pools p2-3, trending 5m and 1h p1-3) and one
    rotated DexScreener discovery endpoint. All GT calls share one token bucket (gt_per_min).
    Responses are cached (90s) and merged into a rolling 10-minute pool, so a
    429 cannot empty the candidate set. 429s cool that endpoint and never sleep.
    """
    global _cycle
    s = session or requests.Session()
    _reset_last()
    now = time.time()
    cycle = _cycle
    _cycle += 1

    planned = _schedule(cycle)
    if _jup_enabled() and cycle % max(1, int(SCAN_FETCH.get("jup_list_every", 1))) == 0:
        jup = _jup_endpoints()
        planned.append(jup[(cycle // max(1, int(SCAN_FETCH.get("jup_list_every", 1)))) % len(jup)])
    for ep in planned:
        body, _fresh = _fetch_endpoint(s, ep, now)
        if body is None:
            continue
        if ep["kind"] == "jup_tokens":
            _absorb_jup(body, now, fresh=bool(_fresh))
        elif ep["kind"] == "gt_pools":
            _absorb_gt(body, now, age_cut=bool(ep.get("age_cut")))
            if ep.get("rot"):
                _gt_cursor[0] = (_gt_cursor[0] + 1) % max(1, len(_gt_rotation()))
        elif ep["kind"] == "ds_pairs":
            _absorb_pairs(body, now)
        elif ep["kind"] == "ds_mints":
            mints = _mints_from_profiles(body)
            if mints:
                _hydrate_mints(s, mints, now)

    if _jup_enabled():
        try:
            _hydrate_pumpportal(s, now)                # PumpPortal launches, priced via Jupiter
        except Exception as e:                         # never let the fallback break a cycle
            _note("pumpportal", f"hydrate failed ({type(e).__name__})")

    tokens = _pool_tokens(now)
    for name, n in source_counts(tokens).items():
        LAST[name]["pools"] = n
    return tokens


def established_ok(t: dict) -> bool:
    """Is an over-age pool still alive enough to trade in the established lane?

    Only called for pools past ``SCAN["max_age_hours"]``. The floors are stricter
    than the launch floors on purpose: age is being forgiven, so depth and real
    activity have to earn it back. A dead 5-day-old launch fails all three.
    """
    if not ESTABLISHED.get("enabled", False):
        return False
    age = t.get("age_minutes")
    if age is None or age > ESTABLISHED["max_age_hours"] * 60:
        return False
    return (t.get("liquidity_usd", 0) >= ESTABLISHED["min_liquidity_usd"]
            and t.get("volume_h1", 0) >= ESTABLISHED["min_volume_h1_usd"]
            and (t.get("buys_h1", 0) + t.get("sells_h1", 0)) >= ESTABLISHED["min_trades_h1"])


def age_cut_minutes() -> float:
    """The widest age (in minutes) that may ENTER the candidate pool.

    The launch cut, widened to the established lane's cap when that lane is on.
    Used by the feed absorbers so an old-but-alive pool is not dropped before
    ``free_kill`` ever sees it -- otherwise the lane would be unreachable and the
    desk would look like it was trading it while silently discarding every pool.
    """
    cut = SCAN["max_age_hours"] * 60
    if ESTABLISHED.get("enabled", False):
        cut = max(cut, ESTABLISHED["max_age_hours"] * 60)
    if SCALP.get("enabled"):
        # the fast lane's own age window (scalp.max_age_minutes, up to 7 days) must be reachable too,
        # or a coin the lane would take is dropped before free_kill ever sees it
        cut = max(cut, float(SCALP.get("max_age_minutes") or 0))
    return cut


def _scalp_window(t: dict) -> bool:
    """True when the coin is inside the fast lane's age window (and the lane is on)."""
    if not SCALP.get("enabled"):
        return False
    age = t.get("age_minutes")
    if age is None:
        return False
    return SCALP["min_age_minutes"] <= age <= SCALP["max_age_minutes"]


def scalp_kill(t: dict) -> str | None:
    """Fast-scalp size / depth / volume gates, for a coin inside the scalp window.

    Active only when SCALP["enabled"] AND the coin is inside the age window. A
    coin outside that window is NOT a scalp rejection -- it belongs to the swing
    band, which has its own gates in free_kill(). That distinction is the fix for
    a real bug: the old version returned "scalp_age" for every older coin, so
    switching the scalp lane on silently switched the swing lane off.
    """
    if not _scalp_window(t):
        return None
    mcap = t.get("mcap_usd")
    if mcap is not None and not (SCALP["min_mcap_usd"] <= mcap <= SCALP["max_mcap_usd"]):
        return "scalp_mcap"
    liq = t.get("liquidity_usd")
    if liq is not None:
        if liq < SCALP["min_liquidity_usd"]:
            return "scalp_liquidity"
        # Upper bound too: a pool deeper than the cap has no 5m move left to
        # scalp, and the operator asked for a 5k-20k band specifically.
        cap = SCALP.get("max_liquidity_usd")
        if cap is not None and liq > cap:
            return "scalp_liquidity"
    # A 5-minute coin is judged on 5-minute volume, not on an hour it has not
    # lived through yet. This is why fresh launches used to die at "volume".
    if (t.get("volume_m5") or 0) < SCALP["min_volume_m5_usd"]:
        return "scalp_volume"
    return None


def _swing_kill(t: dict) -> str | None:
    """The swing band's age / liquidity / mcap / volume / activity gates."""
    if t["age_minutes"] < SWING["min_age_minutes"]:
        return "age"
    if t["age_minutes"] > SWING["max_age_hours"] * 60 and not established_ok(t):
        return "age"
    if t["liquidity_usd"] < SWING["min_liquidity_usd"]:
        return "liquidity"
    _liq_cap = SWING.get("max_liquidity_usd") or 0
    if _liq_cap and t["liquidity_usd"] > _liq_cap:
        return "liquidity"
    if t["volume_h1"] < SWING["min_volume_h1_usd"]:
        return "volume"
    if not SWING["min_mcap_usd"] <= t["mcap_usd"] <= SWING["max_mcap_usd"]:
        return "mcap"
    if t["buys_h1"] + t["sells_h1"] < SWING["min_trades_h1"]:
        return "trades"
    return None


def _shared_kill(t: dict) -> str | None:
    """Sanity checks that apply to every lane: don't chase a vertical, don't buy a honeypot."""
    if t.get("change_h1", 0) > SCAN["max_h1_change_pct"]:
        return "chase"
    if t["buys_h1"] and t["sells_h1"] / t["buys_h1"] < SCAN["min_sells_ratio_h1"]:
        return "no_sells"
    return None


def _free_kill(t: dict) -> str | None:
    """Pass one. Pure arithmetic on data we already hold. Returns the failed check or None.

    Two bands, each with its own age / liquidity / mcap / volume numbers:

      scalp - fresh launches inside SCALP's age window (only when the lane is on)
      swing - everything else, gated by SWING

    The band is chosen by AGE. A fresh coin that misses the scalp *band* (too big,
    too deep, too thin) falls through to the swing gates rather than being thrown
    away, so "both" mode really does run both lanes at once. With the scalp lane
    off this is exactly the old SCAN behaviour, because SWING is seeded from SCAN.
    """
    if _scalp_window(t):
        k = scalp_kill(t)
        if not k:
            return _shared_kill(t)
        # Too big / too deep for a scalp is not a rejection if the swing lane is
        # open and will take it. When swing refuses too, its reason is the more
        # useful one ("volume", "liquidity") than the scalp band label.
        if k in ("scalp_mcap", "scalp_liquidity") and SWING.get("enabled"):
            return _swing_kill(t) or _shared_kill(t)
        return k
    if not SWING.get("enabled"):
        return "age"          # swing lane off: nothing outside the scalp window trades
    return _swing_kill(t) or _shared_kill(t)


AGE_WHY: Counter = Counter()   # why coins were cut as "age", since the last funnel line (diagnostic only)


def age_cause(t: dict) -> str:
    """Which of the several things behind the single reject label "age" applied to this coin."""
    age = t.get("age_minutes")
    if age is None:
        return "unknown_age"
    if not SWING.get("enabled"):
        return "swing_lane_off"
    if age < SWING["min_age_minutes"]:
        return "too_young"
    max_min = SWING["max_age_hours"] * 60
    if age > max_min:
        if ESTABLISHED.get("enabled", False):
            if age > ESTABLISHED["max_age_hours"] * 60:
                return "older_than_%gd" % (ESTABLISHED["max_age_hours"] / 24)
            return "older_than_max_and_shallow"      # past the max age and below the established floors
        return "older_than_max"
    return "other"


def free_kill(t: dict) -> str | None:
    """See _free_kill. Also tallies the cause of every "age" cut so the funnel can show it."""
    k = _free_kill(t)
    if k == "age":
        try:
            AGE_WHY[age_cause(t)] += 1
        except Exception:
            pass
    return k


def kill_detail(k: str | None, t: dict) -> str:
    """One short phrase saying WHY a free_kill reason fired, for the log. Age is the confusing one:
    the same word covers a coin that is too young, too old, or any coin when the swing lane is off."""
    if k != "age":
        return ""
    age = t.get("age_minutes")
    if age is None:
        return "no age on the pool"
    def span(m: float) -> str:
        return f"{m:.0f}m" if m < 120 else (f"{m / 60:.1f}h" if m < 2880 else f"{m / 1440:.1f}d")
    if not SWING.get("enabled") and not _scalp_window(t):
        return f"{span(age)} old; swing lane is OFF so only the scalp window trades"
    if age < SWING["min_age_minutes"]:
        return f"too young: {span(age)} old, swing min {span(SWING['min_age_minutes'])}"
    cap = SWING["max_age_hours"] * 60
    if age > cap:
        if ESTABLISHED.get("enabled", False) and age <= ESTABLISHED["max_age_hours"] * 60:
            return (f"{span(age)} old (swing max {span(cap)}); established lane needs liq "
                    f"${ESTABLISHED['min_liquidity_usd']:,.0f}, vol ${ESTABLISHED['min_volume_h1_usd']:,.0f}, "
                    f"{ESTABLISHED['min_trades_h1']} trades/h (has ${t.get('liquidity_usd', 0):,.0f}, "
                    f"${t.get('volume_h1', 0):,.0f}, {t.get('buys_h1', 0) + t.get('sells_h1', 0)})")
        return f"too old: {span(age)}, max {span(cap)}"
    return f"{span(age)} old"


def liq_basis(source) -> str:
    """Which liquidity metric a token's `liquidity_usd` is. DexScreener's liquidity.usd is the pool's
    two-sided USD; Jupiter's `liquidity` is a different aggregate (about half of it on the pump pools
    sampled); GeckoTerminal's reserve_in_usd is its own number. Only the same basis may be compared."""
    return {"dexscreener": "dexscreener", "jupiter": "jupiter", "pumpportal": "jupiter",
            "geckoterminal": "geckoterminal", "demo": "demo"}.get(str(source or "").lower(), "unknown")


def _quote_from_pairs(pairs: list[dict], at: float | None = None) -> dict | None:
    sol = [p for p in pairs if (p.get("chainId") or "solana").lower() == "solana"] or list(pairs)
    if not sol:
        return None
    p = max(sol, key=lambda x: (x.get("liquidity") or {}).get("usd") or 0)
    vol = p.get("volume") or {}
    return {"price_usd": _f(p.get("priceUsd")),
            "liquidity_usd": _f((p.get("liquidity") or {}).get("usd")),
            "volume_h6": _f(vol.get("h6")), "volume_h24": _f(vol.get("h24")),
            "liq_source": "dexscreener", "at": time.time() if at is None else at}


def same_basis_quote(mint: str, basis: str, session: requests.Session | None = None,
                     now: float | None = None, fetch: bool = True) -> dict | None:
    """A quote whose liquidity is on `basis`, for a like-for-like comparison. Cheap by construction:
    the DexScreener pair cache or Jupiter row cache within LAST_GOOD["liq_max_age_s"], and for Jupiter
    one targeted refresh that goes through the Jupiter cooldown and token bucket (never while cooling).
    DexScreener is not re-asked (quote_many just did). None when there is no such read."""
    from config import LAST_GOOD
    now = time.time() if now is None else now
    age = float(LAST_GOOD.get("liq_max_age_s", 300))
    if basis == "dexscreener":
        row = _PAIR_CACHE.get(mint)
        if row and row.get("pairs") and now - float(row.get("at") or 0) <= age:
            return _quote_from_pairs(row["pairs"], at=row.get("at"))
    elif basis == "jupiter":
        row = _JUP_ROWS.get(mint)
        if row and now - row["at"] <= age:
            q = _quote_from_jup(row["row"], at=row["at"])
            if q:
                return q
        if fetch and _jup_enabled() and not host_cooling("jupiter", now):
            return _jup_quotes(session or requests.Session(), [mint], now).get(mint)
    return None


def quote_many(mints: list[str], session: requests.Session | None = None) -> dict[str, dict]:
    """Live quotes for open positions, batched (max 30) on /tokens/v1/solana/{mints}.

    Uses the short quote cache and the pair cache. If the endpoint is cooling or
    the DexScreener budget is empty, returns whatever is still cached so exits
    can keep working without a discovery call.
    """
    s = session or requests.Session()
    now = time.time()
    out: dict[str, dict] = {}
    need: list[str] = []
    seen: set[str] = set()
    for mint in mints:
        if not mint or mint.startswith("DEMO") or mint in seen:
            continue
        seen.add(mint)
        row = _QUOTE_CACHE.get(mint)
        if row and row["exp"] > now:
            out[mint] = row["q"]
            _record_quote_tick(mint, row["q"])
            continue
        pairs = cached_raw_pairs(mint, now)
        if pairs:
            q = _quote_from_pairs(pairs, at=(_PAIR_CACHE.get(mint) or {}).get("at"))
            if q:
                out[mint] = q
                _QUOTE_CACHE[mint] = {"exp": now + SCAN_FETCH["quote_ttl_s"], "q": q}
                _record_quote_tick(mint, q)
                continue
        need.append(mint)

    for i in range(0, len(need), 30):
        chunk = need[i:i + 30]
        ep = {
            "id": "ds:tokens-v1",
            "source": "dexscreener",
            "url": f"{DS_TOKENS_V1}/{','.join(chunk)}",
            "params": None,
            "label": f"tokens/v1 quotes n={len(chunk)}",
            "kind": "ds_pairs",
        }
        # The URL embeds the mint list, so this body must NOT go through the shared
        # endpoint cache: _EP_CACHE is keyed by endpoint id alone, and caching a
        # chunk of 30 mints under "ds:tokens-v1" served that same body to every
        # later quote for 90s. The mints in the new request were absent from the
        # cached body, _quote_from_pairs returned nothing, quote() returned None,
        # and the desk rejected the entry as "no_confirm_quote" — 156 times in a
        # row. Per-mint results are cached by _QUOTE_CACHE and _PAIR_CACHE below,
        # which are correctly keyed, so nothing is lost by fetching live here.
        body = _fetch_live(s, ep, now, positions=True)
        if body is None:
            # DexScreener cooling / 429: price from Jupiter, then any stale quote
            jq = _jup_quotes(s, chunk, now)
            for mint in chunk:
                if mint in jq:
                    out[mint] = jq[mint]
                    _QUOTE_CACHE[mint] = {"exp": now + SCAN_FETCH["quote_ttl_s"], "q": jq[mint]}
                    _record_quote_tick(mint, jq[mint])
                    continue
                stale = _QUOTE_CACHE.get(mint)
                if stale:
                    out[mint] = stale["q"]
            continue
        pairs = _pairs_from_body(body)
        _remember_pairs(pairs, now)
        by_mint: dict[str, list] = {}
        for p in pairs:
            mint = ((p.get("baseToken") or {}).get("address")) or ""
            if mint:
                by_mint.setdefault(mint, []).append(p)
        unpriced: list[str] = []
        for mint in chunk:
            q = _quote_from_pairs(by_mint.get(mint) or [], at=now)
            if not q:
                unpriced.append(mint)
                continue
            out[mint] = q
            _QUOTE_CACHE[mint] = {"exp": now + SCAN_FETCH["quote_ttl_s"], "q": q}
            _record_quote_tick(mint, q)
        if unpriced:
            # DexScreener answered 200 but has no pair for these mints (a brand-new or
            # PumpSwap pool it has not indexed yet). Before this, the only fallback ran when
            # the request FAILED, so such a position was priced from its own stale ENTRY quote
            # forever: Last == Entry, +0.00%, no exit ever fires. Ask Jupiter, then stale.
            jq = _jup_quotes(s, unpriced, now)
            for mint in unpriced:
                if mint in jq:
                    out[mint] = jq[mint]
                    _QUOTE_CACHE[mint] = {"exp": now + SCAN_FETCH["quote_ttl_s"], "q": jq[mint]}
                    _record_quote_tick(mint, jq[mint])
                    continue
                stale = _QUOTE_CACHE.get(mint)
                if stale:
                    out[mint] = stale["q"]
    return _overlay_live_prices(mints, out, now)


def _quote_from_jup(row: dict, at: float | None = None) -> dict | None:
    price = _f(row.get("usdPrice"))
    if price <= 0:
        return None
    return {"price_usd": price, "liquidity_usd": _f(row.get("liquidity")),
            "liq_source": "jupiter", "at": time.time() if at is None else at,
            "volume_h6": _jup_stats_vol(row.get("stats6h") or {}),
            "volume_h24": _jup_stats_vol(row.get("stats24h") or {}),
            "volume_m5": _jup_stats_vol(row.get("stats5m") or {})}


def _jup_quotes(s: requests.Session, mints: list[str], now: float) -> dict[str, dict]:
    """Jupiter prices for open positions when DexScreener is cooling. Fresh rows first."""
    out: dict[str, dict] = {}
    need = []
    for m in mints:
        row = _JUP_ROWS.get(m)
        if row and now - row["at"] <= SCAN_FETCH["quote_ttl_s"]:
            q = _quote_from_jup(row["row"], at=row["at"])
            if q:
                out[m] = q
                continue
        need.append(m)
    if need and _jup_enabled():
        body = _fetch_live(s, _jup_search_ep(need[:100], "jup:quotes", "jupiter search quotes"), now)
        if isinstance(body, list):
            _remember_jup(body, now)
            for row in body:
                m = row.get("id") if isinstance(row, dict) else None
                if m in need:
                    q = _quote_from_jup(row, at=now)
                    if q:
                        out[m] = q
    return out


def socials(mint: str, session: requests.Session | None = None) -> dict:
    """X / Telegram / site links as the project published them (DexScreener token info).
    Taken from the listing, never from a search: a search finds fan accounts."""
    now = time.time()
    pairs = cached_raw_pairs(mint, now)
    if pairs is None:
        quote_many([mint], session)
        pairs = cached_raw_pairs(mint) or []
    info = {}
    for p in pairs:
        if p.get("info"):
            info = p["info"]
            break
    if not info and mint in _JUP_ROWS:          # DexScreener cooling: the listing Jupiter returned
        row = _JUP_ROWS[mint]["row"]
        return {"x": row.get("twitter"), "telegram": row.get("telegram"),
                "website": row.get("website")}
    links = {x.get("type"): x.get("url") for x in info.get("socials", [])}
    sites = info.get("websites") or []
    return {"x": links.get("twitter"), "telegram": links.get("telegram"),
            "website": sites[0].get("url") if sites else None}



def _record_quote_tick(mint: str, q: dict) -> None:
    """Feed the ticket chart without an extra HTTP call."""
    if not q:
        return
    from desk import chart
    chart.record_tick(mint, q.get("price_usd"), q.get("volume_m5") or 0.0)


def _overlay_live_prices(mints: list[str], out: dict[str, dict], now: float) -> dict[str, dict]:
    """Replace a quote's price with the streamed one when a held coin traded in the last few seconds.

    Only the price moves: liquidity and volume still come from the REST quote, so every exit check
    that reads them is unchanged. Off (a no-op) unless FEED["trade_stream"] is on.
    """
    try:
        from desk import live_feed
        if not live_feed.enabled():
            return out
        for mint in mints:
            lp = live_feed.last_price(mint, now)
            if not lp:
                continue
            base = out.get(mint) or (_QUOTE_CACHE.get(mint) or {}).get("q")
            if base:
                out[mint] = {**base, "price_usd": lp, "live": True}
    except Exception:
        pass
    return out


def quote(mint: str, session: requests.Session | None = None) -> dict | None:
    """Live price and volume for an open position, from the deepest pair."""
    return quote_many([mint], session).get(mint)


# ---------- demo feed: transparent synthetic pools so the desk is alive off-hours ----------
_DEMO_NAMES = ["PEPEAI", "SOLCAT", "MOONRAT", "DEGENX", "BONK2", "WIFHAT", "TURBO", "GIGA",
               "SNIPER", "CHADFI", "LAMBO", "RUGPROOF", "ALPHA", "NOVA", "ZEROX"]
_DEMO_ADJ = ["ai", "sol", "moon", "degen", "bonk", "wif", "turbo", "giga", "chad", "lambo"]


def demo_tokens(n: int = 6, seed: int | None = None) -> list[dict]:
    """Deterministic-ish synthetic pools. Clearly tagged source='demo' so nothing pretends
    to be live market data. Used only when a live scan yields nothing usable."""
    rng = random.Random(seed if seed is not None else int(time.time() // 60))
    out = []
    for i in range(n):
        name = rng.choice(_DEMO_NAMES) + rng.choice(["", "2", "X", "AI", "INU"])
        price = round(rng.uniform(0.000002, 0.004), 9)
        liq = rng.uniform(4_000, 120_000)
        vol1 = rng.uniform(2_000, 300_000)
        buys = rng.randint(30, 900)
        sells = rng.randint(10, int(buys * 0.9) + 1)
        mcap = rng.uniform(12_000, 8_000_000)
        out.append({
            "mint": f"DEMO{i}{rng.randrange(10**6, 10**7)}pump",
            "symbol": name,
            "name": f"{name} / SOL",
            "pool": f"DEMOpool{i}",
            "dex": rng.choice(["pump-fun", "pumpswap", "raydium", "orca"]),
            "price_usd": price,
            "mcap_usd": round(mcap, 2),
            "liquidity_usd": round(liq, 2),
            "volume_m5": round(vol1 / rng.uniform(8, 40), 2),
            "volume_h1": round(vol1, 2),
            "volume_h6": round(vol1 * rng.uniform(2, 6), 2),
            "volume_h24": round(vol1 * rng.uniform(4, 12), 2),
            "buys_h1": buys, "sells_h1": sells,
            "buyers_h1": rng.randint(max(1, buys // 4), buys),
            "change_m5": round(rng.uniform(-25, 40), 2),
            "change_h1": round(rng.uniform(-60, 180), 2),
            "change_h6": round(rng.uniform(-70, 400), 2),
            "age_minutes": (age_m := round(rng.uniform(6, 500), 1)),
            "created_at": time.time() - age_m * 60,
            "source": "demo",
        })
    return out


def demo_quote(mint: str, last: float) -> dict:
    """Random-walk a demo position's price so exits have something to act on."""
    rng = random.Random(f"{mint}:{int(time.time() // 20)}")
    drift = rng.gauss(0.0, 0.06)
    price = max(1e-12, last * (1 + drift))
    return {"price_usd": price, "liquidity_usd": 50_000.0, "liq_source": "demo", "at": time.time(),
            "volume_h6": rng.uniform(500, 20_000), "volume_h24": rng.uniform(20_000, 120_000)}
