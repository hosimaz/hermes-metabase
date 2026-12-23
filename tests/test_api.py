"""The general API call: what it reaches, and that it is no way around the other rules."""
from __future__ import annotations

import json

import pytest
from conftest import audit, call, configure, refused

from hermes_metabase import api

NATIVE = {"type": "native", "database": 2, "native": {"query": "delete from orders"}}


def go(method, path, **kw):
    return call("metabase_api", method=method, path=path, **kw)


def test_a_call(desk):
    fake = desk(access="content")
    out = go("GET", "/api/timeline")
    assert out["count"] == 1 and out["items"][0]["name"] == "Releases" and "tok-in-the-clear" not in json.dumps(out)
    assert go("get", "api/timeline/", fields=["name"])["items"] == [{"name": "Releases"}]
    made = go("POST", "/api/timeline", body=json.dumps({"name": "Launches"}))
    assert made["result"]["name"] == "Launches" and fake.writes == [("POST", "/api/timeline", {"name": "Launches"})]
    assert audit(fake)[-1]["path"] == "/api/timeline" and audit(fake)[-1]["action"] == "api"


@pytest.mark.parametrize("path", [
    "/api/../api/session", "/api/timeline/../session", "/api/timeline/%2e%2e/session", "/api//session",
    "/api/timeline?x=1", "/api/timeline#x", "https://evil.example/api/timeline", "/api/timeline/1 2", "/other",
    "/api/timeline/{id}", "/api/./session", "/api/timeline\\..\\session", "/api/timeline/1\n/x"])
def test_only_plain_paths(desk, path):
    fake = desk(access="content")
    before = len(fake.requests)
    refused(go("GET", path))
    assert len(fake.requests) == before


@pytest.mark.parametrize("method,path,words", [
    ("POST", "/api/dataset", "not available"), ("POST", "/api/dataset/csv", "not available"),
    ("POST", "/api/session", "not available"), ("DELETE", "/api/session", "not available"),
    ("POST", "/api/agent/v1/execute-sql", "not available"), ("GET", "/api/public/card/x", "not available"),
    ("POST", "/api/setup", "not available"), ("GET", "/api/ee/serialization/export", "not available"),
    ("GET", "/api/brand-new-area", "not available"), ("PATCH", "/api/timeline", "method must be"),
    ("POST", "/api/card/40/query", "metabase_run_question"), ("POST", "/api/card/40/query/csv", "metabase_run"),
    ("POST", "/api/card/pivot/40/query", "metabase_run"),
    ("POST", "/api/dashboard/2/dashcard/37/card/40/query", "metabase_run"),
    ("GET", "/api/table/5/data", "metabase_run_query"),
    ("POST", "/api/api-key", "metabase_save_api_key"), ("PUT", "/api/api-key/3/regenerate", "metabase_save_api_key"),
    ("PUT", "/api/user/3/password", "password"), ("POST", "/api/user/3/password-reset-url", "reset_link"),
])
def test_not_a_second_way_in(desk, method, path, words):
    fake = desk(admin=True, access="admin", allow_sharing=True, allow_delete=True, allow_data_changes=True)
    refused(go(method, path, body={}), words)
    assert fake.writes == []


