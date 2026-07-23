"""Run a Reports catalog script inside a target container.

The runner:
  1. Resolves the on-disk path of the script (catalog entry → /Users/jey/db scripts/cscripts-master/<name>.sql).
  2. Generates a tiny `wrapper_<ts>_<stem>.sql` that defines any required
     bind variables (begin_snap, sql_id, report_type, ...) then calls the
     underlying script via @@.
  3. `docker cp`s the wrapper + script + sibling @@-include dirs (e.g.
     cs_internal/) into a fresh staging directory inside the container.
  4. `docker exec -w <staging_dir> ... sqlplus -S user/pwd@svc @wrapper.sql`.
  5. Returns the captured stdout/stderr plus a download URL for the spool
     file (if the script spools output to /tmp/awr*).
"""
from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path
from typing import Any


# Diagnostic stash — set when the auto-detect probe fails so callers can
# inspect why inst_name/db_name/dbid/con_dbid didn't get populated.
_PROBE_DIAG: dict[str, Any] = {}
_PROBE_DEBUG_LOG = "/tmp/reports_probe.log"


# Benign stderr noise emitted by cscripts wrappers — these come from
# their `HOS cp awrrpt_*.* /tmp` / `HOS chmod /tmp/awr*.*` / `HOST rm
# /tmp/sql2_pr_tmpfile_*.sql` cleanup hooks, not from real errors.
# Filter them so the API response shows only meaningful stderr.
_BENIGN_STDERR_PATTERNS = (
    "cannot stat 'awrrpt_",
    "cannot stat 'awrddrpt_",
    "cannot stat 'awrdiff_",
    "cannot stat 'ashrpt_",
    "cannot stat 'awrsqrpt_",
    "cannot stat 'awrsqlrpt_",
    "cannot access '/tmp/awrrpt_",
    "cannot access '/tmp/awrddrpt_",
    "cannot access '/tmp/awrdiff_",
    "cannot access '/tmp/ashrpt_",
    "cannot access '/tmp/awrsqrpt_",
    "cannot access '/tmp/awrsqlrpt_",
    "cannot remove '/tmp/sql2_pr_tmpfile_",
    "cannot remove '/tmp/sql_pr_tmpfile_",
    "cannot remove '/tmp/set_pr_tmpfile_",
    "No such file or directory",
)


def _filter_benign_stderr(stderr: str | None) -> str:
    """Drop lines that match known-benign cscripts cleanup noise."""
    if not stderr:
        return stderr or ""
    keep = []
    for line in stderr.splitlines():
        if any(pat in line for pat in _BENIGN_STDERR_PATTERNS):
            continue
        keep.append(line)
    return "\n".join(keep)


# Directory on the host where reports spool files are copied for
# download.  Files older than 1 hour are reaped by the next download
# request (best-effort cleanup, no separate scheduler needed).
_DOWNLOAD_DIR = Path("/Users/jey/oracle-monitor/reports_downloads")
_DOWNLOAD_TOKEN_TTL = 3600  # seconds


