/* Control Tower. Polls /api/tower only while this tab is open. */
(function () {
  const root = document.getElementById("towerView");
  if (!root) return;

  const HEADS = {
    market: "/static/assets/heads/head_market_48.png",
    strategist: "/static/assets/heads/head_strategist_48.png",
    robot: "/static/assets/heads/head_robot_48.png",
    executor: "/static/assets/heads/head_executor_48.png",
    risk: "/static/assets/heads/head_risk_48.png",
  };

  let last = null;
  let tokenTab = "holders";
  let timer = null;
  let clock = null;
  let chartMint = "";
  let chartBars = null;

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

  const money = (n) => {
    const v = Number(n || 0);
    const body = Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return (v < 0 ? "-$" : "$") + body;
  };

  const mcap = (n) => {
    const v = Number(n);
    if (!isFinite(v) || v <= 0) return "—";
    if (v >= 1e9) return "$" + (v / 1e9).toFixed(2) + "B";
    if (v >= 1e6) return "$" + (v / 1e6).toFixed(2) + "M";
    if (v >= 1e3) return "$" + (v / 1e3).toFixed(1) + "K";
    return "$" + v.toFixed(0);
  };

  const rel = (sec) => {
    const s = Math.max(0, Math.round(sec));
    if (s < 60) return s + "s";
    const m = Math.floor(s / 60);
    if (m < 60) return m + "m";
    const h = Math.floor(m / 60);
    return h + "h " + (m % 60) + "m";
  };

  const hm = (ms) => new Date(ms).toLocaleTimeString("en-US", { hour12: false, hour: "2-digit", minute: "2-digit" });
  const $id = (id) => document.getElementById(id);
  const feedKey = (row) => {
    if (row && row.id) return "id:" + row.id;
    const t = (row && (row.ts || row.time || row.t)) || "";
    const k = (row && (row.kind || row.level || row.role || row.id)) || "";
    const msg = (row && (row.text || row.message || row.line)) || "";
    const sym = (row && (row.symbol || row.mint || "")) || "";
    return [t, k, msg, sym].join("|");
  };
  const dedupeFeed = (rows) => {
    const out = [];
    const seen = new Set();
    (rows || []).forEach((r) => {
      const k = feedKey(r);
      if (seen.has(k)) return;
      seen.add(k);
      out.push(r);
    });
    return out;
  };

  function shell() {
    root.innerHTML = `
      <div class="tw-banner" id="twBanner" hidden>
        <span id="twBannerText"></span>
        <button type="button" id="twReplay">Replay</button>
      </div>
      <div class="tw">
        <section class="tw-agents tw-agents-compact" id="twAgents" aria-label="Seats"></section>
        <section class="tw-center">
          <div class="tw-card tw-bot-card">
            <div class="tw-bot">
              <img class="tw-cat" src="/static/assets/cat-pixel/trader.gif" width="48" height="48" alt="Cat with a laptop" decoding="async">
              <div>
                <div class="tw-bot-top"><span class="name">Grok Bot</span></div>
                <div class="tw-bot-sub" id="twParked">desk log</div>
                <div class="tw-next" id="twNext" hidden><i class="dot"></i><span id="twNextText">next</span></div>
              </div>
            </div>
            <div class="tw-queue" id="twQueue" aria-label="Desk log"></div>
          </div>
        </section>
      </div>
      <div class="tw-foot">
        <span id="twFoot">Paper only · waiting for the loop</span>
        <button type="button" id="twDemo">Play sample night</button>
      </div>`;
    root.querySelector("#twReplay").onclick = () => postDemo({ enabled: true, replay: true });
    root.querySelector("#twDemo").onclick = () => postDemo({ enabled: !(last && last.demo) });
    root.querySelectorAll(".tw-tabs button").forEach((b) => {
      b.onclick = () => {
        tokenTab = b.dataset.tok;
        paintTabs();
        paintTokenBody();
      };
    });
  }

  async function postDemo(body) {
    try {
      await fetch("/api/tower/demo", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      await pull();
    } catch (e) { /* the next poll will show whatever the desk still has */ }
  }

  function badgeClass(text) {
    const t = String(text || "").toLowerCase();
    if (t.startsWith("on")) return "on";
    if (t.startsWith("hold")) return "hold";
    if (t.startsWith("ver")) return "verified";
    if (t.startsWith("done")) return "done";
    return "ready";
  }

  function paintAgents(d) {
    const host = root.querySelector("#twAgents");
    if (!host) return;
    const active = d.active_seat || "";
    host.innerHTML = (d.agents || []).map((a) => {
      const on = a.active || a.id === active || (a.id === "broker" && active === "executor");
      const metric = a.metric || "";
      const badge = on ? "now" : "";
      return `<article class="tw-agent-row${on ? " is-active" : ""}" style="--c:${esc(a.color)}" data-seat="${esc(a.id)}">
        <img class="tw-head" alt="" width="32" height="32" src="${HEADS[a.head] || HEADS.robot}">
        <span class="name">${esc(a.name)}</span>
        <span class="metric">${esc(metric)}</span>
        ${badge ? `<span class="tw-badge on">${badge}</span>` : ""}
      </article>`;
    }).join("");
  }

  function paintQueue(d) {
    const host = root.querySelector("#twQueue");
    const rows = dedupeFeed(d.log || d.queue || []).filter((a) => {
      const role = (a.role || "");
      const text = String(a.text || a.label || "");
      if (role === "executor" || role === "broker") return false;
      const low = text.toLowerCase();
      return !low.startsWith("click buy") && !low.startsWith("click sell") && !low.startsWith("bought ") && !low.startsWith("sold ");
    });
    if (!rows.length) {
      host.innerHTML = `<div class="tw-empty">Waiting for the loop.</div>`;
      return;
    }
    host.innerHTML = rows.map((a) => {
      const code = (a.role && {scanner:"SCN",chain:"CHN",dev:"DEV",meme:"MEM",analyst:"ANA",brain:"BRN",risk:"RSK",executor:"EXE",broker:"EXE"}[a.role])
        || (a.id || "").split("-")[0] || "";
      const label = a.label || a.text || "";
      return `<div class="tw-chip" style="--c:${esc(a.color)}">
      <span class="who">${esc(code)}</span>
      <span>${esc(label)}</span>
    </div>`;
    }).join("");
    host.scrollTop = host.scrollHeight;
  }

  function paintLog(d) {
    const host = root.querySelector("#twLog");
    const rows = dedupeFeed(d.readback || []);
    if (!rows.length) {
      host.innerHTML = `<li>Waiting for the paper loop.</li>`;
      return;
    }
    const nearBottom = host.scrollHeight - host.scrollTop - host.clientHeight < 36;
    host.innerHTML = rows.map((r) => `<li class="${esc(r.level || "ok")}">${esc(r.text)}</li>`).join("");
    if (nearBottom) host.scrollTop = host.scrollHeight;
  }

  function paintPositions(d) {
    const host = root.querySelector("#twPos");
    const rows = d.positions || [];
    if (!rows.length) {
      host.innerHTML = `<div class="tw-empty">No open paper positions.</div>`;
      return;
    }
    host.innerHTML = rows.map((p) => {
      const pnl = Number(p.pnl_usd || 0);
      const cls = pnl >= 0 ? "up" : "down";
      const sign = pnl >= 0 ? "+" : "";
      return `<div class="tw-pos">
        <span class="sym">${esc(p.symbol || "?")}</span>
        <span class="tag">open</span>
        <span class="pnl ${cls}">${sign}${money(pnl)}</span>
      </div>`;
    }).join("");
  }

  function paintTabs() {
    root.querySelectorAll(".tw-tabs button").forEach((b) => {
      const on = b.dataset.tok === tokenTab;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
  }

  function paintTokenBody() {
    const d = last;
    const host = root.querySelector("#twTab");
    if (!d) return;
    const tok = d.token;
    if (!tok) {
      host.innerHTML = `<div class="tw-empty">No coin on the cursor yet.</div>`;
      return;
    }
    if (tokenTab === "holders") {
      const bars = tok.holders;
      if (!bars) {
        host.innerHTML = `<div class="tw-empty">No holder read on this coin yet. The chain seat fills this when it actually looks.</div>`;
        return;
      }
      host.innerHTML = `<div class="tw-hold">${bars.map((b) => `<div class="tw-hold-row">
        <span>${esc(b.label)}</span>
        <div class="tw-hold-track"><span style="--w:${Math.max(0, Math.min(100, Number(b.pct) || 0))}%"></span></div>
        <span>${Number(b.pct || 0).toFixed(1)}%</span>
      </div>`).join("")}</div>`;
      return;
    }
    if (tokenTab === "trades") {
      const rows = tok.trades || [];
      if (!rows.length) {
        host.innerHTML = `<div class="tw-empty">No clicks on ${esc(tok.symbol || "this coin")} yet.</div>`;
        return;
      }
      host.innerHTML = `<ul class="tw-log">${rows.map((a) =>
        `<li>✓ ${esc(a.id)} ${esc(a.text)}</li>`).join("")}</ul>`;
      return;
    }
    if (!chartBars) {
      host.innerHTML = `<div class="tw-empty">Loading candles…</div>`;
      return;
    }
    if (!chartBars.length) {
      host.innerHTML = `<div class="tw-empty">No candles cached for this mint yet.</div>`;
      return;
    }
    const closes = chartBars.map((c) => Number(c.close ?? c.c ?? c[4] ?? 0)).filter((n) => n > 0);
    if (!closes.length) {
      host.innerHTML = `<div class="tw-empty">No candles cached for this mint yet.</div>`;
      return;
    }
    const lo = Math.min(...closes);
    const hi = Math.max(...closes);
    const span = hi - lo || hi || 1;
    host.innerHTML = `<div class="tw-bars">${closes.slice(-32).map((v) => {
      const h = Math.max(8, Math.round(((v - lo) / span) * 100));
      return `<i style="height:${h}%"></i>`;
    }).join("")}</div>`;
  }

  async function loadChart(mint) {
    if (!mint || String(mint).startsWith("DEMO")) {
      chartMint = mint || "";
      chartBars = [];
      if (tokenTab === "chart") paintTokenBody();
      return;
    }
    if (mint === chartMint && chartBars) return;
    chartMint = mint;
    chartBars = null;
    if (tokenTab === "chart") paintTokenBody();
    try {
      const r = await fetch("/api/chart?mint=" + encodeURIComponent(mint));
      const data = await r.json();
      if (chartMint !== mint) return;
      chartBars = data.candles || data.ohlc || data.bars || [];
    } catch (e) {
      chartBars = [];
    }
    if (tokenTab === "chart") paintTokenBody();
  }

  function paintClock() {
    if (!last || !last.window) return;
    const w = last.window;
    const now = Date.now();
    const start = Number(w.start) * 1000;
    const end = Number(w.end) * 1000;
    const span = Math.max(1, end - start);
    const p = Math.max(0, Math.min(1, (now - start) / span));
    const pct = (p * 100).toFixed(2) + "%";
    const track = $id("twTrack");
    if (track) track.style.setProperty("--p", pct);
    const startEl = $id("twStart");
    const endEl = $id("twEnd");
    if (startEl) startEl.textContent = hm(start);
    if (endEl) endEl.textContent = hm(end);
    const nowEl = $id("twNow");
    if (nowEl) {
      nowEl.textContent = hm(now);
      // The floating time sits on the start or end clock when the plane is at either end.
      nowEl.style.opacity = (p < 0.1 || p > 0.9) ? "0" : "1";
    }
    const ago = $id("twAgo");
    if (ago) ago.innerHTML = "Started <b>" + rel((now - start) / 1000) + "</b> ago";
    const left = (end - now) / 1000;
    const done = $id("twDone");
    if (done) done.innerHTML = left <= 0 ? "<b>Landed</b>" : "Done in <b>" + rel(left) + "</b>";
  }

  function paint(d) {
    last = d;
    const banner = root.querySelector("#twBanner");
    if (d.demo) {
      banner.hidden = false;
      root.querySelector("#twBannerText").textContent = d.demo_label || "DEMO REPLAY";
      root.querySelector("#twDemo").textContent = "Back to live book";
    } else {
      banner.hidden = true;
      root.querySelector("#twDemo").textContent = "Play sample night";
    }
    const setTxt = (id, v) => { const n = $id(id); if (n) n.textContent = v; };
    setTxt("twClicks", Number(d.clicks || 0).toLocaleString("en-US"));
    setTxt("twHolds", Number(d.holds || 0).toLocaleString("en-US"));
    setTxt("twRisk", Number(d.risk_first || 0).toLocaleString("en-US"));
    const coll = Number(d.collisions || 0);
    setTxt("twColl", String(coll));
    const collCard = $id("twCollCard");
    if (collCard) {
      collCard.classList.toggle("is-ok", coll === 0);
      collCard.classList.toggle("is-bad", coll > 0);
    }
    const parked = d.running ? "Paper loop running" : "Paper loop paused";
    setTxt("twParked", parked);
    const next = root.querySelector("#twNext");
    if (next) {
      if (d.next_name) {
        next.hidden = false;
        const agent = (d.agents || []).find((a) => a.id === d.next);
        next.style.setProperty("--c", agent ? agent.color : "#c084fc");
        const nt = root.querySelector("#twNextText");
        if (nt) nt.textContent = "next " + d.next_name;
      } else {
        next.hidden = true;
      }
    }
    paintAgents(d);
    paintQueue(d);
    paintClock();
    const footEl = root.querySelector("#twFoot");
    if (footEl) {
      const foot = d.running ? "Paper loop running" : "Paper loop paused";
      const cyc = d.cycle ? " · cycle " + d.cycle : "";
      footEl.textContent = (d.demo ? "Sample night · book untouched · " : "") + foot + cyc;
    }
  }

  function lastUsd(d) {
    const q = d.queue || [];
    for (let i = q.length - 1; i >= 0; i--) {
      if (q[i].role === "executor" && q[i].usd != null) return q[i].usd;
    }
    return null;
  }

  async function pull() {
    const r = await fetch("/api/tower", { headers: { Accept: "application/json" } });
    if (!r.ok) throw new Error(String(r.status));
    const data = await r.json();
    paint(data);
  }

  function visible() {
    return !root.hidden && !document.hidden;
  }

  function stop() {
    if (timer) { clearTimeout(timer); timer = null; }
  }

  function loop() {
    stop();
    if (!visible()) return;
    const started = Date.now();
    pull().catch(() => {
      const foot = root.querySelector("#twFoot");
      if (foot) foot.textContent = "Tower feed unavailable. The rest of the desk is unchanged.";
    }).finally(() => {
      if (!visible()) return;
      const took = Date.now() - started;
      // Live is the default tab now, so the Tower polls whenever the desk is open: gentler than
      // when it was its own tab (every 2s), and slower again when the server is slow.
      const wait = took > 8000 ? 15000 : took > 4000 ? 8000 : 5000;
      timer = setTimeout(loop, wait);
    });
  }

  function show() {
    if (!root.dataset.ready) {
      shell();
      root.dataset.ready = "1";
    }
    root.hidden = false;
    if (!clock) clock = setInterval(() => { if (visible()) paintClock(); }, 1000);
    loop();
  }

  function hide() {
    root.hidden = true;
    stop();
  }

  document.addEventListener("desk-tab", (e) => {
    if (e.detail === "live") show();
    else hide();
  });
  // pause while the page is in the background, resume when it is back
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stop();
    else if (!root.hidden) loop();
  });

  if (!root.hidden) show();
})();
