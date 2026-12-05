"""Operations through the agent tools: scope, read-only SQL, caps, questions, dashboards, schema, audit."""
from __future__ import annotations

import json

import pytest
from conftest import configure, legacy_card, stage_card

from hermes_metabase import tools


def call(name, **args):
    return json.loads(getattr(tools, name)(args))


@pytest.fixture
def env(fake, clean_env):
    key = fake.add_user("agent", dbs={1: True, 2: True})
    fake.cards = {
        40: stage_card(40, "Orders over", "select count(*) from orders where total > {{min}}", 9,
                       tags=[{"id": "t1", "name": "min", "display-name": "Min", "type": "number"}]),
        41: legacy_card(41, "Finance secret", "select * from payroll", 10),
        42: legacy_card(42, "Sneaky", "delete from orders", 8),
        43: legacy_card(43, "Sample report", "select 1", 8, db=1),
        44: legacy_card(44, "Region report", "select 1 where r = {{region}}", 8,
                        tags={"region": {"id": "t9", "name": "region", "type": "text"}}),
    }
    fake.dashboards = {2: {"id": 2, "name": "Ops", "collection_id": 8, "archived": False,
                           "parameters": [{"id": "p1", "name": "Min", "slug": "min", "type": "number/="}],
                           "dashcards": [
                               {"id": 37, "card_id": 40, "card": {"name": "Orders over"},
                                "parameter_mappings": [{"parameter_id": "p1", "card_id": 40,
                                                        "target": ["variable", ["template-tag", "min"]]}]},
                               {"id": 38, "card_id": 41, "card": {"name": "Finance secret"}},
                               {"id": 39, "card_id": None, "card": {}}]},
                       3: {"id": 3, "name": "Board", "collection_id": 10, "archived": False, "dashcards": []}}

    def setup(**settings):
        return configure("ops", fake.url, key=key, **{"databases": "Shop", "collections": "Agent reports",
                                                       **settings})

    home = setup()
    return fake, setup, home


# --------------------------------------------------------------------------- databases and SQL
def test_only_allowed_databases(env):
    fake, setup, _ = env
    assert [d["name"] for d in call("metabase_list_databases")["databases"]] == ["Shop"]
    out = call("metabase_run_sql", database="Sample Database", sql="select 1")
    assert out["kind"] == "not_allowed" and "Sample Database" in out["error"]
    out = call("metabase_run_sql", sql="select 1")          # one database allowed: it is the default
    assert out["rows"]


def test_sql_must_be_read_only(env):
    fake, _, _ = env
    for bad in ("delete from orders", "select 1; drop table orders",
                "with d as (delete from orders returning *) select * from d"):
        out = call("metabase_run_sql", database="Shop", sql=bad)
        assert out["kind"] == "not_allowed"
    assert fake.sql_seen == []


def test_allow_sql_off_hides_the_tool(env):
    fake, setup, _ = env
    setup(allow_sql=False)
    assert not tools.sql_available() and tools.read_available()
    assert call("metabase_run_sql", database="Shop", sql="select 1")["kind"] == "not_allowed"


def test_results_are_capped_and_say_so(env):
    fake, setup, _ = env
    out = call("metabase_run_sql", database="Shop", sql="select * from orders")
    assert out["shown"] == 100 and out["row_count"] == 2000 and "Metabase stops at 2000" in out["note"]
    out = call("metabase_run_sql", database="Shop", sql="select * from orders", max_rows=5)
    assert out["shown"] == 5
    setup(max_chars=2000, max_rows=2000)
    out = call("metabase_run_sql", database="Shop", sql="select * from orders")
    assert 0 < out["shown"] < 2000 and len(json.dumps(out["rows"])) <= 2000 and "showing" in out["note"]


def test_query_errors_and_permissions_are_distinct(env):
    fake, _, _ = env
    out = call("metabase_run_sql", database="Shop", sql="select nosuchcol from orders")
    assert out["kind"] == "query_failed" and "nosuchcol" in out["error"]
    fake.users["agent"]["dbs"][2] = False
    out = call("metabase_run_sql", database="Shop", sql="select 1")
    assert out["kind"] == "permission" and "may not run this" in out["error"]


def test_schema_leaves_out_what_an_admin_hid(env):
    out = call("metabase_get_schema", database="Shop")
    tables = {t["table"]: t for t in out["tables"]}
    assert list(tables) == ["orders"]
    assert [c["name"] for c in tables["orders"]["columns"]] == ["id", "customer_id"]
    assert tables["orders"]["columns"][1]["references"] == "customers.id"


# --------------------------------------------------------------------------- questions
def test_questions_only_from_allowed_collections_and_databases(env):
    out = call("metabase_list_questions")
    assert sorted(q["id"] for q in out["questions"]) == [40, 42, 44]  # 41: Finance, 43: other database
    assert call("metabase_list_questions", collection="Sub")["questions"][0]["id"] == 40
    assert call("metabase_run_question", id=41)["kind"] == "not_allowed"
    assert call("metabase_run_question", id=43)["kind"] == "not_allowed"
    assert call("metabase_get_question", id=41)["kind"] == "not_allowed"


def test_a_saved_question_that_writes_is_not_run(env):
    fake, _, _ = env
    out = call("metabase_run_question", id=42)
    assert out["kind"] == "not_allowed" and "not a reading query" in out["error"]
    assert not any(r[1] == "/api/card/42/query" for r in fake.requests)


