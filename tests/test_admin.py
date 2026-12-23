"""Sharing and administration, and that secrets stay out of the conversation and the log."""
from __future__ import annotations

import json
import stat
from pathlib import Path

import conftest
import pytest
from conftest import audit, call, refused

from hermes_metabase import account
from hermes_metabase.admin import MASK, is_secret_key, masked


# --------------------------------------------------------------------------- sharing
@pytest.mark.parametrize("schedule,cron", [
    ({"every": "hour"}, "0 0 * * * ? *"), ({"every": "day", "hour": 6}, "0 0 6 * * ? *"),
    ({"every": "week", "day": "Tuesday", "hour": 7}, "0 0 7 ? * 3 *"),
    ({"every": "month", "day": "mon"}, "0 0 8 ? * 2#1 *"),
    ({"every": "month", "day": "fri", "week_of_month": "last"}, "0 0 8 ? * 6L *")])
def test_an_alert(desk, schedule, cron):
    fake = desk(access="content", allow_sharing=True)
    out = call("metabase_save_alert", question_id=40, schedule=schedule, recipients=["a@example.test", "7"])
    body = fake.writes[0][2]
    assert out["created"] and body["subscriptions"][0]["cron_schedule"] == cron
    assert body["handlers"][0]["recipients"] == [
        {"type": "notification-recipient/raw-value", "details": {"value": "a@example.test"}},
        {"type": "notification-recipient/user", "user_id": 7}]
    assert audit(fake)[-1]["to"] == ["a@example.test", 7]
    call("metabase_save_alert", id=out["alert_id"], active=False)
    changed = fake.writes[1][2]
    assert changed["active"] is False and changed["subscriptions"] == body["subscriptions"]
    assert changed["handlers"] == body["handlers"]
    listed = call("metabase_list_deliveries")["alerts"][0]
    assert listed["cron"] == [cron] and listed["to"][0]["recipients"] == ["a@example.test", 7]


def test_alerts_stay_in_scope(desk):
    fake = desk(access="content", allow_sharing=True, collections="Agent reports")
    args = dict(schedule={"every": "day"}, recipients=["a@example.test"])
    refused(call("metabase_save_alert", question_id=41, **args), "not in a collection")
    refused(call("metabase_save_alert", question_id=42, **args), "not a reading query")
    refused(call("metabase_save_alert", question_id=40, schedule={"every": "day"}, recipients=["nobody"]), "neither")
    refused(call("metabase_save_alert", question_id=40, recipients=["a@example.test"]), "needs a schedule")
    refused(call("metabase_save_subscription", dashboard_id=2, **args), "not in a collection")  # shows question 41
    refused(call("metabase_public_link", type="dashboard", id=2), "not in a collection")
    assert fake.writes == []


def test_a_subscription(desk):
    fake = desk(access="content", allow_sharing=True)
    out = call("metabase_save_subscription", dashboard_id=2, recipients=["a@example.test"],
               schedule={"every": "week", "day": "fri", "hour": 9})
    body = fake.writes[0][2]
    assert [c["dashboard_card_id"] for c in body["cards"]] == [37, 38]
    assert body["channels"][0]["schedule_type"] == "weekly" and body["channels"][0]["schedule_day"] == "fri"
    call("metabase_save_subscription", id=out["id"], recipients=["b@example.test"])
    channel = fake.writes[1][2]["channels"][0]
    assert channel["recipients"] == [{"email": "b@example.test"}] and channel["schedule_day"] == "fri"
    assert call("metabase_save_subscription", id=out["id"], active=False)["active"] is False


def test_public_links(desk):
    fake = desk(admin=True, access="content", allow_sharing=True)
    out = call("metabase_public_link", type="question", id=40)
    assert out["public_url"] == f"{fake.url}/public/question/11111111-2222"
    assert call("metabase_public_link", type="question", id=40, remove=True)["removed"]
    assert [w[0] for w in fake.writes] == ["POST", "DELETE"]


# --------------------------------------------------------------------------- people, groups, permissions
def test_users_and_groups(desk):
    fake = desk(admin=True, access="admin")
    call("metabase_save_group", name="Sales")
    refused(call("metabase_save_group", name="sales"), "already")
    out = call("metabase_save_user", email="n@example.test", first_name="N", groups=["Sales", "Agents"])
    assert out["groups"] == ["Agents", "Sales"] and "password" not in fake.writes[1][2]
    out = call("metabase_save_user", id=out["id"], groups=["Agents"])
    assert out["groups"] == ["Agents"]
    refused(call("metabase_save_user", id=out["id"], groups=["Nope"]), "no group 'Nope'")
    assert call("metabase_save_user", id=out["id"], active=False)["active"] is False
    refused(call("metabase_save_group", group="Sales", delete=True), "allow_delete")
    refused(call("metabase_save_group", group="All Users", name="x"), "Metabase's own")


