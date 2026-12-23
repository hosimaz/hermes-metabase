"""Metabase operations with the plugin's rules. Shared by the agent tools and ``hermes metabase``.

* **Scope.** Metabase's own permissions come first (use an API key in a group,
  or a user, with only the access the agent needs). On top of them, ``databases``
  limits which databases the agent may query and see the schema of, and
  ``collections`` which saved questions and dashboards it may read and run
  (sub-collections included). A saved question is also refused when it queries a
  database outside ``databases``.
* **Read-only queries.** Every SQL the agent sends or saves, and the SQL of every
  saved native question it runs, must pass ``sqlguard.check`` (Metabase itself
  runs writes). ``allow_sql`` turns the agent's own queries off entirely.
* **Hidden stays hidden.** Tables and columns a Metabase admin marked hidden,
  technical or sensitive are left out of schemas.
* **Bounded.** Results are cut to ``max_rows`` rows and ``max_chars``
  characters, with the true row count; Metabase itself stops at 2,000 rows.
* **Changes are opted into.** This module only reads. ``content``, ``admin`` and
  ``api`` build on it; each change asks ``need`` for the access level or switch it
  takes, and goes through ``_change``.
* **Audit.** Every query, change, question and dashboard run and every export is logged
  (JSON lines, in the profile's plugin-data folder) with the profile and session.
"""
from __future__ import annotations

import contextvars
import csv
import datetime as _dt
import io
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import env_scrub, sqlguard
from .account import KEY_ENV, PASSWORD_ENV, Account, ConfigError, profile_name
from .client import MetabaseClient, MetabaseError

METABASE_ROW_LIMIT = 2000
_HIDDEN_TABLES = ("hidden", "technical", "cruft")
_HIDDEN_FIELDS = ("sensitive", "retired")
_CELL_CHARS = 500
_DASHBOARD_CARDS = 10
_LIST_CAP = 200
_NEVER_BROWSED = ("instance-analytics",)
_REF_RE = re.compile(r"\{\{\s*(#\d+|snippet:)\s*([^}]*)\}\}", re.IGNORECASE)
_SWITCH_HELP = {
    "allow_sharing": "sending data out of Metabase (alerts, subscriptions, public links, embedding)",
    "allow_data_changes": "Metabase features that write to the databases (actions, transforms, model persistence)",
    "allow_delete": "deleting permanently (moving things to the trash is possible)",
}


class PolicyError(Exception):
    """The plugin's settings or rules do not allow this. Safe to show."""


_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar("metabase_session", default="")


def set_session(session_id: str) -> contextvars.Token:
    """The Hermes session a tool call belongs to (tool handlers receive it as ``session_id``)."""
    return _SESSION.set(session_id or "")


def requester() -> Dict[str, str]:
    """Who asked: the profile and the Hermes session (its transcript names the person).
    From a shell, Hermes also exports the session's platform and user."""
    out: Dict[str, str] = {"profile": profile_name()}
    session = _SESSION.get()
    if session:
        out["session"] = session
    for name in ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_USER_NAME", "HERMES_SESSION_USER_ID",
                 "HERMES_SESSION_CHAT_ID", "HERMES_SESSION_ID"):
        value = os.environ.get(name, "")
        if value:
            out[name.replace("HERMES_SESSION_", "").lower() or "session"] = value
    return out


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _lower(items: Iterable[Any]) -> set:
    return {str(i).strip().lower() for i in items if str(i).strip()}


def _type(base: Any) -> str:
    return str(base or "").replace("type/", "") or "unknown"


def native_sql(card: Dict[str, Any]) -> Optional[str]:
    """The SQL of a saved native question (legacy and stage-based query formats), else None."""
    dq = card.get("dataset_query") or {}
    if dq.get("type") == "native":
        return str((dq.get("native") or {}).get("query") or "")
    for stage in dq.get("stages") or []:
        if stage.get("lib/type") == "mbql.stage/native":
            return str(stage.get("native") or "")
    return None


def walk(node: Any) -> Iterable[Any]:
    """Every dict and list inside a JSON value, itself included."""
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            yield item
            stack.extend(item.values())
        elif isinstance(item, list):
            yield item
            stack.extend(item)


def native_parts(query: Any) -> List[Any]:
    """Every piece of native SQL anywhere in a query: legacy or stage-based, nested or joined."""
    out: List[Any] = []
    for node in walk(query):
        if isinstance(node, dict) and node.get("native") is not None:
            native = node["native"]
            out.append(native.get("query") if isinstance(native, dict) else native)
    return out


