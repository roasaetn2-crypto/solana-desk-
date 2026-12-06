"""FastAPI server: the dashboard's window into the Solana Agent.

    ./run.sh                 # locked, random token printed
    ./run.sh mypassword      # locked with your token
    ./run.sh --open          # no lock at all

Access control
    Two ways in:

    1. A PAIRED DEVICE. Pair once with the key; that browser then holds a
       long-lived HttpOnly cookie and opens the desk with no key. This is
       how "only my phone gets in" works.
    2. THE KEY. Any other device can still get in by typing DESK_TOKEN.

    With no DESK_TOKEN the desk is open to anyone who can reach the port.

Endpoints
    GET  /                     the dashboard
    GET  /login                key form + "pair this device"
    POST /login                sets the master session cookie
    POST /pair                 pairs this browser as a device (needs the key)
    GET  /logout               clears both cookies
    GET  /devices              list paired devices, revoke them
    GET  /api/state            full agent + broker + event snapshot
    GET  /api/chart            OHLC for one ticket (query: mint, tf)
    GET  /api/tower            control-tower snapshot (paper visualization only)
    POST /api/tower/demo       toggle the labeled sample-night replay (book untouched)
    GET  /api/backtest         read-only gate replay over the journal (never changes settings)
    (boot)                    restores journal/ledger/intent from Turso when configured;
                              auto-starts the PAPER loop unless the operator paused it
    GET  /api/devices          paired device list (JSON)
    DELETE /api/devices/{id}   revoke one device
    POST /api/agent/start      start the background loop
    POST /api/agent/stop       pause the background loop
    POST /api/risk/continue    PAPER only: resume entries today after the 3% daily stop
    GET  /api/ai/status        Desk AI chat: keys present? limits (never key values)
    GET  /api/ai/history       Desk AI: persisted conversation (last ~50 messages)
    POST /api/ai/history       seed history if the server has none (from the phone cache)
    POST /api/ai/chat          Desk AI: advisory answer; may return PENDING setting proposals
    POST /api/ai/chat/clear    wipe the persisted Desk AI conversation
    POST /api/ai/recommend     Desk AI: recommend paper settings from recent performance (pending only)
    GET  /api/settings         every setting this session may propose: value, type, bounds.
                               An owner session also gets the owner-only registry (bankroll,
                               live caps, scam/dev kills, loop budgets); secrets never appear.
    GET  /api/proposals        pending + recent setting proposals
    POST /api/proposals        operator preset (scalper / swing / balanced) or explicit values
                               -> pending proposal (owner-only keys accepted only for an owner)
    POST /api/proposals/{id}/confirm   apply a proposal (re-validated, persisted, journaled)
    POST /api/proposals/{id}/reject    drop a proposal (journaled)
    POST /api/agent/step       run exactly one cycle (query: ?demo=1)
    POST /api/agent/reset      reset paper equity + bench + log
    GET  /api/mode             paper or live, caps, wallet, arming state
    POST /api/mode             switch mode (live needs the confirm phrase)
    POST /api/kill             trip the kill switch (close all, stop)
    DELETE /api/kill           clear the kill switch
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import hmac
import os
import re
import time
from pathlib import Path

from fastapi import Body, FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from desk.ops import KILL_FILE, load_env

# load_env() must run BEFORE anything imports desk.brain_advisor. That module
# reads BRAIN_GEMINI_MODEL / BRAIN_OPENROUTER_MODEL at import time to build its
# model list, so loading .env afterwards silently ignored the override and the
# desk kept calling the slow default model. Import order is load-bearing here.
load_env()

from desk import devices, keepalive, live_feed, meme_tactics, meminfo, pumpportal, store  # noqa: E402
from desk.solana_agent import SolanaAgent  # noqa: E402
from desk.store import restore as restore_store  # noqa: E402
from desk.intent import maybe_autostart  # noqa: E402

restore_store()

# When this process started. /api/health reports it so "the box slept" is a
# measurement (uptime reset) rather than an inference from a slow first request.
_BOOT = time.time()


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))

@asynccontextmanager
async def _lifespan(app):
    # Feed is independent of the trading loop so a deploy is not "off" until Start.
    pumpportal.start()
    live_feed.start()          # idle (no connection) until FEED trade_stream is on and a coin is held
    # PAPER only, and only if the operator did not pause the desk.
    maybe_autostart(agent)
    # Free plan sleeps after ~15 min idle; ping our own public URL.
    keepalive.start()
    yield
    keepalive.stop()
    pumpportal.stop()
    live_feed.stop()


app = FastAPI(title="AI Trading Desk \u2014 Solana Agent", version="1.3.0", lifespan=_lifespan)
agent = SolanaAgent()


WEB = Path(__file__).parent / "web"
app.mount("/static", StaticFiles(directory=WEB), name="static")


def _asset_version() -> str:
    """A cache-buster derived from the files themselves.

    The `?v=` strings in index.html used to be hand-edited, which meant every
    deploy shipped new HTML pointing at an OLD app.js: the browser served the
    cached script and new panels silently never appeared. Hashing the actual
    bytes makes a stale version impossible -- if the file changes, the URL
    changes, and the browser is forced to fetch it.
    """
    h = hashlib.sha256()
    for name in ("app.js", "styles.css", "tower.js", "tower.css", "dex.js", "dex.css"):
        f = WEB / name
        try:
            st = f.stat()
            h.update(f"{name}:{st.st_size}:{int(st.st_mtime)}".encode())
        except OSError:
            h.update(f"{name}:missing".encode())
    return h.hexdigest()[:10]

SESSION_COOKIE = "desk_session"
DEVICE_COOKIE = "desk_device"

DESK_TOKEN = os.environ.get("DESK_TOKEN", "").strip()
_SESSION = hashlib.sha256(("desk::" + DESK_TOKEN).encode()).hexdigest() if DESK_TOKEN else ""

# /api/store is here for the same reason /api/health is: it exists to answer
# "is my deployment actually persisting?", and requiring DESK_TOKEN to ask that
# means you cannot check the thing you are trying to verify. It returns table
# names and row counts only -- no rows, no keys, nothing that changes state.
PUBLIC_PATHS = {"/login", "/logout", "/pair", "/api/health", "/api/store"}


def _master(request: Request) -> bool:
    if not DESK_TOKEN:
        return True
    return hmac.compare_digest(request.cookies.get(SESSION_COOKIE, ""), _SESSION)


def _device(request: Request) -> dict | None:
    return devices.verify(request.cookies.get(DEVICE_COOKIE, ""))


def _authed(request: Request) -> bool:
    if not DESK_TOKEN:
        return True
    return _master(request) or _device(request) is not None


def _owner(request: Request) -> bool:
    """The owner is whoever has proved the desk key.

    Both ways in prove it: typing DESK_TOKEN at /login, and pairing a device
    (which also needs the key). So a signed-in browser and a paired phone are
    both owners and both see the full settings list. What "owner" buys is the
    owner-only registry -- the bankroll, the live caps, the scam/dev kills, the
    quote confirmation and the loop budgets -- which the Desk AI and an
    unauthenticated caller can never propose.

    It does NOT buy the two things nobody gets through this path: secrets (the
    module refuses them before any role check) and the mode switch (its own
    endpoint, which still demands the confirm phrase and live_mod.ready()).
    With no DESK_TOKEN the desk is open, so the open desk counts as the owner.
    """
    return _authed(request)


LOGIN_HTML = (WEB / "login.html").read_text(encoding="utf-8")


DEVICES_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<meta name="theme-color" content="#080c12" />
<title>Devices \u2014 Solana Desk</title>
<style>
  *{box-sizing:border-box}
  body{margin:0;background:#080c12;color:#e6edf5;padding:22px 16px 60px;
       font-family:Inter,system-ui,-apple-system,sans-serif}
  .wrap{max-width:640px;margin:0 auto}
  h1{font-size:17px;margin:0 0 4px}
  p.s{font-size:12px;color:#7d8ea3;margin:0 0 22px;line-height:1.5}
  .row{display:flex;align-items:center;gap:12px;background:#0d131b;border:1px solid #1c2735;
       border-radius:11px;padding:13px 15px;margin-bottom:9px}
  .row .n{font-weight:700;font-size:13.5px}
  .row .m{font-size:11px;color:#6b7c91;margin-top:2px}
  .row .sp{flex:1}
  .row form{margin:0}
  .rev{background:#1a1116;color:#ff4d6d;border:1px solid rgba(255,77,109,.3);
       border-radius:8px;padding:7px 12px;font-size:11.5px;font-weight:600;cursor:pointer;
       font-family:inherit}
  .empty{color:#5a6a7d;font-size:12.5px;padding:18px 0}
  a{color:#2ee59d;font-size:12.5px;text-decoration:none}
</style></head><body><div class="wrap">
  <h1>Paired devices</h1>
  <p class="s">These browsers open the desk without a key. Revoke any you do not recognise.</p>
  __ROWS__
  <p style="margin-top:26px"><a href="/">\u2190 back to the desk</a></p>
</div></body></html>"""


