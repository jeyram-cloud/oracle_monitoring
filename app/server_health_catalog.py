"""Catalog of server-health scripts (xt_scripts-master/server).

This is a sibling of `tuning_catalog.py` that covers the 30 scripts under
`/Users/jey/xt_scripts-master/server/`.  Those scripts are pure DBA health
checks (storage, logs, parameters, waits, etc.) and are intentionally
kept separate from the SQL-tuning scripts in `tuning_catalog.py` so
they can live under their own "Server Health" tab in the UI.

Each entry tells the runner:
  * the name (filename without .sql)
  * which category to group it under on the UI
  * the title to show
  * a one-line description
  * the list of inputs that the UI should expose (e.g. owner, table_name)
  * needs_plsql - whether the script is a PL/SQL block that needs dbms_output
    captured.
"""

from __future__ import annotations

from typing import Any


SERVER_HEALTH_CATALOG: list[dict[str, Any]] = [
    # ---------------- Storage ----------------
    {
        "name": "db_size",
        "category": "Storage",
        "title": "Database size per tablespace",
        "description": "Total size of each tablespace (v$tablespace + v$datafile) with rollup total.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "db_datafiles_size",
        "category": "Storage",
        "title": "Datafile sizes",
        "description": "Per-datafile size for all files in the database.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "db_growth",
        "category": "Storage",
        "title": "Database growth (dba_hist_snapshot)",
        "description": "Allocated + used DB size over time from AWR snapshots.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "fra_size",
        "category": "Storage",
        "title": "Fast Recovery Area usage",
        "description": "FRA total / used / reclaimable bytes from v$recovery_file_dest.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "shrinking",
        "category": "Storage",
        "title": "Segment space usage (dbms_space)",
        "description": "Block-level space distribution (unformatted / 0-25% / 25-50% / 50-75% / 75-100% / full) for a table.",
        "inputs": [
            {"name": "owner",     "label": "Owner",     "kind": "text", "default": "",     "required": True},
            {"name": "table_name", "label": "Table name","kind": "text", "default": "",     "required": True},
        ],
        "needs_plsql": True,
    },

    # ---------------- Logs / Redo ----------------
    {
        "name": "log_files",
        "category": "Logs",
        "title": "Online redo log members",
        "description": "All redo log members with group# ordered by group, member.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "log_files_all",
        "category": "Logs",
        "title": "All redo log members (short)",
        "description": "Compact listing of every redo log member.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "log",
        "category": "Logs",
        "title": "Log switches (last hour)",
        "description": "Recent log switch history from v$log.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "log_file_switches",
        "category": "Logs",
        "title": "Log switch frequency",
        "description": "Log switch counts + per-hour rate from v$log_history.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "arch_logs",
        "category": "Logs",
        "title": "Archived redo logs (last day)",
        "description": "Archive log generation over the last 24 hours from v$archived_log.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "arch_logs_weekly",
        "category": "Logs",
        "title": "Archived redo logs (last week)",
        "description": "Archive log generation over the last 7 days from v$archived_log.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "arch_dest",
        "category": "Logs",
        "title": "Archive log destinations",
        "description": "Configured archive destinations + status / errors.",
        "inputs": [],
        "needs_plsql": False,
    },

    # ---------------- Parameters ----------------
    {
        "name": "params",
        "category": "Parameters",
        "title": "Non-default parameters",
        "description": "All non-default init.ora parameters (current value vs default).",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "mem_params",
        "category": "Parameters",
        "title": "Memory-related parameters",
        "description": "All memory-related init parameters (sga_, pga_, memory_, etc).",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "options",
        "category": "Parameters",
        "title": "Enabled / disabled options",
        "description": "Oracle option usage (Partitioning, RAC, Tuning Pack, …) from v$option.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "features_usage",
        "category": "Parameters",
        "title": "Feature usage (DBA_FEATURE_USAGE_STATISTICS)",
        "description": "Which Oracle features have been used + when last used.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "features_usage_rep",
        "category": "Parameters",
        "title": "Feature usage (report form)",
        "description": "Compact feature usage report grouped by feature name.",
        "inputs": [],
        "needs_plsql": False,
    },

    # ---------------- Load / Performance ----------------
    {
        "name": "load",
        "category": "Performance",
        "title": "System load by wait class",
        "description": "Current load broken down by wait class from gv$system_wait_class.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "load_sysmetric",
        "category": "Performance",
        "title": "Load profile (v$sysmetric, short window)",
        "description": "Per-second / per-transaction metrics over the last minute.  Falls back to dba_hist_sysmetric_history when v$sysmetric is empty.",
        "inputs": [],
        "needs_plsql": False,
        "fallback": "dba_hist_sysmetric_history",
    },
    {
        "name": "load_sysmetric2",
        "category": "Performance",
        "title": "Load profile (v$sysmetric, long window)",
        "description": "Per-second / per-transaction metrics over the last ~hour.  Falls back to dba_hist_sysmetric_history when v$sysmetric is empty.",
        "inputs": [],
        "needs_plsql": False,
        "fallback": "dba_hist_sysmetric_history",
    },
    {
        "name": "cpu_util",
        "category": "Performance",
        "title": "CPU utilisation history",
        "description": "CPU-related v$sysmetric rows (Host CPU%, Background CPU%, etc).  Falls back to dba_hist_sysmetric_history when v$sysmetric is empty.",
        "inputs": [],
        "needs_plsql": False,
        "fallback": "dba_hist_sysmetric_history_cpu",
    },
    {
        "name": "osstat_awr",
        "category": "Performance",
        "title": "OS stats from AWR (time range)",
        "description": "NUM_CPUS, IDLE/BUSY/USER/SYS/IO time, LOAD, memory from dba_hist_osstat.  Defaults to the last 24 hours if both dates are blank.",
        "inputs": [
            {"name": "begin_time", "label": "Begin (yyyy-mm-dd hh24:mi:ss)", "kind": "text", "default": "", "required": False},
            {"name": "end_time",   "label": "End   (yyyy-mm-dd hh24:mi:ss)", "kind": "text", "default": "", "required": False},
        ],
        "needs_plsql": False,
    },
    {
        "name": "event_metric",
        "category": "Performance",
        "title": "Top 10 system wait events (last minute)",
        "description": "Top 10 events by time_waited + sessions waiting from v$eventmetric.  Falls back to dba_hist_event_histogram (top events) when v$eventmetric is empty.",
        "inputs": [],
        "needs_plsql": False,
        "fallback": "dba_hist_event_histogram_top",
    },
    {
        "name": "event_histogram",
        "category": "Performance",
        "title": "Wait event histogram for a named event",
        "description": "Distribution of wait times for one event (e.g. 'log file sync').  Default event filter is '%' which lists all events.",
        "inputs": [
            {"name": "event_name", "label": "Event name contains", "kind": "text", "default": "%", "required": True},
        ],
        "needs_plsql": False,
    },
    {
        "name": "current_waits",
        "category": "Performance",
        "title": "Current waits by event (v$session_wait)",
        "description": "Live sessions grouped by wait event (Idle class excluded).",
        "inputs": [],
        "needs_plsql": False,
    },

    # ---------------- Undo / Transactions ----------------
    {
        "name": "undo_stats",
        "category": "Undo / Transactions",
        "title": "Undo retention stats",
        "description": "Tuned undo retention, current longest query, space info from v$undostat.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "undo_transactions",
        "category": "Undo / Transactions",
        "title": "Active long transactions",
        "description": "Currently active transactions that have been running for a long time.",
        "inputs": [],
        "needs_plsql": False,
    },

    # ---------------- Sessions / Processes ----------------
    {
        "name": "bgprocesses",
        "category": "Sessions",
        "title": "Background processes",
        "description": "Oracle background processes with description and current state.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "workarea_suboptimal",
        "category": "Sessions",
        "title": "Workarea executions that spilled to disk",
        "description": "SQL operations that used more PGA than expected (1-pass / multi-pass).",
        "inputs": [],
        "needs_plsql": False,
    },

    # ---------------- Standby / HA ----------------
    {
        "name": "standy",
        "category": "HA / Standby",
        "title": "Standby redo log + apply lag",
        "description": "Standby redo log groups, MRP process state, apply lag from v$standby_log + v$archive_dest_status.",
        "inputs": [],
        "needs_plsql": False,
    },
]


def get_script(name: str) -> dict[str, Any] | None:
    """Return the catalog entry for the given script name, or None."""
    n = name.lower()
    for entry in SERVER_HEALTH_CATALOG:
        if entry["name"].lower() == n:
            return entry
    return None


def grouped() -> dict[str, list[dict[str, Any]]]:
    """Group the catalog by category, preserving the order they were declared."""
    out: dict[str, list[dict[str, Any]]] = {}
    for entry in SERVER_HEALTH_CATALOG:
        cat = entry.get("category", "Other")
        out.setdefault(cat, []).append(entry)
    return out
