"""TUNAs360 sections, ported from Mauro Pagano's tunas360-master.

Each section has a ``title``, a ``description``, the ``main_table`` it's
based on, the SQL to run, and the column order to expose to the UI.

The SQLs target ``sys.tunas360_plan`` populated by ``snapshot.py`` (two snapshots
labelled ``_START`` and ``_STOP`` plus ``TUNAS360_DATA`` rows for each
gv$session sample).

Column projection is explicit (no SELECT *) so the renderer can format
numeric columns and the user can copy a meaningful result set.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

import oracledb


@dataclass
class Section:
    id: str
    title: str
    description: str
    main_table: str
    sql: str
    column_order: list[str]


# ---------------------------------------------------------------------------
# 1. Configuration (lives outside plan_table; runs against v$ views)
# ---------------------------------------------------------------------------

CONFIG_SQL = """
SELECT d.dbid,
       d.name dbname,
       d.db_unique_name,
       d.platform_name,
       i.version,
       i.inst_id,
       i.instance_number,
       i.instance_name,
       LOWER(SUBSTR(i.host_name||'.', 1, INSTR(i.host_name||'.', '.') - 1)) host_name,
       p.value cpu_count
  FROM v$database d, gv$instance i, gv$system_parameter2 p
 WHERE p.inst_id = i.inst_id AND p.name = 'cpu_count'
 ORDER BY i.inst_id
"""

CONFIG = Section(
    id="config",
    title="1a · Configuration",
    description="DBID, DB name, version, instance list, host, CPU count",
    main_table="V$DATABASE / GV$INSTANCE",
    sql=CONFIG_SQL,
    column_order=["dbid", "dbname", "db_unique_name", "platform_name", "version",
                  "inst_id", "instance_number", "instance_name", "host_name", "cpu_count"],
)


# ---------------------------------------------------------------------------
# 2. Database Load (delta on gv$sysstat stashed in plan_table)
# ---------------------------------------------------------------------------

SYSTEM_LOAD_SQL = """
SELECT sstats_stop.inst_id, sstats_stop.statname stat_name,
      sstats_start.begin_value,
      sstats_stop.end_value,
      sstats_stop.end_value - sstats_start.begin_value diff
  FROM (SELECT position inst_id, object_node statname, SUM(partition_id) begin_value
         FROM sys.tunas360_plan WHERE statement_id = 'TUNAS360_SYSSTAT_START'
        GROUP BY position, object_node) sstats_start
  FULL OUTER JOIN
      (SELECT position inst_id, object_node statname, SUM(partition_id) end_value
         FROM sys.tunas360_plan WHERE statement_id = 'TUNAS360_SYSSTAT_STOP'
        GROUP BY position, object_node) sstats_stop
   ON sstats_start.inst_id = sstats_stop.inst_id
  AND sstats_start.statname = sstats_stop.statname
 WHERE sstats_stop.end_value - sstats_start.begin_value <> 0
 ORDER BY sstats_stop.inst_id, sstats_stop.statname
"""

SYSTEM_LOAD = Section(
    id="system_load",
    title="1c · System Load (gv$sysstat Δ)",
    description="Difference in gv$sysstat between START and STOP snapshots",
    main_table="GV$SYSSTAT",
    sql=SYSTEM_LOAD_SQL,
    column_order=["inst_id", "stat_name", "begin_value", "end_value", "diff"],
)


# ---------------------------------------------------------------------------
# 3. Active sessions (counts per instance from TUNAS360_DATA sample)
# ---------------------------------------------------------------------------

AAS_SQL = """
SELECT inst_id,
       COUNT(*) AS active_sessions,
       SUM(CASE WHEN wait_class = 'User I/O' THEN 1 ELSE 0 END) AS user_io,
       SUM(CASE WHEN wait_class = 'System I/O' THEN 1 ELSE 0 END) AS sys_io,
      SUM(CASE WHEN wait_class = 'Cluster' THEN 1 ELSE 0 END) AS cluster_wait,
      SUM(CASE WHEN wait_class = 'Commit' THEN 1 ELSE 0 END) AS commit_wait,
       SUM(CASE WHEN wait_class = 'Concurrency' THEN 1 ELSE 0 END) AS concurrency,
       SUM(CASE WHEN wait_class = 'Application' THEN 1 ELSE 0 END) AS application,
       SUM(CASE WHEN wait_class = 'Administrative' THEN 1 ELSE 0 END) AS administrative,
       SUM(CASE WHEN wait_class = 'Configuration' THEN 1 ELSE 0 END) AS configuration,
       SUM(CASE WHEN wait_class = 'Network' THEN 1 ELSE 0 END) AS network,
       SUM(CASE WHEN wait_class = 'Queueing' THEN 1 ELSE 0 END) AS queueing,
       SUM(CASE WHEN wait_class IS NULL OR event = 'ON CPU' THEN 1 ELSE 0 END) AS on_cpu
  FROM (SELECT position inst_id, object_node event, other_tag wait_class
         FROM sys.tunas360_plan WHERE statement_id = 'TUNAS360_DATA')
 GROUP BY inst_id
 ORDER BY inst_id