@app.middleware("http")
async def gate(request: Request, call_next):
    path = request.url.path
    if path in PUBLIC_PATHS or path.startswith("/static"):
        return await call_next(request)
    if _authed(request):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_form(error: int = 0):
    if not DESK_TOKEN:
        return RedirectResponse("/", status_code=303)
    body = LOGIN_HTML.replace(
        "__ERROR__", '<div class="err">Wrong key. Try again.</div>' if error else ""
    )
    return body


@app.post("/login", response_class=HTMLResponse)
def login_submit(token: str = Form("")):
    if not DESK_TOKEN:
        return RedirectResponse("/", status_code=303)
    if not hmac.compare_digest(token.strip(), DESK_TOKEN):
        return RedirectResponse("/login?error=1", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(SESSION_COOKIE, _SESSION, httponly=True, samesite="lax",
                    max_age=60 * 60 * 24 * 7)
    return resp


@app.post("/pair", response_class=HTMLResponse)
def pair_device(name: str = Form(""), token: str = Form("")):
    """Bind this browser to the desk. Requires the key once."""
    if not DESK_TOKEN:
        return RedirectResponse("/", status_code=303)
    if not hmac.compare_digest(token.strip(), DESK_TOKEN):
        return RedirectResponse("/login?error=1", status_code=303)
    raw, rec = devices.pair(name or "unnamed device")
    resp = RedirectResponse("/", status_code=303)
    # One year, HttpOnly: the token never touches JavaScript.
    resp.set_cookie(DEVICE_COOKIE, raw, httponly=True, samesite="lax",
                    max_age=60 * 60 * 24 * 365)
    resp.set_cookie(SESSION_COOKIE, _SESSION, httponly=True, samesite="lax",
                    max_age=60 * 60 * 24 * 7)
    print(f"[desk] paired device {rec['id']} \u2014 {rec['name']}")
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    resp.delete_cookie(DEVICE_COOKIE)
    return resp


@app.get("/devices", response_class=HTMLResponse)
def devices_page():
    rows = devices.listing()
    if not rows:
        body = '<div class="empty">No devices paired yet. Use \u201cPair this device\u201d on the login screen.</div>'
    else:
        body = "".join(
            f'<div class="row"><div><div class="n">{r["name"]}</div>'
            f'<div class="m">id {r["id"]} \u00b7 paired {r["created"][:10]} \u00b7 last seen {r["last_seen"][:16].replace("T", " ")}</div></div>'
            f'<div class="sp"></div>'
            f'<form method="post" action="/devices/{r["id"]}/revoke">'
            f'<button class="rev" type="submit">Revoke</button></form></div>'
            for r in rows
        )
    return DEVICES_HTML.replace("__ROWS__", body)


@app.post("/devices/{device_id}/revoke")
def revoke_device(device_id: str):
    devices.revoke(device_id)
    return RedirectResponse("/devices", status_code=303)


@app.get("/api/devices")
def api_devices():
    return {"devices": devices.listing()}


@app.delete("/api/devices/{device_id}")
def api_revoke(device_id: str):
    return {"ok": devices.revoke(device_id), "id": device_id}


@app.get("/")
def index():
    """Serve the shell with a live cache-buster and no-cache so a pull is visible."""
    try:
        html = (WEB / "index.html").read_text(encoding="utf-8")
    except OSError:
        return HTMLResponse("<h1>web/index.html missing</h1>", status_code=500)
    v = _asset_version()
    # Rewrite whatever version the file happens to carry with the real one.
    html = re.sub(
        r'(/static/(?:app\.js|styles\.css|tower\.js|tower\.css|dex\.js|dex\.css))\?v=[^"\']*',
        rf"\1?v={v}", html)
    return HTMLResponse(
        html,
        headers={
            # Revalidate every load. Costs a 304, never a stale panel.
            "Cache-Control": "no-cache, must-revalidate",
            "X-Desk-Assets": v,
        },
    )


@app.get("/api/state")
def state(request: Request):
    # status() hands back a shared, briefly-cached snapshot, so copy before
    # adding the per-caller access block. Mutating it in place would leak one
    # caller's identity (owner / device / open) into the next caller's response.
    snap = dict(agent.status())
    dev = _device(request)
    snap["access"] = {
        "locked": bool(DESK_TOKEN),
        "mode": "device" if dev else ("key" if _master(request) else "open"),
        "owner": _owner(request),
        "device": dev["name"] if dev else None,
        "paired_devices": devices.count(),
    }
    return JSONResponse(snap, headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/api/chart")
def chart(mint: str = "", tf: str = ""):
    return agent.chart(mint, tf or None)


@app.get("/api/tower")
def tower_state():
    """Control Tower. Paper visualization only — never a fill, never a signature."""
    return JSONResponse(agent.tower_view(), headers={"Cache-Control": "no-store, max-age=0"})


@app.post("/api/tower/demo")
def tower_demo(payload: dict = Body(...)):
    """Toggle the labeled sample-night replay. Does not touch the paper book."""
    from desk import tower
    if payload.get("replay"):
        on = tower.replay_demo()
        return {"ok": True, "demo": on, "replayed": on}
    on = tower.set_demo(bool(payload.get("enabled")))
    return {"ok": True, "demo": on}


_BACKTEST_CACHE: dict = {"t": 0.0, "data": None}


@app.get("/api/backtest")
def backtest():
    """Replay recorded tickets against other gate settings. Read-only; never applies a change."""
    now = time.time()
    cached = _BACKTEST_CACHE.get("data")
    if cached is not None and now - _BACKTEST_CACHE["t"] < 30:
        return cached
    from desk.backtest import report
    data = report()
    _BACKTEST_CACHE["t"] = now
    _BACKTEST_CACHE["data"] = data
    return data


def _build_id() -> str:
    """Short git commit of the code this process is running.

    The dashboard shows a build hash, and after a `git pull` the operator needs
    a way to prove the *running* process is the new code and not a stale
    supervisor. Render also injects RENDER_GIT_COMMIT, so prefer that there.
    """
    env = os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("DESK_BUILD")
    if env:
        return env[:10]
    try:
        import subprocess
        out = subprocess.run(
            ["git", "rev-parse", "--short=10", "HEAD"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True, text=True, timeout=2,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    return "unknown"


_BUILD = _build_id()


def _scalp_health() -> dict:
    """Geometry of the fast-scalp lane as this process loaded it.

    Reads config.SCALP live (env overrides are applied at import), so a
    `SCALP_ENABLED=1` in .desk_env shows up here the moment the desk restarts.
    """
    try:
        from config import SCALP
        return {
            "enabled": bool(SCALP.get("enabled")),
            "entry_mode": SCALP.get("entry_mode"),
            "max_hold_minutes": SCALP.get("max_hold_minutes"),
            "timeout_minutes": SCALP.get("timeout_minutes"),
            "min_age_minutes": SCALP.get("min_age_minutes"),
            "max_age_minutes": SCALP.get("max_age_minutes"),
            "mcap_band": [SCALP.get("min_mcap_usd"), SCALP.get("max_mcap_usd")],
            "min_liquidity_usd": SCALP.get("min_liquidity_usd"),
            "stop_pct": SCALP.get("stop_pct"),
            "tp1_at": SCALP.get("tp1_at"),
            "tp2_at": SCALP.get("tp2_at"),
        }
    except Exception as exc:  # never let health fail because of this
        return {"enabled": False, "error": str(exc)}


def _swing_health() -> dict:
    """Geometry of the swing lane as this process loaded it.

    Same idea as _scalp_health: the two bands are now independent, so the
    dashboard must be able to show which numbers each lane is really enforcing.
    """
    try:
        from config import EXITS, SWING
        return {
            "enabled": bool(SWING.get("enabled")),
            "min_age_minutes": SWING.get("min_age_minutes"),
            "max_age_hours": SWING.get("max_age_hours"),
            "mcap_band": [SWING.get("min_mcap_usd"), SWING.get("max_mcap_usd")],
            "liquidity_band": [SWING.get("min_liquidity_usd"), SWING.get("max_liquidity_usd")],
            "min_volume_h1_usd": SWING.get("min_volume_h1_usd"),
            "min_trades_h1": SWING.get("min_trades_h1"),
            "style": EXITS.get("style"),
            "stop_pct": (EXITS.get("profiles", {}).get("swing") or {}).get("stop_pct"),
            "tp1_at": (EXITS.get("profiles", {}).get("swing") or {}).get("tp1_at"),
            "tp2_at": (EXITS.get("profiles", {}).get("swing") or {}).get("tp2_at"),
        }
    except Exception as exc:
        return {"enabled": False, "error": str(exc)}


@app.get("/api/health")
def health():
    pp = pumpportal.health()
    return {
        "ok": True,
        # How long this process has been alive. Render's free plan stops the
        # container after ~15 min without inbound traffic, so a small uptime is
        # proof the box slept (or was redeployed) rather than a guess about it.
        "uptime_s": int(time.time() - _BOOT),
        # Which code is actually running. After a pull/repair the operator needs
        # to confirm the live process is the new commit, not a stale supervisor.
        "build": _BUILD,
        "booted_at": _iso(_BOOT),
        "keepalive": keepalive.status(),
        # The ladder in force, unauthenticated. /api/state needs the DESK_TOKEN,
        # which is exactly the thing you do not have when you are trying to work
        # out whether the desk is running the config you just pushed. Geometry
        # only: no keys, no positions, nothing that changes state.
        "exits": meme_tactics.ladder_info(),
        # The fast-scalp lane, unauthenticated, same reasoning as `exits`: when
        # you flip SCALP_ENABLED=1 in Termux you need a way to confirm the
        # running process actually picked it up. Geometry only, no state.
        "scalp": _scalp_health(),
        "swing": _swing_health(),
        # Whether this *process* actually saw the Turso vars and built the
        # schema. The Environment tab cannot tell you that; this can. Cheap:
        # no network, just the result of the boot-time restore.
        "store": store.status(),
        # Cgroup memory: the number the OOM killer actually acts on. Process
        # RSS alone hid the real cause (file cache from the journal), so this
        # is the honest read of how close the box is to 512 Mi.
        "mem": meminfo.cgroup(),
        "running": agent.running,
        "cycle": agent.cycle_no,
        "pumpportal": {
            "status": pp["status"],
            "connected": pp["connected"],
            "enabled": pp["enabled"],
            "received": pp["received"],
            "tracked": pp["tracked"],
            "reconnects": pp["reconnects"],
            "error": pp.get("error"),
        },
        "live_feed": live_feed.health(),
        "ai": _ai_health(),
        "desk": _desk_health(),
        "confirm": _confirm_health(),
    }


def _confirm_health() -> dict:
    """Confirmed scalp entry checklist: totals and the last candidates, pass/fail per check.
    Symbols and reasons only: no keys, no positions."""
    try:
        from config import CONFIRM, EXITS
        st = agent.confirm_stats
        return {
            "enabled": bool(CONFIRM.get("enabled", True)),
            "momentum_exit": bool(CONFIRM.get("momentum_exit", True)),
            "stop_fill_mode": EXITS.get("stop_fill_mode"),
            "checked": st.get("checked", 0), "passed": st.get("passed", 0),
            "failed_by": {k: v for k, v in st.items() if k.startswith("confirm_")},
            "recent": list(agent.confirm_recent)[:8],
        }
    except Exception as exc:  # never let health fail because of this
        return {"enabled": None, "error": str(exc)}


@app.get("/api/store")
def store_probe():
    """One real Turso round trip: which tables exist, how many journal rows.

    /api/health can only say the vars were seen by this process. This is the
    call that proves the token is accepted and the schema is actually there --
    an empty database and a working one are indistinguishable from the outside
    without it. Unauthenticated for the same reason /api/health is: you cannot
    check your own deployment if checking it requires the token you are trying
    to verify. Table names and row counts only; no rows, no keys.

    Cached for 30s inside store.probe() so this cannot be used to burn the
    free tier's quota with a loop.
    """
    return JSONResponse(store.probe(), headers={"Cache-Control": "no-store, max-age=0"})


def _desk_health() -> dict:
    """Where pools come from and the PAPER gate values actually live (after saved overrides).
    Numbers only: no keys, no wallet, nothing that changes state."""
    try:
        import config as c
        S, R, E, M = c.SCAN, c.RISK, c.EXITS, c.MEME
        st = agent.stats
        return {
            "data_source": agent.data_source,
            "last_cycle_at": agent.last_cycle_at,
            "mode": agent.mode,
            "gates": {
                "style": E.get("style", "both"),
                "min_age_minutes": S["min_age_minutes"], "max_age_hours": S["max_age_hours"],
                "min_liquidity_usd": S["min_liquidity_usd"], "min_volume_h1_usd": S["min_volume_h1_usd"],
                "min_mcap_usd": S["min_mcap_usd"], "min_trades_h1": S["min_trades_h1"], "pages": S["pages"],
                "max_open_positions": R["max_open_positions"], "max_risk_per_trade": R["max_risk_per_trade"],
                "max_daily_loss_pct": R["max_daily_loss_pct"],
                "max_daily_loss_usd": R.get("max_daily_loss_usd", 0.0),
                "min_paper_ticket_usd": c.PAPER["min_ticket_usd"],
                "fallback_stop_pct": E["stop_pct"], "fallback_max_hold_hours": E["max_hold_hours"],
                "scalp_stop_pct": E["profiles"]["scalp"]["stop_pct"],
                "scalp_max_hold_hours": E["profiles"]["scalp"]["max_hold_hours"],
                "swing_stop_pct": E["profiles"]["swing"]["stop_pct"],
                "swing_max_hold_hours": E["profiles"]["swing"]["max_hold_hours"],
                "scalp_timeout_hours": E["profiles"]["scalp"]["timeout_hours"],
                "swing_timeout_hours": E["profiles"]["swing"]["timeout_hours"],
                "breakeven_after_half": E.get("breakeven_after_half"),
                "runner_trail_pct": E.get("runner_trail_pct"), "runner_max_minutes": E.get("runner_max_minutes"),
                "min_community_score": M["min_community_score"], "analyst_min_score": c.ANALYST_VALID_SCORE,
            },
            "stats": {k: st.get(k, 0) for k in ("cycles", "seen", "free_rejects", "chain_rejects", "dev_rejects",
                                                "sec_rejects", "meme_rejects", "risk_rejects", "guard_rejects",
                                                "entries", "exits", "errors")},
            "open_positions": agent.broker.open_count(),
        }
    except Exception as e:  # health must never fail
        return {"error": type(e).__name__}


def _ai_health() -> dict:
    try:
        from desk import desk_chat
        return desk_chat.health()
    except Exception as e:  # health must never fail
        return {"error": type(e).__name__}


@app.get("/api/ai/status")
def ai_status():
    from desk import desk_chat
    return desk_chat.status()


@app.get("/api/ai/history")
def ai_history():
    """Persisted Desk AI conversation. Behind the same key / paired-device gate as chat."""
    from desk import chat_memory
    return {"ok": True, "messages": chat_memory.messages()}


@app.post("/api/ai/history")
def ai_history_seed(payload: dict = Body(None)):
    """Adopt the phone's cached chat only when the server has none (first run of this feature)."""
    from desk import chat_memory
    msgs = (payload or {}).get("messages") if isinstance(payload, dict) else None
    return {"ok": True, "messages": chat_memory.seed(msgs if isinstance(msgs, list) else [])}


@app.post("/api/ai/chat/clear")
def ai_chat_clear():
    """Wipe the persisted Desk AI conversation. Same auth as chat. Does not touch trades."""
    from desk import chat_memory
    chat_memory.clear()
    return {"ok": True, "messages": []}


@app.post("/api/ai/chat")
def ai_chat(payload: dict = Body(...)):
    """Desk AI. Advisory and read-only: it gets a whitelisted copy of the state, never the
    agent, so it cannot start, stop, trade, reset, kill or switch mode. Behind the same
    key / paired-device gate as Start and Pause; rate-limited per minute and per day."""
    from desk import desk_chat
    from desk import chat_memory
    q = str((payload or {}).get("message", ""))[:2000]
    if not q.strip():
        return JSONResponse({"ok": False, "error": "empty message"}, status_code=400)
    why = desk_chat.LIMITER.take()
    if why:
        return JSONResponse({"ok": False, "error": why}, status_code=429)
    from desk import settings as desk_settings
    pause = desk_chat.breaker_pause_command(q)
    if pause is not None:
        # "turn breaker pause on/off": no model, no key. Only a PENDING proposal; Confirm applies it.
        made = desk_settings.create_values({"breaker.cooldown_enabled": pause},
                                           title="Breaker pause " + ("on" if pause else "off"),
                                           source="desk_ai")
        word = "on" if pause else "off"
        if made.get("ok"):
            p = made["proposal"]
            out = {"ok": True, "agents": ["risk"], "proposals": [p], "dropped": [], "provider": None,
                   "source": "desk",
                   "reply": (f"Here's the change: breaker pause {word}. "
                             + ("The desk will keep trading through loss streaks (half size still applies)."
                                if not pause else "New buys pause after a loss streak.")
                             + " Nothing moves until you tap Confirm.")}
            agent.emit("info", f"Desk AI proposed breaker pause {word}; waiting for Confirm", stage="settings")
        else:
            out = {"ok": True, "agents": ["risk"], "proposals": [], "dropped": made.get("dropped") or [],
                   "provider": None, "source": "desk",
                   "reply": f"The breaker pause is already {word}. Nothing to change."}
        _remember_chat("user", q)
        _remember_chat("ai", out["reply"], out)
        return out
    client_hist = (payload or {}).get("history")
    client_hist = client_hist if isinstance(client_hist, list) else None
    server_hist = chat_memory.history_for_model()
    hist = server_hist or client_hist
    if client_hist and (not server_hist or len(client_hist) > len(server_hist)):
        hist = client_hist
    out = desk_chat.answer(q, agent.status(), hist,
                           settings=desk_settings.compact_for_ai())
    out = _with_proposals(out, "desk_ai")
    _remember_chat("user", q)
    if out.get("reply"):
        _remember_chat("ai", out.get("reply"), out)
    return out


def _remember_chat(role: str, text: str, out: dict | None = None) -> None:
    """Best-effort persist. Never raises into the chat response."""
    try:
        from desk import chat_memory
        msg = {"role": role, "text": text, "t": int(time.time() * 1000)}
        if out:
            if out.get("agents"):
                msg["agents"] = out["agents"]
            if out.get("provider"):
                msg["provider"] = out["provider"]
            if out.get("proposals"):
                msg["proposals"] = out["proposals"]
            if out.get("dropped"):
                msg["dropped"] = out["dropped"]
        chat_memory.append(msg)
    except Exception:
        pass


def _with_proposals(out: dict, source: str) -> dict:
    """Validate the model's raw suggestions and store them as ONE pending proposal. Never applies."""
    from desk import settings as desk_settings
    raw = out.pop("proposals", None) or []
    out["proposals"], out["dropped"] = [], []
    if raw:
        reason = " · ".join(x.get("reason", "") for x in raw if x.get("reason"))[:300]
        raw, preset = desk_settings.expand_style(raw)
        title = desk_settings.PRESETS[preset]["label"] if preset else "Desk AI suggestion"
        made = desk_settings.create(raw, reason or "Desk AI suggestion", source, title, preset=preset)
        if made.get("ok"):
            p = made["proposal"]
            out["proposals"] = [p]
            agent.emit("info", f"Desk AI proposed {len(p['changes'])} paper setting change(s); "
                               "waiting for Confirm", stage="settings")
        out["dropped"] = made.get("dropped") or (made.get("proposal") or {}).get("dropped") or []
    return out


@app.post("/api/ai/recommend")
def ai_recommend():
    """Desk AI recommends PAPER settings from recent paper results + backtest. Pending only."""
    from desk import desk_chat
    from desk import settings as desk_settings
    why = desk_chat.LIMITER.take()
    if why:
        return JSONResponse({"ok": False, "error": why}, status_code=429)
    st = agent.status()
    try:
        bt = backtest()
    except Exception:
        bt = None
    out = desk_chat.answer(desk_chat.RECOMMEND_Q, st, None, settings=desk_settings.compact_for_ai(),
                           perf=desk_chat.performance(st, bt))
    out = desk_chat.add_breaker_recommendation(out)
    out = _with_proposals(out, "recommend")
    _remember_chat("user", "Recommend settings")
    if out.get("reply"):
        _remember_chat("ai", out.get("reply"), out)
    return out


def _who(request: Request) -> str:
    dev = _device(request)
    if dev and not _master(request):
        return f"device:{dev['name']}"[:40]
    return "owner" if DESK_TOKEN else "open desk"


@app.get("/api/settings")
def get_settings(request: Request):
    from config import SCALP
    from desk import live as live_mod
    from desk import settings as desk_settings
    snap = desk_settings.snapshot(owner=_owner(request))
    groups = snap.get("groups") or {}
    # Live caps and live fees do nothing while live trading is switched off.
    if live_mod.LIVE_DISABLED:
        groups = {k: v for k, v in groups.items() if "Live" not in k}
    # While the fast scalp lane is on, it overwrites exits.scalp.* on every fill.
    # One ladder, one set of knobs.
    if SCALP.get("enabled"):
        groups = {
            k: [r for r in rows if not str(r.get("key", "")).startswith("exits.scalp.")]
            for k, rows in groups.items()
        }
        groups = {k: v for k, v in groups.items() if v}
    snap["groups"] = groups
    return snap


@app.get("/api/proposals")
def get_proposals():
    from desk import settings as desk_settings
    return desk_settings.listing()


@app.post("/api/proposals")
def new_proposal(request: Request, payload: dict = Body(...)):
    """Operator-made proposal from a preset button or an explicit value.

    Still needs Confirm. An owner session may name owner-only settings here;
    a paired device gets them dropped with a reason, exactly like the AI does.
    """
    from desk import settings as desk_settings
    payload = payload or {}
    owner = _owner(request)
    values = payload.get("values")
    if isinstance(values, dict) and values:
        out = desk_settings.create_values(values, str(payload.get("title") or "Operator change")[:80],
                                          owner=owner)
    else:
        preset = str(payload.get("preset", ""))[:20]
        out = desk_settings.create_preset(preset, "operator")
    return JSONResponse(out, status_code=200 if out.get("ok") else 400)


@app.post("/api/proposals/{pid}/confirm")
def confirm_proposal(pid: str, request: Request):
    from desk import settings as desk_settings
    who = _who(request)
    if desk_settings.proposal_owner(pid[:20]) and not _owner(request):
        return JSONResponse({"ok": False, "error": "this is an owner-only change; sign in with the desk key to confirm it"},
                            status_code=403)
    out = desk_settings.confirm(pid[:20], who)
    if out.get("ok"):
        agent.emit("warn", "settings confirmed by " + who + ": " + ", ".join(
            f"{a['label']} {a['from']} -> {a['to']}" for a in out["applied"]), stage="settings")
    return JSONResponse(out, status_code=200 if out.get("ok") else out.pop("code", 400))


@app.post("/api/proposals/{pid}/reject")
def reject_proposal(pid: str, request: Request):
    from desk import settings as desk_settings
    who = _who(request)
    out = desk_settings.reject(pid[:20], who)
    if out.get("ok"):
        agent.emit("info", f"settings proposal {out['proposal']['id']} rejected by {who}", stage="settings")
    return JSONResponse(out, status_code=200 if out.get("ok") else out.pop("code", 400))


@app.get("/api/mode")
def get_mode():
    return agent.mode_info()


@app.post("/api/mode")
def set_mode(payload: dict = Body(...)):
    return agent.set_mode(str(payload.get("mode", "")), str(payload.get("confirm", "")),
                          force=bool(payload.get("force", False)))


@app.get("/api/dex")
def dex_state():
    return agent.dex_view()


@app.post("/api/dex/strategy")
def dex_strategy(payload: dict = Body(...)):
    from desk import strategy as dex_strategy_mod
    book = "live" if payload.get("book") == "live" else "paper"
    saved = dex_strategy_mod.save_book(book, payload.get("profile") or {})
    return {"ok": True, "book": book, "profile": saved}


@app.post("/api/dex/paper-buy")
def dex_paper_buy(payload: dict = Body(...)):
    """Paper only. The tap still has to pass the strategy checks."""
    mint = str(payload.get("mint") or "")
    sol = payload.get("sol")
    try:
        sol_f = float(sol) if sol not in (None, "") else None
    except (TypeError, ValueError):
        sol_f = None
    return agent.paper_intent(mint, sol_f)


@app.post("/api/live/swap")
def live_swap(payload: dict = Body(...)):
    """Unsigned swap. The browser sends it to Phantom. Nothing is broadcast here."""
    from desk import client_swap
    if payload.get("autonomous"):
        return JSONResponse({"ok": False, "error": "the agent cannot send a live order"}, status_code=403)
    try:
        out = client_swap.build_unsigned(
            user=str(payload.get("user") or ""),
            mint=str(payload.get("mint") or ""),
            side=str(payload.get("side") or ""),
            sol=payload.get("sol"),
            amount=payload.get("amount"),
            autonomous=bool(payload.get("autonomous")),
        )
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception:
        return JSONResponse({"ok": False, "error": "no unsigned swap"}, status_code=502)
    return {"ok": True, **out}


@app.post("/api/agent/start")
def start():
    return agent.start()


@app.post("/api/agent/stop")
def stop():
    return agent.stop()


@app.post("/api/risk/continue")
def risk_continue():
    """Operator Continue after the 3% daily stop: PAPER only, today only, logged.
    Behind the same key / paired-device gate as Start and Pause."""
    r = agent.continue_today()
    return JSONResponse(r, status_code=200 if r.get("ok") else 409)


@app.post("/api/agent/step")
def step(demo: int = 0):
    return agent.run_once(force_demo=bool(demo))


@app.post("/api/agent/reset")
def reset():
    return agent.reset()


@app.post("/api/kill")
def kill():
    KILL_FILE.write_text("stop")
    agent.stop()
    return {"ok": True, "message": "kill switch tripped, agent stopped"}


@app.delete("/api/kill")
def clear_kill():
    if KILL_FILE.exists():
        KILL_FILE.unlink()
    return {"ok": True, "message": "kill switch cleared"}


if not DESK_TOKEN:
    print("[desk] WARNING: DESK_TOKEN is not set \u2014 this desk is OPEN to anyone who can reach the port.")
else:
    print(f"[desk] locked: key required, {devices.count()} device(s) paired.")
from desk import brain as _brain
from desk import live as _live
_ok, _why = _live.ready()
print(f"[desk] execution: paper by default. live signing: "
      f"{'available' if _ok else 'unavailable'} ({_why})")
print(f"[desk] brain: {_brain.describe()}" + (" (free)" if _brain.health()["free"] else ""))
from desk import analyst_ai as _analyst_ai
print(f"[desk] brain: paper analyst -> {_analyst_ai.describe('paper')}")
