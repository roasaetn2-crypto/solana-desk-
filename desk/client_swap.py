"""Unsigned Jupiter swap for a wallet the user holds.

The server builds a quote and returns the unsigned transaction. It never
signs, never sees a secret, and never broadcasts. The autonomous agent must
not call this. AUTONOMOUS_LIVE stays false.
"""
from __future__ import annotations

import time

AUTONOMOUS_LIVE = False

SOL = "So11111111111111111111111111111111111111112"
QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
SWAP = "https://lite-api.jup.ag/swap/v1/swap"
MAX_SOL = 0.5
MAX_DAY_SOL = 1.0
_B58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")
_spent: dict[str, list] = {}


def caps() -> dict:
    return {"max_sol": MAX_SOL, "max_day_sol": MAX_DAY_SOL, "autonomous_live": False}


def _pubkey(s: str) -> bool:
    return isinstance(s, str) and 32 <= len(s) <= 44 and all(c in _B58 for c in s)


def _day_spent(user: str) -> float:
    day = time.strftime("%Y-%m-%d", time.gmtime())
    row = _spent.get(user)
    if not row or row[0] != day:
        return 0.0
    return float(row[1])


def note_spend(user: str, sol: float) -> None:
    """The client reports a signature it already got. This only raises the cap."""
    if not _pubkey(user):
        return
    try:
        sol = float(sol)
    except (TypeError, ValueError):
        return
    if sol <= 0:
        return
    day = time.strftime("%Y-%m-%d", time.gmtime())
    prev = _day_spent(user)
    _spent[user] = [day, prev + sol]


def build_unsigned(user: str, mint: str, side: str, sol=None, amount=None,
                   session=None, autonomous: bool = False) -> dict:
    if autonomous or AUTONOMOUS_LIVE:
        raise RuntimeError("the agent cannot send a live order")
    if not _pubkey(user):
        raise ValueError("a connected wallet is required")
    if not _pubkey(mint):
        raise ValueError("mint required")
    side = (side or "").lower()
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    if side == "buy":
        try:
            sol_amt = float(sol)
        except (TypeError, ValueError):
            raise ValueError("SOL amount required")
        if sol_amt <= 0:
            raise ValueError("SOL amount required")
        if sol_amt > MAX_SOL + 1e-9:
            raise ValueError(f"over the {MAX_SOL} SOL per-trade cap")
        if _day_spent(user) + sol_amt > MAX_DAY_SOL + 1e-9:
            raise ValueError(f"over the {MAX_DAY_SOL} SOL daily cap")
        raw = int(sol_amt * 1_000_000_000)
        inp, out = SOL, mint
    else:
        try:
            raw = int(amount)
        except (TypeError, ValueError):
            raise ValueError("token amount required")
        if raw <= 0:
            raise ValueError("token amount required")
        inp, out = mint, SOL
        sol_amt = None
    sess = session
    if sess is None:
        import requests
        sess = requests
    q = sess.get(QUOTE, params={
        "inputMint": inp, "outputMint": out, "amount": raw, "slippageBps": 100,
    }, timeout=12)
    q.raise_for_status()
    quote = q.json()
    if not isinstance(quote, dict) or not quote.get("outAmount"):
        raise RuntimeError("no quote")
    s = sess.post(SWAP, json={
        "quoteResponse": quote,
        "userPublicKey": user,
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
    }, timeout=12)
    s.raise_for_status()
    body = s.json()
    tx = body.get("swapTransaction") if isinstance(body, dict) else None
    if not isinstance(tx, str) or len(tx) < 20:
        raise RuntimeError("no unsigned transaction")
    return {
        "swapTransaction": tx,
        "signed": False,
        "side": side,
        "mint": mint,
        "amount": raw,
        "sol": sol_amt,
    }
