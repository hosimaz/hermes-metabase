"""Creating and changing questions, dashboards and collections; the trash, copies and history."""
from __future__ import annotations

import json

import pytest
from conftest import audit, call, refused

BY_STATUS = {"source-table": 5, "aggregation": [["count"]]}


# --------------------------------------------------------------------------- questions
def test_a_sql_question_gets_its_variables(desk):
    fake = desk(access="content")
    out = call("metabase_save_question", name="Big orders", collection="Agent reports", database="Shop", display="bar",
               sql="select * from orders where total > {{min}} and {{when}} [[and s = {{s}}]];",
               variables={"min": {"type": "number", "default": 5, "label": "Minimum"},
                          "when": {"type": "dimension", "field_id": 78, "widget": "date/all-options"}})
    assert out["created"] and out["collection"] == "Agent reports"
    _, path, body = fake.writes[0]
    tags = body["dataset_query"]["native"]["template-tags"]
    assert path == "/api/card" and body["collection_id"] == 8 and body["type"] == "question"
    assert tags["min"]["type"] == "number" and tags["min"]["default"] == 5 and tags["min"]["display-name"] == "Minimum"
    assert tags["when"]["dimension"] == ["field", 78, None] and tags["s"]["type"] == "text"
    assert not body["dataset_query"]["native"]["query"].endswith(";")
    assert {p["slug"]: p["target"][0] for p in body["parameters"]} == {"min": "variable", "when": "dimension",
                                                                       "s": "variable"}
    entry = audit(fake)[-1]
    assert entry["action"] == "create question" and "select * from orders" in entry["sql"] and entry["result"] == "ok"


@pytest.mark.parametrize("sql", ["delete from orders", "select 1; drop table orders", "select * from {{#42}} t",
                                 "select * from {{ #42-sneaky }} t"])
def test_a_question_that_writes_is_not_saved(desk, sql):
    fake = desk(access="content")
    refused(call("metabase_save_question", name="x", collection="root", database="Shop", sql=sql), "DELETE"
            if "drop" not in sql else ";")
    refused(call("metabase_save_question", id=40, sql=sql))
    assert fake.writes == []


@pytest.mark.parametrize("query", [
    {"type": "native", "native": {"query": "delete from orders"}},
    {"source-query": {"native": "delete from orders"}},
    {"source-table": 5, "joins": [{"source-query": {"native": "drop table orders"}}]},
    {"stages": [{"lib/type": "mbql.stage/mbql", "source-table": 5},
                {"lib/type": "mbql.stage/native", "native": "truncate orders"}]},
    {"source-table": "card__42"},
])
def test_sql_hidden_inside_a_query_is_checked(desk, query):
    fake = desk(access="content")
    refused(call("metabase_save_question", name="x", collection="root", database="Shop", query=query))
    refused(call("metabase_run_query", database="Shop", query=query))
    assert fake.writes == [] and not hasattr(fake, "last_query")


def test_snippets_are_checked_by_name(desk):
    fake = desk(access="content")
    fake.snippets = {3: {"id": 3, "name": "paid", "content": "status = 'paid'"},
                     4: {"id": 4, "name": "bad", "content": "1 = 1; delete from orders"},
                     5: {"id": 5, "name": "nested", "content": "x in (select * from {{#42}})"}}
    args = dict(collection="root", database="Shop")
    assert call("metabase_save_question", name="a", sql="select 1 where {{snippet: paid}}", **args)["created"]
    assert fake.writes[0][2]["dataset_query"]["native"]["template-tags"]["snippet: paid"]["snippet-id"] == 3
    refused(call("metabase_save_question", name="b", sql="select 1 where {{snippet: bad}}", **args), "snippet")
    refused(call("metabase_save_question", name="c", sql="select 1 where {{snippet: nested}}", **args), "cannot be")
    refused(call("metabase_save_question", name="d", sql="select 1 where {{snippet: gone}}", **args), "no SQL snippet")


def test_only_what_is_given_changes(desk):
    fake = desk(access="content")
    out = call("metabase_save_question", id=40, name="New name", visualization_settings={"graph.x": 1})
    assert out["changed"] == ["name", "visualization_settings"]
    assert fake.writes == [("PUT", "/api/card/40", {"name": "New name", "visualization_settings": {
        "graph.metrics": ["n"], "graph.x": 1}})]
    call("metabase_save_question", id=40, variables={"min": {"default": 9}})
    tag = fake.writes[-1][2]["dataset_query"]["native"]["template-tags"]["min"]
    assert tag == {"id": "t1", "name": "min", "display-name": "Min", "type": "number", "default": 9}
    refused(call("metabase_save_question", id=40), "nothing to change")
    refused(call("metabase_save_question", id=40, variables={"nope": 1}), "not in the SQL")


