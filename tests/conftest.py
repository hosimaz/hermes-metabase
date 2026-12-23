"""Fixtures: the plugin bound as ``hermes_metabase``, a stand-in for Hermes, and a fake Metabase.

The fake models behaviour verified on real Metabase 0.58 and 0.65: API keys
(``x-api-key``) and sessions (``X-Metabase-Session``), a query that fails comes
back with ``status: failed`` (HTTP 202 on 0.58, 400 on 0.65), saved questions in
the legacy and the stage-based query format, collections with a ``location``
path, tables and columns an admin hid, dashboards whose cards run through the
dashcard endpoint, and CSV export. It does not run SQL: it records what it was
sent and answers with canned rows.

For changes it behaves as real 0.58, 0.65 and 0.66 did: saving a question does
not run it; a dashboard save replaces the whole list of cards, tabs and filters
and gives new ones (negative ids) an id; something in the trash says the trash
is its ``collection_id`` but keeps where it came from in ``collection``; a
permissions graph with an old revision is refused with 409; a setting's value
comes back as plain text; secrets Metabase does not mask come back in the clear.

No network and no Hermes install needed. This directory has no ``__init__.py``
on purpose, so it can never shadow the plugin package.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
PKG = "hermes_metabase"


def _bind():
    if PKG in sys.modules:
        return sys.modules[PKG]
    spec = importlib.util.spec_from_file_location(PKG, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = mod
    spec.loader.exec_module(mod)
    return mod


_bind()


def legacy_card(cid, name, sql, collection_id, db=2, tags=None):
    return {"id": cid, "name": name, "collection_id": collection_id, "database_id": db, "archived": False,
            "dataset_query": {"type": "native", "database": db,
                              "native": {"query": sql, "template-tags": tags or {}}}, "parameters": []}


def stage_card(cid, name, sql, collection_id, db=2, tags=None):
    return {"id": cid, "name": name, "collection_id": collection_id, "database_id": db, "archived": False,
            "dataset_query": {"lib/type": "mbql/query", "database": db,
                              "stages": [{"lib/type": "mbql.stage/native", "native": sql,
                                          "template-tags": tags or []}]}, "parameters": []}


def _op(text, body=None, query=()):
    return {"summary": text, "description": text, "parameters": [{"in": "query", "name": q, "schema": {"type": "string"}}
                                                                 for q in query],
            **({"requestBody": {"content": {"application/json": {"schema": body}}}} if body else {})}


OPENAPI = {"openapi": "3.1.0", "paths": {
    "/api/timeline": {"get": _op("Fetch timelines.", query=("include",)), "post": _op("Create a timeline.", {
        "type": "object", "required": ["name"], "properties": {
            "name": {"type": "string"}, "icon": {"$ref": "#/components/schemas/icon"},
            "collection_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]}}})},
    "/api/timeline/{id}": {"delete": _op("Delete a timeline.")},
    "/api/dataset": {"post": _op("Run a query. timeline")},
    "/api/brand-new-area": {"get": _op("Something a later Metabase adds. timeline")},
    "/api/user": {"get": _op("Fetch users.")}},
    "components": {"schemas": {"icon": {"type": "string", "enum": ["star", "cake"]}}}}


class FakeMetabase:
    def __init__(self):
        self.url = ""
        self.version = "v0.65.8.2"
        self.failed_status = 400          # 0.65 style; 0.58 answers 202
        self.keys = {}                    # api key -> user
        self.passwords = {}               # email -> password
        self.sessions = {}                # session id -> user
        self.users = {}                   # name -> {"email", "is_superuser", "dbs": {db_id: native?}}
        self.databases = [{"id": 1, "name": "Sample Database", "engine": "h2"},
                          {"id": 2, "name": "Shop", "engine": "postgres"}]
        self.collections = [{"id": 8, "name": "Agent reports", "location": "/"},
                            {"id": 9, "name": "Sub", "location": "/8/"},
                            {"id": 10, "name": "Finance", "location": "/"}]
        self.cards = {}
        self.dashboards = {}
        self.snippets = {}
        self.requests = []
        self.sql_seen = []
        self.rows = [[i, f"c{i}"] for i in range(1, 2001)]
        self.fail = {}                    # (method, path) -> [status, times]
        self.redirect_to = None
        self.logins = 0
        self.expire_sessions = False
        self.writes = []                  # (method, path, body) of every change
        self.next_id = 100
        self.groups = [{"id": 1, "name": "All Users", "magic_group_type": "all-internal-users", "member_count": 3},
                       {"id": 2, "name": "Administrators", "magic_group_type": "admin", "member_count": 1},
                       {"id": 5, "name": "Agents", "magic_group_type": None, "member_count": 1}]
        full = {"view-data": "unrestricted", "create-queries": "query-builder-and-native", "download": {"schemas": "full"}}
        self.graph = {"revision": 3, "groups": {"1": {"1": dict(full), "2": dict(full)}, "5": {"2": dict(full)}}}
        self.collection_graph = {"revision": 7, "groups": {"1": {"root": "write", "8": "write"}, "5": {}}}
        self.settings = {"site-name": "Shop BI", "embedding-secret-key": "e" * 64, "enable-public-sharing": False}
        self.people = {}
        self.notifications, self.pulses = {}, {}
        self.api_keys = {}
        self.new_key = "mb_new_" + uuid.uuid4().hex
        self.db_details = {"host": "db", "user": "mb", "password": "**MetabasePass**"}

    # ------------------------------------------------------------------ helpers
    def new_id(self):
        self.next_id += 1
        return self.next_id

    def with_collection(self, item):
        coll = next((dict(c) for c in self.collections if c["id"] == item.get("collection_id")), {})
        return dict(item, collection=coll, **({"collection_id": 1} if item.get("archived") else {}))

    def save_layout(self, dash, data):
        """What PUT /api/dashboard/:id does with the lists: they replace what was there."""
        tab_ids = {}
        if "tabs" in data:
            dash["tabs"] = [dict(t, id=t["id"] if t["id"] > 0 else tab_ids.setdefault(t["id"], self.new_id()))
                            for t in data["tabs"]]
        if "dashcards" in data:
            dash["dashcards"] = [
                dict(dc, id=dc["id"] if dc["id"] > 0 else self.new_id(),
                     dashboard_tab_id=tab_ids.get(dc.get("dashboard_tab_id"), dc.get("dashboard_tab_id")),
                     card=dict(self.cards.get(dc.get("card_id")) or {})) for dc in data["dashcards"]]
        for key in ("name", "description", "parameters", "archived", "collection_id", "width"):
            if key in data:
                dash[key] = data[key]

    def add_user(self, name, *, email=None, admin=False, dbs=None, key=True, password=None):
        email = email or f"{name}@example.test"
        self.users[name] = {"email": email, "is_superuser": admin, "common_name": name,
                            "dbs": dbs if dbs is not None else {1: True, 2: True}}
        if password:
            self.passwords[email] = (password, name)
        if key:
            k = f"mb_{name}_{uuid.uuid4().hex[:12]}"
            self.keys[k] = name
            return k
        return None

    def user_for(self, headers):
        key = headers.get("x-api-key")
        if key is not None:
            return self.users.get(self.keys.get(key))
        sid = headers.get("X-Metabase-Session") or headers.get("x-metabase-session")
        if sid and self.expire_sessions:
            self.sessions.pop(sid, None)
            self.expire_sessions = False
        return self.users.get(self.sessions.get(sid))

    def result(self, rows, cols=("id", "customer")):
        return {"status": "completed", "row_count": len(rows),
                "data": {"cols": [{"name": c, "base_type": "type/Integer" if c == "id" else "type/Text"}
                                  for c in cols], "rows": rows}}

    def run_native(self, user, db, sql):
        self.sql_seen.append(sql)
        if not user["dbs"].get(db):
            return 202 if self.failed_status == 202 else 403, {
                "status": "failed", "error": "You do not have permissions to run this query.",
                "error_type": "missing-required-permission"}
        if "nosuchcol" in sql:
            return self.failed_status, {"status": "failed", "error": 'ERROR: column "nosuchcol" does not exist',
                                        "error_type": "invalid-query"}
        return 202, self.result(self.rows)

    # ------------------------------------------------------------------ routing
    def handle(self, method, raw_path, headers, body):
        parsed = urlparse(raw_path)
        path, query = parsed.path, parse_qs(parsed.query)
        self.requests.append((method, path, dict(headers)))
        if self.redirect_to:
            return 302, {"Location": self.redirect_to}, b""
        rule = self.fail.get((method, path))
        if rule and rule[1] > 0:
            rule[1] -= 1
            return rule[0], {}, json.dumps({"message": "temporarily unavailable"}).encode()
        if path == "/api/session/properties":
            return 200, {}, json.dumps({"version": {"tag": self.version}}).encode()
        if path == "/api/session" and method == "POST":
            data = json.loads(body or b"{}")
            self.logins += 1
            entry = self.passwords.get(data.get("username"))
            if not entry or entry[0] != data.get("password"):
                return 401, {}, json.dumps({"errors": {"password": "did not match stored password"}}).encode()
            sid = str(uuid.uuid4())
            self.sessions[sid] = entry[1]
            return 200, {}, json.dumps({"id": sid}).encode()
        user = self.user_for(headers)
        if user is None:
            return 401, {"Content-Type": "text/plain"}, b"Unauthenticated"
        status, data = self.route(method, path, query, body, user)
        if isinstance(data, (bytes, bytearray)):
            return status, {"Content-Type": "text/csv"}, bytes(data)
        return status, {}, json.dumps(data).encode()

    def change(self, method, parts, data, user):
        """Changes. None: not one of them."""
        admin = user["is_superuser"]
        head, rest = parts[0], parts[1:]
        if head == "card" and method == "POST" and not rest:
            card = {"id": self.new_id(), "archived": False, "database_id": data["dataset_query"]["database"], **data}
            self.cards[card["id"]] = card
            return 200, card
        if head == "card" and method == "PUT" and len(rest) == 1:
            self.cards[int(rest[0])].update(data)
            return 200, self.with_collection(self.cards[int(rest[0])])
        if head == "card" and rest[1:] == ["dashboards"]:
            return 200, [{"id": d["id"], "name": d["name"]} for d in self.dashboards.values()
                         if any(dc.get("card_id") == int(rest[0]) for dc in d.get("dashcards") or [])]
        if head in ("card", "dashboard") and rest[1:] == ["public_link"]:
            return (200, {"uuid": "11111111-2222"}) if method == "POST" else (204, None)
        if head in ("card", "dashboard") and method == "DELETE" and len(rest) == 1:
            (self.cards if head == "card" else self.dashboards).pop(int(rest[0]))
            return 204, None
        if head == "dashboard" and method == "POST" and not rest:
            dash = {"id": self.new_id(), "archived": False, "dashcards": [], "tabs": [], "parameters": [], **data}
            self.dashboards[dash["id"]] = dash
            return 200, dash
        if head == "dashboard" and method == "POST" and rest[1:] == ["copy"]:
            dash = {**self.dashboards[int(rest[0])], "id": self.new_id(), **data}
            self.dashboards[dash["id"]] = dash
            return 200, dash
        if head == "dashboard" and method == "PUT" and len(rest) == 1:
            self.save_layout(self.dashboards[int(rest[0])], data)
            return 200, self.dashboards[int(rest[0])]
        if head == "collection" and method == "POST" and not rest:
            parent = next((c for c in self.collections if c["id"] == data.get("parent_id")), None)
            coll = {"id": self.new_id(), "location": f"{parent['location']}{parent['id']}/" if parent else "/",
                    "name": data["name"]}
            self.collections.append(coll)
            return 200, coll
        if head == "collection" and method == "PUT" and rest[0].isdigit():
            coll = next(c for c in self.collections if c["id"] == int(rest[0]))
            coll.update(data)
            return 200, coll
        if head == "revision" and rest[0] != "revert":
            return 200, [{"id": 12, "most_recent": True, "description": "moved", "user": {"common_name": "Ann"}},
                         {"id": 11, "most_recent": False, "description": "created", "user": {"common_name": "Ann"}}]
        if head in ("revision", "timeline", "bookmark", "notification", "pulse", "native-query-snippet", "action") \
                and method in ("POST", "PUT", "DELETE"):
            store = {"notification": self.notifications, "pulse": self.pulses}.get(head)
            if store is not None:
                item = store.setdefault(int(rest[0]) if rest else self.new_id(), {})
                item.update(data)
                item["id"] = next(k for k, v in store.items() if v is item)
                return 200, item
            return 200, {"id": self.new_id(), **(data if isinstance(data, dict) else {})}
        if head == "notification":
            return 200, self.notifications[int(rest[0])] if rest else [
                dict(n, payload=dict(n["payload"], card=self.cards[n["payload"]["card_id"]]))
                for n in self.notifications.values()]
        if head == "pulse":
            return 200, self.pulses[int(rest[0])] if rest else list(self.pulses.values())
        if head == "timeline":
            return 200, [{"id": 1, "name": "Releases", "webhook_token": "tok-in-the-clear"}]
        if head in ("permissions", "user", "setting", "api-key", "task", "collection") and not admin \
                and parts != ["user", "current"] and (head != "collection" or rest == ["graph"]):
            return 403, "You don't have permissions to do that."
        if parts == ["task"]:
            return 200, {"data": [{"id": 1, "task": "sync", "status": "failed"}], "total": 1}
        if head == "task":
            return 200, {"id": 1, "task": "sync", "status": "failed"}
        if parts == ["permissions", "group"]:
            if method == "POST":
                self.groups.append({"id": self.new_id(), "magic_group_type": None, "member_count": 0, **data})
                return 200, self.groups[-1]
            return 200, self.groups
        if parts[:2] == ["permissions", "group"] and method == "DELETE":
            self.groups = [g for g in self.groups if g["id"] != int(parts[2])]
            return 204, None
        if parts[:2] == ["permissions", "graph"] or parts == ["collection", "graph"]:
            graph = self.graph if head == "permissions" else self.collection_graph
            if method == "PUT":
                if data.get("revision") != graph["revision"]:
                    return 409, "Looks like someone else edited the permissions and your data is out of date."
                for gid, changes in data["groups"].items():
                    graph["groups"].setdefault(gid, {}).update(changes)
                graph["revision"] += 1
            if len(parts) == 4:
                return 200, {"revision": graph["revision"], "groups": {parts[3]: graph["groups"].get(parts[3], {})}}
            return 200, graph
        if parts == ["user"] and method == "POST":
            person = {"id": self.new_id(), "is_active": True, "common_name": data["email"], **data}
            self.people[person["id"]] = person
            return 200, person
        if head == "user" and rest and rest[0].isdigit():
            person = self.people.get(int(rest[0]))
            if person is None:
                return 404, {"message": "Not found."}
            if rest[1:] == ["password-reset-url"]:
                return 200, {"password_reset_url": f"{self.url}/auth/reset_password/9_reset-token"}
            if method == "DELETE" or rest[1:] == ["reactivate"]:
                person["is_active"] = method != "DELETE"
                return 200, {"success": True}
            person.update(data)
            return 200, person
        if parts == ["user"]:
            return 200, {"data": list(self.people.values()), "total": len(self.people)}
        if parts == ["setting"]:
            return 200, [{"key": k, "value": v, "default": None, "description": k, "is_env_setting": False,
                          "env_name": "MB_" + k.upper()} for k, v in self.settings.items()]
        if head == "setting":
            if method == "PUT":
                self.settings[rest[0]] = data["value"]
                return 204, None
            return 200, str(self.settings[rest[0]]).encode()
        if head == "api-key":
            if method == "GET":
                return 200, list(self.api_keys.values())
            key = {"id": self.new_id(), "name": data.get("name"), "masked_key": "mb_n****",
                   "group": next((g for g in self.groups if g["id"] == data.get("group_id")), {})}
            self.api_keys[key["id"]] = key
            return 200, dict(key, unmasked_key=self.new_key)
        if head == "database" and method in ("POST", "PUT") and len(rest) < 2:
            db = next((d for d in self.databases if rest and str(d["id"]) == rest[0]), None)
            if db is None:
                db = {"id": self.new_id(), "name": data["name"], "engine": data["engine"]}
                self.databases.append(db)
                user["dbs"][db["id"]] = True
            db.update({k: v for k, v in data.items() if k != "details"})
            return 200, dict(db, details={**(data.get("details") or {}), "password": "**MetabasePass**"})
        if head == "database" and method == "GET" and len(rest) == 1:
            return 200, dict(next(d for d in self.databases if str(d["id"]) == rest[0]), details=dict(self.db_details))
        if head == "database" and method == "POST":
            return 200, {"status": "ok"}
        if parts == ["docs", "openapi.json"]:
            return 200, OPENAPI
        return None

    def route(self, method, path, query, body, user):
        parts = [p for p in path.split("/") if p][1:]
        data = json.loads(body) if body and body[:1] in (b"{", b"[") else {}
        if method != "GET" and parts[0] != "dataset" and parts[-1] != "query" and parts[-2:-1] != ["query"]:
            self.writes.append((method, path, data))
        done = self.change(method, parts, data, user)
        if done is not None:
            return done
        if parts == ["user", "current"]:
            return 200, {"id": user.get("id", 1000), "email": user["email"], "is_superuser": user["is_superuser"],
                         "common_name": user["common_name"]}
        if parts == ["database"]:
            return 200, {"data": [dict(d, native_permissions="write" if user["dbs"].get(d["id"]) else "none")
                                  for d in self.databases if d["id"] in user["dbs"]]}
        if len(parts) == 3 and parts[0] == "database" and parts[2] == "metadata":
            return 200, {"tables": [
                {"id": 5, "name": "orders", "schema": "public", "active": True, "visibility_type": None, "fields": [
                    {"id": 70, "name": "id", "base_type": "type/Integer", "semantic_type": "type/PK", "active": True},
                    {"name": "email", "base_type": "type/Text", "visibility_type": "sensitive", "active": True},
                    {"name": "customer_id", "base_type": "type/Integer", "fk_target_field_id": 7, "active": True,
                     "target": {"name": "id", "table": {"name": "customers"}}}]},
                {"name": "secrets_tbl", "schema": "public", "visibility_type": "hidden", "active": True,
                 "fields": [{"name": "token", "base_type": "type/Text", "active": True}]}]}
        if parts == ["dataset"] and method == "POST" and data.get("type") == "query":
            self.last_query = data
            return 202, self.result([["paid", 3]], cols=("status", "count"))
        if parts == ["dataset"] and method == "POST":
            return self.run_native(user, data.get("database"), data["native"]["query"])
        if len(parts) == 2 and parts[0] == "dataset" and parts[1] in ("csv", "json"):
            form = parse_qs(body.decode())
            q = json.loads(form["query"][0])
            self.sql_seen.append(q["native"]["query"])
            if parts[1] == "csv":
                return 200, ("id,customer\n" + "".join(f"{i},c{i}\n" for i in range(1, 5001))).encode()
            return 200, [{"id": i, "customer": f"c{i}"} for i in range(1, 5001)]
        if parts == ["collection"]:
            return 200, self.collections
        if len(parts) == 2 and parts[0] == "collection" and parts[1].isdigit():
            found = next((c for c in self.collections if c["id"] == int(parts[1])), None)
            return (200, found) if found else (404, "Not found.")
        if parts == ["collection", "trash"]:
            return 200, {"id": 1, "name": "Trash", "type": "trash"}
        if len(parts) == 3 and parts[0] == "collection" and parts[2] == "items":
            here = None if parts[1] == "root" else int(parts[1])
            want = lambda i: i.get("archived") if here == 1 else not i.get("archived") and i["collection_id"] == here
            items = [{"model": {"model": "dataset", "metric": "metric"}.get(c.get("type"), "card"), "id": c["id"],
                      "name": c["name"], "database_id": c["database_id"], "collection_id": 1 if here == 1 else here}
                     for c in self.cards.values() if want(c)]
            items += [{"model": "dashboard", "id": d["id"], "name": d["name"], "collection_id": here}
                      for d in self.dashboards.values() if want(d)]
            path_here = "/" if here is None else next(
                (f"{c['location']}{c['id']}/" for c in self.collections if c["id"] == here), "-")
            items += [{"model": "collection", "id": c["id"], "name": c["name"], "location": c["location"]}
                      for c in self.collections if c["location"] == path_here]
            models = query.get("models")
            return 200, {"data": [i for i in items if not models or i["model"] in models]}
        if parts == ["card"]:
            return 200, [dict(c) for c in self.cards.values()]
        if len(parts) == 2 and parts[0] == "card":
            card = self.cards.get(int(parts[1]))
            if not card:
                return 404, {"message": "Not found."}
            return 200, self.with_collection(card)
        if len(parts) == 3 and parts[0] == "card" and parts[2] == "query":
            card = self.cards[int(parts[1])]
            for p in data.get("parameters") or []:
                if not p.get("id"):
                    return 400, {"errors": {"parameters": {"id": "Schema for a string that cannot be blank."}}}
            self.last_params = data.get("parameters")
            return 202, self.result([[len(data.get("parameters") or [])]], cols=("n",))
        if len(parts) == 4 and parts[0] == "card" and parts[2] == "query":
            return 200, b"n\n1\n"
        if len(parts) == 2 and parts[0] == "dashboard":
            dash = self.dashboards.get(int(parts[1]))
            if not dash:
                return 404, {"message": "Not found."}
            return 200, self.with_collection(dash)
        if len(parts) == 7 and parts[0] == "dashboard" and parts[2] == "dashcard":
            self.last_dash_params = data.get("parameters")
            return 202, self.result([[len(data.get("parameters") or [])]], cols=("n",))
        if len(parts) == 2 and parts[0] == "native-query-snippet":
            return 200, self.snippets[int(parts[1])]
        if parts == ["native-query-snippet"]:
            return 200, list(self.snippets.values())
        if parts == ["search"]:
            q = (query.get("q") or [""])[0].lower()
            items = [{"model": "card", "id": c["id"], "name": c["name"], "database_id": c["database_id"],
                      "collection": next((dict(x) for x in self.collections if x["id"] == c["collection_id"]), {})}
                     for c in self.cards.values() if q in c["name"].lower()]
            items.append({"model": "table", "id": 5, "name": "Orders", "database_id": 2, "table_db_id": 2})
            items.append({"model": "table", "id": 6, "name": "Orders sample", "database_id": 1, "table_db_id": 1})
            return 200, {"data": items}
        return 404, {"message": "Not found."}


@pytest.fixture
def fake():
    state = FakeMetabase()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _do(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            status, headers, payload = state.handle(method, self.path, self.headers, body)
            self.send_response(status)
            for k, v in {"Content-Type": "application/json", **headers}.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self._do("GET")

        def do_POST(self):
            self._do("POST")

        def do_PUT(self):
            self._do("PUT")

        def do_DELETE(self):
            self._do("DELETE")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield state
    httpd.shutdown()


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    from hermes_metabase import client

    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    client.forget_sessions()
    yield
    client.forget_sessions()


class FakeHermes:
    """Stands in for Hermes: per-profile settings (``plugins.entries.metabase.settings``),
    per-profile secrets (``.env``), plugin data folders, and which profile is being served."""

    def __init__(self, root: Path):
        self.root = root
        self.settings = {}
        self.secrets = {}
        self.active = "default"

    @property
    def profile_name(self):
        return self.active

    def home(self, name):
        return self.root / ".hermes" if name == "default" else self.root / ".hermes" / "profiles" / name

    def get_config(self, key, default=None):
        return self.settings.get(self.active, {}).get(key, default)

    def set_config(self, key, value):
        self.settings.setdefault(self.active, {})[key] = value

    def get_secret(self, name):
        return self.secrets.get(self.active, {}).get(name)

    def data_dir(self):
        path = self.home(self.active) / "plugin-data" / "metabase"
        path.mkdir(parents=True, exist_ok=True)
        return path


def hermes() -> FakeHermes:
    """The FakeHermes bound to the plugin for the running test."""
    from hermes_metabase import account

    return account._CTX


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("METABASE_") or key == "HERMES_HOME" or key.startswith("HERMES_SESSION_"):
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    from hermes_metabase import account

    account.bind(FakeHermes(home))
    monkeypatch.setattr(account, "get_secret", lambda name: account._CTX.get_secret(name))
    monkeypatch.setattr(account, "data_dir", lambda: account._CTX.data_dir())
    yield home
    account.bind(None)


def configure(name, url, *, key=None, username=None, password=None, **settings):
    """Configure profile ``name`` and serve it."""
    h = hermes()
    h.settings[name] = {"url": url, **({"username": username} if username else {}), **settings}
    secrets = {}
    if key:
        secrets["METABASE_API_KEY"] = key
    if password:
        secrets["METABASE_PASSWORD"] = password
    h.secrets[name] = secrets
    h.active = name
    return h.home(name)


def use(name):
    hermes().active = name


# --------------------------------------------------------------------------- #
# for the tests of changes: a filled server and a profile with given settings
# --------------------------------------------------------------------------- #
def call(name, /, **args):
    from hermes_metabase import tools

    return json.loads(getattr(tools, name)(args))


def refused(out, word="", kind="not_allowed"):
    assert out.get("kind") == kind and word in out["error"], out


@pytest.fixture
def desk(fake, clean_env):
    """``desk(access="content", …)`` serves a profile with those settings; ``admin=True`` with an admin's key."""
    keys = {False: fake.add_user("agent"), True: fake.add_user("boss", admin=True)}
    fake.cards = {
        40: {**legacy_card(40, "Orders over", "select 1 where total > {{min}}", 8,
                           tags={"min": {"id": "t1", "name": "min", "display-name": "Min", "type": "number"}}),
             "display": "bar", "visualization_settings": {"graph.metrics": ["n"]}},
        41: legacy_card(41, "Finance secret", "select * from payroll", 10),
        42: legacy_card(42, "Sneaky", "delete from orders", 8),
        45: dict(legacy_card(45, "By status", "", 9), display="scalar",
                 dataset_query={"type": "query", "database": 2, "query": {"source-table": 5}}),
    }
    fake.dashboards = {2: {"id": 2, "name": "Ops", "collection_id": 8, "archived": False,
                           "parameters": [{"id": "p1", "name": "Min", "slug": "min", "type": "number/="}],
                           "tabs": [], "dashcards": [
                               {"id": 37, "card_id": 40, "card": {"name": "Orders over"}, "row": 0, "col": 0,
                                "size_x": 12, "size_y": 6, "visualization_settings": {"click_behavior": {"type": "x"}},
                                "parameter_mappings": [{"parameter_id": "p1", "card_id": 40, "target": [
                                    "variable", ["template-tag", "min"]]}]},
                               {"id": 38, "card_id": 41, "card": {"name": "Finance secret"}, "row": 0, "col": 12,
                                "size_x": 6, "size_y": 6, "visualization_settings": {}, "parameter_mappings": []}]}}

    def serve(admin=False, **settings):
        fake.home = configure("ops", fake.url, key=keys[admin], **settings)
        return fake

    return serve


def audit(fake):
    path = fake.home / "plugin-data" / "metabase" / "audit.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
