"""Oracle Database monitoring dashboard (FastAPI)."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import oracledb
from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates


def _json_default(o: Any):
    if isinstance(o, (dt.datetime, dt.date)):
        return o.isoformat()
    return str(o)

# --- Configuration (override with env vars) ---
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "1521"))
DB_SERVICE = os.getenv("DB_SERVICE", "FREEPDB1")
DB_USER = os.getenv("DB_USER", "sys")
DB_PASSWORD = os.getenv("DB_PASSWORD", "Welcome123")
# 0 = NORMAL, 1 = SYSDBA, 2 = SYSOPER, 3 = SYSBACKUP, 4 = SYSDG, 5 = SYSKM, 6 = SYSRAC
DB_MODE = int(os.getenv("DB_MODE", "1"))  # SYSDBA for full V$ access

# SQLite-backed container registry. Override with ORACLE_MONITOR_DB env var.
REGISTRY_DB = Path(os.getenv("ORACLE_MONITOR_DB", str(Path(__file__).resolve().parent.parent / "containers.db")))

# How long to wait for a container's database to be ready (seconds)
DOCKER_READY_TIMEOUT = int(os.getenv("DOCKER_READY_TIMEOUT", "600"))
DOCKER_READY_POLL    = int(os.getenv("DOCKER_READY_POLL",    "5"))

# Use thin mode — no Oracle Instant Client required
oracledb.defaults.fetch_lobs = False

app = FastAPI(title="Oracle Monitor")
templates = Jinja2Templates(directory="templates")
# Serve /static/* (used by the floating AI chat widget on every page).
app.mount("/static", StaticFiles(directory="static"), name="static")

# --- Connection pool (lazily created) ---
_pools: dict[str, oracledb.ConnectionPool] = {}


def get_pool() -> oracledb.ConnectionPool:
    # Backwards-compatible default pool (env-var creds)
    return _get_pool_for("default")


def _normalize_id(container: Optional[str]) -> str:
    return (container or "default").strip().lower() or "default"


def _get_pool_for(container_id: str) -> oracledb.ConnectionPool:
    """Return a cached connection pool for the given container ID.

    If the container exists in the registry, its connection params are used.
    Otherwise we fall back to the env-var defaults.
    """
    global _pools
    container_id = _normalize_id(container_id)
    if container_id in _pools:
        return _pools[container_id]

    cfg = _load_container(container_id) if container_id != "default" else None
    if cfg is None:
        host, port, service, user, password, mode = DB_HOST, DB_PORT, DB_SERVICE, DB_USER, DB_PASSWORD, DB_MODE
    else:
        host = cfg["host"]
        port = int(cfg["port"])
        service = cfg["service_name"]
        user = cfg["username"] or DB_USER
        password = cfg["password"] or DB_PASSWORD
        mode = int(cfg["mode"]) if cfg["mode"] is not None else DB_MODE

    dsn = oracledb.makedsn(host, port, service_name=service)
    pool = oracledb.create_pool(
        user=user,
        password=password,
        dsn=dsn,
        min=1,
        max=4,
        increment=1,
        getmode=oracledb.POOL_GETMODE_WAIT,
        timeout=60,
    )
    _pools[container_id] = pool
    return pool


def _connect(container_id: str = "default"):
    """Open a single connection. Pass the SYSDBA mode when required by registry."""
    cfg = _load_container(_normalize_id(container_id)) if _normalize_id(container_id) != "default" else None
    if cfg is None:
        host, port, service, user, password, mode = DB_HOST, DB_PORT, DB_SERVICE, DB_USER, DB_PASSWORD, DB_MODE
    else:
        host, port, service = cfg["host"], int(cfg["port"]), cfg["service_name"]
        user, password = cfg["username"] or DB_USER, cfg["password"] or DB_PASSWORD
        mode = int(cfg["mode"]) if cfg["mode"] is not None else DB_MODE

    dsn = oracledb.makedsn(host, port, service_name=service)
    if int(mode) == 1:
        auth_mode = oracledb.AUTH_MODE_SYSDBA
    elif int(mode) == 2:
        auth_mode = oracledb.AUTH_MODE_SYSOPER
    elif int(mode) == 0:
        auth_mode = oracledb.AUTH_MODE_DEFAULT
    else:
        auth_mode = oracledb.AUTH_MODE_SYSDBA
    return oracledb.connect(user=user, password=password, dsn=dsn, mode=auth_mode)


# --- Container registry (SQLite) ---
def _registry_conn() -> sqlite3.Connection:
    REGISTRY_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(REGISTRY_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# --- Chat history (for the full-page AI assistant) ---
def _new_chat_id() -> str:
    return "chat-" + uuid.uuid4().hex[:12]


def _new_msg_id() -> str:
    return "msg-" + uuid.uuid4().hex[:14]


def _chat_title_from(text: str) -> str:
    """Trim a user message into a short conversation title."""
    t = (text or "").strip().replace("\n", " ")
    if not t:
        return "New chat"
    return t if len(t) <= 60 else t[:57].rstrip() + "..."


def _chat_list_conversations() -> list[dict]:
    with _registry_conn() as c:
        rows = c.execute(
            "SELECT id, title, model, container, created_at, updated_at "
            "FROM chat_conversations ORDER BY updated_at DESC LIMIT 200"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            mc = c.execute(
                "SELECT COUNT(1) AS n FROM chat_messages WHERE conversation_id = ?",
                (d["id"],)
            ).fetchone()
            d["message_count"] = int(mc["n"]) if mc else 0
            out.append(d)
        return out


def _chat_get_conversation(cid: str) -> dict | None:
    with _registry_conn() as c:
        row = c.execute(
            "SELECT * FROM chat_conversations WHERE id = ?", (cid,)
        ).fetchone()
        return dict(row) if row else None


def _chat_get_messages(cid: str) -> list[dict]:
    with _registry_conn() as c:
        rows = c.execute(
            "SELECT * FROM chat_messages WHERE conversation_id = ? "
            "ORDER BY created_at ASC, id ASC",
            (cid,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        # Parse JSON columns so the chat page can rehydrate the bind form
        # after a page refresh.
        for _k in ("bind_inputs", "pending_vars"):
            v = d.get(_k)
            if isinstance(v, str) and v.strip():
                try:
                    d[_k] = json.loads(v)
                except Exception:
                    pass
        out.append(d)
    return out


def _chat_create_conversation(title: str, model: str | None, container: str | None) -> str:
    cid = _new_chat_id()
    with _registry_conn() as c:
        c.execute(
            "INSERT INTO chat_conversations (id, title, model, container) VALUES (?, ?, ?, ?)",
            (cid, title, model, container),
        )
    return cid


def _chat_touch(cid: str, title: str | None = None,
                 model: str | None = None, container: str | None = None) -> None:
    sets: list[str] = ["updated_at = CURRENT_TIMESTAMP"]
    params: list = []
    if title is not None:
        sets.append("title = ?")
        params.append(title)
    if model is not None:
        sets.append("model = ?")
        params.append(model)
    if container is not None:
        sets.append("container = ?")
        params.append(container)
    params.append(cid)
    with _registry_conn() as c:
        c.execute(
            f"UPDATE chat_conversations SET {', '.join(sets)} WHERE id = ?",
            params,
        )


def _chat_append_message(cid: str, role: str, content: str, *,
                          raw: str | None = None, mode: str | None = None,
                          sql: str | None = None, row_count: int | None = None,
                          elapsed_ms: int | None = None, model: str | None = None,
                          container: str | None = None,
                          bind_inputs: list | None = None,
                          pending_sql: str | None = None,
                          pending_vars: list | None = None) -> str:
    mid = _new_msg_id()
    bi_json = json.dumps(bind_inputs) if bind_inputs is not None else None
    pv_json = json.dumps(pending_vars) if pending_vars is not None else None
    with _registry_conn() as c:
        c.execute(
            "INSERT INTO chat_messages (id, conversation_id, role, content, raw, mode, "
            "sql, row_count, elapsed_ms, model, container, bind_inputs, pending_sql, pending_vars) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mid, cid, role, content, raw, mode, sql, row_count, elapsed_ms, model, container,
             bi_json, pending_sql, pv_json),
        )
    return mid


def _chat_delete_conversation(cid: str) -> None:
    with _registry_conn() as c:
        c.execute("DELETE FROM chat_conversations WHERE id = ?", (cid,))


def _init_registry() -> None:
    with _registry_conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS containers (
                id           TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                host         TEXT NOT NULL,
                port         INTEGER NOT NULL DEFAULT 1521,
                service_name TEXT NOT NULL,
                username     TEXT,
                password     TEXT,
                mode         INTEGER DEFAULT 1,
                env          TEXT DEFAULT 'prod',
                description  TEXT,
                enabled      INTEGER DEFAULT 1,
                created_at   TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at   TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS container_tags (
                container_id TEXT NOT NULL,
                tag          TEXT NOT NULL,
                PRIMARY KEY (container_id, tag),
                FOREIGN KEY (container_id) REFERENCES containers(id) ON DELETE CASCADE
            );

            -- Chat history (full-page AI assistant, like ChatGPT).
            -- A "conversation" is one chat thread; messages belong to a
            -- conversation and have a role (user / assistant / system), the
            -- model + container that produced them, mode (chat | sql), and
            -- full text (incl. the SQL, the result table, and the analysis).
            CREATE TABLE IF NOT EXISTS chat_conversations (
                id          TEXT PRIMARY KEY,
                title       TEXT NOT NULL,
                model       TEXT,
                container   TEXT,
                created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at  TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS chat_messages (
                id              TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                role            TEXT NOT NULL,         -- user | assistant
                content         TEXT NOT NULL,         -- rendered HTML
                raw             TEXT,                  -- raw text from the model / user
                mode            TEXT,                  -- chat | sql | bind_prompt
                sql             TEXT,
                row_count       INTEGER,
                elapsed_ms      INTEGER,
                model           TEXT,
                container       TEXT,
                bind_inputs     TEXT,                  -- JSON list, mode=bind_prompt
                pending_sql     TEXT,                  -- SQL carrying &var / :var tokens
                pending_vars    TEXT,                  -- JSON list of pending bind vars
                created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (conversation_id) REFERENCES chat_conversations(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS chat_messages_conv_idx
                ON chat_messages(conversation_id, created_at);

            -- Library of curated Oracle-DBA scripts (sqldb360 / xt_scripts /
            -- tpt-oracle / my_favorite_scripts_2010).  We index filename,
            -- source, and a short header so the chat assistant can find the
            -- right pre-built SQL to execute instead of inventing one.
            CREATE TABLE IF NOT EXISTS chatbot_scripts (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                library      TEXT NOT NULL,    -- 'sqldb360' | 'xt_scripts' | 'tpt-oracle' | 'my_favorite'
                category     TEXT,             -- top-level dir or 'root'
                name         TEXT NOT NULL,    -- filename without .sql
                path         TEXT NOT NULL,    -- absolute path on disk
                header       TEXT,             -- first ~12 lines of the file
                body         TEXT,             -- full text
                size_bytes   INTEGER,
                indexed_at   TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(library, path)
            );
            CREATE INDEX IF NOT EXISTS chatbot_scripts_lib_idx
                ON chatbot_scripts(library, name);
            CREATE INDEX IF NOT EXISTS chatbot_scripts_cat_idx
                ON chatbot_scripts(library, category);

            -- Full-text search (FTS5) for the chat bot's "find me a script"
            -- lookups.  We index filename, header, and body.  Use external
            -- content so the FTS mirror stays in sync with the main table.
            CREATE VIRTUAL TABLE IF NOT EXISTS chatbot_scripts_fts USING fts5(
                name,
                header,
                body,
                content='chatbot_scripts',
                content_rowid='id',
                tokenize='unicode61 remove_diacritics 2'
            );

            -- Run history: every time the chat executes a curated script we
            -- log the question, the chosen script, the rows it produced, and
            -- the elapsed ms.  Useful for "what did I run yesterday?"
            CREATE TABLE IF NOT EXISTS chatbot_script_runs (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT,
                question     TEXT NOT NULL,
                library      TEXT,
                name         TEXT,
                sql          TEXT,
                row_count    INTEGER,
                elapsed_ms   INTEGER,
                container    TEXT,
                success      INTEGER,
                error        TEXT,
                created_at   TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS chatbot_script_runs_conv_idx
                ON chatbot_script_runs(conversation_id, created_at);
            """
        )
        for ddl in [
            "ALTER TABLE containers ADD COLUMN docker_name TEXT",
            "ALTER TABLE containers ADD COLUMN docker_image TEXT",
            "ALTER TABLE containers ADD COLUMN em_express_port INTEGER",
            "ALTER TABLE containers ADD COLUMN auto_manage INTEGER DEFAULT 1",
            "ALTER TABLE containers ADD COLUMN last_status TEXT",
            "ALTER TABLE containers ADD COLUMN last_checked TEXT",
        ]:
            try:
                c.execute(ddl)
            except sqlite3.OperationalError:
                pass  # column already exists

        # Populate the script library once.  Cheap: it just walks four
        # directories, reads headers, and stores full text in the DB so
        # FTS can search it.  Idempotent: a UNIQUE(library, path) constraint
        # plus INSERT OR IGNORE means re-runs do nothing.
        try:
            from app import script_library as _script_library  # noqa: WPS433
            _script_library.index_all(c)
        except Exception as exc:  # pragma: no cover
            import sys as _sys
            print(f"[script_library] index skipped: {exc}", file=_sys.stderr)


def _load_container(container_id: str) -> dict | None:
    with _registry_conn() as c:
        row = c.execute(
            "SELECT * FROM containers WHERE id = ? AND enabled = 1", (container_id,)
        ).fetchone()
        if not row:
            return None
        return dict(row)


def _list_containers() -> list[dict]:
    with _registry_conn() as c:
        rows = c.execute(
            "SELECT * FROM containers ORDER BY env, display_name"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            tags = [t["tag"] for t in c.execute(
                "SELECT tag FROM container_tags WHERE container_id = ?", (d["id"],)
            ).fetchall()]
            d["tags"] = tags
            # Strip password from list response
            d.pop("password", None)
            out.append(d)
        return out


# --- Docker / container lifecycle ---
def _docker_bin() -> Optional[str]:
    """Return the first usable docker binary path, or None."""
    candidates = [
        shutil.which("docker"),
        "/Applications/Docker.app/Contents/Resources/bin/docker",
        "/usr/local/bin/docker",
    ]
    for c in candidates:
        if c and os.path.exists(c) and os.access(c, os.X_OK):
            return c
    return None


def _have_docker() -> bool:
    return _docker_bin() is not None


def _docker(*args: str, timeout: int = 60) -> tuple[int, str, str]:
    """Run `docker ...` and return (rc, stdout, stderr). Never raises."""
    bin_path = _docker_bin()
    if not bin_path:
        return 127, "", "docker CLI not found in PATH"
    try:
        proc = subprocess.run(
            [bin_path, *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"docker {' '.join(args)} timed out after {timeout}s"
    except Exception as exc:  # pragma: no cover
        return 1, "", str(exc)


def _docker_status(name: str) -> dict[str, Any]:
    """Return {exists, running, healthy, state, ports} for a docker container."""
    if not _have_docker():
        return {"exists": False, "running": False, "healthy": None, "state": "no-docker", "ports": ""}
    rc, out, err = _docker("inspect", name, "--format",
        "{{.State.Running}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}}|{{.State.Status}}|{{range $p, $conf := .NetworkSettings.Ports}}{{$p}}->{{(index $conf 0).HostPort}} {{end}}")
    if rc != 0:
        return {"exists": False, "running": False, "healthy": None, "state": "missing", "ports": "", "error": err.strip()}
    parts = (out or "").strip().split("|")
    running = parts[0] == "true" if parts else False
    healthy = parts[1] if len(parts) > 1 else None
    state   = parts[2] if len(parts) > 2 else "unknown"
    ports   = parts[3].strip() if len(parts) > 3 else ""
    return {"exists": True, "running": running, "healthy": healthy or None, "state": state, "ports": ports}


def _is_privileged(name: str) -> bool:
    """Return True if the docker container is running with --privileged."""
    if not _have_docker():
        return False
    rc, out, _ = _docker("inspect", name, "--format", "{{.HostConfig.Privileged}}")
    return rc == 0 and (out or "").strip().lower() == "true"


def _db_status(name: str) -> str:
    """Return 'up' / 'down' / 'unknown' for a registered container's DB."""
    cfg = _load_container(name)
    if not cfg:
        return "unknown"
    try:
        with _connect(name) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM dual")
                cur.fetchone()
        return "up"
    except Exception:
        return "down"


def _combined_status(name: str) -> str:
    """The status used to color the sidebar dot: up | down | starting | unknown.

    Accepts the registry id; the docker_name (if different) is resolved from the row.
    Falls back to treating `name` as the docker_name if the registry has no match
    (e.g. for a brand-new container that hasn't been persisted yet).
    """
    cfg = _load_container(name)
    docker_name = (cfg or {}).get("docker_name") or name
    docker = _docker_status(docker_name)
    if not docker["exists"]:
        return "missing"
    if docker["exists"] and not docker["running"]:
        return "stopped"
    # container is running; check the DB using the registry id (case-insensitive in SQL).
    return _db_status(name)


def _set_last_status(name: str, status: str) -> None:
    with _registry_conn() as c:
        c.execute(
            "UPDATE containers SET last_status=?, last_checked=CURRENT_TIMESTAMP WHERE id=?",
            (status, name),
        )


def _port_in_use(port: int) -> Optional[str]:
    """Return the docker container name holding *port*, or None."""
    if not _have_docker():
        return None
    rc, out, _ = _docker("ps", "--format",
        "{{.Names}}|{{.Ports}}")
    if rc != 0:
        return None
    needle = f":{port}->"
    for line in out.splitlines():
        if "|" not in line:
            continue
        name, ports = line.split("|", 1)
        if needle in ports:
            return name
    return None


_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")


def start_container(name: str) -> dict[str, Any]:
    """Start the docker container backing *name* and wait for the DB to be reachable."""
    cfg = _load_container(name)
    if not cfg:
        return {"ok": False, "error": f"container '{name}' not registered"}
    if not _have_docker():
        return {"ok": False, "error": "docker CLI not available"}

    dname = cfg.get("docker_name") or name
    image = cfg.get("docker_image") or "container-registry.oracle.com/database/free:23.4.0.0"
    pwd   = cfg.get("password") or "Welcome123"
    port  = int(cfg["port"])
    empen = cfg.get("em_express_port") or 5500
    service = cfg["service_name"]

    status = _docker_status(dname)
    privileged = _is_privileged(dname) if status["exists"] else False
    if status["exists"] and not status["running"]:
        rc, out, err = _docker("start", dname, timeout=120)
        if rc != 0:
            return {"ok": False, "error": f"docker start failed: {err.strip() or out}"}
    elif not status["exists"]:
        # Check port collision
        other = _port_in_use(port)
        if other:
            return {"ok": False, "error": f"port {port} is already used by container '{other}'"}
        # NOTE: --privileged is required for VKTM priority elevation in the Oracle
        # free image on macOS/Linux Docker Desktop; without it, the DB crashes with
        # ORA-12752 / PMON terminating the instance.
        rc, out, err = _docker(
            "run", "-d",
            "--name", dname,
            "--privileged",
            "-p", f"{port}:1521",
            "-p", f"{empen}:5500",
            "-e", f"ORACLE_PWD={pwd}",
            "--platform", "linux/amd64",
            image,
            timeout=300,
        )
        if rc != 0:
            return {"ok": False, "error": f"docker run failed: {(err or out).strip()}"}

    # Wait for DB to accept SYSDBA connections
    deadline = time.time() + DOCKER_READY_TIMEOUT
    last_err = "timeout"
    while time.time() < deadline:
        try:
            with _connect(name) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM dual")
                    cur.fetchone()
            _set_last_status(name, "up")
            return {"ok": True, "docker": dname, "service": service, "port": port}
        except Exception as exc:
            last_err = str(exc).splitlines()[0]
            time.sleep(DOCKER_READY_POLL)
    _set_last_status(name, "down")
    return {"ok": False, "error": f"DB did not become ready in {DOCKER_READY_TIMEOUT}s: {last_err}"}


def stop_container(name: str) -> dict[str, Any]:
    cfg = _load_container(name)
    if not cfg:
        return {"ok": False, "error": f"container '{name}' not registered"}
    dname = cfg.get("docker_name") or name
    rc, out, err = _docker("stop", dname, timeout=120)
    if rc != 0:
        return {"ok": False, "error": f"docker stop failed: {(err or out).strip()}"}
    return {"ok": True, "docker": dname}


# --- Background readiness checker ---
_bg_thread_started = False
_bg_lock = threading.Lock()


def _bg_status_loop() -> None:
    """Refresh each registered container's status every 30s."""
    while True:
        try:
            for c in _list_containers():
                try:
                    status = "disabled" if not c.get("enabled", 1) else _combined_status(c["id"])
                    _set_last_status(c["id"], status)
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(30)


@app.on_event("startup")
def _startup() -> None:
    global _bg_thread_started
    _init_registry()
    with _bg_lock:
        if not _bg_thread_started:
            t = threading.Thread(target=_bg_status_loop, daemon=True, name="container-status")
            t.start()
            _bg_thread_started = True


# --- Queries ---
QUERIES: dict[str, str] = {
    "instance": """
        SELECT instance_name,
               host_name,
               version,
               status,
               database_status,
               TO_CHAR(startup_time, 'YYYY-MM-DD HH24:MI:SS') AS started,
               SYSDATE AS now_ts
        FROM v$instance
    """,
    "db_info": """
        SELECT name,
               db_unique_name,
               database_role,
               log_mode,
               open_mode,
               platform_name,
               created
        FROM v$database
    """,
    "tablespaces": """
        SELECT t.name AS tablespace,
               ROUND(m.tablespace_size * m.block_size / 1024 / 1024, 1) AS mb_total,
               ROUND(m.used_space * m.block_size / 1024 / 1024, 1)     AS mb_used,
               ROUND(m.used_percent, 1) AS pct_used
        FROM v$tablespace t
        JOIN dba_tablespace_usage_metrics m
               ON m.tablespace_name = t.name
        ORDER BY pct_used DESC
    """,
    "temp_usage": """
        SELECT tablespace,
               ROUND(SUM(blocks) * 8192 / 1024 / 1024, 1) AS mb_used
        FROM v$tempseg_usage
        GROUP BY tablespace
        ORDER BY mb_used DESC
    """,
    "datafiles": """
        SELECT f.file_name,
               f.tablespace_name,
               ROUND(f.bytes/1024/1024,1) AS mb,
               ROUND(NVL(SUM(fs.bytes),0)/1024/1024,1) AS mb_free,
               f.status
        FROM dba_data_files f
        LEFT JOIN dba_free_space fs
               ON fs.file_id = f.file_id
              AND fs.tablespace_name = f.tablespace_name
        GROUP BY f.file_name, f.tablespace_name, f.bytes, f.status
        ORDER BY mb DESC
    """,
    "sessions": """
        SELECT NVL(username, '(background)') AS username,
               status,
               machine,
               COUNT(*) AS cnt
        FROM v$session
        GROUP BY username, status, machine
        ORDER BY cnt DESC
        FETCH FIRST 20 ROWS ONLY
    """,
    "cursors_open": """
        SELECT sid,
               COUNT(*) AS open_cursors
        FROM v$open_cursor
        GROUP BY sid
        ORDER BY open_cursors DESC
        FETCH FIRST 10 ROWS ONLY
    """,
    "long_ops": """
        SELECT sid,
               opname,
               target,
               sofar,
               totalwork,
               units,
               ROUND(elapsed_seconds,1) AS elapsed_sec
        FROM v$session_longops
        WHERE sofar < totalwork
        ORDER BY elapsed_seconds DESC
        FETCH FIRST 15 ROWS ONLY
    """,
    "blocking_locks": """
        SELECT session_id AS sid,
               lock_type,
               mode_held,
               mode_requested,
               lock_id1 AS id1,
               lock_id2 AS id2
        FROM dba_lock
        WHERE blocking_others IN ('Blocking', 'Not Blocking') AND mode_held != 'None'
        ORDER BY sid
        FETCH FIRST 25 ROWS ONLY
    """,
    "top_waits": """
        SELECT event,
               wait_class,
               total_waits,
               ROUND(time_waited_micro / 1e6, 1) AS time_waited_sec,
               ROUND(average_wait / 100, 3)      AS avg_wait_sec
        FROM v$system_event
        WHERE wait_class <> 'Idle'
        ORDER BY time_waited_micro DESC
        FETCH FIRST 15 ROWS ONLY
    """,
    "sga_components": """
        SELECT component,
               ROUND(current_size / 1024 / 1024, 1) AS mb
        FROM v$sga_dynamic_components
        WHERE current_size > 0
        ORDER BY current_size DESC
    """,
    "pga_stats": """
        SELECT name, value
        FROM v$pgastat
        WHERE name IN ('aggregate PGA target parameter',
                       'total PGA allocated',
                       'over allocation count',
                       'cache hit percentage',
                       'total freeable PGA memory')
        ORDER BY name
    """,
    "parameters": """
        SELECT name, value
        FROM v$parameter
        WHERE name IN ('sga_target','pga_aggregate_target','db_block_size',
                       'processes','sessions','open_cursors','cpu_count',
                       'memory_target','memory_max_target','spfile',
                       'db_files','control_files','compatible',
                       'db_create_file_dest','db_recovery_file_dest_size',
                       'archive_lag_target','fast_start_mttr_target')
        ORDER BY name
    """,
    "redo_log": """
        SELECT group#,
               thread#,
               sequence#,
               ROUND(bytes/1024/1024,1) AS mb,
               status,
               archived
        FROM v$log
        ORDER BY thread#, group#
    """,
    "redo_switches": """
        SELECT TO_CHAR(first_time,'YYYY-MM-DD HH24:MI') AS minute,
               COUNT(*) AS switches
        FROM v$log_history
        WHERE first_time > SYSDATE - 1
        GROUP BY TO_CHAR(first_time,'YYYY-MM-DD HH24:MI')
        ORDER BY minute DESC
        FETCH FIRST 30 ROWS ONLY
    """,
    "arch_dest": """
        SELECT dest_name,
               status,
               destination,
               target,
               schedule
        FROM v$archive_dest
        WHERE status <> 'INACTIVE'
        ORDER BY dest_name
    """,
    "users": """
        SELECT username,
               account_status,
               default_tablespace,
               temporary_tablespace,
               TO_CHAR(created,'YYYY-MM-DD') AS created,
           profile
        FROM dba_users
        WHERE oracle_maintained='N'
        ORDER BY created DESC
        FETCH FIRST 20 ROWS ONLY
    """,
    "users_count": "SELECT COUNT(*) AS total_users FROM dba_users",
    "tables_count": "SELECT COUNT(*) AS total_tables FROM dba_tables WHERE owner NOT IN ('SYS','SYSTEM')",
    "invalid_objects": """
        SELECT owner,
               object_type,
               COUNT(*) AS cnt
        FROM dba_objects
        WHERE status = 'INVALID'
        GROUP BY owner, object_type
        ORDER BY cnt DESC
        FETCH FIRST 15 ROWS ONLY
    """,
    "largest_tables": """
        SELECT owner,
               segment_name AS table_name,
               ROUND(bytes/1024/1024,1) AS mb
        FROM dba_segments
        WHERE segment_type = 'TABLE'
        ORDER BY bytes DESC
        FETCH FIRST 15 ROWS ONLY
    """,
    "largest_indexes": """
        SELECT owner,
               segment_name AS index_name,
               ROUND(bytes/1024/1024,1) AS mb
        FROM dba_segments
        WHERE segment_type = 'INDEX'
        ORDER BY bytes DESC
        FETCH FIRST 15 ROWS ONLY
    """,
    "largest_lobs": """
        SELECT owner,
               segment_name AS lob_name,
               ROUND(bytes/1024/1024,1) AS mb
        FROM dba_segments
        WHERE segment_type IN ('LOBSEGMENT','LOBINDEX')
        ORDER BY bytes DESC
        FETCH FIRST 10 ROWS ONLY
    """,
    "top_sql_by_elapsed": """
        SELECT sql_id,
               plan_hash_value,
               ROUND(elapsed_time/1e6,1) AS elapsed_sec,
               executions,
               buffer_gets,
               disk_reads,
               SUBSTR(sql_text,1,60) AS sql_text
        FROM v$sql
        WHERE executions > 0
        ORDER BY elapsed_time DESC
        FETCH FIRST 15 ROWS ONLY
    """,
    "top_sql_by_buffer_gets": """
        SELECT sql_id,
               plan_hash_value,
               buffer_gets,
               executions,
               ROUND(buffer_gets/GREATEST(executions,1),1) AS gets_per_exec,
               SUBSTR(sql_text,1,60) AS sql_text
        FROM v$sql
        WHERE executions > 0
        ORDER BY buffer_gets DESC
        FETCH FIRST 15 ROWS ONLY
    """,
    "top_sql_by_disk_reads": """
        SELECT sql_id,
               plan_hash_value,
               disk_reads,
               executions,
               SUBSTR(sql_text,1,60) AS sql_text
        FROM v$sql
        WHERE executions > 0
        ORDER BY disk_reads DESC
        FETCH FIRST 15 ROWS ONLY
    """,
    "sql_count": "SELECT COUNT(*) AS total_sql FROM v$sql",
    "db_cache_advice": """
        SELECT size_factor,
               ROUND(size_for_estimate/1024/1024,1) AS est_mb,
               estd_physical_reads AS est_reads
        FROM v$db_cache_advice
        WHERE name = 'DEFAULT'
        ORDER BY size_factor
    """,
    "pga_target_advice": """
        SELECT ROUND(pga_target_factor,2) AS factor,
               ROUND(estd_pga_cache_hit_percentage,2) AS est_hit_pct,
               estd_overalloc_count AS est_overalloc
        FROM v$pga_target_advice
        ORDER BY pga_target_factor
    """,
    "shared_pool_miss": """
        SELECT namespace,
               gets,
               gethits,
               reloads,
               invalidations,
               ROUND(gethitratio,4) AS hit_ratio,
               ROUND(pinhitratio,4) AS pin_ratio
        FROM v$librarycache
        WHERE gets > 0
        ORDER BY gets DESC
    """,
    "tablespace_files": """
        SELECT t.name AS tablespace,
               COUNT(f.file_id) AS files,
               ROUND(SUM(f.bytes)/1024/1024,1) AS total_mb,
               ROUND(NVL(SUM(fs.free_bytes),0)/1024/1024,1) AS free_mb
        FROM v$tablespace t
        JOIN dba_data_files f ON f.tablespace_name = t.name
        LEFT JOIN (SELECT file_id, tablespace_name, SUM(bytes) free_bytes
                   FROM dba_free_space GROUP BY file_id, tablespace_name) fs
               ON fs.file_id = f.file_id AND fs.tablespace_name = f.tablespace_name
        GROUP BY t.name
        ORDER BY total_mb DESC
    """,
    "memory_target": """
        SELECT name, ROUND(value/1024/1024,1) AS mb
        FROM v$parameter
        WHERE name IN ('memory_target','memory_max_target','sga_target','pga_aggregate_target')
        ORDER BY name
    """,
    "asm_diskgroups": """
        SELECT name, ROUND(total_mb,1) AS total_mb,
               ROUND((total_mb-free_mb),1) AS used_mb,
               ROUND(free_mb,1) AS free_mb,
               state
        FROM v$asm_diskgroup
        WHERE rownum <= 1
        UNION ALL
        SELECT 'no ASM' AS name, 0,0,0,'-'
        FROM dual WHERE NOT EXISTS (SELECT 1 FROM v$asm_diskgroup)
    """,
    "system_stats": """
        SELECT name, value
        FROM v$sysstat
        WHERE name IN ('DB time','DB CPU','user commits','user rollbacks',
                       'logical reads','physical reads','physical writes',
                       'redo size','parse count (total)','parse count (hard)',
                       'execute count','session logical reads',
                       'table scans (short tables)','table scans (long tables)',
                       'rows processed','enqueue waits')
        ORDER BY name
    """,
    "wait_classes": """
        SELECT wait_class,
               total_waits,
               ROUND(time_waited_micro/1e6,1) AS time_waited_sec
        FROM v$system_wait_class
        WHERE wait_class <> 'Idle'
        ORDER BY time_waited_micro DESC
    """,
    "resmgr": """
        SELECT name AS consumer_group,
               active_sessions,
               queue_length,
               cpu_wait_time,
               consumed_cpu_time
        FROM v$rsrc_consumer_group
        WHERE active_sessions > 0
        ORDER BY active_sessions DESC
        FETCH FIRST 10 ROWS ONLY
    """,
    "undo_usage": """
        SELECT tablespace_name,
               ROUND(SUM(bytes)/1024/1024,1) AS mb
        FROM dba_data_files
        WHERE tablespace_name IN (SELECT tablespace_name FROM dba_tablespaces WHERE contents='UNDO')
        GROUP BY tablespace_name
    """,
    "ts_free_space": """
        SELECT tablespace_name,
               ROUND(SUM(bytes)/1024/1024,1) AS free_mb,
               COUNT(*) AS chunks
        FROM dba_free_space
        GROUP BY tablespace_name
        ORDER BY free_mb DESC
    """,
}


# --- ASH analytics (eDB360-style 6a-6m) -----------------------------------
# Five time windows (mapped to begin_days, working_days_only) and three scopes.
ASH_WINDOWS: dict[str, dict[str, Any]] = {
    "1d":  {"begin_days": 1, "working_days": False, "label": "1 day"},
    "5wd": {"begin_days": 7, "working_days": True,  "label": "5 working days"},
    "7d":  {"begin_days": 7, "working_days": False, "label": "7 days"},
    "7wd": {"begin_days": 9, "working_days": True,  "label": "7 working days"},
    "9d":  {"begin_days": 9, "working_days": False, "label": "9 days of history"},
}
# Scope keys: 0=Cluster (all instances), 1=Instance 1, 2=Instance 2
ASH_SCOPES: dict[str, dict[str, Any]] = {
    "0": {"instance_filter": "",                       "label": "Cluster"},
    "1": {"instance_filter": "AND instance_number = 1", "label": "Instance 1"},
    "2": {"instance_filter": "AND instance_number = 2", "label": "Instance 2"},
}
# Chart-type → Plotly type (used by the front-end)
ASH_CHART_TYPES: dict[str, str] = {
    "bar":  "bar",
    "pie":  "pie",
    "line": "scatter",
}
# Each category: title, chart, dim_col (SQL expression that produces the label),
# value_col (SQL expression that produces the metric), extra_from (extra joins).
ASH_CATEGORIES: dict[str, dict[str, Any]] = {
    "6a": dict(title="Top Timed Classes",           chart="bar",  dim_col="NVL(wait_class,'CPU')",     value_col="COUNT(*)*10", extra_from=""),
    "6b": dict(title="Top Timed Events",            chart="bar",  dim_col="NVL(event,'CPU')",          value_col="COUNT(*)*10", extra_from=""),
    "6c": dict(title="Top SQL",                     chart="pie",  dim_col="sql_id",                    value_col="COUNT(*)*10", extra_from=""),
    "6d": dict(title="Top SQL - Time Series",       chart="line", dim_col="sql_id",                    value_col="COUNT(*)*10", extra_from="", time_series=True),
    "6e": dict(title="Top Programs",                chart="pie",  dim_col="NVL(program,'#')",          value_col="COUNT(*)*10", extra_from=""),
    "6f": dict(title="Top Modules and Actions",     chart="pie",  dim_col="NVL(module,'?')||'/'||NVL(action,'?')", value_col="COUNT(*)*10", extra_from=""),
    "6g": dict(title="Top Users",                   chart="pie",  dim_col="NVL(u.username,'#')",        value_col="COUNT(*)*10", extra_from="LEFT JOIN dba_users u ON u.user_id = h.user_id"),
    "6h": dict(title="Top PLSQL Procedures",        chart="pie",  dim_col="NVL(o.owner,'?')||'.'||NVL(o.object_name,'?')", value_col="COUNT(*)*10", extra_from="LEFT JOIN dba_objects o ON o.object_id = h.plsql_entry_object_id"),
    "6i": dict(title="Top Data Objects",            chart="pie",  dim_col="NVL(o.owner,'?')||'.'||NVL(o.object_name,'?')||NVL2(o.subobject_name,'.'||o.subobject_name,'')", value_col="COUNT(*)*10", extra_from="LEFT JOIN dba_objects o ON o.object_id = h.current_obj#"),
    "6j": dict(title="Top Services and Users",      chart="pie",  dim_col="NVL(s.name,'?')||'/'||NVL(u.username,'?')", value_col="COUNT(*)*10", extra_from="LEFT JOIN dba_users u ON u.user_id = h.user_id LEFT JOIN v$active_services s ON s.name_hash = h.service_hash"),
    "6k": dict(title="Top PHV (Plan Hash Value)",   chart="pie",  dim_col="TO_CHAR(plan_hash_value)",  value_col="COUNT(*)*10", extra_from=""),
    "6l": dict(title="Top FORCE_MATCHING_SIGNATURE",chart="pie",  dim_col="TO_CHAR(force_matching_signature)", value_col="COUNT(*)*10", extra_from=""),
    "6m": dict(title="Top PDBs",                    chart="pie",  dim_col="NVL((SELECT name FROM v$containers WHERE con_id = h.con_id),'#'||h.con_id)", value_col="COUNT(*)*10", extra_from=""),
}


# Common dimension column projection for the src CTE. Every ASH dimension we need is here
# so the outer query can reference any subset without re-aliasing.
ASH_SRC_PROJECTION = """
                SELECT
                    CAST(user_id AS NUMBER)         AS user_id,
                    CAST(sql_id AS VARCHAR2(13))    AS sql_id,
                    CAST(wait_class AS VARCHAR2(64))AS wait_class,
                    CAST(event AS VARCHAR2(64))     AS event,
                    CAST(program AS VARCHAR2(64))   AS program,
                    CAST(module AS VARCHAR2(64))    AS module,
                    CAST(action AS VARCHAR2(64))    AS action,
                    CAST(sql_plan_hash_value AS NUMBER) AS plan_hash_value,
                    CAST(force_matching_signature AS NUMBER) AS force_matching_signature,
                    CAST(plsql_entry_object_id AS NUMBER)    AS plsql_entry_object_id,
                    CAST("CURRENT_OBJ#" AS NUMBER)  AS current_obj_id,
                    CAST(service_hash AS NUMBER)    AS service_hash,
                    CAST(con_id AS NUMBER)          AS con_id,
                    CAST(inst_id AS NUMBER)         AS instance_number,
                    sample_time
                FROM gv$active_session_history
                WHERE sample_time > SYSDATE - {begin_days} {workday_clause}
                UNION ALL
                SELECT
                    user_id, sql_id, wait_class, event, program, module, action,
                    sql_plan_hash_value, force_matching_signature, plsql_entry_object_id,
                    "CURRENT_OBJ#", service_hash, con_id, instance_number, sample_time
                FROM dba_hist_active_sess_history
                WHERE sample_time > SYSDATE - {begin_days} {workday_clause}
"""


def _build_ash_query(category: str, window: str, scope: str, top_n: int = 15, time_bucket_minutes: Optional[int] = None) -> str:
    """Compose the SQL for an ASH category/window/scope combination.

    For 6d the result has columns (bucket, label, value).
    For all other categories the result is (label, value) ordered DESC.
    """
    if category not in ASH_CATEGORIES:
        raise HTTPException(status_code=400, detail=f"unknown ASH category '{category}'")
    if window not in ASH_WINDOWS:
        raise HTTPException(status_code=400, detail=f"unknown ASH window '{window}'")
    if scope not in ASH_SCOPES:
        raise HTTPException(status_code=400, detail=f"unknown ASH scope '{scope}'")
    spec = ASH_CATEGORIES[category]
    win = ASH_WINDOWS[window]
    inst = ASH_SCOPES[scope]["instance_filter"]
    workday_clause = "AND TO_CHAR(sample_time,'D') BETWEEN '2' AND '6'" if win["working_days"] else ""
    src_cte = ASH_SRC_PROJECTION.format(begin_days=win["begin_days"], workday_clause=workday_clause)
    if spec.get("time_series"):
        # 6d: time-bucketed SQL_ID activity. Pick a bucket size to give ~24 points across the window.
        bucket = time_bucket_minutes or max(5, int((win["begin_days"] * 24 * 60) / 24))
        return f"""
            WITH src AS ({src_cte})
            SELECT TO_CHAR(TRUNC(sample_time,'MI') + NUMTODSINTERVAL(FLOOR(TO_NUMBER(TO_CHAR(sample_time,'MI'))/{bucket})*{bucket},'MINUTE'),'YYYY-MM-DD HH24:MI') AS bucket,
                   sql_id AS label,
                   COUNT(*)*10 AS value
            FROM src h
            WHERE sql_id IS NOT NULL {inst}
            GROUP BY TRUNC(sample_time,'MI') + NUMTODSINTERVAL(FLOOR(TO_NUMBER(TO_CHAR(sample_time,'MI'))/{bucket})*{bucket},'MINUTE'),
                     sql_id
            ORDER BY bucket ASC, value DESC
        """
    # All other categories: build a category-specific outer SELECT.
    # Common CTE additions: pdb (containers), usr (dba_users), obj (dba_objects), svc (services).
    extra_ctes = """
        , pdb AS (SELECT con_id, name FROM v$containers)
        , usr AS (SELECT user_id, username FROM dba_users)
        , obj AS (SELECT object_id, owner, object_name, subobject_name FROM dba_objects)
        , svc AS (SELECT name_hash, name FROM v$active_services)
    """
    common_joins = """
        LEFT JOIN usr u ON u.user_id = h.user_id
        LEFT JOIN obj o_plsql ON o_plsql.object_id = h.plsql_entry_object_id
        LEFT JOIN obj o_data   ON o_data.object_id   = h.current_obj_id
        LEFT JOIN svc s        ON s.name_hash        = h.service_hash
        LEFT JOIN pdb p        ON p.con_id           = h.con_id
    """
    # Per-category label expression. NULL → group label "(null)" so we don't drop rows.
    label_exprs = {
        "6a": "NVL(wait_class,'CPU')",
        "6b": "NVL(event,'CPU')",
        "6c": "sql_id",
        "6e": "NVL(program,'#')",
        "6f": "NVL(module,'?')||'/'||NVL(action,'?')",
        "6g": "NVL(u.username,'#')",
        "6h": "NVL(o_plsql.owner,'?')||'.'||NVL(o_plsql.object_name,'?')",
        "6i": "NVL(o_data.owner,'?')||'.'||NVL(o_data.object_name,'?')||NVL2(o_data.subobject_name,'.'||o_data.subobject_name,'')",
        "6j": "NVL(s.name,'?')||'/'||NVL(u.username,'?')",
        "6k": "TO_CHAR(plan_hash_value)",
        "6l": "TO_CHAR(force_matching_signature)",
        "6m": "NVL(p.name,'#'||h.con_id)",
    }
    label = label_exprs[category]
    sql = f"""
        WITH src AS ({src_cte}){extra_ctes}
        SELECT {label} AS label,
               COUNT(*)*10 AS value
        FROM src h {common_joins}
        WHERE {label} IS NOT NULL {inst}
        GROUP BY {label}
        ORDER BY value DESC
        FETCH FIRST {top_n} ROWS ONLY
    """
    return sql


def _ash_meta() -> list[dict[str, Any]]:
    """Return a list of {key, title, chart} for all 13 ASH categories."""
    return [{"key": k, "title": v["title"], "chart": v["chart"]}
            for k, v in ASH_CATEGORIES.items()]


def _run_all(container_id: str = "default") -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    cid = _normalize_id(container_id)
    with _connect(cid) as conn:
        for name, sql in QUERIES.items():
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0].lower() for d in cur.description]
                out[name] = [dict(zip(cols, row)) for row in cur.fetchall()]
    # Drop datetime/datetime-like values that JSONResponse can't serialize by default.
    # (We only need this for the JSON endpoint; the template doesn't see this data.)
    for k, rows in out.items():
        for row in rows:
            for kk, vv in list(row.items()):
                if hasattr(vv, 'isoformat'):
                    row[kk] = vv.isoformat()
    out["__container__"] = cid  # marker so callers know which DB produced the data
    return out


# --- Routes ---
@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    container: Optional[str] = Query(default=None),
    ash_cat: Optional[str] = Query(default=None),
    ash_win: Optional[str] = Query(default=None),
    ash_scp: Optional[str] = Query(default=None),
):
    cid = _normalize_id(container)
    if cid != "default" and _load_container(cid) is None:
        raise HTTPException(status_code=404, detail=f"Unknown container '{cid}'")
    try:
        data = _run_all(cid)
    except Exception as exc:  # connection/credential failure etc.
        # Render the chrome with an error banner instead of 500-ing the whole page.
        data = {"__error__": str(exc), "__container__": cid}
    safe = json.loads(json.dumps(data, default=str))
    chart_keys = [
        'tablespaces','sga_components','pga_stats','wait_classes','top_waits',
        'db_cache_advice','pga_target_advice','system_stats','largest_tables',
        'largest_indexes','largest_lobs','top_sql_by_elapsed',
        'top_sql_by_buffer_gets','top_sql_by_disk_reads','tablespace_files',
        'memory_target','shared_pool_miss',
    ]
    charts = {k: safe.get(k, []) for k in chart_keys}
    containers = _list_containers()
    return templates.TemplateResponse("index.html", {
        "request": request, "data": safe, "charts": charts,
        "containers": containers, "active_container": cid,
        "ash_categories": _ash_meta(),
        "ash_windows": [{"key": k, "label": v["label"]} for k, v in ASH_WINDOWS.items()],
        "ash_scopes":   [{"key": k, "label": v["label"]} for k, v in ASH_SCOPES.items()],
        "ash_active_cat": ash_cat or "6a",
        "ash_active_win": ash_win or "1d",
        "ash_active_scp": ash_scp or "0",
    })


class _JsonResp(JSONResponse):
    def render(self, content: Any) -> bytes:
        import json
        return json.dumps(
            content, default=_json_default, ensure_ascii=False
        ).encode("utf-8")


@app.get("/api/metrics")
def api_metrics(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    return _JsonResp(_run_all(cid))


# --- ASH analytics API ---
@app.get("/api/ash/categories")
def api_ash_categories() -> dict[str, Any]:
    """Return the list of ASH categories, windows and scopes for the front-end."""
    return {
        "categories": _ash_meta(),
        "windows": [{"key": k, "label": v["label"]} for k, v in ASH_WINDOWS.items()],
        "scopes": [{"key": k, "label": v["label"]} for k, v in ASH_SCOPES.items()],
    }


@app.get("/api/ash/{category}")
def api_ash(category: str,
            window: str = Query(default="1d"),
            scope: str = Query(default="0"),
            container: Optional[str] = Query(default=None),
            top: int = Query(default=15, ge=1, le=100)) -> _JsonResp:
    """Run the ASH SQL for the given category/window/scope and return rows.

    For 6d the response has rows = [{bucket, label, value}, ...] sorted by bucket.
    For 6a/6b/6c/...  the response is rows = [{label, value}, ...] sorted by value DESC.
    """
    cid = _normalize_id(container)
    spec = ASH_CATEGORIES.get(category)
    if not spec:
        raise HTTPException(status_code=404, detail=f"unknown ASH category '{category}'")
    sql = _build_ash_query(category, window, scope, top_n=top)
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0].lower() for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as exc:
        return _JsonResp({"error": str(exc), "rows": [], "category": category,
                          "window": window, "scope": scope, "chart": spec["chart"],
                          "title": spec["title"]})
    # Serialize dates/timestamps
    for r in rows:
        for kk, vv in list(r.items()):
            if hasattr(vv, "isoformat"):
                r[kk] = vv.isoformat()
            elif isinstance(vv, str) and vv and vv.replace("-", "").replace(":", "").replace(" ", "").isdigit() and len(vv) > 10:
                # leave as-is; front-end will parse
                pass
    return _JsonResp({
        "category": category,
        "title": spec["title"],
        "chart": spec["chart"],
        "window": window,
        "window_label": ASH_WINDOWS[window]["label"],
        "scope": scope,
        "scope_label": ASH_SCOPES[scope]["label"],
        "rows": rows,
    })


# --- SQL Plan Change History (eDB360-style "set lines 155" report) ---------
# This endpoint returns the per-snapshot deltas for a given SQL_ID from
# DBA_HIST_SQLSTAT joined with DBA_HIST_SNAPSHOT, mirroring the output of
# the eDB360 "plan change" report:
#
#   col execs for 999,999,999
#   col avg_etime for 999,999.999
#   col avg_lio for 999,999,999.9
#   col begin_interval_time for a30
#   col node for 99999
#   break on plan_hash_value on startup_time skip 1
#   select ss.snap_id, ss.instance_number node, begin_interval_time, sql_id,
#          plan_hash_value, nvl(executions_delta,0) execs,
#          (elapsed_time_delta/decode(nvl(executions_delta,0),0,1,executions_delta))/1000000 avg_etime,
#          (buffer_gets_delta/decode(nvl(buffer_gets_delta,0),0,1,executions_delta)) avg_lio
#   from DBA_HIST_SQLSTAT S, DBA_HIST_SNAPSHOT SS
#   where sql_id = nvl('&sql_id','4dqs2k5tynk61')
#     and ss.snap_id = S.snap_id
#     and ss.instance_number = S.instance_number
#     and executions_delta > 0
#   order by 1, 2, 3
#
# /  <-- (terminator)
@app.get("/api/sql/plan_changes")
def api_sql_plan_changes(
    sql_id: str = Query(..., min_length=1, max_length=20),
    container: Optional[str] = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
) -> _JsonResp:
    """Return the per-snapshot execution history for a SQL_ID.

    Each row is a (snap_id, instance_number) tuple with the begin_interval_time,
    the plan_hash_value active during that snapshot, the executions_delta,
    avg_etime (seconds) and avg_lio (buffer gets per exec) computed exactly the
    same way as the eDB360 report (guarding against zero executions).
    """
    cid = _normalize_id(container)
    sql_text = """
        SELECT ss.snap_id,
               ss.instance_number   AS node,
               TO_CHAR(begin_interval_time, 'YYYY-MM-DD HH24:MI:SS') AS begin_interval_time,
               s.sql_id,
               s.plan_hash_value,
               NVL(s.executions_delta, 0)                                                AS execs,
               (s.elapsed_time_delta / DECODE(NVL(s.executions_delta, 0), 0, 1, s.executions_delta)) / 1000000.0 AS avg_etime,
               (s.buffer_gets_delta  / DECODE(NVL(s.buffer_gets_delta,  0), 0, 1, s.executions_delta))              AS avg_lio,
               DBID_TO_STARTUP_TIME(s.dbid, s.instance_number, s.snap_id - 1) AS startup_time
          FROM dba_hist_sqlstat s
          JOIN dba_hist_snapshot ss
            ON ss.snap_id        = s.snap_id
           AND ss.instance_number = s.instance_number
           AND ss.dbid            = s.dbid
         WHERE s.sql_id = :sql_id
           AND s.executions_delta > 0
         ORDER BY s.snap_id, s.instance_number
         FETCH FIRST :lim ROWS ONLY
    """
    # DBID_TO_STARTUP_TIME isn't a real function — replace with the simpler
    # approach of joining to DBA_HIST_DATABASE_INSTANCE for startup_time.
    #
    # Restrict to the *current* database's dbid.  In a recycled container
    # (e.g. when an old Oracle Free image was replaced) the AWR can carry
    # rows from the previous dbid, which would cause every plan-change
    # query to return duplicate rows for the same snap/instance.  V$DATABASE
    # is the source of truth for "this container right now".
    sql_text = """
        SELECT ss.snap_id,
               ss.instance_number   AS node,
               TO_CHAR(begin_interval_time, 'YYYY-MM-DD HH24:MI:SS') AS begin_interval_time,
               s.sql_id,
               s.plan_hash_value,
               NVL(s.executions_delta, 0)                                                AS execs,
               (s.elapsed_time_delta / DECODE(NVL(s.executions_delta, 0), 0, 1, s.executions_delta)) / 1000000.0 AS avg_etime,
               (s.buffer_gets_delta  / DECODE(NVL(s.buffer_gets_delta,  0), 0, 1, s.executions_delta))              AS avg_lio,
               TO_CHAR(di.startup_time, 'YYYY-MM-DD HH24:MI:SS')    AS startup_time
          FROM dba_hist_sqlstat s
          JOIN dba_hist_snapshot ss
            ON ss.snap_id        = s.snap_id
           AND ss.instance_number = s.instance_number
           AND ss.dbid            = s.dbid
          LEFT JOIN dba_hist_database_instance di
            ON di.dbid            = ss.dbid
           AND di.instance_number = ss.instance_number
           AND di.startup_time    <= ss.begin_interval_time
           AND di.startup_time    = (
                 SELECT MAX(di2.startup_time)
                   FROM dba_hist_database_instance di2
                  WHERE di2.dbid            = ss.dbid
                    AND di2.instance_number = ss.instance_number
                    AND di2.startup_time   <= ss.begin_interval_time
               )
         WHERE s.sql_id = :sql_id
           AND s.executions_delta > 0
           AND s.dbid = (SELECT dbid FROM v$database)
         ORDER BY s.snap_id, s.instance_number
         FETCH FIRST :lim ROWS ONLY
    """
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql_text, {"sql_id": sql_id, "lim": int(limit)})
                cols = [d[0].lower() for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as exc:
        return _JsonResp({"error": str(exc), "rows": [], "sql_id": sql_id})
    # Mark plan changes (when plan_hash_value changes between consecutive snaps
    # on the same instance).  The eDB360 report uses a `break on plan_hash_value`
    # to make those transitions visible.
    prev = {}
    plan_changes: list[dict] = []
    for r in rows:
        key = (r.get("node"), r.get("startup_time"))
        phv = r.get("plan_hash_value")
        is_change = prev.get(key) is not None and prev[key] != phv
        r["plan_change"] = is_change
        if is_change:
            plan_changes.append({
                "node": r.get("node"),
                "startup_time": r.get("startup_time"),
                "from_phv": prev[key],
                "to_phv": phv,
                "snap_id": r.get("snap_id"),
                "begin_interval_time": r.get("begin_interval_time"),
            })
        prev[key] = phv
    return _JsonResp({
        "sql_id": sql_id,
        "rows": rows,
        "plan_changes": plan_changes,
        "count": len(rows),
    })


@app.get("/api/sql/text")
def api_sql_text(
    sql_id: str = Query(..., min_length=1, max_length=20),
    container: Optional[str] = Query(default=None),
) -> _JsonResp:
    """Return the SQL text for a given SQL_ID from v$sql (memory) preferred
    over dba_hist_sqltext (AWR)."""
    cid = _normalize_id(container)
    sql = """
        SELECT sql_fulltext AS sql_text FROM v$sql WHERE sql_id = :sql_id AND rownum = 1
        UNION ALL
        SELECT sql_text FROM dba_hist_sqltext WHERE sql_id = :sql_id AND rownum = 1
    """
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql, {"sql_id": sql_id})
                row = cur.fetchone()
                if not row:
                    return _JsonResp({"sql_id": sql_id, "sql_text": None})
                # Long SQL text: v$sql.sql_fulltext is a CLOB
                txt = row[0]
                if hasattr(txt, "read"):
                    txt = txt.read()
                return _JsonResp({"sql_id": sql_id, "sql_text": str(txt)})
    except Exception as exc:
        return _JsonResp({"error": str(exc), "sql_id": sql_id, "sql_text": None})


@app.post("/api/sql/exec")
def api_sql_exec(payload: dict[str, Any]) -> _JsonResp:
    """Run an ad-hoc SQL statement against the chosen container.

    Returns `{columns, rows, rowcount, elapsed_ms, error, is_select}`.
    Detects SELECT/WITH queries and fetches all rows.  For DML/DDL
    returns the rowcount instead.  Result rows are JSON-friendly (CLOB
    and LONG values are coerced to strings).
    """
    sql = (payload or {}).get("sql", "")
    container = (payload or {}).get("container")
    max_rows = int((payload or {}).get("max_rows", 500))
    if not isinstance(sql, str) or not sql.strip():
        return _JsonResp({"error": "sql is required", "sql": sql})

    cid = _normalize_id(container)
    # Strip a single trailing semicolon (and any trailing whitespace) so
    # SQL*Plus-style input like `SELECT … FROM dual;` is accepted.  We
    # keep interior semicolons untouched because PL/SQL blocks rely on
    # them.  Multiple trailing semicolons are also collapsed.
    sql_clean = sql.rstrip().rstrip(";").rstrip()
    if not sql_clean.strip():
        return _JsonResp({"error": "sql is required", "sql": sql})
    sql = sql_clean

    is_select = bool(
        re.match(r"^\s*(select|with)\b", sql, re.IGNORECASE | re.DOTALL)
    )

    start = time.time()
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                if is_select:
                    desc = cur.description or []
                    columns = [d[0].lower() for d in desc]
                    raw = cur.fetchmany(max_rows)
                    rows = [[_cell(v) for v in r] for r in raw]
                    return _JsonResp({
                        "columns": columns,
                        "rows": rows,
                        "rowcount": len(rows),
                        "truncated": len(rows) == max_rows,
                        "elapsed_ms": int((time.time() - start) * 1000),
                        "is_select": True,
                        "error": None,
                    })
                else:
                    rc = cur.rowcount
                    # Commit DML/PLSQL by default (mirrors SQL*Plus).
                    conn.commit()
                    return _JsonResp({
                        "columns": [],
                        "rows": [],
                        "rowcount": rc,
                        "elapsed_ms": int((time.time() - start) * 1000),
                        "is_select": False,
                        "error": None,
                    })
    except Exception as exc:
        return _JsonResp({
            "error": str(exc),
            "columns": [],
            "rows": [],
            "rowcount": 0,
            "elapsed_ms": int((time.time() - start) * 1000),
            "is_select": is_select,
        })


@app.get("/sql/plan", response_class=HTMLResponse)
def sql_plan_page(
    request: Request,
    sql_id: str = Query(..., min_length=1, max_length=20),
    container: Optional[str] = Query(default=None),
    from_: Optional[str] = Query(default=None, alias="from"),
) -> HTMLResponse:
    """Render the SQL Plan Change detail page for a given SQL_ID."""
    cid = _normalize_id(container)
    return templates.TemplateResponse("sql_plan.html", {
        "request": request,
        "sql_id": sql_id,
        "container": cid,
        "from": from_ or "",
    })


@app.get("/sql/console", response_class=HTMLResponse)
def sql_console_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Render the SQL Console page — ad-hoc query executor."""
    cid = _normalize_id(container)
    return templates.TemplateResponse("sql_console.html", {
        "request": request,
        "container": cid,
    })


# ---------------------------------------------------------------------------
# Top Activities page (AWS RDS Performance Insights style)
# ---------------------------------------------------------------------------
# Two new JSON endpoints that feed the new /top page:
#
#   GET /api/top/waits?container=&minutes=&top=
#       → Top N wait events from gv$active_session_history over the last
#         <minutes> minutes, aggregated by wait_event with active-session
#         count and total wait time.
#
#   GET /api/top/sqls?container=&minutes=&top=
#       → Top N SQL statements ordered by total elapsed time in the last
#         <minutes> minutes, with executions, buffer_gets, disk_reads, and
#         the active plan_hash_value.
#
# The /top page itself is rendered by the html_route below and lives in
# templates/top_activities.html.
# Both columns (wait_event, wait_class) exist in Enterprise, but Oracle 23c Free
# only ships WAIT_CLASS in gv$active_session_history. Probe the column first.
TOP_ACTIVITIES_SQL_WAITS_BASE = """
SELECT  /*+ PARALLEL(4) */
        wait_class,
        COUNT(*)                                                       AS samples,
        ROUND(COUNT(*) * 10 /
              NULLIF(SUM(COUNT(*)) OVER () * 10, 0) * 100, 2)          AS pct
FROM    gv$active_session_history
WHERE   sample_time > SYSDATE - ({minutes} / 1440.0)
  AND   wait_class <> 'Idle'
GROUP   BY wait_class
ORDER   BY samples DESC
FETCH FIRST {top} ROWS ONLY
"""

TOP_ACTIVITIES_SQL_SQLS = """
SELECT  /*+ PARALLEL(4) */
        s.sql_id,
        s.plan_hash_value,
        s.inst_id,
        s.executions                                  AS execs,
        s.elapsed_time                                AS elapsed_micro,
        CASE WHEN s.executions > 0
             THEN ROUND(s.elapsed_time / s.executions / 1000, 3)
             ELSE NULL END                            AS avg_etime_ms,
        s.buffer_gets                                 AS lios,
        s.disk_reads                                  AS pio,
        s.rows_processed                              AS rows_proc,
        SUBSTR(TRIM(COALESCE(
            (SELECT sql_text FROM dba_hist_sqltext t WHERE t.sql_id = s.sql_id AND ROWNUM = 1),
            (SELECT sql_fulltext FROM gv$sql       t WHERE t.sql_id = s.sql_id AND t.inst_id = s.inst_id AND ROWNUM = 1)
        )), 1, 200)                                    AS sql_text
FROM    gv$sql s
WHERE   s.last_active_time > SYSDATE - (:minutes / 1440.0)
  AND   s.executions > 0
ORDER BY s.elapsed_time DESC
FETCH FIRST :top ROWS ONLY
"""


@app.get("/api/top/waits")
def api_top_waits(
    container: Optional[str] = Query(default=None),
    minutes: int = Query(default=15, ge=1, le=1440),
    top: int = Query(default=15, ge=1, le=100),
) -> _JsonResp:
    """Top wait events from ASH — the upper graph in /top.

    Oracle 23c Free only exposes WAIT_CLASS in gv$active_session_history,
    so we group by wait_class only. Enterprise/Standard editions will return
    the same shape.
    """
    cid = _normalize_id(container)
    sql = TOP_ACTIVITIES_SQL_WAITS_BASE.format(minutes=minutes, top=top)
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0].lower() for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as exc:
        return _JsonResp({"error": str(exc), "rows": [], "minutes": minutes, "top": top})
    for r in rows:
        for kk, vv in list(r.items()):
            if hasattr(vv, "isoformat"):
                r[kk] = vv.isoformat()
    return _JsonResp({
        "minutes": minutes,
        "top": top,
        "rows": rows,
        "title": f"Top wait classes — last {minutes} min",
    })


@app.get("/api/top/sqls")
def api_top_sqls(
    container: Optional[str] = Query(default=None),
    minutes: int = Query(default=15, ge=1, le=1440),
    top: int = Query(default=20, ge=1, le=200),
) -> _JsonResp:
    """Top SQLs by elapsed time — the lower table in /top."""
    cid = _normalize_id(container)
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(TOP_ACTIVITIES_SQL_SQLS, {"minutes": minutes, "top": top})
                cols = [d[0].lower() for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception as exc:
        return _JsonResp({"error": str(exc), "rows": [], "minutes": minutes, "top": top})
    for r in rows:
        for kk, vv in list(r.items()):
            if hasattr(vv, "isoformat"):
                r[kk] = vv.isoformat()
    return _JsonResp({
        "minutes": minutes,
        "top": top,
        "rows": rows,
        "title": f"Top SQL by elapsed time — last {minutes} min",
    })


@app.get("/top", response_class=HTMLResponse)
def top_activities_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Render the AWS RDS Performance Insights-style Top Activities page."""
    cid = _normalize_id(container)
    containers = _list_containers()
    return templates.TemplateResponse("top_activities.html", {
        "request": request,
        "container": cid,
        "containers": containers,
    })


# ---------------------------------------------------------------------------
# Oracle SQL Tuning Advisor (DBMS_SQLTUNE) wrapper
# ---------------------------------------------------------------------------
# Oracle ships a built-in SQL Tuning Advisor (STA) that the OEM Database
# Express "SQL Tuning Advisor" page calls into via DBMS_SQLTUNE.  We
# surface the same workflow through a JSON endpoint so the /sql/plan
# page can render the standard STA recommendation set.
#
# Workflow (mirrors what OEM does):
#   1) create_tuning_task(sql_id, time_limit)   -- builds a STA task
#   2) execute_tuning_task(task_name)           -- runs the advisor
#   3) report_tuning_task(task_name, 'TEXT')    -- pulls the report
#   4) implement_tuning_task(task_name, 'TRUE') -- (optional) accept
#
# The endpoint can also drain the parsed findings (recommendation id,
# rationale, benefit %, command) by querying
#   SELECT * FROM dba_advisor_recommendations WHERE task_name = ...
# which is the same source OEM's "Recommendations" list comes from.


_STA_ALREADY_EXISTS_ERRNO = -29492  # ORA-29492 for "task already exists"


@app.post("/api/sql/tuning_advisor")
def api_sql_tuning_advisor(payload: dict[str, Any]) -> _JsonResp:
    """Run Oracle's SQL Tuning Advisor on a given SQL_ID.

    Request body (JSON):
        {
          "sql_id":     "bf995fzyzbp7a",       # required
          "container":  "prod01a",             # optional, defaults to first
          "time_limit": 30,                    # seconds, default 30
          "task_name":  "sta_<sql_id>_<ts>"    # optional auto-generated
          "report_format": "TEXT"             # TEXT | HTML | XML
        }

    Returns:
        {
          "sql_id":     "...",
          "task_name":  "...",
          "executed":   true,
          "elapsed_sec": 5.3,
          "findings":   [ {id, type, rank, parent, message, command?, benefit?}, ... ],
          "report":     "...full report text...",
          "report_format": "TEXT",
          "actions":    [ "ACCEPT", "REJECT", "IMPLEMENT" ]  # not run, just suggested
        }
    """
    sql_id = (payload.get("sql_id") or "").strip().lower()
    if not sql_id:
        return _JsonResp({"error": "sql_id is required"})

    container = payload.get("container")
    cid = _normalize_id(container)
    # Accept both `time_limit` and `time_limit_sec` (the UI uses the latter).
    time_limit = int(payload.get("time_limit") or payload.get("time_limit_sec") or 30)
    if time_limit < 5: time_limit = 5
    if time_limit > 3600: time_limit = 3600
    report_format = (payload.get("report_format") or "TEXT").upper()
    if report_format not in ("TEXT", "HTML", "XML"):
        report_format = "TEXT"
    scope = (payload.get("scope") or "comprehensive").upper()
    if scope not in ("COMPREHENSIVE", "LIMITED"):
        scope = "COMPREHENSIVE"

    # A unique task name keeps concurrent calls from clobbering each other.
    ts = dt.datetime.now().strftime("%Y%m%d%H%M%S%f")
    task_name = (payload.get("task_name") or f"sta_{sql_id}_{ts}")[:30].lower()
    # Oracle's identifier limit is 30 chars; clamp defensively.
    task_name = re.sub(r"[^a-z0-9_$#]", "_", task_name)[:30] or f"sta_{ts}"[:30]

    t0 = time.time()
    executed = False
    error: str | None = None
    report_text: str = ""
    findings: list[dict[str, Any]] = []

    try:
        with _connect(cid) as conn:
            cur = conn.cursor()
            try:
                # 1) create_tuning_task
                #    signature: dbms_sqltune.create_tuning_task(
                #        sql_id       IN VARCHAR2,
                #        task_name    IN VARCHAR2 := null,
                #        scope        IN VARCHAR2 := 'COMPREHENSIVE',
                #        time_limit   IN NUMBER   := 900
                #    ) RETURNS VARCHAR2
                cur.execute(
                    "BEGIN :tn := dbms_sqltune.create_tuning_task("
                    "  sql_id => :sid, task_name => :tname, scope => :sc, time_limit => :tl); END;",
                    {"tn": cur.var(str, 200), "sid": sql_id, "tname": task_name, "sc": scope, "tl": time_limit},
                )
                task_name = cur.var(200).getvalue() if False else task_name
                # The OUT bind above binds the name; pull it back via bindvar.
                # Easier: re-select the just-created task name from dba_advisor_tasks.
                cur.execute(
                    "SELECT task_name FROM dba_advisor_tasks "
                    "WHERE task_name = :tn ORDER BY execution_start DESC FETCH FIRST 1 ROW ONLY",
                    {"tn": task_name},
                )
                row = cur.fetchone()
                if row and row[0]:
                    task_name = row[0]

                # 2) execute_tuning_task
                cur.execute(
                    "BEGIN dbms_sqltune.execute_tuning_task(task_name => :tn); END;",
                    {"tn": task_name},
                )
                executed = True

                # 3) Drain dbms_output (some STA versions write hints there)
                status_var = cur.var(int)
                line_var = cur.var(str, 32767)
                cur.callproc("dbms_output.enable", [1000000])
                for _ in range(50):
                    try:
                        cur.callproc("dbms_output.get_line", [line_var, status_var])
                    except Exception:
                        break
                    if status_var.getvalue() != 0:
                        break

                # 4) report_tuning_task
                cur.execute(
                    "SELECT dbms_sqltune.report_tuning_task(:tn, :fmt) FROM dual",
                    {"tn": task_name, "fmt": report_format},
                )
                row = cur.fetchone()
                if row and row[0]:
                    report_text = str(row[0])
                if hasattr(report_text, "read"):  # CLOB fallback
                    report_text = report_text.read() or ""

                # 5) Pull structured findings + recommendations.
                #    DBA_ADVISOR_FINDINGS holds the human-readable MESSAGE
                #    (one per finding), and DBA_ADVISOR_RECOMMENDATIONS holds
                #    the rank/benefit per recommendation.
                cur.execute(
                    """
                    SELECT finding_id, type, impact, message, more_info
                      FROM dba_advisor_findings
                     WHERE task_name = :tn
                     ORDER BY finding_id
                    """,
                    {"tn": task_name},
                )
                for fid, ftype, impact, msg, more in cur.fetchall():
                    findings.append({
                        "kind": "finding",
                        "id": fid,
                        "type": ftype,
                        "rank": impact,
                        "message": msg,
                        "more_info": more,
                    })

                cur.execute(
                    """
                    SELECT rec_id, type, rank, parent_rec_ids, benefit
                      FROM dba_advisor_recommendations
                     WHERE task_name = :tn
                     ORDER BY rank NULLS LAST, rec_id
                    """,
                    {"tn": task_name},
                )
                for rid, rtype, rrank, parent, benefit in cur.fetchall():
                    findings.append({
                        "kind": "recommendation",
                        "id": rid,
                        "type": rtype,
                        "rank": rrank,
                        "parent": parent,
                        "benefit": benefit,
                    })

                # 6) Pull actions (the 'command' column on the ACTIONS table
                #    has the actual SQL to accept / reject a rec).
                try:
                    cur.execute(
                        "SELECT rec_id, action_id, command, message "
                        "FROM dba_advisor_actions WHERE task_name = :tn "
                        "ORDER BY rec_id, action_id",
                        {"tn": task_name},
                    )
                    for rid, aid, cmd, amsg in cur.fetchall():
                        findings.append({
                            "kind": "action",
                            "id": rid,
                            "action_id": aid,
                            "type": "action",
                            "command": cmd,
                            "message": amsg or f"[action] rec={rid} action={aid}",
                        })
                except Exception:
                    pass  # not all DB versions populate dba_advisor_actions
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
    except Exception as exc:
        error = str(exc)
        # If the task already exists, drop + retry once.
        if _STA_ALREADY_EXISTS_ERRNO and str(_STA_ALREADY_EXISTS_ERRNO) in error:
            try:
                with _connect(cid) as conn:
                    cur = conn.cursor()
                    try:
                        cur.execute(
                            "BEGIN dbms_sqltune.drop_tuning_task(task_name => :tn); END;",
                            {"tn": task_name},
                        )
                    finally:
                        cur.close()
                # Retry by recursing once with a brand-new task name
                payload2 = dict(payload)
                payload2["task_name"] = f"sta_{sql_id}_{int(time.time())}"[:30]
                return api_sql_tuning_advisor(payload2)
            except Exception as exc2:
                error = f"{error} | drop+retry failed: {exc2}"

    elapsed = round(time.time() - t0, 2)
    # Split findings into the three buckets the front-end expects so it
    # can render "Finding" / "Recommendation" / "Action" sections separately.
    f_findings      = [x for x in findings if x.get("kind") == "finding"]
    f_recommendations = [x for x in findings if x.get("kind") == "recommendation"]
    f_actions       = [x for x in findings if x.get("kind") == "action"]
    return _JsonResp({
        "sql_id": sql_id,
        "task_name": task_name,
        "executed": executed,
        "elapsed_sec": elapsed,
        "findings": f_findings,
        "recommendations": f_recommendations,
        "actions": f_actions,
        "report": report_text,
        "report_format": report_format,
        "error": error,
    })


@app.post("/api/sql/tuning_advisor/{action}")
def api_sql_tuning_advisor_action(action: str, payload: dict[str, Any]) -> _JsonResp:
    """ACCEPT / REJECT / IMPLEMENT a recommendation from a STA task.

    POST /api/sql/tuning_advisor/implement
    body: { "task_name": "sta_...", "rec_id": 1, "container": "..." }

    Mapping (Oracle's STA does not have generic accept_tuning_task /
    reject_tuning_task; the action has to be done per-recommendation-type):
        ACCEPT    → dbms_sqltune.accept_sql_profile(task_name, rec_id) for SQL PROFILE recs,
                    or dbms_sqltune.accept_tuning_task (if Oracle version supports it)
        REJECT    → drop the task (dbms_sqltune.drop_tuning_task) — REJECT_TUNING_TASK
                    does not exist; the only way to "reject" a STA recommendation is
                    to either ignore it or drop the whole task.
        IMPLEMENT → dbms_sqltune.implement_tuning_task(task_name, rec_id)
    """
    task_name = (payload.get("task_name") or "").strip()
    rec_id = payload.get("rec_id")
    if not task_name or rec_id is None:
        return _JsonResp({"error": "task_name and rec_id are required"})
    cid = _normalize_id(payload.get("container"))
    action = (action or "").upper()

    # Map action → SQL block.  We do this with a single string per action so we
    # can show a meaningful error if the procedure does not exist on the
    # target DB version.
    action_sql = {
        "ACCEPT": (
            "BEGIN\n"
            "  -- try accept_sql_profile first (the common case)\n"
            "  BEGIN\n"
            "    dbms_sqltune.accept_sql_profile(\n"
            "      task_name => :tn, rec_id => :rid, force_match => FALSE);\n"
            "  EXCEPTION WHEN OTHERS THEN\n"
            "    -- fall back to accept_tuning_task on newer DBs\n"
            "    dbms_sqltune.accept_tuning_task(task_name => :tn, rec_id => :rid);\n"
            "  END;\n"
            "END;"
        ),
        "REJECT": (
            "BEGIN dbms_sqltune.drop_tuning_task(task_name => :tn); END;"
        ),
        "IMPLEMENT": (
            "BEGIN dbms_sqltune.implement_tuning_task(task_name => :tn, rec_id => :rid); END;"
        ),
    }.get(action)

    if not action_sql:
        return _JsonResp({"error": f"unknown action: {action}",
                          "valid": ["accept", "reject", "implement"]})
    # REJECT (drop_task) doesn't use :rid
    if action == "REJECT":
        bind_vars = {"tn": task_name}
    else:
        bind_vars = {"tn": task_name, "rid": int(rec_id)}
    try:
        with _connect(cid) as conn:
            cur = conn.cursor()
            try:
                cur.execute(action_sql, bind_vars)
            finally:
                cur.close()
        return _JsonResp({"ok": True, "action": action, "task_name": task_name, "rec_id": rec_id})
    except Exception as exc:
        return _JsonResp({"error": str(exc), "action": action})


# ---------------------------------------------------------------------------
# Oracle Plan-Forcing endpoints (Carlos Sierra's COE technique, simplified).
# ---------------------------------------------------------------------------
# 1) GET  /api/sql/plans       — list distinct plan_hash_values for a SQL_ID
#                                from gv$sql_plan (memory) and
#                                dba_hist_sql_plan (AWR).
# 2) POST /api/sql/plan_force  — accept {sql_id, plan_hash_value, container,
#                                force_match}.  Pulls the SQL_TEXT and the
#                                outline hints from the OTHER_XML of the
#                                requested plan, then creates a SQL Profile
#                                via dbms_sqltune.import_sql_profile pinned
#                                to that plan.  The profile is named
#                                `coe_<sql_id>_<plan_hash>` so it can later
#                                be dropped with dbms_sqltune.drop_sql_profile.
# 3) POST /api/sql/plan_flush  — wrapper that runs flush_sql.sql against a
#                                given sql_id, so the newly-pinned plan is
#                                picked up on the next parse.


def _plan_list_query() -> str:
    """Combined query that returns every distinct plan_hash_value for a SQL_ID
    along with a friendly source tag (memory or AWR) and the most recent
    exec stats.  Mirrors the first CTE of coe.sql."""
    return """
        WITH mem AS (
            SELECT DISTINCT plan_hash_value, inst_id AS instance_number,
                   'memory' AS source
              FROM gv$sql_plan
             WHERE sql_id = :sql_id AND other_xml IS NOT NULL
        ),
        awr AS (
            SELECT DISTINCT plan_hash_value,
                   1 AS instance_number,
                   'awr' AS source
              FROM dba_hist_sql_plan
             WHERE sql_id = :sql_id AND other_xml IS NOT NULL
               AND dbid = (SELECT dbid FROM v$database)
        ),
        stats AS (
            SELECT plan_hash_value,
                   SUM(executions_delta) AS execs,
                   SUM(elapsed_time_delta) / NULLIF(SUM(executions_delta), 0) / 1e6 AS avg_etime_secs
              FROM dba_hist_sqlstat
             WHERE sql_id = :sql_id
               AND dbid = (SELECT dbid FROM v$database)
             GROUP BY plan_hash_value
        )
        SELECT m.plan_hash_value,
               m.instance_number,
               m.source,
               NVL(s.execs, 0)        AS execs,
               NVL(s.avg_etime_secs, 0) AS avg_etime_secs
          FROM mem m
          LEFT JOIN stats s ON s.plan_hash_value = m.plan_hash_value
         UNION
        SELECT a.plan_hash_value,
               a.instance_number,
               a.source,
               NVL(s.execs, 0)        AS execs,
               NVL(s.avg_etime_secs, 0) AS avg_etime_secs
          FROM awr a
          LEFT JOIN stats s ON s.plan_hash_value = a.plan_hash_value
         ORDER BY source DESC, instance_number, plan_hash_value
    """


@app.get("/api/sql/plans")
def api_sql_plans(
    sql_id: str = Query(..., min_length=1, max_length=20),
    container: Optional[str] = Query(default=None),
) -> _JsonResp:
    """Return the list of distinct plan_hash_values known for SQL_ID."""
    cid = _normalize_id(container)
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(_plan_list_query(), {"sql_id": sql_id})
                rows = cur.fetchall()
                cols = [d[0].lower() for d in cur.description]
        return _JsonResp({
            "sql_id": sql_id,
            "container": cid,
            "columns": cols,
            "rows": [[_cell(v) for v in r] for r in rows],
            "count": len(rows),
        })
    except Exception as exc:
        return _JsonResp({"error": str(exc), "sql_id": sql_id, "container": cid,
                          "columns": [], "rows": []})


def _read_lob(v: Any) -> Optional[str]:
    if v is None:
        return None
    if hasattr(v, "read"):
        return v.read()
    return str(v)


@app.post("/api/sql/plan_force")
def api_sql_plan_force(payload: dict[str, Any]) -> _JsonResp:
    """Create a SQL Profile pinned to the requested plan_hash_value.

    Steps:
      1) fetch sql_text from gv$sqltext (memory) preferred, else dba_hist_sqltext.
      2) fetch other_xml from gv$sql_plan WHERE plan_hash_value=… else
         dba_hist_sql_plan.
      3) extract the outline hints from other_xml.
      4) call dbms_sqltune.import_sql_profile with name `coe_<sql_id>_<phv>`.
    """
    sql_id = (payload or {}).get("sql_id", "").strip()
    plan_hash_value = (payload or {}).get("plan_hash_value")
    force_match = bool((payload or {}).get("force_match", False))
    container = (payload or {}).get("container")

    if not sql_id or plan_hash_value is None:
        return _JsonResp({"error": "sql_id and plan_hash_value are required"})

    try:
        plan_hash_value = int(plan_hash_value)
    except (TypeError, ValueError):
        return _JsonResp({"error": f"plan_hash_value must be numeric, got {plan_hash_value!r}"})

    cid = _normalize_id(container)
    profile_name = f"coe_{sql_id}_{plan_hash_value}"

    out: dict[str, Any] = {
        "sql_id": sql_id,
        "plan_hash_value": plan_hash_value,
        "container": cid,
        "force_match": force_match,
        "profile_name": profile_name,
        "steps": [],
    }

    try:
        with _connect(cid) as conn:
            cur = conn.cursor()
            try:
                # 1) SQL text
                cur.execute(
                    """
                    SELECT sql_fulltext FROM gv$sql
                     WHERE sql_id = :sql_id AND rownum = 1
                    UNION ALL
                    SELECT sql_text FROM dba_hist_sqltext
                     WHERE sql_id = :sql_id AND rownum = 1
                    """,
                    {"sql_id": sql_id},
                )
                row = cur.fetchone()
                if not row:
                    return _JsonResp({**out, "error": f"sql_id {sql_id!r} not found in gv$sql or dba_hist_sqltext"})
                sql_text = _read_lob(row[0])
                out["sql_text_length"] = len(sql_text) if sql_text else 0
                out["steps"].append("fetched sql_text")

                # 2) other_xml — memory first, then AWR
                cur.execute(
                    """
                    SELECT other_xml FROM gv$sql_plan
                     WHERE sql_id = :sql_id AND plan_hash_value = :phv
                       AND other_xml IS NOT NULL AND rownum = 1
                    """,
                    {"sql_id": sql_id, "phv": plan_hash_value},
                )
                row = cur.fetchone()
                source = "memory"
                if not row:
                    cur.execute(
                        """
                        SELECT other_xml FROM dba_hist_sql_plan
                         WHERE sql_id = :sql_id AND plan_hash_value = :phv
                           AND other_xml IS NOT NULL AND rownum = 1
                           AND dbid = (SELECT dbid FROM v$database)
                        """,
                        {"sql_id": sql_id, "phv": plan_hash_value},
                    )
                    row = cur.fetchone()
                    source = "awr"
                if not row:
                    return _JsonResp({**out, "error":
                        f"no other_xml for sql_id={sql_id} plan_hash_value={plan_hash_value}"})
                other_xml = _read_lob(row[0])
                out["other_xml_source"] = source
                out["steps"].append(f"fetched other_xml from {source}")

                # 3) Extract hints
                cur.execute(
                    """
                    SELECT EXTRACTVALUE(VALUE(d), '/hint') AS hint
                      FROM TABLE(
                        XMLSEQUENCE(
                          EXTRACT(XMLTYPE(:xml), '/*/outline_data/hint')
                        )
                      ) d
                    """,
                    {"xml": other_xml},
                )
                hints = [r[0] for r in cur.fetchall() if r and r[0] is not None]
                if not hints:
                    return _JsonResp({**out, "error": "no outline hints extracted from other_xml"})
                out["hints_count"] = len(hints)
                out["sample_hints"] = hints[:5] + ["…"] if len(hints) > 5 else hints
                out["steps"].append(f"extracted {len(hints)} hints")

                # 4) Build sqlprof_attr.  The outline hints are a
                # newline-separated string (BEGIN_OUTLINE_DATA…
                # END_OUTLINE_DATA sandwich).  We pass the blob to
                # PL/SQL which slices it into 500-byte chunks to
                # populate a sys.sqlprof_attr (a table of
                # varchar2(500)).
                plsql = """
                    DECLARE
                        l_profile sys.sqlprof_attr := sys.sqlprof_attr();
                    BEGIN
                        FOR i IN 1 .. :hint_count LOOP
                            l_profile.EXTEND;
                            l_profile(l_profile.LAST) :=
                                SUBSTR(:hint_blob,
                                        (i - 1) * :line_len + 1,
                                        :line_len);
                        END LOOP;
                        dbms_sqltune.import_sql_profile(
                            sql_text    => :sql_text,
                            profile     => l_profile,
                            name        => :profile_name,
                            description => :description,
                            category    => 'DEFAULT',
                            validate    => TRUE,
                            replace     => TRUE,
                            force_match => :force_match);
                    END;
                """
                line_len = 500
                hint_blob = "\n".join(hints) + "\n"
                # Pad the blob out to exactly hint_count * line_len so the
                # SUBSTR slices in PL/SQL each get a non-empty (potentially
                # trailing-whitespace) string.  Otherwise the last (blob_len
                # // line_len) hint slots are empty strings and
                # dbms_sqltune.import_sql_profile raises ORA-13827.
                pad_target = max(len(hints), 1) * line_len
                if len(hint_blob) < pad_target:
                    hint_blob = hint_blob + " " * (pad_target - len(hint_blob))

                # Drop any existing profile of the same name first so the
                # replace=>TRUE flag can succeed without a duplicate-name
                # error.
                try:
                    cur.execute(
                        "BEGIN dbms_sqltune.drop_sql_profile(name => :n); END;",
                        {"n": profile_name},
                    )
                    out["steps"].append(f"dropped pre-existing {profile_name}")
                except Exception as drop_exc:
                    out["steps"].append(f"no pre-existing profile ({drop_exc})")

                cur.execute(plsql, {
                    "hint_blob": hint_blob,
                    "hint_count": len(hints),
                    "line_len": line_len,
                    "sql_text": sql_text,
                    "profile_name": profile_name,
                    "description": f"coe {sql_id} {plan_hash_value}",
                    "force_match": force_match,
                })
                out["steps"].append(f"import_sql_profile({profile_name}) created")
            finally:
                try:
                    cur.close()
                except Exception:
                    pass

        # Verify the profile now exists
        try:
            with _connect(cid) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT name, status, force_matching FROM dba_sql_profiles WHERE name = :n",
                        {"n": profile_name},
                    )
                    row = cur.fetchone()
                    if row:
                        out["verified"] = {
                            "name": row[0],
                            "status": row[1],
                            "force_matching": bool(row[2]) if row[2] is not None else None,
                        }
                    else:
                        out["verified"] = None
        except Exception as exc:
            out["verified_error"] = str(exc)

        out["ok"] = True
        return _JsonResp(out)
    except Exception as exc:
        return _JsonResp({**out, "error": str(exc), "ok": False})


@app.get("/api/sql/cursor_children")
def api_sql_cursor_children(
    sql_id: str = Query(..., min_length=1, max_length=20),
    container: Optional[str] = Query(default=None),
) -> _JsonResp:
    """Return the list of (child_number, plan_hash_value) pairs in memory for
    a given SQL_ID.  Used by the Plan History page to populate the
    DBMS_XPLAN.DISPLAY_CURSOR selector so the user can pick which child to
    display.

    Falls back to AWR if the SQL is no longer in v$sql (only the plan_hash
    values are available, not child numbers).
    """
    cid = _normalize_id(container)
    out: dict[str, Any] = {"sql_id": sql_id, "container": cid, "rows": []}
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT child_number,
                           plan_hash_value,
                           executions,
                           elapsed_time,
                           buffer_gets,
                           disk_reads
                      FROM gv$sql
                     WHERE sql_id = :sql_id
                     ORDER BY inst_id, child_number
                    """,
                    {"sql_id": sql_id},
                )
                cols = [d[0].lower() for d in cur.description]
                rows = [[_cell(v) for v in r] for r in cur.fetchall()]
                out["rows"] = rows
                out["columns"] = cols
                out["source"] = "memory"
                # If memory is empty, also return the most-recent AWR PHV as a
                # fallback (child_number is meaningless there, so we mark 0).
                if not rows:
                    cur.execute(
                        """
                        SELECT DISTINCT plan_hash_value
                          FROM dba_hist_sql_plan
                         WHERE sql_id = :sql_id
                           AND dbid = (SELECT dbid FROM v$database)
                        """,
                        {"sql_id": sql_id},
                    )
                    awr_phvs = [r[0] for r in cur.fetchall()]
                    if awr_phvs:
                        out["rows"] = [[0, phv, None, None, None, None]
                                       for phv in awr_phvs]
                        out["columns"] = cols
                        out["source"] = "awr_fallback"
        out["count"] = len(out.get("rows") or [])
        return _JsonResp(out)
    except Exception as exc:
        return _JsonResp({**out, "error": str(exc), "rows": [], "count": 0})


@app.get("/api/sql/display_cursor")
def api_sql_display_cursor(
    sql_id: str = Query(..., min_length=1, max_length=20),
    child_number: int = Query(default=0, ge=0, le=65535),
    format: str = Query(
        default="ALLSTATS LAST +PARTITION +PREDICATE +PEEKED_BINDS",
        max_length=4000,
    ),
    container: Optional[str] = Query(default=None),
) -> _JsonResp:
    """Run DBMS_XPLAN.DISPLAY_CURSOR for the given SQL_ID/child_number and
    return the formatted plan as a list of lines (one per row from
    plan_table_output).

    Notes:
      * `format` is passed through verbatim.  We do a small whitelist of
        the most common tokens so a typo doesn't accidentally pull a
        really expensive plan (e.g. `+OUTLINE` and `+ALIAS` are safe; we
        refuse unknown tags to avoid things like `+MALICIOUS`).
      * DBMS_XPLAN.DISPLAY_CURSOR needs v$sql context.  If the SQL is no
        longer in the shared pool we fall back to
        DBMS_XPLAN.DISPLAY_AWR(sql_id, NULL, format) which reads from
        AWR — child_number is ignored in that case.
    """
    cid = _normalize_id(container)
    # Whitelist of accepted DBMS_XPLAN format tokens.  The format string
    # is split on whitespace, and every token (minus the +/-) must be in
    # this set.  This keeps the endpoint safe to expose.
    ALLOWED_TOKENS = {
        "BASIC", "TYPICAL", "SERIAL", "ALL", "ADVANCED", "OUTLINE", "ALIAS",
        "PREDICATE", "PROJECTION", "NOTE", "ALLSTATS", "LAST", "MEMSTATS",
        "ROWS", "BYTES", "COST", "PARTITION", "PARALLEL", "PEEKED_BINDS",
        "REMOTE", "DISTRIBUTION", "ADAPTIVE", "SQL_PLAN_BASELINE",
        "VARCHAR2", "FORMAT", "CONCAT", "+", "-",
    }
    # Strip comma/semicolon separators Oracle accepts and split on
    # whitespace.  Skip + / - flags by themselves.
    raw_tokens = re.split(r"[\s,;]+", format.upper().strip())
    cleaned_tokens: list[str] = []
    for tok in raw_tokens:
        if not tok:
            continue
        # Permit the leading +/- on a known keyword; the stripped form
        # must be in the allow list.
        bare = tok[1:] if tok[0] in "+-" else tok
        if bare not in ALLOWED_TOKENS:
            return _JsonResp({
                "error": f"format token {tok!r} is not in the allow-list",
                "rows": [],
                "sql_id": sql_id,
                "child_number": child_number,
                "container": cid,
            })
        cleaned_tokens.append(tok)
    safe_format = " ".join(cleaned_tokens) or "ALLSTATS LAST"

    rows: list[str] = []
    used_awr = False
    db_error: Optional[str] = None
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                # Try v$sql first
                try:
                    cur.execute(
                        """
                        SELECT plan_table_output
                          FROM TABLE(
                              DBMS_XPLAN.DISPLAY_CURSOR(
                                  sql_id       => :sql_id,
                                  child_number => :child_no,
                                  format       => :fmt))
                        """,
                        {"sql_id": sql_id, "child_no": child_number, "fmt": safe_format},
                    )
                    rows = [r[0] for r in cur.fetchall() if r and r[0] is not None]
                except Exception as inner_exc:
                    db_error = f"DISPLAY_CURSOR: {inner_exc}"
                    rows = []
                if not rows:
                    # Fallback: pull the latest AWR plan
                    try:
                        cur.execute(
                            """
                            SELECT plan_table_output
                              FROM TABLE(
                                  DBMS_XPLAN.DISPLAY_AWR(
                                      sql_id  => :sql_id,
                                      plan_hash_value => NULL,
                                      format  => :fmt))
                            """,
                            {"sql_id": sql_id, "fmt": safe_format},
                        )
                        rows = [r[0] for r in cur.fetchall() if r and r[0] is not None]
                        used_awr = True
                    except Exception as awr_exc:
                        # Surface whichever error was first so the user
                        # sees why the live cursor failed.
                        msg = db_error or f"DISPLAY_CURSOR: {awr_exc}"
                        return _JsonResp({
                            "error": msg,
                            "rows": [],
                            "sql_id": sql_id,
                            "child_number": child_number,
                            "container": cid,
                        })
    except Exception as exc:
        return _JsonResp({
            "error": str(exc),
            "rows": [],
            "sql_id": sql_id,
            "child_number": child_number,
            "container": cid,
        })

    return _JsonResp({
        "sql_id": sql_id,
        "child_number": child_number,
        "format": safe_format,
        "container": cid,
        "rows": rows,
        "lines": len(rows),
        "source": "awr" if used_awr else "memory",
    })


@app.post("/api/sql/plan_flush")
def api_sql_plan_flush(payload: dict[str, Any]) -> _JsonResp:
    """Run flush_sql.sql against the given sql_id so the newly-pinned plan
    is picked up on the next parse.  Returns the script's executed count,
    any errors, and the dbms_output buffer."""
    sql_id = (payload or {}).get("sql_id", "").strip()
    container = (payload or {}).get("container")
    if not sql_id:
        return _JsonResp({"error": "sql_id is required"})

    cid = _normalize_id(container)
    # flush_sql is a COE technique that lives outside the public catalog
    # (we removed it from `tuning_catalog.py` because it requires
    # `dbms_shared_pool` and is too noisy for the side panel).  The
    # Force Plan / Flush buttons on `/sql/plan` still call this
    # endpoint though, so we inline the script here.
    inputs = [{"name": "sql_id", "label": "SQL ID", "kind": "text", "default": ""}]
    params = {"sql_id": sql_id, "address": "", "hash_value": ""}
    for spec in inputs:
        params.setdefault(spec["name"], spec.get("default", ""))

    try:
        stmts, binds, _ = _tuning_runner.prepare_script("flush_sql", inputs, params)
    except Exception as exc:
        return _JsonResp({"error": f"prep failed: {exc}", "stage": "prep"})

    rows: list[list[Any]] = []
    columns: list[str] = []
    output_lines: list[str] = []
    error_lines: list[str] = []
    executed = 0

    try:
        with _connect(cid) as conn:
            cur = conn.cursor()
            try:
                cur.callproc("dbms_output.enable", [1000000])
                for stmt in stmts:
                    s = stmt.strip()
                    if not s:
                        continue
                    try:
                        cur.execute(s, binds)
                    except Exception as exc:
                        error_lines.append(f"[stmt {executed}] {exc}")
                        try:
                            cur.close()
                        except Exception:
                            pass
                        cur = conn.cursor()
                        cur.callproc("dbms_output.enable", [1000000])
                        continue
                    executed += 1
                    try:
                        desc = cur.description
                        if desc:
                            if not columns:
                                columns = [d[0].lower() for d in desc]
                            for r in cur.fetchall():
                                rows.append([_cell(v) for v in r])
                    except Exception:
                        pass
                status = cur.var(int)
                line_var = cur.var(str, 32767)
                for _ in range(5):
                    try:
                        cur.callproc("dbms_output.get_line", [line_var, status])
                    except Exception:
                        break
                    if status.getvalue() != 0:
                        break
                    output_lines.append(line_var.getvalue() or "")
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
    except Exception as exc:
        return _JsonResp({"error": f"exec failed: {exc}", "stage": "exec"})

    return _JsonResp({
        "name": "flush_sql",
        "sql_id": sql_id,
        "container": cid,
        "columns": columns,
        "rows": rows,
        "dbms_output": output_lines,
        "errors": error_lines,
        "executed": executed,
    })


# ---------------------------------------------------------------------------
# SQL Tuning tab — Kerry Osborne's my_favorite_scripts_2010 wrapped as
# FastAPI endpoints.  The catalog lives in `app/tuning_catalog.py`; the
# runner that does the actual &var → :var rewrite is in `app/tuning_runner.py`.
# ---------------------------------------------------------------------------
from app import tuning_catalog as _tuning_catalog  # noqa: E402
from app import tuning_runner as _tuning_runner  # noqa: E402


@app.get("/api/tuning/scripts")
def api_tuning_scripts() -> _JsonResp:
    """Return the catalog of supported tuning scripts grouped by category.

    Shape:
        {"scripts": [...], "grouped": {"Find / Search": [...], ...}}
    Each script entry has: name, category, title, description, inputs,
    needs_plsql.
    """
    return _JsonResp({
        "scripts": list(_tuning_catalog.TUNING_CATALOG),
        "grouped": _tuning_catalog.grouped(),
    })


# ---------------------------------------------------------------------------
# Server Health tab — Karl Arao's xt_scripts-master/server wrapped as
# FastAPI endpoints.  Pattern mirrors the SQL Tuning tab above; the
# catalog lives in `app/server_health_catalog.py` and the runner
# (which reuses tuning_runner.py for the SQL*Plus rewrite) lives in
# `app/server_health_runner.py`.
# ---------------------------------------------------------------------------
from app import server_health_catalog as _sh_catalog  # noqa: E402
from app import server_health_runner as _sh_runner  # noqa: E402
from app import alerts_catalog as _alerts_catalog  # noqa: E402


@app.get("/server_health", response_class=HTMLResponse)
def server_health_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Render the dedicated Server Health page (xt_scripts-backed health checks)."""
    cid = _normalize_id(container)
    containers = _list_containers()
    return templates.TemplateResponse("server_health.html", {
        "request": request,
        "container": cid,
        "containers": containers,
    })


@app.get("/api/server_health/scripts")
def api_server_health_scripts() -> _JsonResp:
    """Return the catalog of supported server-health scripts grouped by category.

    Shape:
        {"scripts": [...], "grouped": {"Storage": [...], ...}}
    Each script entry has: name, category, title, description, inputs,
    needs_plsql.
    """
    return _JsonResp({
        "scripts": list(_sh_catalog.SERVER_HEALTH_CATALOG),
        "grouped": _sh_catalog.grouped(),
    })


# ---------------------------------------------------------------------------
@app.get("/api/server_health/run/{name}")
def api_server_health_run(
    name: str,
    container: Optional[str] = Query(default=None),
    input: list[str] = Query(default_factory=list),
) -> _JsonResp:
    """Execute a single server-health script and return the rows + dbms_output.

    Inputs are passed as repeated `?input=key=value` query parameters.
    """
    entry = _sh_catalog.get_script(name)
    if entry is None:
        return _JsonResp({"error": f"unknown server-health script: {name}"})

    # Parse inputs
    params: dict[str, str] = {}
    for kv in input:
        if "=" in kv:
            k, v = kv.split("=", 1)
            params[k] = v
    # Apply catalog defaults for anything not provided
    for spec in entry.get("inputs", []):
        if spec["name"] not in params:
            params[spec["name"]] = spec.get("default", "")

    cid = _normalize_id(container)
    # For a few Performance scripts whose live v$* views are empty on a
    # quiet database, the catalog points us at a dba_hist_* substitute.
    # We always run the AWR substitute for `event_metric` and prefer the
    # substitute for the other three when present.
    prefer_fallback = entry.get("fallback") is not None
    try:
        stmts, binds, _ = _sh_runner.prepare_script(name, entry.get("inputs", []), params)
    except Exception as exc:
        return _JsonResp({"error": f"prep failed: {exc}", "stage": "prep"})

    if prefer_fallback:
        try:
            fb_stmts, fb_binds, _ = _sh_runner.substitute_fallback_if_empty(name, [], {})
        except Exception:
            fb_stmts, fb_binds = [], {}
        if fb_stmts:
            stmts, binds = fb_stmts, fb_binds

    # Special handling for osstat_awr: if the user left both date fields
    # blank, default them to "last 24h" so the report always has data.
    if name == "osstat_awr":
        if not params.get("begin_time") or not params.get("end_time"):
            from datetime import datetime, timedelta
            end = datetime.now()
            begin = end - timedelta(hours=24)
            stmts = [_sh_runner._PERF_FALLBACKS["osstat_awr"].format(
                begin=begin.strftime("%Y-%m-%d %H:%M:%S"),
                end=end.strftime("%Y-%m-%d %H:%M:%S"),
            )]
            binds = {}
        else:
            from datetime import datetime
            stmts = [_sh_runner._PERF_FALLBACKS["osstat_awr"].format(
                begin=params["begin_time"],
                end=params["end_time"],
            )]
            binds = {}

    rows: list[list[Any]] = []
    columns: list[str] = []
    output_lines: list[str] = []
    error_lines: list[str] = []
    executed = 0
    needs_plsql = bool(entry.get("needs_plsql"))

    try:
        with _connect(cid) as conn:
            cur = conn.cursor()
            try:
                if needs_plsql:
                    cur.callproc("dbms_output.enable", [1000000])
                for stmt in stmts:
                    s = stmt.strip()
                    if not s:
                        continue
                    try:
                        cur.execute(s, binds)
                    except Exception as exc:
                        error_lines.append(f"[stmt {executed}] {exc}")
                        try:
                            cur.close()
                        except Exception:
                            pass
                        cur = conn.cursor()
                        if needs_plsql:
                            cur.callproc("dbms_output.enable", [1000000])
                        continue
                    executed += 1
                    try:
                        desc = cur.description
                        if desc:
                            if not columns:
                                columns = [d[0].lower() for d in desc]
                            batch = cur.fetchall()
                            for r in batch:
                                rows.append([_cell(v) for v in r])
                    except Exception:
                        pass
                # Drain dbms_output for PL/SQL scripts
                if needs_plsql:
                    status = cur.var(int)
                    line_var = cur.var(str, 32767)
                    for _ in range(3):
                        try:
                            cur.callproc("dbms_output.get_line", [line_var, status])
                        except Exception:
                            break
                        if status.getvalue() != 0:
                            break
                        output_lines.append(line_var.getvalue() or "")
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
    except Exception as exc:
        return _JsonResp({"error": f"exec failed: {exc}", "stage": "exec"})

    return _JsonResp({
        "name": name,
        "title": entry.get("title"),
        "category": entry.get("category"),
        "columns": columns,
        "rows": rows,
        "dbms_output": output_lines,
        "errors": error_lines,
        "executed": executed,
        "fallback_used": bool(prefer_fallback and rows),
    })


# ---------------------------------------------------------------------------
# Alerts page (/alerts) — single page, multiple "alert" queries.
# Each alert has a stable id and is grouped in the sidebar. The page renders
# all the alert cards (each with status, value, details table). One card
# contains the action button that opens a SQL preview dialog.
# ---------------------------------------------------------------------------
@app.get("/alerts", response_class=HTMLResponse)
def alerts_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    cid = _normalize_id(container)
    return templates.TemplateResponse("alerts.html", {
        "request": request,
        "container": cid,
        "containers": _list_containers(),
    })


# ---------------------------------------------------------------------------
# Storage / Tablespace management page (GUI).
#
# Endpoints:
#   GET  /storage                        – page
#   GET  /api/storage/overview           – tablespace usage (total / used / free)
#   GET  /api/storage/datafiles          – datafile details (current / maxsize / autoextend)
#   GET  /api/storage/filesystem         – df inside the container (used for Add-validation)
#   POST /api/storage/add_datafile       – ALTER TABLESPACE … ADD DATAFILE …
#   POST /api/storage/resize_datafile    – ALTER DATABASE DATAFILE … RESIZE …
#   POST /api/storage/set_autoextend     – ALTER DATABASE DATAFILE … AUTOEXTEND …
# ---------------------------------------------------------------------------
@dataclass
class _StoragePolicy:
    """Validation knobs for the storage GUI."""
    min_fs_free_gb: float = 5.0          # block new datafile if < this many GB free
    max_datafile_gb: float = 20.0        # block resize if current size >= this (GB)


_STORAGE_POLICY = _StoragePolicy()


def _storage_docker_name(cid: str) -> str:
    """Resolve the docker container name backing a registry id."""
    cfg = _load_container(cid)
    return (cfg or {}).get("docker_name") or cid


def _storage_filesystem_df(cid: str, paths: list[str]) -> list[dict[str, Any]]:
    """Run `df -PB1 <path>` inside the container for each requested path.

    Returns one row per path:
      `{path, size_bytes, used_bytes, avail_bytes, use_pct, mount, error}`.
    `error` is set if the docker exec call failed for that path.
    """
    dname = _storage_docker_name(cid)
    if not _have_docker():
        return [{"path": p, "error": "docker CLI not found in PATH"} for p in paths]
    out: list[dict[str, Any]] = []
    for p in paths:
        rc, stdout, stderr = _docker("exec", dname, "df", "-PB1", "--", p, timeout=15)
        if rc != 0:
            out.append({"path": p, "error": (stderr or stdout or "df failed").strip()})
            continue
        # df output (header + one row):
        # Filesystem 1B-blocks Used Available Use% Mounted on
        # overlay 999999999999 9999 999 1% /
        lines = [ln for ln in stdout.splitlines() if ln.strip()]
        if len(lines) < 2:
            out.append({"path": p, "error": "unexpected df output"})
            continue
        parts = lines[-1].split()
        try:
            size_b = int(parts[1])
            used_b = int(parts[2])
            avail_b = int(parts[3])
            use_pct = int(parts[4].rstrip("%"))
            mount = parts[5] if len(parts) > 5 else ""
            out.append({
                "path": p, "size_bytes": size_b, "used_bytes": used_b,
                "avail_bytes": avail_b, "use_pct": use_pct, "mount": mount,
                "size_gb": round(size_b / 1024 ** 3, 2),
                "used_gb": round(used_b / 1024 ** 3, 2),
                "avail_gb": round(avail_b / 1024 ** 3, 2),
            })
        except (ValueError, IndexError) as exc:
            out.append({"path": p, "error": f"parse: {exc}; raw={lines[-1]!r}"})
    return out


@app.get("/storage", response_class=HTMLResponse)
def storage_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    cid = _normalize_id(container)
    return templates.TemplateResponse("storage.html", {
        "request": request,
        "container": cid,
        "containers": _list_containers(),
        "policy": {
            "min_fs_free_gb": _STORAGE_POLICY.min_fs_free_gb,
            "max_datafile_gb": _STORAGE_POLICY.max_datafile_gb,
        },
    })


@app.get("/alerts/ts", response_class=HTMLResponse)
def ts_alerts_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Tablespace-focused alert view (derived from the alerts catalog).

    Kept alongside the original Storage page; the sidebar nav links here.
    """
    cid = _normalize_id(container)
    return templates.TemplateResponse("ts_alerts.html", {
        "request": request,
        "container": cid,
        "containers": _list_containers(),
    })


# ---------------------------------------------------------------------------
# Partitions page (partition + subpartition details for the current container).
#
# Endpoints:
#   GET  /partitions                       – page
#   GET  /api/partitions/tables            – partitioned tables + indexes
#   GET  /api/partitions/tables_h          – histogram of partitioning types
#   GET  /api/partitions/tablespaces       – tablespace usage by partition segments
#   GET  /api/partitions/partitions        – one row per partition (top 500)
#   GET  /api/partitions/subpartitions     – one row per subpartition (top 500)
#   GET  /api/partitions/unusable          – count of unusable partitions/subparts
#
# IMPORTANT: All SQL must reference only views that actually exist in Oracle.
# We project only from: dba_part_tables, dba_part_indexes, dba_tab_partitions,
# dba_tab_subpartitions, dba_tab_tablespaces (use dba_tablespaces instead),
# dba_segments. No DDL/DML is ever executed.
# ---------------------------------------------------------------------------
_PART_EXCLUDE_OWNERS = (
    "'SYS','SYSTEM','XDB','OUTLN','ANONYMOUS','APPQOSYS','CTXSYS','DBSNMP',"
    "'GSMADMIN_INTERNAL','ORDDATA','ORDPLUGINS','ORDSYS','ORACLE_OCM',"
    "'SI_INFORMTN_SCHEMA','SYSAUX','SYSAUX_TS','OLAPSYS','MDSYS','WMSYS','FS'"
)
_PART_EXCLUDE_LIST = _PART_EXCLUDE_OWNERS

PART_QUERIES: dict[str, dict[str, str]] = {
    "tables": {
        "title": "Partitioned tables and indexes (per schema)",
        "sql": f"""
            SELECT owner,
                   name,
                   object_type,
                   partitioning_type,
                   subpartitioning_type,
                   partition_count,
                   subpartition_count,
                   last_analyzed
              FROM (
                SELECT pt.owner                                    AS owner,
                       pt.table_name                              AS name,
                       'TABLE'                                    AS object_type,
                       pt.partitioning_type                       AS partitioning_type,
                       pt.subpartitioning_type                    AS subpartitioning_type,
                       pt.partition_count                         AS partition_count,
                       pt.def_subpartition_count                  AS subpartition_count,
                       t.last_analyzed                            AS last_analyzed
                  FROM dba_part_tables pt
                  JOIN dba_tables t ON t.owner = pt.owner AND t.table_name = pt.table_name
                 WHERE pt.owner NOT IN ({_PART_EXCLUDE_LIST})
                UNION ALL
                SELECT dpi.owner                                   AS owner,
                       dpi.index_name                              AS name,
                       'INDEX'                                    AS object_type,
                       dpi.partitioning_type                       AS partitioning_type,
                       dpi.subpartitioning_type                    AS subpartitioning_type,
                       dpi.partition_count                         AS partition_count,
                       dpi.def_subpartition_count                  AS subpartition_count,
                       NULL                                        AS last_analyzed
                  FROM dba_part_indexes dpi
                 WHERE dpi.owner NOT IN ({_PART_EXCLUDE_LIST})
              )
             ORDER BY owner, object_type, name
             FETCH FIRST 500 ROWS ONLY
        """,
    },
    "tables_h": {
        "title": "Histogram of partitioning types",
        "sql": f"""
            SELECT partitioning_type       AS partitioning_type,
                   COUNT(*)                AS table_count
              FROM dba_part_tables
             WHERE owner NOT IN ({_PART_EXCLUDE_LIST})
               AND partitioning_type IS NOT NULL
             GROUP BY partitioning_type
             ORDER BY table_count DESC
        """,
    },
    "tablespaces": {
        "title": "Tablespaces used by partition segments",
        "sql": f"""
            SELECT tablespace_name,
                   segment_type,
                   ROUND(SUM(bytes)/1024/1024, 2) AS mb,
                   COUNT(*)                       AS segment_count
              FROM dba_segments
             WHERE owner NOT IN ({_PART_EXCLUDE_LIST})
               AND (segment_type LIKE 'TABLE%PARTITION' OR segment_type LIKE 'INDEX%PARTITION')
               AND tablespace_name IS NOT NULL
             GROUP BY tablespace_name, segment_type
             ORDER BY mb DESC NULLS LAST
             FETCH FIRST 50 ROWS ONLY
        """,
    },
    "partitions": {
        "title": "Partitions (one row per partition, top 500)",
        "sql": f"""
            SELECT tp.table_owner                                 AS owner,
                   tp.table_name                                  AS table_name,
                   tp.partition_name                              AS partition_name,
                   tp.partition_position                          AS partition_position,
                   tp.tablespace_name                             AS tablespace_name,
                   tp.num_rows                                    AS num_rows,
                   tp.blocks                                      AS blocks,
                   tp.avg_row_len                                 AS avg_row_len,
                   tp.last_analyzed                               AS last_analyzed,
                   tp.interval                                    AS interval,
                   CASE WHEN DBMS_LOB.GETLENGTH(tp.high_value_clob) <= 80
                        THEN DBMS_LOB.SUBSTR(tp.high_value_clob, 80, 1)
                        ELSE DBMS_LOB.SUBSTR(tp.high_value_clob, 80, 1) || '…'
                   END                                            AS high_value_text,
                   ROUND(NVL(s.bytes, 0)/1024/1024, 2)            AS segment_bytes_mb
              FROM dba_tab_partitions tp
              LEFT JOIN dba_segments s
                     ON s.owner          = tp.table_owner
                    AND s.segment_name   = tp.table_name
                    AND s.partition_name = tp.partition_name
                    AND s.segment_type   = 'TABLE PARTITION'
             WHERE tp.table_owner NOT IN ({_PART_EXCLUDE_LIST})
             ORDER BY tp.table_owner, tp.table_name, tp.partition_position
             FETCH FIRST 500 ROWS ONLY
        """,
    },
    "subpartitions": {
        "title": "Subpartitions (one row per subpartition, top 500)",
        "sql": f"""
            SELECT tsp.table_owner                                 AS owner,
                   tsp.table_name                                  AS table_name,
                   tsp.partition_name                              AS partition_name,
                   tsp.subpartition_name                           AS subpartition_name,
                   tsp.subpartition_position                       AS subpartition_position,
                   tsp.tablespace_name                             AS tablespace_name,
                   tsp.num_rows                                    AS num_rows,
                   tsp.blocks                                      AS blocks,
                   tsp.avg_row_len                                 AS avg_row_len,
                   tsp.last_analyzed                               AS last_analyzed,
                   ROUND(NVL(s.bytes, 0)/1024/1024, 2)            AS segment_bytes_mb
              FROM dba_tab_subpartitions tsp
              LEFT JOIN dba_segments s
                     ON s.owner              = tsp.table_owner
                    AND s.segment_name       = tsp.table_name
                    AND s.partition_name     = tsp.partition_name
                    AND s.segment_type       = 'TABLE SUBPARTITION'
             WHERE tsp.table_owner NOT IN ({_PART_EXCLUDE_LIST})
             ORDER BY tsp.table_owner, tsp.table_name, tsp.subpartition_position
             FETCH FIRST 500 ROWS ONLY
        """,
    },
    "unusable": {
        "title": "Unusable partitions and subpartitions (count)",
        "sql": f"""
            SELECT 'PARTITION' AS part_kind,
                   COUNT(*)     AS unusable_count
              FROM dba_tab_partitions
             WHERE table_owner NOT IN ({_PART_EXCLUDE_LIST})
               AND segment_created = 'YES'
            UNION ALL
            SELECT 'SUBPARTITION' AS part_kind,
                   COUNT(*)       AS unusable_count
              FROM dba_tab_subpartitions
             WHERE table_owner NOT IN ({_PART_EXCLUDE_LIST})
               AND segment_created = 'YES'
        """,
    },
    "stats_summary": {
        "title": "Gather stats summary (table / partition / subpartition / index)",
        # All counts exclude system schemas. Stale definition:
        #   - TABLE: stale_stats='YES' OR last_analyzed IS NULL  (dba_tab_statistics)
        #   - PARTITION/SUBPARTITION/INDEX: last_analyzed IS NULL (no stale_stats col)
        "sql": f"""
            SELECT *
              FROM (
                SELECT 'TABLE' AS scope,
                       COUNT(*) AS total_objects,
                       SUM(CASE WHEN stale_stats='YES' OR last_analyzed IS NULL
                                THEN 1 ELSE 0 END) AS stale_count,
                       SUM(CASE WHEN last_analyzed IS NULL THEN 1 ELSE 0 END) AS never_analyzed,
                       MIN(last_analyzed) AS oldest_analyzed,
                       MAX(last_analyzed) AS newest_analyzed,
                       SUM(CASE WHEN last_analyzed IS NOT NULL
                                 AND last_analyzed >= SYSDATE - 7 THEN 1 ELSE 0 END) AS analyzed_last_7d
                  FROM dba_tab_statistics
                 WHERE owner NOT IN ({_PART_EXCLUDE_LIST})
                   AND object_type = 'TABLE'
                UNION ALL
                SELECT 'PARTITION' AS scope,
                       COUNT(*) AS total_objects,
                       SUM(CASE WHEN last_analyzed IS NULL THEN 1 ELSE 0 END) AS stale_count,
                       SUM(CASE WHEN last_analyzed IS NULL THEN 1 ELSE 0 END) AS never_analyzed,
                       MIN(last_analyzed) AS oldest_analyzed,
                       MAX(last_analyzed) AS newest_analyzed,
                       SUM(CASE WHEN last_analyzed IS NOT NULL
                                 AND last_analyzed >= SYSDATE - 7 THEN 1 ELSE 0 END) AS analyzed_last_7d
                  FROM dba_tab_partitions
                 WHERE table_owner NOT IN ({_PART_EXCLUDE_LIST})
                UNION ALL
                SELECT 'SUBPARTITION' AS scope,
                       COUNT(*) AS total_objects,
                       SUM(CASE WHEN last_analyzed IS NULL THEN 1 ELSE 0 END) AS stale_count,
                       SUM(CASE WHEN last_analyzed IS NULL THEN 1 ELSE 0 END) AS never_analyzed,
                       MIN(last_analyzed) AS oldest_analyzed,
                       MAX(last_analyzed) AS newest_analyzed,
                       SUM(CASE WHEN last_analyzed IS NOT NULL
                                 AND last_analyzed >= SYSDATE - 7 THEN 1 ELSE 0 END) AS analyzed_last_7d
                  FROM dba_tab_subpartitions
                 WHERE table_owner NOT IN ({_PART_EXCLUDE_LIST})
                UNION ALL
                SELECT 'INDEX' AS scope,
                       COUNT(*) AS total_objects,
                       SUM(CASE WHEN stale_stats='YES' OR last_analyzed IS NULL
                                THEN 1 ELSE 0 END) AS stale_count,
                       SUM(CASE WHEN last_analyzed IS NULL THEN 1 ELSE 0 END) AS never_analyzed,
                       MIN(last_analyzed) AS oldest_analyzed,
                       MAX(last_analyzed) AS newest_analyzed,
                       SUM(CASE WHEN last_analyzed IS NOT NULL
                                 AND last_analyzed >= SYSDATE - 7 THEN 1 ELSE 0 END) AS analyzed_last_7d
                  FROM dba_tab_statistics
                 WHERE owner NOT IN ({_PART_EXCLUDE_LIST})
                   AND object_type = 'INDEX'
              )
             ORDER BY CASE scope WHEN 'TABLE' THEN 1 WHEN 'PARTITION' THEN 2
                                 WHEN 'SUBPARTITION' THEN 3 WHEN 'INDEX' THEN 4 ELSE 9 END
        """,
    },
    "stats_stale_objects": {
        "title": "Stale or never-analyzed objects (top 200)",
        # Detailed view of objects that need re-gathering. Stale per the rules above.
        "sql": f"""
            SELECT *
              FROM (
                SELECT owner, table_name AS name, 'TABLE' AS scope,
                       CAST(NULL AS VARCHAR2(30)) AS partition_name,
                       CAST(NULL AS VARCHAR2(30)) AS subpartition_name,
                       last_analyzed,
                       stale_stats,
                       num_rows,
                       sample_size
                  FROM dba_tab_statistics
                 WHERE owner NOT IN ({_PART_EXCLUDE_LIST})
                   AND object_type = 'TABLE'
                   AND (stale_stats='YES' OR last_analyzed IS NULL)
                UNION ALL
                SELECT table_owner AS owner, table_name AS name, 'PARTITION' AS scope,
                       partition_name,
                       CAST(NULL AS VARCHAR2(30)) AS subpartition_name,
                       last_analyzed,
                       CAST(NULL AS VARCHAR2(3)) AS stale_stats,
                       num_rows,
                       CAST(NULL AS NUMBER)      AS sample_size
                  FROM dba_tab_partitions
                 WHERE table_owner NOT IN ({_PART_EXCLUDE_LIST})
                   AND last_analyzed IS NULL
                UNION ALL
                SELECT table_owner AS owner, table_name AS name, 'SUBPARTITION' AS scope,
                       partition_name,
                       subpartition_name,
                       last_analyzed,
                       CAST(NULL AS VARCHAR2(3)) AS stale_stats,
                       num_rows,
                       CAST(NULL AS NUMBER)      AS sample_size
                  FROM dba_tab_subpartitions
                 WHERE table_owner NOT IN ({_PART_EXCLUDE_LIST})
                   AND last_analyzed IS NULL
                UNION ALL
                SELECT owner, table_name AS name, 'INDEX' AS scope,
                       CAST(NULL AS VARCHAR2(30)) AS partition_name,
                       CAST(NULL AS VARCHAR2(30)) AS subpartition_name,
                       last_analyzed,
                       stale_stats,
                       num_rows,
                       sample_size
                  FROM dba_tab_statistics
                 WHERE owner NOT IN ({_PART_EXCLUDE_LIST})
                   AND object_type = 'INDEX'
                   AND (stale_stats='YES' OR last_analyzed IS NULL)
              )
             ORDER BY scope, owner, name, partition_name NULLS FIRST, subpartition_name NULLS FIRST
             FETCH FIRST 200 ROWS ONLY
        """,
    },
}


def _part_run_query(query_key: str, cid: str) -> dict[str, Any]:
    """Execute one PART_QUERIES entry. Returns {rows, columns, error, query}."""
    spec = PART_QUERIES.get(query_key)
    if not spec:
        return {"error": f"unknown part query: {query_key}", "rows": [], "query": query_key}
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(spec["sql"])
                if cur.description is None:
                    return {"rows": [], "columns": [], "query": query_key,
                            "title": spec["title"]}
                cols = [d[0].lower() for d in cur.description]
                rows = [_json_row(dict(zip(cols, r))) for r in cur.fetchall()]
        return {"rows": rows, "columns": cols, "query": query_key,
                "title": spec["title"]}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}",
                "rows": [], "columns": [], "query": query_key,
                "title": spec["title"]}


@app.get("/partitions", response_class=HTMLResponse)
def partitions_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Partition + subpartition details page."""
    cid = _normalize_id(container)
    return templates.TemplateResponse("partitions.html", {
        "request": request,
        "container": cid,
        "containers": _list_containers(),
    })


@app.get("/api/partitions/tables")
def api_partitions_tables(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    out = _part_run_query("tables", cid)
    return _JsonResp({"container": cid, **out})


@app.get("/api/partitions/tables_h")
def api_partitions_tables_h(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    out = _part_run_query("tables_h", cid)
    return _JsonResp({"container": cid, **out})


@app.get("/api/partitions/tablespaces")
def api_partitions_tablespaces(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    out = _part_run_query("tablespaces", cid)
    return _JsonResp({"container": cid, **out})


@app.get("/api/partitions/partitions")
def api_partitions_partitions(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    out = _part_run_query("partitions", cid)
    return _JsonResp({"container": cid, **out})


@app.get("/api/partitions/subpartitions")
def api_partitions_subpartitions(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    out = _part_run_query("subpartitions", cid)
    return _JsonResp({"container": cid, **out})


@app.get("/api/partitions/unusable")
def api_partitions_unusable(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    out = _part_run_query("unusable", cid)
    return _JsonResp({"container": cid, **out})


@app.get("/api/partitions/stats_summary")
def api_partitions_stats_summary(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    out = _part_run_query("stats_summary", cid)
    return _JsonResp({"container": cid, **out})


@app.get("/api/partitions/stats_stale_objects")
def api_partitions_stats_stale_objects(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    out = _part_run_query("stats_stale_objects", cid)
    return _JsonResp({"container": cid, **out})


# ---------------------------------------------------------------------------
# Alert Log Analyzer page
#
# Reads the Oracle alert log XML inside each container, parses <msg> entries
# for ERROR / INCIDENT_ERROR / level>=16 events, surfaces ORA-NNNNN counts,
# incident metadata (with trace-file links), and optionally sends a summary
# to a local Ollama model for human-readable triage.
#
# Endpoints:
#   GET  /alert_log                                       – page
#   GET  /api/alert_log/summary?container=...             – parsed summary
#   GET  /api/alert_log/raw?container=...                 – raw XML (last N KB)
#   GET  /api/alert_log/download?container=...            – streamed XML
#   GET  /api/alert_log/trace?container=...&file=...      – streamed trace
#   POST /api/alert_log/analyze?container=...             – AI analyze
#   GET  /api/alert_log/models                            – ollama model list
# ---------------------------------------------------------------------------
_ALERT_DEFAULT_MODEL = os.environ.get("ALERT_LOG_MODEL") or os.environ.get("OLLAMA_MODEL") or "deepseek-coder-v2:16b"

# Cache the parsed summary per container for ~60s so the AI analyze
# button doesn't have to re-read + re-parse the XML every click.
_alert_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_ALERT_CACHE_TTL = 60.0

_ORA_RE = re.compile(r"ORA-\d{5}")
_TRC_RE = re.compile(r"(\S+\.trc)")


def _alert_db_name_for(cid: str) -> str:
    """Best-effort DB name from _load_container; falls back to uppercased cid."""
    cfg = _load_container(cid)
    if not cfg:
        return cid.upper()
    for key in ("db_name", "dbname", "database_name", "name"):
        v = cfg.get(key)
        if v:
            return str(v).lower()
    return str(cfg.get("docker_name") or cid).lower()


def _alert_oracle_sid(cid: str) -> Optional[str]:
    """Resolve ORACLE_SID by querying V$INSTANCE. Returns None if DB is unreachable."""
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT INSTANCE_NAME FROM V$INSTANCE")
                row = cur.fetchone()
                if row and row[0]:
                    return str(row[0])
    except Exception:
        pass
    return None


def _alert_db_real_name(cid: str) -> Optional[str]:
    """Best-effort V$DATABASE.NAME via DB connection."""
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT NAME FROM V$DATABASE")
                row = cur.fetchone()
                if row and row[0]:
                    return str(row[0])
    except Exception:
        pass
    return None


def _alert_paths(cid: str) -> tuple[str, str, str]:
    """Return (docker_name, alert_xml_path, trace_dir) for the given container.

    Tries to resolve via:
      1. registry docker_name + V$INSTANCE (SID) + V$DATABASE (DB_NAME)
      2. registry docker_name + common patterns
      3. cid + common patterns
    """
    cfg = _load_container(cid)
    docker_name = (cfg or {}).get("docker_name") or cid
    sid = _alert_oracle_sid(cid)
    db_real = _alert_db_real_name(cid)
    # The path under diag/rdbms is always lowercased; use the lowercased
    # DB_NAME (from V$DATABASE) when available so it matches the on-disk
    # layout, falling back to docker_name.
    db_dir = (db_real or _alert_db_name_for(cid)).lower()

    base = f"/opt/oracle/diag/rdbms/{db_dir}"
    if sid:
        return docker_name, f"{base}/{sid}/alert/log.xml", f"{base}/{sid}/trace"

    # Fallback path candidates when DB is down.
    for candidate_sid in (db_real, sid, db_dir.upper(), db_dir, docker_name.upper(), "FREE"):
        if not candidate_sid:
            continue
        cand = str(candidate_sid)
        return docker_name, f"{base}/{cand}/alert/log.xml", f"{base}/{cand}/trace"

    # Last resort.
    return docker_name, f"{base}/FREE/alert/log.xml", f"{base}/FREE/trace"


def _alert_read(cid: str, max_bytes: int = 5_000_000) -> dict[str, Any]:
    """Read alert log XML via `docker exec cat`. Capped at max_bytes."""
    if not _have_docker():
        return {
            "docker_name": cid, "alert_path": "", "trace_dir": "",
            "content": "", "size": 0, "truncated": False,
            "error": "docker CLI not found",
        }
    docker_name, alert_path, trace_dir = _alert_paths(cid)
    rc, out, err = _docker("exec", docker_name, "cat", alert_path, timeout=120)
    if rc != 0:
        # Try stat for a clearer error message.
        s_rc, s_out, _ = _docker("exec", docker_name, "stat", "-c", "%s", alert_path, timeout=10)
        size = 0
        try:
            size = int((s_out or "").strip() or 0)
        except Exception:
            size = 0
        return {
            "docker_name": docker_name,
            "alert_path": alert_path,
            "trace_dir": trace_dir,
            "content": "",
            "size": size,
            "truncated": False,
            "error": (err or out or "").strip() or f"docker exec cat failed (exit {rc})",
        }
    size = len(out.encode("utf-8", errors="ignore"))
    truncated = size > max_bytes
    content = out if not truncated else out[-max_bytes:]
    return {
        "docker_name": docker_name,
        "alert_path": alert_path,
        "trace_dir": trace_dir,
        "content": content,
        "size": size,
        "truncated": truncated,
        "error": None,
    }


def _alert_parse_errors(content: str, since_ts: Optional[str] = None) -> dict[str, Any]:
    """Parse the alert log XML content and return counts, ORA codes, incidents."""
    import xml.etree.ElementTree as ET

    total_msgs = 0
    error_count = 0
    incident_count = 0
    ora_counts: dict[str, int] = {}
    ora_first: dict[str, dict[str, str]] = {}
    incidents: list[dict[str, Any]] = []
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None

    if not content:
        return {
            "total_msgs": 0, "error_count": 0, "incident_count": 0,
            "ora_counts": {}, "incidents": [],
            "first_ts": None, "last_ts": None,
            "ora_samples": [],
        }

    # Oracle's log.xml has no root wrapper (just <msg>...</msg> repeated).
    # Wrap the content so ElementTree can parse it. We also close with </root>
    # to keep XML well-formed.
    wrapped = "<root>" + content + "</root>"
    try:
        root = ET.fromstring(wrapped)
    except ET.ParseError as exc:
        # Last-resort: try a regex-based parse for the most common patterns.
        return _alert_parse_errors_regex(content, error=str(exc))

    for elem in list(root):
        if elem.tag != "msg":
            continue
        total_msgs += 1
        ts = elem.attrib.get("time")
        mtype = elem.attrib.get("type") or ""
        level_raw = elem.attrib.get("level") or "0"
        try:
            level = int(level_raw)
        except Exception:
            level = 0
        msg_id = elem.attrib.get("msg_id") or ""
        # Concatenate <txt> children for the message body.
        txt_parts: list[str] = []
        for child in elem:
            if child.tag == "txt":
                if child.text:
                    txt_parts.append(child.text)
        txt = "".join(txt_parts).strip()

        if first_ts is None and ts:
            first_ts = ts
        if ts:
            last_ts = ts

        is_error = mtype == "ERROR" or level >= 16
        if is_error:
            error_count += 1
        is_incident = mtype == "INCIDENT_ERROR"

        if is_incident:
            trc_match = _TRC_RE.search(txt)
            trc_file = trc_match.group(1) if trc_match else None
            incidents.append({
                "incident_id": msg_id or f"{ts}:{level}",
                "time": ts,
                "level": level,
                "type": mtype,
                "txt": txt[:4000],
                "trc_file": trc_file,
            })
            incident_count += 1

        # Extract ORA codes from <txt> content.
        if txt and (is_error or is_incident):
            for code in _ORA_RE.findall(txt):
                ora_counts[code] = ora_counts.get(code, 0) + 1
                if code not in ora_first:
                    ora_first[code] = {"time": ts or "", "txt": txt[:240]}

    # Build per-ORA samples: first 3 distinct codes, each with up to 2 occurrences.
    ora_samples: list[dict[str, Any]] = []
    second_occ: dict[str, dict[str, str]] = {}
    if content and len(content) < 8_000_000:
        for line in content.splitlines():
            for code in _ORA_RE.findall(line):
                if code in ora_counts and code not in second_occ and code in ora_first:
                    second_occ[code] = {"time": line[:160], "txt": line[:240]}

    for code, count in sorted(ora_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]:
        samples = []
        if code in ora_first:
            samples.append(ora_first[code])
        if code in second_occ and second_occ[code].get("txt") != (ora_first.get(code) or {}).get("txt"):
            samples.append(second_occ[code])
        ora_samples.append({"code": code, "count": count, "samples": samples[:2]})

    # Sort incidents newest first.
    incidents.sort(key=lambda i: i.get("time") or "", reverse=True)

    return {
        "total_msgs": total_msgs,
        "error_count": error_count,
        "incident_count": incident_count,
        "ora_counts": dict(sorted(ora_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "incidents": incidents,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "ora_samples": ora_samples,
    }


def _alert_parse_errors_regex(content: str, error: str = "") -> dict[str, Any]:
    """Regex fallback when XML parsing fails. Counts <msg ...> tags and ORA codes."""
    msg_re = re.compile(r"<msg\b([^>]*?)(?:/>|>(.*?)</msg>)", re.DOTALL)
    attr_re = re.compile(r"(\w+)\s*=\s*'([^']*)'")
    txt_re = re.compile(r"<txt[^>]*>(.*?)</txt>", re.DOTALL)

    total_msgs = 0
    error_count = 0
    incident_count = 0
    ora_counts: dict[str, int] = {}
    ora_first: dict[str, dict[str, str]] = {}
    incidents: list[dict[str, Any]] = []
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None

    for m in msg_re.finditer(content):
        total_msgs += 1
        attrs = dict(attr_re.findall(m.group(1) or ""))
        body = m.group(2) or ""
        ts = attrs.get("time")
        mtype = attrs.get("type") or ""
        level_raw = attrs.get("level") or "0"
        try:
            level = int(level_raw)
        except Exception:
            level = 0
        msg_id = attrs.get("msg_id") or ""
        txt_parts = [t for t in txt_re.findall(body)]
        txt = "".join(txt_parts).strip()

        if first_ts is None and ts:
            first_ts = ts
        if ts:
            last_ts = ts

        is_error = mtype == "ERROR" or level >= 16
        if is_error:
            error_count += 1
        is_incident = mtype == "INCIDENT_ERROR"

        if is_incident:
            trc_match = _TRC_RE.search(txt)
            trc_file = trc_match.group(1) if trc_match else None
            incidents.append({
                "incident_id": msg_id or f"{ts}:{level}",
                "time": ts,
                "level": level,
                "type": mtype,
                "txt": txt[:4000],
                "trc_file": trc_file,
            })
            incident_count += 1

        if txt and (is_error or is_incident):
            for code in _ORA_RE.findall(txt):
                ora_counts[code] = ora_counts.get(code, 0) + 1
                if code not in ora_first:
                    ora_first[code] = {"time": ts or "", "txt": txt[:240]}

    ora_samples: list[dict[str, Any]] = []
    second_occ: dict[str, dict[str, str]] = {}
    if content and len(content) < 8_000_000:
        for line in content.splitlines():
            for code in _ORA_RE.findall(line):
                if code in ora_counts and code not in second_occ and code in ora_first:
                    second_occ[code] = {"time": line[:160], "txt": line[:240]}

    for code, count in sorted(ora_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]:
        samples = []
        if code in ora_first:
            samples.append(ora_first[code])
        if code in second_occ and second_occ[code].get("txt") != (ora_first.get(code) or {}).get("txt"):
            samples.append(second_occ[code])
        ora_samples.append({"code": code, "count": count, "samples": samples[:2]})

    incidents.sort(key=lambda i: i.get("time") or "", reverse=True)
    return {
        "total_msgs": total_msgs,
        "error_count": error_count,
        "incident_count": incident_count,
        "ora_counts": dict(sorted(ora_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "incidents": incidents,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "ora_samples": ora_samples,
        "regex_fallback": True,
        "parse_error": error,
    }


def _xml_bytes_iter(text: str):
    """Yield bytes chunks from a string for ET.iterparse."""
    data = text.encode("utf-8", errors="ignore")
    chunk = 65536
    for i in range(0, len(data), chunk):
        yield data[i:i + chunk]


def _alert_read_trc(cid: str, trc_filename: str, max_bytes: int = 2_000_000) -> dict[str, Any]:
    """Read a .trc file (basename) from the container's trace dir, capped."""
    # Defensive: caller MUST validate basename; reject any traversal chars.
    if not trc_filename or "/" in trc_filename or "\\" in trc_filename or ".." in trc_filename or trc_filename.startswith("."):
        return {"path": "", "content": "", "size": 0, "truncated": False,
                "error": "invalid trace filename"}
    if not _have_docker():
        return {"path": "", "content": "", "size": 0, "truncated": False,
                "error": "docker CLI not found"}
    _dn, _ap, trace_dir = _alert_paths(cid)
    full = f"{trace_dir.rstrip('/')}/{trc_filename}"
    rc, out, err = _docker("exec", _dn, "cat", full, timeout=120)
    if rc != 0:
        return {"path": full, "content": "", "size": 0, "truncated": False,
                "error": (err or out or "").strip() or f"docker exec cat failed (exit {rc})"}
    size = len(out.encode("utf-8", errors="ignore"))
    truncated = size > max_bytes
    content = out if not truncated else out[-max_bytes:]
    return {"path": full, "content": content, "size": size, "truncated": truncated, "error": None}


def _alert_ai_analyze(cid: str, incidents: list[dict[str, Any]], ora_counts: dict[str, int],
                      model: Optional[str] = None) -> dict[str, Any]:
    """Send the parsed alert summary to a local Ollama model. Never raises."""
    chosen_model = model or _ALERT_DEFAULT_MODEL
    # Cap prompt size to keep this cheap.
    top_incidents = incidents[:25]
    top_ora = sorted(ora_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:15]

    sections: list[str] = []
    sections.append("You are an expert Oracle DBA triaging an alert log.")
    sections.append(f"Container ID: {cid}")
    sections.append("")
    sections.append("Top ORA error codes (code -> count):")
    if top_ora:
        for code, cnt in top_ora:
            sections.append(f"  {code}: {cnt}")
    else:
        sections.append("  (none)")
    sections.append("")
    sections.append("Most recent incidents (newest first, up to 25):")
    if top_incidents:
        for i, inc in enumerate(top_incidents, 1):
            trc = inc.get("trc_file") or ""
            sections.append(
                f"  [{i}] time={inc.get('time')} level={inc.get('level')} "
                f"id={inc.get('incident_id')} trc={trc}"
            )
            txt = (inc.get("txt") or "").replace("\n", " ").strip()
            if len(txt) > 500:
                txt = txt[:500] + "…"
            if txt:
                sections.append(f"      {txt}")
    else:
        sections.append("  (none)")

    sections.append("")
    sections.append("Tasks:")
    sections.append("  1. Diagnose each significant error (likely root cause + impact).")
    sections.append("  2. For each significant error, give 2-4 ranked solution options "
                   "(best first), with concrete SQL/commands where applicable.")
    sections.append("  3. Note correlations between errors (do they share a root cause?).")
    sections.append("  4. Recommend which (if any) require immediate action.")

    prompt = "\n".join(sections)
    if len(prompt) > 14_000:
        prompt = prompt[:14_000] + "\n…(truncated)"

    try:
        analysis = _ai_call_ollama(prompt, model=chosen_model, timeout=120)
        return {
            "model": chosen_model, "analysis": analysis, "error": None,
            "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "incidents_analyzed": len(top_incidents),
        }
    except Exception as exc:
        return {
            "model": chosen_model, "analysis": "", "error": str(exc),
            "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "incidents_analyzed": len(top_incidents),
        }


def _alert_get_cached(cid: str) -> dict[str, Any]:
    """Return parsed summary for cid, refreshing the cache if stale."""
    now = time.time()
    cached = _alert_cache.get(cid)
    if cached and (now - cached[0]) < _ALERT_CACHE_TTL:
        return cached[1]
    rd = _alert_read(cid)
    if rd.get("error"):
        summary = {
            "container": cid, "docker_name": rd.get("docker_name"),
            "alert_path": rd.get("alert_path"), "trace_dir": rd.get("trace_dir"),
            "size": rd.get("size"), "truncated": rd.get("truncated"),
            "error": rd.get("error"),
            "total_msgs": 0, "error_count": 0, "incident_count": 0,
            "ora_counts": {}, "incidents": [], "ora_samples": [],
            "first_ts": None, "last_ts": None,
        }
    else:
        parsed = _alert_parse_errors(rd.get("content") or "")
        summary = {
            "container": cid,
            "docker_name": rd.get("docker_name"),
            "alert_path": rd.get("alert_path"),
            "trace_dir": rd.get("trace_dir"),
            "size": rd.get("size"),
            "truncated": rd.get("truncated"),
            "error": None,
            **parsed,
        }
    _alert_cache[cid] = (now, summary)
    return summary


@app.get("/alert_log", response_class=HTMLResponse)
def alert_log_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Alert log analyzer page."""
    cid = _normalize_id(container)
    return templates.TemplateResponse("alert_log.html", {
        "request": request,
        "container": cid,
        "containers": _list_containers(),
        "default_model": _ALERT_DEFAULT_MODEL,
    })


@app.get("/api/alert_log/summary")
def api_alert_log_summary(
    container: Optional[str] = Query(default=None),
    since: Optional[str] = Query(default=None),
    error_only: bool = Query(default=True),
) -> _JsonResp:
    cid = _normalize_id(container)
    summary = _alert_get_cached(cid)
    # Trim incidents to top 50 most recent for the page.
    out = dict(summary)
    out["container"] = cid
    out["incidents"] = (summary.get("incidents") or [])[:50]
    out["incidents_total"] = len(summary.get("incidents") or [])
    return _JsonResp(out)


@app.get("/api/alert_log/raw")
def api_alert_log_raw(
    container: Optional[str] = Query(default=None),
    tail_kb: int = Query(default=512, ge=1, le=10_240),
    error_only: bool = Query(default=False),
) -> _JsonResp:
    cid = _normalize_id(container)
    rd = _alert_read(cid, max_bytes=tail_kb * 1024)
    content = rd.get("content") or ""
    if error_only and content:
        # Keep only lines that look error-like.
        keep: list[str] = []
        for line in content.splitlines():
            if ("ORA-" in line) or ("ERROR" in line) or ("INCIDENT" in line):
                keep.append(line)
        content = "\n".join(keep)
    return _JsonResp({
        "container": cid,
        "docker_name": rd.get("docker_name"),
        "alert_path": rd.get("alert_path"),
        "size": rd.get("size"),
        "truncated": rd.get("truncated"),
        "tail_kb": tail_kb,
        "error_only": error_only,
        "content": content,
        "error": rd.get("error"),
    })


@app.get("/api/alert_log/download")
def api_alert_log_download(container: Optional[str] = Query(default=None)):
    """Stream the alert log XML to the browser without loading it all into memory."""
    from fastapi.responses import StreamingResponse
    cid = _normalize_id(container)
    _dn, alert_path, _td = _alert_paths(cid)
    bin_path = _docker_bin()
    if not bin_path:
        return JSONResponse({"error": "docker CLI not found"}, status_code=503)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = f"alert_{cid}_{ts}.xml"

    def _iter():
        proc = subprocess.Popen(
            [bin_path, "exec", _dn, "cat", alert_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    return StreamingResponse(
        _iter(),
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.get("/api/alert_log/trace")
def api_alert_log_trace(container: Optional[str] = Query(default=None), file: str = Query(...)):
    """Stream a .trc file as an octet-stream download (path-traversal safe)."""
    from fastapi.responses import StreamingResponse
    cid = _normalize_id(container)
    if not file or "/" in file or "\\" in file or ".." in file or file.startswith("."):
        return JSONResponse({"error": "invalid filename"}, status_code=400)
    _dn, _ap, trace_dir = _alert_paths(cid)
    full_path = f"{trace_dir.rstrip('/')}/{file}"
    bin_path = _docker_bin()
    if not bin_path:
        return JSONResponse({"error": "docker CLI not found"}, status_code=503)

    def _iter():
        proc = subprocess.Popen(
            [bin_path, "exec", _dn, "cat", full_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

    return StreamingResponse(
        _iter(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{file}"'},
    )


@app.post("/api/alert_log/analyze")
def api_alert_log_analyze(
    container: Optional[str] = Query(default=None),
    payload: dict = Body(default_factory=dict),
) -> _JsonResp:
    cid = _normalize_id(container)
    model = (payload or {}).get("model") or None
    incident_ids = (payload or {}).get("incident_ids") or None
    summary = _alert_get_cached(cid)
    incidents = summary.get("incidents") or []
    if incident_ids:
        wanted = set(str(x) for x in incident_ids)
        incidents = [i for i in incidents if str(i.get("incident_id")) in wanted]
    out = _alert_ai_analyze(cid, incidents, summary.get("ora_counts") or {}, model=model)
    out["container"] = cid
    return _JsonResp(out)


@app.get("/api/alert_log/models")
def api_alert_log_models() -> _JsonResp:
    """List Ollama models + the default for this page."""
    models = _ai_list_ollama_models()
    return _JsonResp({"models": models, "default": _ALERT_DEFAULT_MODEL})


# ---------------------------------------------------------------------------
# OS Commands page (run OS commands inside the *current* container via docker exec).
#
# Endpoints:
#   GET  /os_commands?container=...                  – page
#   GET  /api/os_commands/catalog                   – list of commands (no cmd field)
#   POST /api/os_commands/run                       – run catalog key OR free-form cmd
#   GET  /api/os_commands/output/<key>?container=...– convenience GET (default timeout)
# ---------------------------------------------------------------------------

# Strict allowlist of base commands permitted in the free-form input.
# Only the FIRST token must be in this set; the rest is treated as args + flags
# + redirects + pipes.  Disallowed elsewhere: ; && || & (background), $(...),
# `${...}`, backticks, newlines.
_OS_ALLOWED_BIN = {
    # files & dirs
    "cd", "pwd", "ls", "cp", "mv", "mkdir", "rmdir",
    # viewing
    "cat", "head", "tail", "less", "more",
    # text processing
    "grep", "awk", "sed", "sort", "uniq", "wc", "tr", "cut", "tee",
    # shell built-ins / misc
    "echo", "date", "uname", "hostname", "whoami", "id",
    "env", "set", "printenv",
    # disk / mem / cpu
    "df", "du", "free", "top", "vmstat", "iostat", "mpstat",
    "uptime", "w", "sar",
    # processes
    "ps", "pgrep", "pkill", "kill",
    # network
    "netstat", "ss", "ip", "ifconfig", "route", "lsof",
    # diagnostics
    "strace", "ltrace", "readelf", "file", "find", "locate", "xargs",
    # misc utilities
    "tput", "clear", "history", "exit", "true", "false",
    "which", "whereis",
    # Oracle-specific
    "opatch", "crsctl", "srvctl", "sqlplus", "rman",
    "expdp", "impdp", "exp", "imp",
    "tnsping", "sqlnet", "orapki",
    "emctl", "agent", "listener", "adrci", "diagcollector",
    "dbca", "netca", "asmcmd",
    "asm", "alter", "system", "srvconfig",
}

_OS_CMDS: list[dict] = [
    # ---- Files & Directories ----
    {"key": "pwd", "label": "pwd", "emoji": "📍",
     "cmd": "pwd", "category": "Files & Directories",
     "description": "Print current working directory.", "timeout": 30},
    {"key": "ls", "label": "ls -ltr", "emoji": "📜",
     "cmd": "ls -ltr --color=never 2>/dev/null | tail -50; echo ---; ls --color=never 2>/dev/null",
     "category": "Files & Directories",
     "description": "Latest-modified files (tail 50) + plain listing.", "timeout": 30},
    {"key": "ls_long", "label": "ls -la (current dir)", "emoji": "📂",
     "cmd": "ls -la --color=never 2>/dev/null",
     "category": "Files & Directories",
     "description": "Long listing including hidden files.", "timeout": 30},
    {"key": "cd_oracle_base", "label": "ls $ORACLE_BASE", "emoji": "🏛️",
     "cmd": "echo ORACLE_BASE=$ORACLE_BASE; echo ORACLE_HOME=$ORACLE_HOME; ls -la --color=never $ORACLE_BASE 2>/dev/null",
     "category": "Files & Directories",
     "description": "Show ORACLE_BASE/ORACLE_HOME env and contents.", "timeout": 30},
    {"key": "cd_trace", "label": "ls trace dir (last 30)", "emoji": "🧬",
     "cmd": "ls -ltr --color=never $ORACLE_BASE/diag/rdbms/*/*/trace/*.trc 2>/dev/null | tail -30",
     "category": "Files & Directories",
     "description": "Most recently modified trace files in the diag trace dir.", "timeout": 30},
    {"key": "find_large", "label": "find files > 100M", "emoji": "🐘",
     "cmd": "find $ORACLE_BASE /tmp /var/log -type f -size +100M 2>/dev/null | xargs -I{} ls -la {} 2>/dev/null | sort -k5 -n -r | head -20",
     "category": "Files & Directories",
     "description": "Find files larger than 100 MB (top 20 by size).", "timeout": 60},
    {"key": "du_oracle", "label": "du -sh $ORACLE_BASE", "emoji": "📦",
     "cmd": "du -sh $ORACLE_BASE 2>/dev/null; du -sh $ORACLE_BASE/diag 2>/dev/null; du -sh $ORACLE_BASE/oradata 2>/dev/null",
     "category": "Files & Directories",
     "description": "Total size of ORACLE_BASE, diag and oradata.", "timeout": 120},
    {"key": "mv_demo", "label": "mv (rename file)", "emoji": "➡️",
     "cmd": "echo 'Demo only — type source and dest in the free-form input below to actually move files'; ls -la --color=never /tmp/mv_demo_* 2>/dev/null || true",
     "category": "Files & Directories",
     "description": "Placeholder — use the free-form input to actually mv.", "timeout": 30},
    {"key": "cp_demo", "label": "cp (copy file)", "emoji": "🧾",
     "cmd": "echo 'Demo only — use the free-form input below with the cp command'; ls -la --color=never /tmp/cp_demo_* 2>/dev/null || true",
     "category": "Files & Directories",
     "description": "Placeholder — use the free-form input to actually cp.", "timeout": 30},

    # ---- System Resources ----
    {"key": "df_h", "label": "df -h", "emoji": "💽",
     "cmd": "df -h", "category": "System Resources",
     "description": "Human-readable disk usage on every mount.", "timeout": 30},
    {"key": "df_i", "label": "df -i (inodes)", "emoji": "🔢",
     "cmd": "df -i", "category": "System Resources",
     "description": "Inode usage on every mount.", "timeout": 30},
    {"key": "free_m", "label": "free -m", "emoji": "🧠",
     "cmd": "free -m", "category": "System Resources",
     "description": "Memory + swap usage in MB.", "timeout": 30},
    {"key": "meminfo", "label": "/proc/meminfo", "emoji": "📋",
     "cmd": "cat /proc/meminfo 2>/dev/null | head -30",
     "category": "System Resources",
     "description": "Raw /proc/meminfo (first 30 lines).", "timeout": 30},
    {"key": "cpuinfo", "label": "lscpu / cpuinfo", "emoji": "🧮",
     "cmd": "(command -v lscpu >/dev/null 2>&1 && lscpu) || (grep -E '^model name|^cpu MHz|^cpu cores|^cache size' /proc/cpuinfo 2>/dev/null | head -20)",
     "category": "System Resources",
     "description": "CPU model, cores, MHz (lscpu or /proc/cpuinfo).", "timeout": 30},
    {"key": "uptime", "label": "uptime / w", "emoji": "⏱️",
     "cmd": "uptime; echo ---; (command -v w >/dev/null 2>&1 && w) || true",
     "category": "System Resources",
     "description": "Uptime and logged-in users.", "timeout": 30},
    {"key": "top_bn1", "label": "top -bn1 (snapshot)", "emoji": "🔥",
     "cmd": "top -bn1 2>/dev/null | head -40",
     "category": "System Resources",
     "description": "Single-shot top snapshot (first 40 lines).", "timeout": 30},
    {"key": "vmstat", "label": "vmstat 1 5", "emoji": "📈",
     "cmd": "vmstat 1 5 2>/dev/null || (echo 'vmstat not available — falling back to /proc/stat snapshot'; cat /proc/stat 2>/dev/null | head -10)",
     "category": "System Resources",
     "description": "vmstat 1s interval × 5 samples, or /proc/stat fallback.", "timeout": 30},
    {"key": "iostat", "label": "iostat (if installed)", "emoji": "💿",
     "cmd": "(command -v iostat >/dev/null 2>&1 && iostat -xz 1 3) || echo 'iostat not installed; skipping'",
     "category": "System Resources",
     "description": "Block device I/O stats (iostat -xz 1 3).", "timeout": 30},
    {"key": "mpstat", "label": "mpstat (if installed)", "emoji": "🧵",
     "cmd": "(command -v mpstat >/dev/null 2>&1 && mpstat -P ALL 1 3) || echo 'mpstat not installed; skipping'",
     "category": "System Resources",
     "description": "Per-CPU stats (mpstat -P ALL 1 3).", "timeout": 30},
    {"key": "loadavg", "label": "loadavg + cpu queues", "emoji": "📊",
     "cmd": "cat /proc/loadavg; echo ---; cat /proc/sys/kernel/random/boot_id 2>/dev/null; echo ---; (command -v nproc >/dev/null 2>&1 && nproc) || echo 'nproc: unknown'",
     "category": "System Resources",
     "description": "1/5/15 min load avg, boot id and CPU count.", "timeout": 30},

    # ---- Processes & Network ----
    {"key": "ps_aux", "label": "ps auxf (top 60)", "emoji": "🧬",
     "cmd": "ps auxf 2>/dev/null | head -60",
     "category": "Processes & Network",
     "description": "Forest view of all processes (top 60 lines).", "timeout": 30},
    {"key": "oracle_procs", "label": "Oracle processes", "emoji": "🦁",
     "cmd": "ps -eo pid,user,etime,pcpu,pmem,args 2>/dev/null | grep -E 'ora_|tnslsnr|dbwriter|ckpt|smon|pmon|arc0|mmon|m000' | grep -v grep | head -40",
     "category": "Processes & Network",
     "description": "Oracle background + listener processes.", "timeout": 30},
    {"key": "netstat", "label": "netstat -tlnp", "emoji": "🌐",
     "cmd": "(command -v netstat >/dev/null 2>&1 && netstat -tlnp 2>/dev/null) || ss -tlnp 2>/dev/null",
     "category": "Processes & Network",
     "description": "TCP listening sockets (netstat or ss fallback).", "timeout": 30},
    {"key": "ss", "label": "ss -s", "emoji": "🛰️",
     "cmd": "(command -v ss >/dev/null 2>&1 && ss -s 2>/dev/null) || echo 'ss not available'",
     "category": "Processes & Network",
     "description": "Socket summary stats.", "timeout": 30},
    {"key": "hostname", "label": "hostname / hosts / resolv", "emoji": "🪪",
     "cmd": "hostname; echo ---; cat /etc/hosts 2>/dev/null; echo ---; cat /etc/resolv.conf 2>/dev/null",
     "category": "Processes & Network",
     "description": "Hostname + /etc/hosts + /etc/resolv.conf.", "timeout": 30},
    {"key": "ip", "label": "ip a", "emoji": "🕸️",
     "cmd": "(command -v ip >/dev/null 2>&1 && ip a 2>/dev/null) || (command -v ifconfig >/dev/null 2>&1 && ifconfig 2>/dev/null) || cat /proc/net/dev",
     "category": "Processes & Network",
     "description": "IP / interface info (ip, ifconfig or /proc/net/dev).", "timeout": 30},

    # ---- Oracle-specific ----
    {"key": "oh_env", "label": "ORACLE_HOME/HOME env", "emoji": "🌳",
     "cmd": "env | grep -E '^(ORACLE_|ORA_|TNS_|PATH|LD_LIBRARY_PATH)' 2>/dev/null | sort",
     "category": "Oracle-specific",
     "description": "Oracle-related environment variables.", "timeout": 30},
    {"key": "opatch", "label": "opatch lspatches", "emoji": "🩹",
     "cmd": "(command -v opatch >/dev/null 2>&1 && opatch lspatches 2>/dev/null) || (find $ORACLE_HOME -name opatch -type f 2>/dev/null | head -1 | xargs -r -I{} {} lspatches 2>/dev/null) || echo 'opatch not found'",
     "category": "Oracle-specific",
     "description": "List applied patches via opatch lspatches.", "timeout": 60},
    {"key": "alert_tail", "label": "alert log (tail 100)", "emoji": "📜",
     "cmd": "tail -100 $ORACLE_BASE/diag/rdbms/*/*/alert/log.xml 2>/dev/null",
     "category": "Oracle-specific",
     "description": "Tail the alert log XML (last 100 lines).", "timeout": 30},
    {"key": "alert_size", "label": "alert log size + mtime", "emoji": "📐",
     "cmd": "ls -la $ORACLE_BASE/diag/rdbms/*/*/alert/log.xml 2>/dev/null",
     "category": "Oracle-specific",
     "description": "Alert log file size + mtime.", "timeout": 30},
    {"key": "crsctl", "label": "crsctl (if cluster)", "emoji": "🧩",
     "cmd": "(command -v crsctl >/dev/null 2>&1 && crsctl stat res -t 2>/dev/null | head -50) || echo 'crsctl not available (this is a single-instance container)'",
     "category": "Oracle-specific",
     "description": "Cluster resource status (skipped on single-instance).", "timeout": 30},
    {"key": "rman_check", "label": "RMAN target check", "emoji": "🗄️",
     "cmd": "(command -v rman >/dev/null 2>&1 && echo 'RMAN binary present:' && which rman && rman target=/ checksyntax 2>&1 | head -5) || echo 'rman not found'",
     "category": "Oracle-specific",
     "description": "Check the RMAN binary presence + connection.", "timeout": 30},
]
_OS_CMDS_BY_KEY: dict[str, dict] = {c["key"]: c for c in _OS_CMDS}


def _os_sanitize(cmd: str) -> tuple[str, Optional[str]]:
    """Validate a free-form OS command.

    Returns (status, value):
        - ("ok", command_to_run) on success — command_to_run is escaped via
          shlex.quote so it is safe to embed inside `bash -lc '...'` once.
        - ("error", message) on rejection.  Never raises.

    The allowlist rejects newlines and shell-substitution / chaining:
    ";", "&&", "||", bare "&" (background), backticks, $(...), ${...}.
    The FIRST token must be in `_OS_ALLOWED_BIN`.
    """
    if not isinstance(cmd, str):
        return ("error", "empty")
    stripped = cmd.strip()
    if not stripped:
        return ("error", "empty")

    # Reject newlines and obvious shell-substitution / chaining.
    if any(ch in stripped for ch in ("\n", "\r")):
        return ("error", "forbidden: newlines not allowed")
    # '&' as background operator.  '&&' is intentionally allowed further down
    # (translated into a `set -e` script).  Strip valid redirect tokens first
    # so '2>&1' / '>&2' don't trigger a false positive.  We also strip the
    # `&&` / `||` chain operators before checking for bare `&`.
    tmp = re.sub(r"\d?>&?\d?", "", stripped)
    tmp = re.sub(r"\d?>>?", "", tmp)
    tmp = tmp.replace("&&", "").replace("||", "")
    if "&" in tmp:
        return ("error", "forbidden: '&' (background) not allowed")
    if "`" in stripped:
        return ("error", "forbidden: backticks not allowed")
    if "$(" in stripped:
        return ("error", "forbidden: '$(' command substitution not allowed")
    if "${" in stripped:
        return ("error", "forbidden: '${' parameter substitution not allowed")

    # First token must be in the allowlist.
    tokens = stripped.split()
    if not tokens:
        return ("error", "empty")
    first = tokens[0]
    # Strip any leading path like /usr/bin/ls -> ls
    first_base = os.path.basename(first)
    if first_base not in _OS_ALLOWED_BIN:
        return ("error", f"forbidden command: {first_base}")

    # Detect chained-command patterns the user genuinely needs (esp. `cd DIR && CMD`,
    # `cd DIR ; CMD`).  We do NOT re-enable `;`/`&&`/`||` blindly — instead we
    # translate *one* chain into a newline-joined script which is then run under
    # `bash -lc`, and we still refuse `$()`, backticks, `${`, newlines, bare `&`,
    # and any base command not on the allowlist.
    script = stripped
    chain_op = None
    if "&&" in stripped:
        chain_op = "&&"
    elif "||" in stripped:
        chain_op = "||"
    elif ";" in stripped:
        chain_op = ";"
    if chain_op:
        parts = [p.strip() for p in stripped.split(chain_op)]
        if len(parts) < 2:
            return ("error", "empty")
        for p in parts:
            if not p:
                return ("error", f"empty segment around '{chain_op}'")
            first_token = p.split()[0]
            base = os.path.basename(first_token)
            if base not in _OS_ALLOWED_BIN:
                return ("error", f"forbidden command: {base}")
        script = "\n".join(parts)
        # Use `set -e` for && semantics so a failed cd aborts the rest, matching
        # normal shell expectations.  Other chains fall through to plain sequential.
        if chain_op == "&&":
            script = "set -e\n" + script
        elif chain_op == "||":
            script = "set +e\n" + script

    # All clear — escape the entire command for safe shell embedding.
    return ("ok", shlex.quote(script))


def _os_run(docker_name: str, cmd: str, timeout: int = 30) -> dict:
    """Run `cmd` inside `docker_name` via `bash -lc`.  Returns a dict, never raises."""
    result: dict = {
        "rc": None, "stdout": "", "stderr": "",
        "elapsed_ms": 0, "cmd": cmd, "docker_name": docker_name, "error": None,
    }
    bin_path = _docker_bin()
    if not bin_path:
        result["error"] = "docker CLI not found"
        result["rc"] = 127
        return result
    start = time.time()
    try:
        proc = subprocess.run(
            [bin_path, "exec", docker_name, "bash", "-lc", cmd],
            capture_output=True, text=True, timeout=timeout,
        )
        result["rc"] = proc.returncode
        # Cap output to ~500 KB to avoid OOM.
        out = proc.stdout or ""
        err = proc.stderr or ""
        cap = 500 * 1024
        if len(out) > cap:
            out = out[:cap] + f"\n... [truncated, {len(out) - cap} more bytes]"
        if len(err) > cap:
            err = err[:cap] + f"\n... [truncated, {len(err) - cap} more bytes]"
        result["stdout"] = out
        result["stderr"] = err
    except subprocess.TimeoutExpired as exc:
        result["rc"] = 124
        result["error"] = f"timeout after {timeout}s"
        if getattr(exc, "stdout", None):
            try:
                result["stdout"] = exc.stdout.decode("utf-8", "replace")
            except Exception:
                pass
        if getattr(exc, "stderr", None):
            try:
                result["stderr"] = exc.stderr.decode("utf-8", "replace")
            except Exception:
                pass
    except Exception as exc:
        result["rc"] = 1
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        result["elapsed_ms"] = int((time.time() - start) * 1000)
    return result


def _os_run_shell_safe(docker_name: str, cmd: str, timeout: int = 30) -> dict:
    """Run a (already-validated) free-form command safely inside the container.

    Strategy: wrap the command in a small bash script written to /tmp inside the
    container first, then `bash /tmp/<file>.sh`. This avoids the
    `bash -lc '<cmd>'` quoting fragility: pipes + redirections in the input are
    passed through verbatim because bash interprets them, not shlex.quote.

    Falls back to direct `bash -lc` if the write step fails.
    """
    bin_path = _docker_bin()
    if not bin_path:
        return {"rc": 127, "stdout": "", "stderr": "",
                "elapsed_ms": 0, "cmd": cmd, "docker_name": docker_name,
                "error": "docker CLI not found"}

    # Use a deterministic filename with a random suffix so concurrent runs don't collide.
    suffix = uuid.uuid4().hex[:12]
    script_path = f"/tmp/_om_run_{suffix}.sh"
    # Heredoc to write the command exactly as provided (no shell expansion on our side).
    write_cmd = (
        f"cat > {script_path} <<'__OM_EOF__'\n"
        f"{cmd}\n"
        f"__OM_EOF__\n"
        f"chmod +x {script_path}\n"
    )
    start = time.time()
    try:
        # Step 1: write the script.
        wp = subprocess.run(
            [bin_path, "exec", docker_name, "bash", "-lc", write_cmd],
            capture_output=True, text=True, timeout=min(timeout, 15),
        )
        if wp.returncode != 0:
            result = {
                "rc": wp.returncode, "stdout": wp.stdout or "",
                "stderr": (wp.stderr or "") + "\n[write-script failed]",
                "elapsed_ms": int((time.time() - start) * 1000),
                "cmd": cmd, "docker_name": docker_name, "error": None,
            }
            return result
        # Step 2: execute the script.
        ep = subprocess.run(
            [bin_path, "exec", docker_name, "bash", "-lc", f"{script_path}; rm -f {script_path}"],
            capture_output=True, text=True, timeout=timeout,
        )
        out, err = ep.stdout or "", ep.stderr or ""
        cap = 500 * 1024
        if len(out) > cap:
            out = out[:cap] + f"\n... [truncated, {len(out) - cap} more bytes]"
        if len(err) > cap:
            err = err[:cap] + f"\n... [truncated, {len(err) - cap} more bytes]"
        return {
            "rc": ep.returncode, "stdout": out, "stderr": err,
            "elapsed_ms": int((time.time() - start) * 1000),
            "cmd": cmd, "docker_name": docker_name, "error": None,
        }
    except subprocess.TimeoutExpired as exc:
        return {"rc": 124, "stdout": "", "stderr": "",
                "elapsed_ms": int((time.time() - start) * 1000),
                "cmd": cmd, "docker_name": docker_name,
                "error": f"timeout after {timeout}s"}
    except Exception as exc:
        return {"rc": 1, "stdout": "", "stderr": "",
                "elapsed_ms": int((time.time() - start) * 1000),
                "cmd": cmd, "docker_name": docker_name,
                "error": f"{type(exc).__name__}: {exc}"}


def _os_resolve_docker_name(cid: str) -> str:
    cfg = _load_container(cid) if cid != "default" else None
    return (cfg or {}).get("docker_name") or cid


@app.get("/os_commands", response_class=HTMLResponse)
def os_commands_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """OS Commands page — run shell commands inside the chosen container."""
    cid = _normalize_id(container)
    return templates.TemplateResponse("os_commands.html", {
        "request": request,
        "container": cid,
        "containers": _list_containers(),
        "commands": _OS_CMDS,  # catalog for the initial render (server-side also ok)
    })


@app.get("/api/os_commands/catalog")
def api_os_commands_catalog() -> _JsonResp:
    """Return the command catalog (no `cmd` field — keep it server-side)."""
    items = []
    for c in _OS_CMDS:
        items.append({
            "category": c["category"],
            "key": c["key"],
            "label": c["label"],
            "emoji": c["emoji"],
            "description": c["description"],
            "timeout": c.get("timeout", 30),
        })
    return _JsonResp({"commands": items, "count": len(items)})


@app.post("/api/os_commands/run")
def api_os_commands_run(
    container: Optional[str] = Query(default=None),
    payload: dict = Body(default_factory=dict),
) -> _JsonResp:
    """Run a catalog `key` OR a sanitized free-form `cmd` inside the container."""
    cid = _normalize_id(container)
    dname = _os_resolve_docker_name(cid)
    payload = payload or {}

    key = payload.get("key")
    free = payload.get("cmd")
    timeout = int(payload.get("timeout") or 30)
    if timeout < 1:
        timeout = 1
    if timeout > 600:
        timeout = 600

    ran_at = dt.datetime.now().isoformat(timespec="seconds")
    base: dict = {
        "container": cid,
        "docker_name": dname,
        "rc": None, "stdout": "", "stderr": "",
        "elapsed_ms": 0, "cmd": "", "error": None,
        "ran_at": ran_at,
        "key": key, "source": None,
    }

    if key:
        spec = _OS_CMDS_BY_KEY.get(str(key))
        if not spec:
            base["error"] = f"unknown command key: {key}"
            return _JsonResp(base)
        cmd_to_run = spec["cmd"]
        timeout = int(spec.get("timeout") or timeout)
        base["source"] = "catalog"
        base["cmd"] = cmd_to_run
        out = _os_run(dname, cmd_to_run, timeout=timeout)
        base.update(out)
        return _JsonResp(base)

    if isinstance(free, str) and free.strip():
        status, val = _os_sanitize(free)
        if status != "ok":
            base["error"] = str(val) if val is not None else "command rejected"
            base["source"] = "freeform"
            base["cmd"] = free
            base["rc"] = 1
            return _JsonResp(base)
        # val is shlex.quote'd; pass to bash -lc — single quoted token, no further escaping.
        # For free-form input we use the heredoc helper so pipes and redirects work verbatim.
        out = _os_run_shell_safe(dname, free.strip(), timeout=timeout)
        base["source"] = "freeform"
        base["cmd"] = free.strip()
        base.update(out)
        return _JsonResp(base)

    base["error"] = "missing key or cmd"
    return _JsonResp(base)


@app.get("/api/os_commands/output/{key}")
def api_os_commands_output(
    key: str,
    container: Optional[str] = Query(default=None),
) -> _JsonResp:
    """Convenience GET for catalog items (uses default timeout from the spec)."""
    cid = _normalize_id(container)
    dname = _os_resolve_docker_name(cid)
    spec = _OS_CMDS_BY_KEY.get(key)
    ran_at = dt.datetime.now().isoformat(timespec="seconds")
    if not spec:
        return _JsonResp({
            "container": cid, "docker_name": dname, "key": key,
            "rc": None, "stdout": "", "stderr": "", "elapsed_ms": 0,
            "cmd": "", "error": f"unknown command key: {key}",
            "ran_at": ran_at,
        })
    out = _os_run(dname, spec["cmd"], timeout=int(spec.get("timeout") or 30))
    out.update({
        "container": cid, "docker_name": dname,
        "key": key, "cmd": spec["cmd"], "ran_at": ran_at,
    })
    return _JsonResp(out)


# ---------------------------------------------------------------------------
# AWR (Automatic Workload Repository) report auto-analyzer.
#
# The user uploads an AWR / AWR-PDB / AWR-DD HTML report.  The server:
#   1. Parses the well-known Oracle sections (DB info, load profile, top wait
#      events, top SQL, ADDM) using a small HTML-table scraper.
#   2. Sends a focused prompt to a local Ollama model that produces a
#      prioritised list of findings + actionable recommendations.
#
# Endpoints:
#   GET  /awr                                   – page
#   POST /api/awr/parse                         – upload + parse (multipart)
#   POST /api/awr/analyze                       – run AI over the parsed dict
#   GET  /api/awr/models                        – list Ollama models
# ---------------------------------------------------------------------------

import re as _re_awr
import html as _html_awr
import tempfile as _tempfile_awr
from typing import Any as _AnyAWR


_AWR_PARSER_VERSION = "1.0"


def _awr_strip_tags(s: str) -> str:
    """Strip HTML tags and decode entities.  Collapse runs of whitespace."""
    if not s:
        return ""
    # Decode entities first (so &nbsp; / &amp; become proper chars).
    s = _html_awr.unescape(s)
    s = _re_awr.sub(r"<[^>]+>", " ", s)
    s = _re_awr.sub(r"\s+", " ", s).strip()
    return s


def _awr_table_rows(html: str, summary_pattern: str, max_rows: int = 50) -> list[dict[str, Any]]:
    """Find a <table> whose `summary=` attribute matches `summary_pattern`
    and return a list of dicts, one per data row, keyed by the header text.
    """
    pat = _re_awr.compile(
        r'<table[^>]*summary="([^"]*)"[^>]*>(.*?)</table>',
        _re_awr.IGNORECASE | _re_awr.DOTALL,
    )
    rx = _re_awr.compile(summary_pattern, _re_awr.IGNORECASE)
    out: list[dict[str, Any]] = []
    for m in pat.finditer(html):
        summ = m.group(1) or ""
        if not rx.search(summ):
            continue
        body = m.group(2)
        # First <tr> = header.  Some sections use a 2-row header — the
        # row with <th> cells only is the real one.
        rows = _re_awr.findall(r"<tr[^>]*>(.*?)</tr>", body, _re_awr.IGNORECASE | _re_awr.DOTALL)
        if not rows:
            continue
        # Find header row: first one that contains <th>
        header_idx = -1
        for i, r in enumerate(rows[:3]):
            if "<th" in r.lower():
                header_idx = i
                break
        if header_idx < 0:
            continue
        header_cells = _re_awr.findall(r"<th[^>]*>(.*?)</th>", rows[header_idx], _re_awr.IGNORECASE | _re_awr.DOTALL)
        headers = [_awr_strip_tags(c) for c in header_cells]
        if not headers:
            continue
        # Subsequent <tr> = data
        for r in rows[header_idx + 1:]:
            cells = _re_awr.findall(r"<td[^>]*>(.*?)</td>", r, _re_awr.IGNORECASE | _re_awr.DOTALL)
            if not cells:
                continue
            row_dict: dict[str, Any] = {}
            for i, c in enumerate(cells):
                if i >= len(headers):
                    break
                val = _awr_strip_tags(c)
                # If the value is a number (digits / comma / dot / parens),
                # store as a float so the frontend can sort/comma-format.
                raw = val.replace(",", "").replace(" ", "")
                if raw and _re_awr.match(r"^-?[\d.]+$", raw):
                    try:
                        row_dict[headers[i]] = float(raw)
                    except ValueError:
                        row_dict[headers[i]] = val
                else:
                    row_dict[headers[i]] = val
            if any(v != "" and v is not None for v in row_dict.values()):
                out.append(row_dict)
            if len(out) >= max_rows:
                return out
        return out
    return out


def _awr_parse_report(html_text: str) -> dict[str, Any]:
    """Parse the most commonly-used AWR sections into a small dict."""
    info: dict[str, Any] = {}
    out: dict[str, Any] = {
        "parser_version": _AWR_PARSER_VERSION,
        "db_info": info,
        "load_profile": [],
        "wait_events": [],
        "wait_class": [],
        "io_profile": [],
        "resource_limits": [],
        "time_model": [],
        "fg_wait_class": [],
        "fg_wait_events": [],
        "service_stats": [],
        "service_wait_class": [],
        "process_memory": [],
        "top_sql": [],
        "top_sql_by_cpu": [],
        "top_sql_by_gets": [],
        "top_sql_by_reads": [],
        "top_sql_by_executions": [],
        "top_sql_by_parse_calls": [],
        "top_sql_by_sharable_mem": [],
        "instance_activity": [],
        "instance_activity_full": [],
        "instance_activity_absolute": [],
        "io_stats": [],
        "tablespace_io": [],
        "file_io": [],
        "buffer_wait": [],
        "undo_segment_summary": [],
        "undostat": [],
        "undo_tablespace": [],
        "segments_logical_reads": [],
        "segments_physical_reads": [],
        "segments_table_scans": [],
        "segments_db_block_changes": [],
        "segments_row_lock_waits": [],
        "segments_buffer_busy_waits": [],
        "segments_itl_waits": [],
        "segments_direct_writes": [],
        "dictionary_cache": [],
        "library_cache": [],
        "parameters": [],
        "parameters_other": [],
        "aditional_sections": {},
        "addm": "",
        "ash_top_sessions": [],
        "ash_top_sql_events": [],
        "ash_top_objects": [],
        "ash_top_plsql": [],
        "ash_top_events": [],
        "ash_activity_over_time": [],
    }

    # ---- DB Info / instance / host / snapshot -----------------------------
    inst = _awr_table_rows(html_text, r"database instance information", max_rows=4)
    if inst:
        # Normalise the first instance row into a flat dict
        for row in inst:
            for k, v in row.items():
                lk = k.lower()
                if "db name" in lk and "db_name" not in info:
                    info["db_name"] = v
                elif "id" in lk and "inst" in lk and "instance" not in info:
                    info["instance"] = v
                elif "inst" in lk and "num" in lk and "inst_num" not in info:
                    info["inst_num"] = v
                elif "host" in lk and "host" not in info:
                    info["host"] = v
                elif "platform" in lk and "platform" not in info:
                    info["platform"] = v
                elif "version" in lk and "db_version" not in info:
                    info["db_version"] = v
                elif "started" in lk and "started" not in info:
                    info["started"] = v
    # Snapshots
    snaps = _awr_table_rows(html_text, r"snapshot information", max_rows=10)
    if snaps:
        begins = []
        ends = []
        for s in snaps:
            for k, v in s.items():
                lk = k.lower()
                if "begin" in lk and "snap" in lk:
                    info["begin_time"] = v
                elif "end" in lk and "snap" in lk:
                    info["end_time"] = v
                elif "snap id" in lk or "snapshot id" in lk:
                    try:
                        n = int(str(v).strip())
                        if "begin" in lk:
                            begins.append(n)
                        elif "end" in lk:
                            ends.append(n)
                    except (TypeError, ValueError):
                        pass
        if begins:
            info["snap_start"] = min(begins)
        if ends:
            info["snap_end"] = max(ends)
    # PDB / host / CPU
    pdb = _awr_table_rows(html_text, r"pdb instance information", max_rows=2)
    if pdb:
        for k, v in (pdb[0] or {}).items():
            lk = k.lower()
            if "pdb" in lk and "name" in lk and "pdb" not in info:
                info["pdb"] = v
    host = _awr_table_rows(html_text, r"host information", max_rows=2)
    if host:
        for k, v in (host[0] or {}).items():
            lk = k.lower()
            if "host" in lk and "name" in lk and "host_name" not in info:
                info["host_name"] = v
            elif "platform" in lk and "host_platform" not in info:
                info["host_platform"] = v
            elif "cpus" in lk and "cpu_count" not in info:
                info["cpu_count"] = v
            elif "memory" in lk and "host_memory" not in info:
                info["host_memory_gb"] = v
    # ---- Load profile ------------------------------------------------------
    out["load_profile"] = _awr_table_rows(html_text, r"load profile", max_rows=80)
    # ---- Top wait events ---------------------------------------------------
    out["wait_events"] = _awr_table_rows(html_text, r"top 10 wait events", max_rows=30)
    out["wait_class"] = _awr_table_rows(html_text, r"wait class statistics ordered", max_rows=20)
    out["io_profile"] = _awr_table_rows(html_text, r"IO profile", max_rows=20)
    out["resource_limits"] = _awr_table_rows(html_text, r"database resource limits", max_rows=30)
    # ---- Time model / foreground waits / services / process memory ---------
    out["time_model"] = _awr_table_rows(html_text, r"time model statistics", max_rows=40)
    out["fg_wait_class"] = _awr_table_rows(html_text, r"foreground wait class statistics", max_rows=20)
    out["fg_wait_events"] = _awr_table_rows(html_text, r"Foreground Wait Events and their wait statistics", max_rows=30)
    out["service_stats"] = _awr_table_rows(html_text, r"service statistics\..*DB time", max_rows=20)
    out["service_wait_class"] = _awr_table_rows(html_text, r"service wait class statistics", max_rows=20)
    out["process_memory"] = _awr_table_rows(html_text, r"process memory", max_rows=20)
    # ---- Top SQL (every ordered-by variant) --------------------------------
    out["top_sql"] = _awr_table_rows(html_text, r"top SQL by elapsed time", max_rows=20)
    out["top_sql_by_cpu"] = _awr_table_rows(html_text, r"top SQL by CPU time", max_rows=20)
    out["top_sql_by_gets"] = _awr_table_rows(html_text, r"top SQL by buffer gets", max_rows=20)
    out["top_sql_by_reads"] = _awr_table_rows(html_text, r"top SQL by physical reads", max_rows=20)
    out["top_sql_by_executions"] = _awr_table_rows(html_text, r"top SQL by number of executions", max_rows=20)
    out["top_sql_by_parse_calls"] = _awr_table_rows(html_text, r"top SQL by number of parse calls", max_rows=20)
    out["top_sql_by_sharable_mem"] = _awr_table_rows(html_text, r"top SQL by amount of shared memory", max_rows=20)
    # ---- Instance activity (key + full + absolute) -------------------------
    out["instance_activity"] = _awr_table_rows(html_text, r"Key Instance activity statistics", max_rows=40)
    out["instance_activity_full"] = _awr_table_rows(html_text, r"Instance activity statistics\..*activity total", max_rows=40)
    out["instance_activity_absolute"] = _awr_table_rows(html_text, r"absolute values of instance-related", max_rows=40)
    # ---- IO Stats ----------------------------------------------------------
    out["io_stats"] = _awr_table_rows(html_text, r"IO Statistics for different file types", max_rows=20)
    out["tablespace_io"] = _awr_table_rows(html_text, r"IO Statistics for different tablespaces", max_rows=20)
    out["file_io"] = _awr_table_rows(html_text, r"IO Statistics for different physical files", max_rows=30)
    out["buffer_wait"] = _awr_table_rows(html_text, r"buffer wait statistics", max_rows=20)
    # ---- Undo / segments ---------------------------------------------------
    out["undo_segment_summary"] = _awr_table_rows(html_text, r"undo segment summary", max_rows=20)
    out["undostat"] = _awr_table_rows(html_text, r"recent Undostat rows", max_rows=35)
    out["undo_tablespace"] = _awr_table_rows(html_text, r"absolute values of statistics for the current Undo Tablespace", max_rows=20)
    out["segments_logical_reads"] = _awr_table_rows(html_text, r"top segments by logical reads", max_rows=20)
    out["segments_physical_reads"] = _awr_table_rows(html_text, r"top segments by physical reads", max_rows=20)
    out["segments_table_scans"] = _awr_table_rows(html_text, r"top segments by table scans", max_rows=20)
    out["segments_db_block_changes"] = _awr_table_rows(html_text, r"top segments by DB blocks changes", max_rows=20)
    out["segments_row_lock_waits"] = _awr_table_rows(html_text, r"top segments by row lock waits", max_rows=20)
    out["segments_buffer_busy_waits"] = _awr_table_rows(html_text, r"top segments by buffer busy waits", max_rows=20)
    out["segments_itl_waits"] = _awr_table_rows(html_text, r"top segments by ITL waits", max_rows=20)
    out["segments_direct_writes"] = _awr_table_rows(html_text, r"top segments by direct physical writes", max_rows=20)
    # ---- Cache + parameters ------------------------------------------------
    out["dictionary_cache"] = _awr_table_rows(html_text, r"dictionary cache statistics", max_rows=20)
    out["library_cache"] = _awr_table_rows(html_text, r"library cache statistics", max_rows=20)
    out["parameters"] = _awr_table_rows(html_text, r"initialization parameters.*?current container", max_rows=200)
    out["parameters_other"] = _awr_table_rows(html_text, r"initialization parameters.*?other containers", max_rows=100)
    # ---- ASH (active session history) -------------------------------------
    out["ash_top_sessions"] = _awr_table_rows(html_text, r"top session by wait event", max_rows=20)
    out["ash_top_sql_events"] = _awr_table_rows(html_text, r"Top SQL by Top Wait Events", max_rows=20)
    out["ash_top_objects"] = _awr_table_rows(html_text, r"Top DB Objects", max_rows=20)
    out["ash_top_plsql"] = _awr_table_rows(html_text, r"Top PL/SQL procedures", max_rows=20)
    out["ash_top_events"] = _awr_table_rows(html_text, r"top events", max_rows=20)
    out["ash_activity_over_time"] = _awr_table_rows(html_text, r"activity in ASH over time", max_rows=40)
    # ---- ADDM report (extract pre block) -----------------------------------
    addm_match = _re_awr.search(
        r"<h\d[^>]*>\s*ADDM Report.*?</h\d>(.*?)(?:<h\d|<a\s+name=\"back_to_top\")",
        html_text, _re_awr.IGNORECASE | _re_awr.DOTALL,
    )
    if addm_match:
        pre_match = _re_awr.search(r"<pre>(.*?)</pre>", addm_match.group(1), _re_awr.DOTALL)
        if pre_match:
            out["addm"] = _awr_strip_tags(pre_match.group(1))
    # ---- Derive elapsed_minutes / db_time_s / avg_active_sessions ----------
    try:
        if info.get("begin_time") and info.get("end_time"):
            from datetime import datetime as _dt
            def _parse(s):
                # Oracle format like "22-JUN-26 12.58.45 AM"
                for fmt in ("%d-%b-%y %I.%M.%S %p", "%d-%b-%y %H.%M.%S"):
                    try:
                        return _dt.strptime(s, fmt)
                    except ValueError:
                        continue
                return None
            b, e = _parse(info["begin_time"]), _parse(info["end_time"])
            if b and e:
                mins = max(int((e - b).total_seconds() / 60), 1)
                info["elapsed_minutes"] = mins
    except Exception:
        pass
    # DB time / avg sessions from load profile
    for row in out["load_profile"]:
        for k, v in row.items():
            lk = k.lower()
            if "db time" in lk and "db_time_s" not in info:
                try:
                    info["db_time_s"] = float(str(v).replace(",", ""))
                except (TypeError, ValueError):
                    pass
            elif "cpu" in lk and "background" not in lk and "cpu_s" not in info and isinstance(v, (int, float)):
                info["cpu_s"] = v
    if info.get("db_time_s") and info.get("elapsed_minutes"):
        info["avg_active_sessions"] = round(float(info["db_time_s"]) / (info["elapsed_minutes"] * 60), 3)
    # ---- Memory from parameter section (best effort) -----------------------
    params = _awr_table_rows(html_text, r"initialization parameters", max_rows=200)
    for row in params:
        for k, v in row.items():
            lk = k.lower()
            if "sga_target" in lk and "sga_mb" not in info:
                try:
                    info["sga_mb"] = round(float(str(v).replace(",", "")) / (1024 * 1024), 1)
                except (TypeError, ValueError):
                    pass
            elif "pga_aggregate_target" in lk and "pga_mb" not in info:
                try:
                    info["pga_mb"] = round(float(str(v).replace(",", "")) / (1024 * 1024), 1)
                except (TypeError, ValueError):
                    pass
            elif "db_cache_size" in lk and "buffer_cache_mb" not in info:
                try:
                    info["buffer_cache_mb"] = round(float(str(v).replace(",", "")) / (1024 * 1024), 1)
                except (TypeError, ValueError):
                    pass
    return out


def _awr_section_to_text(parsed: dict[str, Any], max_chars: int = 32000) -> str:
    """Flatten the parsed dict into a compact text representation for the
    LLM prompt.  Truncate aggressively to stay under the model's context.
    """
    info = parsed.get("db_info") or {}
    parts: list[str] = []

    info_line = " | ".join(
        f"{k}={v}" for k, v in info.items() if v not in (None, "", 0)
    )
    if info_line:
        parts.append("# Database info\n" + info_line)

    def _table_to_text(name: str, rows: list[dict], keys: list[str] | None = None,
                       max_rows: int = 20) -> None:
        if not rows:
            return
        rows = rows[:max_rows]
        if keys is None:
            skip = {k for k in rows[0].keys() if any(
                t in k.lower() for t in ("text", "sql text", "description"))}
            keys = [k for k in rows[0].keys() if k not in skip]
        parts.append(f"\n# {name} ({len(rows)} rows)")
        parts.append(" | ".join(keys))
        parts.append("-" * 40)
        for r in rows:
            parts.append(" | ".join(str(r.get(k, "")) for k in keys))

    # Order matters for model attention.  Lead with the highest-signal
    # sections: wait events, top SQL, load profile, time model.
    _table_to_text("Top 10 wait events", parsed.get("wait_events") or [],
                   max_rows=15)
    _table_to_text("Load profile", parsed.get("load_profile") or [],
                   max_rows=30)
    _table_to_text("Time model statistics", parsed.get("time_model") or [],
                   max_rows=20)
    _table_to_text("All wait class stats", parsed.get("wait_class") or [],
                   max_rows=10)
    _table_to_text("Foreground wait class", parsed.get("fg_wait_class") or [],
                   max_rows=10)
    _table_to_text("Top SQL by elapsed time", parsed.get("top_sql") or [],
                   keys=["SQL Id", "Plan Hash", "Executions", "Elapsed Time (s)",
                         "CPU Time (s)", "Buffer Gets", "Disk Reads"],
                   max_rows=10)
    _table_to_text("Top SQL by CPU time", parsed.get("top_sql_by_cpu") or [],
                   keys=["SQL Id", "CPU Time (s)", "Executions"],
                   max_rows=8)
    _table_to_text("Top SQL by buffer gets", parsed.get("top_sql_by_gets") or [],
                   keys=["SQL Id", "Buffer Gets", "Executions"],
                   max_rows=8)
    _table_to_text("Top SQL by physical reads", parsed.get("top_sql_by_reads") or [],
                   keys=["SQL Id", "Physical Reads", "Executions"],
                   max_rows=8)
    _table_to_text("Top SQL by executions", parsed.get("top_sql_by_executions") or [],
                   keys=["SQL Id", "Executions", "Rows Processed"],
                   max_rows=8)
    _table_to_text("Top SQL by parse calls", parsed.get("top_sql_by_parse_calls") or [],
                   keys=["SQL Id", "Parse Calls", "Executions"],
                   max_rows=8)
    _table_to_text("Instance activity (key stats)", parsed.get("instance_activity") or [],
                   max_rows=20)
    _table_to_text("Instance activity (full)", parsed.get("instance_activity_full") or [],
                   max_rows=20)
    _table_to_text("Instance activity (absolute)", parsed.get("instance_activity_absolute") or [],
                   max_rows=20)
    _table_to_text("IO by file type", parsed.get("io_stats") or [],
                   max_rows=10)
    _table_to_text("Tablespace IO", parsed.get("tablespace_io") or [],
                   max_rows=10)
    _table_to_text("IO profile", parsed.get("io_profile") or [],
                   max_rows=10)
    _table_to_text("Resource limits", parsed.get("resource_limits") or [],
                   max_rows=15)
    _table_to_text("Undo segment summary", parsed.get("undo_segment_summary") or [],
                   max_rows=10)
    _table_to_text("Undo tablespace", parsed.get("undo_tablespace") or [],
                   max_rows=10)
    _table_to_text("Recent undostat", parsed.get("undostat") or [],
                   max_rows=10)
    _table_to_text("Top segments by logical reads",
                   parsed.get("segments_logical_reads") or [],
                   keys=["Owner", "Tablespace", "Object Name", "Obj. Type",
                         "Logical Reads"],
                   max_rows=8)
    _table_to_text("Top segments by physical reads",
                   parsed.get("segments_physical_reads") or [],
                   keys=["Owner", "Tablespace", "Object Name", "Obj. Type",
                         "Physical Reads"],
                   max_rows=8)
    _table_to_text("Top segments by table scans",
                   parsed.get("segments_table_scans") or [],
                   keys=["Owner", "Tablespace", "Object Name", "Obj. Type",
                         "Table Scans"],
                   max_rows=8)
    _table_to_text("Top segments by row lock waits",
                   parsed.get("segments_row_lock_waits") or [],
                   keys=["Owner", "Tablespace", "Object Name", "Obj. Type",
                         "Row Lock Waits"],
                   max_rows=8)
    _table_to_text("Top segments by buffer busy waits",
                   parsed.get("segments_buffer_busy_waits") or [],
                   keys=["Owner", "Tablespace", "Object Name", "Obj. Type",
                         "Buffer Busy Waits"],
                   max_rows=8)
    _table_to_text("Buffer wait stats", parsed.get("buffer_wait") or [],
                   max_rows=10)
    _table_to_text("Dictionary cache", parsed.get("dictionary_cache") or [],
                   max_rows=12)
    _table_to_text("Library cache", parsed.get("library_cache") or [],
                   max_rows=12)
    _table_to_text("Service statistics", parsed.get("service_stats") or [],
                   max_rows=10)
    _table_to_text("Service wait class", parsed.get("service_wait_class") or [],
                   max_rows=10)
    _table_to_text("Parameters (this container)",
                   parsed.get("parameters") or [],
                   keys=["Parameter Name", "Value", "Is Default"],
                   max_rows=40)
    _table_to_text("Foreground wait events", parsed.get("fg_wait_events") or [],
                   max_rows=15)
    _table_to_text("ASH top sessions", parsed.get("ash_top_sessions") or [],
                   max_rows=8)
    _table_to_text("ASH top SQL with events", parsed.get("ash_top_sql_events") or [],
                   max_rows=8)
    _table_to_text("ASH top DB objects", parsed.get("ash_top_objects") or [],
                   max_rows=8)
    _table_to_text("ASH top PL/SQL", parsed.get("ash_top_plsql") or [],
                   max_rows=8)
    _table_to_text("ASH top events", parsed.get("ash_top_events") or [],
                   max_rows=8)
    _table_to_text("ASH activity over time", parsed.get("ash_activity_over_time") or [],
                   max_rows=15)
    if parsed.get("addm"):
        addm = parsed["addm"]
        if len(addm) > 6000:
            addm = addm[:6000] + "\n…(truncated)"
        parts.append("\n# ADDM findings\n" + addm)

    text = "\n".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…(truncated)"
    return text


def _awr_build_prompt(parsed: dict[str, Any], focus: str = "balanced") -> str:
    """Build the user prompt for the LLM."""
    sec = _awr_section_to_text(parsed)
    focus_guides = {
        "balanced":
            "Cover all areas: wait events, top SQL, memory, IO, configuration, "
            "and RAC/PDB as applicable.",
        "wait_events":
            "Focus PRIMARILY on the wait-event breakdown and I/O subsystem. "
            "For each significant wait, identify the cause, evidence in the "
            "report, and concrete remediation (SQL tuning, index changes, "
            "tablespace rebalance, parameter changes).",
        "sql":
            "Focus PRIMARILY on the top SQL section. For each SQL, suggest "
            "execution-plan improvements: missing indexes, better access "
            "paths, bind-variable peeking, plan stability (SQL Plan "
            "Baselines / Profiles), and rewrite opportunities.",
        "memory":
            "Focus PRIMARILY on SGA/PGA/buffer cache sizing, library cache, "
            "dictionary cache, and memory-related waits.",
        "rac":
            "Focus PRIMARILY on Global Cache (gc) waits, interconnect, "
            "block shipping, and instance balance. Skip single-instance "
            "optimisations.",
        "storage":
            "Focus PRIMARILY on I/O distribution across tablespaces/files, "
            "tablespace hot-spots, and disk-side bottlenecks.",
    }
    guide = focus_guides.get(focus, focus_guides["balanced"])

    return (
        "You are a senior Oracle DBA reviewing an AWR (Automatic Workload "
        "Repository) report.  Return ONLY valid JSON (no prose, no fences).\n"
        "Output schema:\n"
        "{\n"
        '  "summary": "<= 8 sentences plain English, top issues first>",\n'
        '  "severity_counts": {"critical": N, "high": N, "medium": N, "low": N},\n'
        '  "health_score": <int 0-100, 100=perfect>,\n'
        '  "findings": [\n'
        "    {\n"
        '      "severity": "critical|high|medium|low",\n'
        '      "area": "<wait|sql|memory|io|configuration|rac|storage|concurrency|undo|cache|parameter>",\n'
        '      "title": "<short title>",\n'
        '      "detail": "<3-6 sentences explaining the problem with actual numbers>",\n'
        '      "evidence": "<short quoted stat from the report>",\n'
        '      "root_cause": "<one paragraph technical WHY>",\n'
        '      "impact": "<user-facing effect: latency/throughput/errors>",\n'
        '      "recommendations": [\n'
        '        {"action": "<step>", "sql_or_command": "<exact SQL or param>", "effort": "low|medium|high", "expected_benefit": "<quantified>"}],\n'
        '      "refs": ["<sql_id or param or segment>", ...]\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "\n"
        "RULES:\n"
        f"- Focus: {guide}\n"
        "- Cite real numbers from the report (%, sec, MB, executions).\n"
        "- Every finding MUST have: severity, area, title, detail, evidence, root_cause, impact, >=1 recommendation, refs.\n"
        "- Recommendations MUST include actual SQL/parameter changes. "
        "Mark effort (low/medium/high) and expected benefit.\n"
        "- Cover: waits, top SQL, memory, IO, undo, cache, configuration. "
        "Skip empty sections.\n"
        "- Health score: start at 100, subtract critical*25 + high*12 + medium*5 + low*2, clamp [0,100].\n"
        "- Up to 15 findings; order by severity then impact.\n"
        "- Do NOT invent data.\n"
        "- Output ONLY the JSON object.  No markdown, no commentary, no ``` fences.\n"
        "\n"
        "DATA:\n"
        f"{sec}\n"
    )


def _awr_extract_json(text: str) -> dict[str, Any] | None:
    """LLMs sometimes wrap JSON in fences or preamble.  Find the first
    well-formed JSON object in the text and parse it.  Returns None on
    failure.  Never raises.
    """
    if not text:
        return None
    # Strip markdown fences.
    text = _re_awr.sub(r"^\s*```(?:json)?\s*", "", text.strip(), flags=_re_awr.IGNORECASE)
    text = _re_awr.sub(r"```\s*$", "", text.strip())
    # Try direct parse.
    try:
        return json.loads(text)
    except Exception:
        pass
    # Find the first balanced { ... } block.
    start = text.find("{")
    while start >= 0:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if esc:
                esc = False
                continue
            if ch == "\\":
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start:i + 1]
                    try:
                        return json.loads(candidate)
                    except Exception:
                        break
        start = text.find("{", start + 1)
    return None


@app.get("/awr", response_class=HTMLResponse)
def awr_page(request: Request) -> HTMLResponse:
    """AWR auto-analyzer page (single page, JS does all the work)."""
    return templates.TemplateResponse("awr_analyzer.html", {
        "request": request,
    })


@app.get("/api/awr/models")
def api_awr_models() -> _JsonResp:
    """Re-use the chatbot model list for the analyzer dropdown."""
    models = _ai_list_ollama_models()
    # Pick a smart default: prefer the AWR-specific env var, then look for a
    # coder/instruct model in the installed list, else fall back to whatever
    # the chat endpoint uses.
    awr_default = os.environ.get("AWR_MODEL")
    if not awr_default:
        preferred = ["qwen2.5-coder", "deepseek-coder", "qwen2.5", "qwen3"]
        for p in preferred:
            for m in models:
                if p in (m.get("name") or "").lower():
                    awr_default = m["name"]
                    break
            if awr_default:
                break
    if not awr_default:
        awr_default = _AI_DEFAULT_MODEL
    return _JsonResp({
        "models": models,
        "default": awr_default,
    })


@app.post("/api/awr/parse")
async def api_awr_parse(file: UploadFile = File(...)) -> _JsonResp:
    """Accept an uploaded AWR HTML report and return a parsed dict.
    The full text is also echoed back as `raw_excerpt` (first 4000 chars)
    so the UI can show what was parsed.
    """
    # Sanity: must look like HTML.
    raw = await file.read()
    if len(raw) > 50 * 1024 * 1024:
        return _JsonResp({"error": "file too large (max 50 MB)"}, status_code=413)
    if not raw:
        return _JsonResp({"error": "empty file"}, status_code=400)
    # Looser sniff: AWR files start with "<html" or "<!doctype html>" and
    # contain "AWR" or "WORKLOAD REPOSITORY" somewhere.  We do NOT enforce
    # the keyword to keep behaviour friendly, but we do verify it's HTML.
    head = raw[:4096].lower()
    if b"<html" not in head and b"<!doctype" not in head:
        return _JsonResp({
            "error": "file does not look like HTML (no <html> / <!doctype> tag in first 4 KB)"
        }, status_code=400)
    try:
        text = raw.decode("utf-8", errors="ignore")
    except Exception:
        return _JsonResp({"error": "could not decode file as UTF-8"}, status_code=400)
    try:
        parsed = _awr_parse_report(text)
    except Exception as e:
        return _JsonResp({"error": f"parser crashed: {e}"}, status_code=500)
    return _JsonResp({
        "ok": True,
        "filename": file.filename,
        "size_bytes": len(raw),
        "parsed": parsed,
        "raw_excerpt": text[:4000],
    })


@app.post("/api/awr/analyze")
def api_awr_analyze(payload: dict[str, Any] = Body(...)) -> _JsonResp:
    """Run the LLM over a previously-parsed AWR dict."""
    parsed = payload.get("parsed") or {}
    # Resolve model: explicit > AWR env > coder-family lookup > chat default.
    model = (payload.get("model") or "").strip()
    if not model:
        model = os.environ.get("AWR_MODEL") or ""
    if not model:
        preferred = ["qwen2.5-coder", "deepseek-coder", "qwen2.5", "qwen3"]
        try:
            for p in preferred:
                for m in _ai_list_ollama_models():
                    if p in (m.get("name") or "").lower():
                        model = m["name"]
                        break
                if model:
                    break
        except Exception:
            pass
    if not model:
        model = _AI_DEFAULT_MODEL
    focus = (payload.get("focus") or "balanced").strip().lower()
    if not parsed or not isinstance(parsed, dict):
        return _JsonResp({"error": "missing or invalid 'parsed' payload"}, status_code=400)
    prompt = _awr_build_prompt(parsed, focus=focus)
    started = time.time()
    # Use a generous num_predict: detailed AWR analysis with 8+ findings can run
    # 4000-8000 tokens. Default 4096 truncates llama3 mid-findings.
    try:
        raw = _ai_call_ollama(
            prompt, model=model, timeout=300, num_ctx=16384, num_predict=8000,
        )
    except Exception as e:
        return _JsonResp({"error": f"Ollama call failed: {e}", "model": model}, status_code=502)
    elapsed_ms = int((time.time() - started) * 1000)
    data = _awr_extract_json(raw) or {}
    if not data:
        # The model didn't return JSON.  Return the raw text under summary
        # so the UI can still display it, and signal an error in error.
        return _JsonResp({
            "ok": False,
            "model": model,
            "elapsed_ms": elapsed_ms,
            "raw_response": raw,
            "summary": raw[:4000] if raw else "(empty)",
            "severity_counts": {},
            "health_score": None,
            "findings": [],
            "error": "model did not return JSON; raw text shown in 'summary'",
        })
    # Normalise: ensure severity_counts + findings exist.
    data.setdefault("summary", "")
    data.setdefault("severity_counts", {})
    data.setdefault("findings", [])
    # Compute health_score server-side if missing (don't rely on LLM math).
    if data.get("health_score") is None:
        sc = data.get("severity_counts") or {}
        try:
            crit = int(sc.get("critical", 0))
            high = int(sc.get("high", 0))
            med = int(sc.get("medium", 0))
            low = int(sc.get("low", 0))
        except (TypeError, ValueError):
            crit = high = med = low = 0
        score = 100 - crit * 25 - high * 12 - med * 5 - low * 2
        data["health_score"] = max(0, min(100, score))
    data["model"] = model
    data["elapsed_ms"] = elapsed_ms
    data["ok"] = True
    return _JsonResp(data)


# ---------------------------------------------------------------------------
# Blocking sessions page (Carlos Sierra cscripts style).
#
# Endpoints:
#   GET  /blocking                                – page
#   GET  /api/blocking/snapshot                   – current blockers + waiters
#   GET  /api/blocking/by_dim/{dim}               – top blockers grouped by
#                                                    state | machine | module |
#                                                    sid | sql_id | event
#   GET  /api/blocking/tree                       – blocker → waiter hierarchy
#   POST /api/blocking/kill/{sid}/{serial}        – ALTER SYSTEM KILL SESSION
# ---------------------------------------------------------------------------
@app.get("/blocking", response_class=HTMLResponse)
def blocking_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    cid = _normalize_id(container)
    return templates.TemplateResponse("blocking.html", {
        "request": request,
        "container": cid,
        "containers": _list_containers(),
    })


def _blocking_sql_snapshot() -> str:
    """Master snapshot: every session that is a final-blocker plus every waiter
    below it. Returns one row per (blocker, waiter) chain. The blocker is
    itself a session (final_blocking_session IS NULL but has waiters).
    """
    return """
        WITH blockers AS (
            SELECT /*+ MATERIALIZE */ s.sid, s.serial#, s.inst_id,
                   s.username, s.osuser, s.machine, s.program,
                   s.module, s.action, s.status,
                   s.sql_id, s.prev_sql_id,
                   s.event, s.wait_class, s.state,
                   s.seconds_in_wait, s.logon_time,
                   s.blocking_instance, s.blocking_session,
                   s.final_blocking_session,
                   s.final_blocking_instance
              FROM gv$session s
             WHERE (s.final_blocking_session IS NULL
                    AND EXISTS (
                        SELECT 1 FROM gv$session w
                         WHERE w.final_blocking_session = s.sid
                           AND w.final_blocking_instance = NVL(s.blocking_instance, w.inst_id)
                    ))
                OR s.final_blocking_session IS NOT NULL
        )
        SELECT b.sid                                AS blocker_sid,
               b.serial#                            AS blocker_serial,
               b.inst_id                            AS blocker_inst,
               b.username                           AS blocker_user,
               b.osuser                             AS blocker_osuser,
               b.machine                            AS blocker_machine,
               b.program                            AS blocker_program,
               b.module                             AS blocker_module,
               b.action                             AS blocker_action,
               b.status                             AS blocker_status,
               b.sql_id                             AS blocker_sql_id,
               b.event                              AS blocker_event,
               b.wait_class                         AS blocker_wait_class,
               b.state                              AS blocker_state,
               b.seconds_in_wait                    AS blocker_secs_in_wait,
               w.sid                                AS waiter_sid,
               w.serial#                            AS waiter_serial,
               w.inst_id                            AS waiter_inst,
               w.username                           AS waiter_user,
               w.osuser                             AS waiter_osuser,
               w.machine                            AS waiter_machine,
               w.program                            AS waiter_program,
               w.module                             AS waiter_module,
               w.action                             AS waiter_action,
               w.status                             AS waiter_status,
               w.sql_id                             AS waiter_sql_id,
               w.event                              AS waiter_event,
               w.wait_class                         AS waiter_wait_class,
               w.state                              AS waiter_state,
               w.seconds_in_wait                    AS waiter_secs_in_wait,
               CASE
                 WHEN w.blocking_session IS NULL THEN 0
                 WHEN w.final_blocking_session = w.blocking_session THEN 1
                 ELSE 2
               END                                  AS chain_depth
         FROM blockers b
         JOIN gv$session w
           ON w.final_blocking_session = b.sid
          AND w.final_blocking_instance = NVL(b.blocking_instance, w.inst_id)
         ORDER BY
              b.sid,
              chain_depth,
              w.seconds_in_wait DESC
         FETCH FIRST 500 ROWS ONLY
    """


@app.get("/api/blocking/snapshot")
def api_blocking_snapshot(container: Optional[str] = Query(default=None)) -> _JsonResp:
    cid = _normalize_id(container)
    started = time.time()
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.arraysize = 500
                cur.execute(_blocking_sql_snapshot())
                cols = [d[0].lower() for d in cur.description]
                rows = [_json_row(dict(zip(cols, r))) for r in cur.fetchall()]
        return _JsonResp({
            "rows": rows, "columns": cols,
            "elapsed_ms": int((time.time() - started) * 1000),
        })
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "rows": [], "columns": []})


def _blocking_sql_by_dim(dim: str) -> str:
    """Top blockers grouped by `dim` — used by both chart and table.

    `dim` ∈ {state, machine, module, sid, sql_id, event, wait_class}
    """
    # State has a CASE that maps ON CPU / WAITING / INACTIVE / UNKNOWN
    if dim == "state":
        expr = ("CASE s.state "
                "WHEN 'ON CPU' THEN 'ACTIVE ON CPU' "
                "WHEN 'WAITING' THEN 'ACTIVE WAITING' "
                "ELSE s.state END")
        col = "blocker_state_label"
    elif dim == "sid":
        expr = "s.sid"
        col = "blocker_sid"
    else:
        # map dim -> gv$session column
        col_map = {
            "machine": "s.machine",
            "module":  "s.module",
            "sql_id":  "s.sql_id",
            "event":   "s.event || ' [' || s.wait_class || ']'",
            "wait_class": "s.wait_class",
        }
        expr = col_map.get(dim, "s.machine")
        col = "key_value"

    return f"""
        WITH blockers AS (
            SELECT /*+ MATERIALIZE */ s.sid, s.serial#, s.inst_id,
                   s.machine, s.module, s.sql_id,
                   s.event, s.wait_class, s.state,
                   s.blocking_instance, s.blocking_session,
                   s.seconds_in_wait
              FROM gv$session s
             WHERE s.final_blocking_session IS NULL
               AND EXISTS (
                   SELECT 1 FROM gv$session w
                    WHERE w.final_blocking_session = s.sid
                      AND w.final_blocking_instance = NVL(s.blocking_instance, w.inst_id)
               )
        ),
        waiter_counts AS (
           SELECT s.sid AS blocker_sid, COUNT(*) AS waiters
             FROM blockers s
              JOIN gv$session w
               ON w.final_blocking_session = s.sid
              AND w.final_blocking_instance = NVL(s.blocking_instance, w.inst_id)
            GROUP BY s.sid
        )
        SELECT {expr}                              AS {col},
              COUNT(DISTINCT s.sid)               AS blocker_count,
               SUM(NVL(wc.waiters, 0))             AS waiters_blocked,
              ROUND(AVG(s.seconds_in_wait), 1)    AS avg_secs_in_wait,
              MAX(s.seconds_in_wait)              AS max_secs_in_wait,
              MIN(s.sql_id) KEEP (DENSE_RANK FIRST ORDER BY s.sid) AS sample_sql_id
         FROM blockers s
         LEFT JOIN waiter_counts wc ON wc.blocker_sid = s.sid
         GROUP BY {expr}
         ORDER BY waiters_blocked DESC, blocker_count DESC
         FETCH FIRST 30 ROWS ONLY
    """


@app.get("/api/blocking/by_dim/{dim}")
def api_blocking_by_dim(
    dim: str,
    container: Optional[str] = Query(default=None),
) -> _JsonResp:
    cid = _normalize_id(container)
    allowed = {"state", "machine", "module", "sid", "sql_id", "event", "wait_class"}
    if dim not in allowed:
        return _JsonResp({"error": f"dim must be one of {sorted(allowed)}", "rows": [], "columns": []})
    started = time.time()
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.arraysize = 200
                cur.execute(_blocking_sql_by_dim(dim))
                cols = [d[0].lower() for d in cur.description]
                rows = [_json_row(dict(zip(cols, r))) for r in cur.fetchall()]
        return _JsonResp({
            "rows": rows, "columns": cols, "dim": dim,
            "elapsed_ms": int((time.time() - started) * 1000),
        })
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "rows": [], "columns": []})


@app.get("/api/blocking/tree")
def api_blocking_tree(container: Optional[str] = Query(default=None)) -> _JsonResp:
    """Return a tree of blockers → waiters as JSON.

    Output: { "nodes": [{sid, serial, role: "blocker"|"waiter", parent_sid,
       username, machine, sql_id, event, secs_in_wait, sql_text}, …] }
    """
    cid = _normalize_id(container)
    started = time.time()
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT s.sid, s.serial#, s.inst_id,
                           s.username, s.machine, s.program, s.module, s.action,
                           s.status, s.sql_id, s.event, s.wait_class, s.state,
                           s.seconds_in_wait,
                           s.blocking_session, s.final_blocking_session
                      FROM gv$session s
                     WHERE s.final_blocking_session IS NOT NULL
                        OR EXISTS (
                            SELECT 1 FROM gv$session w
                             WHERE w.final_blocking_session = s.sid
                               AND w.final_blocking_instance = NVL(s.blocking_instance, w.inst_id)
                        )
                """)
                cols = [d[0].lower() for d in cur.description]
                sessions = [dict(zip(cols, r)) for r in cur.fetchall()]
                # SQL text for every distinct sql_id
                sql_ids = {s.get("sql_id") for s in sessions if s.get("sql_id")}
                sql_text = {}
                if sql_ids:
                    ids = ",".join("'" + s.replace("'", "''") + "'" for s in sql_ids)
                    cur2 = conn.cursor()
                    cur2.execute(f"""
                        SELECT sql_id,
                               DBMS_LOB.SUBSTR(sql_fulltext, 4000, 1) AS sql_text
                          FROM gv$sql
                         WHERE sql_id IN ({ids})
                    """)
                    for sid, txt in cur2.fetchall():
                        sql_text[sid] = txt
        nodes = []
        for s in sessions:
            role = "waiter" if s.get("final_blocking_session") else "blocker"
            sid = s["sid"]; inst = s.get("inst_id")
            parent = (s.get("final_blocking_session") if role == "waiter" else None)
            nodes.append({
                "sid": sid, "serial": s.get("serial#"),
                "inst": inst, "role": role, "parent_sid": parent,
                "username": s.get("username"),
                "machine": s.get("machine"),
                "program": s.get("program"),
                "module": s.get("module"),
                "action": s.get("action"),
                "status": s.get("status"),
                "sql_id": s.get("sql_id"),
                "sql_text": sql_text.get(s.get("sql_id")),
                "event": s.get("event"),
                "wait_class": s.get("wait_class"),
                "state": s.get("state"),
                "secs_in_wait": s.get("seconds_in_wait"),
            })
        return _JsonResp({
            "nodes": nodes,
            "elapsed_ms": int((time.time() - started) * 1000),
        })
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "nodes": []})


@app.post("/api/blocking/kill/{sid}/{serial}")
def api_blocking_kill(
    sid: int, serial: int,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> _JsonResp:
    """Issue `ALTER SYSTEM KILL SESSION '<sid>,<serial>' IMMEDIATE;`.

    The session must currently be a waiter or blocker (per the snapshot).
    """
    cid = _normalize_id(payload.get("container") if payload else None)
    immediate = bool(payload.get("immediate", True)) if payload else True
    sql = f"ALTER SYSTEM KILL SESSION '{sid},{serial}'"
    if immediate:
        sql += " IMMEDIATE"
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
        return _JsonResp({"ok": True, "sql": sql})
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "stage": "execute", "sql": sql})


# ---------- Locks (cs_locks / cs_locks_mon / cs_wait_chains equivalents) ----------

@app.get("/api/blocking/locks")
def api_blocking_locks(container: Optional[str] = Query(default=None)) -> _JsonResp:
    """Locks summary & details — mirrors `cs_locks.sql` / `locks.sql`.

    Joins gv$lock + gv$session + gv$locked_object + all_objects + dba_objects to
    surface per-lock: holder + waiter, type/mode, object, sql, wait event, age.
    Only returns rows where something is actually locked (lmode > 0 or
    request > 0) and a session is attached.
    """
    cid = _normalize_id(container)
    started = time.time()
    # cs_locks.sql / cs_locks_internal.sql — first section ("TX/TM Locks Summary")
    # Self-joins gv$lock to identify blocker<->blockee pairs where one session
    # holds the lock (block=1) and the other is waiting (request>0) on the same
    # id1/id2. Joined to gv$session for both sides, gv$locked_object and
    # cdb_objects to resolve the row being contended.
    sql = """
        SELECT blocker_lock.sid||','||blocker_session.serial#||',@'||blocker_session.inst_id AS blocker,
               blocker_session.username                                            AS blocker_user,
               blocker_lock.type                                                   AS type,
               blocker_lock.lmode||':'||CASE blocker_lock.lmode
                   WHEN 0 THEN 'none'   WHEN 1 THEN 'null (NULL)'
                   WHEN 2 THEN 'row-S (SS)'  WHEN 3 THEN 'row-X (SX)'
                   WHEN 4 THEN 'share (S)'   WHEN 5 THEN 'S/Row-X (SSX)'
                   WHEN 6 THEN 'exclusive (X)' END                             AS lmode,
               blockee_lock.sid||','||blockee_session.serial#||',@'||blockee_session.inst_id AS blockee,
               blockee_session.username                                            AS blockee_user,
               blockee_lock.request||':'||CASE blockee_lock.request
                   WHEN 0 THEN 'none'   WHEN 1 THEN 'null (NULL)'
                   WHEN 2 THEN 'row-S (SS)'  WHEN 3 THEN 'row-X (SX)'
                   WHEN 4 THEN 'share (S)'   WHEN 5 THEN 'S/Row-X (SSX)'
                   WHEN 6 THEN 'exclusive (X)' END                             AS request,
               blockee_session.seconds_in_wait                                     AS seconds_in_wait,
               blockee_session.status                                             AS status,
               blockee_session.event                                              AS event,
               blockee_session.sql_id                                             AS sql_id,
               cdb_objects.object_type||' '||cdb_objects.owner||'.'||cdb_objects.object_name AS object_name,
               CASE blocker_session.type WHEN 'USER'
                    THEN 'ALTER SYSTEM DISCONNECT SESSION '''||blocker_lock.sid||','||blocker_session.serial#||',@'||blocker_lock.inst_id||''' IMMEDIATE;'
                    ELSE NULL END                                                  AS disconnect_cmd
          FROM gv$lock blocker_lock,
               gv$lock blockee_lock,
               gv$session blocker_session,
               gv$session blockee_session,
               gv$locked_object locked_object,
               cdb_objects
         WHERE blocker_lock.block = 1
           AND blockee_lock.id1 = blocker_lock.id1
           AND blockee_lock.id2 = blocker_lock.id2
           AND blockee_lock.request > 0
           AND blocker_session.sid = blocker_lock.sid
           AND blocker_session.inst_id = blocker_lock.inst_id
           AND blockee_session.sid = blockee_lock.sid
           AND blockee_session.inst_id = blockee_lock.inst_id
           AND blockee_session.blocking_session_status = 'VALID'
           AND blocker_session.sid IN (blockee_session.blocking_session, blockee_session.final_blocking_session)
           AND locked_object.session_id = blockee_session.sid
           AND locked_object.inst_id = blockee_lock.inst_id
           AND cdb_objects.object_id = locked_object.object_id
           AND cdb_objects.con_id = locked_object.con_id
         ORDER BY
           blockee_session.seconds_in_wait DESC,
           blocker_session.seconds_in_wait DESC
    """
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0].lower() for d in cur.description]
                rows = [_json_row(dict(zip(cols, r))) for r in cur.fetchall()]
        # cs_locks header text
        cs_current_time = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        summary_header = f"TX/TM Locks Summary (gv$lock) as of {cs_current_time}."
        return _JsonResp({
            "rows": rows,
            "header": summary_header,
            "section": "summary",
            "elapsed_ms": int((time.time() - started) * 1000),
        })
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "rows": []})


@app.get("/api/blocking/locks_mon")
def api_blocking_locks_mon(
    container: Optional[str] = Query(default=None),
    sleep_seconds: int = Query(default=5),
    iterations: int = Query(default=3),
) -> _JsonResp:
    """Locks monitor — mirrors `cs_locks_mon.sql`.

    cs_locks_mon wraps cs_locks_internal.sql in a loop:
      sleep N seconds × M iterations, collecting each sample.

    We mirror this by collecting M snapshots back-to-back, returning each
    sample's TX/TM summary + root blocker / blockee counts. The summary
    query inside each sample is the cs_locks summary (block=1 join).
    """
    cid = _normalize_id(container)
    started = time.time()
    sleep_seconds = max(1, min(60, int(sleep_seconds)))
    iterations = max(1, min(20, int(iterations)))

    summary_sql = """
        SELECT COUNT(DISTINCT blocker_lock.sid||','||blocker_lock.inst_id) AS root_blockers,
               COUNT(DISTINCT blockee_lock.sid||','||blockee_lock.inst_id) AS blockees
          FROM gv$lock blocker_lock,
               gv$lock blockee_lock,
               gv$session blockee_session
         WHERE blocker_lock.block = 1
           AND blockee_lock.id1 = blocker_lock.id1
           AND blockee_lock.id2 = blocker_lock.id2
           AND blockee_lock.request > 0
           AND blockee_session.sid = blockee_lock.sid
           AND blockee_session.inst_id = blockee_lock.inst_id
           AND blockee_session.blocking_session_status = 'VALID'
           AND blocker_lock.sid IN (blockee_session.blocking_session, blockee_session.final_blocking_session)
    """
    detail_sql = """
        SELECT blocker_lock.sid||','||blocker_session.serial#||',@'||blocker_session.inst_id AS blocker,
               blockee_lock.sid||','||blockee_session.serial#||',@'||blockee_session.inst_id AS blockee,
               blocker_lock.type    AS type,
               blocker_lock.lmode   AS lmode,
               blockee_lock.request AS request,
               blockee_session.seconds_in_wait AS seconds_in_wait,
               cdb_objects.owner||'.'||cdb_objects.object_name AS object_name
          FROM gv$lock blocker_lock,
               gv$lock blockee_lock,
               gv$session blocker_session,
               gv$session blockee_session,
               gv$locked_object locked_object,
               cdb_objects
         WHERE blocker_lock.block = 1
           AND blockee_lock.id1 = blocker_lock.id1
           AND blockee_lock.id2 = blocker_lock.id2
           AND blockee_lock.request > 0
           AND blocker_session.sid = blocker_lock.sid
           AND blocker_session.inst_id = blocker_lock.inst_id
           AND blockee_session.sid = blockee_lock.sid
           AND blockee_session.inst_id = blockee_lock.inst_id
           AND blockee_session.blocking_session_status = 'VALID'
           AND blocker_session.sid IN (blockee_session.blocking_session, blockee_session.final_blocking_session)
           AND locked_object.session_id = blockee_session.sid
           AND locked_object.inst_id = blockee_lock.inst_id
           AND cdb_objects.object_id = locked_object.object_id
           AND cdb_objects.con_id = locked_object.con_id
         ORDER BY blockee_session.seconds_in_wait DESC
    """
    try:
        samples = []
        for i in range(1, iterations + 1):
            sample_time = dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            with _connect(cid) as conn:
                with conn.cursor() as cur:
                    cur.execute(summary_sql)
                    sum_cols = [d[0].lower() for d in cur.description]
                    sum_row = cur.fetchone() or (0, 0)
                    counts = dict(zip(sum_cols, sum_row))
                    cur.execute(detail_sql)
                    dcols = [d[0].lower() for d in cur.description]
                    drows = [_json_row(dict(zip(dcols, r))) for r in cur.fetchall()]
            samples.append({
                "sample_no": i,
                "sample_time": sample_time,
                "root_blockers": int(counts.get("root_blockers") or 0),
                "blockees": int(counts.get("blockees") or 0),
                "summary": drows,
            })
            if i < iterations:
                time.sleep(sleep_seconds)

        return _JsonResp({
            "samples": samples,
            "sleep_seconds": sleep_seconds,
            "iterations": iterations,
            "header": f"SLEEP_SECS: {sleep_seconds} · ITERATIONS: {iterations}",
            "elapsed_ms": int((time.time() - started) * 1000),
        })
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "samples": []})


@app.get("/api/blocking/wait_chains")
def api_blocking_wait_chains(container: Optional[str] = Query(default=None)) -> _JsonResp:
    """Wait chains — mirrors `cs_wait_chains.sql`.

    Carlos Sierra's reference uses `v$wait_chains` (not gv$session). The
    structure is:
      * `sessions_in_tree` materializes every non-cycle, in-wait chain row
        with `v$containers` join for PDB name and a derived `root_blocker`
        flag that flips TRUE when this SID is the blocker of someone else
        in the same chain.
      * `sessions` does `CONNECT BY blocker_sid = PRIOR sid AND
        blocker_sess_serial# = PRIOR sess_serial#` starting from root
        blockers, ordering siblings by `in_wait_secs DESC`.
      * Output is a 414-char-wide bordered text table:
        SID,SERIAL# | MACHINE | SECS | WAIT EVENT | OBJECT | PDB | CHAIN SIGNATURE

    NOTE: 23ai Free's v$wait_chains surfaces the waiter but the root
    blocker is identified via gv$session.final_blocking_session. We union
    the blocker into the walk so cs_wait_chains renders correctly even when
    the blocker itself is on CPU and does not appear in v$wait_chains.
    """
    cid = _normalize_id(container)
    started = time.time()
    sql = """
        WITH blockers AS (
            SELECT DISTINCT final_blocking_session AS sid,
                   final_blocking_session_status AS blocker_is_valid,
                   final_blocking_session AS blocker_sid,
                   0 AS blocker_sess_serial#,
                   con_id
              FROM gv$session
             WHERE final_blocking_session_status = 'VALID'
        ),
        chain_sids AS (
            SELECT sid, sess_serial#, con_id,
                   blocker_is_valid, blocker_sid, blocker_sess_serial#,
                   chain_id, in_wait_secs, wait_event_text, chain_signature,
                   row_wait_obj#
              FROM v$wait_chains
             WHERE chain_is_cycle = 'FALSE'
               AND chain_signature <> '<not in a wait>'
            UNION
            SELECT sid, 0 AS sess_serial#, con_id,
                   blocker_is_valid, blocker_sid, blocker_sess_serial#,
                   0 AS chain_id, 0 AS in_wait_secs, NULL AS wait_event_text,
                   '<not in a wait>' AS chain_signature, -1 AS row_wait_obj#
              FROM blockers
        ),
        sessions_in_tree AS (
            SELECT /*+ MATERIALIZE NO_MERGE */
                   cs.sid, cs.sess_serial#,
                   s.machine,
                   cs.blocker_is_valid,
                   cs.blocker_sid,
                   cs.blocker_sess_serial#,
                   cs.in_wait_secs,
                   cs.wait_event_text,
                   cs.con_id,
                   c.name AS pdb_name,
                   cs.row_wait_obj#,
                   cs.chain_signature,
                   CASE WHEN (SELECT COUNT(*)
                                FROM v$wait_chains b
                               WHERE cs.blocker_is_valid = 'FALSE'
                                 AND b.chain_is_cycle = 'FALSE'
                                 AND b.chain_signature <> '<not in a wait>'
                                 AND b.blocker_is_valid = 'TRUE'
                                 AND b.blocker_sid = cs.sid
                                 AND b.con_id = cs.con_id
                                 AND b.chain_signature = cs.chain_signature) > 0
                        THEN 'TRUE' ELSE 'FALSE' END AS root_blocker
              FROM chain_sids cs
              LEFT JOIN v$session s
                     ON s.sid = cs.sid AND s.serial# = NVL(cs.sess_serial#, s.serial#)
              LEFT JOIN v$containers c
                     ON c.con_id = cs.con_id
             WHERE cs.sid IS NOT NULL
        ),
        sessions AS (
            SELECT '| '||
                   RPAD(LPAD(' ', 2 * (LEVEL - 1), ' ')||t.sid||','||t.sess_serial#, 25, ' ')||' | '||
                   RPAD(LPAD(' ', 2 * (LEVEL - 1), ' ')||NVL(t.machine, ' '), 64, ' ')||' | '||
                   LPAD(NVL(TO_CHAR(t.in_wait_secs), ' '), 5, ' ')||' | '||
                   RPAD(NVL(t.wait_event_text, ' '), 35, ' ')||' | '||
                   RPAD(CASE WHEN t.row_wait_obj# IS NOT NULL AND t.row_wait_obj# > 0 THEN
                       NVL((SELECT o.object_name FROM cdb_objects o
                             WHERE o.con_id = t.con_id AND o.object_id = t.row_wait_obj#),
                           'obj#'||t.row_wait_obj#)
                       ||'('||t.row_wait_obj#||')'
                       ELSE ' ' END, 35, ' ')||' | '||
                   RPAD(NVL(t.pdb_name, ' '), 30, ' ')||' | '||
                   RPAD(NVL(t.chain_signature, ' '), 200, ' ')||' |' AS line
              FROM sessions_in_tree t
             WHERE 'TRUE' IN (t.blocker_is_valid, t.root_blocker)
             START WITH t.root_blocker = 'TRUE'
             CONNECT BY PRIOR t.sid = t.blocker_sid
                    AND PRIOR t.sess_serial# = t.blocker_sess_serial#
             ORDER SIBLINGS BY NVL(t.in_wait_secs, 0) DESC
        )
        SELECT '+'||RPAD('-', 414, '-')||'+' AS line FROM DUAL
        UNION ALL
        SELECT '| '||RPAD('SID,SERIAL#', 25, ' ')||' | '||
               RPAD('MACHINE', 64, ' ')||' | '||
               LPAD('SECS', 5, ' ')||' | '||
               RPAD('WAIT EVENT', 35, ' ')||' | '||
               RPAD('OBJECT', 35, ' ')||' | '||
               RPAD('PDB NAME', 30, ' ')||' | '||
               RPAD('CHAIN SIGNATURE', 200, ' ')||' |' AS line FROM DUAL
        UNION ALL
        SELECT '+'||RPAD('-', 414, '-')||'+' AS line FROM DUAL
        UNION ALL
        SELECT line FROM sessions
        UNION ALL
        SELECT '+'||RPAD('-', 414, '-')||'+' AS line FROM DUAL
    """
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                rows = [r[0] for r in cur.fetchall()]
        chain_count = sum(1 for line in rows if line.startswith("|") and "," in line and not line.startswith("| SID"))
        return _JsonResp({
            "text": ("\n".join(rows)) if rows else "",
            "lines": rows,
            "chain_count": chain_count,
            "header": "Blocked Sessions (v$wait_chains)",
            "elapsed_ms": int((time.time() - started) * 1000),
        })
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "text": "", "lines": []})


# ---------------------------------------------------------------------------
# tunas360 (Mauro Pagano, 2016) — ported to in-memory plan_table snapshots.
# Sections live in `app/tunas360/sections.py`; snapshot helpers in
# `app/tunas360/snapshot.py`.
# ---------------------------------------------------------------------------
from app.tunas360 import sections as _tunas360_sections  # noqa: E402
from app.tunas360 import snapshot as _tunas360_snapshot  # noqa: E402


@app.get("/tunas360", response_class=HTMLResponse)
def tunas360_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Render the dedicated TUNAs360 page (all sections as cards)."""
    cid = _normalize_id(container)
    containers = _list_containers()
    return templates.TemplateResponse("tunas360.html", {
        "request": request,
        "container": cid,
        "containers": containers,
    })


@app.get("/api/tunas360/sections")
def api_tunas360_sections() -> _JsonResp:
    """List all tunas360 sections in catalog order."""
    out = [
        {
            "id": s.id,
            "title": s.title,
            "description": s.description,
            "main_table": s.main_table,
            "columns": s.column_order,
        }
        for s in _tunas360_sections.SECTIONS
    ]
    return _JsonResp({"sections": out})


@app.get("/api/tunas360/snapshot")
def api_tunas360_snapshot(
    container: Optional[str] = Query(default=None),
    sleep_seconds: float = Query(default=1.0),
) -> _JsonResp:
    """Take a fresh START+STOP snapshot into plan_table for the selected container.

    A 'sleep' window is spent between the two samples so deltas are non-zero.
    """
    sleep_seconds = max(0.1, min(30.0, float(sleep_seconds)))
    cid = _normalize_id(container)
    try:
        with _connect(cid) as conn:
            info = _tunas360_snapshot.snapshot(conn, sleep_seconds=sleep_seconds)
        return _JsonResp(info)
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}"})


@app.get("/api/tunas360/run/{section_id}")
def api_tunas360_run(
    section_id: str,
    container: Optional[str] = Query(default=None),
) -> _JsonResp:
    """Run a single tunas360 section against the current plan_table snapshot.

    The user is expected to have clicked 'Sample Now' first; this endpoint
    just renders the section's delta query and returns the rows.
    """
    section = _tunas360_sections.get_section(section_id)
    if section is None:
        return _JsonResp({"error": f"unknown tunas360 section: {section_id}"})
    cid = _normalize_id(container)
    try:
        with _connect(cid) as conn:
            return _JsonResp(_tunas360_sections.run_section(conn, section))
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "header": section.title, "rows": []})


# ---------------------------------------------------------------------------
# Reports page — curated cscripts-master reports (Carlos Sierra)
# ---------------------------------------------------------------------------
# 11 reports in `app/reports/catalog.py`.  Each has an optional list of
# `prompts` (bind variables) the user fills in before running.  The runner
# (`app/reports/runner.py`) wraps the script in a tiny `DEFINE … @@…` 
# shell so SQL*Plus doesn't pause for ACCEPT input.
@app.get("/reports", response_class=HTMLResponse)
def reports_page(
    request: Request,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Render the Reports page (HTML)."""
    from app.reports import REPORTS_CATALOG  # local import keeps boot light
    cid = _normalize_id(container)
    return templates.TemplateResponse("reports.html", {
        "request": request,
        "containers": _list_containers(),
        "container": cid,
        "reports": REPORTS_CATALOG,
    })


@app.get("/api/reports/catalog")
def api_reports_catalog() -> _JsonResp:
    """Return the full catalog so the UI can render without reload."""
    from app.reports import REPORTS_CATALOG
    return _JsonResp({"reports": REPORTS_CATALOG, "total": len(REPORTS_CATALOG)})


@app.post("/api/reports/run")
def api_reports_run(payload: dict[str, Any] = Body(...)) -> _JsonResp:
    """Run one catalog script inside the chosen container.

    Body:
      report_id : catalog id (e.g. "awrrpt", "cs_dbms_stats_age")
      container : container id (defaults to first registered)
      binds     : dict of prompt-name → user value (optional)
      timeout   : seconds (default 600)
    """
    from app.reports import get_report, run_report
    report_id = (payload.get("report_id") or "").strip()
    if not report_id:
        return _JsonResp({"error": "report_id is required"}, status_code=400)
    report = get_report(report_id)
    if not report:
        return _JsonResp({"error": f"unknown report: {report_id}"},
                         status_code=404)
    cid = _normalize_id(payload.get("container") or "")
    container = _ai_resolve_setup_container(cid)
    binds = payload.get("binds") or {}
    if not isinstance(binds, dict):
        binds = {}
    timeout = int(payload.get("timeout") or 600)
    # cscripts scripts (cs_*) need a few common defaults so they don't
    # pause for ACCEPT prompts.  ORACLE_MONITOR is a placeholder reference.
    extra_defaults: dict[str, Any] | None = None
    if report.get("family") == "cscripts":
        extra_defaults = {
            "cs_reference": "ORACLE_MONITOR",
            "cs_default_reference": "ORACLE_MONITOR",
            "cs_file_prefix": "/tmp",
            "cs_file_dir": "/tmp",
            "cs_temp_dir": "/tmp",
            "cs_script_name": report["name"],
            "cs_db_username": container.get("username") or "system",
            "cs_con_name": container.get("service_name") or "FREEPDB1",
        }
    # Some scripts (e.g. scheduler job creation) need SYSDBA privileges.
    as_sysdba = bool(report.get("needs_sysdba") or payload.get("as_sysdba"))
    # Some reports use catalog-specific names (e.g. begin_snap_1) that
    # the script expects as begin_snap; the AWR-diff report needs 
    # inst_num/inst_num2/dbid2 populated from the probe-supplied dbid.
    name_map = report.get("name_map") or {}
    if name_map:
        remapped: dict[str, Any] = {}
        for k, v in binds.items():
            remapped[name_map.get(k, k)] = v
        binds = remapped
    if "dbid" in binds:
        binds.setdefault("inst_num", 1)
        binds.setdefault("inst_num2", 1)
        binds.setdefault("dbid2", binds["dbid"])
    try:
        result = run_report(
            container, report_id, report["name"],
            binds=binds, timeout=timeout,
            extra_defaults=extra_defaults, as_sysdba=as_sysdba,
        )
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "report_id": report_id}, status_code=500)
    result["report_id"] = report_id
    result["title"] = report["title"]
    result["category"] = report["category"]
    return _JsonResp(result)


@app.get("/api/reports/source")
def api_reports_source(report_id: Optional[str] = Query(default=None)) -> _JsonResp:
    """Return the on-disk source of a catalog script for the UI preview."""
    from app.reports import find_script_path, get_report
    rep = get_report(report_id or "")
    if not rep:
        return _JsonResp({"error": "unknown report"}, status_code=404)
    p = find_script_path(report_id)
    if not p:
        return _JsonResp({"error": f"script not found on disk: {rep['name']}.sql"})
    try:
        body = p.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return _JsonResp({"error": f"read failed: {exc}"})
    return _JsonResp({
        "report_id": report_id,
        "name": rep["name"],
        "title": rep["title"],
        "path": str(p),
        "bytes": len(body),
        "body": body,
    })


@app.get("/api/reports/download/{token}")
def api_reports_download(token: str):
    """Stream a captured spool file (AWR/ASH/DBMS_STATS report) for
    download.  Files live in `reports_downloads/` for 1 hour after
    capture, then are reaped lazily."""
    from app.reports.runner import _DOWNLOAD_DIR
    # Defensive: don't allow path traversal.
    if "/" in token or ".." in token or not token:
        raise HTTPException(status_code=400, detail="invalid token")
    fp = _DOWNLOAD_DIR / token
    if not fp.is_file():
        raise HTTPException(status_code=404, detail="download not found")
    # Map .txt -> text/plain, .html -> text/html, .lst -> text/plain
    suffix = fp.suffix.lower()
    media = {
        ".html": "text/html; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".lst": "text/plain; charset=utf-8",
    }.get(suffix, "application/octet-stream")
    return FileResponse(
        fp,
        media_type=media,
        filename=fp.name,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/storage/overview")
def api_storage_overview(container: Optional[str] = Query(default=None)) -> _JsonResp:
    """Tablespace-level total / used / free (MB + GB) and pct_used.

    `mb_total`/`mb_used` come from `dba_tablespace_usage_metrics`;
    `mb_free` is computed from `dba_data_files` + `dba_free_space`.
    """
    cid = _normalize_id(container)
    sql = """
        WITH df AS (
            SELECT tablespace_name,
                   SUM(bytes) AS bytes
              FROM dba_data_files
             GROUP BY tablespace_name
        ),
        fs AS (
            SELECT tablespace_name,
                   SUM(bytes) AS bytes
              FROM dba_free_space
             GROUP BY tablespace_name
        )
        SELECT t.tablespace_name                                        AS tablespace,
               t.status                                                 AS status,
               t.contents                                               AS contents,
               t.bigfile                                                AS bigfile,
               ROUND(NVL(df.bytes,0)/1024/1024, 1)                      AS mb_total,
               ROUND(NVL(df.bytes,0)/1024/1024/1024, 2)                 AS gb_total,
               ROUND(NVL(m.used_space * m.block_size, 0)/1024/1024, 1)  AS mb_used,
               ROUND(NVL(m.used_space * m.block_size, 0)/1024/1024/1024, 2) AS gb_used,
               ROUND(NVL(fs.bytes, 0)/1024/1024, 1)                      AS mb_free,
               ROUND(NVL(fs.bytes, 0)/1024/1024/1024, 2)                 AS gb_free,
               ROUND(m.used_percent, 1)                                  AS pct_used,
               ROUND(NVL(m.tablespace_size * m.block_size, 0) - NVL(m.used_space * m.block_size, 0), 0) AS mb_alloc_used_diff
          FROM dba_tablespaces t
          LEFT JOIN dba_tablespace_usage_metrics m
                 ON m.tablespace_name = t.tablespace_name
          LEFT JOIN df ON df.tablespace_name = t.tablespace_name
          LEFT JOIN fs ON fs.tablespace_name = t.tablespace_name
         ORDER BY gb_total DESC NULLS LAST
    """
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0].lower() for d in cur.description]
                rows = [_json_row(dict(zip(cols, r))) for r in cur.fetchall()]
        return _JsonResp({"rows": rows, "columns": cols})
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "rows": [], "columns": []})


@app.get("/api/storage/datafiles")
def api_storage_datafiles(container: Optional[str] = Query(default=None)) -> _JsonResp:
    """Per-datafile detail: name, tablespace, current size, maxsize, autoextend.

    `maxsize_bytes = 0` means "unlimited" (Oracle stores 0 for MAXSIZE UNLIMITED).
    """
    cid = _normalize_id(container)
    sql = """
        SELECT f.file_name                                              AS file_name,
               f.tablespace_name                                        AS tablespace,
               f.file_id                                                AS file_id,
               ROUND(f.bytes/1024/1024, 1)                              AS mb,
               ROUND(f.bytes/1024/1024/1024, 2)                         AS gb,
               f.autoextensible                                         AS autoextend,
               CASE
                   WHEN f.maxbytes = 0 THEN NULL
                   ELSE ROUND(f.maxbytes/1024/1024, 1)
               END                                                      AS mb_maxsize,
               CASE
                   WHEN f.maxbytes = 0 THEN NULL
                   ELSE ROUND(f.maxbytes/1024/1024/1024, 2)
               END                                                      AS gb_maxsize,
               CASE WHEN f.maxbytes = 0 THEN 0 ELSE 1 END               AS has_maxsize,
               f.increment_by * (SELECT value FROM v$parameter WHERE name = 'db_block_size')
                                                                       AS next_extent_bytes,
               f.status                                                 AS status,
               ROUND(NVL((SELECT SUM(bytes) FROM dba_free_space fs
                            WHERE fs.file_id = f.file_id), 0)/1024/1024, 1) AS mb_free
          FROM dba_data_files f
         ORDER BY f.tablespace_name, f.file_name
    """
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                cols = [d[0].lower() for d in cur.description]
                rows = [_json_row(dict(zip(cols, r))) for r in cur.fetchall()]
        return _JsonResp({"rows": rows, "columns": cols})
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "rows": [], "columns": []})


@app.get("/api/storage/filesystem")
def api_storage_filesystem(container: Optional[str] = Query(default=None)) -> _JsonResp:
    """Filesystem usage for each *distinct* directory that holds datafiles.

    Useful both as a UI panel ("how full is /opt/oracle/oradata?") and as the
    gate for the Add Datafile button (refuses if < `min_fs_free_gb` free).
    """
    cid = _normalize_id(container)
    # Discover datafile directories.
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT DISTINCT
                           REGEXP_SUBSTR(file_name, '^/([^/]+/){1,4}[^/]+/') AS parent_dir
                      FROM dba_data_files
                """)
                dirs = sorted({(r[0] or '/opt/oracle/oradata') for r in cur.fetchall()})
        if not dirs:
            dirs = ["/opt/oracle/oradata"]
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "rows": [], "columns": []})
    rows = _storage_filesystem_df(cid, dirs)
    return _JsonResp({
        "rows": rows,
        "columns": ["path", "size_gb", "used_gb", "avail_gb", "use_pct", "mount"],
        "policy_min_gb": _STORAGE_POLICY.min_fs_free_gb,
    })


def _json_row(d: dict[str, Any]) -> dict[str, Any]:
    """Coerce datetimes (etc.) for JSON serialization."""
    out = {}
    for k, v in d.items():
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


@app.post("/api/storage/add_datafile")
def api_storage_add_datafile(payload: dict[str, Any]) -> _JsonResp:
    """Add a new datafile to a tablespace.

    Payload: `{container, tablespace, file_name, size_mb, autoextend?, maxsize_mb?}`.
    Validation:
      * file_name and tablespace required
      * filesystem hosting `file_name`'s parent dir must have >= policy.min_fs_free_gb free
      * (size_mb / 1024) + existing sum < policy.max_datafile_gb per-file (only enforced when
        tablespace is BIGFILE; for non-bigfile we just check that size_mb/1024 doesn't
        exceed the policy ceiling)
    """
    cid = _normalize_id(payload.get("container"))
    tablespace = (payload.get("tablespace") or "").strip().upper()
    file_name = (payload.get("file_name") or "").strip()
    size_mb = int(payload.get("size_mb") or 0)
    autoextend = bool(payload.get("autoextend"))
    maxsize_mb = payload.get("maxsize_mb")
    if not tablespace or not file_name or size_mb <= 0:
        return _JsonResp({"error": "tablespace, file_name, size_mb are required",
                          "stage": "input"})

    # Pre-check: BIGFILE tablespaces can't accept a second datafile
    # (ORA-32771). Refuse early with a helpful message rather than
    # surfacing the raw Oracle error after FS checks have already passed.
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT bigfile FROM dba_tablespaces WHERE tablespace_name = :t",
                            t=tablespace)
                row = cur.fetchone()
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}", "stage": "bigfile_check"})
    if row and str(row[0]).upper() == "YES":
        return _JsonResp({
            "error": (f"refused: {tablespace} is a BIGFILE tablespace; it can hold only one "
                      f"datafile. Use 'Resize' to grow the existing file instead of 'Add'."),
            "stage": "bigfile_check",
        })

    # FS check: parent directory of file_name.
    parent = file_name.rsplit("/", 1)[0] or "/"
    fs_rows = _storage_filesystem_df(cid, [parent])
    fs = fs_rows[0] if fs_rows else {}
    if "error" in fs:
        return _JsonResp({"error": f"filesystem check failed: {fs['error']}",
                          "stage": "fs_check"})
    if fs.get("avail_gb", 0) < _STORAGE_POLICY.min_fs_free_gb:
        return _JsonResp({
            "error": (f"refused: only {fs.get('avail_gb')} GB free on {parent}, "
                      f"policy requires >= {_STORAGE_POLICY.min_fs_free_gb} GB"),
            "stage": "fs_check",
            "filesystem": fs,
        })

    # Per-file size ceiling.
    if (size_mb / 1024.0) > _STORAGE_POLICY.max_datafile_gb:
        return _JsonResp({
            "error": (f"refused: requested {size_mb / 1024:.2f} GB exceeds policy "
                      f"ceiling of {_STORAGE_POLICY.max_datafile_gb} GB per datafile"),
            "stage": "size_check",
        })

    # Build SQL: ALTER TABLESPACE <ts> ADD DATAFILE '<file>' SIZE <mb>M
    # [AUTOEXTEND ON NEXT <n>M MAXSIZE <m>M]
    sql = f"ALTER TABLESPACE {tablespace} ADD DATAFILE '{file_name}' SIZE {size_mb}M"
    if autoextend:
        # 64MB next, default maxsize = current size * 4 (clamped to policy ceiling)
        default_max = max(size_mb * 4, size_mb)
        if maxsize_mb:
            mb_max = int(maxsize_mb)
        else:
            mb_max = min(default_max, int(_STORAGE_POLICY.max_datafile_gb * 1024))
        sql += f" AUTOEXTEND ON NEXT 64M MAXSIZE {mb_max}M"

    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
        return _JsonResp({"ok": True, "sql": sql, "filesystem": fs})
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "stage": "execute", "sql": sql})


@app.post("/api/storage/resize_datafile")
def api_storage_resize_datafile(payload: dict[str, Any]) -> _JsonResp:
    """Resize an existing datafile (must grow — use shrink via separate tool).

    Payload: `{container, file_name, new_size_mb}`. Validates the resulting
    file size against the policy ceiling (20 GB by default).
    """
    cid = _normalize_id(payload.get("container"))
    file_name = (payload.get("file_name") or "").strip()
    new_size_mb = int(payload.get("new_size_mb") or 0)
    if not file_name or new_size_mb <= 0:
        return _JsonResp({"error": "file_name, new_size_mb required", "stage": "input"})

    # Pull current size + maxsize to validate.
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT bytes, maxbytes, autoextensible
                      FROM dba_data_files
                     WHERE file_name = :fn
                """, fn=file_name)
                row = cur.fetchone()
        if not row:
            return _JsonResp({"error": f"datafile not found: {file_name}",
                              "stage": "lookup"})
        cur_bytes, max_bytes, _ = row
        cur_gb = cur_bytes / 1024 ** 3
        new_gb = new_size_mb / 1024.0
        if max_bytes and new_size_mb * 1024 * 1024 > max_bytes:
            return _JsonResp({
                "error": (f"refused: requested {new_gb:.2f} GB exceeds "
                          f"datafile MAXSIZE {max_bytes/1024**3:.2f} GB"),
                "stage": "maxsize_check",
                "current_gb": round(cur_gb, 2),
                "maxsize_gb": round(max_bytes / 1024 ** 3, 2),
            })
        if cur_gb >= _STORAGE_POLICY.max_datafile_gb:
            return _JsonResp({
                "error": (f"refused: datafile is already at policy ceiling "
                          f"({cur_gb:.2f} GB >= {_STORAGE_POLICY.max_datafile_gb} GB)"),
                "stage": "policy_ceiling",
                "current_gb": round(cur_gb, 2),
            })
        if new_gb > _STORAGE_POLICY.max_datafile_gb:
            return _JsonResp({
                "error": (f"refused: requested {new_gb:.2f} GB exceeds policy "
                          f"ceiling of {_STORAGE_POLICY.max_datafile_gb} GB"),
                "stage": "policy_ceiling",
                "current_gb": round(cur_gb, 2),
            })
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "stage": "lookup"})

    sql = f"ALTER DATABASE DATAFILE '{file_name}' RESIZE {new_size_mb}M"
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
        return _JsonResp({"ok": True, "sql": sql})
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "stage": "execute", "sql": sql})


@app.post("/api/storage/set_autoextend")
def api_storage_set_autoextend(payload: dict[str, Any]) -> _JsonResp:
    """Enable / disable autoextend on a datafile (and optionally set MAXSIZE).

    Payload: `{container, file_name, on (bool), maxsize_mb?}`.
    """
    cid = _normalize_id(payload.get("container"))
    file_name = (payload.get("file_name") or "").strip()
    on = bool(payload.get("on"))
    maxsize_mb = payload.get("maxsize_mb")
    if not file_name:
        return _JsonResp({"error": "file_name required", "stage": "input"})
    if on:
        max_clause = f" MAXSIZE {int(maxsize_mb)}M" if maxsize_mb else ""
        sql = f"ALTER DATABASE DATAFILE '{file_name}' AUTOEXTEND ON NEXT 64M{max_clause}"
    else:
        sql = f"ALTER DATABASE DATAFILE '{file_name}' AUTOEXTEND OFF"
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
        return _JsonResp({"ok": True, "sql": sql})
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "stage": "execute", "sql": sql})


@app.get("/api/alerts/catalog")
def api_alerts_catalog() -> _JsonResp:
    """Return the alerts catalog (groups + entries) without the SQL text.

    The SQL is fetched on demand per card so we don't ship it to clients
    that don't need it.
    """
    out = []
    for e in _alerts_catalog.ALERTS_CATALOG:
        out.append({
            "id": e["id"],
            "group": e["group"],
            "title": e["title"],
            "description": e["description"],
            "columns": e.get("columns") or [],
        })
    return _JsonResp({"alerts": out, "grouped": _alerts_catalog.grouped()})


@app.get("/api/alerts/run/{name}")
def api_alerts_run(
    name: str,
    container: Optional[str] = Query(default=None),
) -> _JsonResp:
    """Execute the SQL for a single alert and return rows + severity."""
    entry = _alerts_catalog.get_script(name)
    if entry is None:
        return _JsonResp({"error": f"unknown alert: {name}"})

    cid = _normalize_id(container)
    raw_sql = entry["sql"].strip()
    started = time.time()
    columns: list[str] = []
    rows: list[list[Any]] = []
    err: Optional[str] = None
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.arraysize = 500
                cur.execute(raw_sql)
                desc = cur.description or []
                columns = [d[0] for d in desc]
                rows = [list(r) for r in cur.fetchmany(500)]
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    elapsed_ms = int((time.time() - started) * 1000)

    sev_fn = entry.get("severity_fn")
    severity = "ok"
    if err:
        severity = "bad"
    elif sev_fn is not None:
        try:
            severity = sev_fn(rows) or "ok"
        except Exception:
            severity = "ok"
    rows_json = [[_json_default(v) for v in r] for r in rows]

    return _JsonResp({
        "id": entry["id"],
        "title": entry["title"],
        "group": entry["group"],
        "description": entry["description"],
        "columns": columns,
        "rows": rows_json,
        "row_count": len(rows_json),
        "elapsed_ms": elapsed_ms,
        "error": err,
        "severity": severity,
        "sql": raw_sql,
    })


@app.post("/api/alerts/run_all")
def api_alerts_run_all(payload: dict[str, Any]) -> _JsonResp:
    """Run every alert in the catalog and return their results in one shot.

    Used by the "Run all" button and the auto-refresh loop. The body is
    optional (defaults to all groups).
    """
    cid = _normalize_id((payload or {}).get("container"))
    results: list[dict] = []
    bad = 0
    for e in _alerts_catalog.ALERTS_CATALOG:
        r = api_alerts_run(name=e["id"], container=cid)
        try:
            body = json.loads(r.body.decode("utf-8"))
        except Exception:
            body = {"error": "render failure"}
        if body.get("severity") == "bad":
            bad += 1
        results.append(body)
    return _JsonResp({
        "results": results,
        "bad_count": bad,
        "container": cid,
    })


@app.get("/api/alerts/trace/{incident_id}/{file_idx}")
def api_alerts_trace(
    incident_id: str,
    file_idx: int,
    container: Optional[str] = Query(default=None),
    max_bytes: int = Query(default=200_000),
) -> _JsonResp:
    """Read the .trc file Oracle produced for a diagnostic incident.

    `incident_id` is the value Oracle returned in `v$diag_incident.incident_id`.
    `file_idx` selects which file for that incident (0=main incident dump,
    1+=process trace). Content is read via `DBMS_LOB.LOADCLOBFROMFILE` from a
    transient directory object that aliases the instance's ADR_HOME.
    """
    cid = _normalize_id(container)
    # Read the BFILE locator and ADR_HOME for this instance.
    sql_meta = """
        DECLARE
          l_loc VARCHAR2(257);
          l_adr VARCHAR2(400);
        BEGIN
          SELECT value INTO l_adr FROM v$diag_info WHERE name = 'ADR Home';
          :adr := l_adr;
          BEGIN
            SELECT bfile INTO l_loc
              FROM v$diag_incident_file
             WHERE incident_id = :iid
             ORDER BY bfile
             OFFSET :off ROWS FETCH NEXT 1 ROW ONLY;
            :loc := l_loc;
          EXCEPTION WHEN NO_DATA_FOUND THEN
            :loc := NULL;
          END;
        END;
    """
    adr = ""
    loc = ""
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                adr_v = cur.var(str, 400)
                loc_v = cur.var(str, 400)
                cur.execute(sql_meta, iid=int(incident_id), off=int(file_idx),
                            adr=adr_v, loc=loc_v)
                adr = adr_v.getvalue() or ""
                loc = loc_v.getvalue() or ""
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "stage": "meta"})

    if not loc:
        return _JsonResp({"error": "no trace file for that incident", "incident_id": incident_id})
    if not adr:
        return _JsonResp({"error": "could not resolve ADR Home"})

    # Read the .trc content via DBMS_LOB.LOADCLOBFROMFILE using a transient directory
    # alias for ADR_HOME. The directory is created and dropped inside the same
    # call so we don't leak schema objects.
    sql_read = f"""
        DECLARE
          l_path VARCHAR2(400);
          l_rel VARCHAR2(400);
          l_bfile BFILE;
          l_clob CLOB;
          l_amount INTEGER;
          l_dest_off INTEGER := 1;
          l_src_off INTEGER := 1;
          l_lang_ctx INTEGER := DBMS_LOB.DEFAULT_LANG_CTX;
          l_warning INTEGER;
          l_dir_name VARCHAR2(30) := 'ALERTS_TRC_DIR_' || TO_CHAR(SYSDATE, 'HH24MISS');
        BEGIN
          l_path := REPLACE('{loc.replace("'", "''")}', '<ADR_HOME>', '{adr.replace("'", "''")}');
          l_path := SUBSTR(l_path, 1, INSTR(l_path, '#') - 1);
          l_rel  := SUBSTR(l_path, LENGTH('{adr.replace("'", "''")}') + 2);

          EXECUTE IMMEDIATE 'CREATE OR REPLACE DIRECTORY ' || l_dir_name || ' AS ''{adr.replace("'", "''")}''';
          EXECUTE IMMEDIATE 'GRANT READ, WRITE ON DIRECTORY ' || l_dir_name || ' TO PUBLIC';

          DBMS_LOB.CREATETEMPORARY(l_clob, TRUE);
          l_bfile := BFILENAME(l_dir_name, l_rel);
          DBMS_LOB.OPEN(l_bfile, DBMS_LOB.LOB_READONLY);
          l_amount := LEAST(DBMS_LOB.GETLENGTH(l_bfile), {int(max_bytes)});
          DBMS_LOB.LOADCLOBFROMFILE(
            dest_lob => l_clob,
            src_bfile => l_bfile,
            amount => l_amount,
            dest_offset => l_dest_off,
            src_offset => l_src_off,
            bfile_csid => DBMS_LOB.DEFAULT_CSID,
            lang_context => l_lang_ctx,
            warning => l_warning);
          DBMS_LOB.CLOSE(l_bfile);
          -- Assign the CLOB locator directly; VARCHAR2 truncation is not
          -- safe for trace files that can be 4-5 MB. The receiving bind is
          -- a CLOB, which streams the full content back to the client.
          :content := l_clob;
          :amount  := l_amount;

          DBMS_LOB.FREETEMPORARY(l_clob);
          EXECUTE IMMEDIATE 'DROP DIRECTORY ' || l_dir_name;
        EXCEPTION WHEN OTHERS THEN
          :content := 'ERR=' || SQLERRM;
          :amount  := 0;
        END;
    """
    try:
        import oracledb as _odb
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                # Use a CLOB bind so we can return up to max_bytes without
                # VARCHAR2(32767) or NCLOB 4000-byte truncations.
                cv = cur.var(_odb.DB_TYPE_CLOB, max(1, int(max_bytes) + 1024))
                av = cur.var(int)
                cur.execute(sql_read, content=cv, amount=av)
                cv_val = cv.getvalue()
                if cv_val is None:
                    content = ""
                elif hasattr(cv_val, "read"):
                    content = cv_val.read()
                else:
                    content = str(cv_val)
                amount = av.getvalue() or 0
    except Exception as exc:
        return _JsonResp({"error": f"{type(exc).__name__}: {exc}",
                          "stage": "read"})

    return _JsonResp({
        "incident_id": incident_id,
        "file_idx": file_idx,
        "path": loc.replace("<ADR_HOME>", adr).split("#")[0],
        "bytes_read": amount,
        "content": content,
    })


@app.get("/api/tuning/run/{name}")
def api_tuning_run(
    name: str,
    container: Optional[str] = Query(default=None),
    input: list[str] = Query(default_factory=list),
) -> _JsonResp:
    """Execute a single tuning script and return the rows + dbms_output.

    Inputs are passed as repeated `?input=key=value` query parameters.
    """
    entry = _tuning_catalog.get_script(name)
    if entry is None:
        return _JsonResp({"error": f"unknown tuning script: {name}"})

    # Parse inputs
    params: dict[str, str] = {}
    for kv in input:
        if "=" in kv:
            k, v = kv.split("=", 1)
            params[k] = v
    # Apply catalog defaults for anything not provided
    for spec in entry.get("inputs", []):
        if spec["name"] not in params:
            params[spec["name"]] = spec.get("default", "")

    cid = _normalize_id(container)
    try:
        stmts, binds, _ = _tuning_runner.prepare_script(name, entry.get("inputs", []), params)
    except Exception as exc:
        return _JsonResp({"error": f"prep failed: {exc}", "stage": "prep"})

    rows: list[list[Any]] = []
    columns: list[str] = []
    output_lines: list[str] = []
    error_lines: list[str] = []
    executed = 0
    needs_plsql = bool(entry.get("needs_plsql"))

    try:
        with _connect(cid) as conn:
            cur = conn.cursor()
            try:
                if needs_plsql:
                    cur.callproc("dbms_output.enable", [1000000])
                for stmt in stmts:
                    s = stmt.strip()
                    if not s:
                        continue
                    try:
                        cur.execute(s, binds)
                    except Exception as exc:
                        error_lines.append(f"[stmt {executed}] {exc}")
                        # Reset cursor so the next statement can run
                        try:
                            cur.close()
                        except Exception:
                            pass
                        cur = conn.cursor()
                        if needs_plsql:
                            cur.callproc("dbms_output.enable", [1000000])
                        continue
                    executed += 1
                    try:
                        desc = cur.description
                        if desc:
                            if not columns:
                                columns = [d[0].lower() for d in desc]
                            batch = cur.fetchall()
                            for r in batch:
                                rows.append([_cell(v) for v in r])
                        # else: DML or PL/SQL — no result set, keep going
                    except Exception:
                        # Some statements (PL/SQL DML) have no description;
                        # not an error, just nothing to fetch.
                        pass
                # Drain dbms_output for PL/SQL scripts
                if needs_plsql:
                    status = cur.var(int)
                    line_var = cur.var(str, 32767)
                    # Pump a few times in case multiple blocks wrote
                    for _ in range(3):
                        try:
                            cur.callproc("dbms_output.get_line", [line_var, status])
                        except Exception:
                            break
                        if status.getvalue() != 0:
                            break
                        output_lines.append(line_var.getvalue() or "")
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
    except Exception as exc:
        return _JsonResp({"error": f"exec failed: {exc}", "stage": "exec"})

    return _JsonResp({
        "name": name,
        "title": entry.get("title"),
        "category": entry.get("category"),
        "columns": columns,
        "rows": rows,
        "dbms_output": output_lines,
        "errors": error_lines,
        "executed": executed,
    })


def _cell(v: Any) -> Any:
    """Convert an Oracle cell to a JSON-friendly value."""
    if v is None:
        return None
    if isinstance(v, (int, float, str, bool)):
        return v
    if isinstance(v, bytes):
        try:
            return v.decode("utf-8", errors="replace")
        except Exception:
            return v.hex()
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


@app.post("/api/tuning/ai_analyze")
def api_tuning_ai_analyze(payload: dict[str, Any]) -> _JsonResp:
    """Run a small set of tuning reports for the given sql_id, then ask
    Ollama (llama3) to summarize findings and recommend improvements.

    The body is a JSON object:
        {"sql_id": "...", "container": "..."}

    The endpoint runs the most useful reports (find_sql, dplan,
    dplan_awr, awr_plan_change, awr_plan_stats, unstable_plans,
    whats_changed, sql_hints, parms), gathers rows + dbms_output,
    and asks Ollama to produce a tuning report.
    """
    sql_id = (payload.get("sql_id") or "").strip()
    container = payload.get("container")
    if not sql_id:
        return _JsonResp({"error": "sql_id is required"})

    # 1) Run the most useful reports
    REPORTS = [
        "find_sql", "dplan", "dplan_awr", "awr_plan_change",
        "awr_plan_stats", "unstable_plans", "whats_changed",
        "sql_hints", "parms",
    ]
    findings: list[dict[str, Any]] = []
    for rname in REPORTS:
        entry = _tuning_catalog.get_script(rname)
        if entry is None:
            continue
        params = {spec["name"]: spec.get("default", "") for spec in entry.get("inputs", [])}
        params["sql_id"] = sql_id
        # Default for parms' parameter is %optimizer%
        if rname == "parms":
            params["parameter"] = "%optimizer%"
        try:
            stmts, binds, _ = _tuning_runner.prepare_script(rname, entry.get("inputs", []), params)
        except Exception as exc:
            findings.append({"name": rname, "error": f"prep: {exc}"})
            continue
        try:
            with _connect(_normalize_id(container)) as conn:
                cur = conn.cursor()
                try:
                    rows: list[list[Any]] = []
                    cols: list[str] = []
                    for stmt in stmts:
                        s = stmt.strip()
                        if not s:
                            continue
                        try:
                            cur.execute(s, binds)
                        except Exception:
                            try:
                                cur.close()
                            except Exception:
                                pass
                            cur = conn.cursor()
                            continue
                        try:
                            desc = cur.description
                            if desc:
                                if not cols:
                                    cols = [d[0].lower() for d in desc]
                                batch = cur.fetchall()
                                for r in batch:
                                    rows.append([_cell(v) for v in r])
                        except Exception:
                            pass
                    findings.append({
                        "name": rname,
                        "title": entry.get("title"),
                        "columns": cols,
                        "rows": rows,
                    })
                finally:
                    try:
                        cur.close()
                    except Exception:
                        pass
        except Exception as exc:
            findings.append({"name": rname, "error": f"exec: {exc}"})

    # 2) Build the prompt for Ollama
    prompt_lines: list[str] = []
    prompt_lines.append(
        "You are an expert Oracle DBA. Below are the results of several "
        "diagnostic queries for a single SQL statement.  Analyze the data "
        "and produce a tuning report with: (1) one-paragraph summary of "
        "what this SQL does and how it performs, (2) specific tuning "
        "recommendations ordered by impact, (3) suggested SQL Profile / "
        "SQL Plan Baseline / Outline commands, (4) any anti-patterns or "
        "missing stats/indexes, (5) follow-up diagnostic queries to run."
    )
    prompt_lines.append("")
    prompt_lines.append(f"SQL_ID: {sql_id}")
    prompt_lines.append("")
    for f in findings:
        prompt_lines.append(f"--- {f.get('name')} ({f.get('title', '')}) ---")
        if f.get("error"):
            prompt_lines.append(f"[error: {f['error']}]")
        else:
            cols = f.get("columns") or []
            for row in f.get("rows") or []:
                if cols:
                    line = " | ".join(
                        f"{c}={v}" for c, v in zip(cols, row) if v is not None
                    )
                else:
                    line = " | ".join(str(v) for v in row if v is not None)
                prompt_lines.append(line)
        prompt_lines.append("")

    prompt = "\n".join(prompt_lines)
    # Cap prompt to ~12k chars to keep the model happy
    if len(prompt) > 12000:
        prompt = prompt[:12000] + "\n[... truncated ...]"

    # 3) Call Ollama
    analysis = ""
    ollama_url = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
    ollama_model = os.environ.get("OLLAMA_MODEL", "llama3")
    try:
        import urllib.request
        req_body = json.dumps({
            "model": ollama_model,
            "prompt": prompt,
            "stream": False,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{ollama_url}/api/generate",
            data=req_body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            analysis = data.get("response") or data.get("text") or ""
    except Exception as exc:
        analysis = (
            f"[Ollama call failed: {exc}]\n\n"
            f"Falling back to a heuristic summary.  Reports collected:\n"
        )
        # Heuristic summary if Ollama is unreachable
        for f in findings:
            if f.get("error"):
                analysis += f"- {f['name']}: error\n"
            else:
                analysis += f"- {f['name']}: {len(f.get('rows') or [])} rows\n"

    return _JsonResp({
        "sql_id": sql_id,
        "findings": findings,
        "analysis": analysis,
        "model": ollama_model,
    })


@app.get("/healthz")
def healthz(container: Optional[str] = Query(default=None)) -> dict[str, Any]:
    cid = _normalize_id(container)
    cfg = _load_container(cid) if cid != "default" else None
    info: dict[str, Any] = {"status": "ok", "container": cid}
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT BANNER FROM V$VERSION WHERE ROWNUM = 1")
                info["banner"] = cur.fetchone()[0]
    except Exception as exc:
        info["status"] = "down"
        info["error"] = str(exc)
    return info


# --- Container management API ---
@app.get("/api/containers")
def api_containers_list() -> list[dict]:
    items = _list_containers()
    # Enrich with live status (cached via background loop, but include current docker state)
    for c in items:
        dstatus = _docker_status(c.get("docker_name") or c["id"])
        c["docker"] = dstatus
        c["last_status"] = c.get("last_status") or ("up" if dstatus.get("running") else "down")
    return items


@app.get("/api/containers/{container_id}/status")
def api_container_status(container_id: str) -> dict:
    cid = container_id.strip().lower()
    cfg = _load_container(cid)
    if not cfg:
        # Admins should still be able to inspect disabled containers.
        with _registry_conn() as c:
            row = c.execute("SELECT * FROM containers WHERE id = ?", (cid,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="container not found")
        cfg = dict(row)
    dstatus = _docker_status(cfg.get("docker_name") or cid)
    dbstate = _db_status(cid)
    overall = "up" if (dstatus.get("running") and dbstate == "up") else \
              "starting" if dstatus.get("running") and dbstate != "up" else \
              "stopped" if dstatus.get("exists") and not dstatus.get("running") else \
              "missing"
    if not cfg.get("enabled", 1):
        overall = "disabled"
    _set_last_status(cid, overall)
    return {
        "id": cid,
        "docker": dstatus,
        "db": dbstate,
        "overall": overall,
        "enabled": bool(cfg.get("enabled", 1)),
    }


@app.post("/api/containers/{container_id}/start")
def api_container_start(container_id: str, background: bool = Query(default=False)) -> dict:
    cid = container_id.strip().lower()
    if not _ID_RE.match(cid):
        raise HTTPException(status_code=400, detail="invalid container id")
    cfg = _load_container(cid)
    if not cfg:
        raise HTTPException(status_code=404, detail="container not registered")
    if background:
        threading.Thread(target=start_container, args=(cid,), daemon=True).start()
        return {"ok": True, "queued": True, "id": cid, "message": "start kicked off in background"}
    return start_container(cid)


@app.post("/api/containers/{container_id}/stop")
def api_container_stop(container_id: str) -> dict:
    cid = container_id.strip().lower()
    if not _ID_RE.match(cid):
        raise HTTPException(status_code=400, detail="invalid container id")
    return stop_container(cid)


@app.post("/api/containers/{container_id}/restart")
def api_container_restart(container_id: str) -> dict:
    cid = container_id.strip().lower()
    if not _ID_RE.match(cid):
        raise HTTPException(status_code=400, detail="invalid container id")
    cfg = _load_container(cid)
    if not cfg:
        raise HTTPException(status_code=404, detail="container not registered")
    dname = cfg.get("docker_name") or cid
    if not _docker_status(dname).get("exists"):
        return start_container(cid)
    rc, out, err = _docker("restart", dname, timeout=180)
    if rc != 0:
        return {"ok": False, "error": (err or out).strip()}
    # Wait for DB
    deadline = time.time() + DOCKER_READY_TIMEOUT
    last_err = "timeout"
    while time.time() < deadline:
        try:
            with _connect(cid) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM dual")
                    cur.fetchone()
            _set_last_status(cid, "up")
            return {"ok": True, "docker": dname, "action": "restarted"}
        except Exception as exc:
            last_err = str(exc).splitlines()[0]
            time.sleep(DOCKER_READY_POLL)
    _set_last_status(cid, "down")
    return {"ok": False, "error": f"DB did not become ready: {last_err}"}


@app.post("/api/containers")
def api_containers_add(payload: dict) -> dict:
    required = ["id", "display_name", "host", "port", "service_name"]
    for k in required:
        if not payload.get(k):
            raise HTTPException(status_code=400, detail=f"Missing field: {k}")
    cid = str(payload["id"]).strip().lower()
    if not _ID_RE.match(cid):
        raise HTTPException(status_code=400, detail="id must be lowercase alphanumeric (with - or _), 1-31 chars")
    auto_manage = bool(payload.get("auto_manage", True))
    with _registry_conn() as c:
        try:
            c.execute(
                """INSERT INTO containers
                   (id, display_name, host, port, service_name, username, password, mode, env, description,
                    docker_name, docker_image, em_express_port, auto_manage, enabled)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cid,
                    payload["display_name"],
                    payload["host"],
                    int(payload["port"]),
                    payload["service_name"],
                    payload.get("username"),
                    payload.get("password"),
                    int(payload.get("mode", 1)),
                    payload.get("env", "prod"),
                    payload.get("description"),
                    payload.get("docker_name") or cid,
                    payload.get("docker_image"),
                    payload.get("em_express_port"),
                    1 if auto_manage else 0,
                    1 if payload.get("enabled", True) else 0,
                ),
            )
            for tag in payload.get("tags", []) or []:
                c.execute("INSERT OR IGNORE INTO container_tags(container_id, tag) VALUES (?, ?)", (cid, str(tag)))
        except sqlite3.IntegrityError as e:
            raise HTTPException(status_code=409, detail=f"container '{cid}' already exists") from e
    _pools.pop(cid, None)
    return {"id": cid, "ok": True}


@app.put("/api/containers/{container_id}")
def api_containers_update(container_id: str, payload: dict) -> dict:
    cid = container_id.strip().lower()
    allowed = {
        "display_name", "host", "port", "service_name", "username", "password",
        "mode", "env", "description", "enabled",
        "docker_name", "docker_image", "em_express_port", "auto_manage",
    }
    with _registry_conn() as c:
        if not c.execute("SELECT 1 FROM containers WHERE id = ?", (cid,)).fetchone():
            raise HTTPException(status_code=404, detail="container not found")
        fields = {k: payload[k] for k in payload if k in allowed}
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            values = list(fields.values()) + [cid]
            c.execute(f"UPDATE containers SET {sets}, updated_at = CURRENT_TIMESTAMP WHERE id = ?", values)
        if "tags" in payload:
            c.execute("DELETE FROM container_tags WHERE container_id = ?", (cid,))
            for tag in payload["tags"] or []:
                c.execute("INSERT OR IGNORE INTO container_tags(container_id, tag) VALUES (?, ?)", (cid, str(tag)))
    _pools.pop(cid, None)
    return {"id": cid, "ok": True}


@app.delete("/api/containers/{container_id}")
def api_containers_delete(container_id: str, remove_docker: bool = Query(default=False)) -> dict:
    cid = container_id.strip().lower()
    with _registry_conn() as c:
        row = c.execute("SELECT docker_name FROM containers WHERE id = ?", (cid,)).fetchone()
        c.execute("DELETE FROM containers WHERE id = ?", (cid,))
    _pools.pop(cid, None)
    if remove_docker and row and row["docker_name"]:
        _docker("rm", "-f", row["docker_name"], timeout=60)
    return {"id": cid, "ok": True}


# ---------------------------------------------------------------------------
# AI Chatbot widget — floating bubble on every page
# ---------------------------------------------------------------------------
# Matches the 8090 AI-Ops reference in look-and-feel, but is tuned for Oracle
# 23ai Free / multi-container environments:
#   * Floating bubble (bottom-right) on every page → opens a 460x640 panel
#   * Header: model picker (all installed Ollama models), container picker,
#     clear-history, close
#   * Status bar (Ready / Thinking / Error)
#   * Log with rendered SQL, result table, AI analysis
#   * Suggestion chips with Oracle-specific questions
#   * Auto-routing: Oracle-specific question → run SQL; generic question
#     → prose answer
#
# Backend is completely self-contained: it owns the prompt, self-correcting
# loop, and Ollama call. It does NOT reuse the old /api/chatbot/* paths so
# a failure in the widget never touches the old (now-removed) chatbot.


_AI_DEFAULT_MODEL = os.environ.get("CHATBOT_MODEL") or os.environ.get("OLLAMA_MODEL", "llama3")


def _ai_list_ollama_models() -> list[dict]:
    """List models available on the local Ollama instance. Never raises."""
    import urllib.request
    base = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
    out: list[dict] = []
    try:
        with urllib.request.urlopen(f"{base}/api/tags", timeout=4) as r:
            payload = json.loads(r.read().decode("utf-8", errors="ignore") or "{}")
        for m in payload.get("models", []) or []:
            name = m.get("name") or m.get("model")
            if not name:
                continue
            sz = m.get("size")
            out.append({"name": name, "size": sz})
    except Exception:
        # Fallback: a small built-in list so the UI is never empty.
        out = [{"name": n, "size": None} for n in [
            "llama3:latest", "gemma4:31b", "qwen3.6:latest",
            "qwen2.5-coder:14b", "deepseek-coder-v2:16b", "minimax-m3:cloud",
        ]]
    # Always include the default even if Ollama is offline.
    if not any(m["name"] == _AI_DEFAULT_MODEL for m in out):
        out.insert(0, {"name": _AI_DEFAULT_MODEL, "size": None})
    # Default first, then alpha.
    out.sort(key=lambda m: (0 if m["name"] == _AI_DEFAULT_MODEL else 1, m["name"]))
    return out


def _ai_call_ollama(prompt: str, model: Optional[str] = None, timeout: int = 90,
                    num_ctx: int = 4096, num_predict: Optional[int] = None) -> str:
    """Call Ollama /api/generate. Returns the raw 'response' field. Never raises."""
    import urllib.request
    base = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
    options: dict[str, Any] = {"temperature": 0.1, "num_ctx": num_ctx}
    if num_predict is not None:
        options["num_predict"] = num_predict
    payload = {
        "model": model or _AI_DEFAULT_MODEL,
        "prompt": prompt,
        "stream": False,
        "options": options,
    }
    try:
        req = urllib.request.Request(
            f"{base}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", errors="ignore") or "{}")
        return (data.get("response") or "").strip() or "-- OLLAMA_ERROR: empty response"
    except Exception as exc:
        return f"-- OLLAMA_ERROR: {exc}"


_AI_ORACLE_KEYWORDS = re.compile(
    r"\b("
    r"tablespace|session|sql|sql_id|tablespaces?|sga|pga|wait|redo|undo|"
    r"user|users|tables|datafile|datafile|index|indexes|tablespace_usage|"
    r"v\$|dba_|all_|user_|gv\$|parameter|parameters|lock|locked|"
    r"top_activity|top_sql|top_session|active|active_session|instance|"
    r"database|memory|buffer_cache|shared_pool|library_cache|"
    r"sequence|sequences|synonym|trigger|view|views|package|procedure|"
    r"function|tablespace_free|asm|rman|backup|datapump|expdp|impdp|"
    r"audit|listener|tnsnames|alert_log|tail.*alert|trace.*file|"
    r"recover|flashback|archivelog|archive_log|standby|dg_broker|"
    r"awr|ash|sql_plan|sql_profile|sql_patch|outline|baseline|"
    r"sql_text|execution_plan|sql_id|hash_value|child_number|"
    r"cursor|bind|cached|hard_parse|soft_parse|"
    r"sessions_per_user|processes_limit|enqueue|deadlock|"
    r"temp|temporary|memory_target|memory_max_target|sga_target|"
    r"pga_aggregate_target|memory_resize|"
    r"row|column|table\s+data|table\s+size|table\s+list|"
    r"how\s+many|give\s+me|list\s+all|show\s+me|get\s+me|"
    r"free\s+space|used\s+space|space\s+usage|"
    r"running|history|status|check\s+"
    r")\b",
    re.IGNORECASE,
)


def _ai_question_needs_db(question: str) -> bool:
    """Heuristic: does this question need a live DB query to answer well?

    Rules:
      - Pure "what is X?" explanations → no DB needed (chat mode).
      - Anything asking for current state, lists, counts, sizes, status → DB.
    """
    if not question or len(question) < 4:
        return False
    q = question.lower().strip()
    # "What is / explain / how does" patterns → explanatory answer, not SQL.
    if re.match(r"^\s*(what\s+is|what\s+are|what\s+does|explain|how\s+does|"
                r"how\s+do|define|describe\s+the\s+concept|"
                r"what\s+is\s+the\s+difference|"
                r"why\s+do|why\s+is|when\s+should)\b", q):
        return False
    if _AI_ORACLE_KEYWORDS.search(q):
        return True
    if re.search(r"\b(show|list|get|give|find|count|how many|what are|which)\b", q):
        return True
    if re.search(r"\b(current|right now|today|yesterday|last|recent|active|status|state)\b", q):
        return True
    return False


# Common divisor patterns the LLM emits that turn a 0 into a 0 and blow up
# with ORA-01476.  We rewrite the divisor expression to NULLIF(x, 0) so a
# zero divisor yields NULL instead of an error.
_AI_SAFE_DIV_PATTERNS: list[tuple[re.Pattern, str]] = [
    # COALESCE(x, 1)  -> NULLIF(x, 0)   (NULLIF is a built-in; ORACLE evaluates
    #                                 the inner expression; on a 0 divisor the
    #                                 result is NULL which propagates out).
    (re.compile(r"\bCOALESCE\s*\(\s*([A-Za-z_][\w\.]*)\s*,\s*1\s*\)", re.IGNORECASE),
     r"NULLIF(\1, 0)"),
    # NVL(x, 1)       -> NULLIF(x, 0)  (LLM uses NVL too).
    (re.compile(r"\bNVL\s*\(\s*([A-Za-z_][\w\.]*)\s*,\s*1\s*\)", re.IGNORECASE),
     r"NULLIF(\1, 0)"),
    # DECODE(x, 0, 1, x)  -> NULLIF(x, 0)
    (re.compile(r"\bDECODE\s*\(\s*([A-Za-z_][\w\.]*)\s*,\s*0\s*,\s*1\s*,\s*\1\s*\)", re.IGNORECASE),
     r"NULLIF(\1, 0)"),
]


def _ai_safe_divisors(sql: str) -> str:
    """Rewrite any `... / COALESCE(x, 1)`-style divisor to `NULLIF(x, 0)` so
    a zero divisor returns NULL instead of ORA-01476.

    Patterns covered (case-insensitive):
      * `... / COALESCE(x, 1)`  (LLM-generated AVG-rate queries)
      * `... / NVL(x, 1)`       (older pattern some scripts still use)
      * `... / DECODE(x, 0, 1, x)`

    Only the divisor half of `/` is rewritten — we deliberately do not touch
    divisors that are literal numbers, column lists, or function calls
    (those don't have the "0 = ORA-01476" risk).
    """
    if not sql:
        return sql
    out = sql
    for pat, repl in _AI_SAFE_DIV_PATTERNS:
        out = pat.sub(repl, out)
    return out


# SQL*Plus directive lines that we strip from script bodies before
# pre-execution.  These don't translate to runnable SQL via python-oracledb
# (they're either runtime formatting, headers, or terminators).
# Each alternative is anchored to a single line via `[^\n]*$` (with
# re.MULTILINE) so the `set` branch can't swallow the rest of the file.
_SQLPLUS_DIRECTIVE_RE = re.compile(
    r"^\s*(?:"
    r"--[^\n]*\n"                       # -- comment lines
    r"|set\s+[^\n]*$"                   # set lines 155
    r"|col(?:umn)?\s+\S+\s+[^\n]*$"      # col x for ...
    r"|break\s+on\b[^\n]*$"             # break on ...
    r"|clear\s+\S+[^\n]*$"              # clear ...
    r"|ttitle\b[^\n]*$"                 # ttitle ...
    r"|btitle\b[^\n]*$"                 # btitle ...
    r"|/\s*$"                            # trailing /
    r")",
    re.IGNORECASE | re.MULTILINE,
)


def _ai_strip_sqlplus_directives(body: str) -> str:
    """Strip SQL*Plus-specific lines (set, col, break, comments, trailing
    `/`) from a script body and return the runnable SQL.

    Multi-line `--` comments at the top of the file are dropped entirely
    but `--` comments embedded inside the SELECT are preserved (they're
    valid SQL).  Trailing `/` is also dropped.
    """
    if not body:
        return body
    # Drop the first contiguous block of `--` comment lines.
    lines = body.splitlines()
    out_lines: list[str] = []
    in_comment_block = True
    for ln in lines:
        if in_comment_block and (ln.strip().startswith("--") or not ln.strip()):
            continue
        in_comment_block = False
        out_lines.append(ln)
    cleaned = "\n".join(out_lines)
    # Drop SET / COL / BREAK / CLEAR / TTITLE / BTITLE / trailing /.
    cleaned = _SQLPLUS_DIRECTIVE_RE.sub("", cleaned)
    # Collapse runs of blank lines.
    cleaned = re.sub(r"\n\s*\n+", "\n\n", cleaned)
    return cleaned.strip()


def _ai_extract_sql(text: str) -> str:
    """Pull the first SELECT/WITH statement out of an LLM response."""
    if not text:
        return ""
    t = text.strip()
    if t.startswith("-- OLLAMA_ERROR") or t.startswith("-- CANNOT_ANSWER"):
        return t
    # Strip leading markdown fences.
    t = re.sub(r"^```[a-zA-Z]*\s*\n?", "", t)
    t = re.sub(r"\n?```\s*$", "", t)
    # Strip leading prose lines (no SQL keyword at the start) that some LLMs
    # add before the statement.  E.g. the model sometimes writes:
    #   with details such as SID, SERIAL#...
    #   SELECT ...
    # which is invalid because the line "with details..." starts with WITH but
    # is not a CTE.  We walk forward until we find a real SELECT or WITH
    # keyword that is followed by a valid SQL construct (SELECT keyword after
    # WITH, or a column list / FROM keyword after SELECT).
    out_chars: list[str] = []
    started = False
    in_str = False
    str_ch = ""
    i = 0
    while i < len(t):
        ch = t[i]
        if not started:
            # Look for a SELECT or WITH keyword at a word boundary.
            if i == 0 or not t[i - 1].isalnum() and t[i - 1] != "_":
                # Try WITH first (must be followed by a CTE name + AS).
                m_with = re.match(r"WITH\s+([A-Za-z_][A-Za-z0-9_]*)\s+AS\b", t[i:], re.IGNORECASE)
                m_sel = re.match(r"SELECT\b", t[i:], re.IGNORECASE)
                if m_with:
                    started = True
                    out_chars.append(t[i:i + m_with.end()])
                    i += m_with.end()
                    continue
                if m_sel:
                    started = True
                    out_chars.append(t[i:i + m_sel.end()])
                    i += m_sel.end()
                    continue
        else:
            if in_str:
                out_chars.append(ch)
                if ch == str_ch and t[i - 1:i] != "\\" * 1:
                    in_str = False
            elif ch in ("'", '"'):
                in_str = True
                str_ch = ch
                out_chars.append(ch)
            elif ch == ";":
                out_chars.append(ch)
                break
            else:
                out_chars.append(ch)
        i += 1
    sql = "".join(out_chars).strip()
    sql = re.sub(r"^```[a-zA-Z]*\s*", "", sql)
    sql = re.sub(r"\s*```\s*$", "", sql)
    return sql


def _ai_is_readonly(sql: str) -> bool:
    if not sql:
        return False
    s = sql.strip().lower()
    if not (s.startswith("select") or s.startswith("with") or s.startswith("--")):
        return False
    if s.startswith("-- cannot_answer") or s.startswith("-- ollama_error"):
        return False
    bad = (" insert ", " update ", " delete ", " drop ", " alter ", " truncate ",
           " create ", " grant ", " revoke ", " commit ", " rollback ",
           " exec ", " execute ", " merge ", " lock table ", " rename ")
    for b in bad:
        if b in s:
            return False
    return True


# ---------------------------------------------------------------------------
# Setup / DDL script detection and explanation
# ---------------------------------------------------------------------------
_SETUP_DIRECTIVES = re.compile(
    r"(?im)^\s*(SPO\s+\S+|DEFINE\s+\w+\s*=|DEF\s+\w+\s*=|"
    r"@@\S+\.sql|ACCEPT\s+\w+|"
    r"WHENEVER\s+SQLERROR|"
    r"PROMPT\s+|"
    r"START\s+\S+\.sql)\b"
)
_SETUP_INCLUDE_RE = re.compile(r"(?m)^\s*@@\S+\.sql", re.MULTILINE)
_SETUP_DDL_RE = re.compile(
    r"(?im)^\s*(CREATE\s+(OR\s+REPLACE\s+)?(TABLE|INDEX|VIEW|MATERIALIZED\s+VIEW|"
    r"SYNONYM|SEQUENCE|PACKAGE|PROCEDURE|FUNCTION|TRIGGER|TYPE))\b"
)


def _ai_script_is_setup_script(body: str) -> bool:
    """Heuristic: is this script a SQL*Plus install / DDL / setup script?

    True when it uses SQL*Plus substitution / spool directives, OR has many
    `@@include.sql` references, OR contains top-level DDL.
    """
    if not body:
        return False
    if _SETUP_DIRECTIVES.search(body):
        # And it must NOT start with a single top-level SELECT.  Setup
        # scripts often have a few SELECTs in the middle but the entry
        # point is SQL*Plus directives or DDL.
        head = body[:600].strip().lower()
        if head.startswith(("select ", "with ", "/*", "--")):
            return False
        return True
    includes = _SETUP_INCLUDE_RE.findall(body)
    if len(includes) >= 3:
        return True
    if _SETUP_DDL_RE.search(body[:8000]):
        return True
    return False


def _ai_describe_setup_script(
    shortcut_used: dict,
    body: str,
    container: str,
    model: Optional[str] = None,
) -> dict:
    """Build a 'describe + run steps' response for SQL*Plus install / DDL
    scripts that the chat endpoint cannot auto-execute.  Returns a dict
    shaped like the normal ask response so the UI renders identically.
    """
    lib = shortcut_used.get("library") or ""
    cat = shortcut_used.get("category") or "root"
    name = shortcut_used.get("name") or ""
    path = shortcut_used.get("path") or ""
    lines = body.splitlines()
    total_lines = len(lines)
    includes = _SETUP_INCLUDE_RE.findall(body)
    include_lines = [
        ln.strip().split()[1] if len(ln.strip().split()) > 1 else ln.strip()
        for ln in includes
    ]
    ddl = _SETUP_DDL_RE.findall(body[:8000])
    ddl_kinds: list[str] = []
    for m in ddl[:12]:
        # regex group: (or replace?, kind)
        kind = m[-1].upper().replace("MATERIALIZED VIEW", "MV")
        ddl_kinds.append(kind)
    # Heuristics for run steps
    uses_spo = bool(re.search(r"(?im)^\s*SPO\s+\S+", body))
    uses_def = bool(re.search(r"(?im)^\s*DEF(INE)?\s+\w+\s*=", body))
    uses_accept = bool(re.search(r"(?im)^\s*ACCEPT\s+\w+", body))
    uses_whenever = bool(re.search(r"(?im)^\s*WHENEVER\s+SQLERROR", body))
    uses_includes = bool(includes)

    run_steps: list[str] = [
        f"This is a SQL*Plus install/setup script from the {lib} library "
        f"(category: {cat}). It cannot be executed as a single read-only "
        f"SELECT — it must be run via SQL*Plus or SQLcl."
    ]
    if uses_spo:
        run_steps.append(
            "It writes output via SPOOL (e.g. `SPO <log>.txt`) — "
            "ensure you have write access to the working directory."
        )
    if uses_def:
        run_steps.append(
            "It uses DEFINE substitution variables — answer the prompts or "
            "pre-DEF them on the SQL*Plus command line."
        )
    if uses_accept:
        run_steps.append(
            "It prompts for input values with ACCEPT — have your sql_id, "
            "begin/end dates, etc. ready."
        )
    if uses_whenever:
        run_steps.append(
            "It has WHENEVER SQLERROR directives — failures will abort. "
            "Use `@script.sql` (not `@@`) to disable auto-continue."
        )
    if uses_includes:
        run_steps.append(
            f"It uses {len(includes)} `@@include.sql` references — "
            "run from the directory containing the includes, or use a "
            "SQL*Plus @path that resolves them."
        )
    run_steps.append("")
    run_steps.append("How to run:")
    run_steps.append("```")
    run_steps.append("# 1. Identify a writable staging schema (e.g. REPO)")
    run_steps.append("    CREATE USER repo IDENTIFIED BY \"Welcome123\";")
    run_steps.append("    GRANT CONNECT, RESOURCE, CREATE VIEW, CREATE SYNONYM TO repo;")
    run_steps.append("")
    run_steps.append("# 2. Connect to that schema and run the script")
    run_steps.append("    cd /Users/jey/db scripts/sqldb360-24.2/repo/repo_eadam2/source")
    run_steps.append("    sqlplus repo/Welcome123@free23c @repo_eadam2_create.sql")
    run_steps.append("")
    run_steps.append("# 3. Or use SQLcl from the same dir:")
    run_steps.append("    sql repo/Welcome123@free23c @repo_eadam2_create.sql")
    run_steps.append("```")
    run_steps.append("")
    run_steps.append(
        "Inside this container you can also run it through this app by "
        "clicking the 📚 badge in the chat card (the script is at the path "
        "below). The chatbot cannot auto-execute setup scripts, so you must "
        "run them via SQL*Plus or SQLcl on the database host."
    )

    reply = "\n".join(run_steps)
    summary = (
        f"Setup / install script detected: {lib}/{name}.sql "
        f"({total_lines} lines, {len(includes)} includes). "
        "Auto-execution is disabled — run via SQL*Plus or SQLcl. "
        "See the run-steps block in the response below."
    )

    # Build a setup_run_info block so the chat UI can offer a
    # "Run via SQL*Plus" button.  The endpoint /api/chat/setup_run
    # invokes docker exec … sqlplus inside the chosen container.
    setup_run_info = None
    try:
        with _registry_conn() as _rc:
            # Try the requested container first; fall back to the first
            # registered container so /chat without a container in the
            # URL still offers a Run button on a real one.
            _row = _rc.execute(
                "SELECT docker_name, service_name, username, password "
                "FROM containers WHERE id = ?",
                (container,),
            ).fetchone()
            if not _row and container == "default":
                _row = _rc.execute(
                    "SELECT docker_name, service_name, username, password "
                    "FROM containers ORDER BY rowid LIMIT 1"
                ).fetchone()
            if _row:
                setup_run_info = {
                    "container": _row[0] or container,
                    "docker_name": _row[0] or container,
                    "service_name": _row[1] or DB_SERVICE,
                    "username": (_row[2] or "system"),
                    "shortcut": shortcut_used.get("shortcut"),
                    "script_path": path,
                    "endpoint": "/api/chat/setup_run",
                }
    except Exception:
        pass

    return {
        "mode": "script_meta",
        "container": container,
        "model": model or _AI_DEFAULT_MODEL,
        "reply": reply,
        "sql": "",
        "columns": ["item", "value"],
        "rows": [
            ["library", lib],
            ["category", cat],
            ["name", name + ".sql"],
            ["path", path],
            ["lines", str(total_lines)],
            ["includes", str(len(includes))],
            ["spool", "yes" if uses_spo else "no"],
            ["define", "yes" if uses_def else "no"],
            ["accept_prompts", "yes" if uses_accept else "no"],
            ["whenever_sqlerror", "yes" if uses_whenever else "no"],
            ["uses_includes", "yes" if uses_includes else "no"],
        ],
        "row_count": 11,
        "elapsed_ms": 0,
        "error": None,
        "shortcut": shortcut_used,
        "picked_script": {
            "library": lib, "category": cat, "name": name,
            "path": path, "header": (shortcut_used.get("header") or "")[:1500],
        },
        "script_meta": {
            "kind": "setup",
            "includes": include_lines[:20],
            "include_count": len(includes),
            "ddl_kinds": ddl_kinds,
            "summary": summary,
            "setup_run": setup_run_info,
        },
        "setup_run": setup_run_info,
        "analysis": summary,
    }


def _ai_execute(container_id: str, sql: str, max_rows: int = 200, max_seconds: int = 30) -> dict:
    """Run a single read-only statement against the selected container."""
    if not sql:
        return {"error": "No SQL produced."}
    cid = _normalize_id(container_id)
    # The LLM sometimes appends trailing commentary or junk after the
    # terminating semicolon.  The Oracle thin driver is strict: ORA-03048
    # ("reserved word ';' is not syntactically valid") fires when *any*
    # semicolon appears anywhere in the statement text — including a trailing
    # one the model added at the end.  So we strip the trailing semicolon
    # before execution.  We also strip leading markdown fences.
    cleaned = sql.strip()
    cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
    cleaned = re.sub(r"\s*```\s*$", "", cleaned)
    # Strip a single trailing semicolon (if present) — Oracle's PL/SQL parser
    # rejects it after FETCH FIRST in a SELECT.  Multiple trailing semis are
    # also stripped.
    cleaned = re.sub(r"\s*;\s*$", "", cleaned)
    sql_to_run = cleaned.strip()
    started = time.time()
    rows: list[list] = []
    columns: list[str] = []
    err: Optional[str] = None
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.arraysize = 500
                cur.prefetchrows = 500
                cur.execute(sql_to_run)
                desc = cur.description or []
                columns = [d[0] for d in desc]
                deadline = time.time() + max_seconds
                while True:
                    if time.time() > deadline:
                        rows.append(["[truncated: %ds timeout]" % max_seconds])
                        break
                    piece = cur.fetchmany(500)
                    if not piece:
                        break
                    rows.extend(piece)
                    if len(rows) >= max_rows:
                        rows = rows[:max_rows]
                        break
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    return {
        "container": cid,
        "sql": sql_to_run,
        "columns": columns,
        "rows": [[_json_default(v) for v in r] for r in rows],
        "row_count": len(rows),
        "elapsed_ms": int((time.time() - started) * 1000),
        "error": err,
    }


# ---------------------------------------------------------------------------
# Bind-variable detection and interactive prompting
# ---------------------------------------------------------------------------
# When the LLM generates SQL it often leaves SQL*Plus substitution tokens
# (`&var`, `&&var`, `&1`-`&9`) in the statement.  When that SQL hits Oracle
# the parser silently treats `&sql_id` as a quoted identifier (giving the
# misleading `ORA-02000: missing COLUMNS keyword` from a different style of
# query, or `ORA-00904` from the SQL*Plus mode interceptor).  Instead of
# letting those errors surface, we detect the unbound tokens, ask the
# user for their values, and re-substitute them as `:<name>` binds before
# re-running.
#
# We also accept `:name` placeholders that the LLM may have used
# (e.g. `:sql_id` in `WHERE sql_id = :sql_id`) — those are passed through
# to python-oracledb as named binds.

# `&var` and `&&var` and positional `&1`-`&9`.  Excludes `&&var` (double-
# substitute) — we want the bare name so the user is only prompted once.
_BIND_RE_AMP = re.compile(r"(?<!\\)&([0-9]|[A-Za-z_][A-Za-z0-9_]*)")
# `:name` — only outside of strings.  This is intentionally permissive; the
# python-oracledb driver will tell us if the bind is malformed.
_BIND_RE_COLON = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")
# SQL*Plus line comments (`-- ...`) should be stripped before scanning so
# an `&sql_id` mentioned inside a comment doesn't trigger a prompt.  String
# literals are scanned AS-IS for the `&var` regex (SQL*Plus substitution
# applies inside strings too), but are blanked for the `:name` regex
# because format-string tokens like `:MI`, `:SS` in `TO_CHAR(..., 'HH24:MI:SS')`
# are NOT binds.
_BIND_LINE_COMMENT_RE = re.compile(r"--.*?$", re.MULTILINE)
_BIND_STRING_RE = re.compile(r"'(?:''|[^'])*'")


def _ai_strip_for_bind_scan(sql: str, *, blank_strings: bool = False) -> str:
    """Replace SQL*Plus line comments with whitespace so the bind scanner
    does not pick up tokens inside them.  When `blank_strings` is True,
    string literals are also blanked (used for the `:name` regex so
    format-string tokens like `:MI` in `TO_CHAR(..., 'HH24:MI:SS')` are
    not mistaken for binds).
    """
    def _blank(m: re.Match) -> str:
        return re.sub(r"\S", " ", m.group(0))
    out = _BIND_LINE_COMMENT_RE.sub(_blank, sql)
    if blank_strings:
        out = _BIND_STRING_RE.sub(_blank, out)
    return out


def _ai_detect_bind_vars(sql: str, supplied_binds: dict | None = None) -> list[dict]:
    """Return a deduplicated list of bind variables needed to execute this SQL.

    Each entry is {name, kind, sample}: kind is 'amp' (SQL*Plus &var) or
    'colon' (already :name).  Names that are already covered by
    `supplied_binds` are skipped.

    We strip strings and comments first so `WHERE col = '&sql_id'` does
    not flag a bind — that string is intentional.
    """
    if not sql:
        return []
    supplied = set((supplied_binds or {}).keys())
    # For &var scanning, SQL*Plus substitution applies inside strings too
    # (e.g. `WHERE col = '&sql_id'` is a valid pattern), so we keep
    # string literals.  For :name scanning we DO blank string literals
    # so format-string tokens like `:MI` inside `TO_CHAR(..., 'HH24:MI:SS')`
    # don't get mistaken for bind variables.
    scan_amp = _ai_strip_for_bind_scan(sql, blank_strings=False)
    scan_colon = _ai_strip_for_bind_scan(sql, blank_strings=True)
    found: dict[str, dict] = {}
    # Order matters: positional (&1, &2) should sort before named &vars.
    for m in _BIND_RE_AMP.finditer(scan_amp):
        name = m.group(1)
        if name in supplied:
            continue
        kind = "amp_pos" if name.isdigit() else "amp"
        found.setdefault(name, {
            "name": name,
            "kind": kind,
            "positional_index": int(name) if kind == "amp_pos" else None,
        })
    for m in _BIND_RE_COLON.finditer(scan_colon):
        name = m.group(1)
        if name in supplied:
            continue
        if name in found:
            continue
        found[name] = {
            "name": name,
            "kind": "colon",
            "positional_index": None,
        }
    out = list(found.values())
    # Order: positional first by index, then named in scan order.
    out.sort(key=lambda d: (
        0 if d["kind"] == "amp_pos" else 1,
        d["positional_index"] if d["positional_index"] is not None else d["name"],
    ))
    return out


def _ai_substitute_amp_binds(sql: str, binds: dict) -> str:
    """Replace SQL*Plus `&var` / `&&var` / `&1` tokens with :name binds.

    After this substitution the SQL contains only `:name` binds and can be
    executed with python-oracledb's named bind API.  We do this on the
    string-stripped version so values embedded in string literals are not
    replaced.

    The double-amp `&&var` form (SQL*Plus "permanent" substitution) is
    pre-collapsed to `&var` so the single substitution sweep consumes
    both ampersands cleanly.

    A common LLM habit is to leave the SQL*Plus quoting around the bind
    (`WHERE col = '&sql_id'`), which would otherwise produce
    `WHERE col = ':sql_id'` and the driver wouldn't see the bind.  When
    the entire literal is `'&var'` (single token, no surrounding chars),
    we strip the quotes so the bind is recognised as a value rather than
    text.
    """
    if not sql or not binds:
        return sql
    # Collapse any && that isn't already followed by another & (so we don't
    # turn &&& into && but leave the third & alone — though that's rare).
    collapsed = re.sub(r"&&(?!&)", "&", sql)
    parts: list[str] = []
    last = 0
    scan = _ai_strip_for_bind_scan(collapsed)
    for m in _BIND_RE_AMP.finditer(scan):
        name = m.group(1)
        if name not in binds:
            continue
        # Replace in the ORIGINAL (collapsed) SQL (preserving
        # strings/comments) using the same byte offsets — the scan version
        # kept lengths identical.
        start = m.start()
        end = m.end()
        # Strip surrounding single quotes if the &token sits inside its
        # own quoted literal — the SQL*Plus-style `'&var'` quote marks are
        # removed so the bind is a value, not text.
        if (
            start > 0 and end < len(collapsed)
            and collapsed[start - 1] == "'"
            and collapsed[end] == "'"
        ):
            parts.append(collapsed[last:start - 1])
            parts.append(":" + name)
            last = end + 1
        else:
            parts.append(collapsed[last:start])
            parts.append(":" + name)
            last = end
    parts.append(collapsed[last:])
    return "".join(parts)


def _normalize_bind_var(v) -> dict:
    """Coerce a bind_var dict sent over the wire (JSON) into the internal
    shape used by _ai_execute_with_binds."""
    if isinstance(v, dict):
        return {
            "name": str(v.get("name") or ""),
            "kind": str(v.get("kind") or "amp"),
            "positional_index": v.get("positional_index"),
        }
    return {"name": str(v), "kind": "amp", "positional_index": None}


def _ai_normalise_binds(binds: dict, vars_needed: list[dict]) -> dict:
    """Coerce bind values to strings (or numbers for positional &N) so they
    can be passed straight to python-oracledb.cursor.execute(sql, binds).
    """
    out: dict[str, Any] = {}
    for v in vars_needed:
        name = v["name"]
        if name not in binds:
            continue
        val = binds[name]
        if val is None:
            continue
        if isinstance(val, (int, float)):
            out[name] = val
            continue
        s = str(val).strip()
        if s == "":
            continue
        # Numeric positional binds pass as numbers so Oracle types them
        # correctly (NUMBER rather than VARCHAR2).
        if v["kind"] == "amp_pos" and s.isdigit():
            out[name] = int(s)
        else:
            out[name] = s
    return out


def _ai_execute_with_binds(
    container_id: str,
    sql: str,
    binds: dict,
    vars_needed: list[dict],
    max_rows: int = 200,
    max_seconds: int = 30,
) -> dict:
    """Re-execute a SQL statement that has been supplied with bind values.

    Substitutes SQL*Plus `&var` tokens into `:name` binds, then runs via
    python-oracledb's named-bind API.  Same response shape as
    `_ai_execute` so the frontend renders identically.
    """
    if not sql:
        return {"error": "No SQL to execute."}
    cid = _normalize_id(container_id)
    final_sql = _ai_substitute_amp_binds(sql, binds)
    # Apply the same divide-by-zero protection the LLM path uses.
    final_sql = _ai_safe_divisors(final_sql)
    norm_binds = _ai_normalise_binds(binds, vars_needed)
    cleaned = final_sql.strip()
    cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
    cleaned = re.sub(r"\s*```\s*$", "", cleaned)
    cleaned = re.sub(r"\s*;\s*$", "", cleaned)
    sql_to_run = cleaned.strip()
    started = time.time()
    rows: list[list] = []
    columns: list[str] = []
    err: Optional[str] = None
    try:
        with _connect(cid) as conn:
            with conn.cursor() as cur:
                cur.arraysize = 500
                cur.prefetchrows = 500
                cur.execute(sql_to_run, norm_binds)
                desc = cur.description or []
                columns = [d[0] for d in desc]
                deadline = time.time() + max_seconds
                while True:
                    if time.time() > deadline:
                        rows.append(["[truncated: %ds timeout]" % max_seconds])
                        break
                    piece = cur.fetchmany(500)
                    if not piece:
                        break
                    rows.extend(piece)
                    if len(rows) >= max_rows:
                        rows = rows[:max_rows]
                        break
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    return {
        "container": cid,
        "sql": sql_to_run,
        "columns": columns,
        "rows": [[_json_default(v) for v in r] for r in rows],
        "row_count": len(rows),
        "elapsed_ms": int((time.time() - started) * 1000),
        "error": err,
    }


# Hint table: well-known Oracle DBA bind variable names get a sample /
# placeholder so the user knows what to type.
_BIND_HINTS: dict[str, str] = {
    "sql_id": "e.g. 0f7hzmqz8p9c5 (13-char SQL_ID)",
    "child_no": "e.g. 0 (V$SQL child_number)",
    "child_number": "e.g. 0 (V$SQL child_number)",
    "plan_hash_value": "e.g. 1234567890 (PHV)",
    "phv": "e.g. 1234567890 (PHV)",
    "begin_snap_id": "AWR begin snap_id (integer)",
    "end_snap_id": "AWR end snap_id (integer)",
    "starting_snap_id": "AWR begin snap_id",
    "ending_snap_id": "AWR end snap_id",
    "snap_id": "AWR snap_id (integer)",
    "begin_time": "e.g. 2025-01-01 00:00:00",
    "end_time": "e.g. 2025-01-02 00:00:00",
    "days": "e.g. 7 (number of days)",
    "1": "first positional value (e.g. sql_id)",
    "2": "second positional value (e.g. child_no)",
}


def _ai_describe_bind_prompt(
    question: str,
    sql: str,
    vars_needed: list[dict],
    shortcut_used: dict | None,
    model: Optional[str],
) -> dict:
    """Build a `mode=bind_prompt` response asking the user for each
    unbound variable.  The frontend renders one input per variable; on
    submit it calls /api/chat/ask again with the binds dict."""
    inputs = []
    for v in vars_needed:
        name = v["name"]
        kind = v["kind"]
        hint = _BIND_HINTS.get(name.lower())
        if not hint:
            if kind == "amp_pos":
                hint = f"positional value for &{name}"
            else:
                hint = f"value for {name}"
        inputs.append({
            "name": name,
            "kind": kind,
            "label": ("&" + name) if kind.startswith("amp") else (":" + name),
            "placeholder": hint,
        })
    return {
        "mode": "bind_prompt",
        "container": _normalize_id(model) if model else None,  # placeholder
        "model": model or _AI_DEFAULT_MODEL,
        "reply": (
            "The generated SQL needs **" + str(len(inputs)) + "** bind "
            "variable" + ("s" if len(inputs) != 1 else "") + ". "
            "Fill in the values below and press **Run with binds**."
        ),
        "sql": sql,
        # pending_sql / pending_vars are echoed back to the form so the
        # browser can re-submit without round-tripping through the LLM.
        "pending_sql": sql,
        "pending_vars": inputs,
        "columns": [],
        "rows": [],
        "row_count": 0,
        "elapsed_ms": 0,
        "error": None,
        "bind_inputs": inputs,
        "shortcut": shortcut_used,
    }


def _ai_build_system_prompt(container_id: str, question: str) -> str:
    """System prompt that constrains the LLM to safe read-only SQL."""
    cid = _normalize_id(container_id)
    container_label = cid
    cfg = _load_container(cid) if cid != "default" else None
    if cfg:
        container_label = (cfg.get("display_name") or cfg.get("id") or cid) + (
            f"  ({cfg.get('host')}:{cfg.get('port')}/{cfg.get('service_name')})"
        )
    return f"""You are an expert Oracle DBA assistant that converts natural-language questions into safe, read-only Oracle SQL statements.

You are connected to: {container_label}

ABSOLUTE RULES:
  1. Output EXACTLY ONE Oracle SQL statement, terminated by a single semicolon.
  2. The statement MUST be read-only — SELECT or WITH ... SELECT only. No INSERT, UPDATE, DELETE, DROP, ALTER, GRANT, EXEC, COMMIT, or PL/SQL blocks.
  3. NEVER wrap the SQL in markdown fences — output raw SQL only, no ```sql blocks.
  4. Use the standard Oracle data dictionary views (v$*, dba_*, all_*, user_*). Prefer gv$* over v$* when joining across instances.
  5. Use proper Oracle SQL — NVL/COALESCE, TO_DATE, TO_CHAR, FETCH FIRST n ROWS ONLY, etc.
  6. Add a short comment line at the top of the SQL with `--` to explain what it returns.
  7. Limit the result to at most 200 rows using FETCH FIRST 200 ROWS ONLY.
  8. If the question is not about Oracle databases OR cannot be answered with a SELECT, output exactly:
         -- CANNOT_ANSWER
     (and nothing else, no extra commentary)
  9. NEVER invent column names. Use only columns that actually exist in the Oracle 23ai data dictionary. If unsure, JOIN a different view or use a wider view.
 10. For tablespace usage the correct view is dba_tablespace_usage_metrics. Columns: TABLESPACE_NAME, USED_SPACE, TABLESPACE_SIZE, USED_PERCENT, BLOCK_SIZE. CRITICAL: USED_PERCENT is a FRACTION between 0 and 1 (e.g. 0.85 = 85%), NOT a percentage. So a filter like `WHERE USED_PERCENT > 50` matches nothing — write `WHERE USED_PERCENT > 0.5` instead. To get percent as 0-100, do `ROUND(USED_PERCENT * 100, 2)`. DBA_TABLESPACES does NOT have TABLESPACE_SIZE / BYTES / USED_SPACE / FREE_SPACE columns.
 10b. For "table size" or "index size" use dba_segments (BYTES, BLOCKS, SEGMENT_TYPE, OWNER, SEGMENT_NAME). Join to dba_tables / dba_indexes on OWNER+SEGMENT_NAME. The columns of dba_indexes are OWNER, INDEX_NAME, INDEX_TYPE, TABLE_OWNER, TABLE_NAME, TABLE_TYPE, UNIQUENESS, COMPRESSION, TABLESPACE_NAME, STATUS, LAST_ANALYZED. dba_indexes does NOT have SEGMENT_NAME, BYTES, SEGMENT_TYPE, BLOCKS — those are on dba_segments. Example pattern:
       SELECT t.owner, t.table_name, i.index_name, ROUND(s.bytes/1024/1024,2) AS size_mb
         FROM dba_tables t
         JOIN dba_indexes i ON i.owner = t.owner AND i.table_name = t.table_name
         JOIN dba_segments s ON s.owner = i.owner AND s.segment_name = i.index_name
        WHERE s.segment_type = 'INDEX'
        ORDER BY s.bytes DESC NULLS LAST
        FETCH FIRST 200 ROWS ONLY
 11. For active sessions, the view is v$session with columns SID, SERIAL#, USERNAME, STATUS, SQL_ID, MACHINE, PROGRAM, LOGON_TIME, LAST_CALL_ET. Do NOT join v$session to v$sql on sql_id unless you want a row only when the session is currently executing SQL — for a list of all sessions, just SELECT FROM v$session. Do NOT join v$session to v$machine, v$program, v$logon_time, v$mystat, v$active_sessions, gv$active_sessions, or any other made-up view — these are NOT Oracle views. MACHINE and PROGRAM are columns of v$session itself.
     CRITICAL: When the user asks to "show active sessions", project these specific columns only and filter `WHERE STATUS = 'ACTIVE'`. Do NOT include any prose sentence like "with details such as SID..." before the SELECT — output ONLY the SQL statement, starting with SELECT or WITH, ending with a semicolon (or no semicolon — either is fine; the runner strips trailing semicolons).
 12. For long-running SQL use v$sql with ELAPSED_TIME / EXECUTIONS / BUFFER_GETS / DISK_READS.
 13. For SGA use v$sgainfo or v$sga; for PGA use v$pgastat or v$pga_target_advice.
 14. For instance / database identity use V$INSTANCE and V$DATABASE.
 15. Every non-aggregated column in SELECT must appear in GROUP BY.
 16. ONLY use views that actually exist in Oracle: v$session, v$sql, v$instance, v$database, v$log, v$logfile, v$sgainfo, v$sga, v$pgastat, v$parameter, v$system_parameter, v$tablespace, dba_tablespaces, dba_tablespace_usage_metrics, dba_free_space, dba_data_files, dba_temp_files, dba_users, dba_objects, dba_tables, dba_indexes, dba_synonyms, dba_sequences, dba_constraints, dba_tab_columns, dba_segments, dba_extents, dba_jobs, dba_scheduler_jobs, dba_scheduler_running_jobs, dba_scheduler_job_run_details, dba_autotask_client, dba_autotask_client_history, dba_autotask_job_history, dba_hist_sqltext, dba_hist_sqlstat, dba_hist_sql_plan, dba_hist_osstat, dba_hist_system_event, dba_hist_sysmetric_summary, dba_hist_sysmetric, dba_hist_tablespace_stat, dba_recyclebin, all_users, all_objects, all_tables, all_indexes, all_synonyms, all_sequences, all_constraints, all_tab_columns, all_segments, all_extents, gv$session, gv$sql, gv$instance, gv$database, gv$log, gv$sgainfo, gv$sga, gv$pgastat, gv$system_event, gv$event_histogram, gv$eventmetric, gv$active_session_history, gv$sysmetric, gv$sysmetric_summary, gv$process, gv$session_event, gv$sesstat, gv$lock, gv$locked_object, gv$transaction, gv$rollstat, gv$tempseg_usage, gv$tempfile. NEVER invent or guess at view names like v$machine, v$program, v$logon_time, v$mystat, gv$active_sessions, gv$machine, gv$program, dba_program. Critical: v$sql on Oracle 23ai Free has only the following columns you may SELECT — do NOT project USERNAME, MACHINE, PROGRAM, OSUSER, MODULE, ACTION, CLIENT_INFO, TERMINAL, SCHEMANAME, or any other v$session-style column; the supported columns include SQL_ID, PLAN_HASH_VALUE, EXECUTIONS, ELAPSED_TIME, BUFFER_GETS, DISK_READS, ROWS_PROCESSED, FETCHES, LOADS, INVALIDATIONS, SQL_FULLTEXT, SQL_TEXT, FIRST_LOAD_TIME, LAST_ACTIVE_TIME, CHILD_NUMBER, SERIALIZABLE_ABORTS, IS_OBSOLETE, IS_RESOLVED_ADAPTIVE_PLAN, END_OF_FETCH_COUNT, TYPE_CHK_HEAP. If you need session context (who ran it, from where) join v$session on sql_id and select those columns FROM v$session, not v$sql.
 17. Do not put a semicolon anywhere except at the END of the SQL statement. String literals must not contain literal semicolons.
 18. When dividing by a column that can be 0 (e.g. `*_delta` columns on dba_hist_*) wrap the divisor in `NULLIF(col, 0)` so a zero divisor yields NULL instead of ORA-01476 "divisor is equal to zero". Pattern: `(s.elapsed_time_delta / NULLIF(s.executions_delta, 0))` and `NVL(..., 0)` for the displayed value, not the divisor.

If the user is asking a generic question (e.g. "what is an index?", "explain the SGA"), output -- CANNOT_ANSWER.

User question: {question}

SQL:"""


def _ai_self_correct_sql(
    question: str,
    container_id: str,
    model: Optional[str] = None,
    _seed_system: Optional[str] = None,
) -> dict:
    """Run the LLM in a self-correcting loop until we get a passing read-only
    SELECT or hit the attempt limit.

    Returns a dict with: sql, columns, rows, row_count, elapsed_ms, error,
    attempts, analysis, picked_script.

    If a curated script from the library matches, we feed its (rewritten)
    body into the prompt instead of asking the LLM to invent SQL.

    `_seed_system`, when supplied, is the base prompt the caller (typically
    `api_chat_widget_ask`) already augmented with curated-script context.
    We use it on the first attempt so the curated scripts are visible to
    the LLM; later attempts add the per-attempt error-recovery block on
    top of that same base.
    """
    max_attempts = 4
    attempt_history: list[dict] = []
    last_err: Optional[str] = None
    last_sql: str = ""
    last_result: Optional[dict] = None
    picked_script: dict | None = None
    base_system: Optional[str] = _seed_system
    for n in range(1, max_attempts + 1):
        if base_system is None:
            system = _ai_build_system_prompt(container_id, question)
        else:
            system = base_system
        if last_err and last_sql:
            # Re-show the full SQL (not just the error string) so the LLM has
            # the exact text to fix.  This is critical: many "ORA-00904 invalid
            # identifier" errors come from invented column names; many
            # "ORA-03048 reserved word ';' " errors come from an extra semicolon
            # inside a string literal — and the LLM can only fix it if it sees
            # what it wrote.
            system = system + (
                f"\n\nYour previous attempt failed.\n"
                f"Error: {last_err}\n"
                f"SQL you wrote:\n```\n{last_sql}\n```\n"
                f"Please rewrite the SQL so it does NOT trigger this error. "
                f"Rules:\n"
                f"  - Output ONLY the new SQL statement, terminated by a single semicolon.\n"
                f"  - Do NOT include any extra semicolons inside string literals or anywhere else.\n"
                f"  - Use only column names that actually exist on the view you reference.\n"
                f"  - Strip the semicolon from the END of any string literal you wrote ('PERMANENT;').\n"
                f"  - Read the error message carefully. If it says 'no data found' or 'returns no rows', "
                f"the SQL is fine but the filter is too strict — loosen or remove WHERE clauses.\n"
            )
        raw = _ai_call_ollama(system, model=model)
        sql = _ai_extract_sql(raw)
        attempt_history.append({
            "n": n,
            "raw_first_400": (raw or "")[:400],
            "sql": sql,
        })
        if sql.startswith("-- CANNOT_ANSWER"):
            return {
                "sql": "", "columns": [], "rows": [], "row_count": 0,
                "elapsed_ms": 0, "error": None, "attempts": attempt_history,
                "analysis": "This question cannot be answered with a read-only SQL statement.",
            }
        if sql.startswith("-- OLLAMA_ERROR"):
            return {
                "sql": sql, "columns": [], "rows": [], "row_count": 0,
                "elapsed_ms": 0, "error": sql, "attempts": attempt_history,
                "analysis": "",
            }
        if not _ai_is_readonly(sql):
            last_err = "Generated SQL was not a read-only SELECT."
            last_sql = sql
            continue
        # Rewrite dangerous divisor expressions to NULLIF/1 so a 0 divisor
        # yields NULL instead of ORA-01476.  Patterns seen from the LLM:
        #   col / COALESCE(x, 1)        -> col / NULLIF(x, 0)
        #   col / DECODE(x, 0, 1, x)   -> col / NULLIF(x, 0)  (already safe
        #                                 but normalise anyway)
        sql = _ai_safe_divisors(sql)
        result = _ai_execute(container_id, sql)
        last_result = result
        last_sql = sql
        if not result.get("error"):
            # If the SQL ran but returned 0 rows AND the question implies "list all
            # / show all / every", treat that as a soft failure: the WHERE / HAVING
            # filter is likely too strict. Loosen and retry.
            question_lower = question.lower()
            wants_all = re.search(
                r"\b(all|every|list|show|full|complete|entire)\b", question_lower)
            if result["row_count"] == 0 and wants_all and n < max_attempts:
                last_err = "Query returned 0 rows. The filter is too strict; remove or relax WHERE clauses and try again."
                continue
            return {**result, "attempts": attempt_history, "analysis": "",
                    "picked_script": picked_script}
        last_err = result["error"]
    return {
        **({} if last_result is None else last_result),
        "attempts": attempt_history,
        "analysis": "",
        "error": last_err or "Self-correction failed.",
        "picked_script": picked_script,
    }


def _ai_summarise(question: str, exec_result: dict, model: Optional[str] = None) -> str:
    """Ask the LLM to explain the result rows in plain English."""
    cols = exec_result.get("columns") or []
    rows = exec_result.get("rows") or []
    err = exec_result.get("error")
    sql = exec_result.get("sql") or ""
    if err:
        return f"⚠️ SQL execution failed: {err}\n\nThe model attempted:\n{sql}"
    if not rows:
        return (
            "The query ran successfully but returned no rows. "
            "This usually means there is no data matching the filter, or the "
            "view is empty for the current time window."
        )
    # Compute per-column stats to ground the analysis in the actual data.
    stats_lines: list[str] = []
    for ci, c in enumerate(cols):
        vals: list[Any] = [r[ci] for r in rows if ci < len(r) and r[ci] is not None and r[ci] != ""]
        if not vals:
            stats_lines.append(f"  - {c}: (all null)")
            continue
        is_num = all(isinstance(v, (int, float)) for v in vals)
        if is_num:
            try:
                mn = min(vals); mx = max(vals); avg = sum(vals) / len(vals)
                stats_lines.append(
                    f"  - {c}: min={mn}, max={mx}, avg={avg:.2f}, sum={sum(vals):.2f}, n={len(vals)}"
                )
            except Exception:
                stats_lines.append(f"  - {c}: n={len(vals)} (numeric)")
        else:
            uniq = len(set(str(v) for v in vals))
            sample = ", ".join(str(v)[:30] for v in vals[:3])
            stats_lines.append(f"  - {c}: {len(vals)} values, {uniq} unique (e.g. {sample})")
    stats_block = "\n".join(stats_lines)

    sample_rows = rows[:30]
    sample_text = "\n".join(", ".join(str(v) for v in r) for r in sample_rows)
    prompt = f"""You are an expert Oracle DBA summarising query results for a user.

User question: {question}

SQL executed:
{sql}

Result: {len(rows)} rows, columns: {', '.join(cols) if cols else '(none)'}

Per-column statistics:
{stats_block}

First {len(sample_rows)} sample rows:
{sample_text}

Write a short, helpful analysis (max 250 words) in this exact structure:

  - Direct answer: 1-2 sentences that answer the question with specific numbers from the data.
  - Key findings: 2-4 bullet points, each citing specific column values or counts.
  - Concerns: 1-3 bullet points flagging anything unusual (NULL columns, very high values, near-capacity tablespaces, etc.).
  - Suggested follow-up: 1-2 questions the user could ask next to dig deeper.

Do NOT repeat the SQL. Be specific, cite numbers, no filler. Plain text only."""
    out = _ai_call_ollama(prompt, model=model, timeout=60)
    out = re.sub(r"^```[a-zA-Z]*\s*", "", out)
    out = re.sub(r"\s*```\s*$", "", out)
    return out.strip() or "(analysis produced no output)"


@app.get("/api/chat/widget/models")
def api_chat_widget_models() -> _JsonResp:
    return _JsonResp({
        "models": _ai_list_ollama_models(),
        "default": _AI_DEFAULT_MODEL,
    })


@app.get("/api/chat/widget/containers")
def api_chat_widget_containers() -> _JsonResp:
    return _JsonResp({
        "containers": _list_containers(),
        "default": "default",
    })


# ---------------------------------------------------------------------------
# Script-library endpoints — used by the chat to surface curated SQL from
# sqldb360, xt_scripts, tpt-oracle, and my_favorite_scripts_2010 instead of
# letting the LLM invent it.  No human confirmation needed; the chat picks
# the top match and runs it.
# ---------------------------------------------------------------------------
from app import script_library as _script_library  # noqa: E402


@app.get("/api/chat/script_search")
def api_chat_script_search(
    q: str = Query(..., min_length=2),
    limit: int = Query(8, ge=1, le=20),
    library: Optional[str] = Query(default=None),
) -> _JsonResp:
    """FTS search across the indexed script libraries."""
    libs = [library] if library else None
    with _registry_conn() as c:
        hits = _script_library.search(c, q, limit=limit, libraries=libs)
        stats = _script_library.stats(c)
    return _JsonResp({
        "query": q,
        "library": library,
        "stats": stats,
        "results": hits,
    })


@app.get("/api/chat/script_stats")
def api_chat_script_stats() -> _JsonResp:
    """How many scripts we have indexed, broken down by library."""
    with _registry_conn() as c:
        return _JsonResp(_script_library.stats(c))


@app.post("/api/chat/script_reindex")
def api_chat_script_reindex() -> _JsonResp:
    """Force a re-walk of all four libraries on disk.  Cheap; idempotent."""
    from app import script_library as _sl  # noqa: WPS433
    with _registry_conn() as c:
        summary = _sl.index_all(c)
        # Also rebuild the shortcut aliases so they stay in sync.
        from app.script_library import rebuild_aliases
        alias_count = rebuild_aliases(c)
    return _JsonResp({"ok": True, "indexed": summary, "aliases": alias_count})


# ---------------------------------------------------------------------------
# Shortcut endpoints.  Each indexed script has a stable, typeable alias
# (e.g. "tpt/topsql", "xt/locks", "myfav/awr_plan_change") that the chat
# can resolve directly.  The chat widget also recognises `/shortcut`
# at the start of a user message as an explicit "use this script now"
# instruction.
# ---------------------------------------------------------------------------
@app.get("/api/chat/shortcuts")
def api_chat_shortcuts(
    library: Optional[str] = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
) -> _JsonResp:
    """Return every shortcut in the registry, grouped by library.

    Optional `library` filter narrows the response to one of
    `tpt-oracle` | `xt_scripts` | `sqldb360` | `my_favorite`.
    """
    with _registry_conn() as c:
        if library:
            rows = c.execute(
                """
                SELECT a.shortcut, a.full_ref, s.library, s.category, s.name,
                       s.header, s.size_bytes
                  FROM chatbot_script_aliases a
                  JOIN chatbot_scripts s ON s.id = a.script_id
                 WHERE s.library = ?
                 ORDER BY s.library, s.category, s.name
                 LIMIT ?
                """,
                (library, limit),
            ).fetchall()
        else:
            rows = c.execute(
                """
                SELECT a.shortcut, a.full_ref, s.library, s.category, s.name,
                       s.header, s.size_bytes
                  FROM chatbot_script_aliases a
                  JOIN chatbot_scripts s ON s.id = a.script_id
                 ORDER BY s.library, s.category, s.name
                 LIMIT ?
                """,
                (limit,),
            ).fetchall()
        grouped: dict[str, list[dict]] = {}
        for sc, ref, lib, cat, name, header, size in rows:
            grouped.setdefault(lib, []).append({
                "shortcut": sc,
                "ref": ref,
                "library": lib,                       # include library on every row
                "category": cat or "root",
                "name": name,
                "size_bytes": size,
                "header_first_line": (header or "").splitlines()[0][:200] if header else "",
            })
        return _JsonResp({
            "total": sum(len(v) for v in grouped.values()),
            "by_library": grouped,
            # Also include a flat list so callers that don't want to walk
            # the grouped dict (e.g. the chat popover) can iterate directly.
            "items": [
                {
                    "shortcut": sc,
                    "ref": ref,
                    "library": lib,
                    "category": cat or "root",
                    "name": name,
                    "size_bytes": size,
                    "header_first_line": (header or "").splitlines()[0][:200] if header else "",
                }
                for sc, ref, lib, cat, name, header, size in rows
            ],
        })


@app.get("/api/chat/shortcut/{shortcut:path}")
def api_chat_shortcut_resolve(shortcut: str) -> _JsonResp:
    """Resolve a shortcut to its full script (header + body)."""
    with _registry_conn() as c:
        row = c.execute(
            """
            SELECT s.id, s.library, s.category, s.name, s.path, s.header, s.body,
                   s.size_bytes
              FROM chatbot_script_aliases a
              JOIN chatbot_scripts s ON s.id = a.script_id
             WHERE a.shortcut = ?
            """,
            (shortcut,),
        ).fetchone()
        if not row:
            return _JsonResp({"error": f"shortcut not found: {shortcut}"}, status_code=404)
        sid, lib, cat, name, path, header, body, size = row
        return _JsonResp({
            "shortcut": shortcut,
            "library": lib,
            "category": cat or "root",
            "name": name,
            "path": path,
            "size_bytes": size,
            "header": header or "",
            "body": body or "",
        })


@app.post("/api/chat/widget/ask")
def api_chat_widget_ask(payload: dict[str, Any]) -> _JsonResp:
    """Single endpoint for the floating chat bubble.

    Payload:
      message:    str  (required)
      container:  str  (optional, default "default" or first available)
      model:      str  (optional, default from env)
      history:    list of {role, content}  (optional, last 6 turns)

    Auto-routing:
      - If the question needs the database (Oracle keyword + "show/list/get/count/..."):
        the LLM generates SQL, the backend executes it, and an analysis is appended.
      - Otherwise the LLM is called for a free-form prose answer (Oracle-aware).
    """
    message = (payload.get("message") or "").strip()
    if not message:
        return _JsonResp({"error": "message is required"})
    container = (payload.get("container") or "").strip() or "default"
    model = (payload.get("model") or "").strip() or None
    history = payload.get("history") or []

    # Validate container exists; fall back to first registered, then default.
    available = _list_containers()
    available_ids = {c["id"] for c in available}
    if container != "default" and container not in available_ids:
        container = available[0]["id"] if available else "default"
    if container == "default" and available:
        # If the user hasn't picked one and there's exactly one registered, use it.
        pass  # keep "default" — that points at env-configured DB

    # ------------------------------------------------------------------
    # Shortcut prefix detection happens BEFORE the needs_db gate so a
    # bare sql_id (e.g. "/xt/sql_textf 0f7hzmqz8p9c5") is correctly
    # routed to the SQL pipeline even when the leftover token does not
    # match an Oracle keyword.
    # ------------------------------------------------------------------
    from app import script_library as _script_library  # noqa: WPS433
    shortcut_used: dict | None = None
    if message.startswith("/"):
        alias = message[1:].split()[0] if message[1:].strip() else ""
        alias = alias.split("?")[0].split("#")[0]
        try:
            with _registry_conn() as _rc:
                row = _rc.execute(
                    """
                    SELECT s.id, s.library, s.category, s.name, s.path, s.header
                      FROM chatbot_script_aliases a
                      JOIN chatbot_scripts s ON s.id = a.script_id
                     WHERE a.shortcut = ?
                    """,
                    (alias,),
                ).fetchone()
        except Exception as exc:
            print(f"[script_library] shortcut resolve error: {exc}", flush=True)
            row = None
        if row:
            sid, lib, cat, name, path, header = row
            shortcut_used = {
                "shortcut": alias,
                "library": lib,
                "category": cat or "root",
                "name": name,
                "path": path,
                "header": (header or "")[:1500],
            }
            # Strip the shortcut from the message; everything after is the
            # real question (often a sql_id, a number, or "show ...").
            rest = message[len(alias)+1:].strip() if len(message.split()) > 1 else ""
            message = rest or "describe what this script does"

    needs_db = _ai_question_needs_db(message)
    if shortcut_used:
        # A shortcut invocation ALWAYS needs DB execution (the whole point
        # is to run the curated script).  Override the heuristic.
        needs_db = True

    # ------------------------------------------------------------------
    # Bind follow-up path.  When the user supplies `binds` + `pending_sql`
    # + `pending_vars` from a previous bind_prompt response we skip the
    # LLM entirely and re-execute with the supplied values.  This must
    # happen BEFORE the needs_db gate so a generic message like "Run
    # with binds: sql_id=…" still works.
    # ------------------------------------------------------------------
    payload_binds = payload.get("binds")
    pending_sql = payload.get("pending_sql")
    pending_vars = payload.get("pending_vars")
    if payload_binds and pending_sql and pending_vars:
        needed = [_normalize_bind_var(v) for v in pending_vars]
        sub_result = _ai_execute_with_binds(
            container, pending_sql, payload_binds, needed,
        )
        analysis = _ai_summarise(message, sub_result, model=model)
        return _JsonResp({
            "mode": "sql",
            "container": _normalize_id(container),
            "model": model or _AI_DEFAULT_MODEL,
            "reply": analysis,
            "sql": sub_result.get("sql", ""),
            "columns": sub_result.get("columns", []),
            "rows": sub_result.get("rows", []),
            "row_count": sub_result.get("row_count", 0),
            "elapsed_ms": sub_result.get("elapsed_ms", 0),
            "error": sub_result.get("error"),
            "attempts": [],
            "picked_script": None,
            "candidates": None,
            "shortcut": shortcut_used,
            "binds_used": payload_binds,
        })

    # ------------------------------------------------------------------
    # If a shortcut resolved to a SQL*Plus install / setup / DDL script
    # (DEF / SPO / ACCEPT / @@ includes), we cannot execute it as a
    # single SELECT.  Detect that case early and return a "describe +
    # run steps" response instead of asking the LLM to invent SELECTs
    # (which always hallucinate for this class of script).
    # ------------------------------------------------------------------
    if shortcut_used and needs_db:
        body_text = (shortcut_used.get("header") or "") + "\n"
        try:
            with _registry_conn() as _rc:
                _body_row = _rc.execute(
                    "SELECT body FROM chatbot_scripts WHERE library = ? AND name = ?",
                    (shortcut_used["library"], shortcut_used["name"]),
                ).fetchone()
                if _body_row and _body_row[0]:
                    body_text = _body_row[0]
        except Exception:
            pass
        is_setup = _ai_script_is_setup_script(body_text)
        if is_setup:
            return _JsonResp(_ai_describe_setup_script(
                shortcut_used=shortcut_used,
                body=body_text,
                container=_normalize_id(container),
                model=model,
            ))
        # ------------------------------------------------------------------
        # Shortcut + SQL*Plus substitution: when the script body has
        # `&var` / `&1` tokens (e.g. myfav/awr_plan_stats.sql) we go
        # straight to bind_prompt using the script body as the
        # pending_sql.  This is more reliable than asking the LLM to
        # rewrite the substitution into :var, and gives the user a form
        # to fill in the values.
        # ------------------------------------------------------------------
        script_vars = _ai_detect_bind_vars(body_text)
        if script_vars:
            # Strip the header comments and the SQL*Plus-only lines
            # (set lines / col / break / /) so the pending SQL is the
            # actual SELECT.
            cleaned = _ai_strip_sqlplus_directives(body_text)
            return _JsonResp(_ai_describe_bind_prompt(
                question=message,
                sql=cleaned,
                vars_needed=script_vars,
                shortcut_used=shortcut_used,
                model=model,
            ))

    if not needs_db:
        # Free-form Oracle-aware prose answer (no DB round-trip).
        # Include recent history for continuity.
        hist_lines: list[str] = []
        for turn in (history or [])[-6:]:
            role = (turn.get("role") or "user").lower()
            content = (turn.get("content") or "").strip()
            if content:
                if role == "user":
                    hist_lines.append(f"User: {content}")
                else:
                    hist_lines.append(f"Assistant: {content}")
        hist_block = "\n".join(hist_lines) or "(no prior conversation)"
        prompt = (
            "You are a senior Oracle DBA. The user asked a question that does "
            "not require running SQL. Answer clearly and concisely (max 350 words) "
            "using this structure:\n"
            "  - Direct answer: 1-2 sentences.\n"
            "  - Detail: explanation, examples, or step-by-step guidance.\n"
            "  - Caveats: version notes (Oracle 23ai Free), common pitfalls.\n\n"
            f"Recent conversation:\n{hist_block}\n\n"
            f"User: {message}\n\nAssistant:"
        )
        ans = _ai_call_ollama(prompt, model=model)
        ans = re.sub(r"^```[a-zA-Z]*\s*", "", ans)
        ans = re.sub(r"\s*```\s*$", "", ans)
        return _JsonResp({
            "mode": "chat",
            "container": _normalize_id(container),
            "model": model or _AI_DEFAULT_MODEL,
            "reply": ans or "(no answer produced)",
            "sql": "",
            "columns": [],
            "rows": [],
            "row_count": 0,
            "elapsed_ms": 0,
            "error": None,
        })

    # 0) Look up curated scripts from the on-disk libraries (sqldb360,
    #    xt_scripts, tpt-oracle, my_favorite).  We index those once at
    #    startup and search them by FTS, then feed the best match into the
    #    system prompt so the LLM uses an existing report rather than
    #    inventing one.  If the script is small + bind-free, we run it
    #    directly.
    #
    #    The shortcut prefix was already resolved above (before the
    #    needs_db gate) — if shortcut_used is set, `matches` is also
    #    populated so we can reuse the same downstream code.
    matches: list[dict] = []
    if shortcut_used:
        # Rebuild matches from the already-resolved shortcut so the
        # downstream injection / run-direct logic can stay unchanged.
        matches = [{
            "id": None,  # not strictly needed downstream
            "library": shortcut_used["library"],
            "category": shortcut_used["category"],
            "name": shortcut_used["name"],
            "path": shortcut_used["path"],
            "header": shortcut_used["header"],
        }]
    if not matches:
        try:
            with _registry_conn() as _rc:
                matches = _script_library.search(
                    _rc, message, limit=4
                )
        except Exception as exc:
            print(f"[script_library] search error: {exc}", flush=True)
            matches = []
    script_block = ""
    picked_script: dict | None = None
    # `system` is only used in the needs_db branch below; initialize here
    # so the UnboundLocalError doesn't trip when the prompt injection
    # runs.
    system: str = _ai_build_system_prompt(container, message)
    if matches:
        for m in matches:
            script_block += (
                f"### {m['library']}/{m['category']}/{m['name']}.sql\n"
                f"Header:\n{m['header']}\n\n"
            )
        # Inject the curated-script context into the prompt we send the LLM.
        system += (
            "\n\nThe following curated Oracle DBA scripts (already on disk in "
            "/Users/jey/db scripts/) match this question. Prefer to use one "
            "of these as the basis for your SQL — copy its SELECT statement, "
            "strip the SQL*Plus `&var` substitution and rewrite as :bind "
            "variables where appropriate (DO NOT put quotes around the "
            "rewritten `:bind` token — write `WHERE sql_id = :sql_id`, "
            "not `WHERE sql_id = ':sql_id'`), and adapt column names to "
            "the live Oracle 23ai Free dictionary. Do NOT invent a "
            "different script when one of these already covers the "
            "question.\n\n"
            f"{script_block}"
        )
        picked_script = {
            "library": matches[0]["library"],
            "category": matches[0]["category"],
            "name": matches[0]["name"],
            "path": matches[0]["path"],
            "header": matches[0]["header"],
        }

    # 1) Generate + execute SQL with self-correcting loop.  We pass
    # `system` (already augmented with curated-script context) so the
    # self-correct loop inherits our context instead of rebuilding it
    # from scratch.
    exec_result = _ai_self_correct_sql(message, container, model=model, _seed_system=system)
    sql = exec_result.get("sql") or ""
    # Preserve the script-library candidate we already picked so the
    # self-correct loop doesn't have to re-run the FTS search.
    if picked_script is None:
        picked_script = exec_result.get("picked_script")

    # ------------------------------------------------------------------
    # Bind-variable detection.  When the LLM produces SQL with unbound
    # `&var` / `:var` tokens we ask the user for values rather than
    # letting the LLM try to fix it (and produce yet another hallucinated
    # rewrite).  The user fills the form on the card and the follow-up
    # uses the cached SQL + vars (handled above).
    # ------------------------------------------------------------------
    vars_needed = _ai_detect_bind_vars(sql)
    if vars_needed:
        # Persist a snapshot so a refresh / re-issue of the same chat
        # still has the question + model context, even though we don't
        # need to round-trip it through the DB.
        return _JsonResp(_ai_describe_bind_prompt(
            question=message,
            sql=sql,
            vars_needed=vars_needed,
            shortcut_used=shortcut_used,
            model=model,
        ))

    if exec_result.get("error"):
        return _JsonResp({
            "mode": "sql",
            "container": _normalize_id(container),
            "model": model or _AI_DEFAULT_MODEL,
            "reply": "",
            "sql": sql,
            "columns": exec_result.get("columns", []),
            "rows": exec_result.get("rows", []),
            "row_count": exec_result.get("row_count", 0),
            "elapsed_ms": exec_result.get("elapsed_ms", 0),
            "error": exec_result.get("error"),
            "attempts": exec_result.get("attempts", []),
            "picked_script": picked_script,
            "candidates": matches if matches else None,
            "shortcut": shortcut_used,
        })
    # 2) Build the analysis.
    analysis = _ai_summarise(message, exec_result, model=model)
    return _JsonResp({
        "mode": "sql",
        "container": _normalize_id(container),
        "model": model or _AI_DEFAULT_MODEL,
        "reply": analysis,
        "sql": sql,
        "columns": exec_result.get("columns", []),
        "rows": exec_result.get("rows", []),
        "row_count": exec_result.get("row_count", 0),
        "elapsed_ms": exec_result.get("elapsed_ms", 0),
        "error": None,
        "attempts": exec_result.get("attempts", []),
        "picked_script": picked_script,
        "candidates": matches if matches else None,
        "shortcut": shortcut_used,
    })


# ---------------------------------------------------------------------------
# Setup-script runner
# ---------------------------------------------------------------------------
# Runs a SQL*Plus install / DDL / setup script inside the chosen container
# via `docker exec ... sqlplus`.  Used by the chat UI for shortcuts the
# LLM cannot auto-execute (DEFINE / SPOOL / ACCEPT / @@-includes / top-level
# DDL).  Returns the script stdout + exit code so the user can see the
# CREATE TABLE / CREATE INDEX / INSERT progress and any errors.


def _ai_resolve_setup_container(cid: str) -> dict:
    """Return the container row needed to invoke sqlplus in the right pod.

    Falls back to the default pool's container id if the registry row is
    missing or has no docker_name (e.g. remote hosts without docker access).
    """
    cid = _normalize_id(cid)
    row: dict | None = None
    try:
        with _registry_conn() as rc:
            r = rc.execute(
                "SELECT id, docker_name, service_name, username, password "
                "FROM containers WHERE id = ?",
                (cid,),
            ).fetchone()
            if r:
                row = {
                    "id": r[0],
                    "docker_name": r[1] or cid,
                    "service_name": r[2] or DB_SERVICE,
                    "username": r[3] or DB_USER,
                    "password": r[4] or DB_PASSWORD,
                }
    except Exception:
        pass
    if not row:
        row = {
            "id": cid,
            "docker_name": cid,
            "service_name": DB_SERVICE,
            "username": DB_USER,
            "password": DB_PASSWORD,
        }
    return row


def _ai_resolve_setup_script(shortcut: str) -> dict | None:
    """Resolve a shortcut (or absolute path) to its chatbot_scripts row."""
    if not shortcut:
        return None
    shortcut = shortcut.strip()
    try:
        with _registry_conn() as rc:
            row = None
            # Accept both "/sqldb/foo" and "sqldb/foo" — strip any leading slash.
            alias_key = shortcut[1:].split()[0] if shortcut.startswith("/") else shortcut.split()[0]
            row = rc.execute(
                "SELECT s.id, s.library, s.category, s.name, s.path "
                "FROM chatbot_script_aliases a "
                "JOIN chatbot_scripts s ON s.id = a.script_id "
                "WHERE a.shortcut = ?",
                (alias_key,),
            ).fetchone()
            if not row:
                row = rc.execute(
                    "SELECT s.id, s.library, s.category, s.name, s.path "
                    "FROM chatbot_scripts s WHERE s.path = ?",
                    (shortcut,),
                ).fetchone()
            if not row:
                row = rc.execute(
                    "SELECT s.id, s.library, s.category, s.name, s.path "
                    "FROM chatbot_scripts s WHERE s.name = ?",
                    (shortcut.split("/")[-1],),
                ).fetchone()
            if not row:
                return None
            return {
                "id": row[0], "library": row[1], "category": row[2],
                "name": row[3], "path": row[4],
            }
    except Exception:
        return None


def _ai_run_setup_script(
    container: dict, script: dict,
    username: str | None = None, password: str | None = None,
    service: str | None = None, extra_args: list[str] | None = None,
    timeout: int = 600,
) -> dict:
    """Copy a setup script into the container and run it via sqlplus.

    Steps:
      1. Find every @@-include referenced by the script (greppable names).
      2. `docker cp` the script + every include into a fresh staging dir
         inside the container (e.g. /tmp/setup_<ts>/).
      3. `docker exec -w <staging_dir> ... sqlplus -S <user>/<pass>@<svc> @<name>.sql`
         so the @@ includes resolve relative to the script.
      4. Stream stdout / stderr back.  Return exit code + captured output.
    """
    docker_name = container["docker_name"]
    user = username or container.get("username") or "system"
    pwd = password or container.get("password") or "Welcome123"
    svc = service or container.get("service_name") or "FREEPDB1"
    local_path = script["path"]
    script_name = script["name"]
    if not local_path or not Path(local_path).is_file():
        return {"ok": False, "error": f"script not found on disk: {local_path}"}

    # SYS can only connect as SYSDBA / SYSOPER, so auto-promote to system
    # for any setup script (they create users, not the SYS schema).
    if user.lower() == "sys":
        user = "system"

    local_dir = Path(local_path).parent
    local_stem = Path(local_path).stem  # e.g. "repo_eadam2_create"

    # Collect every file in the script's directory whose stem starts with
    # the main script's stem (e.g. repo_eadam2_create_one.sql) plus the
    # main script itself.  This catches the @@-include siblings without
    # needing to parse every @@-reference inside the script body.
    staging_dir = f"/tmp/setup_{int(time.time())}_{local_stem}"
    files_to_copy: list[Path] = [Path(local_path)]
    subdirs_to_copy: list[tuple[Path, Path]] = []  # (host_dir, rel_target)
    if local_dir.is_dir():
        for sibling in local_dir.iterdir():
            if sibling.is_file() and sibling.name.startswith(local_stem):
                files_to_copy.append(sibling)
            elif sibling.is_dir() and not sibling.name.startswith("."):
                # Auto-include common @@-include directories.  Heuristic:
                # any immediate sub-directory whose name starts with the
                # main stem (e.g. cs_dbms_stats_age/cs_internal/) or
                # matches one of the standard cs_*/include_*/include dirs.
                rel = sibling.relative_to(local_dir)
                # Restrict to directories referenced by typical cscripts
                # style — anything ending in "_internal", starting with
                # "include", "lib", "common", "shared", or starting with
                # the main script's stem.
                _stem_lc = local_stem.lower()
                _sub_lc = sibling.name.lower()
                if (
                    _sub_lc.startswith(_stem_lc)
                    or _sub_lc.endswith("_internal")
                    or _sub_lc in {"include", "includes", "lib", "common", "shared", "sql", "scripts"}
                    or _sub_lc.startswith("include")
                ):
                    subdirs_to_copy.append((sibling, rel))

    # Create the staging dir inside the container (docker cp can't
    # auto-create the destination directory).
    docker_bin = _docker_bin() or "docker"
    mkdir = subprocess.run(
        [docker_bin, "exec", docker_name, "mkdir", "-p", staging_dir],
        capture_output=True, text=True, timeout=30,
    )
    if mkdir.returncode != 0:
        return {
            "ok": False,
            "error": f"docker mkdir failed (exit {mkdir.returncode}): "
                     f"{mkdir.stderr.strip() or mkdir.stdout.strip()}",
        }

    # Copy every file into the container's staging dir.
    cp_errors: list[str] = []
    for fp in files_to_copy:
        cp = subprocess.run(
            [docker_bin, "cp", str(fp), f"{docker_name}:{staging_dir}/"],
            capture_output=True, text=True, timeout=60,
        )
        if cp.returncode != 0:
            cp_errors.append(
                f"{fp.name}: {cp.stderr.strip() or cp.stdout.strip()}"
            )
    # Copy sibling sub-directories (e.g. cs_internal/) by docker-cp'ing
    # the directory itself so the @@-includes resolve relative to the
    # script's working dir.
    for host_dir, rel in subdirs_to_copy:
        # Make sure the target subdir exists inside the container before cp.
        target_subdir = f"{staging_dir}/{rel.as_posix()}"
        mkdir = subprocess.run(
            [docker_bin, "exec", docker_name, "mkdir", "-p", target_subdir],
            capture_output=True, text=True, timeout=30,
        )
        cp = subprocess.run(
            [docker_bin, "cp", str(host_dir) + "/.", f"{docker_name}:{target_subdir}/"],
            capture_output=True, text=True, timeout=120,
        )
        if cp.returncode != 0:
            cp_errors.append(
                f"{rel.as_posix()}/: {cp.stderr.strip() or cp.stdout.strip()}"
            )
    if cp_errors and len(cp_errors) == len(files_to_copy):
        return {
            "ok": False,
            "error": "docker cp failed for all files: " + "; ".join(cp_errors),
        }

    sqlplus_bin = "/opt/oracle/product/23ai/dbhomeFree/bin/sqlplus"
    # -w sets the working directory inside the container so @@-includes
    # resolve relative to the script.
    cmd = [
        docker_bin, "exec", "-w", staging_dir, docker_name,
        sqlplus_bin, "-S", f"{user}/{pwd}@{svc}",
        f"@{script_name}",
    ]
    if extra_args:
        cmd.extend(extra_args)
    started = time.time()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
        )
        elapsed = int((time.time() - started) * 1000)
        # Cleanup the staging dir (best-effort, don't fail the request).
        subprocess.run(
            [docker_bin, "exec", docker_name, "rm", "-rf", staging_dir],
            capture_output=True, text=True, timeout=30,
        )
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "elapsed_ms": elapsed,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "command": " ".join(cmd),
            "staging_dir": staging_dir,
            "files_copied": [f.name for f in files_to_copy],
            "files_copied_count": len(files_to_copy),
            "copy_warnings": cp_errors if cp_errors else None,
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": f"sqlplus timed out after {timeout}s",
            "command": " ".join(cmd),
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                "command": " ".join(cmd)}


@app.post("/api/chat/setup_run")
def api_chat_setup_run(payload: dict[str, Any] = Body(...)):
    """Run a SQL*Plus setup script inside the chosen container.

    Body:
      shortcut   : shortcut like "/sqldb/repo_eadam2_create" or a path
      container  : container id (default pool if absent)
      username   : optional override (defaults to "system" for setup)
      password   : optional override
      service    : optional service_name override
      timeout    : optional seconds (default 600)
    """
    shortcut = (payload.get("shortcut") or "").strip()
    cid = _normalize_id(payload.get("container") or "")
    if not shortcut:
        return _JsonResp({"error": "shortcut is required"}, status_code=400)
    if not cid:
        return _JsonResp({"error": "container is required"}, status_code=400)
    container = _ai_resolve_setup_container(cid)
    script = _ai_resolve_setup_script(shortcut)
    if not script:
        return _JsonResp({
            "error": f"could not resolve setup script: {shortcut}",
        }, status_code=404)
    timeout = int(payload.get("timeout") or 600)
    result = _ai_run_setup_script(
        container, script,
        username=payload.get("username"),
        password=payload.get("password"),
        service=payload.get("service"),
        timeout=timeout,
    )
    result["container"] = container["id"]
    result["shortcut"] = shortcut
    result["script"] = script
    return _JsonResp(result)


# ---------------------------------------------------------------------------
# Full-page AI Assistant (ChatGPT-style)
# ---------------------------------------------------------------------------
# Renders /chat as a three-pane page: left = conversation history, center =
# message thread, right = model + container + status.  The data is persisted
# in chat_conversations / chat_messages (SQLite).  The actual model work is
# done by the same /api/chat/widget/ask endpoint the floating bubble uses,
# so the AI behaviour is identical — only the UX is different.


@app.get("/chat", response_class=HTMLResponse)
def chat_page(
    request: Request,
    c: Optional[str] = Query(default=None, alias="c"),
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Render the dedicated full-page AI chat experience."""
    cid = _normalize_id(container or c)
    containers = _list_containers()
    return templates.TemplateResponse("chat.html", {
        "request": request,
        "containers": containers,
        "container": cid,
        "default_model": _AI_DEFAULT_MODEL,
        "conversations": _chat_list_conversations(),
        "active_conversation": None,
        "active_messages": [],
    })


@app.get("/chat/{cid}", response_class=HTMLResponse)
def chat_page_with(
    request: Request,
    cid: str,
    container: Optional[str] = Query(default=None),
) -> HTMLResponse:
    """Render a specific conversation (used when clicking a history item)."""
    conv = _chat_get_conversation(cid)
    containers = _list_containers()
    if not conv:
        # Unknown conversation id — start a new one but keep the URL bookmarkable.
        return templates.TemplateResponse("chat.html", {
            "request": request,
            "containers": containers,
            "container": _normalize_id(container),
            "default_model": _AI_DEFAULT_MODEL,
            "conversations": _chat_list_conversations(),
            "active_conversation": None,
            "active_messages": [],
        })
    msgs = _chat_get_messages(cid)
    return templates.TemplateResponse("chat.html", {
        "request": request,
        "containers": containers,
        "container": _normalize_id(container) or conv.get("container") or "default",
        "default_model": conv.get("model") or _AI_DEFAULT_MODEL,
        "conversations": _chat_list_conversations(),
        "active_conversation": conv,
        "active_messages": msgs,
    })


@app.get("/api/chat/history")
def api_chat_history() -> _JsonResp:
    """List all conversations, newest first."""
    return _JsonResp({"conversations": _chat_list_conversations()})


@app.get("/api/chat/conversation/{cid}")
def api_chat_conversation(cid: str) -> _JsonResp:
    conv = _chat_get_conversation(cid)
    if not conv:
        return _JsonResp({"error": "conversation not found"}, status_code=404)
    return _JsonResp({
        "conversation": conv,
        "messages": _chat_get_messages(cid),
    })


@app.post("/api/chat/conversation")
def api_chat_conversation_create(payload: dict[str, Any]) -> _JsonResp:
    """Create a new conversation.  Returns the new id."""
    title = (payload.get("title") or "New chat").strip() or "New chat"
    model = (payload.get("model") or "").strip() or None
    container = (payload.get("container") or "").strip() or None
    cid = _chat_create_conversation(title=title, model=model, container=container)
    return _JsonResp({"id": cid, "title": title})


@app.delete("/api/chat/conversation/{cid}")
def api_chat_conversation_delete(cid: str) -> _JsonResp:
    _chat_delete_conversation(cid)
    return _JsonResp({"ok": True, "id": cid})


@app.patch("/api/chat/conversation/{cid}")
def api_chat_conversation_update(cid: str, payload: dict[str, Any]) -> _JsonResp:
    """Update title / model / container of a conversation."""
    title = payload.get("title")
    model = payload.get("model")
    container = payload.get("container")
    _chat_touch(cid, title=title, model=model, container=container)
    return _JsonResp({"ok": True, "id": cid})


@app.post("/api/chat/ask")
def api_chat_ask(payload: dict[str, Any]) -> _JsonResp:
    """ChatGPT-style ask endpoint with conversation persistence.

    Payload:
      message:        str  (required)
      conversation_id: str  (optional — if absent, a new one is created)
      model:          str  (optional)
      container:      str  (optional)
      history:        list  (optional, last N turns of the conversation)

    The ask is delegated to the same logic the floating bubble uses, and the
    result is persisted to chat_messages so the conversation can be reloaded
    and shared.  The returned JSON has the same shape as the widget endpoint
    plus a `conversation_id` and per-message `user_message_id` / `assistant_message_id`.
    """
    message = (payload.get("message") or "").strip()
    if not message:
        return _JsonResp({"error": "message is required"})
    cid = (payload.get("conversation_id") or "").strip() or None
    model = (payload.get("model") or "").strip() or None
    container = (payload.get("container") or "").strip() or None
    history = payload.get("history") or []

    # Look up or create the conversation.
    if cid:
        conv = _chat_get_conversation(cid)
        if not conv:
            return _JsonResp({"error": "conversation not found"}, status_code=404)
    else:
        cid = _chat_create_conversation(
            title=_chat_title_from(message),
            model=model,
            container=container,
        )
        conv = {"id": cid, "title": _chat_title_from(message)}
    # Keep the conversation's model/container in sync.
    _chat_touch(cid, model=model or conv.get("model"),
                 container=container or conv.get("container"))

    # Persist the user message.
    user_mid = _chat_append_message(
        cid, role="user", content=message, raw=message,
        model=model, container=container,
    )

    # Delegate to the existing widget ask logic by replaying the same call.
    # Forward the bind follow-up fields so /api/chat/ask (used by the full
    # chat page) handles binds the same way /api/chat/widget/ask does.
    widget_payload = {
        "message": message,
        "container": container or conv.get("container") or "default",
        "model": model or conv.get("model") or _AI_DEFAULT_MODEL,
        "history": history,
    }
    for _k in ("binds", "pending_sql", "pending_vars"):
        _v = payload.get(_k)
        if _v:
            widget_payload[_k] = _v
    widget_resp = api_chat_widget_ask(widget_payload)
    body = json.loads(widget_resp.body.decode("utf-8")) if hasattr(widget_resp, "body") else widget_resp

    # Render the assistant message HTML so we can persist + return it.
    assistant_html, raw_text, sql, mode, row_count, elapsed_ms, err = _ai_render_card(body)

    asst_mid = _chat_append_message(
        cid, role="assistant", content=assistant_html, raw=raw_text,
        mode=mode, sql=sql, row_count=row_count, elapsed_ms=elapsed_ms,
        model=model, container=container,
        bind_inputs=body.get("bind_inputs"),
        pending_sql=body.get("pending_sql"),
        pending_vars=body.get("pending_vars"),
    )
    # Bump conversation title to first user message for nicer history.
    if conv.get("title") in (None, "", "New chat"):
        _chat_touch(cid, title=_chat_title_from(message))
    else:
        _chat_touch(cid)

    return _JsonResp({
        **body,
        "conversation_id": cid,
        "user_message_id": user_mid,
        "assistant_message_id": asst_mid,
        "html": assistant_html,
        "bind_inputs": body.get("bind_inputs"),
        "pending_sql": body.get("pending_sql"),
        "pending_vars": body.get("pending_vars"),
    })


def _ai_render_card(j: dict) -> tuple[str, str, str, str, int, int, str | None]:
    """Build the HTML card that we persist as `content` for an assistant
    message.  Returns (html, raw_text, sql, mode, row_count, elapsed_ms, err).

    The same renderer is used on the server (for persistence + reload) and
    on the client (for live streaming), so the two stay in sync.
    """
    mode = (j.get("mode") or "chat")
    reply = j.get("reply") or ""
    sql = j.get("sql") or ""
    columns = j.get("columns") or []
    rows = j.get("rows") or []
    row_count = int(j.get("row_count") or 0)
    elapsed_ms = int(j.get("elapsed_ms") or 0)
    err = j.get("error")

    bind_inputs = j.get("bind_inputs") or []
    parts: list[str] = []
    if mode == "bind_prompt":
        parts.append('<div class="card bind-card">')
        parts.append('<div class="card-head"><span class="tag tag-bind">Bind Variables</span>'
                     f'<span class="muted">{len(bind_inputs)} needed</span></div>')
        if sql:
            parts.append('<div class="card-head"><span class="tag tag-sql">SQL</span>'
                         f'<span class="muted">{len(sql)} chars</span>'
                         '<button class="copy-btn" data-copy>Copy</button></div>')
            parts.append('<pre class="sql"><code>' + _ai_escape(sql) + '</code></pre>')
        if reply:
            parts.append('<div class="analysis">' + _ai_md(reply) + '</div>')
        if bind_inputs:
            # Embed the cached SQL + vars as data-* attributes so the
            # client-side submit handler can re-issue the question with
            # binds without re-prompting the LLM.
            import json as _json
            sql_attr = _ai_escape(_json.dumps(sql or ""))
            vars_attr = _ai_escape(_json.dumps([
                {
                    "name": b.get("name") or "",
                    "kind": b.get("kind") or "amp",
                    "positional_index": b.get("positional_index"),
                }
                for b in bind_inputs
            ]))
            parts.append(
                f'<form class="bind-form" data-bind-form '
                f'data-sql=\'{sql_attr}\' data-vars=\'{vars_attr}\'>'
            )
            for b in bind_inputs:
                name = _ai_escape(str(b.get("name") or ""))
                label = _ai_escape(str(b.get("label") or name))
                hint = _ai_escape(str(b.get("placeholder") or ""))
                parts.append(
                    '<label class="bind-row">' +
                    f'<span class="bind-label">{label}</span>' +
                    f'<input class="bind-input" type="text" name="{name}" placeholder="{hint}" autocomplete="off" />' +
                    '</label>'
                )
            parts.append('<div class="bind-actions">' +
                         '<button type="submit" class="primary bind-run">Run with binds ▶</button>' +
                         '</div>')
            parts.append('</form>')
        parts.append('</div>')
        raw = (sql + "\n\n" + reply) if (sql or reply) else ""
        return "".join(parts), raw, sql, mode, row_count, elapsed_ms, err

    if mode == "sql" and sql:
        parts.append('<div class="card sql-card">')
        parts.append('<div class="card-head"><span class="tag tag-sql">SQL</span>')
        parts.append(f'<span class="muted">{len(sql)} chars</span>')
        parts.append('<button class="copy-btn" data-copy>Copy</button></div>')
        parts.append('<pre class="sql"><code>' + _ai_escape(sql) + '</code></pre>')
        if reply:
            parts.append('<div class="card-head"><span class="tag tag-analysis">Analysis</span></div>')
            parts.append('<div class="analysis">' + _ai_md(reply) + '</div>')
        if columns:
            parts.append('<div class="card-head"><span class="tag tag-result">Result</span>'
                         f'<span class="muted">{row_count} row(s) · {elapsed_ms} ms</span></div>')
            parts.append('<div class="scroll-x"><table class="result"><thead><tr>')
            for c in columns:
                parts.append('<th>' + _ai_escape(str(c)) + '</th>')
            parts.append('</tr></thead><tbody>')
            for r in rows[:200]:
                parts.append('<tr>')
                for v in r:
                    if v is None or v == '':
                        parts.append('<td class="null"><i>NULL</i></td>')
                    else:
                        s = str(v)
                        cls = ' class="num"' if _ai_isnum(s) else ''
                        parts.append(f'<td{cls}>' + _ai_escape(s) + '</td>')
                parts.append('</tr>')
            parts.append('</tbody></table></div>')
            if len(rows) > 200:
                parts.append(f'<div class="muted small">showing first 200 of {len(rows)} rows</div>')
        elif not err:
            parts.append('<div class="muted small">no rows returned</div>')
        if err:
            parts.append('<div class="card-head"><span class="tag tag-error">Error</span></div>')
            parts.append('<pre class="err"><code>' + _ai_escape(str(err)) + '</code></pre>')
        parts.append('</div>')
    else:
        # chat mode — just render the markdown.
        if err:
            parts.append('<div class="card error-card"><pre class="err"><code>'
                         + _ai_escape(str(err)) + '</code></pre></div>')
        else:
            parts.append('<div class="prose">' + _ai_md(reply) + '</div>')

    raw = (sql + "\n\n" + reply) if mode == "sql" else reply
    return "".join(parts), raw, sql, mode, row_count, elapsed_ms, err


def _ai_escape(s: str) -> str:
    return (s.replace("&", "&amp;")
             .replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "&#39;"))


def _ai_isnum(s: str) -> bool:
    if not s:
        return False
    s = s.strip()
    if s.startswith("-"):
        s = s[1:]
    return s.replace(".", "", 1).replace(",", "", 1).isdigit()


def _ai_md(s: str) -> str:
    """Tiny markdown renderer — bold, italic, code, fenced code blocks."""
    if not s:
        return ""
    out: list[str] = []
    i = 0
    fence = re.compile(r"```([a-zA-Z]*)\n([\s\S]*?)```")
    last = 0
    for m in fence.finditer(s):
        out.append(_ai_inline(s[last:m.start()]))
        lang = m.group(1) or ""
        code = _ai_escape(m.group(2))
        out.append(
            f'<pre class="md-code" data-lang="{_ai_escape(lang)}"><button class="copy-btn" data-copy>Copy</button>'
            f'<code>{code}</code></pre>'
        )
        last = m.end()
    out.append(_ai_inline(s[last:]))
    return "".join(out)


def _ai_inline(s: str) -> str:
    out = _ai_escape(s)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"\*(.+?)\*", r"<i>\1</i>", out)
    out = re.sub(r"`([^`]+)`", r'<span class="ic">\1</span>', out)
    out = out.replace("\n", "<br>")
    return out

