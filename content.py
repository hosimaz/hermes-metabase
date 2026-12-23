"""Creating and changing Metabase content: questions, models, metrics, dashboards, collections; the trash.

Needs the ``access`` setting at ``content`` or ``admin``. On top of the rules in ``ops``:

* **Where.** Things are created in, changed in, and moved between collections the
  agent may write (``write_collections``, else ``collections``) only.
* **What is saved can be run.** Saving a question does not run its SQL, but
  anyone can afterwards, so a saved query passes the same checks as one the agent
  runs: allowed database, reading statement, everything it refers to included.
* **Nothing is dropped by accident.** Metabase replaces a dashboard's whole list
  of cards, tabs and filters on save. A dashboard is therefore changed by
  operations ("add this card", "move that one") applied to the list just read.
* **The trash is the way out.** Permanent deletion has its own switch
  (``allow_delete``) and only takes what is already in the trash.
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from . import ops
from .client import MetabaseError
from .ops import PolicyError, _int_id, _template_tags, card_parameters, home_of, native_sql

GRID = 24
CARD_TYPES = ("question", "model", "metric")
_PATHS = {"question": "card", "dashboard": "dashboard", "collection": "collection"}
_SIZES = {"scalar": (6, 3), "smartscalar": (6, 3), "gauge": (8, 5), "progress": (8, 3), "table": (12, 7),
          "pivot": (12, 7)}
_DASHCARD_KEYS = ("id", "card_id", "action_id", "row", "col", "size_x", "size_y", "dashboard_tab_id",
                  "parameter_mappings", "visualization_settings", "inline_parameters")
_VARIABLE_TYPES = ("text", "number", "date", "boolean", "dimension")
_VARIABLE_RE = re.compile(r"\{\{\s*([^}]*?)\s*\}\}")
_FILTER_TYPES = ("string/=", "string/!=", "string/contains", "string/does-not-contain", "string/starts-with",
                 "string/ends-with", "number/=", "number/!=", "number/between", "number/>=", "number/<=",
                 "boolean/=", "date/single", "date/range", "date/relative", "date/month-year", "date/quarter-year",
                 "date/all-options", "temporal-unit", "category", "id")


class Metabase(ops.Metabase):
    # ------------------------------------------------------------------ where
    def writable(self, collection_id: Any, what: str, location: Optional[str] = None) -> None:
        if not self._collection_writable(collection_id, location):
            allowed = self.acct.write_collections or self.acct.collections
            raise PolicyError(f"{what} is in collection {self._collection_name(collection_id)!r}, which this agent may "
                              f"not change (writable collections: {', '.join(allowed)})")

    def target_collection(self, ref: Any) -> Optional[int]:
        """The collection new content goes to: the one named, or the only one the agent may write."""
        if ref in (None, ""):
            names = self.acct.write_collections or self.acct.collections
            ids = self._allowed_collection_ids(names) if names else None
            if not ids or len(ids) != 1:
                raise PolicyError("collection is required: a name, a path or an id (metabase_list_collections), or "
                                  "'root' for the top level")
            ref = next(iter(ids))
        cid = self.collection(ref)
        self.writable(cid, "that")
        return cid

    def item(self, kind: str, item_id: Any, *, archived: Optional[bool] = False) -> Dict[str, Any]:
        """A question, dashboard or collection the agent may change. ``archived``: must (not) be in the trash."""
        if kind not in _PATHS:
            raise PolicyError(f"type must be one of {', '.join(_PATHS)}")
        number = _int_id(item_id, f"{kind} id")
        item = self.client.call("GET", f"/api/{_PATHS[kind]}/{number}") or {}
        label = f"{kind} {number} ({item.get('name')!r})"
        if kind == "collection":
            home, location = number, item.get("location")
            if number in (self._allowed_collection_ids(self.acct.write_collections) or set()) | (
                    self._allowed_collection_ids() or set()):
                raise PolicyError(f"{label} is one of the collections this agent's settings name, so it is not changed")
            if item.get("personal_owner_id"):
                raise PolicyError(f"{label} is a person's own collection")
        else:
            home, location = home_of(item)
        if not self._collection_allowed(home, location):
            raise PolicyError(f"{label} is not in a collection this agent may use ({self._scope_note()})")
        if kind == "question" and not self._db_id_allowed(item.get("database_id")):
            raise PolicyError(f"{label} queries a database this agent may not query")
        self.writable(home, label, location)
        if archived is not None and bool(item.get("archived")) != archived:
            raise PolicyError(f"{label} is {'in' if item.get('archived') else 'not in'} the trash")
        return item

    def _no_duplicate(self, model: str, name: str, cid: Optional[int]) -> None:
        models = {"question": ["card"], "model": ["dataset"], "metric": ["metric"]}.get(model, [model])
        data = self.client.call("GET", f"/api/collection/{'root' if cid is None else cid}/items",
                                query={"models": models})
        for item in (data.get("data") if isinstance(data, dict) else data) or []:
            if str(item.get("name", "")).strip().lower() == name.strip().lower():
                raise PolicyError(f"a {model} called {name!r} is already there (id {item.get('id')}): change that one, "
                                  "use another name, or pass allow_duplicate")

    # ------------------------------------------------------------------ questions, models, metrics
    def save_question(self, card_id: Any = None, *, name: Optional[str] = None, description: Optional[str] = None,
                      collection: Any = None, card_type: Optional[str] = None, database: Any = None,
                      sql: Optional[str] = None, query: Any = None, variables: Any = None,
                      display: Optional[str] = None, settings: Any = None,
                      allow_duplicate: bool = False) -> Dict[str, Any]:
        self.need("content")
        if card_type and card_type not in CARD_TYPES:
            raise PolicyError(f"type must be one of {', '.join(CARD_TYPES)}")
        if sql and query:
            raise PolicyError("give either sql or query, not both")
        _want(settings, dict, "visualization_settings")
        old = self.item("question", card_id) if card_id not in (None, "") else None
        body: Dict[str, Any] = {}
        if name:
            body["name"] = name
        if description is not None:
            body["description"] = description or None
        if card_type:
            body["type"] = card_type
        if display:
            body["display"] = display
        if sql:
            body["dataset_query"] = self.native_query(sql, database if database or not old else old.get("database_id"),
                                                      variables, old)
        elif query:
            body["dataset_query"] = self.own_query(query, database)
        elif variables and old and native_sql(old) is not None:
            body["dataset_query"] = self.native_query(native_sql(old) or "", old.get("database_id"), variables, old)
        elif variables or database:
            raise PolicyError("variables and database go with sql or query")
        if "dataset_query" in body and native_sql(body) is not None:
            body["parameters"] = [{k: v for k, v in p.items() if v is not None}
                                  for p in card_parameters({"dataset_query": body["dataset_query"]})]
        if old is None:
            if not name or "dataset_query" not in body:
                raise PolicyError("a new question needs a name, and sql or query")
            body["collection_id"] = self.target_collection(collection)
            body.setdefault("type", "question")
            body.setdefault("display", "scalar" if card_type == "metric" else "table")
            body["visualization_settings"] = settings or {}
            if not allow_duplicate:
                self._no_duplicate(body["type"], name, body["collection_id"])
            card = self._change("create question", _detail(body),
                                lambda: self.client.call("POST", "/api/card", body=body))
            return {"created": True, **self._card_summary(card)}
        if settings:
            body["visualization_settings"] = {**(old.get("visualization_settings") or {}), **settings}
        if collection not in (None, ""):
            body["collection_id"] = self.target_collection(collection)
        if not body:
            raise PolicyError("nothing to change")
        card = self._change("change question", {"question": old["id"], **_detail(body)},
                            lambda: self.client.call("PUT", f"/api/card/{old['id']}", body=body))
        return {"changed": sorted(body), **self._card_summary(card or {**old, **body})}

    def _card_summary(self, card: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": card.get("id"), "name": card.get("name"), "type": card.get("type") or "question",
                "display": card.get("display"), "collection": self._collection_name(card.get("collection_id")),
                "columns": [m.get("name") for m in card.get("result_metadata") or []],
                "url": f"{self.acct.url}/question/{card.get('id')}"}

    def native_query(self, sql: str, database: Any, variables: Any = None,
                     old: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """A native query with the template tags its ``{{…}}`` need, checked."""
        _want(variables, dict, "variables")
        known = {t.get("name"): t for t in _template_tags(old or {})}
        given = {str(k): (v if isinstance(v, dict) else {"default": v}) for k, v in (variables or {}).items()}
        tags: Dict[str, Any] = {}
        for name in dict.fromkeys(_VARIABLE_RE.findall(sql)):
            before = known.get(name) or {}
            tag: Dict[str, Any] = {"id": before.get("id") or str(uuid.uuid4()), "name": name,
                                   "display-name": before.get("display-name") or name.replace("_", " ").title()}
            reference = re.match(r"#(\d+)", name)
            if reference:
                tags[name] = {**tag, "type": "card", "card-id": int(reference.group(1))}
                continue
            if name.lower().startswith("snippet:"):
                tags[name] = {**tag, "type": "snippet", **self._snippet_tag(name)}
                continue
            tags[name] = {**before, **tag, **_variable(name, given.pop(name, None), before)}
        if given:
            raise PolicyError(f"variable(s) {', '.join(given)} are not in the SQL; it uses: "
                              + (", ".join(tags) or "none"))
        return self.own_query({"type": "native", "database": self.database(database)["id"],
                               "native": {"query": sql.strip().rstrip(";").rstrip(), "template-tags": tags}})

    def _snippet_tag(self, name: str) -> Dict[str, Any]:
        wanted = name.split(":", 1)[1].strip()
        for snippet in self.client.call("GET", "/api/native-query-snippet") or []:
            if str(snippet.get("name", "")).strip().lower() == wanted.lower():
                return {"snippet-name": snippet.get("name"), "snippet-id": snippet.get("id")}
        raise PolicyError(f"there is no SQL snippet called {wanted!r}")

    # ------------------------------------------------------------------ dashboards
    def save_dashboard(self, dashboard_id: Any = None, *, name: Optional[str] = None,
                       description: Optional[str] = None, collection: Any = None, width: Optional[str] = None,
                       auto_apply_filters: Optional[bool] = None, operations: Any = None,
                       allow_duplicate: bool = False) -> Dict[str, Any]:
        self.need("content")
        if width not in (None, "", "fixed", "full"):
            raise PolicyError("width must be fixed or full")
        old = self.item("dashboard", dashboard_id) if dashboard_id not in (None, "") else None
        body: Dict[str, Any] = {}
        if name:
            body["name"] = name
        if description is not None:
            body["description"] = description or None
        if width:
            body["width"] = width
        if auto_apply_filters is not None:
            body["auto_apply_filters"] = bool(auto_apply_filters)
        if operations:
            body.update(DashboardEditor(self, old or {}).apply(operations))
        if old is None:
            if not name:
                raise PolicyError("a new dashboard needs a name")
            first = {"name": name, "description": body.get("description"),
                     "collection_id": self.target_collection(collection)}
            if not allow_duplicate:
                self._no_duplicate("dashboard", name, first["collection_id"])
            dash = self._change("create dashboard", _detail(first),
                                lambda: self.client.call("POST", "/api/dashboard", body=first))
            rest = {k: v for k, v in body.items() if k not in ("name", "description")}
            if rest:
                try:
                    self._put_dashboard(dash["id"], rest, operations)
                except MetabaseError as exc:
                    raise MetabaseError(f"dashboard {dash['id']} was created, but is empty: its layout was refused "
                                        f"({exc}). Change that dashboard rather than creating another",
                                        exc.status) from None
            return {"created": True, **self.get_dashboard(dash["id"])}
        if collection not in (None, ""):
            body["collection_id"] = self.target_collection(collection)
        if not body:
            raise PolicyError("nothing to change")
        self._put_dashboard(old["id"], body, operations)
        return {"changed": sorted(body), **self.get_dashboard(old["id"])}

    def _put_dashboard(self, dashboard_id: Any, body: Dict[str, Any], operations: Any) -> None:
        self._change("change dashboard", {"dashboard": dashboard_id, **_detail(body), "operations": operations},
                     lambda: self.client.call("PUT", f"/api/dashboard/{dashboard_id}", body=body))

    # ------------------------------------------------------------------ collections
    def save_collection(self, collection_id: Any = None, *, name: Optional[str] = None,
                        description: Optional[str] = None, parent: Any = None,
                        allow_duplicate: bool = False) -> Dict[str, Any]:
        self.need("content")
        body: Dict[str, Any] = {}
        if name:
            body["name"] = name
        if description is not None:
            body["description"] = description or None
        if collection_id in (None, ""):
            if not name:
                raise PolicyError("a new collection needs a name")
            body["parent_id"] = self.target_collection(parent)
            if not allow_duplicate:
                self._no_duplicate("collection", name, body["parent_id"])
            made = self._change("create collection", _detail(body),
                                lambda: self.client.call("POST", "/api/collection", body=body))
        else:
            number = self.collection(collection_id)
            if number is None:
                raise PolicyError("the root collection cannot be changed")
            old = self.item("collection", number)
            if parent not in (None, ""):
                body["parent_id"] = self.target_collection(parent)
            if not body:
                raise PolicyError("nothing to change")
            made = self._change("change collection", {"collection": old["id"], **_detail(body)},
                                lambda: self.client.call("PUT", f"/api/collection/{old['id']}", body=body))
        self._collections = None
        return {"id": made.get("id"), "name": made.get("name"),
                "path": "/".join(self._collection_name(i) for i in self._collection_path(made.get("id"))),
                "url": f"{self.acct.url}/collection/{made.get('id')}"}

    # ------------------------------------------------------------------ trash, delete, copy, history
    def trash(self, kind: str, item_id: Any, restore: bool = False) -> Dict[str, Any]:
        self.need("content")
        if kind == "collection":
            item_id = self.collection(item_id) if not restore else item_id
        item = self.item(kind, item_id, archived=restore)
        path = f"/api/{_PATHS[kind]}/{item['id']}"
        used = []
        if kind == "question" and not restore:
            used = [{"id": d.get("id"), "name": d.get("name")}
                    for d in self.client.call("GET", f"/api/card/{item['id']}/dashboards") or []]
        self._change("restore" if restore else "trash", {kind: item["id"], "name": item.get("name")},
                     lambda: self.client.call("PUT", path, body={"archived": not restore}))
        self._collections = None
        out: Dict[str, Any] = {"restored" if restore else "trashed": f"{kind} {item['id']}", "name": item.get("name")}
        if used:
            out["note"] = "it was also removed from the dashboards that showed it"
            out["dashboards"] = used
        return out

    def delete(self, kind: str, item_id: Any) -> Dict[str, Any]:
        self.need_switch("allow_delete")
        item = self.item(kind, item_id, archived=True)
        self._change("delete", {kind: item["id"], "name": item.get("name")},
                     lambda: self.client.call("DELETE", f"/api/{_PATHS[kind]}/{item['id']}", plain=True))
        return {"deleted": f"{kind} {item['id']}", "name": item.get("name")}

    def copy(self, kind: str, item_id: Any, *, name: Optional[str] = None, collection: Any = None,
             copy_questions: bool = False) -> Dict[str, Any]:
        self.need("content")
        target = self.target_collection(collection)
        if kind == "question":
            card = self.card(item_id)
            self._check_card_sql(card)
            body = {k: card.get(k) for k in ("description", "display", "type", "dataset_query", "parameters",
                                             "parameter_mappings", "result_metadata") if card.get(k) is not None}
            body.update(name=name or f"Copy of {card.get('name')}", collection_id=target,
                        visualization_settings=card.get("visualization_settings") or {})
            made = self._change("copy question", {"from": card.get("id"), **_detail(body)},
                                lambda: self.client.call("POST", "/api/card", body=body))
            return {"copied": True, **self._card_summary(made)}
        if kind != "dashboard":
            raise PolicyError("type must be question or dashboard")
        dash = self.dashboard(item_id)
        if copy_questions:  # every question is copied into the target, so each must be one the agent may read
            for dc in dash.get("dashcards") or []:
                if dc.get("card_id"):
                    self._check_card_sql(self.card(dc["card_id"]))
        body = {"name": name or f"Copy of {dash.get('name')}", "description": dash.get("description"),
                "collection_id": target, "is_deep_copy": bool(copy_questions)}
        made = self._change("copy dashboard", {"from": dash["id"], **_detail(body)},
                            lambda: self.client.call("POST", f"/api/dashboard/{dash['id']}/copy", body=body))
        return {"copied": True, **self.get_dashboard(made["id"])}

    def history(self, kind: str, item_id: Any, revert_to: Any = None) -> Dict[str, Any]:
        if kind not in ("question", "dashboard"):
            raise PolicyError("type must be question or dashboard")
        item = self.card(item_id) if kind == "question" else self.dashboard(item_id)
        entity = _PATHS[kind]
        revisions = self.client.call("GET", f"/api/revision/{entity}/{item['id']}") or []
        if revert_to in (None, ""):
            return {kind: item.get("name"), "revisions": [
                {"revision": r.get("id"), "when": r.get("timestamp"), "by": (r.get("user") or {}).get("common_name"),
                 "what": r.get("description"), "current": bool(r.get("most_recent"))} for r in revisions[:50]]}
        self.need("content")
        self.item(kind, item["id"])
        number = _int_id(revert_to, "revert_to")
        if number not in [r.get("id") for r in revisions]:
            raise PolicyError(f"{kind} {item['id']} has no revision {number}")
        self._change("revert", {kind: item["id"], "revision": number},
                     lambda: self.client.call("POST", "/api/revision/revert",
                                              body={"entity": entity, "id": item["id"], "revision_id": number}))
        return {"reverted": f"{kind} {item['id']}", "to_revision": number}


# --------------------------------------------------------------------------- #
# dashboards: operations on the list of cards, tabs and filters just read
# --------------------------------------------------------------------------- #
class DashboardEditor:
    """Applies operations in order to a dashboard's cards, tabs and filters; ``apply`` gives the parts to save."""

    def __init__(self, mb: Metabase, dash: Dict[str, Any]):
        self.mb = mb
        self.cards = []
        for dc in dash.get("dashcards") or dash.get("ordered_cards") or []:
            entry = {k: dc[k] for k in _DASHCARD_KEYS if k in dc}
            entry["series"] = [{"id": s["id"]} for s in dc.get("series") or []]
            self.cards.append(entry)
        self.displays = {dc.get("id"): (dc.get("card") or {}).get("display") for dc in dash.get("dashcards") or []}
        self.tabs = [{"id": t["id"], "name": t.get("name")} for t in dash.get("tabs") or []]
        self.filters = [dict(p) for p in dash.get("parameters") or []]
        self.refs: Dict[str, Any] = {}
        self.new_id = 0
        self.loaded: Dict[int, Dict[str, Any]] = {}

    def apply(self, operations: Any) -> Dict[str, Any]:
        if isinstance(operations, dict):
            operations = [operations]
        _want(operations, list, "operations")
        for number, op in enumerate(operations, 1):
            _want(op, dict, f"operation {number}")
            op = dict(op)
            kind = str(op.pop("op", "") or "")
            method = getattr(self, f"op_{kind}", None) if re.fullmatch(r"[a-z_]+", kind) else None
            if method is None:
                known = sorted(n[3:] for n in dir(self) if n.startswith("op_"))
                raise PolicyError(f"operation {number}: op must be one of {', '.join(known)}; got {kind!r}")
            try:
                method(op)
            except PolicyError as exc:
                raise PolicyError(f"operation {number} ({kind}): {exc}") from None
            if op:
                raise PolicyError(f"operation {number} ({kind}): unknown field(s) {', '.join(op)}")
        return {"dashcards": self.cards, "tabs": self.tabs, "parameters": self.filters}

    # -- finding things
    def _next(self) -> int:
        self.new_id -= 1
        return self.new_id

    def _card(self, ref: Any) -> Dict[str, Any]:
        """A card by dashcard id or by the ``ref`` it was added with."""
        wanted = self.refs.get(str(ref), ref)
        for card in self.cards:
            if str(card["id"]) == str(wanted):
                return card
        raise PolicyError(f"no card {ref!r} on this dashboard (use a dashcard_id, or the ref of a card added in the "
                          "same call)")

    def _tab(self, ref: Any) -> Any:
        if ref in (None, ""):
            return self.tabs[0]["id"] if self.tabs else None
        hits = [t["id"] for t in self.tabs if str(t["id"]) == str(ref) or str(t["name"]).lower() == str(ref).lower()]
        if len(hits) != 1:
            raise PolicyError(f"{'no' if not hits else 'more than one'} tab {ref!r}; tabs: "
                              + (", ".join(str(t["name"]) for t in self.tabs) or "none"))
        return hits[0]

    def _filter(self, ref: Any) -> Dict[str, Any]:
        for f in self.filters:
            if str(ref).lower() in (str(f.get("id")).lower(), str(f.get("slug")).lower(), str(f.get("name")).lower()):
                return f
        raise PolicyError(f"no filter {ref!r}; filters: " + (", ".join(str(f.get("slug")) for f in self.filters)
                                                              or "none"))

    def _saved(self, card_id: Any) -> Dict[str, Any]:
        number = _int_id(card_id, "card_id")
        if number not in self.loaded:
            self.loaded[number] = self.mb.card(number)
        return self.loaded[number]

    # -- placing
    def _place(self, op: Dict[str, Any], entry: Dict[str, Any], default: Tuple[int, int]) -> None:
        entry["size_x"] = _between(op.pop("width", None), default[0], 1, GRID, "width")
        entry["size_y"] = _between(op.pop("height", None), default[1], 1, 100, "height")
        row, col = op.pop("row", None), op.pop("col", None)
        if row is None and col is None:
            entry["row"], entry["col"] = self._free(entry)
        else:
            entry["row"] = _between(row, 0, 0, 10_000, "row")
            entry["col"] = _between(col, 0, 0, GRID - entry["size_x"], "col")

    def _free(self, entry: Dict[str, Any]) -> Tuple[int, int]:
        """The first place, reading left to right and down, that no card on the tab covers."""
        others = [c for c in self.cards if c is not entry
                  and c.get("dashboard_tab_id") == entry.get("dashboard_tab_id")]
        bottom = max([c["row"] + c["size_y"] for c in others] or [0])
        start = max([c["row"] for c in others] or [0])  # never above the last row: order on the page is meaning
        for row in range(start, bottom + 1):
            for col in range(0, GRID - entry["size_x"] + 1):
                if all(col >= c["col"] + c["size_x"] or c["col"] >= col + entry["size_x"]
                       or row >= c["row"] + c["size_y"] or c["row"] >= row + entry["size_y"] for c in others):
                    return row, col
        return bottom, 0

    def _add(self, op: Dict[str, Any], entry: Dict[str, Any], size: Tuple[int, int]) -> Dict[str, Any]:
        entry = {"id": self._next(), "parameter_mappings": [], "series": [], "visualization_settings": {}, **entry,
                 "dashboard_tab_id": self._tab(op.pop("tab", None))}
        self._place(op, entry, size)
        ref = op.pop("ref", None)
        if ref not in (None, ""):
            self.refs[str(ref)] = entry["id"]
        self.cards.append(entry)
        return entry

    # -- cards
    def op_add_card(self, op: Dict[str, Any]) -> None:
        card = self._saved(op.pop("card_id", None))
        settings = _want(op.pop("settings", None), dict, "settings") or {}
        title = op.pop("title", None)
        if title:
            settings = {**settings, "card.title": title}
        filters = _want(op.pop("filters", None), dict, "filters") or {}
        entry = self._add(op, {"card_id": card["id"], "visualization_settings": settings},
                          _SIZES.get(str(card.get("display")), (12, 6)))
        for name, target in filters.items():
            self._connect(self._filter(name), entry, target)

    def op_add_text(self, op: Dict[str, Any]) -> None:
        text = str(op.pop("text", "") or "")
        if not text.strip():
            raise PolicyError("text is required")
        heading = bool(op.pop("heading", False))
        display = "heading" if heading else "text"
        self._add(op, {"card_id": None, "visualization_settings": {
            "virtual_card": {"name": None, "display": display, "visualization_settings": {}, "dataset_query": {},
                             "archived": False}, "text": text}}, (GRID, 1) if heading else (12, 3))

    def op_update_card(self, op: Dict[str, Any]) -> None:
        entry = self._card(op.pop("dashcard_id", None))
        settings = dict(entry.get("visualization_settings") or {})
        settings.update(_want(op.pop("settings", None), dict, "settings") or {})
        title, text = op.pop("title", None), op.pop("text", None)
        if title is not None:
            settings["card.title"] = title
        if text is not None:
            if entry.get("card_id"):
                raise PolicyError("only text and heading cards have text; use title for a question")
            settings["text"] = text
        entry["visualization_settings"] = settings
        if op.get("card_id") is not None:
            if not entry.get("card_id"):
                raise PolicyError("a text card cannot become a question; remove it and add the question")
            entry["card_id"] = self._saved(op.pop("card_id"))["id"]
            entry["parameter_mappings"] = []  # they name the old question's columns
        if op.get("series") is not None:
            entry["series"] = [{"id": self._saved(i)["id"]} for i in _want(op.pop("series"), list, "series")]
        moved = "tab" in op
        if moved:
            entry["dashboard_tab_id"] = self._tab(op.pop("tab"))
        if any(op.get(k) is not None for k in ("row", "col")) or not moved:
            for key in ("row", "col"):
                if op.get(key) is None:
                    op[key] = entry[key]
        self._place(op, entry, (entry["size_x"], entry["size_y"]))

    def op_remove_card(self, op: Dict[str, Any]) -> None:
        self.cards.remove(self._card(op.pop("dashcard_id", None)))

    # -- tabs
    def op_add_tab(self, op: Dict[str, Any]) -> None:
        name = str(op.pop("name", "") or "").strip()
        if not name:
            raise PolicyError("name is required")
        tab = {"id": self._next(), "name": name}
        if not self.tabs:  # with tabs, every card is on one: those already there go to the first
            for card in self.cards:
                card["dashboard_tab_id"] = tab["id"]
        self.tabs.append(tab)

    def op_rename_tab(self, op: Dict[str, Any]) -> None:
        tab_id, name = self._tab(op.pop("tab", None)), str(op.pop("name", "") or "").strip()
        if tab_id is None or not name:
            raise PolicyError("tab and name are required")
        next(t for t in self.tabs if t["id"] == tab_id)["name"] = name

    def op_remove_tab(self, op: Dict[str, Any]) -> None:
        if op.get("tab") in (None, ""):
            raise PolicyError("tab is required")
        tab_id = self._tab(op.pop("tab"))
        on_it = [c for c in self.cards if c.get("dashboard_tab_id") == tab_id]
        if on_it and not op.pop("with_cards", False):
            raise PolicyError(f"{len(on_it)} card(s) are on that tab: move them first, or pass with_cards: true to "
                              "remove them too")
        op.pop("with_cards", None)
        self.cards = [c for c in self.cards if c not in on_it]
        self.tabs = [t for t in self.tabs if t["id"] != tab_id]

    # -- filters
    def op_add_filter(self, op: Dict[str, Any]) -> None:
        name, kind = str(op.pop("name", "") or "").strip(), str(op.pop("type", "") or "")
        if not name:
            raise PolicyError("name is required")
        _filter_type(kind)
        slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "filter"
        if any(slug == f.get("slug") for f in self.filters):
            raise PolicyError(f"there is already a filter called {slug!r}")
        entry = {"id": uuid.uuid4().hex[:8], "name": name, "slug": slug, "type": kind,
                 "sectionId": _section(kind)}
        for key in ("default", "required", "isMultiSelect", "values_query_type", "values_source_type",
                    "values_source_config", "filteringParameters", "temporal_units"):
            if key in op:
                entry[key] = op.pop(key)
        self._check_source(entry)
        self.filters.append(entry)

    def op_update_filter(self, op: Dict[str, Any]) -> None:
        entry = self._filter(op.pop("filter", None))
        if op.get("type"):
            _filter_type(str(op["type"]))
            entry["sectionId"] = _section(str(op["type"]))
        for key in ("name", "type", "default", "required", "isMultiSelect", "values_query_type",
                    "values_source_type", "values_source_config", "filteringParameters", "temporal_units"):
            if key in op:
                entry[key] = op.pop(key)
        self._check_source(entry)

    def _check_source(self, entry: Dict[str, Any]) -> None:
        source = (entry.get("values_source_config") or {}).get("card_id")
        if source is not None:
            self._saved(source)

    def op_remove_filter(self, op: Dict[str, Any]) -> None:
        entry = self._filter(op.pop("filter", None))
        self.filters.remove(entry)
        for card in self.cards:
            card["parameter_mappings"] = [m for m in card.get("parameter_mappings") or []
                                          if m.get("parameter_id") != entry.get("id")]

    def op_connect_filter(self, op: Dict[str, Any]) -> None:
        entry = self._filter(op.pop("filter", None))
        card = self._card(op.pop("dashcard_id", None))
        given = [k for k in ("field_id", "variable") if op.get(k) not in (None, "")]
        if len(given) != 1:
            raise PolicyError("give field_id (query-builder questions) or variable (SQL questions)")
        self._connect(entry, card, op.pop(given[0]), given[0])
        op.pop("field_id", None), op.pop("variable", None)

    def op_disconnect_filter(self, op: Dict[str, Any]) -> None:
        entry, card = self._filter(op.pop("filter", None)), self._card(op.pop("dashcard_id", None))
        card["parameter_mappings"] = [m for m in card.get("parameter_mappings") or []
                                      if m.get("parameter_id") != entry.get("id")]

    def _connect(self, entry: Dict[str, Any], dashcard: Dict[str, Any], target: Any, how: str = "") -> None:
        if not dashcard.get("card_id"):
            raise PolicyError("a filter cannot be connected to a text card")
        saved = self._saved(dashcard["card_id"])
        is_sql = native_sql(saved) is not None
        if is_sql:
            tags = {str(t.get("name")): t for t in _template_tags(saved) if t.get("type") not in ("card", "snippet")}
            if how == "field_id" or str(target) not in tags:
                raise PolicyError(f"question {saved['id']} is SQL, so a filter connects to one of its variables: "
                                  + (", ".join(tags) or "it has none (add a {{variable}} to its SQL first)"))
            kind = "dimension" if tags[str(target)].get("type") == "dimension" else "variable"
            ref: List[Any] = [kind, ["template-tag", str(target)]]
        else:
            if how == "variable" or not str(target).isdigit():
                raise PolicyError(f"question {saved['id']} is a query-builder question, so a filter connects to a "
                                  "field id (metabase_get_schema)")
            ref = ["dimension", ["field", int(str(target)), None], {"stage-number": 0}]
        mappings = [m for m in dashcard.get("parameter_mappings") or [] if m.get("parameter_id") != entry["id"]]
        dashcard["parameter_mappings"] = mappings + [{"parameter_id": entry["id"], "card_id": saved["id"],
                                                      "target": ref}]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _want(value: Any, kind: type, name: str) -> Any:
    if value is not None and not isinstance(value, kind):
        raise PolicyError(f"{name} must be {'an object' if kind is dict else 'a list'}")
    return value