def test_the_agent_leaves_its_own_account_alone(desk):
    fake = desk(admin=True, access="admin", allow_delete=True)
    fake.users["boss"]["id"] = 9
    fake.people[9] = {"id": 9, "email": "boss@example.test"}
    refused(call("metabase_save_user", id=9, active=False), "own")
    refused(call("metabase_api", method="DELETE", path="/api/user/9"), "own")
    assert fake.writes == []


def test_a_reset_link_goes_to_a_file(desk):
    fake = desk(admin=True, access="admin")
    made = call("metabase_save_user", email="n@example.test", reset_link=True)
    path = Path(made["reset_link_file"])
    assert "reset-token" in path.read_text() and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "reset-token" not in json.dumps(made) + json.dumps(audit(fake))


def test_an_api_key_goes_to_a_file(desk, monkeypatch):
    fake = desk(admin=True, access="admin")
    made = call("metabase_save_api_key", name="Bot", group="Agents")
    assert Path(made["key_file"]).read_text().strip() == fake.new_key
    again = call("metabase_save_api_key", regenerate=made["id"])
    assert Path(again["key_file"]).read_text().strip() == fake.new_key and again["key_file"] != made["key_file"]
    assert fake.new_key not in json.dumps([made, again]) + json.dumps(audit(fake))
    refused(call("metabase_save_api_key", name="Bot", group="Administrators"), "person")
    count = len(fake.writes)
    monkeypatch.setattr(account, "data_dir", lambda: None)
    refused(call("metabase_save_api_key", name="Bot2", group="Agents"), "no private folder")
    assert len(fake.writes) == count  # not made when it could not be kept


def test_permissions(desk):
    fake = desk(admin=True, access="admin")
    out = call("metabase_set_permissions", group="Agents", data=[{"database": "Shop", "create_queries": "query-builder"}],
               collections=[{"collection": "Agent reports", "access": "view", "include_subcollections": True}])
    data, coll = fake.writes[0][2], fake.writes[1][2]
    assert data["revision"] == 3 and data["groups"]["5"] == {"2": {
        "view-data": "unrestricted", "create-queries": "query-builder", "download": {"schemas": "full"}}}
    assert coll == {"revision": 7, "groups": {"5": {"8": "read", "9": "read"}}}
    assert "queries on Shop" in out["warning"] and "Agent reports" in out["warning"]
    refused(call("metabase_set_permissions", group="Administrators", collections=[]), "Administrators")
    refused(call("metabase_set_permissions", group="Agents", data=[{"database": "Shop", "create_queries": "all"}]),
            "must be one of")


# --------------------------------------------------------------------------- databases, metadata, settings
def test_a_database_password_is_named_not_typed(desk):
    fake = desk(admin=True, access="admin")
    details = {"host": "db.example.test", "user": "mb", "password": "env:METABASE_SECRET_SHOP"}
    args = dict(name="New", engine="postgres", details=details)
    refused(call("metabase_save_database", **args), "METABASE_SECRET_SHOP")
    conftest.hermes().secrets["ops"]["METABASE_SECRET_SHOP"] = "s3cret-db-pw"
    out = call("metabase_save_database", **args)
    assert out["created"] and fake.writes[0][2]["details"]["password"] == "s3cret-db-pw"
    assert "s3cret-db-pw" not in json.dumps(out) + json.dumps(audit(fake)) and out["details"]["password"] == MASK
    for name in ("METABASE_API_KEY", "OPENAI_API_KEY"):
        refused(call("metabase_save_database", name="X", engine="postgres", details={"password": f"env:{name}"}),
                "only secrets called")
    call("metabase_save_database", database="Shop", details={"host": "db2"}, action="sync")
    assert fake.writes[1][2]["details"] == {"host": "db2", "user": "mb", "password": "**MetabasePass**"}
    assert fake.writes[2][1] == "/api/database/2/sync_schema"
    refused(call("metabase_save_database", database="Shop", options={"settings": {"database-enable-actions": True}}),
            "allow_data_changes")


def test_a_typed_password_is_kept_out_of_log_and_errors(desk):
    fake = desk(admin=True, access="admin")
    args = dict(name="New", engine="postgres", details={"host": "h", "password": "typed-pw-1"})
    assert call("metabase_save_database", **args)["created"]
    assert "typed-pw-1" not in json.dumps(audit(fake))


