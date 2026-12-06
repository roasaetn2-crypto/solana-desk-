/* DualDex shell. Paper fills come from the strategy loop. Live swaps are unsigned
   until Phantom signs them. This file never asks for a seed or a private key. */
(function () {
  const $ = (id) => document.getElementById(id);
  const SCREENS = [
    ["pulse", "Pulse", "⌁"],
    ["discover", "Discover", "◎"],
    ["trade", "Trade", "⇅"],
    ["agent", "Agent", "▣"],
    ["portfolio", "Portfolio", "◔"],
    ["chat", "Chat", "✎"],
  ];
  const state = {
    screen: localStorage.getItem("dex.screen") || "agent",
    sub: localStorage.getItem("dex.sub") || "live",
    live: localStorage.getItem("dex.live") === "1",
    data: null,
    draft: null,
    tf: "1h",
    sort: "liquidity",
    dir: "desc",
    filt: "all",
    pulse: "new",
    quick: localStorage.getItem("dex.quick") || "0.5",
    mint: localStorage.getItem("dex.mint") || "",
    open: "",
    sheet: false,
    q: "",
    wallet: localStorage.getItem("dex.wallet") || "",
    chatSeen: Number(localStorage.getItem("dex.chatSeen") || 0),
    editing: false,
    chart: null,
    chartTf: "1m",
    ma: false,
    mcapMode: false,
  };

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }
  function usd(n) {
    if (n == null || !isFinite(+n)) return "";
    const a = Math.abs(+n), s = +n < 0 ? "-" : "";
    if (a >= 1e6) return s + "$" + (a / 1e6).toFixed(1) + "M";
    if (a >= 1e3) return s + "$" + (a / 1e3).toFixed(1) + "K";
    return s + "$" + a.toFixed(a < 10 ? 2 : 0);
  }
  function soln(n, d) {
    if (n == null || !isFinite(+n)) return "—";
    return (+n).toFixed(d == null ? 3 : d);
  }
  function book() { return state.live ? "live" : "paper"; }
  function profile() {
    if (state.draft && state.draft._book === book()) return state.draft;
    return (state.data && state.data.strategy && state.data.strategy[book()]) || null;
  }
  function solPx() { return state.data && state.data.sol_usd; }

  function fee(notional) { return 0.001 + Math.max(0, notional) * 0.009; }
  function summarize(p) {
    if (!p) return null;
    const size = +p.size_sol, sell = +p.tp1_sell_pct / 100;
    const half = size * sell, rest = size - half;
    const tp1 = +p.tp1_pct / 100, tp2 = +p.tp2_pct / 100, sl = +p.sl_pct / 100;
    const buy = fee(size);
    const win = half * tp1 + rest * tp2 - (buy + fee(half * (1 + tp1)) + fee(rest * (1 + tp2)));
    const loss = size * sl + buy + fee(size * (1 - sl));
    const rt = 2 * fee(size);
    const day = +p.budget_sol * +p.day_loss_pct / 100;
    const px = solPx();
    const warns = [];
    if (+p.tp1_pct >= +p.tp2_pct) warns.push("TP1 is at or above TP2");
    if (+p.max_positions * size > +p.budget_sol + 1e-9) warns.push("max positions × size is over the budget");
    return {
      per: size + 0.001, loss, win, rt,
      rr: loss > 0 ? win / loss : null,
      be: loss > 0 && win > 0 ? loss / (loss + win) : null,
      day, stops: loss > 0 ? Math.round(day / loss) : null,
      px, warns,
      tp1leg: half * tp1 - 0.001, tp1out: half, tp2leg: rest * tp2 - 0.001,
      trail: +p.tp1_pct - +p.trail_pct, openMax: +p.max_positions * size,
    };
  }

  async function poll() {
    try {
      const r = await fetch("/api/dex");
      if (r.ok) state.data = await r.json();
    } catch (e) { /* next poll */ }
    if (!state.editing) render();
    setTimeout(poll, 4000);
  }

  function toast(msg) {
    let t = $("dexToast");
    if (!t) {
      t = document.createElement("div");
      t.id = "dexToast";
      t.style.cssText = "position:fixed;left:12px;right:12px;bottom:78px;background:#1a2030;color:#fff;padding:10px 12px;border-radius:12px;z-index:30";
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.hidden = false;
    setTimeout(() => { t.hidden = true; }, 3200);
  }

  function go(screen, mint) {
    state.screen = screen;
    if (mint) state.mint = mint;
    localStorage.setItem("dex.screen", screen);
    if (mint) localStorage.setItem("dex.mint", mint);
    state.editing = false;
    state.draft = null;
    if (screen === "chat") {
      state.chatSeen = Date.now();
      localStorage.setItem("dex.chatSeen", String(state.chatSeen));
    }
    render();
    if (screen === "trade") loadChart();
  }

  function unread() {
    const rows = (state.data && state.data.chat) || [];
    let n = 0;
    rows.forEach((m) => {
      if (m.kind === "guide" || !m.time) return;
      const ts = Date.parse(m.time);
      if (ts > state.chatSeen) n += 1;
    });
    return n;
  }

  function nav() {
    const n = unread();
    $("dexNav").innerHTML = SCREENS.map(([id, label, icon]) => {
      const on = state.screen === id ? " on" : "";
      const badge = id === "chat" && n ? `<span class="dex-badge">${n > 9 ? "9+" : n}</span>` : "";
      const glyph = id === "trade" ? `<span class="trade">${icon}</span>` : `<span>${icon}</span>`;
      return `<button type="button" class="${on}" data-go="${id}">${glyph}${esc(label)}${badge}</button>`;
    }).join("");
  }

  function sub() {
    const bar = $("dexSub");
    if (state.screen !== "agent") { bar.hidden = true; return; }
    bar.hidden = false;
    bar.innerHTML = ["live", "strategy", "log"].map((id) => {
      const label = id[0].toUpperCase() + id.slice(1);
      return `<button type="button" data-sub="${id}" class="${state.sub === id ? "on" : ""}">${label}</button>`;
    }).join("");
  }

  function top() {
    const d = state.data || {};
    const pill = $("dexSol");
    if (state.live) {
      pill.textContent = state.wallet ? "Wallet" : "Live";
      $("dexLive").hidden = false;
    } else {
      pill.textContent = d.equity != null ? usd(d.equity) : "Paper";
      $("dexLive").hidden = true;
    }
  }

  function letter(sym) {
    const s = (sym || "?").slice(0, 2).toUpperCase();
    return `<span class="letter">${esc(s)}</span>`;
  }
  function icon(src, sym) {
    if (src) return `<img class="avatar" alt="" src="${esc(src)}">`;
    return letter(sym);
  }

  function agentLive() {
    const d = state.data || {};
    const p = profile() || {};
    const wr = d.win_rate == null ? "—" : Math.round(d.win_rate * 100) + "%";
    const pnl = d.day_pnl == null ? "—" : usd(d.day_pnl);
    const poss = d.positions || [];
    const max = d.max_positions || p.max_positions || "—";
    const cands = (d.candidates || []).filter((c) => !state.q || (c.symbol || "").toLowerCase().includes(state.q));
    const rows = cands.map((c) => {
      const open = state.open === c.mint;
      const pill = c.fails ? `<span class="fail">${c.fails} fail${c.fails === 1 ? "" : "s"}</span>` : `<span class="pass">pass</span>`;
      const chips = open ? `<div class="chips">${(c.chips || []).map((ch) =>
        `<span class="chip ${ch.ok ? "ok" : "bad"}">${esc(ch.label)} ${esc(ch.value)}</span>`).join("")}
        <button type="button" class="btn ghost" data-trade="${esc(c.mint)}">Open</button></div>` : "";
      return `<div class="cand"><div class="who"><button type="button" data-exp="${esc(c.mint)}" style="display:flex;gap:8px;align-items:center;background:none;border:0;color:inherit;flex:1;text-align:left">
        ${icon(c.icon, c.symbol)}<span><b>${esc(c.symbol)}</b><div class="muted">${esc(c.mcap || "")} · ${esc(c.age || "")}</div></span></button>
        ${pill} <span class="score">${c.score == null ? "" : esc(c.score)}</span></div>${chips}</div>`;
    }).join("") || `<div class="empty">No candidates yet.</div>`;
    const pos = poss.length ? poss.map((p) =>
      `<div class="cand"><b>${esc(p.symbol)}</b> <span class="${p.pnl_pct >= 0 ? "green" : "red"}">${p.pnl_pct}%</span>
       <div class="muted">entry ${p.entry} · stop ${p.stop_price || "—"} · stage ${p.stage}</div></div>`).join("")
      : `<div class="empty">No positions. Press Start to run the agent.</div>`;
    return `<div class="card"><div class="row"><img class="dex-cat" src="/static/assets/cat-pixel/idle.gif" width="42" height="42" alt="">
      <div><b>${esc(p.label || "Balanced")}</b><div class="muted">Solana · paper</div></div>
      <button type="button" class="btn ${d.running ? "stop" : ""}" id="dexRun">${d.running ? "Stop" : "Start"}</button></div>
      <div class="stats"><div><span class="muted">PnL</span><b class="${(d.day_pnl || 0) >= 0 ? "green" : "red"}">${esc(pnl)}</b></div>
      <div><span class="muted">Win rate</span><b>${esc(wr)}</b></div>
      <div><span class="muted">Day loss</span><b>${d.day_pnl < 0 ? esc(usd(d.day_pnl)) : "$0"}</b></div></div></div>
      <div class="card"><div class="row"><b>Positions</b><span class="muted">${poss.length} / ${esc(max)}</span></div>${pos}</div>
      <div class="card"><div class="row"><b>Candidates</b><span class="muted">tap to see checks</span></div>${rows}</div>`;
  }

  function field(key, label, hint) {
    const p = profile() || {};
    return `<div class="field"><label><span>${esc(label)}${hint ? `<div class="note">${esc(hint)}</div>` : ""}</span>
      <input type="number" step="any" data-k="${key}" value="${esc(p[key])}"></label></div>`;
  }

  function agentStrategy() {
    const p = profile();
    if (!p) return `<div class="empty">Loading strategy…</div>`;
    const s = summarize(p);
    const px = s.px ? `SOL = $${s.px}` : "SOL price not in yet";
    const line = s.warns.length
      ? `<div class="warn">${s.warns.map(esc).join(" · ")}</div>`
      : `<div class="green">✓ Settings are consistent</div>`;
    const sum = `<div class="card"><div class="grid3">
      <div><div class="muted">Per entry</div><b>${soln(s.per)} SOL</b><div class="note">${s.px ? esc(usd(s.per * s.px)) : ""} fees incl.</div></div>
      <div><div class="muted">Loss at SL</div><b class="red">${soln(s.loss)}</b><div class="note">${s.px ? esc(usd(s.loss * s.px)) : ""}</div></div>
      <div><div class="muted">Win TP1+TP2</div><b class="green">+${soln(s.win)}</b><div class="note">${s.px ? esc(usd(s.win * s.px)) : ""}</div></div>
      </div><div class="grid3" style="margin-top:8px">
      <div><div class="muted">Reward : risk</div><b>${s.rr == null ? "—" : s.rr.toFixed(2)}</b><div class="note">break-even ${s.be == null ? "—" : Math.round(s.be * 100) + "%"}</div></div>
      <div><div class="muted">Fees round trip</div><b>${soln(s.rt, 4)}</b><div class="note">${s.rt && p.size_sol ? (s.rt / p.size_sol * 100).toFixed(1) : "—"}% of size</div></div>
      <div><div class="muted">Day limit</div><b>-${soln(s.day, 2)}</b><div class="note">≈ ${s.stops == null ? "—" : s.stops} stop-losses</div></div>
      </div>${line}<div class="note">${esc(px)} · P1 fees 0.001 SOL/tx + 0.9% · impact not included</div></div>`;
    const scans = ["new", "final", "migrated"].map((id) => {
      const label = { new: "New", final: "Final", migrated: "Migrated" }[id];
      const on = (p.scans || []).includes(id) ? "on" : "";
      return `<button type="button" class="pill ${on}" data-scan="${id}">${label}</button>`;
    }).join("");
    const presets = [["early", "Early"], ["final", "Final stretch"], ["migration", "Migration"], ["balanced", "Balanced"]]
      .map(([id, label]) => `<button type="button" class="pill ${p.id === id && !p.custom ? "on" : ""}" data-preset="${id}">${label}</button>`).join("");
    const form = `<div id="dexForm">
      <div class="pills">${presets}</div>
      <div class="muted">Scan</div><div class="pills">${scans}</div>
      ${sum}
      <details class="fold" open><summary>Entries & exits</summary>
        ${field("size_sol", "Size per entry", `≈ ${s.px ? usd(p.size_sol * s.px) : ""}`)}
        ${field("max_positions", "Max open positions", `${soln(s.openMax, 3)} SOL max`)}
        ${field("tp1_pct", "Take profit 1 %", `+${soln(s.tp1leg)} SOL`)}
        ${field("tp1_sell_pct", "Sell at TP1 %", `${soln(s.tp1out)} SOL out`)}
        ${field("tp2_pct", "Take profit 2 %", `+${soln(s.tp2leg)} SOL`)}
        ${field("sl_pct", "Stop loss %", `${soln(-s.loss)} SOL`)}
        ${field("trail_pct", "Trailing after TP1 %", `exit ≥ +${soln(s.trail, 0)}%`)}
        ${field("hold_min", "Max hold (min)")}
        ${field("min_score", "Min score", "/100")}
        ${field("cooldown_s", "Cooldown (sec)")}
        <div class="row"><span>Ask before each entry</span>
          <input type="checkbox" id="dexAsk" ${p.ask ? "checked" : ""}></div>
      </details>
      <details class="fold"><summary>Market filters <span class="muted">MC ${usd(p.mc_min)}–${usd(p.mc_max)} · liq ≥ ${usd(p.liq_min)}</span></summary>
        ${field("mc_min", "MC min $")} ${field("mc_max", "MC max $")} ${field("liq_min", "Min liquidity $")}
      </details>
      <details class="fold"><summary>Safety <span class="muted">Top10 ≤ ${p.top10_max}% · dev ≤ ${p.dev_max}% · snipers ≤ ${p.snipers_max}%</span></summary>
        ${field("top10_max", "Top 10 max %")} ${field("dev_max", "Dev max %")}
        ${field("snipers_max", "Snipers max %")} ${field("insiders_max", "Insiders max %")}
        ${field("bundlers_max", "Bundlers max %")}
        <div class="row"><span>Freeze revoked</span><input type="checkbox" id="dexFreeze" ${p.freeze_revoked ? "checked" : ""}></div>
        <div class="row"><span>Not rugged</span><input type="checkbox" id="dexRug" ${p.not_rugged ? "checked" : ""}></div>
      </details>
      <details class="fold"><summary>Risk limits <span class="muted">Budget ${p.budget_sol} SOL · day loss ${p.day_loss_pct}%</span></summary>
        ${field("budget_sol", "Budget SOL")} ${field("day_loss_pct", "Day loss %")}
      </details>
      <div class="row"><span class="note">Saved on this device · Solana</span>
        <button type="button" class="btn ghost" id="dexReset">Reset</button></div>
      </div>`;
    return form;
  }

  function agentLog() {
    const rows = ((state.data && state.data.chat) || []).filter((m) => m.kind !== "guide");
    const body = rows.map((m) => `<div class="chat-line"><span class="letter">${esc((m.name || "?").slice(0, 1))}</span>
      <div><div class="tag">${esc(m.name)} · ${esc(m.role)} · ${esc(m.time || "")}</div>
      <div class="bubble">${esc(m.text)}</div></div></div>`).join("") || `<div class="empty">No log lines yet.</div>`;
    return `<div class="card">${body}<button type="button" class="btn ghost" id="dexClassic">Classic desk</button></div>`;
  }

  function spark(closes) {
    if (!closes || closes.length < 2) return "";
    const w = 84, h = 32;
    const min = Math.min(...closes), max = Math.max(...closes);
    const up = closes[closes.length - 1] >= closes[0];
    const pts = closes.map((v, i) => {
      const x = (i / (closes.length - 1)) * w;
      const y = max === min ? h / 2 : h - ((v - min) / (max - min)) * (h - 4) - 2;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(" ");
    return `<svg class="spark" viewBox="0 0 ${w} ${h}"><polyline fill="none" stroke="${up ? "#3dff8a" : "#ff5d73"}" stroke-width="2" points="${pts}"/></svg>`;
  }

  function discover() {
    const rows = ((state.data && state.data.discover) || []).filter((r) => {
      if (state.q && !(r.symbol + " " + (r.title || "")).toLowerCase().includes(state.q)) return false;
      if (state.filt === "migrated") return r.lane === "migrated";
      if (state.filt === "bonding") return r.lane === "new" || r.lane === "final";
      return true;
    });
    const key = { liquidity: "liquidity_usd", mcap: "mcap_usd", age: "age_minutes", holders: "holders" }[state.sort];
    rows.sort((a, b) => {
      let av, bv;
      if (key) { av = a[key]; bv = b[key]; }
      else if (state.sort === "volume") {
        av = (a.windows[state.tf] || {}).volume; bv = (b.windows[state.tf] || {}).volume;
      } else if (state.sort === "txns") {
        av = (a.windows[state.tf] || {}).txns; bv = (b.windows[state.tf] || {}).txns;
      } else {
        const map = { "5m": "5m", "1h": "1h", "6h": "6h", "24h": "24h" };
        av = (a.windows[map[state.sort] || state.tf] || {}).change;
        bv = (b.windows[map[state.sort] || state.tf] || {}).change;
      }
      if (av == null && bv == null) return 0;
      if (av == null) return 1;
      if (bv == null) return -1;
      return state.dir === "asc" ? av - bv : bv - av;
    });
    const cards = rows.map((r) => {
      const w = r.windows[state.tf] || {};
      const ch = w.change == null ? "" : `<div class="${w.change >= 0 ? "green" : "red"}">${w.change > 0 ? "+" : ""}${w.change}%</div>`;
      const soc = r.socials ? `${r.socials.x ? " 𝕏" : ""}${r.socials.telegram ? " ✈" : ""}` : "";
      return `<div class="card dcard"><button type="button" data-trade="${esc(r.mint)}" style="background:none;border:0;color:inherit;text-align:left">
        <div class="row">${icon(r.icon, r.symbol)}<div style="flex:1"><b>${esc(r.symbol)}</b>
          <div class="muted">${esc(r.title || "")} ${esc(r.age || "")}${esc(soc)}</div></div>${spark(r.spark)}</div>
        <div class="cols"><div><b>${esc(usd(r.mcap_usd) || "—")}</b>${ch}</div>
          <div><b>${w.volume == null ? "—" : esc(usd(w.volume))}</b></div>
          <div><b>${w.txns == null ? "—" : esc(w.txns)}</b></div></div>
        </button><button type="button" class="qbuy" data-qb="${esc(r.mint)}">⚡ ${esc(state.quick)}</button></div>`;
    }).join("") || `<div class="empty">No coins in this filter.</div>`;
    const tfs = ["5m", "1h", "6h", "24h"].map((t) =>
      `<button type="button" class="pill ${state.tf === t ? "on" : ""}" data-tf="${t}">${t}</button>`).join("");
    const filts = [["all", "All"], ["migrated", "Migrated"], ["bonding", "Bonding"]].map(([id, label]) =>
      `<button type="button" class="pill ${state.filt === id ? "on" : ""}" data-filt="${id}">${label}</button>`).join("");
    const sortLabel = { liquidity: "Liquidity", mcap: "Market cap", age: "Age", volume: "Volume", txns: "Txns", holders: "Holders", "5m": "5m", "1h": "1h", "6h": "6h", "24h": "24h" }[state.sort];
    return `<h2>Discover</h2>
      <div class="row"><input id="dexName" class="dex-search" placeholder="Filter by name" value="${esc(state.q)}" style="flex:1">
      <div class="pills">${filts}</div></div>
      <div class="pills">${tfs}</div>
      <div class="row"><button type="button" class="pill" id="dexSort">Sort ${esc(sortLabel)}</button>
        <button type="button" class="pill" id="dexDir">${state.dir === "desc" ? "High → low" : "Low → high"}</button>
        <input id="dexQuick" type="number" step="0.01" value="${esc(state.quick)}" style="width:70px" aria-label="Quick buy SOL"></div>
      ${cards}${state.sheet ? sheet() : ""}`;
  }

  function sheet() {
    const opts = [["age", "Age"], ["mcap", "Market cap"], ["liquidity", "Liquidity"], ["volume", "Volume"],
      ["txns", "Txns"], ["holders", "Holders"], ["5m", "5m"], ["1h", "1h"], ["6h", "6h"], ["24h", "24h"]];
    return `<div class="sheet" id="dexSheet"><div class="panel">${opts.map(([id, label]) =>
      `<button type="button" data-sort="${id}">${label}<span>${state.sort === id ? "●" : "○"}</span></button>`).join("")}</div></div>`;
  }

  function pulse() {
    const p = (state.data && state.data.pulse) || { new: [], stretch: [], migrated: [], counts: {} };
    const c = p.counts || {};
    const tabs = [["new", "New Pairs", c.new], ["stretch", "Final Stretch", c.stretch], ["migrated", "Migrated", c.migrated]];
    const bar = tabs.map(([id, label, n]) =>
      `<button type="button" class="pill ${state.pulse === id ? "on" : ""}" data-pulse="${id}">${label} ${n == null ? "" : n}</button>`).join("");
    const rows = (p[state.pulse] || []).map((r) => {
      const pressure = (r.buys != null && r.sells != null && r.buys + r.sells > 0)
        ? `<div class="hbar"><span style="width:${Math.round(100 * r.buys / (r.buys + r.sells))}%"></span></div>` : "";
      const bits = [
        r.age_s != null ? r.age_s + "s" : "",
        r.mcap_usd != null ? usd(r.mcap_usd) : "",
        r.volume_m5 != null ? "V " + usd(r.volume_m5) : "",
        r.tx != null ? "TX " + r.tx : "",
        r.holders != null ? r.holders + " holders" : "",
        r.dev_pct != null ? "dev " + r.dev_pct + "%" : "",
        r.bonding_pct != null ? "bond " + r.bonding_pct + "%" : "",
      ].filter(Boolean).join(" · ");
      return `<div class="card"><div class="row"><button type="button" data-trade="${esc(r.mint)}" style="background:none;border:0;color:inherit;text-align:left;flex:1">
        <b>${esc(r.symbol || r.mint.slice(0, 4))}</b><div class="muted">${esc(bits)}</div>${pressure}</button>
        <button type="button" class="qbuy" data-qb="${esc(r.mint)}">⚡ ${esc(state.quick)}</button></div></div>`;
    }).join("") || `<div class="empty">Nothing in this feed yet.</div>`;
    return `<div class="pills">${bar}</div>${rows}`;
  }

  function trade() {
    const mint = state.mint;
    const row = ((state.data && state.data.discover) || []).find((r) => r.mint === mint) || {};
    const ch = state.chart;
    const candles = (ch && ch.candles) || [];
    const closes = candles.map((c) => c.c).filter((n) => n);
    let series = state.mcapMode && row.mcap_usd && row.price_usd ? closes.map((c) => c * (row.mcap_usd / row.price_usd)) : closes;
    const svg = series.length > 1 ? spark(series).replace("spark", "spark").replace('class="spark"', 'width="100%" height="140"') : `<div class="empty">No candles for this frame.</div>`;
    const tabs = (ch && ch.tabs) || ["15s", "30s", "1m", "5m"];
    const tf = tabs.map((t) => `<button type="button" class="pill ${state.chartTf === t ? "on" : ""}" data-ctf="${esc(t)}">${esc(t)}</button>`).join("");
    const pos = ((state.data && state.data.positions) || []).find((p) => p.mint === mint);
    return `<div class="card"><div class="row">${icon(row.icon, row.symbol || mint)}
      <div><b>${esc(row.symbol || "Token")}</b><div class="muted">${esc(row.lane || "")} ${esc(row.age || "")}</div></div></div>
      <div class="stats"><div><span class="muted">Price</span><b>${row.price_usd || (pos && pos.last) || "—"}</b></div>
      <div><span class="muted">MCap</span><b>${esc(usd(row.mcap_usd) || "—")}</b></div>
      <div><span class="muted">Liq</span><b>${esc(usd(row.liquidity_usd) || "—")}</b></div></div></div>
      <div class="pills">${tf}
        <button type="button" class="pill ${state.ma ? "on" : ""}" id="dexMa">MA</button>
        <button type="button" class="pill ${state.mcapMode ? "on" : ""}" id="dexMcap">MCap</button></div>
      <div class="card">${svg}${state.ma && series.length >= 7 ? `<div class="note">MA ${esc((series.slice(-7).reduce((a, b) => a + b, 0) / 7).toFixed(4))}</div>` : ""}</div>
      <div class="note">${state.live ? `Live cap ${state.data && state.data.live_caps ? state.data.live_caps.max_sol : 0.5} SOL per trade. You approve each swap in Phantom.` : "Paper mode. A buy still has to pass the strategy checks."}</div>
      <div class="trade-bar">
        <button type="button" class="btn" id="dexBuy">Buy ${esc(state.quick)} SOL</button>
        <button type="button" class="btn sell" id="dexSell">Sell</button>
      </div>`;
  }

  function portfolio() {
    const d = state.data || {};
    const poss = (d.positions || []).map((p) =>
      `<div class="cand"><b>${esc(p.symbol)}</b> <span class="${(p.pnl_pct || 0) >= 0 ? "green" : "red"}">${p.pnl_pct}%</span>
       <div class="muted">entry ${p.entry} · value ${usd(p.value)}</div></div>`).join("") || `<div class="empty">No open paper positions.</div>`;
    const hist = (d.closed || []).map((c) =>
      `<div class="cand"><b>${esc(c.symbol)}</b> <span class="${(c.pnl_usd || 0) >= 0 ? "green" : "red"}">${usd(c.pnl_usd)}</span>
       <div class="muted">${c.entry != null ? "entry " + c.entry + " · " : ""}${esc(c.reason || "")}</div></div>`).join("")
      || `<div class="empty">No closed trades yet.</div>`;
    return `<div class="card"><div class="muted">Paper balance</div><b style="font-size:28px">${usd(d.equity) || "—"}</b>
      <div class="note">Day ${usd(d.day_pnl) || "—"} · live wallet stays separate</div></div>
      <div class="card"><b>Open</b>${poss}</div>
      <div class="card"><b>History</b>${hist}</div>`;
  }

  function chat() {
    const rows = (state.data && state.data.chat) || [];
    const body = rows.map((m) => {
      const who = m.who || "cat";
      const guide = m.kind === "guide" ? `<span class="tag guide">Guide</span>` : "";
      return `<div class="chat-line"><span class="letter icon ${esc(who)}">${esc((m.name || "?").slice(0, 1))}</span>
        <div><div class="tag">${esc(m.name)} · ${esc(m.role)} ${guide} ${esc(m.time ? m.time.slice(11, 16) : "")}</div>
        <div class="bubble">${esc(m.text)}</div></div></div>`;
    }).join("") || `<div class="empty">No messages yet.</div>`;
    return `<div class="card"><b>Agent chat</b><div class="note">Guide lines are explanations. Everything else is a real desk event.</div></div>${body}`;
  }

  function render() {
    top();
    nav();
    sub();
    const main = $("dexMain");
    const html = {
      agent: () => state.sub === "strategy" ? agentStrategy() : state.sub === "log" ? agentLog() : agentLive(),
      discover, pulse, trade, portfolio, chat,
    }[state.screen] || agentLive;
    if (state.screen === "agent" && state.sub === "strategy" && state.editing && $("dexForm")) {
      return;
    }
    main.innerHTML = html();
    bind();
  }

  function bind() {
    document.querySelectorAll("[data-go]").forEach((b) => b.onclick = () => go(b.dataset.go));
    document.querySelectorAll("[data-sub]").forEach((b) => b.onclick = () => {
      state.sub = b.dataset.sub;
      localStorage.setItem("dex.sub", state.sub);
      state.editing = false;
      state.draft = null;
      render();
    });
    document.querySelectorAll("[data-exp]").forEach((b) => b.onclick = () => {
      state.open = state.open === b.dataset.exp ? "" : b.dataset.exp;
      render();
    });
    document.querySelectorAll("[data-trade]").forEach((b) => b.onclick = () => go("trade", b.dataset.trade));
    document.querySelectorAll("[data-qb]").forEach((b) => b.onclick = (ev) => {
      ev.stopPropagation();
      quick(b.dataset.qb);
    });
    const run = $("dexRun");
    if (run) run.onclick = async () => {
      const path = state.data && state.data.running ? "/api/agent/stop" : "/api/agent/start";
      await fetch(path, { method: "POST" });
      poll();
    };
    const classic = $("dexClassic");
    if (classic) classic.onclick = () => {
      delete document.body.dataset.shell;
      let back = $("backToDex");
      if (!back) {
        back = document.createElement("button");
        back.id = "backToDex";
        back.type = "button";
        back.textContent = "DualDex";
        back.className = "btn";
        document.querySelector(".topbar")?.prepend(back);
        back.onclick = () => { document.body.dataset.shell = "dex"; render(); };
      }
    };
    document.querySelectorAll("[data-preset]").forEach((b) => b.onclick = () => applyPreset(b.dataset.preset));
    document.querySelectorAll("[data-scan]").forEach((b) => b.onclick = () => toggleScan(b.dataset.scan));
    document.querySelectorAll("[data-k]").forEach((inp) => {
      inp.onfocus = () => { state.editing = true; };
      inp.onchange = () => saveField(inp.dataset.k, inp.value);
    });
    const ask = $("dexAsk");
    if (ask) ask.onchange = () => saveField("ask", ask.checked);
    const fr = $("dexFreeze");
    if (fr) fr.onchange = () => saveField("freeze_revoked", fr.checked);
    const rug = $("dexRug");
    if (rug) rug.onchange = () => saveField("not_rugged", rug.checked);
    const reset = $("dexReset");
    if (reset) reset.onclick = () => applyPreset((profile() && profile().id) || "balanced");
    document.querySelectorAll("[data-tf]").forEach((b) => b.onclick = () => { state.tf = b.dataset.tf; render(); });
    document.querySelectorAll("[data-filt]").forEach((b) => b.onclick = () => { state.filt = b.dataset.filt; render(); });
    const sort = $("dexSort");
    if (sort) sort.onclick = () => { state.sheet = true; render(); };
    const dir = $("dexDir");
    if (dir) dir.onclick = () => { state.dir = state.dir === "desc" ? "asc" : "desc"; render(); };
    document.querySelectorAll("[data-sort]").forEach((b) => b.onclick = () => {
      state.sort = b.dataset.sort; state.sheet = false; render();
    });
    const sheetEl = $("dexSheet");
    if (sheetEl) sheetEl.onclick = (ev) => { if (ev.target === sheetEl) { state.sheet = false; render(); } };
    document.querySelectorAll("[data-pulse]").forEach((b) => b.onclick = () => { state.pulse = b.dataset.pulse; render(); });
    const name = $("dexName");
    if (name) name.oninput = () => { state.q = name.value.toLowerCase(); };
    const quickIn = $("dexQuick");
    if (quickIn) quickIn.onchange = () => {
      state.quick = quickIn.value;
      localStorage.setItem("dex.quick", state.quick);
    };
    document.querySelectorAll("[data-ctf]").forEach((b) => b.onclick = () => {
      state.chartTf = b.dataset.ctf; loadChart();
    });
    const ma = $("dexMa");
    if (ma) ma.onclick = () => { state.ma = !state.ma; render(); };
    const mc = $("dexMcap");
    if (mc) mc.onclick = () => { state.mcapMode = !state.mcapMode; render(); };
    const buy = $("dexBuy");
    if (buy) buy.onclick = () => doBuy();
    const sell = $("dexSell");
    if (sell) sell.onclick = () => doSell();
    const search = $("dexSearch");
    if (search && !search.dataset.bound) {
      search.dataset.bound = "1";
      search.oninput = () => { state.q = search.value.toLowerCase(); if (state.screen !== "agent" || state.sub !== "strategy") render(); };
    }
  }

  async function saveField(key, value) {
    const base = Object.assign({ custom: true }, profile() || {});
    base[key] = value;
    base._book = book();
    state.draft = base;
    state.editing = false;
    await fetch("/api/dex/strategy", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ book: book(), profile: base }),
    });
    render();
  }

  async function applyPreset(id) {
    state.editing = false;
    const r = await fetch("/api/dex/strategy", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ book: book(), profile: { id, custom: false } }),
    });
    const j = await r.json();
    state.draft = null;
    if (state.data && state.data.strategy) state.data.strategy[book()] = j.profile;
    render();
  }

  function toggleScan(id) {
    const p = Object.assign({ custom: true }, profile() || {});
    const set = new Set(p.scans || []);
    if (set.has(id)) set.delete(id);
    else set.add(id);
    if (!set.size) set.add(id);
    p.scans = [...set];
    p.custom = true;
    saveField("scans", p.scans);
    state.draft = p;
  }

  async function quick(mint) {
    if (state.live) { state.mint = mint; return doBuy(); }
    const r = await fetch("/api/dex/paper-buy", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ mint, sol: +state.quick }),
    });
    const j = await r.json();
    toast(j.ok ? "Paper buy sent" : (j.error || "Not filled"));
  }

  async function connect() {
    const p = (window.phantom && window.phantom.solana) || (window.solana && window.solana.isPhantom ? window.solana : null);
    if (!p) {
      location.href = "https://phantom.app/ul/browse/" + encodeURIComponent(location.href) + "?ref=solana-desk";
      return null;
    }
    const res = await p.connect();
    state.wallet = res.publicKey.toString();
    localStorage.setItem("dex.wallet", state.wallet);
    return p;
  }

  async function doBuy() {
    if (!state.live) return quick(state.mint);
    const provider = await connect();
    if (!provider) return;
    const r = await fetch("/api/live/swap", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ user: state.wallet, mint: state.mint, side: "buy", sol: +state.quick }),
    });
    const j = await r.json();
    if (!j.swapTransaction) { toast(j.error || "No swap"); return; }
    await sign(provider, j.swapTransaction);
  }

  async function doSell() {
    if (!state.live) { toast("Paper sells are the agent's TP, stop, and max hold."); return; }
    toast("Sell needs the token amount from your wallet. Open Phantom to close it.");
  }

  async function sign(provider, b64) {
    const { VersionedTransaction } = await import("https://esm.sh/@solana/web3.js@1.95.8");
    const raw = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
    const tx = VersionedTransaction.deserialize(raw);
    const sig = await provider.signAndSendTransaction(tx);
    toast("Submitted " + (sig.signature || "signature"));
  }

  async function loadChart() {
    if (!state.mint) { render(); return; }
    try {
      const r = await fetch("/api/chart?mint=" + encodeURIComponent(state.mint) + "&tf=" + encodeURIComponent(state.chartTf));
      if (r.ok) state.chart = await r.json();
    } catch (e) { state.chart = null; }
    if (state.screen === "trade") render();
  }

  $("dexSol").onclick = () => {
    state.live = !state.live;
    localStorage.setItem("dex.live", state.live ? "1" : "0");
    state.draft = null;
    render();
  };
  $("dexGet").onclick = () => { state.live = true; localStorage.setItem("dex.live", "1"); connect(); };

  if (location.hash === "#classic") delete document.body.dataset.shell;
  poll();
})();