def test_where_the_agent_may_write(desk):
    fake = desk(access="content", databases="Shop", write_collections="Sub")
    new = dict(name="x", database="Shop", sql="select 1")
    assert call("metabase_save_question", **new)["collection"] == "Sub"  # the only one: no need to name it
    refused(call("metabase_save_question", collection="Finance", **new), "may not change")
    refused(call("metabase_save_question", id=40, name="y"), "may not change")
    refused(call("metabase_save_question", id=45, collection="Finance"), "may not change")  # a move checks both ends
    refused(call("metabase_trash", type="dashboard", id=2), "may not change")
    refused(call("metabase_trash", type="collection", id=9), "settings name")
    refused(call("metabase_save_question", **{**new, "database": "Sample Database"}), "not one this agent")
    assert len(fake.writes) == 1
    desk(access="content", collections="Agent reports")
    refused(call("metabase_copy", type="question", id=41, collection="Agent reports"), "not in a collection")
    refused(call("metabase_copy", type="dashboard", id=2, collection="Sub", copy_questions=True), "not in a collection")
    assert call("metabase_save_question", id=45, name="ok")["changed"]  # a sub-collection counts


def test_own_queries_off_means_none_saved(desk):
    fake = desk(access="content", allow_sql=False)
    refused(call("metabase_save_question", name="x", collection="root", database="Shop", sql="select 1"), "allow_sql")
    refused(call("metabase_save_question", id=45, query=BY_STATUS, database="Shop"), "allow_sql")
    refused(call("metabase_run_query", query=BY_STATUS, database="Shop"), "allow_sql")
    refused(call("metabase_api", method="PUT", path="/api/card/45", body={"dataset_query": {
        "type": "query", "database": 2, "query": BY_STATUS}}), "allow_sql")
    assert fake.writes == []
    assert call("metabase_save_question", id=45, name="renamed")["changed"] == ["name"]


def test_duplicates_are_refused(desk):
    desk(access="content")
    args = dict(name="orders OVER", collection="Agent reports", database="Shop", sql="select 1")
    refused(call("metabase_save_question", **args), "id 40")
    assert call("metabase_save_question", allow_duplicate=True, **args)["created"]
    refused(call("metabase_save_collection", name="Sub", parent="Agent reports"), "id 9")
    refused(call("metabase_save_dashboard", name="Ops", collection="Agent reports"), "id 2")


def test_run_query_fills_in_the_rest(desk):
    fake = desk(databases="Shop")
    assert call("metabase_run_query", query=json.dumps(BY_STATUS))["rows"] == [["paid", 3]]
    assert fake.last_query == {"type": "query", "database": 2, "query": BY_STATUS}
    refused(call("metabase_run_query", query={"database": 1, "source-table": 1}), "not one this agent")
    assert audit(fake)[-1]["action"] == "query"


# --------------------------------------------------------------------------- dashboards
def test_a_dashboard_is_built_in_one_call(desk):
    fake = desk(access="content")
    out = call("metabase_save_dashboard", name="New", collection="Agent reports", operations=[
        {"op": "add_filter", "name": "Order status", "type": "string/="},
        {"op": "add_text", "text": "Hello", "heading": True},
        {"op": "add_card", "card_id": 45, "filters": {"order_status": 77}},
        {"op": "add_card", "card_id": 40, "ref": "over", "title": "Over"},
        {"op": "add_filter", "name": "Min", "type": "number/="},
        {"op": "connect_filter", "filter": "min", "dashcard_id": "over", "variable": "min"}])
    assert out["created"] and [w[:2] for w in fake.writes] == [
        ("POST", "/api/dashboard"), ("PUT", f"/api/dashboard/{out['id']}")]
    body = fake.writes[1][2]
    assert [(c["row"], c["col"], c["size_x"], c["size_y"]) for c in body["dashcards"]] == [
        (0, 0, 24, 1), (1, 0, 6, 3), (1, 6, 12, 6)]  # heading, scalar, bar: side by side
    status, minimum = body["parameters"]
    assert body["dashcards"][1]["parameter_mappings"] == [{"parameter_id": status["id"], "card_id": 45, "target": [
        "dimension", ["field", 77, None], {"stage-number": 0}]}]
    assert body["dashcards"][2]["parameter_mappings"][0]["target"] == ["variable", ["template-tag", "min"]]
    assert out["cards"][1]["filters"] == {"min": "min"} and out["cards"][1]["name"] == "Over"


