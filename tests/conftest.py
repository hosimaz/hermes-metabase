"""Fixtures: the plugin bound as ``hermes_metabase``, a stand-in for Hermes, and a fake Metabase.

The fake models behaviour verified on real Metabase 0.58 and 0.65: API keys
(``x-api-key``) and sessions (``X-Metabase-Session``), a query that fails comes
back with ``status: failed`` (HTTP 202 on 0.58, 400 on 0.65), saved questions in
the legacy and the stage-based query format, collections with a ``location``
path, tables and columns an admin hid, dashboards whose cards run through the
dashcard endpoint, and CSV export. It does not run SQL: it records what it was
sent and answers with canned rows.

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

    # ------------------------------------------------------------------ helpers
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

    def route(self, method, path, query, body, user):
        parts = [p for p in path.split("/") if p][1:]
        data = json.loads(body) if body and body[:1] in (b"{", b"[") else {}
        if parts == ["user", "current"]:
            return 200, {"email": user["email"], "is_superuser": user["is_superuser"],
                         "common_name": user["common_name"]}
        if parts == ["database"]:
            return 200, {"data": [dict(d, native_permissions="write" if user["dbs"].get(d["id"]) else "none")
                                  for d in self.databases if d["id"] in user["dbs"]]}
        if len(parts) == 3 and parts[0] == "database" and parts[2] == "metadata":
            return 200, {"tables": [
                {"name": "orders", "schema": "public", "active": True, "visibility_type": None, "fields": [
                    {"name": "id", "base_type": "type/Integer", "semantic_type": "type/PK", "active": True},
                    {"name": "email", "base_type": "type/Text", "visibility_type": "sensitive", "active": True},
                    {"name": "customer_id", "base_type": "type/Integer", "fk_target_field_id": 7, "active": True,
                     "target": {"name": "id", "table": {"name": "customers"}}}]},
                {"name": "secrets_tbl", "schema": "public", "visibility_type": "hidden", "active": True,
                 "fields": [{"name": "token", "base_type": "type/Text", "active": True}]}]}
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
        if parts == ["card"]:
            return 200, [dict(c) for c in self.cards.values()]
        if len(parts) == 2 and parts[0] == "card":
            card = self.cards.get(int(parts[1]))
            if not card:
                return 404, {"message": "Not found."}
            coll = next((c for c in self.collections if c["id"] == card["collection_id"]), None)
            return 200, dict(card, collection=coll or {})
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
            coll = next((c for c in self.collections if c["id"] == dash["collection_id"]), None)
            return 200, dict(dash, collection=coll or {})
        if len(parts) == 7 and parts[0] == "dashboard" and parts[2] == "dashcard":
            self.last_dash_params = data.get("parameters")
            return 202, self.result([[len(data.get("parameters") or [])]], cols=("n",))
        if len(parts) == 2 and parts[0] == "native-query-snippet":
            return 200, self.snippets[int(parts[1])]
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

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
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
