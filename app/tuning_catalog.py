"""Catalog of SQL tuning scripts (Kerry Osborne's my_favorite_scripts_2010).

Each entry tells the runner:
  * the name (filename without .sql)
  * which category to group it under on the UI
  * the title to show
  * a one-line description
  * the list of inputs that the UI should expose (e.g. sql_id, child_no)
  * the SQL body that we will actually execute. SQL*Plus &var substitution is
    already converted to Oracle :bind variables so the runner can hand the
    statement to oracledb.
  * needs_plsql - whether the script is a PL/SQL block that needs dbms_output
    captured.
"""

from __future__ import annotations

from typing import Any


# Each input entry maps a bind variable name to:
#   { "label": "SQL ID", "default": "abc123", "kind": "text"|"int", "required": True/False }
#
# When the UI calls the runner, it will pass ?sql_id=...&child_no=0 etc. and the
# runner binds them by name.

TUNING_CATALOG: list[dict[str, Any]] = [
    # ---------------- Find / search SQL ----------------
    {
        "name": "as",
        "category": "Find / Search SQL",
        "title": "Active sessions in v$session",
        "description": "Active sessions in v$session joined to v$sql — current activity with sql_text.",
        "inputs": [],
        "needs_plsql": False,
    },
    {
        "name": "find_sql",
        "category": "Find / Search SQL",
        "title": "Find SQL in v$sql (memory)",
        "description": "Search v$sql by sql_id / sql_text fragment; returns plan_hash, etime, lio.",
        "inputs": [
            {"name": "sql_text", "label": "SQL text contains", "kind": "text", "default": ""},
            {"name": "sql_id",   "label": "SQL ID (LIKE)",    "kind": "text", "default": ""},
        ],
        "needs_plsql": False,
    },
    {
        "name": "find_sql_awr",
        "category": "Find / Search SQL",
        "title": "Top 30 SQL from AWR",
        "description": "Top 30 SQL by elapsed time in AWR; optional sql_id / sql_text / snap range.",
        "inputs": [
            {"name": "sql_id",            "label": "SQL ID (LIKE)",  "kind": "text", "default": ""},
            {"name": "sql_text",          "label": "SQL text contains", "kind": "text", "default": ""},
            {"name": "starting_snap_id",  "label": "Starting snap",  "kind": "int",  "default": ""},
            {"name": "ending_snap_id",    "label": "Ending snap",    "kind": "int",  "default": ""},
        ],
        "needs_plsql": False,
    },

    # ---------------- Display plans ----------------
    {
        "name": "dplan",
        "category": "Display Plans",
        "title": "Display cursor plan (typical)",
        "description": "dbms_xplan.display_cursor — the plan that the library cache is using right now.",
        "inputs": [
            {"name": "sql_id",   "label": "SQL ID",   "kind": "text", "default": "", "required": True},
            {"name": "child_no", "label": "Child #",  "kind": "int",  "default": "0"},
        ],
        "needs_plsql": True,
    },
    {
        "name": "dplan_allstats",
        "category": "Display Plans",
        "title": "Display cursor plan (allstats)",
        "description": "dbms_xplan.display_cursor with allstats — actual rows + buffers per step.",
        "inputs": [
            {"name": "sql_id",   "label": "SQL ID",   "kind": "text", "default": "", "required": True},
            {"name": "child_no", "label": "Child #",  "kind": "int",  "default": "0"},
        ],
        "needs_plsql": True,
    },
    {
        "name": "dplan_awr",
        "category": "Display Plans",
        "title": "Display AWR plan (typical + peeked_binds)",
        "description": "dbms_xplan.display_awr — historical plan(s) for a given PHV.",
        "inputs": [
            {"name": "sql_id",         "label": "SQL ID",         "kind": "text", "default": "", "required": True},
            {"name": "plan_hash_value","label": "Plan hash (opt)","kind": "text", "default": ""},
        ],
        "needs_plsql": True,
    },

    # ---------------- Plan history ----------------
    {
        "name": "awr_plan_change",
        "category": "Plan History",
        "title": "AWR plan change history (eDB360-style)",
        "description": "Per-snapshot execs / avg etime / avg lio per PHV (same SQL as the SQL Plan page).",
        "inputs": [
            {"name": "sql_id", "label": "SQL ID", "kind": "text", "default": "", "required": True},
        ],
        "needs_plsql": False,
    },
    {
        "name": "awr_plan_stats",
        "category": "Plan History",
        "title": "Per-PHV AWR stats (one row per PHV)",
        "description": "Aggregated execs / etime / cpu / lio / pio grouped by PHV.",
        "inputs": [
            {"name": "sql_id", "label": "SQL ID", "kind": "text", "default": "", "required": True},
        ],
        "needs_plsql": False,
    },
    {
        "name": "unstable_plans",
        "category": "Plan History",
        "title": "Unstable plans",
        "description": "SQL with high normalized stddev of per-PHV elapsed time.",
        "inputs": [
            {"name": "min_stddev", "label": "Min norm-stddev", "kind": "text", "default": "2"},
            {"name": "min_etime",  "label": "Min etime (s)",   "kind": "text", "default": ".1"},
            {"name": "earliest_snap_id", "label": "Earliest snap", "kind": "int", "default": "0"},
        ],
        "needs_plsql": False,
    },
    {
        "name": "whats_changed",
        "category": "Plan History",
        "title": "What's changed (Faster / Slower)",
        "description": "SQL with significantly different etime before/after a reference date.",
        "inputs": [
            {"name": "days_ago",    "label": "Days ago",         "kind": "int",  "default": "1"},
            {"name": "min_stddev",  "label": "Min norm-stddev",  "kind": "text", "default": "2"},
            {"name": "min_etime",   "label": "Min etime (s)",    "kind": "text", "default": ".1"},
            {"name": "Faster_Slower","label": "Faster/Slower/%",  "kind": "text", "default": ""},
        ],
        "needs_plsql": False,
    },

    # ---------------- Statistics ----------------
    {
        "name": "col_stats",
        "category": "Statistics",
        "title": "Column statistics (dba_tab_cols)",
        "description": "Per-column NDV / density / histogram / low / high value.",
        "inputs": [
            {"name": "owner",       "label": "Owner (LIKE)",     "kind": "text", "default": ""},
            {"name": "table_name",  "label": "Table (LIKE)",     "kind": "text", "default": ""},
            {"name": "column_name", "label": "Column (contains)","kind": "text", "default": ""},
        ],
        "needs_plsql": False,
    },
    {
        "name": "diff_table_stats",
        "category": "Statistics",
        "title": "Stats history diff (dbms_stats.diff_table_stats_in_history)",
        "description": "Diff of stats snapshots for a table vs N days ago.",
        "inputs": [
            {"name": "owner",      "label": "Owner",      "kind": "text", "default": "", "required": True},
            {"name": "table_name", "label": "Table",      "kind": "text", "default": "", "required": True},
            {"name": "days_ago",   "label": "Days ago",   "kind": "int",  "default": "1"},
        ],
        "needs_plsql": False,
    },
    {
        "name": "we",
        "category": "Statistics",
        "title": "Wait events per SQL (v$ash)",
        "description": "v$active_session_history grouped by event, sql_id — wait time stats.",
        "inputs": [
            {"name": "event",  "label": "Event (LIKE)", "kind": "text", "default": ""},
            {"name": "sql_id", "label": "SQL ID (LIKE)","kind": "text", "default": ""},
        ],
        "needs_plsql": False,
    },

    # ---------------- Bind variables ----------------
    {
        "name": "build_bind_vars",
        "category": "Bind Variables",
        "title": "Build SQL*Plus test script (v$sql_plan.other_xml)",
        "description": "Generate a test SQL*Plus script that re-executes the statement with its captured binds.",
        "inputs": [
            {"name": "sql_id",   "label": "SQL ID",   "kind": "text", "default": "", "required": True},
            {"name": "child_no", "label": "Child #",  "kind": "int",  "default": "0"},
        ],
        "needs_plsql": True,
    },
    {
        "name": "build_bind_vars2",
        "category": "Bind Variables",
        "title": "Build SQL*Plus test script (v$sql_bind_capture)",
        "description": "Generate a test script using bind values from V$SQL_BIND_CAPTURE.",
        "inputs": [
            {"name": "sql_id",   "label": "SQL ID",   "kind": "text", "default": "", "required": True},
            {"name": "child_no", "label": "Child #",  "kind": "int",  "default": "0"},
        ],
        "needs_plsql": True,
    },
    {
        "name": "build_bind_vars_awr",
        "category": "Bind Variables",
        "title": "Build SQL*Plus test script (AWR bind data)",
        "description": "Generate a test script using bind values from DBA_HIST_SQLSTAT.bind_data.",
        "inputs": [
            {"name": "sql_id",  "label": "SQL ID",  "kind": "text", "default": "", "required": True},
            {"name": "snap_id", "label": "Snap ID", "kind": "int",  "default": ""},
        ],
        "needs_plsql": True,
    },

    # ---------------- Flush / manage ----------------
    # NOTE: the flush_sql / flush_sql10p / gps scripts have been removed
    # from the catalog.  They required DBMS_SHARED_POOL / DBMS_SQLTUNE
    # privileges and were noisy (no-data-found errors when the SQL had
    # aged out of v$sql).  Flushing and SQL Profile management are
    # still available via the dedicated buttons on the /sql/plan page
    # ("Force Plan" and "Flush SQL from shared pool").
    {
        "name": "sql_hints",
        "category": "Outline",
        "title": "Extract outline hints (v$sql_plan.other_xml)",
        "description": "Pull the outline_data hints stored in v$sql_plan.other_xml.",
        "inputs": [
            {"name": "sql_id",   "label": "SQL ID",   "kind": "text", "default": "", "required": True},
            {"name": "child_no", "label": "Child #",  "kind": "int",  "default": "0"},
        ],
        "needs_plsql": False,
    },

    # ---------------- Parameters ----------------
    {
        "name": "parms",
        "category": "Parameters",
        "title": "Current init parameters (incl. modified-only filter)",
        "description": "v$parameter / x$ksppsv joined to x$ksppi; can show hidden.",
        "inputs": [
            {"name": "parameter",   "label": "Parameter (LIKE)",  "kind": "text", "default": ""},
            {"name": "isset",       "label": "Isset filter (T/F)","kind": "text", "default": ""},
            {"name": "show_hidden", "label": "Show hidden (Y/N)", "kind": "text", "default": "N"},
        ],
        "needs_plsql": False,
    },
    {
        "name": "parm_mods",
        "category": "Parameters",
        "title": "Parameter changes in AWR",
        "description": "DBA_HIST_PARAMETER with lag() — every parameter change captured by AWR.",
        "inputs": [
            {"name": "parameter_name",   "label": "Parameter (LIKE)", "kind": "text", "default": ""},
            {"name": "instance_number",  "label": "Instance #",      "kind": "text", "default": ""},
            {"name": "show_calculated",  "label": "Show calculated (Y/N)", "kind": "text", "default": "N"},
        ],
        "needs_plsql": False,
    },

    # ---------------- Diagnostics ----------------
    {
        "name": "dbtime",
        "category": "Diagnostics",
        "title": "DB time per snapshot interval",
        "description": "Top 30 busiest AWR intervals by DB time (per instance).",
        "inputs": [
            {"name": "instance_number", "label": "Instance #",     "kind": "text", "default": ""},
            {"name": "begin_snap_id",   "label": "Begin snap ID",  "kind": "int",  "default": "0"},
            {"name": "end_snap_id",     "label": "End snap ID",    "kind": "int",  "default": "99999999"},
        ],
        "needs_plsql": False,
    },
    {
        "name": "mismatch",
        "category": "Diagnostics",
        "title": "Child cursor mismatch reasons",
        "description": "Dion Cho's script — reasons why a SQL has many child cursors in v$sql_shared_cursor.",
        "inputs": [
            {"name": "sql_id", "label": "SQL ID", "kind": "text", "default": "", "required": True},
        ],
        "needs_plsql": True,
    },
    {
        "name": "os_pid",
        "category": "Diagnostics",
        "title": "Map session SID ↔ OS PID",
        "description": "v$session joined to v$process — by sid or by os_pid.",
        "inputs": [
            {"name": "sid",    "label": "SID",     "kind": "int",  "default": ""},
            {"name": "os_pid", "label": "OS PID",  "kind": "int",  "default": ""},
        ],
        "needs_plsql": False,
    },
]


def get_script(name: str) -> dict[str, Any] | None:
    for s in TUNING_CATALOG:
        if s["name"] == name:
            return s
    return None


def grouped() -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for s in TUNING_CATALOG:
        out.setdefault(s["category"], []).append(s)
    return out
