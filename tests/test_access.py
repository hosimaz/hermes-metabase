"""Which tools an agent has, and that nothing changes without the setting for it."""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from conftest import audit, call, refused

from hermes_metabase import cli, tools

READ = {"metabase_status", "metabase_search", "metabase_list_databases", "metabase_get_schema", "metabase_run_sql",
        "metabase_list_questions", "metabase_get_question", "metabase_run_question", "metabase_get_dashboard",
        "metabase_run_dashboard", "metabase_list_collections", "metabase_run_query", "metabase_history"}
CONTENT = {"metabase_save_question", "metabase_save_dashboard", "metabase_save_collection", "metabase_trash",
           "metabase_copy", "metabase_api_docs", "metabase_api"}
SHARING = {"metabase_list_deliveries", "metabase_save_alert", "metabase_save_subscription", "metabase_public_link"}
ADMIN = {"metabase_list_people", "metabase_save_user", "metabase_save_group", "metabase_get_permissions",
         "metabase_set_permissions", "metabase_save_api_key", "metabase_save_database", "metabase_save_metadata",
         "metabase_settings"}
CHANGES = [
    ("metabase_save_question", {"name": "n", "sql": "select 1", "database": "Shop", "collection": "root"}),
    ("metabase_save_dashboard", {"name": "n", "collection": "root"}),
    ("metabase_save_collection", {"name": "n", "parent": "root"}),
    ("metabase_trash", {"type": "question", "id": 40}),
    ("metabase_trash", {"type": "question", "id": 40, "action": "delete"}),
    ("metabase_copy", {"type": "question", "id": 40, "collection": "root"}),
    ("metabase_history", {"type": "question", "id": 40, "revert_to": 11}),
    ("metabase_api", {"method": "POST", "path": "/api/timeline", "body": {"name": "n"}}),
    ("metabase_save_alert", {"question_id": 40, "schedule": {"every": "day"}, "recipients": ["a@example.test"]}),
    ("metabase_save_subscription", {"dashboard_id": 2, "schedule": {"every": "day"}, "recipients": ["a@example.test"]}),
    ("metabase_public_link", {"type": "question", "id": 40}),
    ("metabase_save_user", {"email": "a@example.test"}),
    ("metabase_save_group", {"name": "n"}),
    ("metabase_set_permissions", {"group": "Agents", "collections": [{"collection": "root", "access": "view"}]}),
    ("metabase_save_api_key", {"name": "n", "group": "Agents"}),
    ("metabase_save_database", {"name": "n", "engine": "postgres", "details": {"host": "h"}}),
    ("metabase_save_metadata", {"database": "Shop", "table": "orders", "description": "d"}),
    ("metabase_settings", {"key": "site-name", "value": "n"}),
]


def offered():
    return {name for name, _, available, _ in tools.TOOLS if available()}


@pytest.mark.parametrize("settings,expected", [
    ({}, READ | CONTENT),  # what an update gives an agent that never set access
    ({"access": ""}, READ | CONTENT),
    ({"access": "read"}, READ),
    ({"access": "content"}, READ | CONTENT),
    ({"access": "content", "allow_sharing": True}, READ | CONTENT | SHARING),
    ({"access": "admin"}, READ | CONTENT | ADMIN),
    ({"access": "read", "allow_sharing": True, "allow_delete": True, "allow_data_changes": True}, READ),
    ({"access": "administrator"}, READ),  # a typo opens nothing
])
def test_tools_follow_the_settings(desk, settings, expected):
    desk(**settings)
    assert offered() == expected


@pytest.mark.parametrize("name,args", CHANGES)
def test_a_read_only_agent_changes_nothing(desk, name, args):
    fake = desk(admin=True, access="read", allow_sharing=True, allow_delete=True, allow_data_changes=True)
    refused(call(name, **args), "access")
    assert fake.writes == []


@pytest.mark.parametrize("name,args", [c for c in CHANGES if c[0] in ADMIN])
def test_content_access_is_not_admin(desk, name, args):
    fake = desk(admin=True, access="content", allow_sharing=True)
    refused(call(name, **args), "'admin'")
    assert fake.writes == []


