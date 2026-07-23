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
git clone https://github.com/jeyram-cloud/oracle_monitoring.git
cd oracle_monitoring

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