def test_what_is_not_named_stays(desk):
    fake = desk(access="content")
    before = fake.dashboards[2]["dashcards"]
    out = call("metabase_save_dashboard", id=2, operations=[{"op": "update_card", "dashcard_id": 38, "row": 9}])
    body = fake.writes[0][2]
    assert body["dashcards"][0]["visualization_settings"] == {"click_behavior": {"type": "x"}}
    assert body["dashcards"][0]["parameter_mappings"] == before[0]["parameter_mappings"]
    assert (body["dashcards"][1]["row"], body["dashcards"][1]["col"], body["dashcards"][1]["size_x"]) == (9, 12, 6)
    assert body["parameters"] == [{"id": "p1", "name": "Min", "slug": "min", "type": "number/="}]
    assert [c["dashcard_id"] for c in out["cards"]] == [37, 38]
    call("metabase_save_dashboard", id=2, name="Renamed")
    assert fake.writes[1][2] == {"name": "Renamed"}  # no lists sent, so none replaced


def test_tabs_and_filters(desk):
    desk(access="content")
    out = call("metabase_save_dashboard", id=2, operations=[
        {"op": "add_tab", "name": "One"}, {"op": "add_tab", "name": "Two"},
        {"op": "update_card", "dashcard_id": 38, "tab": "Two"}, {"op": "remove_filter", "filter": "min"}])
    assert out["tabs"] == ["One", "Two"] and [c["tab"] for c in out["cards"]] == ["One", "Two"]
    assert (out["cards"][1]["row"], out["cards"][1]["col"]) == (0, 0)  # placed anew on its tab
    assert out["parameters"] == [] and "filters" not in out["cards"][0]
    refused(call("metabase_save_dashboard", id=2, operations=[{"op": "remove_tab", "tab": "Two"}]), "with_cards")
    out = call("metabase_save_dashboard", id=2, operations=[{"op": "remove_tab", "tab": "Two", "with_cards": True}])
    assert [c["dashcard_id"] for c in out["cards"]] == [37]


@pytest.mark.parametrize("op,words", [
    ({"op": "explode"}, "must be one of"), ({"op": "__init__"}, "must be one of"), ("text", "an object"),
    ({"op": "add_card", "card_id": 40, "colour": "red"}, "unknown field(s) colour"),
    ({"op": "add_card", "card_id": 40, "width": 25}, "between 1 and 24"),
    ({"op": "add_card", "card_id": 40, "col": 20, "row": 0}, "between 0 and 12"),
    ({"op": "update_card", "dashcard_id": 99}, "no card 99"),
    ({"op": "add_filter", "name": "X", "type": "string"}, "type must be"),
    ({"op": "connect_filter", "filter": "min", "dashcard_id": 37, "variable": "max"}, "one of its variables: min"),
    ({"op": "connect_filter", "filter": "min", "dashcard_id": 37, "field_id": 5}, "is SQL"),
])
def test_one_bad_operation_saves_nothing(desk, op, words):
    fake = desk(access="content")
    ops = [{"op": "add_text", "text": "x"}, op]
    refused(call("metabase_save_dashboard", id=2, operations=ops), words)
    refused(call("metabase_save_dashboard", name="N", collection="root", operations=ops))
    assert fake.writes == []


def test_a_card_from_outside_the_scope_is_not_added(desk):
    fake = desk(access="content", collections="Agent reports")
    refused(call("metabase_save_dashboard", id=2, operations=[{"op": "add_card", "card_id": 41}]), "not in a collection")
    refused(call("metabase_save_dashboard", id=2, operations=[
        {"op": "update_card", "dashcard_id": 37, "series": [41]}]), "not in a collection")
    refused(call("metabase_save_dashboard", id=2, operations=[
        {"op": "add_filter", "name": "F", "type": "string/=", "values_source_type": "card",
         "values_source_config": {"card_id": 41}}]), "not in a collection")
    assert fake.writes == []


