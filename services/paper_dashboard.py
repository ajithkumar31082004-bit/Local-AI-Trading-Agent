"""Mobile-friendly, self-contained HTML dashboard for tracking paper trading activity."""

PAPER_DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="color-scheme" content="light dark">
  <title>Paper Trading Dashboard — Local AI Trading Agent</title>
  <style>
    :root {
      --bg-light: #f4f6f9;
      --bg-dark: #0d1117;
      --surface-light: #ffffff;
      --surface-dark: #161b22;
      --border-light: #d0d7de;
      --border-dark: #30363d;
      --text-light: #1f2328;
      --text-dark: #e6edf3;
      --muted-light: #59636e;
      --muted-dark: #8b949e;
      --accent-light: #0969da;
      --accent-dark: #58a6ff;
      --win-light: #1a7f37;
      --win-dark: #3fb950;
      --loss-light: #cf222e;
      --loss-dark: #f85149;

      --bg: var(--bg-light);
      --surface: var(--surface-light);
      --border: var(--border-light);
      --text: var(--text-light);
      --muted: var(--muted-light);
      --accent: var(--accent-light);
      --win: var(--win-light);
      --loss: var(--loss-light);

      color-scheme: light dark;
      accent-color: var(--accent);
    }

    @media (prefers-color-scheme: dark) {
      :root {
        --bg: var(--bg-dark);
        --surface: var(--surface-dark);
        --border: var(--border-dark);
        --text: var(--text-dark);
        --muted: var(--muted-dark);
        --accent: var(--accent-dark);
        --win: var(--win-dark);
        --loss: var(--loss-dark);
      }
    }

    @supports (color: light-dark(white, black)) {
      :root {
        --bg: light-dark(var(--bg-light), var(--bg-dark));
        --surface: light-dark(var(--surface-light), var(--surface-dark));
        --border: light-dark(var(--border-light), var(--border-dark));
        --text: light-dark(var(--text-light), var(--text-dark));
        --muted: light-dark(var(--muted-light), var(--muted-dark));
        --accent: light-dark(var(--accent-light), var(--accent-dark));
        --win: light-dark(var(--win-light), var(--win-dark));
        --loss: light-dark(var(--loss-light), var(--loss-dark));
      }
    }

    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 1rem;
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }

    .container {
      max-inline-size: 980px;
      margin-inline: auto;
      display: grid;
      gap: 1rem;
    }

    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 0.75rem;
    }

    h1 {
      margin: 0;
      font-size: 1.35rem;
    }

    .badge {
      display: inline-block;
      padding: 0.2rem 0.6rem;
      border-radius: 999px;
      font-size: 0.75rem;
      font-weight: 700;
      border: 1px solid var(--accent);
      color: var(--accent);
    }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1rem;
    }

    .auth-row {
      display: flex;
      flex-wrap: wrap;
      gap: 0.5rem;
      align-items: center;
    }

    .auth-row input {
      flex: 1 1 220px;
      min-height: 40px;
      padding: 0.45rem 0.75rem;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      font-size: 0.95rem;
    }

    button {
      min-height: 40px;
      padding: 0.45rem 0.95rem;
      border-radius: 8px;
      border: 1px solid var(--accent);
      background: var(--accent);
      color: #ffffff;
      font-weight: 600;
      cursor: pointer;
    }

    button.secondary {
      background: transparent;
      color: var(--accent);
    }

    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
      gap: 0.75rem;
    }

    .kpi-label {
      color: var(--muted);
      font-size: 0.8rem;
      margin-bottom: 0.2rem;
    }

    .kpi-value {
      font-size: 1.35rem;
      font-weight: 700;
    }

    .pos { color: var(--win); }
    .neg { color: var(--loss); }
    .muted { color: var(--muted); font-size: 0.85rem; }

    progress {
      inline-size: 100%;
      block-size: 14px;
      margin-top: 0.5rem;
    }

    .table-wrapper {
      overflow: auto;
      max-inline-size: 100%;
      max-block-size: min(500px, 75vh);
      container-type: inline-size;
    }

    table {
      inline-size: 100%;
      border-collapse: separate;
      border-spacing: 0;
      font-size: 0.88rem;
    }

    caption {
      text-align: start;
      font-weight: 700;
      margin-bottom: 0.5rem;
    }

    thead {
      position: sticky;
      inset-block-start: 0;
      z-index: 1;
      background: var(--surface);
    }

    th, td {
      padding: 0.55rem 0.65rem;
      border-bottom: 1px solid var(--border);
      text-align: start;
      white-space: nowrap;
    }

    tbody th {
      position: sticky;
      inset-inline-start: 0;
      background: var(--surface);
      font-weight: 600;
    }

    @container (width < 600px) {
      table, caption, thead, tbody, tr, th, td {
        display: block;
      }
      caption {
        inline-size: 100%;
        white-space: normal;
      }
      thead {
        display: none;
      }
      tr {
        margin-block-end: 0.9rem;
        border: 1px solid var(--border);
        border-radius: 10px;
        overflow: hidden;
      }
      tbody th {
        position: sticky;
        inset-block-start: 0;
        z-index: 2;
        background: var(--bg);
      }
      table {
        --label-2: "Strategy";
        --label-3: "Dir";
        --label-4: "Status";
        --label-5: "Entry";
        --label-6: "Exit";
        --label-7: "P&L ($)";
        --label-8: "R";
        --label-9: "Exit Reason";
      }
      td:nth-child(2)::before { content: var(--label-2) ": "; color: var(--muted); }
      td:nth-child(3)::before { content: var(--label-3) ": "; color: var(--muted); }
      td:nth-child(4)::before { content: var(--label-4) ": "; color: var(--muted); }
      td:nth-child(5)::before { content: var(--label-5) ": "; color: var(--muted); }
      td:nth-child(6)::before { content: var(--label-6) ": "; color: var(--muted); }
      td:nth-child(7)::before { content: var(--label-7) ": "; color: var(--muted); }
      td:nth-child(8)::before { content: var(--label-8) ": "; color: var(--muted); }
      td:nth-child(9)::before { content: var(--label-9) ": "; color: var(--muted); }
    }
  </style>
