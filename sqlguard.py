"""A read-only check for SQL the agent asks Metabase to run.

Metabase does not make native queries read-only. Checked on 0.58 and 0.65
against PostgreSQL: ``DELETE``, ``CREATE TABLE`` and ``SELECT … INTO`` ran and
were committed although Metabase reported the query as *failed*; a second
statement after ``SELECT 1;`` ran; a ``DELETE`` inside ``WITH`` ran; and
``set_config(…)`` changed a pooled connection, so other users' queries on it
timed out. Whatever the database user Metabase connects with may do, a query
may do.

So before the plugin sends SQL it checks that it is one reading statement. The
check is deliberately conservative: when a construct means different things in
different databases, it takes the reading that hides less text, so it may refuse
an unusual but harmless query; it never lets through text it could not see.

* Only ``'…'`` strings, ``"…"`` and backquoted identifiers, ``--`` comments
  followed by a space (ended by a line feed or a carriage return) and ``/* … */``
  comments are skipped; not MySQL's and MariaDB's executable ``/*! … */``,
  ``/*M! … */`` or hints ``/*+ … */``. A backslash right before a quote inside a
  string is refused (``E'\''`` and MySQL close the string elsewhere than standard
  SQL does), and dollar quotes are not skipped.
* One statement (a trailing ``;`` is fine), starting with SELECT, WITH, VALUES,
  TABLE, SHOW, DESCRIBE or EXPLAIN.
* No keyword that writes, changes the session or a transaction, or locks
  (outside strings and quoted identifiers), and no function that changes server
  state or runs SQL given as text (``set_config``, ``pg_sleep``, ``dblink``,
  ``query_to_xml``, ``sleep``, ``load_file``…).

SQL the agent writes may not contain Metabase's ``{{…}}`` variables or ``[[…]]``
optional clauses (``{{#123}}`` would pull in another saved question's query).
Saved questions may; ``ops`` checks the questions and snippets they refer to.

This cannot see what a database function or view does: connect Metabase to the
database with a read-only user. The check keeps a well-meaning agent from
changing data by accident; it is not a sandbox.
"""
from __future__ import annotations

import re
from typing import List

MAX_SQL = 100_000

_START = {"select", "with", "values", "table", "show", "describe", "desc", "explain"}
_WORDS = {
    # writes and schema changes
    "insert", "update", "delete", "merge", "upsert", "create", "alter", "drop", "truncate", "rename",
    "grant", "revoke", "copy", "into", "comment",
    # running other code
    "call", "exec", "execute", "do", "prepare", "deallocate", "handler",
    # session, transaction, locks, maintenance
    "set", "reset", "discard", "begin", "commit", "rollback", "savepoint", "release", "start",
    "transaction", "lock", "unlock", "vacuum", "analyze", "reindex", "cluster", "refresh", "checkpoint",
    "listen", "notify", "unlisten", "attach", "detach", "pragma", "load", "unload", "import", "kill",
    "shutdown", "waitfor", "outfile", "dumpfile",
}
_FUNCTIONS = (
    "set_config", "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_terminate_backend", "pg_cancel_backend",
    "pg_reload_conf", "pg_rotate_logfile", "pg_promote", "pg_switch_wal", "pg_create_restore_point",
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "pg_notify", "pg_advisory_lock",
    "pg_advisory_xact_lock", "pg_try_advisory_lock", "lo_import", "lo_export", "lo_unlink", "lo_create",
    "lo_put", "lo_from_bytea", "dblink", "dblink_exec", "dblink_connect", "dblink_send_query", "query_to_xml",
    "query_to_xmlschema", "query_to_xml_and_xmlschema", "nextval", "setval", "sleep", "benchmark", "load_file",
    "get_lock", "release_lock", "sys_exec", "sys_eval", "xp_cmdshell", "sp_executesql", "openrowset",
    "opendatasource", "openquery",
)
_FUNC_RE = re.compile(r"\b(" + "|".join(_FUNCTIONS) + r")\s*\(", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z_][a-z0-9_$]*", re.IGNORECASE)


class UnsafeSQL(Exception):
    """The SQL is not a single reading statement. Safe to show."""


