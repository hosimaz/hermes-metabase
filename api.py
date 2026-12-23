"""The rest of Metabase's API: one general call, under a list of what it may reach.

The tools in ``content`` and ``admin`` cover daily work. Metabase has several
hundred more operations (timelines, segments, snippets, bookmarks, transforms,
caching…), found with ``api_docs`` in the server's own documentation, so the list
always fits its version. ``api`` calls them. It must not be a way around the
rules, so:

* **Only listed areas.** An area this file does not name is refused, also when a
  later Metabase adds it. Each names the access level to read and to change it,
  and the switch it needs.
* **Not a second way in.** Running queries, sign-in, making keys and
  whatever returns a credential are refused, naming the tool to use.
* **Same checks on what is sent.** Every query in a body, wherever it is, passes
  the checks a question's does; the SQL of a snippet too.
* **With allowlists, no content.** An agent limited to some databases or
  collections cannot use the content areas here: an answer from them may hold
  things from outside its limits. Its own tools check each item.
* **Deleting** needs ``allow_delete``, except where nothing is lost for good.
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import unquote

from . import admin, sqlguard
from .admin import ADMINISTRATORS, MASK, masked
from .content import _want
from .ops import PolicyError, native_parts, walk

METHODS = ("GET", "POST", "PUT", "DELETE")


class Area(NamedTuple):
    read: str
    write: str
    switch: str = ""       # the setting every change in this area needs
    content: bool = True   # may show or change things the allowlists are about


_CONTENT = Area("content", "content")
_CATALOG = Area("content", "admin")
_ADMIN = Area("admin", "admin", content=False)
_DATA = Area("content", "content", "allow_data_changes")
_SHARE = Area("content", "content", "allow_sharing")
AREAS: Dict[str, Area] = {
    **dict.fromkeys(("card", "cards", "dashboard", "collection", "timeline", "timeline-event", "native-query-snippet",
                     "segment", "measure", "metric", "moderation-review", "revision", "document", "comment",
                     "model-index", "bookmark", "activity", "search", "automagic-dashboards", "eid-translation"),
                    _CONTENT),
    "glossary": Area("content", "content", content=False),
    **dict.fromkeys(("database", "table", "field", "data-studio", "ee/stale", "ee/content-diagnostics",
                     "ee/dependencies", "ee/library", "ee/data-studio"), _CATALOG),
    **dict.fromkeys(("notification", "pulse", "alert"), _SHARE),
    **dict.fromkeys(("action", "transform", "transform-job", "transform-tag", "transform-dag-run", "persist",
                     "ee/transforms", "ee/transform-test", "ee/upload-management"), _DATA),
    **dict.fromkeys(("user", "permissions", "setting", "api-key", "cache", "task", "logger", "login-history", "email",
                     "slack", "geojson", "premium-features", "ee/advanced-permissions", "ee/audit-app",
                     "ee/permission_debug", "ee/tenant", "ee/session-management", "ee/content-translation",
                     "ee/remote-sync", "ee/security-center", "ee/ai-controls", "ee/database-routing"), _ADMIN),
    "channel": Area("admin", "admin", "allow_sharing", content=False),
}
# (method or *, path, why) – first match wins
_REFUSED: Tuple[Tuple[str, str, str], ...] = (
    ("*", r"/(query|pivot|pdf)(/|$)|/api/(card|dashboard)/pivot/",
     "it runs or exports a query: use metabase_run_question, metabase_run_dashboard or metabase_run_query"),
    ("*", r"/api/table/[^/]+/data$", "it reads rows: use metabase_run_query or metabase_run_sql"),
    ("*", r"/api/automagic-dashboards/.*/(cell|rule)/", "only the plain x-ray of an item is available"),
    ("POST", r"/api/api-key$", "it returns a new key: use metabase_save_api_key"),
    ("PUT", r"/api/api-key/[^/]+/regenerate$", "it returns a new key: use metabase_save_api_key"),
    ("*", r"/api/user/[^/]+/(password|password-reset-url|modal/.*)$",
     "it handles a password: use metabase_save_user with reset_link"),
    ("*", r"/api/persist/(enable|disable)$", "it switches model persistence for everybody: a person does that"),
)
# Deletes that lose nothing for good: a membership, a link, a bookmark; a user is only deactivated.
_SOFT_DELETE = re.compile(r"/api/(user/[^/]+|bookmark/.*|permissions/membership/[^/]+|[a-z-]+/[^/]+/public[_-]link|"
                          r"(alert|pulse)/[^/]+/subscription|cache|field/[^/]+/dimension|comment/[^/]+|"
                          r"logger/adjustment)$")
_LOOKUPS = re.compile(r"/api/(card|dashboard)/(\d+)/params/")
_SEGMENT = re.compile(r"[A-Za-z0-9_.:=@-]+")
_ADMIN_PATHS = re.compile(r"/api/collection/graph$")
_SHARING_KEYS = ("enable_embedding", "embedding_params", "embedding_type")
_QUERY_KEYS = ("dataset_query", "definition", "query")

_DOCS: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_DOCS_LOCK = threading.Lock()
_DOCS_TTL = 3600.0


def area_of(path: str) -> str:
    parts = path.split("/")
    return "/".join(parts[2:4]) if len(parts) > 3 and parts[2] == "ee" else parts[2] if len(parts) > 2 else ""


class Metabase(admin.Metabase):
    # ------------------------------------------------------------------ what may be called
    def _limited(self, method: str) -> bool:
        acct = self.acct
        return bool(acct.databases or acct.collections or (method != "GET" and acct.write_collections))

    def check_route(self, method: str, path: str) -> Area:
        """The area of a call, or PolicyError. ``path`` may be a template from the documentation."""
        self.need("content")
        name = area_of(path)
        area = AREAS.get(name)
        if area is None:
            raise PolicyError(f"the {name or path!r} part of Metabase's API is not available to agents")
        for verb, pattern, why in _REFUSED:
            if verb in ("*", method) and re.search(pattern, path):
                raise PolicyError(f"{method} {path} is not available here: {why}")
        self.need("admin" if _ADMIN_PATHS.search(path) else area.read if method == "GET" else area.write)
        if area.content and self._limited(method):
            raise PolicyError(f"this agent is limited to some databases or collections, so the {name!r} part of the API is "
                              "not available to it: use the metabase_ tools, which check each item")
        if method != "GET" and area.switch:
            self.need_switch(area.switch)
        if method == "POST" and re.search(r"/public[_-]link$", path):
            self.need_switch("allow_sharing")
        if re.search(r"/(append|replace)-csv$|/execute(/|$)", path):  # a dashboard's action button writes too
            self.need_switch("allow_data_changes")
        if method == "DELETE" and not _SOFT_DELETE.search(path):
            self.need_switch("allow_delete")
        return area

    def _check_body(self, method: str, path: str, area_name: str, query: Dict[str, Any], body: Any) -> None:
        if str(query.get("force", "")).lower() in ("true", "1") or (isinstance(body, dict) and body.get("force")):
            raise PolicyError("force overwrites what others changed: send the revision you read instead")
        if path.endswith("/graph") and method == "PUT" and (not isinstance(body, dict) or body.get("revision") is None):
            raise PolicyError("a permissions graph is saved with the revision it was read with")
        if body is None:
            return
        if re.fullmatch(r"/api/dashboard/\d+", path) and isinstance(body, dict) and \
                set(body) & {"dashcards", "tabs", "parameters", "ordered_cards"}:
            raise PolicyError("saving a dashboard's cards, tabs or filters replaces the whole list: use "
                              "metabase_save_dashboard, which changes only what you name")
        if area_name == "api-key" and isinstance(body, dict) and str(body.get("group_id")) == str(ADMINISTRATORS):
            raise PolicyError("an API key can be made an administrator's only by a person, in Metabase")
        if area_name == "setting":
            keys = [path.rsplit("/", 1)[1]] if path != "/api/setting" else list(_want(body, dict, "body") or {})
            for key in keys:
                self.check_setting(key)
        if AREAS[area_name].content and area_name != "action":
            for sql in native_parts(body):  # wherever it is, also under a name not looked for below
                self._guard(sql, "the query is refused", saved=True)
        for node in walk(body):
            if not isinstance(node, dict):
                continue
            if any(node.get(k) for k in _SHARING_KEYS):
                self.need_switch("allow_sharing")
            if area_name in ("database", "ee/database-routing") and (
                    node.get("write_data_details") or node.get("settings")):
                self.need_switch("allow_data_changes")
            if area_name == "native-query-snippet" and node.get("content") is not None:
                try:
                    sqlguard.check_fragment(str(node["content"]))
                except sqlguard.UnsafeSQL as exc:
                    raise PolicyError(f"the snippet is refused: {exc}") from None
            for key in _QUERY_KEYS:
                if isinstance(node.get(key), dict) and _is_query(node[key]):
                    self._check_sent_query(area_name, node[key])
            if node.get("card_id") and area_name in ("notification", "pulse", "alert"):
                self._check_card_sql(self.card(node["card_id"]))

    def _check_sent_query(self, area_name: str, query: Dict[str, Any]) -> None:
        if area_name == "action" and native_parts(query):
            return  # an action writes by design; the area needs allow_data_changes
        if query.get("database"):
            self.own_query(query)
        else:
            if not self.acct.allow_sql:
                raise PolicyError("queries of your own are turned off for this agent (the allow_sql setting)")
            self._check_reads(query, "the query", "is not a reading query, so it is refused")

    # ------------------------------------------------------------------ the call
    def api(self, method: str, path: str, query: Any = None, body: Any = None,
            fields: Optional[List[str]] = None) -> Dict[str, Any]:
        method = str(method or "GET").upper()
        if method not in METHODS:
            raise PolicyError(f"method must be one of {', '.join(METHODS)}")
        path = _clean_path(path)
        query = dict(_want(query, dict, "query") or {})
        if body is not None and not isinstance(body, (dict, list)):
            raise PolicyError("body must be an object or a list")
        _want(fields, list, "fields")
        self.check_route(method, path)
        name = area_of(path)
        self._check_body(method, path, name, query, body)
        lookup = _LOOKUPS.match(path)
        if lookup:
            self._check_lookup(*lookup.groups())
        own = re.fullmatch(r"/api/user/(\d+)(/reactivate)?", path)
        if method != "GET" and own and int(own.group(1)) == self._me():
            raise PolicyError("this is the agent's own Metabase account; a person has to change it")
        if method == "GET":
            data = self.client.call("GET", path, query=query, plain=True)
        else:
            self._hide_all(body)
            sent = self._fill_secrets(name, path, body)
            logged = masked(body)
            if name == "setting" and admin.is_secret_key(path.rsplit("/", 1)[1]):
                logged = MASK
            data = self._change("api", {"method": method, "path": path, "query": query or None,
                                        "body": json.dumps(logged, default=str)[:2000] if body is not None else None},
                                lambda: self.client.call(method, path, query=query, body=sent, plain=True))
            self._collections = self._dbs = None
        if isinstance(data, str) and name == "setting" and admin.is_secret_key(path.rsplit("/", 1)[1]):
            data = MASK
        return self._bounded(masked(data), fields)

    def _fill_secrets(self, name: str, path: str, body: Any) -> Any:
        """Named secrets go only where Metabase keeps secrets, so none can be saved where it can be read back."""
        if not isinstance(body, dict):
            return body
        if name == "setting" and path != "/api/setting":
            return self.with_secrets(body) if admin.is_secret_key(path.rsplit("/", 1)[1]) else body
        if name not in ("database", "email", "slack", "channel", "setting"):
            return body
        return self.fill_secrets(body)

    def _check_lookup(self, kind: str, item_id: str) -> None:
        """The values of a filter may come from running saved questions: those must read."""
        item = self.card(item_id) if kind == "card" else self.dashboard(item_id)
        if kind == "card":
            self._check_card_sql(item)
        for node in walk(item.get("parameters") or []):
            source = node.get("card_id") if isinstance(node, dict) else None
            if source:
                self._check_card_sql(self.card(source))

    def _bounded(self, data: Any, fields: Optional[List[str]]) -> Dict[str, Any]:
        holder = data if isinstance(data, dict) and isinstance(data.get("data"), list) else None
        items = holder["data"] if holder else data if isinstance(data, list) else None
        if fields:
            if items is not None:
                items = [_pick(i, fields) for i in items]
            else:
                data = _pick(data, fields)
        if items is None:
            text = json.dumps(data, ensure_ascii=False, default=str)
            if len(text) <= self.acct.max_chars:
                return {"result": data}
            return {"note": "too long: the start is shown. Name the fields you need", "keys": sorted(data)
                    if isinstance(data, dict) else None, "result_text": text[:self.acct.max_chars]}
        shown = items
        while shown and len(json.dumps(shown, ensure_ascii=False, default=str)) > self.acct.max_chars:
            shown = shown[: len(shown) // 2]
        out: Dict[str, Any] = {"items": shown, "count": len(items)}
        if holder and holder.get("total") is not None:
            out["total"] = holder["total"]
        if len(shown) < len(items):
            out["note"] = f"showing {len(shown)} of {len(items)}: name the fields you need, or narrow it with query"
        return out

    # ------------------------------------------------------------------ the documentation
    def _spec(self) -> Dict[str, Any]:
        with _DOCS_LOCK:
            cached = _DOCS.get(self.acct.url)
            if cached and time.monotonic() - cached[0] < _DOCS_TTL:
                return cached[1]
        spec = self.client.call("GET", "/api/docs/openapi.json")
        if not isinstance(spec, dict) or not spec.get("paths"):
            raise PolicyError("this Metabase server does not publish its API documentation")
        with _DOCS_LOCK:
            _DOCS[self.acct.url] = (time.monotonic(), spec)
        return spec

    def api_docs(self, search: str = "", path: str = "", method: str = "") -> Dict[str, Any]:
        self.need("content")
        spec = self._spec()
        found: List[Tuple[str, str, Dict[str, Any]]] = [
            (m.upper(), p, op) for p, ops in spec["paths"].items() for m, op in ops.items() if m.upper() in METHODS]
        if path:
            wanted = _shape(path)
            hits = [f for f in found if _shape(f[1]) == wanted and (not method or f[0] == method.upper())]
            if not hits:
                raise PolicyError(f"no operation {method} {path} on this server (metabase_api_docs with search)")
            return {"operations": [self._describe(spec, *h) for h in hits]}
        words = re.findall(r"[a-z0-9]+", search.lower())
        out, closed = [], 0
        for m, p, op in sorted(found, key=lambda f: (f[1], f[0])):
            text = _text(op)
            if not all(w in f"{m} {p} {text}".lower() for w in words):
                continue
            try:
                self.check_route(m, p)
            except PolicyError:
                closed += 1
                continue
            out.append(f"{m} {p} – {text[:110]}")
        result: Dict[str, Any] = {"operations": out[:80], "count": len(out)}
        if len(out) > 80:
            result["truncated"] = "only the first 80 are shown; add a word to search"
        if closed:
            result["not_available"] = f"{closed} more match but are not available to this agent (metabase_status says " \
                                      "what it may do)"
        return result

    def _describe(self, spec: Dict[str, Any], method: str, path: str, op: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {"operation": f"{method} {path}", "about": _text(op)[:1500]}
        try:
            self.check_route(method, path)
        except PolicyError as exc:
            out["not_available"] = str(exc)
        query = {p["name"]: _type_text(spec, p.get("schema") or {}) + (" (required)" if p.get("required") else "")
                 for p in op.get("parameters") or [] if p.get("in") == "query"}
        if query:
            out["query"] = query
        for kind, content in ((op.get("requestBody") or {}).get("content") or {}).items():
            out["body"] = _type_text(spec, content.get("schema") or {})[:6000]
            if kind != "application/json":
                out["not_available"] = f"it takes {kind}, which this plugin does not send"
        return out


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _clean_path(path: Any) -> str:
    """The path as the server will read it: plain segments only, so what is checked is what is called."""
    text = str(path or "").strip()
    if text.startswith("api/"):
        text = "/" + text
    if not text.startswith("/api/"):
        raise PolicyError("path must start with /api/ (see metabase_api_docs)")
    if "?" in text or "#" in text:
        raise PolicyError("put query parameters in query, not in the path")
    parts = text.rstrip("/").split("/")[1:]
    if unquote(text) != text or not all(_SEGMENT.fullmatch(p) and set(p) != {"."} for p in parts):
        raise PolicyError(f"{text!r} is not a plain API path (fill in the {{…}} parts with ids)")
    return "/" + "/".join(parts)


def _is_query(value: Dict[str, Any]) -> bool:
    return bool({"stages", "native", "source-table", "source-query"} & set(value)) or \
        value.get("type") in ("query", "native") and "database" in value


def _pick(item: Any, fields: List[str]) -> Any:
    if not isinstance(item, dict):
        return item
    out = {}
    for field in fields:
        value: Any = item
        for part in str(field).split("."):
            value = value.get(part) if isinstance(value, dict) else None
        out[str(field)] = value
    return out


def _shape(path: str) -> str:
    return re.sub(r"\{[^}]*\}|(?<=/)\d+(?=/|$)|(?<=/):[^/]+", "{}", "/" + path.strip().strip("/"))


def _text(op: Dict[str, Any]) -> str:
    return re.sub(r"\s+", " ", str(op.get("description") or op.get("summary") or "")).strip()


def _type_text(spec: Dict[str, Any], schema: Any, depth: int = 0, seen: Tuple[str, ...] = ()) -> str:
    """A JSON schema in one line: ``{name: string, collection_id?: integer | null}``."""
    if not isinstance(schema, dict):
        return "any"
    if "$ref" in schema:
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        target = ((spec.get("components") or {}).get("schemas") or {}).get(name)
        if name in seen or depth > 4 or target is None:
            return f"<{name}>"
        if name.endswith("legacy-query") or name.startswith("metabase.lib.schema"):
            return "<query>" if "query" in name else f"<{name.rsplit('.', 1)[-1]}>"
        return _type_text(spec, target, depth, seen + (name,))
    if "enum" in schema:
        return " | ".join(json.dumps(v) for v in schema["enum"][:30])
    if "const" in schema:
        return json.dumps(schema["const"])
    for key, sep in (("anyOf", " | "), ("oneOf", " | "), ("allOf", " & ")):
        if key in schema:
            return sep.join(dict.fromkeys(_type_text(spec, s, depth + 1, seen) for s in schema[key][:8]))
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        if depth > 4 or not schema.get("properties"):
            return "object"
        required = set(schema.get("required") or [])
        return "{" + ", ".join(f"{k}{'' if k in required else '?'}: {_type_text(spec, v, depth + 1, seen)}"
                               for k, v in schema["properties"].items()) + "}"
    if kind == "array":
        return "[" + _type_text(spec, schema.get("items") or {}, depth + 1, seen) + "]"
    return " | ".join(kind) if isinstance(kind, list) else str(kind or "any")


__all__ = ["Metabase", "AREAS", "area_of"]