def test_a_layout_metabase_refuses_leaves_a_clear_message(desk):
    fake = desk(access="content")
    fake.fail[("PUT", "/api/dashboard/101")] = [400, 1]
    out = call("metabase_save_dashboard", name="N", collection="root", operations=[{"op": "add_text", "text": "x"}])
    assert out["kind"] == "metabase_error" and "dashboard 101 was created" in out["error"]


# --------------------------------------------------------------------------- collections, trash, copy, history
def test_collections(desk):
    fake = desk(access="content", collections="Agent reports")
    out = call("metabase_save_collection", name="Weekly", parent="Agent reports/Sub")
    assert out["path"] == "Agent reports/Sub/Weekly" and fake.writes[0][2]["parent_id"] == 9
    assert [c["path"] for c in call("metabase_list_collections")["collections"]] == [
        "Agent reports", "Agent reports/Sub", "Agent reports/Sub/Weekly"]
    refused(call("metabase_save_collection", name="X", parent="root"), "not one this agent")
    refused(call("metabase_list_collections", collection="Finance"), "not one this agent")
    items = call("metabase_list_collections", collection="Agent reports")["items"]
    assert {(i["type"], i["id"]) for i in items} == {("question", 40), ("question", 42), ("dashboard", 2),
                                                     ("collection", 9)}


def test_trash_restore_and_delete(desk):
    fake = desk(access="content", collections="Agent reports")
    out = call("metabase_trash", type="question", id=40)
    assert out["dashboards"] == [{"id": 2, "name": "Ops"}] and fake.writes[0][2] == {"archived": True}
    fake.cards[41]["archived"] = True  # in the trash too, from a collection this agent may not use
    refused(call("metabase_trash", type="question", id=40), "in the trash")
    assert [i["id"] for i in call("metabase_list_collections", collection="trash")["items"]] == [40]
    refused(call("metabase_trash", type="question", id=41, action="restore"), "not in a collection")
    refused(call("metabase_trash", type="question", id=40, action="delete"), "allow_delete")
    assert call("metabase_trash", type="question", id=40, action="restore")["restored"] == "question 40"
    desk(access="content", allow_delete=True)
    refused(call("metabase_trash", type="question", id=40, action="delete"), "not in the trash")
    call("metabase_trash", type="question", id=40)
    assert call("metabase_trash", type="question", id=40, action="delete")["deleted"] and 40 not in fake.cards


def test_copy(desk):
    fake = desk(access="content")
    out = call("metabase_copy", type="question", id=40, name="Mine", collection="Sub")
    assert out["collection"] == "Sub" and fake.writes[0][2]["dataset_query"] == fake.cards[40]["dataset_query"]
    refused(call("metabase_copy", type="question", id=42, collection="Sub"), "not a reading query")
    assert call("metabase_copy", type="dashboard", id=2, collection="Sub")["name"] == "Copy of Ops"
    assert fake.writes[-1][2]["is_deep_copy"] is False


def test_history_and_revert(desk):
    fake = desk()
    assert [r["revision"] for r in call("metabase_history", type="dashboard", id=2)["revisions"]] == [12, 11]
    desk(access="content")
    refused(call("metabase_history", type="dashboard", id=2, revert_to=99), "no revision 99")
    call("metabase_history", type="dashboard", id=2, revert_to=11)
    assert fake.writes == [("POST", "/api/revision/revert", {"entity": "dashboard", "id": 2, "revision_id": 11})]


def test_a_change_without_an_answer_is_not_repeated(desk):
    fake = desk(access="content")
    fake.fail[("PUT", "/api/card/40")] = [502, 5]
    out = call("metabase_save_question", id=40, name="x")
    assert "may have been made all the same" in out["error"]
    assert len([r for r in fake.requests if r[0] == "PUT"]) == 1 and audit(fake)[-1]["result"] == "failed"


def test_an_agent_that_was_only_updated_can_write(desk):
    """No access setting, as in every profile set up before 2.0."""
    fake = desk(databases="Shop", collections="Agent reports")
    out = call("metabase_save_dashboard", name="New", collection="Agent reports", operations=[
        {"op": "add_card", "card_id": 40}])
    assert out["created"] and call("metabase_trash", type="question", id=45)["trashed"]
    refused(call("metabase_trash", type="question", id=45, action="delete"), "allow_delete")
    refused(call("metabase_save_group", name="x"), "'admin'")
    assert len(fake.writes) == 3