def _all_tags(query: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for node in walk(query):
        tags = node.get("template-tags") if isinstance(node, dict) else None
        if isinstance(tags, dict):
            out += [dict(v, name=v.get("name") or k) for k, v in tags.items() if isinstance(v, dict)]
        elif isinstance(tags, list):
            out += [v for v in tags if isinstance(v, dict)]
    return out


def _template_tags(card: Dict[str, Any]) -> List[Dict[str, Any]]:
    dq = card.get("dataset_query") or {}
    tags = (dq.get("native") or {}).get("template-tags")
    if tags is None:
        for stage in dq.get("stages") or []:
            if stage.get("template-tags") is not None:
                tags = stage.get("template-tags")
                break
    if isinstance(tags, dict):
        return [dict(v, name=v.get("name") or k) for k, v in tags.items()]
    return list(tags or [])


def _param_value(ptype: str, value: Any) -> Any:
    if ptype.startswith("date") or ptype in ("category", "id"):
        return value
    return value if isinstance(value, list) else [value]


def card_parameters(card: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The parameters a saved question takes: id, slug, name, type, target, default."""
    params = card.get("parameters") or []
    if params:
        return [{"id": p.get("id"), "slug": p.get("slug") or p.get("name"), "name": p.get("name"),
                 "type": p.get("type"), "target": p.get("target"), "default": p.get("default"),
                 "required": bool(p.get("required"))} for p in params]
    out = []
    for tag in _template_tags(card):
        kind = tag.get("type")
        if kind in ("card", "snippet"):
            continue
        ptype = {"text": "category", "number": "number/=", "date": "date/single"}.get(
            kind, tag.get("widget-type") or "category")
        target_kind = "dimension" if kind == "dimension" else "variable"
        out.append({"id": tag.get("id"), "slug": tag.get("name"), "name": tag.get("display-name") or tag.get("name"),
                    "type": ptype, "target": [target_kind, ["template-tag", tag.get("name")]],
                    "default": tag.get("default"), "required": bool(tag.get("required"))})
    return out


class Metabase:
    def __init__(self, acct: Account, client: Optional[MetabaseClient] = None, *, via: str = "tool"):
        self.acct = acct
        self.client = client or MetabaseClient(acct.url, acct.credentials(), timeout=acct.timeout,
                                               ca_file=acct.ca_file)
        self.via = via
        self._dbs: Optional[List[Dict[str, Any]]] = None
        self._collections: Optional[Dict[int, Dict[str, Any]]] = None

    # ------------------------------------------------------------------ access
    def need(self, level: str) -> None:
        if not self.acct.may(level):
            raise PolicyError(f"this agent's access to Metabase is {self.acct.access!r}; this needs {level!r} (the "
                              "access setting, which a person sets)")

    def need_switch(self, name: str) -> None:
        self.need("content")
        if not self.acct.switch(name):
            raise PolicyError(f"{_SWITCH_HELP[name]} is turned off for this agent (the {name} setting, which a "
                              "person sets)")

    def _change(self, action: str, detail: Dict[str, Any], run: Callable[[], Any]) -> Any:
        """Make one change and log it. An unclear answer is an error that says so."""
        try:
            return self._audited(action, detail, run)
        except MetabaseError as exc:
            if exc.unclear and not exc.sign_in_failed:
                raise MetabaseError(f"{exc}. The change may have been made all the same: look before trying again",
                                    exc.status) from None
            raise

    # ------------------------------------------------------------------ scope: databases
    def databases(self) -> List[Dict[str, Any]]:
        """Every database this Metabase user can see (cached for this call)."""
        if self._dbs is None:
            data = self.client.call("GET", "/api/database")
            items = data.get("data") if isinstance(data, dict) else data
            self._dbs = [d for d in items or [] if not d.get("is_audit")]
        return self._dbs

    def _db_allowed(self, db: Dict[str, Any]) -> bool:
        allowed = _lower(self.acct.databases)
        return not allowed or str(db.get("id")) in allowed or str(db.get("name", "")).lower() in allowed

    def _db_id_allowed(self, db_id: Any) -> bool:
        if not self.acct.databases:
            return True
        return any(str(d.get("id")) == str(db_id) and self._db_allowed(d) for d in self.databases())

    def database(self, ref: Any) -> Dict[str, Any]:
        ref_s = str(ref or "").strip()
        if not ref_s:
            allowed = [d for d in self.databases() if self._db_allowed(d)]
            if len(allowed) == 1:
                return allowed[0]
            raise PolicyError("database is required: " + _names(allowed))
        for db in self.databases():
            if ref_s == str(db.get("id")) or ref_s.lower() == str(db.get("name", "")).lower():
                if not self._db_allowed(db):
                    raise PolicyError(f"database {db.get('name')!r} is not one this agent may query (databases: "
                                      f"{', '.join(self.acct.databases)})")
                return db
        raise PolicyError(f"no database {ref_s!r} visible to this Metabase user: " +
                          _names([d for d in self.databases() if self._db_allowed(d)]))

    # ------------------------------------------------------------------ scope: collections
    def _all_collections(self) -> Dict[int, Dict[str, Any]]:
        if self._collections is None:
            data = self.client.call("GET", "/api/collection")
            items = data.get("data") if isinstance(data, dict) else data
            self._collections = {c["id"]: c for c in items or [] if isinstance(c.get("id"), int)}
        return self._collections

    def _allowed_collection_ids(self, names: Optional[List[str]] = None) -> Optional[set]:
        wanted = _lower(self.acct.collections if names is None else names)
        if not wanted:
            return None
        return {cid for cid, c in self._all_collections().items()
                if str(cid) in wanted or str(c.get("name", "")).lower() in wanted}

    def _collection_path(self, collection_id: Any, location: Optional[str] = None) -> List[int]:
        if collection_id in (None, "root"):
            return []
        if location is None:
            location = (self._all_collections().get(collection_id) or {}).get("location") or "/"
        ids = [int(p) for p in str(location).strip("/").split("/") if p.isdigit()]
        return ids + [int(collection_id)]

    def _collection_allowed(self, collection_id: Any, location: Optional[str] = None,
                            names: Optional[List[str]] = None) -> bool:
        allowed = self._allowed_collection_ids(names)
        if allowed is None:
            return True
        return bool(set(self._collection_path(collection_id, location)) & allowed)

    def _collection_writable(self, collection_id: Any, location: Optional[str] = None) -> bool:
        return self._collection_allowed(collection_id, location) and (
            not self.acct.write_collections
            or self._collection_allowed(collection_id, location, self.acct.write_collections))

    def _item_allowed(self, item: Dict[str, Any]) -> bool:
        return self._collection_allowed(*home_of(item))

    def _collection_name(self, collection_id: Any) -> str:
        if collection_id in (None, "root"):
            return "root"
        return str((self._all_collections().get(collection_id) or {}).get("name") or collection_id)

    def collection(self, ref: Any) -> Optional[int]:
        """The id of a collection given by id, name or path ("Sales/Reports"); None is the root collection."""
        text = str(ref if ref is not None else "").strip()
        if not text:
            raise PolicyError("collection is required")
        if text.lower() in ("root", "our analytics"):
            found: Optional[int] = None
        else:
            everything = self._all_collections()
            if text.isdigit():
                hits = [int(text)] if int(text) in everything else []
            else:
                parts = [p.strip().lower() for p in text.split("/")]
                hits = [cid for cid, c in everything.items() if str(c.get("name", "")).lower() == text.lower()]
                if not hits and len(parts) > 1:
                    hits = [cid for cid in everything
                            if [self._collection_name(i).lower() for i in self._collection_path(cid)][-len(parts):]
                            == parts]
            if not hits:
                raise PolicyError(f"no collection {text!r} visible to this Metabase user")
            if len(hits) > 1:
                raise PolicyError(f"{len(hits)} collections are called {text!r}: use an id ({', '.join(map(str, hits))})")
            found = hits[0]
        if not self._collection_allowed(found):
            raise PolicyError(f"collection {text!r} is not one this agent may use ({self._scope_note()})")
        return found

    def _scope_note(self) -> str:
        return "collections: " + ", ".join(self.acct.collections)

    def card(self, card_id: Any) -> Dict[str, Any]:
        card = self.client.call("GET", f"/api/card/{_int_id(card_id, 'question id')}")
        if card.get("archived"):
            raise PolicyError(f"question {card_id} is archived")
        if not self._item_allowed(card):
            raise PolicyError(f"question {card_id} ({card.get('name')!r}) is not in a collection this agent may "
                              f"read ({self._scope_note()})")
        if not self._db_id_allowed(card.get("database_id")):
            raise PolicyError(f"question {card_id} ({card.get('name')!r}) queries a database this agent may not "
                              f"query (databases: {', '.join(self.acct.databases)})")
        return card

    def dashboard(self, dashboard_id: Any) -> Dict[str, Any]:
        dash = self.client.call("GET", f"/api/dashboard/{_int_id(dashboard_id, 'dashboard id')}")
        if dash.get("archived"):
            raise PolicyError(f"dashboard {dashboard_id} is archived")
        if not self._item_allowed(dash):
            raise PolicyError(f"dashboard {dashboard_id} ({dash.get('name')!r}) is not in a collection this agent "
                              f"may read ({self._scope_note()})")
        return dash

    # ------------------------------------------------------------------ reads
    def list_databases(self) -> List[Dict[str, Any]]:
        return [{"id": d.get("id"), "name": d.get("name"), "engine": d.get("engine"),
                 "can_run_sql": d.get("native_permissions") == "write"}
                for d in self.databases() if self._db_allowed(d)]

    def schema(self, ref: Any, table: str = "") -> Dict[str, Any]:
        db = self.database(ref)
        meta = self.client.call("GET", f"/api/database/{db['id']}/metadata")
        tables = []
        needle = table.strip().lower()
        for t in meta.get("tables") or []:
            if t.get("visibility_type") in _HIDDEN_TABLES or not t.get("active", True):
                continue
            if needle and needle not in str(t.get("name", "")).lower() and \
                    needle not in str(t.get("display_name", "")).lower():
                continue
            columns = []
            for f in t.get("fields") or []:
                if f.get("visibility_type") in _HIDDEN_FIELDS or not f.get("active", True):
                    continue
                col: Dict[str, Any] = {"id": f.get("id"), "name": f.get("name"), "type": _type(f.get("base_type"))}
                if f.get("semantic_type"):
                    col["semantic"] = _type(f.get("semantic_type"))
                target = f.get("target") or {}
                if f.get("fk_target_field_id") and target:
                    col["references"] = f"{(target.get('table') or {}).get('name', '?')}.{target.get('name', '?')}"
                if f.get("description"):
                    col["description"] = str(f["description"])[:200]
                columns.append(col)
            entry: Dict[str, Any] = {"id": t.get("id"), "table": t.get("name"), "schema": t.get("schema"), "columns": columns}
            if t.get("description"):
                entry["description"] = str(t["description"])[:300]
            tables.append(entry)
        out: Dict[str, Any] = {"database": db.get("name"), "database_id": db.get("id"), "engine": db.get("engine"),
                               "tables": tables}
        if len(json.dumps(out, default=str)) > self.acct.max_chars:
            out["tables"] = [{"id": t["id"], "table": t["table"], "schema": t["schema"], "columns": len(t["columns"])}
                             for t in tables]
            out["note"] = "too large to show every column: ask for one table (table=…) to see its columns"
        return out

    def search(self, q: str, models: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        models = models or ["card", "dataset", "metric", "dashboard", "table"]
        data = self.client.call("GET", "/api/search", query={"q": q, "models": models})
        items = data.get("data") if isinstance(data, dict) else data
        out = []
        for item in items or []:
            model = item.get("model")
            if model == "table":
                if not self._db_id_allowed(item.get("database_id") or item.get("table_db_id")):
                    continue
            elif model in ("card", "dataset", "metric", "dashboard"):
                coll = item.get("collection") or {}
                if not self._collection_allowed(coll.get("id"), coll.get("location") if "location" in coll else None):
                    continue
                if model != "dashboard" and not self._db_id_allowed(item.get("database_id")):
                    continue
            else:
                continue
            out.append({"type": {"card": "question", "dataset": "model"}.get(model, model), "id": item.get("id"),
                        "name": item.get("name"), "description": str(item.get("description") or "")[:200] or None,
                        "collection": (item.get("collection") or {}).get("name")})
            if len(out) >= 50:
                break
        return out

    def list_collections(self) -> List[Dict[str, Any]]:
        out = []
        for cid, c in self._all_collections().items():
            if c.get("archived") or c.get("type") in _NEVER_BROWSED or not self._collection_allowed(cid):
                continue
            out.append({"id": cid, "path": "/".join(self._collection_name(i) for i in self._collection_path(cid)),
                        "description": str(c.get("description") or "")[:200] or None,
                        "can_write": bool(c.get("can_write", True)) and self.acct.may("content")
                        and self._collection_writable(cid)})
        return sorted(out, key=lambda c: c["path"].lower())

    def browse_collection(self, ref: Any) -> Dict[str, Any]:
        """What is in one collection (not in its sub-collections), or in the trash."""
        trash = str(ref).strip().lower() == "trash"
        if trash:
            cid: Any = (self.client.call("GET", "/api/collection/trash") or {}).get("id")
        else:
            cid = self.collection(ref)
        data = self.client.call("GET", f"/api/collection/{'root' if cid is None else cid}/items")
        items = data.get("data") if isinstance(data, dict) else data
        out = []
        for item in items or []:
            if item.get("model") in ("card", "dataset", "metric") and not self._db_id_allowed(item.get("database_id")):
                continue
            if item.get("model") == "collection" and not self._collection_allowed(item.get("id"), item.get("location")):
                continue
            if trash and item.get("model") != "collection" and self.acct.collections and not self._trashed_here(item):
                continue
            out.append({"type": {"card": "question", "dataset": "model"}.get(item.get("model"), item.get("model")),
                        "id": item.get("id"), "name": item.get("name"),
                        "description": str(item.get("description") or "")[:200] or None})
        result: Dict[str, Any] = {"collection": "trash" if trash else self._collection_name(cid),
                                  "items": out[:_LIST_CAP], "count": len(out)}
        if len(out) > _LIST_CAP:
            result["truncated"] = f"only the first {_LIST_CAP} are shown; use metabase_search"
        return result

    def _trashed_here(self, item: Dict[str, Any]) -> bool:
        """Whether something in the trash came from a collection this agent may use: only the item itself says."""
        kind = {"card": "card", "dataset": "card", "metric": "card", "dashboard": "dashboard"}.get(item.get("model"))
        if kind is None:
            return False
        try:
            return self._item_allowed(self.client.call("GET", f"/api/{kind}/{item['id']}") or {})
        except MetabaseError:
            return False

    def list_questions(self, name: str = "", collection: str = "") -> Dict[str, Any]:
        cards = self.client.call("GET", "/api/card", query={"f": "all"}) or []
        names = {c["id"]: c.get("name") for c in self._all_collections().values()}
        coll_filter = None
        if collection:
            wanted = collection.strip().lower()
            coll_filter = {cid for cid, c in self._all_collections().items()
                           if str(cid) == wanted or str(c.get("name", "")).lower() == wanted}
            if not coll_filter:
                raise PolicyError(f"no collection {collection!r} visible to this Metabase user")
        out = []
        for c in cards:
            if c.get("archived") or not self._item_allowed(c) or not self._db_id_allowed(c.get("database_id")):
                continue
            if name and name.lower() not in str(c.get("name", "")).lower():
                continue
            if coll_filter is not None and not set(self._collection_path(c.get("collection_id"))) & coll_filter:
                continue
            out.append({"id": c.get("id"), "name": c.get("name"),
                        "description": str(c.get("description") or "")[:200] or None,
                        "collection": names.get(c.get("collection_id"), "root" if not c.get("collection_id") else None),
                        "kind": "sql" if native_sql(c) is not None else "query builder",
                        "type": c.get("type") or "question", "database_id": c.get("database_id")})
        result: Dict[str, Any] = {"questions": out[:_LIST_CAP], "count": len(out)}
        if len(out) > _LIST_CAP:
            result["truncated"] = f"only the first {_LIST_CAP} are shown; narrow it with name or collection"
        return result

    def get_question(self, card_id: Any) -> Dict[str, Any]:
        card = self.card(card_id)
        sql = native_sql(card)
        out: Dict[str, Any] = {
            "id": card.get("id"), "name": card.get("name"), "description": card.get("description"),
            "type": card.get("type") or "question", "display": card.get("display"),
            "collection": (card.get("collection") or {}).get("name") or "root",
            "database_id": card.get("database_id"), "kind": "sql" if sql is not None else "query builder",
            "parameters": [{"name": p["slug"], "label": p["name"], "type": p["type"], "default": p["default"],
                            "required": p["required"]} for p in card_parameters(card)],
            "columns": [{"name": m.get("name"), "type": _type(m.get("base_type"))}
                        for m in card.get("result_metadata") or []],
            "url": f"{self.acct.url}/question/{card.get('id')}",
        }
        if sql is not None:
            out["sql"] = sql
        else:
            out["query"] = card.get("dataset_query")
        return out

    def get_dashboard(self, dashboard_id: Any) -> Dict[str, Any]:
        dash = self.dashboard(dashboard_id)
        tabs = {t.get("id"): t.get("name") for t in dash.get("tabs") or []}
        filters = {p.get("id"): p.get("slug") for p in dash.get("parameters") or []}
        cards, other = [], []
        for dc in dash.get("dashcards") or dash.get("ordered_cards") or []:
            card = dc.get("card") or {}
            place = {"tab": tabs.get(dc.get("dashboard_tab_id")), "row": dc.get("row"), "col": dc.get("col"),
                     "width": dc.get("size_x"), "height": dc.get("size_y")}
            settings = dc.get("visualization_settings") or {}
            if not dc.get("card_id"):  # text, heading, link… cards
                kind = (settings.get("virtual_card") or {}).get("display") or ("action" if dc.get("action_id") else "?")
                other.append({"dashcard_id": dc.get("id"), "kind": kind,
                              "text": str(settings.get("text") or "")[:300] or None, **place})
                continue
            wired = {str(filters.get(m.get("parameter_id"))): _target_name(m.get("target"))
                     for m in dc.get("parameter_mappings") or [] if m.get("parameter_id") in filters}
            cards.append({"dashcard_id": dc.get("id"), "question_id": dc.get("card_id"),
                          "name": settings.get("card.title") or card.get("name"),
                          "display": card.get("display"), **place, **({"filters": wired} if wired else {})})
        return {"id": dash.get("id"), "name": dash.get("name"), "description": dash.get("description"),
                "collection": (dash.get("collection") or {}).get("name") or "root",
                "parameters": [{"name": p.get("slug"), "label": p.get("name"), "type": p.get("type"),
                                "default": p.get("default")} for p in dash.get("parameters") or []],
                "tabs": [t for t in tabs.values()], "cards": cards, "other_cards": other,
                "url": f"{self.acct.url}/dashboard/{dash.get('id')}"}

    # ------------------------------------------------------------------ queries
    def _guard(self, sql: str, what: str, *, saved: bool = False) -> str:
        try:
            return sqlguard.check(sql, saved=saved)
        except sqlguard.UnsafeSQL as exc:
            raise PolicyError(f"{what}: {exc}") from None

    def run_sql(self, ref: Any, sql: str, max_rows: Optional[int] = None) -> Dict[str, Any]:
        if not self.acct.allow_sql:
            raise PolicyError("running your own SQL is turned off for this agent (the allow_sql setting); use "
                              "saved questions")
        db = self.database(ref)
        text = self._guard(sql, "refused")
        body = {"database": db["id"], "type": "native", "native": {"query": text}}
        data = self._audited("sql", {"database": db.get("name"), "sql": text[:2000]},
                             lambda: self.client.call("POST", "/api/dataset", body=body))
        return self._result(data, max_rows)

    def _card_params(self, card: Dict[str, Any], values: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        values = dict(values or {})
        params = card_parameters(card)
        out = []
        for p in params:
            key = next((k for k in values if str(k).lower() in
                        (str(p["slug"]).lower(), str(p["name"]).lower())), None)
            if key is None:
                continue
            out.append({"id": p["id"], "type": p["type"], "target": p["target"],
                        "value": _param_value(str(p["type"] or ""), values.pop(key))})
        if values:
            raise PolicyError(f"unknown parameter(s) {', '.join(map(str, values))}; this question takes: "
                              + (", ".join(str(p["slug"]) for p in params) or "none"))
        return out

    def _check_card_sql(self, card: Dict[str, Any], depth: int = 0) -> None:
        """A saved question may run only if its SQL reads, and so does everything it pulls in: other saved
        questions (``{{#123}}`` tags, or a query-builder question built on one) and SQL snippets."""
        self._check_reads(card.get("dataset_query"), f"question {card.get('id')} ({card.get('name')!r})",
                          "is not a reading query, so it is not run", depth)

    def _check_reads(self, query: Any, label: str, refused: str, depth: int = 0) -> None:
        if depth > 5:
            raise PolicyError(f"{label} refers to saved questions too many levels deep to check")
        cards: List[Any] = []
        snippets: Dict[str, Any] = {}
        for sql in native_parts(query):
            self._guard(sql, f"{label} {refused}", saved=True)
            for what, rest in _REF_RE.findall(str(sql)):  # a reference counts with or without its template tag
                if what.startswith("#"):
                    cards.append(what[1:])
                else:
                    snippets.setdefault(rest.strip().lower(), None)
        for tag in _all_tags(query):
            if tag.get("type") == "card" and tag.get("card-id") is not None:
                cards.append(tag["card-id"])
            elif tag.get("type") == "snippet":
                name = str(tag.get("snippet-name") or tag.get("name") or "")
                snippets[re.sub(r"^snippet:\s*", "", name, flags=re.IGNORECASE).strip().lower()] = tag.get("snippet-id")
        for ref in sorted({str(c) for c in cards}):
            try:
                self._check_card_sql(self.card(ref), depth + 1)
            except PolicyError as exc:
                raise PolicyError(f"{label} uses another saved question that is not allowed: {exc}") from None
        for name, snippet_id in snippets.items():
            self._check_snippet(label, name, snippet_id)
        for ref in _source_cards(query):
            try:
                self._check_card_sql(self.card(ref), depth + 1)
            except PolicyError as exc:
                raise PolicyError(f"{label} is built on another saved question that is not allowed: {exc}") from None

    def _check_snippet(self, label: str, name: str, snippet_id: Any) -> None:
        if snippet_id is None:
            found = [s for s in self.client.call("GET", "/api/native-query-snippet") or []
                     if str(s.get("name", "")).strip().lower() == name]
            if not found:
                raise PolicyError(f"{label} uses the SQL snippet {name!r}, which this Metabase user cannot see")
            snippet = found[0]
        else:
            snippet = self.client.call("GET", f"/api/native-query-snippet/{_int_id(snippet_id, 'snippet')}") or {}
        try:
            sqlguard.check_fragment(str(snippet.get("content") or ""))
        except sqlguard.UnsafeSQL as exc:
            raise PolicyError(f"{label} uses the SQL snippet {name!r}, which is not read-only: {exc}") from None
        if _REF_RE.search(str(snippet.get("content") or "")):
            raise PolicyError(f"{label} uses the SQL snippet {name!r}, which pulls in other content and cannot be "
                              "checked")

    # ------------------------------------------------------------------ the agent's own query-builder queries
    def own_query(self, query: Any, database: Any = None, what: str = "the query") -> Dict[str, Any]:
        """A query the agent wrote, complete and checked: its database, its SQL and all it is built on."""
        if not self.acct.allow_sql:
            raise PolicyError("queries of your own are turned off for this agent (the allow_sql setting); use "
                              "existing questions")
        if not isinstance(query, dict) or not query:
            raise PolicyError("query must be a query object, e.g. {\"source-table\": 12, \"aggregation\": [[\"count\"]]}")
        if "stages" in query:
            query = {"lib/type": "mbql/query", **query}
        elif query.get("type") not in ("query", "native"):
            query = {"type": "query", "query": {k: v for k, v in query.items() if k != "database"},
                     **({"database": query["database"]} if query.get("database") else {})}
        virtual = query.get("database") in (None, -1337)
        if virtual and not database:
            sources = _source_cards(query)
            if sources:
                database = self.card(sources[0]).get("database_id")
        query = dict(query, database=self.database(database if virtual or database else query["database"])["id"])
        self._check_reads(query, what, "is not a reading query, so it is refused")
        return query

    def run_query(self, query: Any, database: Any = None, max_rows: Optional[int] = None) -> Dict[str, Any]:
        body = self.own_query(query, database)
        data = self._audited("query", {"database_id": body["database"], "query": json.dumps(query)[:2000]},
                             lambda: self.client.call("POST", "/api/dataset", body=body))
        return self._result(data, max_rows)

    def run_question(self, card_id: Any, parameters: Optional[Dict[str, Any]] = None,
                     max_rows: Optional[int] = None) -> Dict[str, Any]:
        card = self.card(card_id)
        self._check_card_sql(card)
        params = self._card_params(card, parameters)
        data = self._audited("question", {"question": card.get("id"), "name": card.get("name")},
                             lambda: self.client.call("POST", f"/api/card/{card['id']}/query",
                                                      body={"parameters": params}))
        return {"question": card.get("name"), **self._result(data, max_rows)}

    def run_dashboard(self, dashboard_id: Any, parameters: Optional[Dict[str, Any]] = None,
                      question_ids: Optional[List[Any]] = None, max_rows: Optional[int] = None) -> Dict[str, Any]:
        dash = self.dashboard(dashboard_id)
        values = dict(parameters or {})
        dparams = dash.get("parameters") or []
        chosen = []
        for p in dparams:
            key = next((k for k in values if str(k).lower() in
                        (str(p.get("slug", "")).lower(), str(p.get("name", "")).lower())), None)
            if key is not None:
                chosen.append((p, values.pop(key)))
        if values:
            raise PolicyError(f"unknown dashboard filter(s) {', '.join(map(str, values))}; it has: "
                              + (", ".join(str(p.get("slug")) for p in dparams) or "none"))
        wanted = {str(q) for q in question_ids or []}
        rows = min(max_rows or self.acct.max_rows, 20)
        results, skipped = [], []
        dashcards = [dc for dc in dash.get("dashcards") or dash.get("ordered_cards") or [] if dc.get("card_id")]
        for dc in dashcards:
            if wanted and str(dc.get("card_id")) not in wanted:
                continue
            if len(results) >= _DASHBOARD_CARDS:
                skipped.append({"question_id": dc.get("card_id"), "reason": f"only {_DASHBOARD_CARDS} cards per call"})
                continue
            try:
                card = self.card(dc["card_id"])
                self._check_card_sql(card)
            except (PolicyError, MetabaseError) as exc:
                skipped.append({"question_id": dc.get("card_id"), "reason": str(exc)})
                continue
            mappings = {m.get("parameter_id"): m for m in dc.get("parameter_mappings") or []}
            params = [{"id": p.get("id"), "type": p.get("type"), "target": mappings[p.get("id")].get("target"),
                       "value": _param_value(str(p.get("type") or ""), v)}
                      for p, v in chosen if p.get("id") in mappings]
            path = f"/api/dashboard/{dash['id']}/dashcard/{dc['id']}/card/{dc['card_id']}/query"
            try:
                data = self._audited("dashboard", {"dashboard": dash.get("id"), "question": dc.get("card_id")},
                                     lambda: self.client.call("POST", path, body={"parameters": params}))
                results.append({"question_id": dc.get("card_id"), "name": card.get("name"),
                                **self._result(data, rows, budget=self.acct.max_chars // max(1, len(dashcards)))})
            except MetabaseError as exc:
                results.append({"question_id": dc.get("card_id"), "name": card.get("name"), "error": str(exc)})
        out: Dict[str, Any] = {"dashboard": dash.get("name"), "cards": results}
        if skipped:
            out["skipped"] = skipped
        return out

    def _result(self, data: Dict[str, Any], max_rows: Optional[int], budget: Optional[int] = None) -> Dict[str, Any]:
        d = (data or {}).get("data") or {}
        cols = [{"name": c.get("name"), "type": _type(c.get("base_type"))} for c in d.get("cols") or []]
        rows = [[_cell(v) for v in row] for row in d.get("rows") or []]
        total = int((data or {}).get("row_count") or len(rows))
        limit = max(1, min(int(max_rows or self.acct.max_rows), self.acct.max_rows))
        shown = rows[:limit]
        budget = budget or self.acct.max_chars
        while shown and len(json.dumps(shown, default=str)) > budget:
            shown = shown[: max(1, len(shown) // 2)] if len(shown) > 1 else []
        out: Dict[str, Any] = {"columns": cols, "rows": shown, "row_count": total, "shown": len(shown)}
        notes = []
        if len(shown) < total:
            notes.append(f"showing {len(shown)} of {total} rows; aggregate in SQL, or export everything with "
                         "`hermes metabase sql … --out FILE`")
        if total >= METABASE_ROW_LIMIT:
            notes.append(f"Metabase stops at {METABASE_ROW_LIMIT} rows here, so there may be more")
        if notes:
            out["note"] = "; ".join(notes)
        return out

    # ------------------------------------------------------------------ exports (CLI)
    def export_sql(self, ref: Any, sql: str, path: Path, fmt: str = "csv") -> Dict[str, Any]:
        if not self.acct.allow_sql:
            raise PolicyError("running your own SQL is turned off for this agent (the allow_sql setting)")
        db = self.database(ref)
        text = self._guard(sql, "refused")
        query = json.dumps({"database": db["id"], "type": "native", "native": {"query": text}})
        raw = self._audited("export", {"database": db.get("name"), "sql": text[:2000], "file": str(path)},
                            lambda: self.client.call("POST", f"/api/dataset/{fmt}", form={"query": query}, raw=True))
        return self._write_export(raw, path, fmt)

    def export_question(self, card_id: Any, parameters: Optional[Dict[str, Any]], path: Path,
                        fmt: str = "csv") -> Dict[str, Any]:
        card = self.card(card_id)
        self._check_card_sql(card)
        params = json.dumps(self._card_params(card, parameters))
        raw = self._audited("export", {"question": card.get("id"), "file": str(path)},
                            lambda: self.client.call("POST", f"/api/card/{card['id']}/query/{fmt}",
                                                     form={"parameters": params}, raw=True))
        return self._write_export(raw, path, fmt)

    def _write_export(self, raw: bytes, path: Path, fmt: str) -> Dict[str, Any]:
        cap = self.acct.export_rows
        text = raw.decode("utf-8", "replace")
        if text.lstrip().startswith("{") and '"status"' in text[:2000] and '"failed"' in text[:2000]:
            raise MetabaseError(str(json.loads(text).get("error") or "the export failed"), query_error=True)
        path = path.expanduser()
        if fmt == "json":
            rows = json.loads(text)
            total = len(rows)
            path.write_text(json.dumps(rows[:cap], ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        else:
            reader = csv.reader(io.StringIO(text))
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\n")
            total = -1
            for total, row in enumerate(reader):
                if total <= cap:
                    writer.writerow(row)
            path.write_text(buf.getvalue(), encoding="utf-8")
        out: Dict[str, Any] = {"file": str(path), "rows": max(0, min(total, cap)), "format": fmt}
        if total > cap:
            out["note"] = f"cut to {cap} of {total} rows (the export_rows setting)"
        return out

    # ------------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        acct = self.acct
        out: Dict[str, Any] = {"server": acct.url, "profile": acct.profile,
                               "settings": "plugins.entries.metabase.settings in this profile's config.yaml",
                               "signs_in_with": "API key" if self.client.uses_api_key else f"password of "
                                                                                           f"{acct.username}"}
        warnings: List[str] = []
        props = self.client.call("GET", "/api/session/properties") or {}
        out["version"] = (props.get("version") or {}).get("tag")
        me = self.client.call("GET", "/api/user/current") or {}
        out["user"] = me.get("common_name") if self.client.uses_api_key else me.get("email")
        if me.get("is_superuser"):
            warnings.append(
                "this Metabase user is an admin: Metabase itself refuses it nothing, so only this plugin's settings "
                "limit the agent." + ("" if acct.access == "admin" else " Use an API key in a group (or a user) with "
                                      "only what the agent needs."))
        elif acct.access == "admin":
            warnings.append("access is admin, but this Metabase user is not an admin: most admin tools will be refused")
        if acct.get("access") and acct.get("access").lower() != acct.access:
            warnings.append(f"the access setting {acct.values.get('access')!r} is not read, content or admin: "
                            "treated as read")
        visible = self.databases()
        allowed = [d for d in visible if self._db_allowed(d)]
        out["databases"] = [{"name": d.get("name"), "can_run_sql": d.get("native_permissions") == "write"}
                            for d in allowed]
        missing = sorted(_lower(acct.databases) - {str(d.get("id")) for d in visible}
                         - {str(d.get("name", "")).lower() for d in visible})
        if missing:
            warnings.append(f"database(s) {', '.join(missing)} are not visible to this Metabase user")
        if acct.allow_sql and allowed and not any(d.get("native_permissions") == "write" for d in allowed):
            warnings.append("allow_sql is on, but this Metabase user may not run SQL on any allowed database")
        if acct.collections:
            found = self._allowed_collection_ids() or set()
            names = {str(self._all_collections()[c].get("name", "")).lower() for c in found} | {str(c) for c in found}
            unknown = sorted(_lower(acct.collections) - names)
            if unknown:
                warnings.append(f"collection(s) {', '.join(unknown)} are not visible to this Metabase user")
        if acct.write_collections:
            seen = self._all_collections()
            unknown = sorted(_lower(acct.write_collections) - {str(i) for i in seen}
                             - {str(c.get("name", "")).lower() for c in seen.values()})
            if unknown:
                warnings.append(f"writable collection(s) {', '.join(unknown)} are not visible to this Metabase user")
        out["collections"] = acct.collections or "all its user can see"
        out["access"] = acct.access
        if acct.may("content"):
            out["writable_collections"] = acct.write_collections or out["collections"]
            for name in ("allow_sharing", "allow_data_changes", "allow_delete"):
                out[name] = acct.switch(name)
        out["own_sql"] = acct.allow_sql
        if not self.client.uses_api_key:
            warnings.append("signing in with a password opens a new Metabase session for each Hermes process; "
                            "an API key (Metabase 0.49+) is simpler and can be revoked on its own")
        if env_scrub.covered() is False:
            warnings.append(f"the credential is not hidden from the agent's shell ({env_scrub.reason()}): "
                            "commands the agent runs may see it")
        out["audit_log"] = str(acct.audit_path) if acct.audit_path else "off"
        if warnings:
            out["warnings"] = warnings
        return out

    # ------------------------------------------------------------------ audit
    def _audited(self, action: str, detail: Dict[str, Any], run) -> Any:
        entry: Dict[str, Any] = {"ts": _now(), "action": action, "via": self.via, **detail, "by": requester()}
        try:
            data = run()
        except Exception as exc:
            entry["result"] = "failed"
            entry["error"] = str(exc)[:300]
            self._audit(entry)
            raise
        entry["result"] = "ok"
        if isinstance(data, dict):
            entry["rows"] = data.get("row_count")
        self._audit(entry)
        return data

    def _audit(self, entry: Dict[str, Any]) -> None:
        path = self.acct.audit_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass  # auditing must never break the query it records


def home_of(item: Dict[str, Any]) -> Tuple[Any, Optional[str]]:
    """The collection a question or dashboard belongs to (id, location). In the trash, ``collection_id`` is the
    trash, while ``collection`` is still where it came from and goes back to."""
    coll = item.get("collection") or {}
    if item.get("archived"):
        return coll.get("id"), coll.get("location")
    return item.get("collection_id", coll.get("id")), coll.get("location")


def _source_cards(query: Any) -> List[int]:
    """Saved questions a query-builder query is built on or joins (``card__123``, ``source-card``)."""
    found: List[int] = []
    for node in walk(query):
        if isinstance(node, dict):
            found += [v for k, v in node.items() if k in ("source-card", "source_card") and isinstance(v, int)]
        elif node[:1] == ["metric"]:  # a saved metric used in an aggregation: ["metric", {…}, 12]
            found += [v for v in node[1:] if isinstance(v, int) and not isinstance(v, bool)]
        values = node.values() if isinstance(node, dict) else node
        found += [int(v[6:]) for v in values if isinstance(v, str) and v.startswith("card__") and v[6:].isdigit()]
    return sorted(set(found))


def _target_name(target: Any) -> str:
    """What a dashboard filter is connected to on a card, in short: a SQL variable or a field id."""
    try:
        ref = target[1]
        if ref[0] == "template-tag":
            return str(ref[1])
        return "field " + str(next((v for v in ref[1:] if isinstance(v, (int, str))), "?"))
    except (TypeError, IndexError, KeyError):
        return "?"


def _cell(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _CELL_CHARS:
        return value[:_CELL_CHARS] + "…"
    return value


def _int_id(value: Any, what: str) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise PolicyError(f"{what} must be a number, got {value!r}") from None


def _names(dbs: List[Dict[str, Any]]) -> str:
    return "databases: " + (", ".join(f"{d.get('name')} (id {d.get('id')})" for d in dbs) or "none")


__all__ = ["Metabase", "walk", "native_parts", "PolicyError", "ConfigError", "MetabaseError", "requester", "native_sql", "card_parameters",
           "KEY_ENV", "PASSWORD_ENV"]
