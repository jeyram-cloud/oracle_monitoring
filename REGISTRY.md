# Oracle Monitor — Container Registry

The app now supports multiple Oracle DB "containers" (each is one DB server / PDB / instance).
The dashboard shows a left sidebar listing all registered containers. Click any one to view
its metrics. The full page auto-refreshes every 5s and preserves the active container.

## Stored where

A SQLite file is created at `oracle-monitor/containers.db` (override with `ORACLE_MONITOR_DB`).
Schema:

- `containers(id, display_name, host, port, service_name, username, password, mode, env, description, enabled, ...)`
- `container_tags(container_id, tag)`

## Seeded examples

| id        | name      | host                  | service  | env  | tags                  |
|-----------|-----------|-----------------------|----------|------|-----------------------|
| prod01a   | Prod01A   | prod01a.example.com   | PROD01A  | prod | prod                  |
| prod01b   | Prod01B   | prod01b.example.com   | PROD01B  | prod | prod                  |
| prod01c   | Prod01C   | prod01c.example.com   | PROD01C  | prod | prod                  |
| free23c   | Free23C   | localhost             | FREEPDB1 | dev  | dev, oracle23ai       |
| feat1     | Feature1  | feat-db1.example.com  | FEATPDB  | dev  | feature               |
| feat2     | Feature2  | feat-db2.example.com  | FEATPDB  | dev  | feature               |

⚠️  Replace the seeded `CHANGE_ME` passwords before pointing this at production.

## REST API

```
GET    /api/containers                    # list
GET    /api/containers?tag=prod           # (handled client-side, not yet on server)
POST   /api/containers                    # register a new one
PUT    /api/containers/{id}               # update creds / metadata
DELETE /api/containers/{id}               # remove
```

### Add a container
```bash
curl -X POST http://localhost:8000/api/containers \
  -H 'content-type: application/json' \
  -d '{
    "id": "uat_db",
    "display_name": "UAT DB",
    "host": "uat.example.com",
    "port": 1521,
    "service_name": "UATPDB",
    "username": "monitor",
    "password": "secret",
    "mode": 0,
    "env": "uat",
    "description": "UAT environment",
    "tags": ["uat","uat-pdb"]
  }'
```

`mode` is the Oracle auth mode: `0`=NORMAL, `1`=SYSDBA, `2`=SYSOPER, `3`=SYSBACKUP, ...

### Update credentials
```bash
curl -X PUT http://localhost:8000/api/containers/prod01a \
  -H 'content-type: application/json' \
  -d '{"password":"newSecret","username":"monitor"}'
```

## Routes that accept `?container=<id>`

- `GET /`                  — dashboard
- `GET /api/metrics`       — JSON for all 37 widgets
- `GET /healthz`           — version banner + per-container status

Default (no `?container=`) uses the env-var creds (`DB_HOST`, `DB_PORT`, ...).

## What still needs to be done (next tasks)

- Per-container connection-status probe shown in the sidebar (green/red dot via `/healthz`)
- Tag-based filter and "all containers" overview page
- Persist metric history (currently each refresh re-queries; no time-series)
- Role-based access for the registration API
