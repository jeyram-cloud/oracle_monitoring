"""Alerts catalog — the questions the /alerts page can answer.

Each entry has:
  id:          stable URL slug
  group:       sidebar group ("Tablespace", "Alert log", "Blocking", etc.)
  title:       short label
  description: one-line human description
  severity_fn: takes row_count + first_row (dict) -> "ok"|"warn"|"bad"
  columns:     list of expected column names (for documentation / validation)
  sql:         the SELECT statement to run

The queries are read-only and safe to auto-execute on every poll.
"""

from __future__ import annotations
from typing import Callable, Any

AlertEntry = dict[str, Any]


def _sev_blocking_count(rows: list[list]) -> str:
    if not rows:
        return "ok"
    try:
        n = int(rows[0][0])
    except Exception:
        return "ok"
    if n > 0:
        return "bad"
    return "ok"


def _sev_tablespace_pct(rows: list[list]) -> str:
    """dba_tablespace_usage_metrics: TABLESPACE_NAME, USED_PERCENT (0..1)."""
    if not rows:
        return "warn"
    try:
        pct = float(rows[0][0])
    except Exception:
        return "warn"
    if pct >= 0.95:
        return "bad"
    if pct >= 0.85:
        return "warn"
    return "ok"


def _sev_filesystem_pct(rows: list[list]) -> str:
    """dba_data_files: TABLESPACE_NAME, USED_PERCENT or BYTES/MAXBYTES."""
    if not rows:
        return "warn"
    # We'll project MAX_BYTES/USED_PCT ourselves; flag anything >= 95%
    try:
        pct = float(rows[0][0])
    except Exception:
        return "warn"
    if pct >= 0.95:
        return "bad"
    if pct >= 0.85:
        return "warn"
    return "ok"


def _sev_active_sessions(rows: list[list]) -> str:
    if not rows:
        return "ok"
    try:
        n = int(rows[0][0])
    except Exception:
        return "ok"
    if n >= 50:
        return "bad"
    if n >= 10:
        return "warn"
    return "ok"


def _sev_inactive_count(rows: list[list]) -> str:
    if not rows:
        return "ok"
    try:
        n = int(rows[0][0])
    except Exception:
        return "ok"
    if n > 100:
        return "warn"
    return "ok"


def _sev_alert_log(rows: list[list]) -> str:
    """ORA- errors in alert log. First column is count."""
    if not rows:
        return "ok"
    try:
        n = int(rows[0][0])
    except Exception:
        return "ok"
    if n > 0:
        return "bad"
    return "ok"


