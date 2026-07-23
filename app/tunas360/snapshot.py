"""TUNAs360 snapshot helpers.

TUNAs360 (Mauro Pagano, 2016) stashes a start snapshot and a stop snapshot of
gv$sysstat, gv$sesstat, gv$sys_time_model, gv$segstat, and an ASH-like sample
of gv$session into PLAN_TABLE.  Each section's report then joins the two
snapshots and reports deltas.

NOTE: in 23ai Free, the public synonym PLAN_TABLE resolves to the session
private GTT PLAN_TABLE$ -- so writes don't survive across connections.  We
work around this by materialising into a real persistent table TUNAS360_PLAN
which the section queries target.  The table is created lazily on first use.
"""

from __future__ import annotations

import datetime as dt
import time
from typing import Any

import oracledb


_SAMPLE_INTERVAL_SEC = 1.0  # tunas360 default is 0.1 but 1s is fine for a UI


PLAN_TABLE = "sys.tunas360_plan"

_CREATE_PLAN = """
BEGIN
   EXECUTE IMMEDIATE 'CREATE TABLE sys.tunas360_plan (
        statement_id    VARCHAR2(30),
        plan_id         NUMBER,
        timestamp       DATE,
        remarks         VARCHAR2(4000),
        operation       VARCHAR2(30),
        options         VARCHAR2(255),
        object_node     VARCHAR2(128),
        object_owner    VARCHAR2(128),
        object_name     VARCHAR2(128),
        object_alias    VARCHAR2(65),
        object_instance NUMBER,
        object_type     VARCHAR2(30),
        optimizer       VARCHAR2(255),
        search_columns  NUMBER,
        id              NUMBER,
        parent_id       NUMBER,
        depth           NUMBER,
        position        NUMBER,
        cost            NUMBER,
        cardinality     NUMBER,
        bytes           NUMBER,
        other_tag       VARCHAR2(255),
        partition_start VARCHAR2(4000),
        partition_stop  VARCHAR2(4000),
        partition_id    NUMBER,
        other           VARCHAR2(4000),
        other_xml       CLOB,
        distribution    VARCHAR2(30),
        cpu_cost        NUMBER,
        io_cost         NUMBER,
        temp_space      NUMBER,
        access_predicates VARCHAR2(4000),
        filter_predicates VARCHAR2(4000),
        projection      VARCHAR2(4000),
        time            NUMBER,
        qblock_name     VARCHAR2(128)
   )';
EXCEPTION WHEN OTHERS THEN
   IF SQLCODE != -955 THEN RAISE; END IF;
END;
"""


def ensure_plan_table(conn: oracledb.Connection) -> None:
    """Create the persistent snapshot table on first use."""
    with conn.cursor() as cur:
        cur.execute(_CREATE_PLAN)
    conn.commit()


_INSERT_SAMPLE = """
INSERT INTO {tbl}
       (statement_id, timestamp, parent_id, position, cpu_cost, io_cost,
        object_node, partition_start, partition_stop,
        object_instance, remarks, object_type, object_owner, object_name,
        object_alias, cardinality, bytes, operation, other_tag, distribution)
SELECT 'TUNAS360_DATA',
       SYSDATE,
       :sample_id,
       s.inst_id,
       s.sid,
       0,
       NVL(s.event,'ON CPU'),
       s.seq#||','||NVL(s.p1text,' ')||','||s.p1||','||NVL(s.p2text,' ')||','||s.p2||','||NVL(s.p3text,' ')||','||s.p3||','||s.row_wait_file#||','||s.row_wait_block#,
       s.blocking_session_status||','||s.blocking_instance||','||s.blocking_session||','||s.final_blocking_session_status||','||s.final_blocking_instance||','||s.final_blocking_session,
       s.row_wait_obj#,
       s.sql_id,
       s.username,
       SUBSTR(s.program,1,30),
       SUBSTR(s.module,1,30),
       s.service_name,
       s.wait_time_micro,
       s.seconds_in_wait,
       s.state,
       s.wait_class,
       s.sql_exec_id
  FROM gv$session s
"""


_INSERT_SYSSTAT = """
INSERT INTO {tbl} (statement_id, position, object_node, partition_id)
SELECT :label, inst_id, "NAME", value
  FROM gv$sysstat
"""