</head>
<body>
  <main class="container">
    <header>
      <div>
        <h1>Paper Trading Dashboard</h1>
        <div class="muted" id="heartbeat">Waiting for API connection…</div>
      </div>
      <span class="badge">PAPER MODE</span>
    </header>

    <section class="card" id="auth-card">
      <form class="auth-row" id="auth-form">
        <label for="token-input" class="muted">API Key:</label>
        <input id="token-input" type="password" placeholder="Enter MONITORING_API_KEY" autocomplete="off" required>
        <button type="submit">Connect</button>
        <button type="button" class="secondary" id="refresh-btn">Refresh</button>
      </form>
      <div class="muted" id="error-msg" role="alert" style="margin-top:0.4rem;"></div>
    </section>

    <section class="card" id="milestone-card">
      <div style="display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:0.5rem;">
        <strong>30-Trade Review Milestone</strong>
        <span id="milestone-label" class="muted">0 / 30 closed (0.0%)</span>
      </div>
      <progress id="milestone-bar" max="30" value="0"></progress>
      <div class="muted" id="milestone-note" style="margin-top:0.35rem;">Automated email + Telegram alert triggers once closed paper trades reach 30.</div>
    </section>

    <section class="kpi-grid" aria-label="Paper trading key metrics">
      <div class="card"><div class="kpi-label">Win Rate</div><div class="kpi-value" id="kpi-wr">—</div><div class="muted" id="kpi-wl">0W / 0L</div></div>
      <div class="card"><div class="kpi-label">Profit Factor</div><div class="kpi-value" id="kpi-pf">—</div><div class="muted" id="kpi-open">0 open</div></div>
      <div class="card"><div class="kpi-label">Total R</div><div class="kpi-value" id="kpi-r">—</div><div class="muted" id="kpi-avgr">Avg 0.000R</div></div>
      <div class="card"><div class="kpi-label">Net P&amp;L ($)</div><div class="kpi-value" id="kpi-pnl">—</div><div class="muted" id="kpi-updated">—</div></div>
    </section>

    <section class="card">
      <div tabindex="0" role="region" aria-labelledby="trades-caption" class="table-wrapper">
        <table>
          <caption id="trades-caption">Recent Paper Trades (Auto-refresh every 30s)</caption>
          <thead>
            <tr>
              <th>Time</th>
              <th>Strategy</th>
              <th>Dir</th>
              <th>Status</th>
              <th>Entry</th>
              <th>Exit</th>
              <th>P&amp;L ($)</th>
              <th>R</th>
              <th>Exit Reason</th>
            </tr>
          </thead>
          <tbody id="trades-body">
            <tr><td colspan="9" class="muted">Connect with your Monitoring API key to load paper trades.</td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </main>

  <script>
    const TOKEN_KEY = "paper_dash_api_key";
    const tokenInput = document.getElementById("token-input");
    const errEl = document.getElementById("error-msg");
    const tradesBody = document.getElementById("trades-body");

    const savedToken = sessionStorage.getItem(TOKEN_KEY) || "";
    if (savedToken) tokenInput.value = savedToken;

    function fmtNum(val, digits = 2, prefix = "") {
      if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
      const n = Number(val);
      return prefix + n.toFixed(digits);
    }

    function fmtSigned(val, digits = 2, prefix = "") {
      if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
      const n = Number(val);
      return (n >= 0 ? "+" : "") + prefix + n.toFixed(digits);
    }

    function renderTrades(rows) {
      tradesBody.textContent = "";
      if (!rows || rows.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 9;
        td.className = "muted";
        td.textContent = "No paper trades logged yet. Waiting for Monday's session.";
        tr.appendChild(td);
        tradesBody.appendChild(tr);
        return;
      }

      for (const t of rows) {
        const tr = document.createElement("tr");
        const th = document.createElement("th");
        th.textContent = (t.timestamp || "").replace("T", " ").slice(0, 16) || `#${t.id ?? ""}`;
        tr.appendChild(th);

        const pnlNum = t.net_pnl_usd === null || t.net_pnl_usd === undefined ? null : Number(t.net_pnl_usd);
        const cells = [
          [t.strategy || "-", ""],
          [t.direction || "-", ""],
          [t.status || "-", ""],
          [fmtNum(t.entry_price, 2, "$"), ""],
          [fmtNum(t.exit_price, 2, "$"), ""],
          [fmtSigned(t.net_pnl_usd, 4, "$"), pnlNum === null ? "" : (pnlNum >= 0 ? "pos" : "neg")],
          [t.realized_r === null || t.realized_r === undefined ? "—" : `${fmtSigned(t.realized_r, 2)}R`, ""],
          [t.exit_reason || "-", ""],
        ];

        for (const [text, cls] of cells) {
          const td = document.createElement("td");
          td.textContent = text;
          if (cls) td.className = cls;
          tr.appendChild(td);
        }
        tradesBody.appendChild(tr);
      }
    }

    async function loadSummary() {
      const token = (tokenInput.value || "").trim();
      if (!token) return;
      errEl.textContent = "";

      try {
        const res = await fetch("/api/paper/summary", {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!res.ok) {
          throw new Error(res.status === 401 ? "Invalid API key (HTTP 401)." : `HTTP ${res.status}`);
        }
        sessionStorage.setItem(TOKEN_KEY, token);
        const data = await res.json();

        const target = data.target_trades || 30;
        const closed = data.closed_count || 0;
        document.getElementById("milestone-bar").max = target;
        document.getElementById("milestone-bar").value = Math.min(closed, target);
        document.getElementById("milestone-label").textContent = `${closed} / ${target} closed (${data.progress_pct.toFixed(1)}%)`;
        document.getElementById("milestone-note").textContent = data.milestone_alert_sent
          ? `Milestone alert sent at ${data.milestone_sent_at || "target reached"}. Ready for review!`
          : `${data.remaining_trades} more closed trade(s) until the automated email + Telegram alert triggers.`;

        document.getElementById("kpi-wr").textContent = `${data.win_rate_pct.toFixed(1)}%`;
        document.getElementById("kpi-wl").textContent = `${data.wins}W / ${data.losses}L`;
        document.getElementById("kpi-pf").textContent = Number(data.profit_factor || 0).toFixed(2);
        document.getElementById("kpi-open").textContent = `${data.open_count} open`;

        const rEl = document.getElementById("kpi-r");
        rEl.textContent = `${fmtSigned(data.total_r, 2)}R`;
        rEl.className = `kpi-value ${data.total_r >= 0 ? "pos" : "neg"}`;
        document.getElementById("kpi-avgr").textContent = `Avg ${fmtSigned(data.avg_r, 3)}R`;

        const pnlEl = document.getElementById("kpi-pnl");
        pnlEl.textContent = fmtSigned(data.total_net_pnl_usd, 4, "$");
        pnlEl.className = `kpi-value ${data.total_net_pnl_usd >= 0 ? "pos" : "neg"}`;
        document.getElementById("kpi-updated").textContent = `Updated ${new Date(data.generated_at).toLocaleTimeString()}`;

        const hb = data.heartbeat || {};
        document.getElementById("heartbeat").textContent = hb.status_line
          ? `${hb.status_line}${hb.updated_at ? " • " + new Date(hb.updated_at).toLocaleTimeString() : ""}`
          : "Connected — monitoring active.";

        renderTrades(data.recent_trades);
      } catch (err) {
        errEl.textContent = err.message || "Failed to load paper summary.";
      }
    }

    document.getElementById("auth-form").addEventListener("submit", (e) => {
      e.preventDefault();
      loadSummary();
    });
    document.getElementById("refresh-btn").addEventListener("click", loadSummary);

    if (savedToken) loadSummary();
    setInterval(() => {
      if (sessionStorage.getItem(TOKEN_KEY)) loadSummary();
    }, 30000);
  </script>
</body>
</html>
"""