"""

AAS = Section(
    id="aas",
    title="2a · Active Sessions (AAS by wait class)",
    description="Avg active sessions per instance grouped by wait class",
    main_table="GV$SESSION (sampled)",
    sql=AAS_SQL,
    column_order=["inst_id", "active_sessions", "on_cpu", "user_io", "sys_io",
                 "cluster_wait", "commit_wait", "concurrency", "application",
                  "administrative", "configuration", "network", "queueing"],
)


# ---------------------------------------------------------------------------
# 4. Top Waits (counts per timed_class from the sample)
# ---------------------------------------------------------------------------

TOP_WAITS_SQL = """
SELECT timed_class,
       samples,
       TRUNC(100*RATIO_TO_REPORT(samples) OVER (),2) percent
  FROM (SELECT CASE event WHEN 'ON CPU' THEN event ELSE wait_class END timed_class,
               COUNT(*) samples
          FROM (SELECT position inst_id, object_node event, other_tag wait_class
                  FROM sys.tunas360_plan
                 WHERE statement_id = 'TUNAS360_DATA')
         GROUP BY CASE event WHEN 'ON CPU' THEN event ELSE wait_class END)
 ORDER BY samples DESC NULLS LAST
"""

TOP_WAITS = Section(
    id="top_waits",
    title="2b · Top Timed Classes",
    description="Top wait classes observed in the ASH-style sample",
    main_table="GV$SESSION (sampled)",
    sql=TOP_WAITS_SQL,
    column_order=["timed_class", "samples", "percent"],
)


TOP_SQLS_SQL = """
SELECT sql_id,
       samples,
       TRUNC(100*RATIO_TO_REPORT(samples) OVER (),2) percent
  FROM (SELECT sql_id, COUNT(*) samples
          FROM (SELECT remarks sql_id
                  FROM sys.tunas360_plan
                 WHERE statement_id = 'TUNAS360_DATA' AND remarks IS NOT NULL)
         GROUP BY sql_id)
 ORDER BY samples DESC NULLS LAST
"""

TOP_SQLS = Section(
    id="top_sqls",
    title="2c · Top SQLs",
    description="Top SQL_IDs by sample count",
    main_table="GV$SESSION (sampled)",
    sql=TOP_SQLS_SQL,
    column_order=["sql_id", "samples", "percent"],
)


TOP_USERS_SQL = """
SELECT username,
       samples,
       TRUNC(100*RATIO_TO_REPORT(samples) OVER (),2) percent
  FROM (SELECT username, COUNT(*) samples
          FROM (SELECT object_type username
                  FROM sys.tunas360_plan
                 WHERE statement_id = 'TUNAS360_DATA')
         GROUP BY username)
 ORDER BY samples DESC NULLS LAST
"""

TOP_USERS = Section(
    id="top_users",
    title="2d · Top Users",
    description="Top usernames by sample count",
    main_table="GV$SESSION (sampled)",
    sql=TOP_USERS_SQL,
    column_order=["username", "samples", "percent"],
)


TOP_PROGRAMS_SQL = """
SELECT program,
       samples,
       TRUNC(100*RATIO_TO_REPORT(samples) OVER (),2) percent
  FROM (SELECT program, COUNT(*) samples
          FROM (SELECT object_owner program
                  FROM sys.tunas360_plan
                 WHERE statement_id = 'TUNAS360_DATA')
         GROUP BY program)
 ORDER BY samples DESC NULLS LAST
