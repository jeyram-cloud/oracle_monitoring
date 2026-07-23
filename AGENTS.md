# 🗄️ Oracle 23ai Monitor — Project Guide

The Oracle 23ai Monitor is a FastAPI service (`/Users/jey/oracle-monitor/app/main.py`) that exposes the full diagnostic surface of a fleet of Oracle Database containers. It runs on **port 8000** under the **com.jey.oracle-monitor** launchd job, and is reachable from mobile via the rotating Cloudflare quick-tunnel URL in `~/.cloudflared/current_urls.txt`.

## 🚀 Run / restart

```bash
# Status
launchctl list | grep oracle-monitor
lsof -i :8000

# Restart
launchctl bootout gui/$(id -u)/com.jey.oracle-monitor
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jey.oracle-monitor.plist

# Tail log
tail -f /tmp/oracle-monitor.log
```

Plist: `~/Library/LaunchAgents/com.jey.oracle-monitor.plist` (env: `PATH` with Docker CLI, `DB_*` for default container).

## 🧠 API surface (at a glance)

| Page | URL | API |
|---|---|---|
| Home | `/` | `/api/metrics` |
| Top (waits/SQL) | `/top` | `/api/top/waits`, `/api/top/sqls` |
| ASH (12 charts) | `/top` → ASH | `/api/ash/categories`, `/api/ash/{key}` |
| SQL Plan | `/sql/plan` | `/api/sql/text`, `/api/sql/plans`, `/api/sql/plan_changes`, `/api/sql/cursor_children`, `/api/sql/display_cursor`, `/api/sql/plan_force`, `/api/sql/plan_flush` |
| SQL Console | `/sql/console` | `/api/sql/exec` |
| Tuning (tpt/sqldb360/myfav) | `/sql/plan` → Tuning | `/api/tuning/scripts`, `/api/tuning/run/{name}`, `/api/tuning/ai_analyze` |
| Server Health (xt_scripts) | `/server_health` | `/api/server_health/scripts`, `/api/server_health/run/{name}` |
| Storage | `/storage` | `/api/storage/overview`, `/api/storage/datafiles`, `/api/storage/filesystem` |
| Partitions | `/partitions` | `/api/partitions/tables`, `/api/partitions/partitions`, `/api/partitions/stats_*` |
| Blocking | `/blocking` | `/api/blocking/snapshot`, `/api/blocking/tree`, `/api/blocking/locks`, `/api/blocking/locks_mon`, `/api/blocking/wait_chains`, `/api/blocking/kill/{sid}/{serial}` |
| Alert Log | `/alert_log` | `/api/alert_log/summary`, `/api/alert_log/raw`, `/api/alert_log/trace`, `/api/alert_log/analyze` |
| Alerts | `/alerts` | `/api/alerts/catalog`, `/api/alerts/run/{name}`, `/api/alerts/run_all` |
| Reports (cscripts) | `/reports` | `/api/reports/catalog`, `/api/reports/run`, `/api/reports/source`, `/api/reports/download/{token}` |
| Tunas360 | `/tunas360` | `/api/tunas360/sections`, `/api/tunas360/snapshot`, `/api/tunas360/run/{section_id}` |
| OS Commands | `/os_commands` | `/api/os_commands/catalog`, `/api/os_commands/run`, `/api/os_commands/output/{key}` |
| Containers | (in `/` Settings) | `/api/containers`, `/api/containers/{id}/start|stop|restart|status` |
| Chat (Ollama) | `/chat/{cid}` | `/api/chat/widget/models`, `/api/chat/widget/containers`, `/api/chat/widget/ask` |

A **single agent can have all of the above** — see `~/.copilot/oracle-db-agent.md` for the agent definition that knows how to call every endpoint and diagnose every metric.

## 🧩 Containers registry

`/Users/jey/oracle-monitor/containers.db` (SQLite, table `containers`).

Currently registered:
- `free23c` (port 1521, FREEPDB1, sys/Welcome123, healthy)
- `prod01a` (port 1521, healthy)
- `prod01b` (broken — no docker container, port not listening)
- `prod01c` (port 1521, healthy)

## 🛠️ When you add a new metric or report

1. Add the endpoint to `app/main.py` with `@app.get(...)` (or POST).
2. Add the page template to `templates/<page>.html` and link it from `templates/index.html`.
3. If the page calls a new SQL script, drop the `.sql` in `/Users/jey/xt_scripts-master/server/`, `cs/`, or `tuning/`. The runner resolves the script directory automatically.
4. Restart: `launchctl bootout` + `launchctl bootstrap` for the LaunchAgent.
5. Verify: `curl http://127.0.0.1:8000/healthz` and the new endpoint.

## 📂 Layout

```
oracle-monitor/
├── app/
│   ├── main.py              # 8000+ lines, all routes
│   ├── server_health_runner.py  # xt_scripts/server/* loader
│   ├── tuning_runner.py     # SQL*Plus directive stripping
│   ├── script_library.py    # FTS index over sqldb360/xt/tpt/myfav
│   ├── ai_ollama.py         # Ollama wrapper
│   └── containers.db        # SQLite registry
├── templates/               # Jinja2 pages
├── static/                  # CSS/JS
├── containers.db
└── xt_scripts-master/       # local copy (no quarantine xattr)
```