@pytest.mark.parametrize("method,path,switch", [
    ("POST", "/api/card/40/public_link", "allow_sharing"), ("POST", "/api/notification", "allow_sharing"),
    ("POST", "/api/pulse/test", "allow_sharing"), ("POST", "/api/channel", "allow_sharing"),
    ("POST", "/api/document/3/public-link", "allow_sharing"),
    ("POST", "/api/action/3/execute", "allow_data_changes"), ("POST", "/api/transform", "allow_data_changes"),
    ("POST", "/api/dashboard/2/dashcard/37/execute", "allow_data_changes"),
    ("POST", "/api/persist/card/4/persist", "allow_data_changes"),
    ("POST", "/api/table/5/append-csv", "allow_data_changes"),
    ("DELETE", "/api/card/40", "allow_delete"), ("DELETE", "/api/database/2", "allow_delete"),
    ("DELETE", "/api/collection/9", "allow_delete"), ("DELETE", "/api/permissions/group/5", "allow_delete"),
    ("DELETE", "/api/timeline/1", "allow_delete"),
])
def test_the_switches_hold_here_too(desk, method, path, switch):
    fake = desk(admin=True, access="admin")
    refused(go(method, path, body={}), switch)
    assert fake.writes == []


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/user"), ("GET", "/api/setting"), ("GET", "/api/collection/graph"), ("PUT", "/api/permissions/graph"),
    ("POST", "/api/database"), ("PUT", "/api/table/5"), ("PUT", "/api/field/5"), ("GET", "/api/task")])
def test_admin_areas_need_admin_access(desk, method, path):
    fake = desk(admin=True, access="content")
    refused(go(method, path), "'admin'")
    assert fake.writes == []


@pytest.mark.parametrize("path,body", [
    ("/api/card", {"name": "x", "dataset_query": NATIVE}),
    ("/api/card", {"name": "x", "dataset_query": {"type": "query", "database": 2, "query": {"source-table": "card__42"}}}),
    ("/api/card", {"name": "x", "dataset_query": {"lib/type": "mbql/query", "database": 2, "stages": [
        {"lib/type": "mbql.stage/native", "native": "drop table orders"}]}}),
    ("/api/segment", {"name": "x", "definition": {"source-query": {"native": "drop table orders"}}}),
    ("/api/document", {"name": "x", "cards": {"-1": {"dataset_query": NATIVE}}}),
    ("/api/document", {"name": "x", "deep": [{"er": {"native": {"query": "delete from orders"}}}]}),
    ("/api/native-query-snippet", {"name": "x", "content": "1=1; delete from orders"}),
    ("/api/transform", {"name": "x", "source": {"type": "query", "query": NATIVE}}),
])
def test_queries_in_a_body_are_checked(desk, path, body):
    fake = desk(access="content", allow_data_changes=True)
    refused(go("POST", path, body=body))
    assert fake.writes == []


def test_an_action_may_write_when_data_changes_are_allowed(desk):
    fake = desk(access="content", allow_data_changes=True)
    go("POST", "/api/action", body={"name": "x", "type": "query", "dataset_query": {
        "type": "native", "database": 2, "native": {"query": "update orders set status = {{s}}"}}})
    assert fake.writes[0][1] == "/api/action"


@pytest.mark.parametrize("settings", [{"databases": "Shop"}, {"collections": "Agent reports"}])
def test_with_allowlists_no_content(desk, settings):
    fake = desk(admin=True, access="admin", allow_delete=True, **settings)
    before = len(fake.requests)
    for path in ("/api/card/41", "/api/search", "/api/dashboard/2", "/api/database/1/metadata", "/api/notification",
                 "/api/field/3/values", "/api/activity/recents", "/api/revision/card/41", "/api/transform"):
        refused(go("GET", path), "limited to some")
    assert len(fake.requests) == before
    assert go("GET", "/api/task", fields=["task"])["items"] == [{"task": "sync"}]


def test_write_collections_alone_limit_changes(desk):
    desk(access="content", write_collections="Sub")
    assert go("GET", "/api/timeline")["count"] == 1
    refused(go("POST", "/api/timeline", body={"name": "x"}), "limited to some")


