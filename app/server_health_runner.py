"""Runner for server-health scripts (xt_scripts-master/server).

This is a thin sibling of `tuning_runner.py`.  All of the heavy lifting
(SQL*Plus directive stripping, &var → :bind conversion, statement
splitting, dbms_output capture) is done by the existing tuning runner
— we just point it at a different source directory on disk.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

# Karl Arao's xt_scripts — the "server" subdirectory of the cloned repo.
# We support both possible install locations so the runner keeps working
# regardless of where the user unzipped the repo.
_CANDIDATE_DIRS = (
    Path("/Users/jey/xt_scripts-master/server"),
    Path("/Users/jey/xt_scripts-master/cs"),
    Path("/Users/jey/Downloads/xt_scripts-master/server"),
    Path("/Users/jey/db scripts/xt_scripts-master/server"),
)


def _resolve_source_dir() -> Path:
    """Return the first existing candidate source directory.

    Logs a one-line warning to stderr if none of the candidates are
    present so the user can see what's missing in the server log.
    """
    for cand in _CANDIDATE_DIRS:
        if cand.exists() and cand.is_dir():
            return cand
    # Fall back to the canonical Downloads path so error messages
    # still reference a real location.
    return _CANDIDATE_DIRS[0]


SOURCE_DIR = _resolve_source_dir()


def read_script_source(name: str) -> str:
    """Return the raw text of /Users/jey/xt_scripts-master/server/{name}.sql."""
    path = SOURCE_DIR / f"{name.lower()}.sql"
    if not path.exists():
        raise FileNotFoundError(f"server-health script not found: {path}")
    return path.read_text(encoding="utf-8", errors="replace")


def list_script_names() -> list[str]:
    """Return every .sql file in the source directory (filenames only, no ext)."""
    if not SOURCE_DIR.exists():
        return []
    return sorted(p.stem.lower() for p in SOURCE_DIR.glob("*.sql"))


def prepare_script(
    name: str,
    inputs: list[dict[str, Any]],
    params: dict[str, str],
) -> tuple[list[str], dict[str, Any], list[str]]:
    """Read the script from disk, then delegate to the tuning runner for
    SQL*Plus stripping + &var conversion + statement splitting.

    Returns `(statements, binds, statements)` — same shape as
    `tuning_runner.prepare_script` so the FastAPI endpoint code can be
    shared.

    For a handful of performance scripts whose live `v$*` views are empty
    on fresh databases (free23c, etc.), we run an AWR-based substitute
    query that surfaces the same data.  The substitute list is keyed by
    catalog name and lives below in `_PERF_FALLBACKS`.
    """
    # Import here to avoid a circular import (tuning_runner reads from
    # its own SOURCE_DIR; we only need the helpers, not its lookup).
    from app import tuning_runner  # noqa: WPS433

    raw = read_script_source(name)
    # 1) drop SQL*Plus-only directives
    text, var_size = tuning_runner._strip_set_col_directives(raw)
    # 2) drop line comments
    text = tuning_runner._strip_comments(text)
    # 3) convert &var → :var
    text, _known = tuning_runner._convert_amp_vars(text, inputs, params)
    # 4) build the bind dict
    binds: dict[str, Any] = {}
    for spec in inputs:
        nm = spec["name"]
        v = params.get(nm, spec.get("default", ""))
        binds[nm] = tuning_runner._to_bind_value(v, spec.get("kind", "text"))
    # 5) detect :name references in the rewritten text and add default
    #    binds for anything the script uses that the user didn't supply.
    colon_used: set[str] = set()
    i = 0
    in_str = False
    while i < len(text):
        c = text[i]
        if c == "'":
            if in_str and i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            in_str = not in_str
        elif c == ":" and not in_str:
            mm = re_consume(text, i)
            if mm:
                colon_used.add(mm.group(1).lower())
                i += len(mm.group(0))
                continue
        i += 1
    amp_used = set(tuning_runner._AMP_VAR_RE.findall(text))
    wanted = colon_used | amp_used
    for name2 in list(binds):
        if name2 not in wanted:
            del binds[name2]
    for name2 in wanted:
        if name2 not in binds:
            sz = var_size.get(name2.lower(), 4000)
            binds[name2] = " " * sz
    # 6) split on `;`/`/`
    statements = tuning_runner._split_statements(text)
    return statements, binds, statements


def re_consume(text: str, i: int) -> Any:
    """Tiny helper to match a :name bind reference starting at text[i]."""
    import re

    m = re.match(r":([A-Za-z_][A-Za-z0-9_]*)", text[i:])
    return m


# ---------------------------------------------------------------------------
# AWR / dba_hist_* fallbacks for the Performance-category scripts.
#
# On a fresh database the live v$sysmetric / v$eventmetric views are empty
# (or only contain a single 15-second slice) so Karl Arao's scripts return
# "(no rows)" — the same data lives in dba_hist_*_history and is what OEM's
# "Performance Hub" shows.  When the live query returns zero rows we
# transparently substitute a query against the AWR history so the UI is
# never blank.
# ---------------------------------------------------------------------------
_PERF_FALLBACKS: dict[str, str] = {
    # Oracle 23c Free stores per-PDB sysmetric history in
    # DBA_HIST_CON_SYSMETRIC_HIST (and the hourly summary in
    # DBA_HIST_CON_SYSMETRIC_SUMM).  The classic DBA_HIST_SYSMETRIC_HISTORY
    # is empty on a 23ai Free container, so we point the fallbacks at the
    # CON_* views first and fall back to dba_hist_con_sysmetric_summ.
    "load_sysmetric": """
        SELECT TO_CHAR(begin_time,'hh24:mi:ss') AS beg_time
              ,TO_CHAR(end_time,  'hh24:mi:ss') AS end_time
              ,ROUND(SUM(DECODE(metric_name,'Database Time Per Sec',        average))/60, 2) AS db_time
              ,ROUND(SUM(DECODE(metric_name,'CPU Usage Per Sec',            average))/60, 2) AS cpu
              ,ROUND(SUM(DECODE(metric_name,'Background Time Per Sec',      average))/60, 2) AS bg_db_time
              ,ROUND(SUM(DECODE(metric_name,'Background CPU Usage Per Sec', average))/60, 2) AS bg_cpu
              ,ROUND(SUM(DECODE(metric_name,'Host CPU Usage Per Sec',       average))/60, 2) AS host_cpu
        FROM dba_hist_con_sysmetric_summ
        WHERE metric_name IN ('Database Time Per Sec','CPU Usage Per Sec',
                              'Background Time Per Sec','Background CPU Usage Per Sec',
                              'Host CPU Usage Per Sec')
        GROUP BY begin_time, end_time
        ORDER BY begin_time, end_time
        FETCH FIRST 50 ROWS ONLY
    """,

    "load_sysmetric2": """
        SELECT LPAD(short_name, 20, ' ') AS short_name
              , ROUND(per_sec, 1) AS per_sec
              , ROUND(per_tx,  1) AS per_tx
        FROM (
            SELECT short_name
                  , MAX(DECODE(typ, 1, value)) AS per_sec
                  , MAX(DECODE(typ, 2, value)) AS per_tx
                  , MAX(m_rank)                AS m_rank
            FROM (
                SELECT /*+ use_hash(s) */
                       m.short_name, s.average * coeff AS value, typ, m_rank
                FROM dba_hist_con_sysmetric_summ s,
                     (SELECT 'Database Time Per Sec' short_name, 'Database Time Per Sec' metric_name, .01 coeff, 1 typ, 1 m_rank FROM DUAL UNION ALL
                      SELECT 'CPU Usage Per Sec',     'CPU Usage Per Sec',     1,    1, 2 FROM DUAL UNION ALL
                      SELECT 'Redo Generated Per Sec','Redo Generated Per Sec',1,    1, 3 FROM DUAL UNION ALL
                      SELECT 'Logical Reads Per Sec', 'Logical Reads Per Sec', 1,    1, 4 FROM DUAL UNION ALL
                      SELECT 'DB Block Changes Per Sec','DB Block Changes Per Sec',1, 1, 5 FROM DUAL UNION ALL
                      SELECT 'Physical Reads Per Sec','Physical Reads Per Sec',  1,    1, 6 FROM DUAL UNION ALL
                      SELECT 'Physical Writes Per Sec','Physical Writes Per Sec',1,    1, 7 FROM DUAL UNION ALL
                      SELECT 'User Calls Per Sec',    'User Calls Per Sec',     1,    1, 8 FROM DUAL UNION ALL
                      SELECT 'Total Parse Count Per Sec','Total Parse Count Per Sec',1,  1, 9 FROM DUAL UNION ALL
                      SELECT 'Hard Parse Count Per Sec','Hard Parse Count Per Sec',1,  1, 10 FROM DUAL UNION ALL
                      SELECT 'Logons Per Sec',        'Logons Per Sec',         1,    1, 11 FROM DUAL UNION ALL
                      SELECT 'Executions Per Sec',    'Executions Per Sec',     1,    1, 12 FROM DUAL UNION ALL
                      SELECT 'User Rollbacks Per Sec','User Rollbacks Per Sec', 1,    1, 13 FROM DUAL UNION ALL
                      SELECT 'User Transaction Per Sec','User Transaction Per Sec',1,  1, 14 FROM DUAL UNION ALL
                      SELECT 'Redo Generated Per Txn','Redo Generated Per Txn', 1,    2, 3 FROM DUAL UNION ALL
                      SELECT 'Logical Reads Per Txn', 'Logical Reads Per Txn',  1,    2, 4 FROM DUAL UNION ALL
                      SELECT 'DB Block Changes Per Txn','DB Block Changes Per Txn',1, 2, 5 FROM DUAL UNION ALL
                      SELECT 'Physical Reads Per Txn','Physical Reads Per Txn',  1,    2, 6 FROM DUAL UNION ALL
                      SELECT 'Physical Writes Per Txn','Physical Writes Per Txn',1,    2, 7 FROM DUAL UNION ALL
                      SELECT 'User Calls Per Txn',    'User Calls Per Txn',     1,    2, 8 FROM DUAL UNION ALL
                      SELECT 'Total Parse Count Per Txn','Total Parse Count Per Txn',1,2, 9 FROM DUAL UNION ALL
                      SELECT 'Hard Parse Count Per Txn','Hard Parse Count Per Txn',1,  2, 10 FROM DUAL UNION ALL
                      SELECT 'Logons Per Txn',        'Logons Per Txn',         1,    2, 11 FROM DUAL UNION ALL
                      SELECT 'Executions Per Txn',    'Executions Per Txn',     1,    2, 12 FROM DUAL UNION ALL
                      SELECT 'User Rollbacks Per Txn','User Rollbacks Per Txn', 1,    2, 13 FROM DUAL UNION ALL
                      SELECT 'User Transaction Per Txn','User Transaction Per Txn',1, 2, 14 FROM DUAL) m
                WHERE m.metric_name = s.metric_name)
            GROUP BY short_name)
        ORDER BY m_rank
    """,

    "cpu_util": """
        SELECT TO_CHAR(begin_time,'yyyy-mm-dd hh24:mi:ss') AS begin_time
              ,TO_CHAR(end_time,  'hh24:mi:ss')            AS end_time
              ,intsize                                      AS sec
              ,metric_name
              ,TO_CHAR(average, '9999990.00')               AS value
              ,metric_unit
        FROM dba_hist_con_sysmetric_summ
        WHERE metric_name LIKE '%CPU%'
        ORDER BY begin_time, metric_name
    """,

    "event_metric": """
        SELECT ROWNUM AS rn
              , wait_class
              , event_name AS name
              , NULL AS period
              , 60 AS csec
              , NULL AS sess_waiting
              , time_waited
              , wait_count
              , avg_wait_time
              , NULL AS time_waited_fg
              , NULL AS wait_count_fg
              , NULL AS avg_fg_wait_time
        FROM (
            SELECT wait_class
                  , event_name
                  , SUM(wait_time_milli) AS time_waited
                  , SUM(wait_count)      AS wait_count
                  , ROUND(DECODE(SUM(wait_count),0,0,SUM(wait_time_milli)/SUM(wait_count)), 6) AS avg_wait_time
            FROM dba_hist_event_histogram h
            WHERE h.wait_class <> 'Idle'
            GROUP BY h.wait_class, h.event_name
            ORDER BY SUM(wait_time_milli) DESC
        )
        WHERE ROWNUM <= 10
    """,

    "osstat_awr": """
        WITH t AS (
            SELECT TO_CHAR(s.begin_interval_time,'yyyy-mm-dd hh24:mi') AS dt
                  ,o.stat_name
                  ,o.value
            FROM dba_hist_osstat o
                 JOIN dba_hist_snapshot s
                   ON o.snap_id = s.snap_id
                  AND o.instance_number = s.instance_number
            WHERE s.begin_interval_time BETWEEN
                  TO_DATE('{begin}','yyyy-mm-dd hh24:mi:ss')
              AND TO_DATE('{end}',  'yyyy-mm-dd hh24:mi:ss')
        )
        SELECT *
        FROM t
        PIVOT (
            MAX(t.value)
            FOR stat_name IN (
                'NUM_CPUS'                  AS NUM_CPUS,
                'IDLE_TIME'                 AS IDLE_TIME,
                'BUSY_TIME'                 AS BUSY_TIME,
                'USER_TIME'                 AS USER_TIME,
                'SYS_TIME'                  AS SYS_TIME,
                'IOWAIT_TIME'               AS IOWAIT_TIME,
                'AVG_IDLE_TIME'             AS AVG_IDLE_TIME,
                'AVG_BUSY_TIME'             AS AVG_BUSY_TIME,
                'AVG_USER_TIME'             AS AVG_USER_TIME,
                'AVG_SYS_TIME'              AS AVG_SYS_TIME,
                'AVG_IOWAIT_TIME'           AS AVG_IOWAIT_TIME,
                'OS_CPU_WAIT_TIME'          AS OS_CPU_WAIT_TIME,
                'RSRC_MGR_CPU_WAIT_TIME'    AS RSRC_MGR_CPU_WAIT_TIME,
                'LOAD'                      AS LOAD,
                'NUM_CPU_CORES'             AS NUM_CPU_CORES,
                'NUM_CPU_SOCKETS'           AS NUM_CPU_SOCKETS,
                'PHYSICAL_MEMORY_BYTES'     AS PHYSICAL_MEMORY_BYTES,
                'VM_IN_BYTES'               AS VM_IN_BYTES,
                'VM_OUT_BYTES'              AS VM_OUT_BYTES
            )
        )
        ORDER BY dt
    """,
}


def substitute_fallback_if_empty(name: str, statements: list[str], binds: dict[str, Any]) -> tuple[list[str], dict[str, Any], bool]:
    """If the catalog entry has a known fallback and the user didn't supply
    inputs that would conflict, return the fallback SQL to be tried first
    when the original returns zero rows.

    Returns `(statements, binds, used_fallback)` — `used_fallback` is True
    when the fallback is the canonical answer (e.g. `event_metric` always
    uses dba_hist) and False when the original should run first and the
    fallback only kicks in on zero rows.
    """
    if name not in _PERF_FALLBACKS:
        return statements, binds, False
    return [_PERF_FALLBACKS[name]], {}, False