def test_metadata(desk, monkeypatch):
    fake = desk(admin=True, access="admin")
    real = fake.change

    def change(method, parts, data, user):
        if parts[0] == "table" and method == "GET":
            return 200, {"fields": [{"id": 70, "name": "id"}, {"id": 71, "name": "status"}]}
        if parts[0] in ("table", "field") and method == "PUT":
            return 200, data
        return real(method, parts, data, user)

    monkeypatch.setattr(fake, "change", change)
    call("metabase_save_metadata", database="Shop", table="orders", description="All orders", visibility="hidden")
    call("metabase_save_metadata", database="Shop", table="public.orders", column="status", semantic_type="Category")
    assert fake.writes == [("PUT", "/api/table/5", {"visibility_type": "hidden", "description": "All orders"}),
                           ("PUT", "/api/field/71", {"semantic_type": "type/Category"})]
    refused(call("metabase_save_metadata", database="Shop", table="nope", description="x"), "no table")


def test_settings(desk):
    fake = desk(admin=True, access="admin")
    out = call("metabase_settings", search="s")
    assert {s["key"]: s["value"] for s in out["settings"]}["site-name"] == "Shop BI" and "e" * 64 not in json.dumps(out)
    out = call("metabase_settings", key="site-name", value="New")
    assert out == {"changed": "site-name", "from": "Shop BI", "to": "New"} and fake.settings["site-name"] == "New"
    refused(call("metabase_settings", key="enable-public-sharing", value=True), "allow_sharing")
    refused(call("metabase_settings", key="nope", value=1), "no setting")
    refused(call("metabase_settings", key="../user/1", value=1), "not the name")
    desk(admin=True, access="admin", allow_sharing=True)
    call("metabase_settings", key="embedding-secret-key", value="n" * 64)
    assert "n" * 64 not in json.dumps(audit(fake)) and fake.settings["embedding-secret-key"] == "n" * 64


def test_the_secret_fields_metabase_itself_lists():
    for key in ("pass", "tunnel-pass", "secret_key", "conn-uri", "service-account-json", "ssl-keystore-value", "wif-token",
                "ssl-key-value", "ad-client-key-value", "private-key-value", "ad-client-certificate-password-value", "email-smtp-password-override",
                "llm-google-service-account-key", "jwt-shared-secret", "slack-app-token"):
        assert is_secret_key(key), key
    for key in ("host", "user", "enable-password-login", "password-complexity", "token-status", "slack-token-valid?",
                "session-token-ttl", "semantic_type", "keyword", "table_id", "access", "ssl-root-cert-value"):
        assert not is_secret_key(key), key


def test_masking():
    data = {"password": "x", "api_key": "x", "unmasked_key": "x", "password_reset_url": "x", "client-secret": "x",
            "has_password": True, "token": "", "key": "password-complexity", "value": {"total": 6}, "name": "token",
            "details": [{"private-key-value": "x"}]}
    out = masked(data)
    assert [k for k, v in out.items() if v == MASK] == ["password", "api_key", "unmasked_key", "password_reset_url",
                                                        "client-secret"]
    assert out["details"][0]["private-key-value"] == MASK and out["value"] == {"total": 6} and out["name"] == "token"
    assert masked({"key": "embedding-secret-key", "value": "x"})["value"] == MASK


@pytest.mark.parametrize("details", [
    {"host": "env:METABASE_SECRET_SHOP"}, {"user": "env:METABASE_SECRET_SHOP", "password": "x"},
    {"additional-options": "a=env:METABASE_SECRET_SHOP"}, {"deep": [{"er": "env:METABASE_SECRET_SHOP"}]}])
def test_a_secret_is_not_put_where_it_can_be_read_back(desk, details):
    fake = desk(admin=True, access="admin")
    conftest.hermes().secrets["ops"]["METABASE_SECRET_SHOP"] = "s3cret-db-pw"
    outs = [call("metabase_save_database", name="N", engine="postgres", details=details),
            call("metabase_save_database", database="Shop", details=details),
            call("metabase_save_database", name="env:METABASE_SECRET_SHOP", engine="postgres", details={"host": "h"}),
            call("metabase_settings", key="site-name", value="env:METABASE_SECRET_SHOP"),
            call("metabase_api", method="POST", path="/api/database", body={
                "name": "N2", "engine": "postgres", "details": details})]
    assert "s3cret-db-pw" not in json.dumps(outs) + json.dumps(fake.writes) + json.dumps(audit(fake))
