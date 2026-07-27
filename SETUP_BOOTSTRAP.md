# 🧰 Bootstrap a Fresh Laptop from This Repo

This guide assumes you're on a **fresh macOS laptop** (Linux/WSL also work) and want to recreate the `Oracle 23ai Monitor` dashboard shown at `http://localhost:8000/` — every feature from `1.` to `14.` below should look and behave identically.

## 🎯 Two ways to bootstrap

### Option A — One-shot script (recommended)

```bash
git clone https://github.com/jeyram-cloud/oracle_monitoring_1.git
cd oracle_monitoring_1
chmod +x run.sh
./run.sh
```

That's it. The script creates `.venv/`, installs dependencies from `requirements.txt`, and starts `uvicorn` on `http://localhost:8000/`.

### Option B — AI-assisted (if you want a coding agent to do the heavy lifting)

Copy the entire block under **"AI BOOTSTRAP PROMPT"** below, paste it into a fresh chat with an AI coding assistant, and let it install everything for you.

---

## 🤖 AI BOOTSTRAP PROMPT

> **Copy everything between the lines. Paste it into a fresh AI chat.**

---

**Task**: Install and run the Oracle 23ai Monitor project on this macOS/Linux laptop.

**Repository**: `https://github.com/jeyram-cloud/oracle_monitoring_1.git`

**Steps**:

1. Install Python 3.11 (or 3.9+) if missing: `brew install python@3.11` (on macOS) or `sudo apt install python3.11 python3.11-venv python3.11-dev` (on Ubuntu). Verify with `python3 --version`.

2. Clone the repo:
   ```bash
   git clone https://github.com/jeyram-cloud/oracle_monitoring_1.git
   cd oracle_monitoring_1
   ```

3. Create a virtualenv and install Python dependencies:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --upgrade pip
   pip install -r requirements.txt
   ```

4. (Optional, but needed for AI features) Install Ollama:
   ```bash
   brew install ollama
   ollama serve &    # background daemon
   sleep 5
   ollama pull llama3
   ollama pull qwen2.5-coder:14b
   ```

5. (Optional, only if you want a local Oracle 23ai DB to monitor):
   - Install Docker Desktop (https://www.docker.com/products/docker-desktop/)
   - Pull & run a free Oracle 23ai container: see https://hub.docker.com/r/gvenzl/oracle-free
   - Or use a pre-existing Oracle DB; just edit `containers.py` to match your host/port/service/user/password.

6. Configure at least one container. Open `containers.py` and ensure the list has at least one entry like:
   ```python
   {"id": "default", "display_name": "Default", "host": "localhost", "port": 1521,
    "service_name": "FREEPDB1", "user": "system", "password": "oracle",
    "env": "dev", "tags": ["dev", "primary"]}
   ```

7. Start the service in dev mode (auto-reload):
   ```bash
   source .venv/bin/activate
   uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
   ```

8. Open `http://localhost:8000/` in a browser. The dashboard should load with the pulsing green dot, the sidebar showing your container(s), and all 8 sections rendered with charts.

**What's in the box (use this to verify the install succeeded)**

After `http://localhost:8000/` loads, you should see:

1. ✅ **Top URL pill** (`🔗 http://localhost:8000/?container=default ⧉`)
2. ✅ **Header bar** with pulsing dot, container name, `JSON API`, `Health`, `ASH Analytics`, `SQL Tuning` anchors, `🔄 Refresh Now`, `⏱ Auto-refresh: ON/OFF`, interval selector, last-update clock, theme toggle
3. ✅ **Sidebar** — Containers list + Tools (15+ links)
4. ✅ **Main content — 8 sections, 39 cards**:
   - Instance & Database (4 cards)
   - Storage & Space (7 cards)
   - Activity & Sessions (8 cards)
   - Performance & Waits (6 cards)
   - Memory & SQL (6 cards)
   - Top Segments & SQL (6 cards)
   - ASH Analytics (13 sub-tabs: 6a-6m, with Time Window / Scope / Top N filters)
   - SQL Tuning (script catalog + AI Tuning Advisor + Run All Reports)
5. ✅ **Plotly charts** in dark/light theme with 3D effects (pie/bars/lines)
6. ✅ **Card maximize** button (⛶) on every card → pops to fullscreen
7. ✅ **Chart / Table** tabs (17 pairs)
8. ✅ **AI Chat Bubble** bottom-right with 8 quick-prompt chips
9. ✅ **SQL Plan modal** when clicking any SQL_ID
10. ✅ **Auto-refresh** with localStorage persistence
11. ✅ **Theme toggle** (dark/light)
12. ✅ **Error banner** if DB is unreachable
13. ✅ **All 14 sub-pages** loadable from the sidebar:
    `/sql/console`, `/storage`, `/partitions`, `/alerts/ts`, `/blocking`, `/server_health`, `/top`, `/alerts`, `/alert_log`, `/os_commands`, `/awr`, `/tunas360`, `/reports`, `/chat`

**If anything is missing, check**:
- The page returns 200 for `/healthz?container=default` — if not, your containers.py is wrong or the DB isn't reachable
- Ollama is needed for the AWR Analyzer (`/awr`), AI Tuning Advisor, and OS-cmd advisor — pages render fine without it but AI buttons will report "AI unreachable"

**Dependencies** (auto-installed by `pip install -r requirements.txt`):
- fastapi==0.115.6
- uvicorn[standard]==0.34.0
- oracledb==2.5.1
- jinja2==3.1.5
- paramiko (for OS commands page)
- (see `requirements.txt` for the complete list)

**File structure** (what gets cloned):
- `app/main.py` — the FastAPI app (single ~9k-line file, all routes)
- `app/` — supporting modules (`reports/`, `tunas360/`, etc.)
- `templates/` — Jinja2 templates for every page (`index.html`, `awr_analyzer.html`, `os_commands.html`, `alert_log.html`, etc.) + the chat widget (`_chat_widget.html`) + URL pill (`_url_banner.html`)
- `static/` — CSS (`glass.css`, `chatbot/widget.css`) and JS (`chatbot/widget.js`)
- `containers.py` — your DB connection list (NOT in repo — see step 6)
- `requirements.txt` — Python deps
- `run.sh` — bootstrap script
- `README.md` — feature list

---

When the user pastes this prompt, the AI should:
1. Run the prerequisites check.
2. Clone the repo into `~/oracle_monitoring_1` (or wherever they want).
3. Create the venv, install dependencies.
4. Optionally install + start Ollama, pull `llama3` and `qwen2.5-coder:14b`.
5. Create a `containers.py` with at least one entry, prompting the user for DB credentials if needed.
6. Start the server in the background and verify `http://localhost:8000/` returns 200.
7. Report the list of features verified vs missing.