@pytest.mark.parametrize("name,args", [c for c in CHANGES if c[0] in SHARING])
def test_sharing_has_its_own_switch(desk, name, args):
    fake = desk(admin=True, access="admin")
    refused(call(name, **args), "allow_sharing")
    assert fake.writes == []


def test_status_says_what_the_agent_may_do(desk):
    desk(access="content", allow_delete=True, write_collections="Agent reports, Nope")
    st = call("metabase_status")
    assert st["access"] == "content" and st["allow_delete"] and not st["allow_sharing"]
    assert any("nope" in w for w in st["warnings"])
    desk(access="admin")
    assert any("not an admin" in w for w in call("metabase_status")["warnings"])
    desk()
    assert call("metabase_status")["access"] == "content" and not call("metabase_status").get("warnings")
    desk(access="wirte")
    assert any("treated as read" in w for w in call("metabase_status")["warnings"])


# --------------------------------------------------------------------------- `hermes metabase tools | call`
def cli_run(capsys, *args):
    rc = cli.run(list(args))
    out, err = capsys.readouterr()
    return rc, out, err


def test_the_terminal_has_the_same_tools(desk, capsys, tmp_path, monkeypatch):
    fake = desk(access="read")
    rc, out, _ = cli_run(capsys, "tools")
    assert rc == 0 and "run-query" in out and "save-question" not in out
    assert cli_run(capsys, "call", "save-collection", "--args", '{"name": "x", "parent": "root"}')[0] == 4
    assert fake.writes == []
    desk(access="content")
    assert "save-question" in cli_run(capsys, "tools")[1]
    assert "operations" in cli_run(capsys, "tools", "save-dashboard")[1]
    assert cli_run(capsys, "call", "save-collection", "--args", '{"name": "x", "parent": "root"}')[0] == 0
    path = tmp_path / "q.json"
    path.write_text('{"id": 40, "name": "From a file"}')
    assert cli_run(capsys, "call", "metabase_save_question", "--file", str(path))[0] == 0
    monkeypatch.setattr("sys.stdin", io.StringIO('{"id": 40, "name": "From stdin"}'))
    assert cli_run(capsys, "call", "save-question", "--file", "-")[0] == 0
    assert [w[1] for w in fake.writes] == ["/api/collection", "/api/card/40", "/api/card/40"]
    assert {e.get("via") for e in audit(fake)} != {None}
    for bad in (["call", "nope"], ["call", "status", "--args", "not json"], ["call", "status", "--args", "[1]"]):
        rc, _, err = cli_run(capsys, *bad)
        assert rc != 0 and err


def test_the_readme_names_every_tool():
    text = (Path(__file__).parent.parent / "README.md").read_text()
    assert [name for name, *_ in tools.TOOLS if f"`{name}`" not in text] == []


# --------------------------------------------------------------------------- the read tools every install gets
@pytest.mark.parametrize("query", [
    {"source-table": "card__41"},
    {"source-table": 5, "joins": [{"source-table": "card__41", "alias": "j", "condition": ["=", 1, 1]}]},
    {"source-query": {"source-table": "card__41"}},
    {"source-table": 5, "aggregation": [["metric", 41]]},
    {"stages": [{"lib/type": "mbql.stage/mbql", "source-card": 41}]},
])
def test_a_query_cannot_read_a_question_outside_the_scope(desk, query):
    fake = desk(collections="Agent reports")
    refused(call("metabase_run_query", database="Shop", query=query), "not in a collection")
    assert not hasattr(fake, "last_query")


def test_history_and_queries_keep_to_the_limits(desk):
    fake = desk(access="read", collections="Agent reports", databases="Shop", allow_sql=False)
    refused(call("metabase_history", type="question", id=41), "not in a collection")
    assert call("metabase_history", type="question", id=40)["revisions"]
    refused(call("metabase_history", type="question", id=40, revert_to=11), "access")
    assert not {"metabase_run_query", "metabase_run_sql"} & offered()
    refused(call("metabase_run_query", database="Shop", query={"source-table": 5}), "allow_sql")
    assert fake.writes == []
