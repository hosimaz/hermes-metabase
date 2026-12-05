"""Metabase operations with the plugin's rules. Shared by the agent tools and ``hermes metabase``.

* **Scope.** Metabase's own permissions come first (use an API key in a group,
  or a user, with only the access the agent needs). On top of them, ``databases``
  limits which databases the agent may query and see the schema of, and
  ``collections`` which saved questions and dashboards it may read and run
  (sub-collections included). A saved question is also refused when it queries a
  database outside ``databases``.
* **Read only.** Every SQL the agent sends, and the SQL of every saved native
  question it runs, must pass ``sqlguard.check`` (Metabase itself runs writes).
  ``allow_sql`` turns ad-hoc SQL off entirely.
* **Hidden stays hidden.** Tables and columns a Metabase admin marked hidden,
  technical or sensitive are left out of schemas.
* **Bounded.** Results are cut to ``max_rows`` rows and ``max_chars``
  characters, with the true row count; Metabase itself stops at 2,000 rows.
* **Audit.** Every query, question and dashboard run and every export is logged
  (JSON lines, in the profile's plugin-data folder) with the profile and session.
"""
from __future__ import annotations

import contextvars
import csv
import datetime as _dt
import io
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import env_scrub, sqlguard
from .account import KEY_ENV, PASSWORD_ENV, Account, ConfigError, profile_name
from .client import MetabaseClient, MetabaseError

METABASE_ROW_LIMIT = 2000
_HIDDEN_TABLES = ("hidden", "technical", "cruft")
_HIDDEN_FIELDS = ("sensitive", "retired")
_CELL_CHARS = 500
_DASHBOARD_CARDS = 10
_LIST_CAP = 200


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

    def _allowed_collection_ids(self) -> Optional[set]:
        wanted = _lower(self.acct.collections)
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

    def _collection_allowed(self, collection_id: Any, location: Optional[str] = None) -> bool:
        allowed = self._allowed_collection_ids()
        if allowed is None:
            return True
        return bool(set(self._collection_path(collection_id, location)) & allowed)

    def _item_allowed(self, item: Dict[str, Any]) -> bool:
        coll = item.get("collection") or {}
        return self._collection_allowed(item.get("collection_id", coll.get("id")), coll.get("location"))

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
                col: Dict[str, Any] = {"name": f.get("name"), "type": _type(f.get("base_type"))}
                if f.get("semantic_type"):
                    col["semantic"] = _type(f.get("semantic_type"))
                target = f.get("target") or {}
                if f.get("fk_target_field_id") and target:
                    col["references"] = f"{(target.get('table') or {}).get('name', '?')}.{target.get('name', '?')}"
                if f.get("description"):
                    col["description"] = str(f["description"])[:200]
                columns.append(col)
            entry: Dict[str, Any] = {"table": t.get("name"), "schema": t.get("schema"), "columns": columns}
            if t.get("description"):
                entry["description"] = str(t["description"])[:300]
            tables.append(entry)
        out: Dict[str, Any] = {"database": db.get("name"), "database_id": db.get("id"), "engine": db.get("engine"),
                               "tables": tables}
        if len(json.dumps(out, default=str)) > self.acct.max_chars:
            out["tables"] = [{"table": t["table"], "schema": t["schema"], "columns": len(t["columns"])}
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
        cards = []
        for dc in dash.get("dashcards") or dash.get("ordered_cards") or []:
            card = dc.get("card") or {}
            if not dc.get("card_id"):
                continue  # text and heading cards
            cards.append({"dashcard_id": dc.get("id"), "question_id": dc.get("card_id"), "name": card.get("name"),
                          "display": card.get("display"), "tab": tabs.get(dc.get("dashboard_tab_id"))})
        return {"id": dash.get("id"), "name": dash.get("name"), "description": dash.get("description"),
                "collection": (dash.get("collection") or {}).get("name") or "root",
                "parameters": [{"name": p.get("slug"), "label": p.get("name"), "type": p.get("type"),
                                "default": p.get("default")} for p in dash.get("parameters") or []],
                "cards": cards, "url": f"{self.acct.url}/dashboard/{dash.get('id')}"}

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
        label = f"question {card.get('id')} ({card.get('name')!r})"
        if depth > 5:
            raise PolicyError(f"{label} refers to saved questions too many levels deep to check")
        sql = native_sql(card)
        if sql is not None:
            self._guard(sql, f"{label} is not a reading query, so it is not run", saved=True)
        for tag in _template_tags(card):
            if tag.get("type") == "card" and tag.get("card-id") is not None:
                try:
                    self._check_card_sql(self.card(tag["card-id"]), depth + 1)
                except PolicyError as exc:
                    raise PolicyError(f"{label} uses another saved question that is not allowed: {exc}") from None
            elif tag.get("type") == "snippet" and tag.get("snippet-id") is not None:
                snippet = self.client.call("GET", f"/api/native-query-snippet/{_int_id(tag['snippet-id'], 'snippet')}")
                try:
                    sqlguard.check_fragment(str((snippet or {}).get("content") or ""))
                except sqlguard.UnsafeSQL as exc:
                    raise PolicyError(f"{label} uses the SQL snippet {tag.get('snippet-name') or tag.get('name')!r}, "
                                      f"which is not read-only: {exc}") from None
        for ref in _source_cards(card.get("dataset_query")):
            try:
                self._check_card_sql(self.card(ref), depth + 1)
            except PolicyError as exc:
                raise PolicyError(f"{label} is built on another saved question that is not allowed: {exc}") from None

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
            warnings.append("this Metabase user is an admin: it can see every database and collection and change "
                            "settings. Use an API key in a group (or a user) with only what the agent needs.")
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
        out["collections"] = acct.collections or "all its user can see"
        out["own_sql"] = acct.allow_sql
        if not self.client.uses_api_key:
            warnings.append("signing in with a password opens a new Metabase session for each Hermes process; "
                            "an API key (Metabase 0.49+) is simpler and can be revoked on its own")
        if env_scrub.covered() is False:
            warnings.append("the credential could not be hidden from the agent's shell in this Hermes version or "
                            "isolation mode: commands the agent runs may see it")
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


def _source_cards(query: Any) -> List[int]:
    """Saved questions a query-builder query is built on or joins (``card__123``, ``source-card``)."""
    found: List[int] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("source-card", "source_card") and isinstance(value, int):
                    found.append(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str) and node.startswith("card__") and node[6:].isdigit():
            found.append(int(node[6:]))

    walk(query)
    return sorted(set(found))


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


__all__ = ["Metabase", "PolicyError", "ConfigError", "MetabaseError", "requester", "native_sql", "card_parameters",
           "KEY_ENV", "PASSWORD_ENV"]