"""

TOP_PROGRAMS = Section(
    id="top_programs",
    title="2e · Top Programs",
    description="Top program names by sample count",
    main_table="GV$SESSION (sampled)",
    sql=TOP_PROGRAMS_SQL,
    column_order=["program", "samples", "percent"],
)


TOP_MODULES_SQL = """
SELECT module,
       samples,
       TRUNC(100*RATIO_TO_REPORT(samples) OVER (),2) percent
  FROM (SELECT module, COUNT(*) samples
          FROM (SELECT object_name module
                  FROM sys.tunas360_plan
                 WHERE statement_id = 'TUNAS360_DATA')
         GROUP BY module)
 ORDER BY samples DESC NULLS LAST
"""

TOP_MODULES = Section(
    id="top_modules",
    title="2f · Top Modules",
    description="Top modules by sample count",
    main_table="GV$SESSION (sampled)",
    sql=TOP_MODULES_SQL,
    column_order=["module", "samples", "percent"],
)


TOP_OBJECTS_SQL = """
SELECT obj# data_object,
      samples,
      TRUNC(100*RATIO_TO_REPORT(samples) OVER (),2) percent
 FROM (SELECT obj#, COUNT(*) samples
         FROM (SELECT object_instance obj#
                 FROM sys.tunas360_plan
                WHERE statement_id = 'TUNAS360_DATA' AND object_instance > 0)
        GROUP BY obj#) data
 ORDER BY samples DESC NULLS LAST
"""

TOP_OBJECTS = Section(
   id="top_objects",
   title="2g · Top Objects (by row_wait_obj#)",
   description="Top objects that sessions were waiting on",
   main_table="GV$SESSION (sampled)",
   sql=TOP_OBJECTS_SQL,
   column_order=["data_object", "samples", "percent"],
)


TOP_SERVICES_SQL = """
SELECT service_name,
       samples,
       TRUNC(100*RATIO_TO_REPORT(samples) OVER (),2) percent
  FROM (SELECT service_name, COUNT(*) samples
          FROM (SELECT object_alias service_name
                  FROM sys.tunas360_plan
                 WHERE statement_id = 'TUNAS360_DATA')
         GROUP BY service_name)
 ORDER BY samples DESC NULLS LAST
"""

TOP_SERVICES = Section(
    id="top_services",
    title="2h · Top Services",
    description="Top service names by sample count",
    main_table="GV$SESSION (sampled)",
    sql=TOP_SERVICES_SQL,
    column_order=["service_name", "samples", "percent"],
)


# ---------------------------------------------------------------------------
# 5. Top Locks (from TUNAS360_DATA blocking columns)
# ---------------------------------------------------------------------------

TOP_LOCKS_BLOCKERS_SQL = """
SELECT blocking_inst_id, blocking_session, blocking_session_status,
       num_sessions_blocked,
       TRUNC(100*RATIO_TO_REPORT(num_sessions_blocked) OVER (),2) percent_impact
  FROM (SELECT COUNT(DISTINCT position||','||cpu_cost||','||io_cost) num_sessions_blocked,
               SUBSTR(partition_stop, INSTR(partition_stop,',',1,1)+1,
                      INSTR(partition_stop,',',1,2)-INSTR(partition_stop,',',1,1)-1) blocking_inst_id,
               SUBSTR(partition_stop, INSTR(partition_stop,',',1,2)+1,
                      INSTR(partition_stop,',',1,3)-INSTR(partition_stop,',',1,2)-1) blocking_session,
               SUBSTR(partition_stop, 1, INSTR(partition_stop,',',1,1)-1) blocking_session_status
          FROM sys.tunas360_plan
         WHERE statement_id = 'TUNAS360_DATA'
           AND SUBSTR(partition_stop, INSTR(partition_stop,',',1,2)+1,
                      INSTR(partition_stop,',',1,3)-INSTR(partition_stop,',',1,2)-1) IS NOT NULL
         GROUP BY SUBSTR(partition_stop, 1, INSTR(partition_stop,',',1,1)-1),
                  SUBSTR(partition_stop, INSTR(partition_stop,',',1,1)+1,
                         INSTR(partition_stop,',',1,2)-INSTR(partition_stop,',',1,1)-1),
                  SUBSTR(partition_stop, INSTR(partition_stop,',',1,2)+1,
                         INSTR(partition_stop,',',1,3)-INSTR(partition_stop,',',1,2)-1))
 ORDER BY num_sessions_blocked DESC NULLS LAST
"""

TOP_LOCKS_BLOCKED_SQL = """
SELECT inst_id, sid, serial#, num_samples,
       TRUNC(100*RATIO_TO_REPORT(num_samples) OVER (),2) percent_impact
  FROM (SELECT COUNT(*) num_samples, position inst_id, cpu_cost sid, io_cost serial#
          FROM sys.tunas360_plan
         WHERE statement_id = 'TUNAS360_DATA'
           AND SUBSTR(partition_stop, INSTR(partition_stop,',',1,2)+1,
                      INSTR(partition_stop,',',1,3)-INSTR(partition_stop,',',1,2)-1) IS NOT NULL
         GROUP BY position, cpu_cost, io_cost)
 ORDER BY num_samples DESC NULLS LAST
"""

# (section lists two reports; the runner picks the first and exposes the
# second via a separate card)
TOP_LOCKS_BLOCKERS = Section(
    id="top_locks_blockers",
    title="5b · Top Blocker(s)",
    description="Sessions blocking the most waiters",
    main_table="GV$SESSION (sampled)",
    sql=TOP_LOCKS_BLOCKERS_SQL,
    column_order=["blocking_inst_id", "blocking_session", "blocking_session_status",
                  "num_sessions_blocked", "percent_impact"],
)

TOP_LOCKS_BLOCKED = Section(
    id="top_locks_blocked",
    title="5b · Top Blocked",
    description="Most-blocked sessions",
    main_table="GV$SESSION (sampled)",
    sql=TOP_LOCKS_BLOCKED_SQL,
    column_order=["inst_id", "sid", "serial#", "num_samples", "percent_impact"],
)


# ---------------------------------------------------------------------------
# 6. Temp Usage (live gv$temp_extent_pool)
# ---------------------------------------------------------------------------

TEMP_USAGE_SQL = """
SELECT a.tablespace_name,
       ROUND(a.avail_size_gb,1) avail_size_gb,
       ROUND(b.tot_gbbytes_cached,1) tot_gbbytes_cached,
       ROUND(b.tot_gbbytes_used,1) tot_gbbytes_used,
       ROUND(100*(b.tot_gbbytes_cached/a.avail_size_gb),1) perc_cached,
       ROUND(100*(b.tot_gbbytes_used/a.avail_size_gb),1) perc_used
  FROM (SELECT tablespace_name, SUM(bytes)/POWER(2,30) avail_size_gb
          FROM dba_temp_files GROUP BY tablespace_name) a,
       (SELECT tablespace_name,
               SUM(bytes_cached)/POWER(2,30) tot_gbbytes_cached,
               SUM(bytes_used)/POWER(2,30) tot_gbbytes_used
          FROM gv$temp_extent_pool GROUP BY tablespace_name) b
 WHERE a.tablespace_name = b.tablespace_name
 ORDER BY a.tablespace_name
"""

TEMP_USAGE = Section(
    id="temp_usage",
    title="5c · Temp Usage",
    description="Temp tablespace size, cached and used",
    main_table="DBA_TEMP_FILES / GV$TEMP_EXTENT_POOL",
    sql=TEMP_USAGE_SQL,
    column_order=["tablespace_name", "avail_size_gb", "tot_gbbytes_cached",
                  "tot_gbbytes_used", "perc_cached", "perc_used"],
)


# ---------------------------------------------------------------------------
# 7. Top Sessions by (delta on gv$sesstat)
# ---------------------------------------------------------------------------

def _sesstat_delta(stat_name: str) -> str:
    return f"""
SELECT inst_id, sid, serial#, name, diff
  FROM (SELECT sstats_stop.inst_id inst_id,
               sstats_stop.cpu_cost sid,
               0 serial#, sstats_stop.object_node name,
               SUM(sstats_stop.partition_id) - SUM(NVL(sstats_start.partition_id,0)) diff
          FROM (SELECT position inst_id, cpu_cost, object_node, SUM(partition_id) partition_id
                  FROM sys.tunas360_plan
                 WHERE statement_id = 'TUNAS360_SESSTAT_START'
                   AND object_node = '{stat_name}'
                   AND cpu_cost IS NOT NULL
                 GROUP BY position, cpu_cost, object_node) sstats_start,
               (SELECT position inst_id, cpu_cost, object_node, SUM(partition_id) partition_id
                  FROM sys.tunas360_plan
                 WHERE statement_id = 'TUNAS360_SESSTAT_STOP'
                   AND object_node = '{stat_name}'
                   AND cpu_cost IS NOT NULL
                   AND partition_id > 0
                 GROUP BY position, cpu_cost, object_node) sstats_stop
          WHERE sstats_start.cpu_cost(+) = sstats_stop.cpu_cost
            AND sstats_start.inst_id(+) = sstats_stop.inst_id
          GROUP BY sstats_stop.inst_id, sstats_stop.cpu_cost, sstats_stop.object_node
          ORDER BY diff DESC)
 WHERE ROWNUM <= 5
"""


TOP_SESS_BY_REDO = Section(
    id="top_sess_redo",
    title="5d · Top Sessions by Redo Generated",
    description="Top 5 sessions by redo size delta",
    main_table="GV$SESSTAT",
    sql=_sesstat_delta("redo size"),
    column_order=["inst_id", "sid", "serial#", "name", "diff"],
)

TOP_SESS_BY_UNDO = Section(
    id="top_sess_undo",
    title="5d · Top Sessions by Undo Generated",
    description="Top 5 sessions by undo change vector size delta",
    main_table="GV$SESSTAT",
    sql=_sesstat_delta("undo change vector size"),
    column_order=["inst_id", "sid", "serial#", "name", "diff"],
)

TOP_SESS_BY_LOGONS = Section(
    id="top_sess_logons",
    title="5d · Top Sessions by Logons/Logoffs",
    description="Top 5 sessions by logon/logoff delta",
    main_table="GV$SESSTAT",
    sql=_sesstat_delta("logon+logoff count"),
    column_order=["inst_id", "sid", "serial#", "name", "diff"],
)


# ---------------------------------------------------------------------------
# 8. Time Model (delta on gv$sys_time_model)
# ---------------------------------------------------------------------------

TIME_MODEL_SQL = """
SELECT tm_stop.inst_id, tm_stop.object_node name,
       tm_start.begin_value,
       tm_stop.end_value,
       tm_stop.end_value - tm_start.begin_value diff
  FROM (SELECT position inst_id, object_node, SUM(partition_id) begin_value
          FROM sys.tunas360_plan WHERE statement_id = 'TUNAS360_TIMEMODEL_START'
         GROUP BY position, object_node) tm_start
  FULL OUTER JOIN
       (SELECT position inst_id, object_node, SUM(partition_id) end_value
          FROM sys.tunas360_plan WHERE statement_id = 'TUNAS360_TIMEMODEL_STOP'
         GROUP BY position, object_node) tm_stop
    ON tm_start.inst_id = tm_stop.inst_id
   AND tm_start.object_node = tm_stop.object_node
 WHERE tm_stop.end_value - tm_start.begin_value <> 0
 ORDER BY tm_stop.inst_id, name
"""

TIME_MODEL = Section(
    id="time_model",
    title="5e · Time Model (Δ)",
    description="DB Time / CPU / parse / etc. delta",
    main_table="GV$SYS_TIME_MODEL",
    sql=TIME_MODEL_SQL,
    column_order=["inst_id", "name", "begin_value", "end_value", "diff"],
)


# ---------------------------------------------------------------------------
# 9. Top Segments by (logical / physical / db block changes)
# ---------------------------------------------------------------------------

def _segstat_delta(stat_name: str) -> str:
    return f"""
WITH top_segments AS (
    SELECT obj#, SUM(value_diff) diff
      FROM (SELECT segstat_stop.io_cost obj#,
                   NVL(segstat_stop.partition_id,0) - NVL(segstat_start.partition_id,0) value_diff
              FROM (SELECT position inst_id, io_cost, SUM(partition_id) partition_id
                      FROM sys.tunas360_plan
                     WHERE statement_id = 'TUNAS360_SEGSTAT_START'
                       AND object_node = '{stat_name}'
                     GROUP BY position, io_cost) segstat_start,
                   (SELECT position inst_id, io_cost, SUM(partition_id) partition_id
                      FROM sys.tunas360_plan
                     WHERE statement_id = 'TUNAS360_SEGSTAT_STOP'
                       AND object_node = '{stat_name}'
                     GROUP BY position, io_cost) segstat_stop
             WHERE segstat_stop.io_cost = segstat_start.io_cost(+)
               AND segstat_stop.inst_id = segstat_start.inst_id(+))
     GROUP BY obj#
     ORDER BY diff DESC
)
SELECT ts.inst_id, ts.io_cost obj#, ts.parent_id dataobj#,
       (SELECT object_type||' '||owner||'.'||object_name||'.'||subobject_name
          FROM dba_objects a
         WHERE a.object_id = ts.io_cost
           AND NVL(a.data_object_id,0) = NVL(ts.parent_id,0)
           AND ROWNUM = 1) object_name,
       ts.partition_id
  FROM (SELECT position inst_id, io_cost, parent_id, SUM(partition_id) partition_id
          FROM sys.tunas360_plan
         WHERE statement_id = 'TUNAS360_SEGSTAT_STOP'
           AND object_node = '{stat_name}'
         GROUP BY position, io_cost, parent_id) ts
 WHERE ts.io_cost IN (SELECT obj# FROM top_segments WHERE ROWNUM <= 10)
 ORDER BY ts.partition_id DESC NULLS LAST
"""


TOP_SEGS_LOGICAL = Section(
    id="top_segs_logical",
    title="5f · Top Segments by Logical Reads",
    description="Top 10 segments by logical reads delta",
    main_table="GV$SEGSTAT",
    sql=_segstat_delta("logical reads"),
    column_order=["inst_id", "obj#", "dataobj#", "object_name", "partition_id"],
)

TOP_SEGS_PHYSICAL = Section(
    id="top_segs_physical",
    title="5f · Top Segments by Physical Reads",
    description="Top 10 segments by physical reads delta",
    main_table="GV$SEGSTAT",
    sql=_segstat_delta("physical reads"),
    column_order=["inst_id", "obj#", "dataobj#", "object_name", "partition_id"],
)

TOP_SEGS_BLOCKS = Section(
    id="top_segs_blocks",
    title="5f · Top Segments by DB Block Changes",
    description="Top 10 segments by db block changes delta",
    main_table="GV$SEGSTAT",
    sql=_segstat_delta("db block changes"),
    column_order=["inst_id", "obj#", "dataobj#", "object_name", "partition_id"],
)


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

SECTIONS: list[Section] = [
    CONFIG,
    SYSTEM_LOAD,
    AAS,
    TOP_WAITS,
    TOP_SQLS,
    TOP_USERS,
    TOP_PROGRAMS,
    TOP_MODULES,
    TOP_OBJECTS,
    TOP_SERVICES,
    TOP_LOCKS_BLOCKERS,
    TOP_LOCKS_BLOCKED,
    TEMP_USAGE,
    TOP_SESS_BY_REDO,
    TOP_SESS_BY_UNDO,
    TOP_SESS_BY_LOGONS,
    TIME_MODEL,
    TOP_SEGS_LOGICAL,
    TOP_SEGS_PHYSICAL,
    TOP_SEGS_BLOCKS,
]


def get_section(section_id: str) -> Section | None:
    for s in SECTIONS:
        if s.id == section_id:
            return s
    return None


def run_section(conn: oracledb.Connection, section: Section) -> dict:
    started = time.time()
    with conn.cursor() as cur:
        cur.execute(section.sql)
        cols = [d[0].lower() for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return {
        "rows": rows,
        "header": section.title,
        "columns": section.column_order,
        "elapsed_ms": int((time.time() - started) * 1000),
    }