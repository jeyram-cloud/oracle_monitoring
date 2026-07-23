# Oracle 23ai Monitor — Copilot Instructions

This directory hosts the **Oracle 23ai Monitor** (FastAPI service on port 8000). When working here, treat the file `app/main.py` as the canonical source for the API surface — it defines 80+ routes and 200+ data calls.

## ⛓️ Service control

- **Start / restart:** `launchctl bootout gui/$(id -u)/com.jey.oracle-monitor && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jey.oracle-monitor.plist`
- **Log:** `tail -f /tmp/oracle-monitor.log`
- **Health:** `curl http://127.0.0.1:8000/healthz`
- **Plist:** must include `PATH` with `/Applications/Docker.app/Contents/Resources/bin:/usr/local/bin:/opt/homebrew/bin` so `docker` is on PATH.

## 📐 Conventions

- `payload: dict` for SSH- or DB-requiring endpoints; container token via `?container=<id>` query param.
- All async endpoints use `await ssh_run(...)` or `await pg_client.list_*_async(...)` patterns.
- SQL*Plus scripts go in `/Users/jey/xt_scripts-master/{server,cs,tuning}/` (NOT `~/Downloads/...` — that path is quarantined and the launchd-managed process can't read it).
- `_CANDIDATE_DIRS` in `app/server_health_runner.py` is the ordered lookup for SQL files; put cleanest path first.
- Docker container registry lives in `containers.db` (SQLite, table `containers`).

## 🧪 Test before declaring done

- Restart the LaunchAgent.
- `curl -s -o /dev/null -w "%{http_code}\n" "http://127.0.0.1:8000/<new-endpoint>"` should return 200.
- If a new page depends on a SQL file, the file must be in one of the candidate dirs AND readable by the launchd process (no quarantine xattr).

## 📜 Full agent

For end-to-end Oracle performance diagnosis across every metric in this service, see `~/.copilot/oracle-db-agent.md`. That agent knows every endpoint, every alert, every ASH category, and every Tunas360 section — and the patterns for chaining them into diagnoses.
