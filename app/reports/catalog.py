"""Catalog of curated Reports-page scripts.

Each entry describes one report the user can run from the /reports page.
The catalog is hand-curated (not auto-discovered) so the UI can show a
description, category, output hint, and the bind variables that need to
be supplied before invoking SQL*Plus.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# The 11 curated Reports (cscripts-master).
# `name` must match the on-disk filename (without .sql) so we can find the
# script row in chatbot_scripts.  `shortcut` is the catalog shortcut users
# can also type in the chat (e.g. /cs/awrrpt).
# ---------------------------------------------------------------------------
REPORTS_CATALOG: list[dict[str, Any]] = [
    {
        "id": "awrrpt",
        "shortcut": "cs/awrrpt",
        "name": "awrrpt",
        "title": "AWR Report",
        "category": "AWR",
        "description": (
            "Standard AWR report over a snapshot range.  Prompts for "
            "begin_snap, end_snap, and report_type (text|html)."
        ),
        "interactive": True,
        "prompts": [
            {"name": "begin_snap", "label": "Begin snap id", "type": "int",
             "placeholder": "e.g. 100"},
            {"name": "end_snap", "label": "End snap id", "type": "int",
             "placeholder": "e.g. 101"},
            {"name": "report_type", "label": "Report type",
             "type": "choice", "choices": ["text", "html"],
             "default": "text"},
        ],
        "spool": True,
    },
    {
        "id": "awrddrpt",
        "shortcut": "cs/awrddrpt",
        "name": "awrddrpt",
        "title": "AWR Difference Report",
        "category": "AWR",
        "description": (
            "AWR diff between two snapshot pairs (begin1/end1 vs begin2/end2)."
        ),
        "interactive": True,
        "prompts": [
            {"name": "begin_snap_1", "label": "Begin snap 1", "type": "int"},
            {"name": "end_snap_1", "label": "End snap 1", "type": "int"},
            {"name": "begin_snap_2", "label": "Begin snap 2", "type": "int"},
            {"name": "end_snap_2", "label": "End snap 2", "type": "int"},
            {"name": "awr_location", "label": "AWR location (AWR_PDB|AWR_ROOT)",
             "type": "select", "default": "AWR_PDB",
             "options": ["AWR_PDB", "AWR_ROOT"]},
            {"name": "report_type", "label": "Report type (text|html)",
             "type": "select", "default": "text",
             "options": ["text", "html"]},
            {"name": "report_name", "label": "Output base name",
             "type": "text", "placeholder": "e.g. t_awrddrpt",
             "default": "t_awrddrpt"},
        ],
        "name_map": {
            "begin_snap_1": "begin_snap",
            "end_snap_1": "end_snap",
            "begin_snap_2": "begin_snap2",
            "end_snap_2": "end_snap2",
        },
        "spool": True,
    },
    {
        "id": "ashrpt",
        "shortcut": "cs/ashrpt",
        "name": "ashrpt",
        "title": "ASH Report",
        "category": "AWR",
        "description": "Active Session History report over a time range.",
        "interactive": True,
        "prompts": [
            {"name": "begin_time",
             "label": "Begin time (MM/DD/YY HH24:MI or -HH24:MI)",
             "type": "text",
             "placeholder": "e.g. 06/22/26 21:00  or  -25 (mins)",
             "default": "-25"},
            {"name": "duration", "label": "Duration (minutes)", "type": "int",
             "default": 15},
            {"name": "report_type", "label": "Report type",
             "type": "choice", "choices": ["text", "html", "active-html"],
             "default": "text"},
        ],
        "spool": True,
    },
    {
        "id": "awrsqrpt",
        "shortcut": "cs/awrsqrpt",
        "name": "awrsqrpt",
        "title": "AWR SQL Report",
        "category": "AWR",
        "description": "AWR report for a specific SQL_ID over a snapshot range.",
        "interactive": True,
        "prompts": [
            {"name": "sql_id", "label": "SQL_ID",
             "type": "text", "placeholder": "13-char SQL_ID",
             "pattern": r"^[a-z0-9]{13}$"},
            {"name": "awr_location", "label": "AWR location (AWR_PDB|AWR_ROOT)",
             "type": "select", "default": "AWR_PDB",
             "options": ["AWR_PDB", "AWR_ROOT"]},
            {"name": "num_days", "label": "Snapshots within last N days",
             "type": "int", "default": 3},
            {"name": "begin_snap", "label": "Begin snap id", "type": "int"},
            {"name": "end_snap", "label": "End snap id", "type": "int"},
            {"name": "report_type", "label": "Report type (text|html)",
             "type": "select", "default": "text",
             "options": ["text", "html"]},
            {"name": "report_name", "label": "Output base name (no path/extension)",
             "type": "text", "placeholder": "e.g. t_awrsqrpt",
             "default": "t_awrsqrpt"},
        ],
        "spool": True,
    },
    {
        "id": "awr_snapshot",
        "shortcut": "cs/awr_snapshot",
        "name": "awr_snapshot",
        "title": "Create AWR Snapshot",
        "category": "AWR",
        "description": (
            "Manually create an AWR snapshot via dbms_workload_repository."
        ),
        "interactive": False,
        "prompts": [],
        "spool": False,
    },
    {
        "id": "cs_dbms_stats_age",
        "shortcut": "cs/cs_dbms_stats_age",
        "name": "cs_dbms_stats_age",
        "title": "DBMS_STATS Age",
        "category": "DBMS_STATS",
        "description": (
            "Age of statistics as per the auto optimizer stats collection "
            "(identifies stale / missing stats on tables and partitions)."
        ),
        "interactive": False,
        "prompts": [],
        "spool": True,
        "family": "cscripts",
    },
    {
        "id": "cs_dbms_stats_gather_database_stats",
        "shortcut": "cs/cs_dbms_stats_gather_database_stats",
        "name": "cs_dbms_stats_gather_database_stats",
        "title": "Gather Database Stats",
        "category": "DBMS_STATS",
        "description": "Runs DBMS_STATS.GATHER_DATABASE_STATS with sane defaults.",
        "interactive": False,
        "prompts": [],
        "spool": True,
        "family": "cscripts",
    },
    {
        "id": "cs_dbms_stats_gather_database_stats_job",
        "shortcut": "cs/cs_dbms_stats_gather_database_stats_job",
        "name": "cs_dbms_stats_gather_database_stats_job",
        "title": "Gather Database Stats (stand-alone job)",
        "category": "DBMS_STATS",
        "description": (
            "Stand-alone variant that uses DBMS_SCHEDULER to run the gather "
            "outside the maintenance window."
        ),
        "interactive": False,
        "prompts": [],
        "spool": True,
        "family": "cscripts",
        "needs_sysdba": True,
    },
    {
        "id": "cs_dbms_stats_operations",
        "shortcut": "cs/cs_dbms_stats_operations",
        "name": "cs_dbms_stats_operations",
        "title": "DBMS_STATS Operations Report",
        "category": "DBMS_STATS",
        "description": (
            "Calls DBMS_STATS.report_stats_operations for a window of time."
        ),
        "interactive": False,
        "prompts": [],
        "spool": True,
        "family": "cscripts",
    },
    {
        "id": "cs_dbms_stats_auto",
        "shortcut": "cs/cs_dbms_stats_auto",
        "name": "cs_dbms_stats_auto",
        "title": "Auto Gather Stats Report",
        "category": "DBMS_STATS",
        "description": (
            "Calls DBMS_STATS.report_gather_auto_stats for the auto "
            "optimizer stats collection."
        ),
        "interactive": False,
        "prompts": [],
        "spool": True,
        "family": "cscripts",
    },
    {
        "id": "cs_amw_report",
        "shortcut": "cs/cs_amw_report",
        "name": "cs_amw_report",
        "title": "Auto Maintenance Window Report",
        "category": "Maintenance",
        "description": (
            "Lists the history and effectiveness of the Auto Maintenance "
            "Task (AMT) windows and the tasks they ran."
        ),
        "interactive": False,
        "prompts": [],
        "spool": True,
        "family": "cscripts",
    },
]


def get_report(report_id: str) -> dict[str, Any] | None:
    """Return one catalog entry by its `id` field, or None."""
    for entry in REPORTS_CATALOG:
        if entry["id"] == report_id:
            return entry
    return None


def find_script_path(report_id: str) -> Path | None:
    """Resolve the on-disk path for a catalog entry.

    Uses the script's `name` field — which matches the basename
    (without .sql) the indexer stored in `chatbot_scripts.name`.
    Returns None if the script file isn't on disk.
    """
    entry = get_report(report_id)
    if not entry:
        return None
    candidates = [
        Path("/Users/jey/db scripts/cscripts-master") / f"{entry['name']}.sql",
        Path("/Users/jey/Downloads/cscripts-master") / f"{entry['name']}.sql",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


_ACCEPT_PROMPT_RE = re.compile(
    r"(?im)^\s*ACCEPT\s+(\w+)\s+.*?(?:PROMPT\s+['\"]([^'\"]+)['\"])?"
)


def detect_accept_prompts(script_text: str) -> list[str]:
    """Extract every `ACCEPT varname` variable name from the script body.

    Used by the UI as a fallback if the catalog doesn't list a prompt.
    """
    return sorted({m.group(1).lower() for m in _ACCEPT_PROMPT_RE.finditer(script_text or "")})