def _sev_instance(rows: list[list]) -> str:
    """Instance status. Any non-OPEN status is bad."""
    if not rows:
        return "bad"
    status = str(rows[0][0]).upper()
    if status != "OPEN":
        return "bad"
    return "ok"


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------
ALERTS_CATALOG: list[AlertEntry] = [
    # ---------------- Tablespace ----------------
    {
        "id": "ts_critical",
        "group": "Tablespace",
        "title": "Critical tablespaces (≥95%)",
        "description": "Tablespaces at or above 95% used — add space now.",
        "columns": ["TABLESPACE_NAME", "USED_PERCENT", "USED_MB", "SIZE_MB"],
        "severity_fn": None,  # 0 rows = nothing to do
        "sql": """
            SELECT tablespace_name,
                   ROUND(used_percent * 100, 2) AS used_percent,
                   ROUND(used_space     * block_size / 1024 / 1024, 1) AS used_mb,
                   ROUND(tablespace_size * block_size / 1024 / 1024, 1) AS size_mb
              FROM dba_tablespace_usage_metrics
             WHERE used_percent >= 0.95
             ORDER BY used_percent DESC
             FETCH FIRST 50 ROWS ONLY
        """,
    },
    {
        "id": "ts_warn",
        "group": "Tablespace",
        "title": "Tablespaces near capacity (≥85%)",
        "description": "Tablespaces between 85% and 95% — watch and plan to add datafiles.",
        "columns": ["TABLESPACE_NAME", "USED_PERCENT", "USED_MB", "SIZE_MB"],
        "severity_fn": None,  # advisory
        "sql": """
            SELECT tablespace_name,
                   ROUND(used_percent * 100, 2) AS used_percent,
                   ROUND(used_space     * block_size / 1024 / 1024, 1) AS used_mb,
                   ROUND(tablespace_size * block_size / 1024 / 1024, 1) AS size_mb
              FROM dba_tablespace_usage_metrics
             WHERE used_percent >= 0.85 AND used_percent < 0.95
             ORDER BY used_percent DESC
             FETCH FIRST 50 ROWS ONLY
        """,
    },
    {
        "id": "ts_all",
        "group": "Tablespace",
        "title": "All tablespaces",
        "description": "Full tablespace usage snapshot for the dashboard.",
        "columns": ["TABLESPACE_NAME", "USED_PERCENT", "USED_MB", "SIZE_MB"],
        "severity_fn": None,
        "sql": """
            SELECT tablespace_name,
                   ROUND(used_percent * 100, 2) AS used_percent,
                   ROUND(used_space     * block_size / 1024 / 1024, 1) AS used_mb,
                   ROUND(tablespace_size * block_size / 1024 / 1024, 1) AS size_mb
              FROM dba_tablespace_usage_metrics
             ORDER BY used_percent DESC
             FETCH FIRST 200 ROWS ONLY
        """,
    },
    {
        "id": "ts_add_space_suggest",
        "group": "Tablespace",
        "title": "Add datafile (auto-suggest SQL)",
        "description": "Generates ALTER TABLESPACE … ADD DATAFILE statements for the top 3 hot tablespaces.",
        "columns": ["TABLESPACE_NAME", "USED_PERCENT", "ADD_DATAFILE_SQL"],
        "severity_fn": None,
        "sql": """
            SELECT tablespace_name,
                   ROUND(used_percent * 100, 2) AS used_percent,
                   'ALTER TABLESPACE ' || tablespace_name
                       || ' ADD DATAFILE SIZE 1G AUTOEXTEND ON NEXT 256M MAXSIZE 32G;' AS add_datafile_sql
              FROM dba_tablespace_usage_metrics
             WHERE used_percent >= 0.80
             ORDER BY used_percent DESC
             FETCH FIRST 3 ROWS ONLY
        """,
    },

    # ---------------- Alert log ----------------
    {
        "id": "alert_ora_count",
        "group": "Alert log",
        "title": "ORA- errors in last 24h",
        "description": "Count of ORA- errors reported by the instance in the past 24h.",
        "columns": ["ORA_COUNT", "SAMPLE_MESSAGE"],
        "severity_fn": _sev_alert_log,
        "sql": """
            SELECT COUNT(*) AS ora_count,
                   MAX(SUBSTR(message_text, 1, 200)) KEEP (DENSE_RANK FIRST ORDER BY originating_timestamp DESC) AS sample_message
              FROM v$diag_alert_ext
             WHERE component_id = 'rdbms'
               AND message_text LIKE '%ORA-%'
               AND originating_timestamp > SYSTIMESTAMP - INTERVAL '1' DAY
        """,
    },
    {
        "id": "alert_ora_list",
        "group": "Alert log",
        "title": "ORA- errors (detail, last 24h)",
        "description": "All ORA- errors from the alert log in the past 24h, newest first. "
                       "Includes timestamp, error code, message, trace file name, problem key, "
                       "and the related .trc files from any incident the ORA- triggered.",
        "columns": ["TIMESTAMP", "ORA_CODE", "MESSAGE_TEXT", "TRACE_FILE", "PROBLEM_KEY",
                    "INCIDENT_ID", "TRC_FILES", "MESSAGE_LEVEL", "MESSAGE_GROUP"],
        "severity_fn": _sev_alert_log,
        "sql": """
            SELECT TO_CHAR(originating_timestamp, 'YYYY-MM-DD HH24:MI:SS') AS timestamp,
                   REGEXP_SUBSTR(message_text, 'ORA-[0-9]+') AS ora_code,
                   SUBSTR(message_text, 1, 300) AS message_text,
                   filename              AS trace_file,
                   problem_key,
                   (SELECT MIN(i.incident_id)
                      FROM v$diag_incident i
                     WHERE i.create_time BETWEEN originating_timestamp - INTERVAL '5' MINUTE
                                             AND originating_timestamp + INTERVAL '5' MINUTE
                   ) AS incident_id,
                   (SELECT LISTAGG(REPLACE(f.bfile, '<ADR_HOME>', (SELECT value FROM v$diag_info WHERE name = 'ADR Home')), ' | ')
                            WITHIN GROUP (ORDER BY f.bfile)
                      FROM v$diag_incident_file f
                     WHERE f.incident_id = (SELECT MIN(i2.incident_id)
                                              FROM v$diag_incident i2
                                             WHERE i2.create_time BETWEEN originating_timestamp - INTERVAL '5' MINUTE
                                                                      AND originating_timestamp + INTERVAL '5' MINUTE)
                   ) AS trc_files,
                   message_level,
                   message_group
              FROM v$diag_alert_ext
             WHERE component_id = 'rdbms'
               AND message_text LIKE '%ORA-%'
               AND originating_timestamp > SYSTIMESTAMP - INTERVAL '1' DAY
             ORDER BY originating_timestamp DESC
             FETCH FIRST 200 ROWS ONLY
        """,
    },
    {
        "id": "alert_ora_by_code",
        "group": "Alert log",
        "title": "ORA- errors grouped by code",
        "description": "ORA- errors in the last 24h, grouped by error code with occurrence count, "
                       "last seen timestamp, and the most recent trace file name. "
                       "Helps you spot recurring issues (e.g. lots of ORA-00060 deadlock timeouts) "
                       "and pivot straight to the trace.",
        "columns": ["ORA_CODE", "OCCURRENCES", "LAST_SEEN", "TRACE_FILE", "PROBLEM_KEY"],
        "severity_fn": None,
        "sql": """
            SELECT REGEXP_SUBSTR(message_text, 'ORA-[0-9]+') AS ora_code,
                   COUNT(*) AS occurrences,
                   MAX(TO_CHAR(originating_timestamp, 'YYYY-MM-DD HH24:MI:SS')) AS last_seen,
                   MAX(filename) KEEP (DENSE_RANK FIRST ORDER BY originating_timestamp DESC) AS trace_file,
                   MAX(problem_key) KEEP (DENSE_RANK FIRST ORDER BY originating_timestamp DESC) AS problem_key
              FROM v$diag_alert_ext
             WHERE component_id = 'rdbms'
               AND message_text LIKE '%ORA-%'
               AND originating_timestamp > SYSTIMESTAMP - INTERVAL '1' DAY
             GROUP BY REGEXP_SUBSTR(message_text, 'ORA-[0-9]+')
             ORDER BY occurrences DESC, ora_code
             FETCH FIRST 50 ROWS ONLY
        """,
    },
    {
        "id": "alert_recent",
        "group": "Alert log",
        "title": "Recent alert log entries",
        "description": "Last 50 alert log messages, newest first. Includes trace file name and "
                       "problem key so you can pivot to the trace file on the server.",
        "columns": ["TIMESTAMP", "MESSAGE_TEXT", "TRACE_FILE", "PROBLEM_KEY"],
        "severity_fn": None,
        "sql": """
            SELECT TO_CHAR(originating_timestamp, 'YYYY-MM-DD HH24:MI:SS') AS timestamp,
                   SUBSTR(message_text, 1, 300) AS message_text,
                   filename AS trace_file,
                   problem_key
              FROM v$diag_alert_ext
             WHERE component_id = 'rdbms'
             ORDER BY originating_timestamp DESC
             FETCH FIRST 50 ROWS ONLY
        """,
    },
    {
        "id": "alert_incidents",
        "group": "Alert log",
        "title": "Active incidents + .trc files",
        "description": "Every diagnostic incident the instance has captured. Each row lists the "
                       "incident id, error number/facility, status, create time, and the .trc "
                       "files Oracle produced for that incident (the files updated right "
                       "after the ORA- was logged).",
        "columns": ["INCIDENT_ID", "PROBLEM_ID", "ORA_CODE", "FACILITY", "STATUS",
                    "CREATED", "TRC_FILES", "ALERT_MESSAGE"],
        "severity_fn": _sev_alert_log,
        "sql": """
            SELECT i.incident_id,
                   i.problem_id,
                   i.error_number   AS ora_code,
                   i.error_facility AS facility,
                   i.status,
                   TO_CHAR(i.create_time, 'YYYY-MM-DD HH24:MI:SS') AS created,
                   (SELECT LISTAGG(REPLACE(f.bfile, '<ADR_HOME>', (SELECT value FROM v$diag_info WHERE name = 'ADR Home')), ' | ')
                            WITHIN GROUP (ORDER BY f.bfile)
                      FROM v$diag_incident_file f
                     WHERE f.incident_id = i.incident_id) AS trc_files,
                   (SELECT MAX(SUBSTR(message_text, 1, 300))
                      FROM v$diag_alert_ext e
                     WHERE e.component_id = 'rdbms'
                       AND e.message_text LIKE '%incident=' || i.incident_id || '%') AS alert_message
              FROM v$diag_incident i
             ORDER BY i.create_time DESC
             FETCH FIRST 50 ROWS ONLY
        """,
    },

    # ---------------- Blocking sessions ----------------
    {
        "id": "blockers_count",
        "group": "Blocking",
        "title": "Blocking sessions count",
        "description": "Sessions currently blocking at least one other session.",
        "columns": ["BLOCKER_COUNT"],
        "severity_fn": _sev_blocking_count,
        "sql": """
            SELECT COUNT(DISTINCT blocker_sid) AS blocker_count
              FROM (
                SELECT s.final_blocking_session AS blocker_sid
                  FROM v$session s
                 WHERE s.final_blocking_session IS NOT NULL
              )
        """,
    },
    {
        "id": "blockers_detail",
        "group": "Blocking",
        "title": "Blocking session details",
        "description": "Blocker + waiters (sid, serial#, user, sql_id, machine, program, seconds in wait).",
        "columns": ["BLOCKER_SID", "BLOCKER_SERIAL", "BLOCKER_USER", "BLOCKER_SQL_ID",
                    "BLOCKER_MACHINE", "BLOCKER_PROGRAM", "WAITER_SID", "WAITER_SERIAL",
                    "WAITER_USER", "WAITER_SQL_ID", "WAITER_EVENT", "SECONDS_IN_WAIT"],
        "severity_fn": None,
        "sql": """
            SELECT b.sid         AS blocker_sid,
                   b.serial#     AS blocker_serial,
                   b.username    AS blocker_user,
                   b.sql_id      AS blocker_sql_id,
                   b.machine     AS blocker_machine,
                   b.program     AS blocker_program,
                   w.sid         AS waiter_sid,
                   w.serial#     AS waiter_serial,
                   w.username    AS waiter_user,
                   w.sql_id      AS waiter_sql_id,
                   w.event       AS waiter_event,
                   w.seconds_in_wait AS seconds_in_wait
              FROM v$session b
              JOIN v$session w ON w.final_blocking_session = b.sid
                                AND w.final_blocking_instance = b.blocking_instance
             WHERE b.final_blocking_session IS NULL
             ORDER BY w.seconds_in_wait DESC
             FETCH FIRST 200 ROWS ONLY
        """,
    },
    {
        "id": "blockers_kill_sql",
        "group": "Blocking",
        "title": "Kill session SQL (do not run blindly)",
        "description": "Generates ALTER SYSTEM KILL SESSION statements for every waiter, prefixed with its blocker.",
        "columns": ["SID", "SERIAL", "SID_SERIAL", "KILL_SQL"],
        "severity_fn": None,
        "sql": """
            SELECT b.sid AS sid,
                   b.serial# AS serial,
                   b.sid || ',' || b.serial# AS sid_serial,
                   'ALTER SYSTEM KILL SESSION ''' || b.sid || ',' || b.serial# || ''' IMMEDIATE;' AS kill_sql
              FROM v$session b
             WHERE EXISTS (
                SELECT 1 FROM v$session w
                 WHERE w.final_blocking_session = b.sid
                   AND w.final_blocking_instance = b.blocking_instance
             )
             ORDER BY b.sid
        """,
    },

    # ---------------- File system ----------------
    {
        "id": "fs_datafile_pct",
        "group": "File system",
        "title": "Datafile autoextend headroom",
        "description": "Datafiles nearing their MAXBYTES (>=85%) — could exhaust file system.",
        "columns": ["TABLESPACE_NAME", "FILE_NAME", "USED_PCT", "BYTES_MB", "MAXBYTES_MB"],
        "severity_fn": None,  # advisory only — show in OK
        "sql": """
            SELECT tablespace_name,
                   file_name,
                   CASE WHEN maxbytes = 0 THEN 0
                        ELSE ROUND(bytes / NULLIF(maxbytes, 0) * 100, 2)
                   END AS used_pct,
                   ROUND(bytes    / 1024 / 1024, 1) AS bytes_mb,
                   ROUND(maxbytes / 1024 / 1024, 1) AS maxbytes_mb
              FROM dba_data_files
             WHERE maxbytes > 0
               AND bytes / NULLIF(maxbytes, 0) >= 0.85
             ORDER BY used_pct DESC
             FETCH FIRST 50 ROWS ONLY
        """,
    },
    {
        "id": "fs_offline",
        "group": "File system",
        "title": "Offline datafiles",
        "description": "Datafiles currently OFFLINE — usually needs recovery.",
        "columns": ["TABLESPACE_NAME", "FILE_NAME", "STATUS", "BYTES_MB"],
        "severity_fn": None,
        "sql": """
            SELECT tablespace_name, file_name, status,
                   ROUND(bytes / 1024 / 1024, 1) AS bytes_mb
              FROM dba_data_files
             WHERE status = 'OFFLINE'
             ORDER BY tablespace_name
        """,
    },

    # ---------------- Instance status ----------------
    {
        "id": "inst_status",
        "group": "Instance",
        "title": "Instance status",
        "description": "DB_NAME, INSTANCE_NAME, HOST_NAME, STATUS, DATABASE_STATUS, STARTUP_TIME.",
        "columns": ["DB_NAME", "INSTANCE_NAME", "HOST_NAME", "STATUS",
                    "DATABASE_STATUS", "STARTUP_TIME"],
        "severity_fn": None,  # the instance status "OPEN/ACTIVE" is the desired state — never bad
        "sql": """
            SELECT d.name AS db_name,
                   i.instance_name,
                   i.host_name,
                   i.status,
                   i.database_status,
                   TO_CHAR(i.startup_time, 'YYYY-MM-DD HH24:MI:SS') AS startup_time
              FROM v$instance i, v$database d
        """,
    },
    {
        "id": "inst_redo",
        "group": "Instance",
        "title": "Redo log status",
        "description": "All redo log groups + members + status (look for STALE / INVALID).",
        "columns": ["GROUP#", "THREAD#", "STATUS", "ARCHIVED", "MEMBERS", "BYTES_MB"],
        "severity_fn": None,
        "sql": """
            SELECT g.group#, g.thread#, g.status, g.archived, g.members,
                   ROUND(g.bytes / 1024 / 1024, 1) AS bytes_mb
              FROM v$log g
             ORDER BY g.group#
        """,
    },
    {
        "id": "inst_archivemode",
        "group": "Instance",
        "title": "Archive log mode",
        "description": "Database log mode and force logging state.",
        "columns": ["DB_NAME", "LOG_MODE", "FORCE_LOGGING"],
        "severity_fn": None,
        "sql": """
            SELECT name AS db_name, log_mode, force_logging
              FROM v$database
        """,
    },
    {
        "id": "inst_archive_gap",
        "group": "Instance",
        "title": "Archive log gaps",
        "description": "Threads with unrecovered archive log gaps (DG primary/standby).",
        "columns": ["THREAD#", "LOW_SEQUENCE#", "HIGH_SEQUENCE#"],
        "severity_fn": None,
        "sql": """
            SELECT thread#, low_sequence#, high_sequence#
              FROM v$archive_gap
        """,
    },

    # ---------------- Active sessions ----------------
    {
        "id": "sess_active_count",
        "group": "Active sessions",
        "title": "Active session count",
        "description": "Sessions with STATUS = 'ACTIVE' (currently running SQL).",
        "columns": ["ACTIVE_COUNT"],
        "severity_fn": None,  # count alone is informational — threshold lives in the page chrome
        "sql": """
            SELECT COUNT(*) AS active_count
              FROM v$session
             WHERE status = 'ACTIVE'
        """,
    },
    {
        "id": "sess_active_detail",
        "group": "Active sessions",
        "title": "Active session details",
        "description": "All currently active sessions with sid, user, sql_id, wait event, seconds in wait, machine.",
        "columns": ["SID", "SERIAL#", "USERNAME", "STATUS", "SQL_ID", "EVENT",
                    "SECONDS_IN_WAIT", "MACHINE", "PROGRAM", "LOGON_TIME"],
        "severity_fn": None,
        "sql": """
            SELECT sid, serial#, username, status, sql_id, event, seconds_in_wait,
                   machine, program,
                   TO_CHAR(logon_time, 'YYYY-MM-DD HH24:MI:SS') AS logon_time
              FROM v$session
             WHERE status = 'ACTIVE'
             ORDER BY seconds_in_wait DESC NULLS LAST
             FETCH FIRST 200 ROWS ONLY
        """,
    },
    {
        "id": "sess_total_count",
        "group": "Active sessions",
        "title": "Total session count",
        "description": "Total sessions + breakdown by status.",
        "columns": ["STATUS", "COUNT"],
        "severity_fn": None,
        "sql": """
            SELECT status, COUNT(*) AS count
              FROM v$session
             GROUP BY status
             ORDER BY count DESC
        """,
    },
    {
        "id": "sess_inactive_long",
        "group": "Active sessions",
        "title": "Long-inactive sessions",
        "description": "INACTIVE sessions idle for more than 1 hour (configurable).",
        "columns": ["SID", "SERIAL#", "USERNAME", "SQL_ID", "LAST_CALL_ET", "MACHINE"],
        "severity_fn": None,
        "sql": """
            SELECT sid, serial#, username, sql_id, last_call_et, machine
              FROM v$session
             WHERE status = 'INACTIVE'
               AND last_call_et > 3600
             ORDER BY last_call_et DESC
             FETCH FIRST 100 ROWS ONLY
        """,
    },
    {
        "id": "sess_kill_inactive",
        "group": "Active sessions",
        "title": "Kill long-inactive sessions (do not run blindly)",
        "description": "Generates ALTER SYSTEM KILL SESSION for INACTIVE sessions idle > 1h.",
        "columns": ["SID", "SERIAL", "KILL_SQL"],
        "severity_fn": None,
        "sql": """
            SELECT sid, serial# AS serial,
                   'ALTER SYSTEM KILL SESSION ''' || sid || ',' || serial# || ''' IMMEDIATE;' AS kill_sql
              FROM v$session
             WHERE status = 'INACTIVE'
               AND last_call_et > 3600
             ORDER BY last_call_et DESC
        """,
    },
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def grouped() -> dict[str, list[AlertEntry]]:
    out: dict[str, list[AlertEntry]] = {}
    for e in ALERTS_CATALOG:
        out.setdefault(e["group"], []).append(e)
    return out


def get_script(name: str) -> AlertEntry | None:
    for e in ALERTS_CATALOG:
        if e["id"] == name:
            return e
    return None