_INSERT_SESSTAT = """
INSERT INTO {tbl} (statement_id, position, cpu_cost, io_cost, object_node, partition_id)
SELECT :label, ses.inst_id, ses.sid, 0, sn."NAME", ses.value
  FROM gv$sesstat ses, v$statname sn
 WHERE ses.statistic# = sn.statistic#
"""

_INSERT_TIMEMODEL = """
INSERT INTO {tbl} (statement_id, position, object_node, partition_id)
SELECT :label, inst_id, stat_name, value
  FROM gv$sys_time_model
"""

_INSERT_SEGSTAT = """
INSERT INTO {tbl} (statement_id, position, cpu_cost, io_cost, parent_id, object_node, partition_id)
SELECT :label, inst_id, ts#, obj#, dataobj#, statistic_name, value
  FROM gv$segstat
"""


def _clear(conn: oracledb.Connection, label: str) -> None:
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {PLAN_TABLE} WHERE statement_id = :s", {"s": label})
    conn.commit()


def _take_snapshot(conn: oracledb.Connection, label: str) -> None:
    tbl = PLAN_TABLE
    with conn.cursor() as cur:
        cur.execute(_INSERT_SAMPLE.format(tbl=tbl), {"sample_id": _next_sample_id()})
        cur.execute(_INSERT_SYSSTAT.format(tbl=tbl), {"label": label})
        cur.execute(_INSERT_SESSTAT.format(tbl=tbl), {"label": label})
        cur.execute(_INSERT_TIMEMODEL.format(tbl=tbl), {"label": label})
        cur.execute(_INSERT_SEGSTAT.format(tbl=tbl), {"label": label})
    conn.commit()


_SAMPLE_ID = [0]


def _next_sample_id() -> int:
    _SAMPLE_ID[0] += 1
    return _SAMPLE_ID[0]


def snapshot(conn: oracledb.Connection, *, sleep_seconds: float = _SAMPLE_INTERVAL_SEC) -> dict[str, Any]:
    """Take a fresh START+STOP pair of snapshots and return timing info."""
    ensure_plan_table(conn)
    for stmt in (
        "TUNAS360_DATA",
        "TUNAS360_SYSSTAT_START", "TUNAS360_SYSSTAT_STOP",
        "TUNAS360_SESSTAT_START", "TUNAS360_SESSTAT_STOP",
        "TUNAS360_TIMEMODEL_START", "TUNAS360_TIMEMODEL_STOP",
        "TUNAS360_SEGSTAT_START", "TUNAS360_SEGSTAT_STOP",
    ):
        _clear(conn, stmt)

    t0 = time.time()
    _take_snapshot(conn, "TUNAS360_SYSSTAT_START")
    _take_snapshot(conn, "TUNAS360_SESSTAT_START")
    _take_snapshot(conn, "TUNAS360_TIMEMODEL_START")
    _take_snapshot(conn, "TUNAS360_SEGSTAT_START")
    sid = _next_sample_id()
    with conn.cursor() as cur:
        cur.execute(_INSERT_SAMPLE.format(tbl=PLAN_TABLE), {"sample_id": sid})
    conn.commit()

    time.sleep(sleep_seconds)

    _take_snapshot(conn, "TUNAS360_SYSSTAT_STOP")
    _take_snapshot(conn, "TUNAS360_SESSTAT_STOP")
    _take_snapshot(conn, "TUNAS360_TIMEMODEL_STOP")
    _take_snapshot(conn, "TUNAS360_SEGSTAT_STOP")
    sid2 = _next_sample_id()
    with conn.cursor() as cur:
        cur.execute(_INSERT_SAMPLE.format(tbl=PLAN_TABLE), {"sample_id": sid2})
    conn.commit()

    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        for s in ("TUNAS360_DATA", "TUNAS360_SYSSTAT_START", "TUNAS360_SESSTAT_START",
                  "TUNAS360_TIMEMODEL_START", "TUNAS360_SEGSTAT_START"):
            cur.execute(f"SELECT COUNT(*) FROM {PLAN_TABLE} WHERE statement_id=:s", {"s": s})
            counts[s] = int(cur.fetchone()[0])

    return {
        "sample_id": sid2,
        "sample_id_start": sid,
        "sample_time_start": dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "sleep_seconds": sleep_seconds,
        "rows": counts,
        "elapsed_ms": int((time.time() - t0) * 1000),
    }


def plan_table_ref() -> str:
    """The SQL fragment section queries should reference (e.g. ``sys.tunas360_plan``)."""
    return PLAN_TABLE