@pytest.mark.parametrize("path,query,body,words", [
    ("/api/permissions/graph", None, {"groups": {}}, "revision"),
    ("/api/permissions/graph", {"force": True}, {"revision": 1, "groups": {}}, "force"),
    ("/api/permissions/graph", None, {"revision": 1, "force": True, "groups": {}}, "force"),
    ("/api/collection/graph", None, {"groups": {}}, "revision"),
    ("/api/dashboard/2", None, {"dashcards": []}, "metabase_save_dashboard"),
    ("/api/dashboard/2", None, {"parameters": []}, "metabase_save_dashboard"),
    ("/api/api-key/3", None, {"group_id": 2}, "person"),
    ("/api/setting/enable-embedding-static", None, {"value": True}, "allow_sharing"),
    ("/api/setting", None, {"enable-public-sharing": True}, "allow_sharing"),
    ("/api/card/40", None, {"enable_embedding": True}, "allow_sharing"),
    ("/api/database/2", None, {"settings": {"database-enable-actions": True}}, "allow_data_changes"),
])
def test_bodies_that_would_do_more_than_they_say(desk, path, query, body, words):
    fake = desk(admin=True, access="admin")
    refused(go("PUT", path, query=query, body=body), words)
    assert fake.writes == []


def test_secrets_are_masked_and_named_ones_go_only_where_secrets_go(desk):
    import conftest
    fake = desk(admin=True, access="admin", allow_sharing=True)
    conftest.hermes().secrets["ops"]["METABASE_SECRET_X"] = "s3cret-value"
    assert go("GET", "/api/setting/embedding-secret-key")["result"] == api.MASK
    assert go("GET", "/api/setting/site-name")["result"] == "Shop BI"
    assert "e" * 64 not in json.dumps(go("GET", "/api/setting"))
    go("PUT", "/api/setting/embedding-secret-key", body={"value": "env:METABASE_SECRET_X"})
    assert fake.settings["embedding-secret-key"] == "s3cret-value"
    go("PUT", "/api/setting/site-name", body={"value": "env:METABASE_SECRET_X"})
    go("POST", "/api/timeline", body={"name": "env:METABASE_SECRET_X", "token": "env:METABASE_SECRET_X"})
    assert fake.settings["site-name"] == "env:METABASE_SECRET_X" and "s3cret-value" not in json.dumps(fake.writes[1:])
    assert "s3cret-value" not in json.dumps(audit(fake))


def test_filter_values_do_not_run_a_writing_question(desk):
    fake = desk(access="content")
    refused(go("GET", "/api/card/42/params/x/values"), "not a reading query")
    fake.dashboards[2]["parameters"][0]["values_source_config"] = {"card_id": 42}
    refused(go("GET", "/api/dashboard/2/params/p1/values"), "not a reading query")


def test_a_failed_task_is_data_not_a_failed_query(desk):
    desk(admin=True, access="admin")
    assert go("GET", "/api/task/1")["result"]["status"] == "failed"


def test_long_answers_are_cut_and_say_so(desk):
    fake = desk(admin=True, access="admin", max_chars=2000)
    fake.people = {i: {"id": i, "email": f"person{i}@example.test", "group_ids": [1]} for i in range(200)}
    out = go("GET", "/api/user")
    assert out["count"] == 200 and 0 < len(out["items"]) < 200 and "showing" in out["note"]


def test_docs(desk):
    desk(access="content")
    out = call("metabase_api_docs", search="timeline")
    assert [o.split(" – ")[0] for o in out["operations"]] == ["GET /api/timeline", "POST /api/timeline"]
    assert "3 more match" in out["not_available"]  # the delete, the query and the unknown area
    op = call("metabase_api_docs", path="/api/timeline", method="POST")["operations"][0]
    assert op["body"] == '{name: string, icon?: "star" | "cake", collection_id?: integer | null}'
    op = call("metabase_api_docs", path="/api/timeline/7")["operations"][0]
    assert op["operation"] == "DELETE /api/timeline/{id}" and "allow_delete" in op["not_available"]
    refused(call("metabase_api_docs", path="/api/nope"), "no operation")


def test_the_docs_are_not_read_for_a_read_only_agent(fake, clean_env):
    configure("ops", fake.url, key=fake.add_user("u"), access="read")
    refused(call("metabase_api_docs", search="x"), "access")
