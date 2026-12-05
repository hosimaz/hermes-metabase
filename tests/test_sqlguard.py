"""The read-only SQL check: what it lets through, and that it never hides text a database would run."""
from __future__ import annotations

import pytest

from hermes_metabase import sqlguard

ALLOWED = [
    "select * from orders",
    "SELECT a, 'delete; drop' FROM t -- delete everything\n WHERE x = 1;",
    'select "update", "set" from t',
    "select `update` from t",
    "with x as (select 1) select * from x",
    "(select 1) union (select 2)",
    "explain select 1",
    "show tables",
    "select last_update, created_at, reset_at from t",
    "select 'it''s' as s",
    "/* note */ select 1",
    "values (1), (2)",
    "select replace(name, '-', '') from t",
    "select 1 -- note\r\n from t",
]

REFUSED = [
    ("delete from t", "start with SELECT"),
    ("update t set a = 1", "start with SELECT"),
    ("select 1; delete from t", "one statement"),
    ("with d as (delete from t returning *) select * from d", "DELETE"),
    ("select * into x from t", "INTO"),
    ("select set_config('statement_timeout', '1', false)", "set_config"),
    ("select pg_sleep(100)", "pg_sleep"),
    ("select query_to_xml('delete from t', true, true, '')", "query_to_xml"),
    ("select dblink('x', 'y')", "dblink"),
    ("select * from t for update", "UPDATE"),
    ("copy t to '/tmp/x'", "start with SELECT"),
    ("select 1 /* unclosed", "not closed"),
    ("select 'open", "not closed"),
    ("", "empty"),
    ("select 1\x00", "NUL"),
]

# Text that one database reads as a comment or string but another runs as code: never hidden.
SMUGGLED = [
    "select 'a\\'; delete from t; --'",   # backslash is not an escape in standard SQL
    "select 1 # 1; delete from t",        # '#' is an operator in PostgreSQL
    "select 1 --1\n; delete from t",      # '--1' is minus minus one in MySQL
    "select /*! delete */ 1",             # MySQL runs /*! … */
    "select $$; delete from t; $$",       # '$$' is not a quote in MySQL
    "select /* /* */ delete from t /* */",  # comments do not nest in MySQL
    "select E'\\''; delete from t; --'",    # E'' strings and MySQL close the string after \\''
    "select '\\''; delete from t; --'",     # the same without E (MySQL)
    "select 1 -- x\r; delete from t",        # PostgreSQL ends a -- comment at a carriage return
    "select 1 /*M! , sleep(100) */",         # MariaDB runs /*M! … */
    "select 1 /*m! ; delete from t */",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_reading_queries_pass(sql):
    assert sqlguard.check(sql)


@pytest.mark.parametrize("sql,reason", REFUSED)
def test_other_statements_are_refused(sql, reason):
    with pytest.raises(sqlguard.UnsafeSQL, match=reason):
        sqlguard.check(sql)


@pytest.mark.parametrize("sql", SMUGGLED)
def test_nothing_is_hidden_from_the_check(sql):
    with pytest.raises(sqlguard.UnsafeSQL):
        sqlguard.check(sql)


def test_metabase_variables_only_in_saved_questions():
    with pytest.raises(sqlguard.UnsafeSQL, match="saved questions"):
        sqlguard.check("select * from {{#40}}")
    with pytest.raises(sqlguard.UnsafeSQL, match="saved questions"):
        sqlguard.check("select 1 [[where x = 1]]")
    assert sqlguard.check("select * from {{#40}} where a > {{min}}", saved=True)
    assert sqlguard.check("select count(*) from orders where total > {{min}} [[and customer = {{c}}]]", saved=True)
    with pytest.raises(sqlguard.UnsafeSQL):
        sqlguard.check("select 1 [[; delete from t]]", saved=True)
    assert sqlguard.check("select '{{not a tag}}'")


def test_snippets_are_checked_as_fragments():
    sqlguard.check_fragment("where status = 'paid' and total > 0")
    for bad in ("1; delete from t", "x in (select 1) or pg_sleep(9) is null", "and exists (delete from t)"):
        with pytest.raises(sqlguard.UnsafeSQL):
            sqlguard.check_fragment(bad)


def test_trailing_semicolons_are_dropped():
    assert sqlguard.check("select 1 ;; ") == "select 1"


def test_a_quoted_name_is_the_way_out():
    with pytest.raises(sqlguard.UnsafeSQL, match="quote it"):
        sqlguard.check("select comment from posts")
    assert sqlguard.check('select "comment" from posts')