def test_ad_hoc_sql_cannot_pull_in_a_saved_question(env):
    fake, _, _ = env
    out = call("metabase_run_sql", database="Shop", sql="select * from {{#41}} as f")
    assert out["kind"] == "not_allowed" and "saved questions" in out["error"] and fake.sql_seen == []


def test_what_a_saved_question_pulls_in_is_checked_too(env):
    fake, _, _ = env
    fake.cards[50] = stage_card(50, "Uses finance", "select * from {{#41-finance}} f", 8,
                                tags=[{"id": "t5", "name": "#41-finance", "type": "card", "card-id": 41}])
    fake.cards[51] = stage_card(51, "Uses sneaky", "select * from {{#42}} f", 8,
                                tags=[{"id": "t6", "name": "#42", "type": "card", "card-id": 42}])
    fake.cards[52] = legacy_card(52, "Uses snippet", "select * from orders {{snippet: paid}}", 8,
                                 tags={"snippet: paid": {"id": "t7", "name": "snippet: paid", "type": "snippet",
                                                         "snippet-id": 3, "snippet-name": "paid"}})
    fake.cards[53] = dict(legacy_card(53, "Built on sneaky", "", 8),
                          dataset_query={"type": "query", "database": 2, "query": {"source-table": "card__42"}})
    fake.cards[54] = stage_card(54, "Uses allowed", "select * from {{#40}} f", 8,
                                tags=[{"id": "t8", "name": "#40", "type": "card", "card-id": 40}])
    fake.snippets[3] = {"id": 3, "content": "where 1 = 1; delete from orders"}
    for cid, words in ((50, "not in a collection"), (51, "not a reading query"), (52, "snippet"),
                       (53, "built on another saved question")):
        out = call("metabase_run_question", id=cid)
        assert out["kind"] == "not_allowed" and words in out["error"], (cid, out)
    fake.snippets[3] = {"id": 3, "content": "where status = 'paid'"}
    assert call("metabase_run_question", id=52)["rows"]
    assert call("metabase_run_question", id=54)["rows"]


@pytest.mark.parametrize("cid,param,expected_type", [(40, {"min": 7000}, "number/="), (44, {"region": "EU"}, "category")])
def test_question_parameters_in_both_query_formats(env, cid, param, expected_type):
    fake, _, _ = env
    out = call("metabase_run_question", id=cid, parameters=param)
    assert out["rows"] == [[1]]
    sent = fake.last_params[0]
    assert sent["id"] and sent["type"] == expected_type and sent["target"][0] == "variable"
    assert sent["value"] == ([7000] if cid == 40 else "EU")
    out = call("metabase_run_question", id=cid, parameters={"nope": 1})
    assert out["kind"] == "not_allowed" and "unknown parameter" in out["error"]


def test_question_definition(env):
    out = call("metabase_get_question", id=40)
    assert out["kind"] == "sql" and "{{min}}" in out["sql"] and out["parameters"][0]["name"] == "min"


# --------------------------------------------------------------------------- dashboards and search
def test_dashboard_runs_with_filters_and_skips_what_is_out_of_scope(env):
    fake, _, _ = env
    d = call("metabase_get_dashboard", id=2)
    assert [c["question_id"] for c in d["cards"]] == [40, 41] and d["parameters"][0]["name"] == "min"
    out = call("metabase_run_dashboard", id=2, parameters={"min": 7000})
    assert [c["question_id"] for c in out["cards"]] == [40]
    assert out["skipped"][0]["question_id"] == 41
    assert fake.last_dash_params == [{"id": "p1", "type": "number/=", "value": [7000],
                                      "target": ["variable", ["template-tag", "min"]]}]
    assert call("metabase_get_dashboard", id=3)["kind"] == "not_allowed"
    assert call("metabase_run_dashboard", id=2, parameters={"nope": 1})["kind"] == "not_allowed"


def test_search_is_filtered(env):
    out = call("metabase_search", query="r")
    found = {(r["type"], r["name"]) for r in out["results"]}
    assert ("question", "Finance secret") not in found and ("table", "Orders sample") not in found
    assert ("question", "Orders over") in found and ("table", "Orders") in found


# --------------------------------------------------------------------------- status and audit
def test_status_warns_about_an_admin_and_passwords(fake, clean_env):
    fake.add_user("boss", key=False, admin=True, password="pw-boss-123")
    configure("default", fake.url, username="boss@example.test", password="pw-boss-123", databases="Shop,Nope")
    st = call("metabase_status")
    text = " ".join(st["warnings"])
    assert "admin" in text and "password" in text and "nope" in text and "pw-boss-123" not in json.dumps(st)


def test_audit_log(env):
    fake, _, home = env
    call("metabase_run_sql", database="Shop", sql="select 1")
    call("metabase_run_question", id=40, parameters={"min": 1})
    call("metabase_run_sql", database="Shop", sql="select nosuchcol")
    log = [json.loads(line) for line in (home / "plugin-data" / "metabase" / "audit.log").read_text().splitlines()]
    assert [(e["action"], e["result"]) for e in log] == [("sql", "ok"), ("question", "ok"), ("sql", "failed")]
    assert log[0]["sql"] == "select 1" and log[0]["database"] == "Shop" and log[0]["by"] == {"profile": "ops"}
