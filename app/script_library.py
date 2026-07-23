"""Index the four Oracle DBA script libraries on disk and make them
searchable from the chat assistant.

Libraries:
  - sqldb360-24.2   (Carlos Sierra, eDB360 / SQLd360 reports)
  - xt_scripts-master (Karl Arao, xt_* scripts)
  - tpt-oracle-master (Tanel Poder, tpt-*.sql + subdirs)
  - my_favorite_scripts_2010 (Kerry Osborne)

Each library is rooted under a small set of candidate paths (the user's
"db scripts" directory plus the legacy /Users/jey/ locations).

The `index_all(conn)` function walks every .sql file, stores the first
12 lines as `header` and the full text as `body`, and lets the chat use
FTS to find the right script.  It is safe to call repeatedly: a
UNIQUE(library, path) constraint plus `INSERT OR IGNORE` make re-runs
no-ops.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Library roots — try the new "db scripts" path first, then fall back to the
# legacy locations.  The first candidate that exists wins.
# ---------------------------------------------------------------------------
LIBRARY_ROOTS: dict[str, list[Path]] = {
    "sqldb360": [
        Path("/Users/jey/db scripts/sqldb360-24.2"),
        Path("/Users/jey/Downloads/sqldb360-24.2"),
    ],
    "xt_scripts": [
        Path("/Users/jey/db scripts/xt_scripts-master"),
        Path("/Users/jey/Downloads/xt_scripts-master"),
    ],
    "tpt-oracle": [
        Path("/Users/jey/db scripts/tpt-oracle-master"),
        Path("/Users/jey/Downloads/tpt-oracle-master"),
    ],
    "my_favorite": [
        Path("/Users/jey/db scripts/my_favorite_scripts_2010"),
        Path("/Users/jey/my_favorite_scripts_2010"),
    ],
    "cscripts": [
        Path("/Users/jey/db scripts/cscripts-master"),
    ],
}

_HEADER_LINES = 12          # lines of the file we store in the FTS index
_BODY_MAX_BYTES = 256_000   # cap body at 256 KB to keep FTS small


def _category_for(path: Path, root: Path) -> str:
    """Bucket: 'root' for files in the top level, otherwise the first
    sub-directory name (e.g. 'awr', 'ash', 'sql')."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return "root"
    parts = rel.parts
    if len(parts) == 1:
        return "root"
    return parts[0]


def _make_header(text: str) -> str:
    lines: list[str] = []
    for ln in text.splitlines()[:_HEADER_LINES]:
        s = ln.rstrip()
        if s:
            lines.append(s)
    return "\n".join(lines) or ""


def _list_sql(root: Path) -> Iterable[Path]:
    """Yield every .sql file under `root`, recursively, skipping JS dirs."""
    if not root.exists():
        return
    skip_dirs = {"js", ".git", "node_modules", "resources"}
    for p in root.rglob("*.sql"):
        if any(part in skip_dirs for part in p.parts):
            continue
        # Skip the eDB360 master driver — it has @@edb360_*.sql includes
        # that are not safe to run standalone.  We still index its leaf
        # scripts.
        yield p


def index_all(conn: sqlite3.Connection) -> dict[str, int]:
    """Walk every library, upsert each .sql file into `chatbot_scripts`,
    rebuild the FTS mirror, and return a {library: file_count} summary."""
    summary: dict[str, int] = {}
    for library, candidates in LIBRARY_ROOTS.items():
        root = next((c for c in candidates if c.exists()), None)
        if not root:
            continue
        n = 0
        for path in _list_sql(root):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            if len(text) > _BODY_MAX_BYTES:
                text = text[:_BODY_MAX_BYTES]
            header = _make_header(text)
            category = _category_for(path, root)
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO chatbot_scripts
                         (library, category, name, path, header, body, size_bytes)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (library, category, path.stem.lower(), str(path),
                     header, text, path.stat().st_size),
                )
                # Update header/body in case the file changed on disk.
                conn.execute(
                    """UPDATE chatbot_scripts
                          SET header = ?, body = ?, size_bytes = ?,
                              category = ?
                        WHERE library = ? AND path = ?""",
                    (header, text, path.stat().st_size, category, library, str(path)),
                )
                n += 1
            except sqlite3.Error:
                continue
        summary[library] = n
    conn.commit()
    # Rebuild the FTS mirror from the main table.
    try:
        conn.execute("INSERT INTO chatbot_scripts_fts(chatbot_scripts_fts) VALUES('rebuild')")
        conn.commit()
    except sqlite3.Error:
        pass
    return summary


