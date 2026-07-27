# Oracle 23ai Monitor

A **FastAPI service** that exposes the full diagnostic surface of a fleet of Oracle Database containers. Runs on **port 8000** and provides a single-page dashboard for:

- **Real-time metrics** — load profile, waits, top SQL, ASH, SGA/PGA
- **Tuning** — Tanel Poder / SQLd360 / myfav script library + AI advisor
- **AWR auto-analyzer** — drop an AWR HTML, get a health score and color-coded recommendations
- **OS commands advisor** — cd / ls / df / free / top / vmstat with AI suggestions
- **Alert log analyzer** — read errors, AI analysis, trace-file download
- **Storage, partitions, blocking, server health, reports, tunas360** — all under one roof
- **Ollama-backed chatbot** with optional DB context

## 🚀 Quick start

```bash
# 1. Install Python 3.9+ (Homebrew: brew install python@3.11)
# 2. Extract / clone
git clone https://github.com/jeyram-cloud/oracle_monitoring_1.git
cd oracle_monitoring_1

# 3. Bootstrap venv and start (one command)
./run.sh
```

The service is then reachable at **http://localhost:8000/**.

## 📋 Requirements

- Python 3.9+
- An Oracle Database (any of: 11g / 12c / 19c / 21c / 23ai, free or paid)
- (Optional) [Ollama](https://ollama.com) for AI features — `brew install ollama && ollama pull llama3 && ollama pull qwen2.5-coder:14b`
- (Optional) Docker Desktop if you want a local Oracle 23ai free container

Python deps (installed by `run.sh`):

```
fastapi==0.115.6
uvicorn[standard]==0.34.0
oracledb==2.5.1
jinja2==3.1.5
plotly==5.24.1
pandas==2.2.3
```

## 🧠 Pages

| Page | URL |
|---|---|
| Dashboard | `/` |
| Top activities | `/top` |
| SQL Plan | `/sql/plan` |
| SQL Console | `/sql/console` |
| Tuning | `/sql/plan` → Tuning |
| Server Health | `/server_health` |
| Storage | `/storage` |
| Partitions | `/partitions` |
| Blocking | `/blocking` |
| Alert Log | `/alert_log` |
| Alerts | `/alerts` |
| Reports | `/reports` |
| Tunas360 | `/tunas360` |
| OS Commands | `/os_commands` |
| AWR Auto-Analyzer | `/awr` |
| Chat (Ollama) | `/chat` |

Append `?container=<id>` to switch the active database.

## 🔌 API surface

80+ routes defined in `app/main.py`. Highlights:

| Endpoint | Description |
|---|---|
| `GET /api/metrics` | All 37 dashboard widgets (JSON) |
| `GET /api/top/waits`, `/api/top/sqls` | Top wait events + SQL |
| `GET /api/ash/{category}` | ASH data per category |
| `GET /api/storage/overview` | Tablespaces, datafiles |
| `GET /api/partitions/tables` | List partitioned tables + subpartitions + stats |
| `GET /api/blocking/tree` | Blocker → waiter hierarchy |
| `GET /api/alert_log/summary` | Errors in alert log |
| `POST /api/awr/parse` | Parse AWR HTML → structured dict |
| `POST /api/awr/analyze` | LLM analysis with health score + recommendations |
| `GET /api/os_commands/catalog` | List available OS commands |
| `GET /api/chat/widget/ask` | Chat with optional DB context |

## 🧩 Container registry

Each monitored database is one row in `containers.db` (SQLite). Register with:

```bash
curl -X POST http://localhost:8000/api/containers \
  -H 'content-type: application/json' \
  -d '{
    "id": "free23c",
    "display_name": "Local Free 23c",
    "host": "localhost",
    "port": 1521,
    "service_name": "FREEPDB1",
    "username": "sys",
    "password": "Welcome123",
    "mode": 1,
    "env": "dev",
    "tags": ["dev","oracle23ai"]
  }'
```

`mode` values: `0`=NORMAL, `1`=SYSDBA, `2`=SYSOPER, `3`=SYSBACKUP.

## 🛠️ Layout

```
oracle_monitoring/
├── app/
│   ├── main.py                    9 252 lines — all routes
│   ├── server_health_runner.py    xt_scripts/server loader
│   ├── tuning_runner.py           SQL*Plus directive stripping
│   ├── script_library.py          FTS index over sqldb360/xt/tpt/myfav
│   ├── alerts_catalog.py
│   ├── server_health_catalog.py
│   ├── tuning_catalog.py
│   ├── reports/                   cscripts catalog + runner
│   ├── tunas360/                  sections + snapshot
│   └── tuning_scripts/            (drop your own .sql here)
├── templates/                     16 Jinja2 pages
├── static/                        glass.css + chatbot widget
├── .github/copilot-instructions.md
├── AGENTS.md                      developer guide
├── REGISTRY.md                    container-registry guide
├── requirements.txt
├── run.sh                         bootstrap + start
└── .gitignore
```

## 🐛 Troubleshooting

- `uvicorn: command not found` — `source .venv/bin/activate` first
- `/healthz` 200 but pages 500 — no container registered yet
- AI features return prose instead of JSON — Ollama not running or context too small; restart Ollama
- Pages blank / CSS missing — `static/glass.css` is missing or unreadable

## 📜 License

MIT (or your preferred license — TBD).

---

## 📋 Complete Feature Inventory (the 14 sections)

This repository includes every feature of the dashboard at `http://localhost:8000/`. After cloning and running, you will have:

### 1. Top URL Pill (fixed, top-center)
Glass pill that shows `🔗 http://localhost:8000/?container=default ⧉`. Click → copies the URL to the clipboard (flashes green ✓ Copied to clipboard).

### 2. Header Bar (top of the main area)
- **Title**: 🟢 pulsing dot + "Oracle 23ai Monitor — {active_container}"
- **JSON API** link → `/api/metrics?container=…`
- **Health** link → `/healthz?container=…`
- **ASH Analytics** anchor → `#ash-analytics`
- **SQL Tuning** anchor → `#sql-tuning` (orange)
- **🔄 Refresh Now** button → instant fetch (re-renders every chart, no full page reload)
- **⏱ Auto-refresh: ON / OFF** toggle → persists in `localStorage`
- **Interval select**: 5s / 10s / 30s / 60s (picking a new value also re-enables auto-refresh)
- **Last update: HH:MM:SS AM/PM** clock — pulses on each refresh
- **🌙/☀️ Theme toggle** — light/dark (persists; all Plotly charts re-paint in matching palette)

### 3. Left Sidebar (sticky)

**3.1 Containers**
- Environment groups (`dev`, `prod`) auto-derived from each container's `env` field
- Container cards (clickable full row): dot • name • host:port/service • tags
- Container picker `<select>` — "— select —" + all DBs; onchange submits the form
- **Start / Restart / Stop** buttons for the active container (calls `containerAction()` API)

**3.2 Tools (16 links, each color-coded)**
| Icon | Page | Path |
|---|---|---|
| ⌨️ | SQL Console | `/sql/console` |
| 🔧 | SQL Tuning | `/sql/tuning` (note: actual route is `/sql/plan`) |
| 💾 | Storage | `/storage` |
| 🧩 | Partitions | `/partitions` |
| 📦 | Tablespace Alerts | `/alerts/ts` |
| 🧱 | Blocking | `/blocking` |
| 🩺 | Server Health | `/server_health` |
| ⚡ | Top Activities | `/top` |
| 🚨 | Alerts | `/alerts` |
| 🚨 | Alert Log | `/alert_log` |
| 🐚 | OS Commands | `/os_commands` |
| 🧪 | AWR Analyzer | `/awr` |
| 📈 | tunas360 | `/tunas360` |
| 📑 | Reports | `/reports` |
| 🤖 | AI Assistant | `/chat` |

**3.3 JSON link**: `JSON: /api/containers` (new tab)

### 4. Main Content — 8 sections, 39 metric cards total

Each card has a **⛶ Maximize** button (top-right, appears on hover) that pops the card to a fullscreen overlay.

- **4.1 Instance & Database** — 4 cards (Instance, Db Info, Memory Target, Parameters)
- **4.2 Storage & Space** — 7 cards (Tablespaces, Datafiles, Temp Usage, Ts Free Space, Tablespace Files, Undo Usage, Redo Log)
- **4.3 Activity & Sessions** — 8 cards (Sessions, Cursors Open, Long Ops, Blocking Locks, Users, Users Count, Tables Count, Invalid Objects)
- **4.4 Performance & Waits** — 6 cards (Top Waits, Wait Classes, Resmgr, Redo Switches, Arch Dest, System Stats)
- **4.5 Memory & SQL** — 6 cards (Sga Components, Pga Stats, Db Cache Advice, Pga Target Advice, Shared Pool Miss, Sql Count)
- **4.6 Top Segments & SQL** — 6 cards (Largest Tables, Largest Indexes, Largest Lobs, Top Sql By Elapsed, Top Sql By Buffer Gets, Top Sql By Disk Reads)

**17 Plotly-rendered cards** (each with Chart / Table tabs). 20 remaining cards are table-only.

### 5. ASH Analytics section (`#ash-analytics`)

**13 sub-tabs** (chart type in parens):
- `6a` Top Timed Classes (bar) — default
- `6b` Top Timed Events (bar)
- `6c` Top SQL (pie)
- `6d` Top SQL - Time Series (line)
- `6e` Top Programs (pie)
- `6f` Top Modules and Actions (pie)
- `6g` Top Users (pie)
- `6h` Top PLSQL Procedures (pie)
- `6i` Top Data Objects (pie)
- `6j` Top Services and Users (pie)
- `6k` Top PHV (Plan Hash Value) (pie)
- `6l` Top FORCE_MATCHING_SIGNATURE (pie)
- `6m` Top PDBs (pie)

**Filters**:
- **Time Window** select: 1 day (default) · 5 working days · 7 days · 7 working days · 9 days of history
- **Scope** select: Cluster (default) · Instance 1 · Instance 2
- **Top N** input: 5–50, default 15

**Display**:
- Dynamic chart title: `e.g. 6a. Top Timed Classes — 1 day — Cluster`
- Plotly chart (420 px tall)
- Result table below (max-height 220 px, scrollable)
- **🔧 Tune** chip next to any SQL_ID in the table → jumps to SQL Tuning with that ID
- SQL_ID links → `/sql/plan?sql_id=…&from=…` (plan history)

**State preservation**: `?ash_cat`, `?ash_win`, `?ash_scp` survive across auto-refresh page reloads.

### 6. SQL Tuning section (`#sql-tuning`)

**Controls**:
- **SQL_ID** text input
- **Container** select (default + 4 DBs)
- **▶ Run All Reports** button — runs every sql_id-taking script in the catalog sequentially
- **🤖 AI Tuning Advisor** button — opens AI panel

**AI Tuning Advisor panel**:
- Header: "AI Tuning Advisor — {model}" (e.g. `llama3`)
- Status indicator
- Output `<pre>` (max-height 600 px, scrollable, monospace, dark)

**Script catalog** (loaded from `/api/tuning/catalog`): a vertical stack of categories with rows. Each row has a **▶ Run** button (executes the script for the current SQL_ID via `/api/tuning/run/{name}`) and an inline result panel with **📋 Copy** and **✕ Close** buttons.

**AI chip on every SQL_ID** in any chart → one-click jump to SQL Tuning with that ID.

### 7. AI Chat Bubble (bottom-right, fixed, on every page)
- 💬 floating button (with pulse dot)
- Click → opens chat panel with model select, container select, clear, close, status, log, **8 quick-prompt chips**, and Send button + textarea

### 8. Plotly Chart Features (every chart)
- **3D effect**: pie/donut — radial fade + pulled slices; bars — gradient + outline shadow; lines — soft glow + spline shape
- **Theme-aware palette** (dark/light)
- **Number formatting** — locale-aware
- **Click to maximize** — chart fills the maximized card
- **Resize on tab-switch** — Plotly's `Plots.resize()` called when Chart tab becomes visible

### 9. SQL Plan Modal (deep-link from any SQL_ID)
- Triggered when clicking a SQL_ID in any chart or table
- URL: `/sql/plan?sql_id={id}&container={cid}&from={cat}`
- Backdrop blur, centered modal (max 1400×920 px)
- Sections: 📄 SQL text · 🌳 Plan table (with step count) · meta blocks · free text
- Per-section **⛶ Maximize** and **⛶⛶ Open full page**
- Header: **📋 Copy raw text** and **✕ Close** (also Esc)

### 10. Auto-Refresh Behavior
- Fetches `/api/metrics?container=…` every N seconds (no-store cache)
- Re-renders all charts in place (preserves scroll, ASH tab, focus, etc.)
- Re-renders the ASH chart (preserves user's sub-tab/window/scope)
- Pulses the header dot (blue glow ring) for visual feedback
- Persists `{ on: bool, sec: int }` to `localStorage['oracleMonitorAutoRefresh']`
- Picking a new interval in the dropdown also re-enables auto-refresh and runs one immediate refresh

### 11. Error / Connection Banner
- If `_run_all(cid)` throws, the chrome still renders but a `.conn-banner` (red, top of `<main>`) shows the error
- All metrics show as empty cards
- The container picker, sidebar, topbar, and chat all keep working

### 12. Theme System
- 🌙/☀️ button toggles `data-theme="dark" | "light"` on `<html>`
- All CSS uses semantic tokens (`--bg-0…3`, `--fg`, `--accent`, `--good`, `--warn`, `--bad`)
- Plotly palettes swap in lockstep
- `localStorage` persists the choice

### 13. Summary Counts
- **8 sections** (6 metric groups + ASH + SQL Tuning)
- **39 cards** (37 metric + ASH + SQL Tuning)
- **34 tabs** (17 Chart + 17 Table pairs)
- **17 Plotly charts** rendered
- **13 ASH sub-tabs**
- **38 maximize buttons** (one per card)
- **16 sidebar tool links**
- **8 chat quick-prompt chips**

### 14. APIs Called From the Page
- `GET /api/containers` — sidebar list
- `GET /api/metrics?container=…` — every metric (returned once on load, re-fetched on refresh)
- `GET /api/tuning/catalog` — script catalog (SQL Tuning)
- `GET /api/tuning/run/{name}?…` — execute one tuning script
- `POST /api/chat/…` (called from the chat widget)

---

## 🧰 Bootstrapping a fresh laptop

This repo already contains everything needed to reproduce the same UI on a second laptop. Run the included `run.sh` after cloning:

```bash
git clone https://github.com/jeyram-cloud/oracle_monitoring_1.git
cd oracle_monitoring_1
chmod +x run.sh
./run.sh            # creates .venv, installs deps, launches uvicorn on :8000
```

If you want to use a different Ollama model, edit `containers.py` (or `app/main.py` AWR defaults) — the default LLM is `qwen2.5-coder:14b` for AWR (best for long structured prompts) and `llama3` for the chatbot.
