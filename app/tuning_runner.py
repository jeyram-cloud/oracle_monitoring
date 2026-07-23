"""Runtime helpers for the SQL Tuning tab.

The catalog entries reference the original .sql files in
/Users/jey/my_favorite_scripts_2010/. This module:

  * reads the .sql file (cached in memory)
  * converts SQL*Plus `&var` and `&&var` substitution into Oracle :bind vars
  * handles a small set of SQL*Plus directives we want to keep working
    (`set lines ...`, `set pagesize ...`, `col ...`, `break on ...`, `compute ...`)
  * executes the rewritten SQL/PLSQL block and returns rows + dbms_output

A few scripts use Oracle SQL features that are not trivially portable to
python-oracledb:

  * `accept ... prompt` - we ignore the prompt and use the bind defaults
  * `spool` / `undef`     - no-op
  * `&var` / `&&var`      - replaced by :var
  * `set serveroutput on` - always on for needs_plsql scripts

We treat every script as a single `;`-separated statement list. We
submit one statement at a time and let oracledb handle the bind variables.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

# The user's source directory (Kerry Osborne scripts).
SOURCE_DIR = Path("/Users/jey/my_favorite_scripts_2010")

# ---------------------------------------------------------------------------
# Caching the on-disk .sql files.
# ---------------------------------------------------------------------------
_cache: dict[str, str] = {}
_cache_lock = threading.Lock()


# SQL*Plus positional substitution (`&1`, `&2`, …) — also accepts
# alphabetic names (`&1_event` would match, but the common case is
# bare numbers).  We do NOT touch `&1` inside string literals; that
# is handled by the same literal-substitution pass as `&name`.
_AMP_VAR_RE = re.compile(r"&{1,2}([A-Za-z_][A-Za-z0-9_]*|\d+)")
_AMP_NUM_RE = re.compile(r"&{1,2}(\d+)")


def read_script_source(name: str) -> str:
    """Return the raw text of /Users/jey/my_favorite_scripts_2010/{name}.sql."""
    key = name.lower()
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    path = SOURCE_DIR / f"{key}.sql"
    if not path.exists():
        raise FileNotFoundError(f"tuning script not found: {path}")
    text = path.read_text(encoding="utf-8", errors="replace")
    with _cache_lock:
        _cache[key] = text
    return text


# ---------------------------------------------------------------------------
# SQL*Plus → Oracle translator.
# ---------------------------------------------------------------------------
# SQL*Plus substitution variables:  &var, &&var, '..&var..' etc.
# We treat the script's "expected bind" names from the catalog as the
# authoritative list, and emit Oracle :bind placeholders for any of them
# that appear in the body.  Unknown &var references are kept as bind
# placeholders so they fail fast rather than being silently swallowed.

_AMP_VAR_RE = re.compile(r"&{1,2}([A-Za-z_][A-Za-z0-9_]*|\d+)")


def _strip_set_col_directives(text: str) -> str:
    """Drop SQL*Plus-specific directives that the parser doesn't understand.

    We keep the comments for context.  Directives we drop:
      set ...       - any SET command (long, linesize, pagesize, head, feedback, etc.)
      col ...       - column formatting
      break on ...
      compute ...
      ttitle / btitle
      clear ...
      accept ...   - including continuation lines (`prompt`, `default`)
      spool / undef
      repheader / repfooter
      rem
      ----         - decorative separator lines (a line that is just
                     dashes and whitespace, e.g. the eDB360-style
                     file headers)

    The `accept` directive in SQL*Plus can span multiple lines using
    trailing `-` continuations and a `prompt` / `default` sub-clause
    on the next line; we drop all of those continuations.
    """
    # Stage 1: drop multi-line `accept ...` blocks.  We walk the file
    # line-by-line, dropping any line that starts with `accept` and any
    # following continuation lines (lines ending in `-`, or lines that
    # are the `prompt` / `default` sub-clauses of the accept).
    cont_kw = re.compile(
        r"^\s*(set|col|break|compute|ttitle|btitle|clear|accept|spool|undef|"
        r"repfooter|repheader|rem|column|prompt|default)\b",
        re.IGNORECASE,
    )
    var_kw = re.compile(r"^\s*var\b[^\n;]*;?\s*$", re.IGNORECASE | re.MULTILINE)
    # Capture `var name varchar2(N)` declarations so we know the host
    # variable's declared size.  When the script later references
    # :name, the bind we hand to oracledb needs to be a string of at
    # least that length; otherwise Oracle raises ORA-06502 "character
    # string buffer too small" on the `select ... into :name from ...`
    # (because the bind's allocated length is 0).  See e.g.
    # flush_sql.sql which has `var name varchar2(50)`.
    var_decl_re = re.compile(
        r"^\s*var\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:varchar2|char|varchar)\s*\(\s*(\d+)\s*\)",
        re.IGNORECASE,
    )
    var_size: dict[str, int] = {}
    out_lines: list[str] = []
    i = 0
    lines = text.splitlines()
    while i < len(lines):
        line = lines[i]
        if re.match(r"^\s*accept\b", line, re.IGNORECASE):
            # drop this line and any continuations
            i += 1
            while i < len(lines) and (
                lines[i].rstrip().endswith("-")
                or re.match(r"^\s*(prompt|default)\b", lines[i], re.IGNORECASE)
            ):
                i += 1
            continue
        # drop decorative separator lines (e.g. `------...`) — any
        # line that is only dashes (with optional whitespace)
        if re.match(r"^\s*-+\s*$", line):
            i += 1
            continue
        # drop `var name varchar2(N)` SQL*Plus variable declarations.
        # We can detect them at line level too, but a separate regex
        # pass lets us handle multi-line variants like `var name \n  varchar2(50)`.
        vm = var_decl_re.match(line)
        if vm:
            var_size[vm.group(1).lower()] = int(vm.group(2))
            i += 1
            continue
        if re.match(r"^\s*var\b", line, re.IGNORECASE):
            i += 1
            continue
        if cont_kw.match(line):
            # single-line directive
            i += 1
            continue
        out_lines.append(line)
        i += 1
    text = "\n".join(out_lines)
    # Second pass: any `var` declaration that survived (e.g. multi-line)
    text = var_kw.sub("", text)
    return text, var_size


def get_declared_var_sizes(name: str) -> dict[str, int]:
    """Return a dict of {var_name_lower: declared_size_in_chars} for
    any `var name varchar2(N)` declarations in the named script.
    """
    raw = read_script_source(name)
    text, var_size = _strip_set_col_directives(raw)
    return var_size


def _convert_amp_vars(text: str, known_inputs: list[str], params: dict[str, Any] | None = None) -> tuple[str, dict[str, str]]:
    """Replace `&var` / `&&var` with Oracle :var binds.

    For the doubled-quote pattern ``''&var''`` (which appears inside
    PL/SQL string literals) we do a *literal* interpolation at script
    prep time rather than emitting a :var bind, because oracledb's
    pre-parser chokes on binds inside string literals.

    For positional substitution (`&1`, `&2`, … — common in Karl Arao's
    xt_scripts) we map the *Nth* positional reference to the *Nth* input
    declared in the catalog.  So `&1` with a catalog input list of
    `[{"name": "event_name"}]` resolves to the value of `event_name`.

    Karl Arao's xt_scripts also use a SQL*Plus conditional syntax
    `&_IF_ORA11_OR_HIGHER  <line>` — every line that starts with that
    token has just the token stripped (we always run on 11g+ so the
    "include this line" branch is the right one to keep, and we drop
    the guard prefix).  We also support `&_IF_ORA12_OR_HIGHER`,
    `&_IF_ORA10_OR_HIGHER`, etc. — anything matching
    `&_IF_ORA\d+_(OR_)?(HIGHER|LOWER)` is a SQL*Plus include-guarded
    line and we drop the guard (the rest of the line stays).

    Returns the rewritten text plus a mapping {name: value} for every
    bind variable the script references (either via &var or via a colon).
    """
    if params is None:
        params = {}
    # known_set: lowercased alphabetic name → canonical name.
    known_set = {i["name"].lower(): i["name"] for i in known_inputs}
    # known_inputs_ordered: list of inputs in the order they were
    # declared.  This is what &1, &2, &3... should resolve to.
    known_inputs_ordered = [i["name"] for i in known_inputs]

    # Drop SQL*Plus include-guard lines: `&_IF_ORAxx_OR_HIGHER  <sql>`.
    # We always run on 11g+ so the "include" branch is the right one.
    # The pattern matches the *prefix*; we drop just the prefix token,
    # then leave the rest of the line intact.  In xt_scripts usage the
    # prefix is always at the start of the line.
    text = re.sub(
        r"^\s*&_IF_ORA\d+_(?:OR_)?(?:HIGHER|LOWER)\b\s*",
        "",
        text,
        flags=re.MULTILINE,
    )

    def repl(m: re.Match) -> str:
        name = m.group(1)
        # Positional (numeric) reference: bind to the Nth catalog input.
        if name.isdigit():
            idx = int(name) - 1
            if 0 <= idx < len(known_inputs_ordered):
                return f":{known_inputs_ordered[idx]}"
            return f":{name}"  # out-of-range, fall through
        # Alphabetic reference: look up in known_set.
        canonical = known_set.get(name.lower(), name)
        return f":{canonical}"

    # SQL*Plus substitution patterns:
    #
    # 1. `'...'&var'...'`     - any `&var` inside a quoted string gets
    #                          literal substitution.  The value is
    #                          embedded directly in the string (with
    #                          quote-escaping) and no bind is needed.
    #                          This handles patterns like `nvl('&var',x)`,
    #                          `'%&var%'`, `'&var%'`, etc.
    # 2. `''&var''`           - inside a PL/SQL string literal, two
    #                          adjacent single-quotes are a literal
    #                          apostrophe.  Same treatment as #1: literal
    #                          substitution.
    # 3. `&var` (or `&&var`)  - outside a quoted string, replace with
    #                          :var bind.
    def repl_dq(m: re.Match) -> str:
        full = m.group(0)
        name_match = re.search(r"&{1,2}([A-Za-z_][A-Za-z0-9_]*|\d+)", full)
        if not name_match:
            return full
        name = name_match.group(1)
        if name.isdigit():
            idx = int(name) - 1
            if 0 <= idx < len(known_inputs_ordered):
                canonical = known_inputs_ordered[idx]
            else:
                canonical = name
        else:
            canonical = known_set.get(name.lower(), name)
        val = params.get(canonical, "")
        if val is None:
            val = ""
        escaped = str(val).replace("'", "''")
        return full.replace(name_match.group(0), escaped)

    # First pass: any single-quoted string containing &var → literal
    # substitution (handles `nvl('&var',...)` AND `'%&var%'`).
    out = re.sub(
        r"'[^'\n]*&{1,2}(?:[A-Za-z_][A-Za-z0-9_]*|\d+)[^'\n]*'",
        repl_dq,
        text,
    )
    # Second pass: bare &var / &&var → :var bind.
    out = re.sub(r"&{1,2}([A-Za-z_][A-Za-z0-9_]*|\d+)", repl, out)
    return out, known_set

def _strip_comments(text: str) -> str:
    """Drop `--` line comments but keep /* ... */ since some scripts use them.

    We need to drop comments that start mid-line too (e.g. `-- don't`
    inside a SQL line) but we also have to be careful not to eat
    apostrophes inside string literals (e.g. `put_line('--')` would
    be broken by a naive `--[^\n]*` stripper).

    Approach: walk the text character by character tracking string state,
    and drop everything from `--` to the next newline ONLY when outside
    a string literal.
    """
    out: list[str] = []
    i = 0
    in_str = False
    while i < len(text):
      c = text[i]
      if c == "'":
          out.append(c)
          if in_str and i + 1 < len(text) and text[i + 1] == "'":
              out.append("'")
              i += 2
              continue
          in_str = not in_str
      elif c == "-" and not in_str and i + 1 < len(text) and text[i + 1] == "-":
          # Comment starts at this position.  Drop until newline.
          j = text.find("\n", i)
          if j == -1:
              j = len(text)
          i = j
      else:
          out.append(c)
      i += 1
    return "".join(out)


def _split_statements(text: str) -> list[str]:
    """Split on `;` followed by `/` or end-of-text.  Each entry is one block.

    PL/SQL blocks (begin/end or declare/begin/end) must stay together.
    We only split on `;` that isn't inside a `begin`...`end;` block, and
    we always keep any block that starts with `begin` (case-insensitive)
    together as a single statement.

    Some scripts (e.g. build_bind_vars) wrap a small PL/SQL block
    around a list of SQL statements that we want to execute one-by-one.
    For those, we detect the end of the PL/SQL block (the first `end;`
    followed by optional `/`) and split the rest on `;`.
    """
    # Normalize: SQL*Plus uses `/` on its own line to terminate; we'll
    # treat the `/` as a statement separator too.
    text = text.replace("\n/\n", ";\n").replace("\n/", ";\n")

    # Quick check: does this look like a multi-statement PL/SQL block?
    # If so, return the whole text as one statement so we can run it
    # through oracledb's PL/SQL execution path.
    if re.search(r"\b(declare|begin)\b", text, re.IGNORECASE):
        # See if the PL/SQL block has an explicit `end;` terminator.
        # If so, split into [block, ...rest split on ;].
        end_match = re.search(r"\bend\s*;\s*", text, re.IGNORECASE)
        if end_match:
            head = text[: end_match.end()]
            tail = text[end_match.end():]
            # PL/SQL block: strip trailing semicolons and add one.
            head = re.sub(r"[\s;/]*$", "", head)
            out = [head + ";"]
            # Tail: split on `;`
            for part in tail.split(";"):
                p = part.strip()
                if p:
                    out.append(p + ";")
            return out
        # No explicit end (e.g. anonymous block that's the whole script).
        out = re.sub(r"[\s;/]*$", "", text)
        return [out + ";"]

    parts: list[str] = []
    buf: list[str] = []
    in_str = False
    i = 0
    while i < len(text):
        c = text[i]
        if c == "'":
            buf.append(c)
            if in_str and i + 1 < len(text) and text[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            in_str = not in_str
        elif c == ";" and not in_str:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _to_bind_value(raw: Any, kind: str) -> Any:
    """Coerce a string from the URL into the right Python type for oracledb."""
    if raw is None:
        return None
    if kind == "int":
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            # SQL*Plus NVL()s everything to default; we mimic that by passing None.
            return None
    if raw == "":
        return None
    return str(raw)


def prepare_script(
    name: str,
    inputs: list[dict[str, Any]],
    params: dict[str, str],
) -> tuple[list[str], dict[str, Any], list[str]]:
    """Load the script, rewrite it for oracledb, and return
    (statements, bind_dict, statements_with_plsql).

    The `statements` list is a list of SQL text blocks ready for
    cursor.execute(stmt, binds).

    For PL/SQL scripts the entire body is one statement; we capture
    dbms_output separately (see run_script below).
    """
    raw = read_script_source(name)
    # 1) drop SQL*Plus-only directives
    text, var_size = _strip_set_col_directives(raw)
    # 2) drop line comments (apostrophes in comments no longer confuse
    #    the literal-substitution and bind-detection passes below)
    text = _strip_comments(text)
    # 3) convert &var → :var
    text, known = _convert_amp_vars(text, inputs, params)
    # 4) build the bind dict (start with all known inputs; we'll prune
    #    any that aren't actually referenced, plus add any references
    #    that the script declares with `var` or otherwise references
    #    via :name but doesn't accept from the user).
    binds: dict[str, Any] = {}
    for spec in inputs:
        nm = spec["name"]
        v = params.get(nm, spec.get("default", ""))
        binds[nm] = _to_bind_value(v, spec.get("kind", "text"))
    # 5) detect :name references in the rewritten text and merge in any
    #    we missed (e.g. `var isdigits number` declares a SQL*Plus
    #    variable that the script then references as :isdigits; we need
    #    to supply a default so the bind doesn't fail with DPY-4010).
    #    We have to skip colons that are inside string literals —
    #    otherwise patterns like `replace(name,':',':N')` or
    #    `to_char(d,'HH24:MI')` would falsely look like bind refs.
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
            m = re.match(r":([A-Za-z_][A-Za-z0-9_]*)", text[i:])
            if m:
                colon_used.add(m.group(1))
                i += len(m.group(0))
                continue
        i += 1
    # amp_used: count &var references that survived into the rewritten
    # text as a :var bind.  Literal substitutions (inside a string) and
    # comments have already been stripped, so the only remaining &var
    # are real bind placeholders.
    amp_used = set(_AMP_VAR_RE.findall(text))
    wanted = colon_used | amp_used
    # Prune any input that wasn't actually used (literal-substituted or
    # never referenced) so we don't get DPY-4008 "no bind placeholder".
    for name in list(binds):
        if name not in wanted:
            del binds[name]
    for name in wanted:
        if name not in binds:
            # If the script declared a `var name varchar2(N)`, we need
            # to bind a string of at least N chars so Oracle doesn't
            # raise ORA-06502 "buffer too small" on the
            # `select ... into :name` line.  Use a placeholder string
            # of spaces — it'll be overwritten by the SELECT INTO
            # anyway.  Default 4000 is safe for almost all cases.
            sz = var_size.get(name.lower(), 4000)
            binds[name] = " " * sz
        elif binds[name] is None and name.lower() in var_size:
            # Same fix: the user didn't provide a value, but the script
            # declared a varchar2(N).  We still need a real string of
            # length >= N.
            sz = var_size[name.lower()]
            binds[name] = " " * sz
    # 6) split on `;`/`/`
    statements = _split_statements(text)
    return statements, binds, statements