def _between(value: Any, default: int, lo: int, hi: int, name: str) -> int:
    if value in (None, ""):
        value = default
    number = _int_id(value, name)
    if not lo <= number <= hi:
        raise PolicyError(f"{name} must be between {lo} and {hi} (the grid is {GRID} columns wide)")
    return number


def _filter_type(kind: str) -> None:
    if kind not in _FILTER_TYPES:
        raise PolicyError(f"type must be one of {', '.join(_FILTER_TYPES)}")


def _section(kind: str) -> str:
    return {"category": "string", "temporal-unit": "temporal-unit"}.get(kind, kind.split("/")[0])


def _variable(name: str, given: Optional[Dict[str, Any]], before: Dict[str, Any]) -> Dict[str, Any]:
    """The part of a template tag that says what a SQL variable is."""
    given = dict(given or {})
    kind = given.pop("type", None) or before.get("type") or "text"
    if kind not in _VARIABLE_TYPES:
        raise PolicyError(f"variable {name}: type must be one of {', '.join(_VARIABLE_TYPES)}")
    out: Dict[str, Any] = {"type": kind}
    if "label" in given:
        out["display-name"] = given.pop("label")
    for key in ("default", "required"):
        if key in given:
            out[key] = given.pop(key)
    if kind == "dimension":
        field = given.pop("field_id", None)
        if field is not None:
            out["dimension"] = ["field", _int_id(field, f"variable {name}: field_id"), None]
        elif not before.get("dimension"):
            raise PolicyError(f"variable {name}: a dimension (field filter) needs a field_id (metabase_get_schema)")
        out["widget-type"] = given.pop("widget", None) or before.get("widget-type") or "category"
    if given:
        raise PolicyError(f"variable {name}: unknown field(s) {', '.join(given)}")
    return out


def _detail(body: Dict[str, Any]) -> Dict[str, Any]:
    """What the audit log keeps of a change: names and places, and the SQL when there is some."""
    out = {k: v for k, v in body.items() if k in ("name", "type", "collection_id", "parent_id", "archived")}
    sql = native_sql(body) if body.get("dataset_query") else None
    if sql is not None:
        out["sql"] = sql[:2000]
    return out


__all__ = ["Metabase", "DashboardEditor"]