def _capture_spool_file(
    docker_name: str,
    staging_dir: str,
    report_id: str,
    report_name: str,
    started_at: float | None = None,
) -> str | None:
    """Find the spool file inside the container, docker-cp it to the
    host download dir, and return a relative URL the UI can hit.

    The cscripts wrappers SPOOL to:
      * /tmp/<reference>_<...>_<script_name>.txt   (cs_* scripts)
      * <staging_dir>/<basename>.lst or .txt        (Oracle-shipped scripts)
    We probe both locations and pick the largest matching file that was
    written during (or just before) this run.

    `started_at` is the Unix time the wrapper started; we ignore any
    container file older than that to avoid picking up files left over
    from a previous run.
    """
    try:
        _DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    _dbg(f"_capture: staging={staging_dir} report_id={report_id} report_name={report_name} started={started_at}")
    cutoff = int(started_at or time.time()) - 5  # small slack
    candidates = []
    # In-staging dir: any *.txt/*.lst/*.html created during the run.
    for ext in (".txt", ".lst", ".html"):
        candidates.append(f"{staging_dir}/*{ext}")
    # /tmp: only files that contain the script's report name (cs_*
    # scripts append the report name to their spool file; this keeps
    # us from picking up a previous run's /tmp file with a similar
    # naming pattern).
    candidates.append(f"/tmp/*{report_id}*.txt")
    candidates.append(f"/tmp/*{report_id}*.lst")
    candidates.append(f"/tmp/*{report_id}*.html")

    _dbg(f"_capture: candidates={candidates}")

    # For /tmp candidates, restrict to files modified within the last
    # 5 minutes — enough to capture slow cs_ runs, short enough to skip
    # stale files from previous unrelated runs.
    import time as _t
    recent_cutoff = int(_t.time()) - 300

    chosen: str | None = None
    chosen_size = 0
    for pattern in candidates:
        in_staging = pattern.startswith(staging_dir)
        if in_staging:
            ls = subprocess.run(
                ["docker", "exec", docker_name, "sh", "-c",
                 f"ls -t {pattern} 2>/dev/null | head -3"],
                capture_output=True, text=True, timeout=15,
            )
        else:
            ls = subprocess.run(
                ["docker", "exec", docker_name, "sh", "-c",
                 f"find {pattern} -type f -mmin -5 2>/dev/null | head -10"],
                capture_output=True, text=True, timeout=15,
            )
        for line in (ls.stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            full = line if line.startswith("/") else f"{staging_dir}/{line}"
            # For /tmp files, double-check mtime is recent.
            if not in_staging:
                try:
                    mtime_s = int(subprocess.run(
                        ["docker", "exec", docker_name, "stat",
                         "-c", "%Y", full],
                        capture_output=True, text=True, timeout=10,
                    ).stdout.strip() or "0")
                except Exception:
                    mtime_s = 0
                if not mtime_s or mtime_s < recent_cutoff:
                    continue
            try:
                size = int(subprocess.run(
                    ["docker", "exec", docker_name, "stat", "-c", "%s", full],
                    capture_output=True, text=True, timeout=10,
                ).stdout.strip() or "0")
            except Exception:
                size = 0
            if size > chosen_size:
                chosen_size = size
                chosen = full

    if not chosen or chosen_size < 100:
        return None

    token = f"{report_id}_{int(time.time()*1000)}_{Path(chosen).name}"
    local_target = _DOWNLOAD_DIR / token
    try:
        cp = subprocess.run(
            ["docker", "cp", f"{docker_name}:{chosen}", str(local_target)],
            capture_output=True, text=True, timeout=60,
        )
        if cp.returncode != 0 or not local_target.is_file():
            return None
    except Exception:
        return None

    # Best-effort reap of stale downloads.
    try:
        cutoff2 = time.time() - _DOWNLOAD_TOKEN_TTL
        for fp in _DOWNLOAD_DIR.iterdir():
            try:
                if fp.is_file() and fp.stat().st_mtime < cutoff2:
                    fp.unlink()
            except OSError:
                pass
    except Exception:
        pass

    return f"/api/reports/download/{token}"


def _dbg(msg: str) -> None:
    """Best-effort debug log written to /tmp/reports_probe.log; only
    useful when troubleshooting bind-variable propagation."""
    line = msg if msg.endswith("\n") else (msg + "\n")
    try:
        with open(_PROBE_DEBUG_LOG, "a") as _f:
            _f.write(line)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Wrapper-script template.  The `<defines>` block is filled in from the
# binds dict the UI provides.  Always wraps with SET DEF ON so SQL*Plus
# expands & variables; SET VER OFF suppresses the old/new value echo.
# ---------------------------------------------------------------------------
_WRAPPER_TEMPLATE = """-- Auto-generated wrapper for {script_name}.
-- Built by /api/reports/run.  Do not edit by hand.
SET DEFINE ON
SET VERIFY OFF
SET FEEDBACK OFF
SET TERMOUT ON
SET HEADING ON
SET LINESIZE 32767
SET TRIMOUT ON
SET TRIMSPOOL ON
SET PAGESIZE 50000
SET LONG 1000000
SET LONGCHUNKSIZE 1000000
SET COLSEP ' '
SET RECSEP OFF
SET ECHO OFF
SET ARRAYSIZE 5000
SET SQLBLANKLINES ON
-- Disable login.sql so it doesn't override our DEFINEs (login.sql runs
-- on sqlplus startup unless SQLPATH is empty or SQLPLUSCOMPAT<8.1.6).
SET SQLPLUSCOMPAT 8.1.7
-- Touch stubs at the wrapper's working dir so the cscripts wrappers'
-- `HOS cp awrrpt_*.* /tmp` (and similar) globs don't print "No such
-- file" noise to stderr.  These are zero-byte placeholders — the real
-- spool file is named after the user's `report_name` and generated
-- separately.
HOS touch awrrpt_stub.lst
HOS touch awr_stub.lst
HOS touch awrddrpt_stub.lst
HOS touch awrdiff_stub.lst
HOS touch ashrpt_stub.lst
HOS touch awrsqrpt_stub.lst
HOS touch awrsqlrpt_stub.lst
-- The cs_amw_report flow eventually calls cs_pr_internal.sql which
-- runs `HOST rm "/tmp/sql2_pr_tmpfile_<session_sid>.sql"`.  We don't
-- know the session sid ahead of time, so pre-create the file at /tmp
-- by querying USERENV('SID') via NEW_VALUE.  Single & + TRIM because
-- NEW_VALUE preserves the column's display width including padding.
COLUMN my_sid NEW_VALUE my_sid
SELECT TRIM(SYS_CONTEXT('USERENV', 'SID')) AS my_sid FROM DUAL;
HOS touch "/tmp/sql2_pr_tmpfile_&my_sid..sql"
{defines}
@@{script_name}
EXIT
"""

def _format_define(name: str, value: Any) -> str:
    """Format one `DEFINE name = value;` line.

    Strings are wrapped in single quotes (escaping any embedded single 
    quotes by doubling them).  Numbers / None pass through.
    """
    if value is None or value == "":
        return f"-- DEFINE {name} not supplied (left as default)"
    sval = str(value).strip()
    # Detect "looks like a number" — pass through unquoted.
    if re.fullmatch(r"-?\d+(\.\d+)?", sval):
        return f"DEFINE {name} = {sval}"
    # String — escape single quotes and wrap.
    esc = sval.replace("'", "''")
    return f"DEFINE {name} = '{esc}'"

def build_wrapper_sql(
    script_name: str,
    defines: dict[str, Any],
    extra_defaults: dict[str, Any] | None = None,) -> str:
    """Compose the wrapper script body.

    `extra_defaults` are layered on top of the standard rdbms/admin 
    defaults, then the user-supplied `defines` are layered on top of 
    those.  The caller (catalog) passes script-family-specific extras
    like the cscripts `cs_reference` and `cs_file_prefix`.
    """
    # Common defaults the rdbms/admin scripts rely on.
    defaults = {
        "inst_num": 1,
        "num_days": 3,
        "inst_name": "FREE",
        "db_name": "FREE",
        "dbid": 0,
        "con_dbid": 0,
        # Oracle strips the path/extension from report_name and uses the
        # basename as the spool filename (plus .lst/.txt).  We default
        # to "awr_default" so the cscripts wrappers' `HOS cp awrrpt_*.*`
        # glob will actually match the spooled file.
        "report_name": "awr_default",
    }
    if extra_defaults:
        defaults.update(extra_defaults)
    merged = {**defaults, **defines}
    body_lines = [
        _format_define(k, v) for k, v in merged.items()
    ]
    return _WRAPPER_TEMPLATE.format(
        script_name=script_name,
        defines="\n".join(body_lines),
    )

def _find_script_on_disk(name: str) -> Path | None:
    res = _find_script_on_disk_inner(name)
    return res

def _find_script_on_disk_inner(name: str) -> Path | None:
    """Look up the script path on disk by its catalog name."""
    candidates = [
        Path(f"/Users/jey/db scripts/cscripts-master/{name}.sql"),
        Path(f"/Users/jey/Downloads/cscripts-master/{name}.sql"),
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None

def run_report(
    container: dict,
    report_id: str,
    report_name: str,
    binds: dict[str, Any] | None = None,
    timeout: int = 600,
    extra_defaults: dict[str, Any] | None = None,
    as_sysdba: bool = False,
    auto_detect: bool = True,) -> dict:
    """Run a catalog script inside the chosen container via SQL*Plus.

    `binds` is a dict of catalog variable name → user-supplied value.
    `extra_defaults` are family-specific preset values (e.g. cscripts 
    `cs_reference`) layered under the user binds.
    `as_sysdba` connects as the container username with the "as sysdba"
    privilege — needed for scripts that create scheduler jobs.
    `auto_detect` queries the database for inst_name, db_name, dbid, 
    and con_dbid so the user doesn't have to supply them.  Disable for
    a "raw" run that only uses caller-supplied DEFINEs.
    """
    binds = dict(binds or {})
    docker_name = container["docker_name"]
    user = container.get("username") or "system"
    pwd = container.get("password") or "Welcome123"
    svc = container.get("service_name") or "FREEPDB1"
    # Auto-promote SYS to SYSTEM for these scripts (they don't need SYSDBA).
    # Caller can override with as_sysdba=True.
    if not as_sysdba and user.lower() == "sys":
        user = "system"

    local_path = _find_script_on_disk(report_name)
    if not local_path:
        return {
            "ok": False,
            "error": f"script not found on disk: {report_name}.sql",
        }

    # Move local_dir up so the probe block (which runs before we compose
    # the wrapper) can reference it.  An assignment anywhere in the 
    # function would otherwise make `local_dir` a local for the whole
    # function and the probe block would UnboundLocalError.
    local_dir = local_path.parent

    # 0. Auto-detect inst_name/db_name/dbid/con_dbid from v$database +
    #    v$instance so the AWR scripts don't have to be told which DB
    #    they're targeting.  Only set values that aren't already supplied.
    if auto_detect and any(
        k not in binds for k in ("inst_name", "db_name", "dbid", "con_dbid")
    ):
        try:
            probe_wrapper = local_dir / f"_probe_{int(time.time()*1000)}.sql"
            try:
                probe_wrapper.write_text(
                    "SET PAGESIZE 0 FEEDBACK OFF HEADING OFF VERIFY OFF ECHO OFF\n"
                    "SELECT d.name||'|'||i.instance_name||'|'||\n"
                    "       d.dbid||'|'||d.con_dbid\n"
                    "FROM v$database d, v$instance i;\n"
                    "EXIT\n",
                    encoding="utf-8",
                )
            except Exception as _e:
                raise
            staging_probe = f"/tmp/probe_{int(time.time()*1000)}"
            subprocess.run(
                ["docker", "exec", docker_name, "mkdir", "-p", staging_probe],
                capture_output=True, text=True, timeout=30,
            )
            subprocess.run(
                ["docker", "cp", str(probe_wrapper),
                 f"{docker_name}:{staging_probe}/"],
                capture_output=True, text=True, timeout=30,
            )
            probe = subprocess.run(
                [
                    "docker", "exec", "-w", staging_probe, docker_name,
                    "/opt/oracle/product/23ai/dbhomeFree/bin/sqlplus", "-S",
                    f"{user}/{pwd}@{svc}",
                    f"@{probe_wrapper.name}",
                ],
                capture_output=True, text=True, timeout=30,)
            subprocess.run(
                ["docker", "exec", docker_name, "rm", "-rf", staging_probe],
                capture_output=True, text=True, timeout=10,)
            try:
                probe_wrapper.unlink()
            except OSError:
                pass
            for line in (probe.stdout or "").splitlines():
                line = line.strip()
                if "|" in line and line.count("|") >= 3:
                    parts = line.split("|")
                    if len(parts) >= 4:
                        if "db_name" not in binds:
                            binds["db_name"] = parts[0].strip()
                        if "inst_name" not in binds:
                            binds["inst_name"] = parts[1].strip()
                        try:
                            if "dbid" not in binds:
                                binds["dbid"] = int(parts[2].strip())
                            if "con_dbid" not in binds:
                                binds["con_dbid"] = int(parts[3].strip())
                        except (TypeError, ValueError):
                            pass
                        break
            # Stash probe output for diagnostics when nothing matches.
            if all(
                k in binds for k in
                ("inst_name", "db_name", "dbid", "con_dbid")
            ):
                pass
            # Stash probe output for diagnostics when nothing matches.
            if all(
                k in binds for k in
                ("inst_name", "db_name", "dbid", "con_dbid")
            ):
                pass
            else:
                _PROBE_DIAG["stdout"] = (probe.stdout or "")[:500]
                _PROBE_DIAG["stderr"] = (probe.stderr or "")[:500]
                _PROBE_DIAG["returncode"] = probe.returncode
        except Exception:
            # Probe failure is non-fatal; the script may still run with
            # caller-supplied DEFINEs.
            pass

    # 1. Compose the wrapper.sql and write it next to the script so we can
    # docker-cp both atomically.
    wrapper_name = f"_wrapper_{report_name}_{int(time.time()*1000)}.sql"
    wrapper_local = local_dir / wrapper_name
    wrapper_local.write_text(
        build_wrapper_sql(local_path.name, binds, extra_defaults=extra_defaults),
        encoding="utf-8",)

    staging_dir = f"/tmp/reports_{int(time.time())}_{report_name}"
    try:
        # 2. Create staging dir.
        mkdir = subprocess.run(
            ["docker", "exec", docker_name, "mkdir", "-p", staging_dir],
            capture_output=True, text=True, timeout=30,
        )
        if mkdir.returncode != 0:
            return {
                "ok": False,
                "error": "docker mkdir failed: "
                         f"{(mkdir.stderr or mkdir.stdout).strip()}",
            }

        # 3. Copy script + wrapper.
        for fp in (local_path, wrapper_local):
            cp = subprocess.run(
                ["docker", "cp", str(fp), f"{docker_name}:{staging_dir}/"],
                capture_output=True, text=True, timeout=60,
            )
            if cp.returncode != 0:
                return {
                    "ok": False,
                    "error": f"docker cp {fp.name} failed: "
                             f"{(cp.stderr or cp.stdout).strip()}",
                }

        # 4. Copy sibling subdirs the script may @@-include.
        cp_warnings: list[str] = []
        for sibling in local_dir.iterdir():
            if not sibling.is_dir() or sibling.name.startswith("."):
                continue
            _stem_lc = report_name.lower()
            _sub_lc = sibling.name.lower()
            if (
                _sub_lc.startswith(_stem_lc)
                or _sub_lc.endswith("_internal")
                or _sub_lc in {"include", "includes", "lib", "common", "shared", "sql", "scripts"}
                or _sub_lc.startswith("include")
            ):
                target_subdir = f"{staging_dir}/{sibling.name}"
                subprocess.run(
                    ["docker", "exec", docker_name, "mkdir", "-p", target_subdir],
                    capture_output=True, text=True, timeout=30,
                )
                cp = subprocess.run(
                    ["docker", "cp", str(sibling) + "/.",
                     f"{docker_name}:{target_subdir}/"],
                    capture_output=True, text=True, timeout=120,
                )
                if cp.returncode != 0:
                    cp_warnings.append(
                        f"{sibling.name}/: {(cp.stderr or cp.stdout).strip()}"
                    )

        # 5. Run sqlplus in the staging dir.
        sqlplus_bin = "/opt/oracle/product/23ai/dbhomeFree/bin/sqlplus"
        cmd = [
            "docker", "exec", "-w", staging_dir, docker_name,
            sqlplus_bin, "-S",
            f"{user}/{pwd}@{svc}{' as sysdba' if as_sysdba else ''}",
            f"@{wrapper_name}",
        ]
        started = time.time()
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout,
            )
            elapsed_ms = int((time.time() - started) * 1000)
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": f"sqlplus timed out after {timeout}s",
                "command": " ".join(cmd),
            }
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "elapsed_ms": elapsed_ms,
            "stdout": proc.stdout,
            "stderr": _filter_benign_stderr(proc.stderr),
            "command": " ".join(cmd),
            "staging_dir": staging_dir,
            "wrapper_name": wrapper_name,
            "copy_warnings": cp_warnings or None,
            "binds_used": dict(binds),
            "report_id": report_id,
            "report_name": report_name,
            "container": container["id"],
            "download_url": _capture_spool_file(
                docker_name, staging_dir, report_id, report_name,
                started_at=started,
            ),
        }
    finally:
        # 6. Best-effort cleanup of the staging dir.
        subprocess.run(
            ["docker", "exec", docker_name, "rm", "-rf", staging_dir],
            capture_output=True, text=True, timeout=30,
        )
        # 7. Clean up the local wrapper.sql.
        try:
            wrapper_local.unlink()
        except OSError:
            pass