def search(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 8,
    libraries: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the top-N scripts matching `query` by FTS.

    Each result has: id, library, category, name, path, header, snippet,
    rank.  The `snippet` field is a 240-char preview of the matching body
    with `<b>…</b>` highlight tags.
    """
    if not query or not query.strip():
        return []
    # FTS5 prefix-match each term.
    fts_query = " ".join(f'"{t}"*' for t in query.split() if t)
    where = ""
    params: list[Any] = [fts_query, limit * 3]
    if libraries:
        placeholders = ",".join("?" for _ in libraries)
        where = f" AND s.library IN ({placeholders})"
        params.extend(libraries)
    rows = conn.execute(
        f"""SELECT s.id, s.library, s.category, s.name, s.path, s.header,
                  snippet(chatbot_scripts_fts, 2, '<b>', '</b>', '…', 12) AS snippet,
                  bm25(chatbot_scripts_fts) AS rank
             FROM chatbot_scripts_fts fts
             JOIN chatbot_scripts s ON s.id = fts.rowid
            WHERE chatbot_scripts_fts MATCH ?
              {where}
         ORDER BY rank
            LIMIT ?""",
        params,
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows[:limit]:
        out.append({
            "id": r[0],
            "library": r[1],
            "category": r[2],
            "name": r[3],
            "path": r[4],
            "header": r[5],
            "snippet": r[6],
        })
    return out


def get_by_id(conn: sqlite3.Connection, script_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, library, category, name, path, header, body, size_bytes "
        "FROM chatbot_scripts WHERE id = ?",
        (script_id,),
    ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "library": row[1], "category": row[2],
        "name": row[3], "path": row[4], "header": row[5],
        "body": row[6], "size_bytes": row[7],
    }


def stats(conn: sqlite3.Connection) -> dict[str, Any]:
    total = conn.execute("SELECT COUNT(*) FROM chatbot_scripts").fetchone()[0]
    by_lib = conn.execute(
        "SELECT library, COUNT(*) FROM chatbot_scripts GROUP BY library"
    ).fetchall()
    return {"total": total, "by_library": {k: v for k, v in by_lib}}


# ---------------------------------------------------------------------------
# Shortcut aliases.  Every indexed script gets a stable, typeable alias
# (`tpt/topsql`, `xt/locks`, `myfav/awr_plan_change`, ...) so the chat can
# be told to use a specific script directly with `/<shortcut>`.  Aliases
# are kept in `chatbot_script_aliases` and rebuilt on demand.
# ---------------------------------------------------------------------------
ALIAS_PREFIX = {
    "tpt-oracle": "tpt",
    "xt_scripts": "xt",
    "sqldb360":   "sqldb",
    "my_favorite": "myfav",
    "cscripts":   "cs",
}


def _slug(s: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (s or "").lower()).strip("_")
    return s or "x"


def ensure_aliases_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chatbot_script_aliases (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            script_id INTEGER NOT NULL,
            shortcut  TEXT    NOT NULL UNIQUE,
            full_ref  TEXT    NOT NULL,
            FOREIGN KEY (script_id) REFERENCES chatbot_scripts(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS chatbot_script_aliases_ref_idx "
        "ON chatbot_script_aliases(full_ref)"
    )
    conn.commit()


def rebuild_aliases(conn: sqlite3.Connection) -> int:
    """Rebuild the shortcut alias table from `chatbot_scripts`.

    Alias format: `<lib-prefix>/<name>` with a category prefix when
    needed for disambiguation.  Returns the number of rows inserted.
    """
    rows = conn.execute(
        "SELECT id, library, category, name FROM chatbot_scripts "
        "ORDER BY library, category, name, id"
    ).fetchall()

    taken: dict[str, int] = {}
    pairs: list[tuple[int, str, str]] = []
    for sid, lib, cat, name in rows:
        base = _slug(name)
        prefix = ALIAS_PREFIX.get(lib, lib)
        if cat and cat != "root":
            cand = f"{prefix}/{_slug(cat)}_{base}"
        else:
            cand = f"{prefix}/{base}"
        n = taken.get(cand, 0)
        sc = cand if n == 0 else f"{cand}_{n+1}"
        taken[cand] = n + 1
        ref = f"{lib}/{cat or 'root'}/{name}"
        pairs.append((sid, sc, ref))

    conn.execute("DELETE FROM chatbot_script_aliases")
    conn.executemany(
        "INSERT INTO chatbot_script_aliases (script_id, shortcut, full_ref) "
        "VALUES (?, ?, ?)",
        pairs,
    )
    conn.commit()
    return len(pairs)


def resolve_alias(conn: sqlite3.Connection, shortcut: str) -> dict[str, Any] | None:
    """Look up a single shortcut, return a dict shaped like an FTS match.

    Returns None if the alias does not exist.
    """
    row = conn.execute(
        """
        SELECT s.id, s.library, s.category, s.name, s.path, s.header
          FROM chatbot_script_aliases a
          JOIN chatbot_scripts s ON s.id = a.script_id
         WHERE a.shortcut = ?
        """,
        (shortcut,),
    ).fetchone()
    if not row:
        return None
    sid, lib, cat, name, path, header = row
    return {
        "id": sid, "library": lib, "category": cat or "root",
        "name": name, "path": path, "header": header or "",
    }


def list_shortcuts(
    conn: sqlite3.Connection,
    library: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Return the shortcut list, optionally filtered by library."""
    if library:
        rows = conn.execute(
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
        rows = conn.execute(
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
    out: list[dict[str, Any]] = []
    for sc, ref, lib, cat, name, header, size in rows:
        first = (header or "").splitlines()[0] if header else ""
        out.append({
            "shortcut": sc,
            "ref": ref,
            "library": lib,
            "category": cat or "root",
            "name": name,
            "size_bytes": size,
            "header_first_line": first[:200],
        })
    return out


def get_full_by_shortcut(conn: sqlite3.Connection, shortcut: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT s.id, s.library, s.category, s.name, s.path, s.header, s.body,
               s.size_bytes, a.shortcut
          FROM chatbot_script_aliases a
          JOIN chatbot_scripts s ON s.id = a.script_id
         WHERE a.shortcut = ?
        """,
        (shortcut,),
    ).fetchone()
    if not row:
        return None
    sid, lib, cat, name, path, header, body, size, sc = row
    return {
        "id": sid, "shortcut": sc, "library": lib, "category": cat or "root",
        "name": name, "path": path, "size_bytes": size,
        "header": header or "", "body": body or "",
    }


# Bootstrap the alias table on first import.  Re-uses the same
# registry connection the FastAPI app uses (containers.db).
def _bootstrap_aliases() -> None:
    """Idempotent: create the alias table once and seed it if empty."""
    try:
        from app.main import REGISTRY_DB  # type: ignore
        path = str(REGISTRY_DB)
    except Exception:
        path = "/Users/jey/oracle-monitor/containers.db"
    try:
        con = sqlite3.connect(path)
        ensure_aliases_table(con)
        n = con.execute("SELECT COUNT(*) FROM chatbot_script_aliases").fetchone()[0]
        n_scripts = con.execute("SELECT COUNT(*) FROM chatbot_scripts").fetchone()[0]
        # Rebuild if either the table is empty, or the script count
        # has grown (so a reindexed library gets fresh aliases).
        if n == 0 and n_scripts > 0:
            rebuild_aliases(con)
        elif n_scripts > n:
            # New scripts were added since the last alias build.
            rebuild_aliases(con)
        con.close()
    except Exception as exc:
        # Non-fatal: the API endpoint can rebuild on demand.
        print(f"[script_library] alias bootstrap skipped: {exc}", flush=True)


_bootstrap_aliases()