def _visible(sql: str) -> str:
    """The text a database would read as code: strings, quoted identifiers and plain comments blanked."""
    out: List[str] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        two = sql[i:i + 2]
        if c in ("'", '"', "`"):
            j = i + 1
            while j < n:
                if sql[j] == "\\" and j + 1 < n and sql[j + 1] == c:
                    raise UnsafeSQL("a backslash right before a quote inside a string or name is read differently by "
                                    "different databases; write a quote inside a string as two quotes ('')")
                if sql[j] == c:
                    if j + 1 < n and sql[j + 1] == c:  # doubled quote inside
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                raise UnsafeSQL("a quote is not closed")
            out.append(" " if c == "'" else " q ")
            i = j + 1
        elif two == "--" and (i + 2 >= n or sql[i + 2] in " \t\r\n"):
            ends = [k for k in (sql.find("\n", i), sql.find("\r", i)) if k >= 0]
            i = min(ends) if ends else n
            out.append(" ")
        elif two == "/*" and sql[i + 2:i + 3] not in ("!", "+") and sql[i + 2:i + 4].upper() != "M!":
            j = sql.find("*/", i + 2)
            if j < 0:
                raise UnsafeSQL("a /* comment is not closed")
            out.append(" ")
            i = j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def check(sql: str, *, saved: bool = False) -> str:
    """The SQL to send (trailing semicolons removed), or UnsafeSQL with the reason.

    ``saved``: the SQL of a saved question, which may use Metabase's ``{{…}}``
    variables and ``[[…]]`` optional clauses (the caller checks the questions and
    snippets they refer to). SQL the agent writes may not."""
    if not isinstance(sql, str) or not sql.strip():
        raise UnsafeSQL("the SQL is empty")
    if len(sql) > MAX_SQL:
        raise UnsafeSQL(f"the SQL is longer than {MAX_SQL} characters")
    if "\x00" in sql:
        raise UnsafeSQL("the SQL contains a NUL character")
    text = sql.strip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    visible = _visible(text)
    if not saved and ("{{" in visible or "[[" in visible):
        raise UnsafeSQL("Metabase's {{…}} variables and [[…]] clauses are for saved questions; write the values "
                        "into the SQL (or run the saved question with parameters)")
    # In a saved question, optional clauses [[ … ]] are SQL; {{ … }} are values filled in by Metabase.
    code = visible.replace("[[", " ").replace("]]", " ")
    if ";" in code:
        raise UnsafeSQL("only one statement may be run (found a ';' between statements)")
    words = [w.lower() for w in _WORD_RE.findall(re.sub(r"\{\{.*?\}\}", " ", code))]
    first = next((w for w in words), "")
    if first not in _START:
        raise UnsafeSQL("only reading queries may be run: start with SELECT, WITH, VALUES, TABLE, SHOW, DESCRIBE "
                        f"or EXPLAIN (got {first.upper() or 'nothing'})")
    _check_words(words, code)
    return text


def _check_words(words: List[str], code: str) -> None:
    bad = sorted({w for w in words if w in _WORDS})
    if bad:
        raise UnsafeSQL(
            f"only reading queries may be run, and this one contains {', '.join(w.upper() for w in bad)}. If that is "
            "a column or table name, quote it (\"name\", or `name` on MySQL).")
    match = _FUNC_RE.search(code)
    if match:
        raise UnsafeSQL(f"the function {match.group(1)}() changes server state or runs other SQL, so it may not be "
                        "used")


def check_fragment(sql: str) -> None:
    """A piece of SQL pasted into a query (a Metabase snippet): no statements, writes or state changes."""
    if not isinstance(sql, str) or not sql.strip():
        return
    if len(sql) > MAX_SQL or "\x00" in sql:
        raise UnsafeSQL("the snippet is too long or contains a NUL character")
    code = _visible(sql).replace("[[", " ").replace("]]", " ")
    if ";" in code:
        raise UnsafeSQL("the snippet contains a ';'")
    _check_words([w.lower() for w in _WORD_RE.findall(re.sub(r"\{\{.*?\}\}", " ", code))], code)


__all__ = ["check", "check_fragment", "UnsafeSQL", "MAX_SQL"]
