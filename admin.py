"""Sharing (alerts, subscriptions, public links) and administration (people, groups, permissions, databases,
metadata, settings, API keys).

Sharing needs the ``allow_sharing`` switch; administration needs ``access: admin``
and, in Metabase, an admin's API key or user.

* **Secrets never enter the conversation.** A new API key or a password-reset link
  is written to a file only this computer user can read, and the tool returns the
  path. Passwords the agent has to hand over (a database's) are named, not typed:
  ``env:METABASE_SECRET_<NAME>`` is replaced with that secret of the profile on
  the way out. Secret-looking fields in what Metabase returns are masked.
* **Permission changes are against what was read.** They always carry the revision
  just read and never force, so a change someone else made in between is refused by
  Metabase rather than overwritten.
* **The agent does not saw off its own branch:** it cannot deactivate or regroup
  itself, and cannot make an administrator's API key.
"""
from __future__ import annotations

import os
import re
import secrets as _secrets
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import account, content
from .account import SECRET_PREFIX
from .content import _between, _want
from .ops import PolicyError, _int_id, walk

ALL_USERS, ADMINISTRATORS = 1, 2
MASK = "(hidden)"
_SECRET_KEY = re.compile(r"(^|[-_. ])(pass|password|passwd|passphrase|secret|token|credentials?|private[-_]?key|"
                         r"api[-_]?key|access[-_]?key|unmasked[-_]?key|secret[-_]?key|reset[-_]?url|authorization|"
                         r"conn(ection)?[-_]?(uri|string)|service[-_]?account|keystore|(ssl|tls|client)[-_]?key)"
                         r"([-_.](value|key|id|json|override))?$", re.IGNORECASE)
_SHARING_SETTING = re.compile(r"embed|public-sharing", re.IGNORECASE)
_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_QUERIES = ("no", "query-builder", "query-builder-and-native")
_COLLECTION_ACCESS = {"edit": "write", "view": "read", "none": "none"}
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def is_secret_key(key: Any) -> bool:
    return bool(_SECRET_KEY.search(str(key)))


def masked(data: Any) -> Any:
    """``data`` with the values of secret-looking fields replaced. Metabase masks most itself, not all."""
    if isinstance(data, dict):
        setting = data.get("key") if "value" in data and is_secret_key(data.get("key")) else None
        return {k: MASK if v not in (None, "", False, True) and not isinstance(v, (dict, list))
                and (is_secret_key(k) or (setting and k in ("value", "default"))) else masked(v)
                for k, v in data.items()}
    if isinstance(data, list):
        return [masked(v) for v in data]
    return data


class Metabase(content.Metabase):
    # ------------------------------------------------------------------ secrets
    def with_secrets(self, value: Any) -> Any:
        """``value`` with every ``env:METABASE_SECRET_…`` string replaced by that secret of this profile."""
        if isinstance(value, dict):
            return {k: self.with_secrets(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.with_secrets(v) for v in value]
        if isinstance(value, str) and value.startswith("env:"):
            name = value[4:].strip()
            if not name.startswith(SECRET_PREFIX):
                raise PolicyError(f"only secrets called {SECRET_PREFIX}… may be used here, not {name!r}")
            secret = self.acct.secret(name)
            if not secret:
                raise PolicyError(f"there is no secret {name} in this Hermes profile: a person has to add it to the "
                                  "profile's .env (or its secret source)")
            self.client.hide(secret)
            return secret
        return value

    def fill_secrets(self, node: Any) -> Any:
        """Named secrets, only in the fields Metabase keeps secret: anywhere else they could be read back."""
        if isinstance(node, dict):
            return {k: self.with_secrets(v) if is_secret_key(k) and isinstance(v, str) else self.fill_secrets(v)
                    for k, v in node.items()}
        if isinstance(node, list):
            return [self.fill_secrets(v) for v in node]
        if isinstance(node, str) and f"env:{SECRET_PREFIX}" in node:
            raise PolicyError(f"env:{SECRET_PREFIX}… only works as the whole value of a password or key field")
        return node

    def _hide_all(self, value: Any) -> None:
        """Keep secrets typed into a call out of later error messages."""
        for node in walk(value):
            if isinstance(node, dict):
                for k, v in node.items():
                    if is_secret_key(k) and isinstance(v, str):
                        self.client.hide(v)

    @staticmethod
    def _secret_folder() -> Path:
        """Where secrets for a person are saved. Asked for before one is made: Metabase shows a key only once."""
        folder = account.data_dir()
        if folder is None:
            raise PolicyError("there is no private folder to save the secret in (not running inside Hermes)")
        folder = folder / "secrets"
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise PolicyError(f"the secret could not be saved, so it was not made: {exc}") from None
        return folder

    def _secret_file(self, label: str, value: str) -> str:
        folder = self._secret_folder()
        name = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:60] or "secret"
        path = folder / f"{name}-{_secrets.token_hex(3)}.txt"
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value + "\n")
        return str(path)

    # ------------------------------------------------------------------ sharing
    def _recipients(self, given: Any) -> List[Any]:
        out = []
        for r in _want(given, list, "recipients") or []:
            if str(r).isdigit():
                out.append(int(str(r)))
            elif _EMAIL.fullmatch(str(r).strip()):
                out.append(str(r).strip())
            else:
                raise PolicyError(f"recipient {r!r} is neither a Metabase user id nor an email address")
        return out

    def list_deliveries(self, question_id: Any = None, dashboard_id: Any = None) -> Dict[str, Any]:
        """Alerts on questions and subscriptions to dashboards the agent may read."""
        self.need("content")
        alerts, subs = [], []
        if dashboard_id in (None, ""):
            query = {"card_id": self.card(question_id)["id"]} if question_id not in (None, "") else {}
            for n in self.client.call("GET", "/api/notification", query=query) or []:
                payload = n.get("payload") or {}
                if n.get("payload_type") != "notification/card":
                    continue
                card = payload.get("card") or {}
                if not (self._item_allowed(card) and self._db_id_allowed(card.get("database_id"))):
                    continue
                alerts.append({"id": n.get("id"), "question_id": payload.get("card_id"), "question": card.get("name"),
                               "active": n.get("active"), "send_when": payload.get("send_condition"),
                               "once": payload.get("send_once"),
                               "cron": [s.get("cron_schedule") for s in n.get("subscriptions") or []],
                               "to": [_handler(h) for h in n.get("handlers") or []]})
        if question_id in (None, ""):
            query = {"dashboard_id": self.dashboard(dashboard_id)["id"]} if dashboard_id not in (None, "") else {}
            for p in self.client.call("GET", "/api/pulse", query=query) or []:
                if not p.get("dashboard_id") or not self._collection_allowed(p.get("collection_id")):
                    continue
                subs.append(_subscription(p))
        return {"alerts": alerts, "subscriptions": subs}

    def save_alert(self, alert_id: Any = None, *, question_id: Any = None, send_when: Optional[str] = None,
                   once: Optional[bool] = None, schedule: Any = None, recipients: Any = None,
                   slack_channel: Optional[str] = None, active: Optional[bool] = None) -> Dict[str, Any]:
        self.need_switch("allow_sharing")
        conditions = ("has_result", "goal_above", "goal_below")
        if send_when and send_when not in conditions:
            raise PolicyError(f"send_when must be one of {', '.join(conditions)}")
        old: Dict[str, Any] = {}
        if alert_id not in (None, ""):
            old = self.client.call("GET", f"/api/notification/{_int_id(alert_id, 'alert id')}") or {}
            if old.get("payload_type") != "notification/card":
                raise PolicyError(f"{alert_id} is not an alert on a question")
            if question_id not in (None, "") and str(question_id) != str(old["payload"].get("card_id")):
                raise PolicyError("an alert stays with its question: make a new one for another question")
            question_id = old["payload"].get("card_id")
        card = self.card(question_id if question_id not in (None, "") else "")
        self._check_card_sql(card)
        to = self._recipients(recipients)
        handlers = []
        if to:
            handlers.append({"channel_type": "channel/email", "recipients": [
                {"type": "notification-recipient/user", "user_id": r} if isinstance(r, int)
                else {"type": "notification-recipient/raw-value", "details": {"value": r}} for r in to]})
        if slack_channel:
            handlers.append({"channel_type": "channel/slack", "recipients": [
                {"type": "notification-recipient/raw-value", "details": {"value": slack_channel}}]})
        when = [{"type": "notification-subscription/cron", "cron_schedule": _cron(schedule),
                 "ui_display_type": "cron/builder"}] if schedule else []
        payload = {"card_id": card["id"], "send_condition": send_when or "has_result", "send_once": bool(once)}
        detail = {"question": card["id"], "to": to, "slack": slack_channel or None, "active": active}
        if not old:
            if not handlers or not when:
                raise PolicyError("a new alert needs a schedule, and recipients or slack_channel")
            body = {"payload_type": "notification/card", "payload": payload, "subscriptions": when,
                    "handlers": handlers, "active": active is not False}
            made = self._change("create alert", detail,
                                lambda: self.client.call("POST", "/api/notification", body=body))
            return {"created": True, "alert_id": made.get("id"), "question": card.get("name")}
        body = {k: old[k] for k in ("id", "payload_type", "payload_id", "creator_id", "active", "subscriptions",
                                    "handlers") if k in old}
        body["payload"] = {k: old["payload"][k] for k in ("id", "card_id", "send_condition", "send_once")
                           if k in old["payload"]}
        if send_when:
            body["payload"]["send_condition"] = send_when
        if once is not None:
            body["payload"]["send_once"] = bool(once)
        if active is not None:
            body["active"] = bool(active)
        body["subscriptions"] = when or body.get("subscriptions") or []
        body["handlers"] = handlers or body.get("handlers") or []
        self._change("change alert", {"alert": old["id"], **detail},
                     lambda: self.client.call("PUT", f"/api/notification/{old['id']}", body=body))
        return {"changed": True, "alert_id": old["id"], "question": card.get("name"), "active": body.get("active")}

    def save_subscription(self, subscription_id: Any = None, *, dashboard_id: Any = None, name: Optional[str] = None,
                          schedule: Any = None, recipients: Any = None, slack_channel: Optional[str] = None,
                          skip_if_empty: Optional[bool] = None, active: Optional[bool] = None) -> Dict[str, Any]:
        self.need_switch("allow_sharing")
        old: Dict[str, Any] = {}
        if subscription_id not in (None, ""):
            old = self.client.call("GET", f"/api/pulse/{_int_id(subscription_id, 'subscription id')}") or {}
            if dashboard_id not in (None, "") and str(dashboard_id) != str(old.get("dashboard_id")):
                raise PolicyError("a subscription stays with its dashboard: make a new one for another dashboard")
            dashboard_id = old.get("dashboard_id")
        dash = self.dashboard(dashboard_id if dashboard_id not in (None, "") else "")
        cards = []
        for dc in dash.get("dashcards") or []:
            if dc.get("card_id"):
                self._check_card_sql(self.card(dc["card_id"]))
                cards.append({"id": dc["card_id"], "dashboard_card_id": dc["id"], "dashboard_id": dash["id"],
                              "include_csv": False, "include_xls": False, "parameter_mappings": [], "name": None,
                              "collection_id": None, "display": None, "description": None})
        if not cards:
            raise PolicyError("the dashboard has no questions to send")
        to = self._recipients(recipients)
        when = _pulse_schedule(schedule) if schedule else None
        channels = []
        if to:
            channels.append({"channel_type": "email", "enabled": True, "details": {},
                             "recipients": [{"id": r} if isinstance(r, int) else {"email": r} for r in to]})
        if slack_channel:
            channels.append({"channel_type": "slack", "enabled": True, "recipients": [],
                             "details": {"channel": slack_channel}})
        detail = {"dashboard": dash["id"], "to": to, "slack": slack_channel or None, "active": active}
        if not old:
            if not channels or not when:
                raise PolicyError("a new subscription needs a schedule, and recipients or slack_channel")
            body = {"name": name or dash.get("name"), "dashboard_id": dash["id"], "cards": cards,
                    "channels": [{**c, **when} for c in channels], "skip_if_empty": bool(skip_if_empty)}
            made = self._change("create subscription", detail,
                                lambda: self.client.call("POST", "/api/pulse", body=body))
            return {"created": True, **_subscription(made)}
        body = {}
        if name:
            body["name"] = name
        if skip_if_empty is not None:
            body["skip_if_empty"] = bool(skip_if_empty)
        if active is not None:
            body["archived"] = not active
        if channels or when:
            before = [{k: v for k, v in c.items() if k not in ("created_at", "updated_at", "entity_id")}
                      for c in old.get("channels") or []]
            kept = {k: v for k, v in (before[0] if before else {}).items() if k.startswith("schedule_")}
            body["channels"] = [{**c, **(when or kept)} for c in channels or before]
        if not body:
            raise PolicyError("nothing to change")
        made = self._change("change subscription", {"subscription": old["id"], **detail},
                            lambda: self.client.call("PUT", f"/api/pulse/{old['id']}", body=body))
        return {"changed": sorted(body), **_subscription(made or old)}

    def public_link(self, kind: str, item_id: Any, remove: bool = False) -> Dict[str, Any]:
        if kind not in ("question", "dashboard"):
            raise PolicyError("type must be question or dashboard")
        self.need("content")
        if not remove:
            self.need_switch("allow_sharing")
        item = self.item(kind, item_id)
        if not remove:
            for card in [item] if kind == "question" else [
                    self.card(dc["card_id"]) for dc in item.get("dashcards") or [] if dc.get("card_id")]:
                self._check_card_sql(card)
        path = f"/api/{'card' if kind == 'question' else 'dashboard'}/{item['id']}/public_link"
        detail = {kind: item["id"], "name": item.get("name")}
        if remove:
            self._change("remove public link", detail, lambda: self.client.call("DELETE", path, plain=True))
            return {"removed": f"public link of {kind} {item['id']}"}
        made = self._change("create public link", detail, lambda: self.client.call("POST", path))
        return {"public_url": f"{self.acct.url}/public/{kind}/{made.get('uuid')}",
                "note": "anyone with this link sees the data without signing in (while public sharing is on in "
                        "Metabase's settings)"}

    # ------------------------------------------------------------------ people and groups
    def _groups(self) -> List[Dict[str, Any]]:
        return self.client.call("GET", "/api/permissions/group") or []

    def group(self, ref: Any) -> Dict[str, Any]:
        text = str(ref if ref is not None else "").strip().lower()
        hits = [g for g in self._groups() if text in (str(g.get("id")), str(g.get("name", "")).lower())]
        if len(hits) != 1:
            raise PolicyError(f"{'no' if not hits else 'more than one'} group {ref!r}; groups: "
                              + ", ".join(f"{g.get('name')} (id {g.get('id')})" for g in self._groups()))
        return hits[0]

    def list_people(self, search: str = "", group: Any = None, inactive: bool = False) -> Dict[str, Any]:
        self.need("admin")
        groups = self._groups()
        names = {g["id"]: g.get("name") for g in groups}
        query = {"query": search, "status": "all" if inactive else None,
                 "group_id": self.group(group)["id"] if group not in (None, "") else None}
        data = self.client.call("GET", "/api/user", query=query)
        users = (data.get("data") if isinstance(data, dict) else data) or []
        out: Dict[str, Any] = {"users": [{
            "id": u.get("id"), "email": u.get("email"), "name": u.get("common_name"), "admin": u.get("is_superuser"),
            "active": u.get("is_active", True), "last_login": u.get("last_login"),
            "groups": [names.get(i, i) for i in u.get("group_ids") or [] if i != ALL_USERS]} for u in users[:200]],
            "count": len(users), "groups": [{"id": g.get("id"), "name": g.get("name"),
                                             "members": g.get("member_count")} for g in groups]}
        if len(users) > 200:
            out["truncated"] = "only the first 200 users are shown; narrow it with search or group"
        return out

    def _me(self) -> Any:
        return (self.client.call("GET", "/api/user/current") or {}).get("id")

    def save_user(self, user_id: Any = None, *, email: Optional[str] = None, first_name: Optional[str] = None,
                  last_name: Optional[str] = None, groups: Any = None, active: Optional[bool] = None,
                  reset_link: bool = False) -> Dict[str, Any]:
        self.need("admin")
        if reset_link:
            self._secret_folder()
        body: Dict[str, Any] = {k: v for k, v in (("email", email), ("first_name", first_name),
                                                  ("last_name", last_name)) if v}
        wanted = None
        if groups is not None:
            wanted = {self.group(g)["id"] for g in _want(groups, list, "groups")} | {ALL_USERS}
        out: Dict[str, Any] = {}
        if user_id in (None, ""):
            if not email:
                raise PolicyError("a new user needs an email")
            body["user_group_memberships"] = [{"id": g} for g in sorted(wanted or {ALL_USERS})]
            user = self._change("create user", {"email": email, "groups": sorted(wanted or {ALL_USERS})},
                                lambda: self.client.call("POST", "/api/user", body=body))
            out["created"] = True
            out["note"] = ("Metabase emails an invitation if email is set up in it; otherwise the person needs a "
                           "password-reset link (reset_link)")
        else:
            number = _int_id(user_id, "user id")
            if number == self._me():
                raise PolicyError("this is the agent's own Metabase account; a person has to change it")
            if active is True:
                self._change("reactivate user", {"user": number},
                             lambda: self.client.call("PUT", f"/api/user/{number}/reactivate"))
            user = self.client.call("GET", f"/api/user/{number}") or {}
            if wanted is not None:
                before = {m.get("id"): m for m in user.get("user_group_memberships") or []}
                body["user_group_memberships"] = [before.get(g) or {"id": g} for g in sorted(wanted)]
            if body:
                user = self._change("change user", {"user": number, "fields": sorted(body),
                                                    **({"groups": sorted(wanted)} if wanted else {})},
                                    lambda: self.client.call("PUT", f"/api/user/{number}", body=body)) or user
            if active is False:
                self._change("deactivate user", {"user": number, "email": user.get("email")},
                             lambda: self.client.call("DELETE", f"/api/user/{number}", plain=True))
            if not body and active is None and not reset_link:
                raise PolicyError("nothing to change")
        names = {g["id"]: g.get("name") for g in self._groups()}
        members = [m.get("id") for m in user.get("user_group_memberships") or []]
        out.update({"id": user.get("id"), "email": user.get("email"), "name": user.get("common_name"),
                    "groups": [names.get(i, i) for i in members if i != ALL_USERS]})
        if active is not None:
            out["active"] = active
        if reset_link:
            made = self._change("password-reset link", {"user": user.get("id")}, lambda: self.client.call(
                "POST", f"/api/user/{user.get('id')}/password-reset-url")) or {}
            out["reset_link_file"] = self._secret_file(f"reset {user.get('email')}", str(made.get("password_reset_url")))
            out["reset_link_note"] = ("the link lets whoever has it set the password, so it is in that file, not here: "
                                      "a person passes it on")
        return out

    def save_group(self, group: Any = None, *, name: str = "", delete: bool = False) -> Dict[str, Any]:
        self.need("admin")
        if group in (None, ""):
            if not name:
                raise PolicyError("a new group needs a name")
            if name.strip().lower() in {str(g.get("name", "")).lower() for g in self._groups()}:
                raise PolicyError(f"there is already a group called {name!r}")
            made = self._change("create group", {"name": name},
                                lambda: self.client.call("POST", "/api/permissions/group", body={"name": name}))
            return {"created": True, "id": made.get("id"), "name": made.get("name"),
                    "note": "a new group starts with the data permissions of All Users; see metabase_get_permissions"}
        old = self.group(group)
        if old["id"] in (ALL_USERS, ADMINISTRATORS) or old.get("magic_group_type"):
            raise PolicyError(f"{old.get('name')} is one of Metabase's own groups")
        if delete:
            self.need_switch("allow_delete")
            self._change("delete group", {"group": old["id"], "name": old.get("name")},
                         lambda: self.client.call("DELETE", f"/api/permissions/group/{old['id']}", plain=True))
            return {"deleted": old.get("name"), "members_who_lost_it": old.get("member_count")}
        if not name:
            raise PolicyError("nothing to change")
        self._change("rename group", {"group": old["id"], "from": old.get("name"), "name": name},
                     lambda: self.client.call("PUT", f"/api/permissions/group/{old['id']}", body={"name": name}))
        return {"id": old["id"], "name": name}

    # ------------------------------------------------------------------ permissions
    def get_permissions(self, group: Any) -> Dict[str, Any]:
        self.need("admin")
        g = self.group(group)
        data = self.client.call("GET", f"/api/permissions/graph/group/{g['id']}") or {}
        dbs = {str(d.get("id")): d.get("name") for d in self.databases()}
        colls = self.client.call("GET", "/api/collection/graph") or {}
        back = {v: k for k, v in _COLLECTION_ACCESS.items()}
        return {"group": g.get("name"), "group_id": g["id"],
                "data": {f"{dbs[i]} (id {i})": {"view_data": p.get("view-data"),
                                               "create_queries": p.get("create-queries", "no"),
                                               **{k: v for k, v in p.items() if k not in ("view-data",
                                                                                         "create-queries")}}
                         for i, p in ((data.get("groups") or {}).get(str(g["id"])) or {}).items() if i in dbs},
                "collections": {self._collection_name(int(i) if i.isdigit() else i) + f" ({i})": back.get(a, a)
                                for i, a in ((colls.get("groups") or {}).get(str(g["id"])) or {}).items()},
                "note": "permissions add up: a person has the most any of their groups allows, All Users included"}

    def set_permissions(self, group: Any, data: Any = None, collections: Any = None) -> Dict[str, Any]:
        self.need("admin")
        g = self.group(group)
        if g["id"] == ADMINISTRATORS:
            raise PolicyError("Administrators may always do everything; Metabase does not let that change")
        gid = str(g["id"])
        db_changes: Dict[str, Any] = {}
        for item in _want(data, list, "data") or []:
            _want(item, dict, "each item of data")
            db = self.database(item.get("database"))
            change = {}
            if item.get("create_queries") is not None:
                if not isinstance(item["create_queries"], dict) and item["create_queries"] not in _QUERIES:
                    raise PolicyError(f"create_queries must be one of {', '.join(_QUERIES)}, or an object by schema")
                change["create-queries"] = item["create_queries"]
            if item.get("view_data") is not None:
                change["view-data"] = item["view_data"]
            if item.get("download") is not None:
                change["download"] = {"schemas": item["download"]}
            if not change:
                raise PolicyError("each item of data needs create_queries, view_data or download")
            db_changes[str(db["id"])] = change
        coll_changes: Dict[str, str] = {}
        for item in _want(collections, list, "collections") or []:
            _want(item, dict, "each item of collections")
            access = str(item.get("access") or "").lower()
            if access not in _COLLECTION_ACCESS:
                raise PolicyError("access must be edit, view or none")
            cid = self.collection(item.get("collection"))
            ids: List[Any] = ["root" if cid is None else cid]
            if item.get("include_subcollections") and cid is not None:
                ids += [i for i in self._all_collections() if i != cid and cid in self._collection_path(i)]
            coll_changes.update({str(i): _COLLECTION_ACCESS[access] for i in ids})
        if not db_changes and not coll_changes:
            raise PolicyError("give data and/or collections to change")
        if db_changes:
            graph = self.client.call("GET", "/api/permissions/graph") or {}
            mine = (graph.get("groups") or {}).get(gid) or {}
            merged = {i: {**mine.get(i, {}), **change} for i, change in db_changes.items()}
            self._change("change data permissions", {"group": g.get("name"), "data": db_changes},
                         lambda: self.client.call("PUT", "/api/permissions/graph", body={
                             "revision": graph.get("revision"), "groups": {gid: merged}}))
        if coll_changes:
            graph = self.client.call("GET", "/api/collection/graph") or {}
            self._change("change collection permissions", {"group": g.get("name"), "collections": coll_changes},
                         lambda: self.client.call("PUT", "/api/collection/graph", body={
                             "revision": graph.get("revision"), "groups": {gid: coll_changes}}))
        out = self.get_permissions(g["id"])
        wider = self._wider_for_all_users(g["id"], db_changes, coll_changes)
        if wider:
            out["warning"] = ("All Users allows more than this, and everyone is in All Users, so the limit has no effect "
                              "for: " + ", ".join(wider))
        return out

    def _wider_for_all_users(self, group_id: int, dbs: Dict[str, Any], colls: Dict[str, str]) -> List[str]:
        if group_id == ALL_USERS:
            return []
        out = []
        if dbs:
            graph = self.client.call("GET", f"/api/permissions/graph/group/{ALL_USERS}") or {}
            everyone = (graph.get("groups") or {}).get(str(ALL_USERS)) or {}
            names = {str(d.get("id")): d.get("name") for d in self.databases()}
            for i, change in dbs.items():
                have, want = everyone.get(i, {}).get("create-queries", "no"), change.get("create-queries")
                if have in _QUERIES and want in _QUERIES and _QUERIES.index(have) > _QUERIES.index(want):
                    out.append(f"queries on {names.get(i, i)}")
        if colls:
            graph = self.client.call("GET", "/api/collection/graph") or {}
            everyone = (graph.get("groups") or {}).get(str(ALL_USERS)) or {}
            rank = {"none": 0, "read": 1, "write": 2}
            out += [f"collection {self._collection_name(int(i) if i.isdigit() else i)}" for i, want in colls.items()
                    if rank.get(everyone.get(i, "none"), 0) > rank[want]]
        return out

    def save_api_key(self, *, name: str = "", group: Any = None, regenerate: Any = None) -> Dict[str, Any]:
        self.need("admin")
        self._secret_folder()
        if regenerate not in (None, ""):
            number = _int_id(regenerate, "API key id")
            key = next((k for k in self.client.call("GET", "/api/api-key") or [] if k.get("id") == number), None)
            if key is None:
                raise PolicyError(f"there is no API key {number}")
            self._not_admin_group(key.get("group") or {})
            made = self._change("regenerate API key", {"key": number, "name": key.get("name")},
                                lambda: self.client.call("PUT", f"/api/api-key/{number}/regenerate")) or {}
            name = str(key.get("name"))
        else:
            if not name:
                raise PolicyError("a new API key needs a name and a group")
            g = self.group(group)
            self._not_admin_group(g)
            made = self._change("create API key", {"name": name, "group": g.get("name")},
                                lambda: self.client.call("POST", "/api/api-key",
                                                         body={"name": name, "group_id": g["id"]})) or {}
        value = str(made.get("unmasked_key") or "")
        self.client.hide(value)
        return {"id": made.get("id"), "name": name, "masked": made.get("masked_key"),
                "group": (made.get("group") or {}).get("name"), "key_file": self._secret_file(f"api key {name}", value),
                "note": "the key is in that file, readable only by this computer user, not here; Metabase shows it once. "
                        "A person moves it to where it is needed and deletes the file"}

    @staticmethod
    def _not_admin_group(group: Dict[str, Any]) -> None:
        if group.get("id") == ADMINISTRATORS:
            raise PolicyError("an administrator's API key can only be made by a person, in Metabase")

    # ------------------------------------------------------------------ databases and metadata
    def save_database(self, database: Any = None, *, name: Optional[str] = None, engine: Optional[str] = None,
                      details: Any = None, action: Optional[str] = None, options: Any = None) -> Dict[str, Any]:
        self.need("admin")
        _want(details, dict, "details"), _want(options, dict, "options")
        actions = {"sync": "sync_schema", "rescan_values": "rescan_values", "discard_values": "discard_values"}
        if action and action not in actions:
            raise PolicyError(f"action must be one of {', '.join(actions)}")
        self._hide_all(details)
        body: Dict[str, Any] = dict(options or {})
        if set(body) & {"write_data_details", "settings"}:  # a writable connection, actions, persistence
            self.need_switch("allow_data_changes")
        if name:
            body["name"] = name
        out: Dict[str, Any] = {}
        if database in (None, ""):
            if not (name and engine and details):
                raise PolicyError("a new database needs a name, an engine and details")
            body.update(engine=engine, details=self.fill_secrets(details))
            if any(str(d.get("name", "")).lower() == name.lower() for d in self.databases()):
                raise PolicyError(f"there is already a database called {name!r}")
            db = self._change("add database", {"name": name, "engine": engine, "details": masked(details)},
                              lambda: self.client.call("POST", "/api/database", body=body)) or {}
            out["created"] = True
            if self.acct.databases:
                out["note"] = "this agent may query only: " + ", ".join(self.acct.databases)
        else:
            db = self.client.call("GET", f"/api/database/{self.database(database)['id']}") or {}
            if engine and engine != db.get("engine"):
                body["engine"] = engine
            if details:
                # Metabase keeps the stored password for every field sent back as its own mask.
                body["details"] = {**(db.get("details") or {}), **self.fill_secrets(details)}
            if body:
                db = self._change("change database", {"database": db.get("name"), "fields": sorted(body),
                                                      "details": masked(details)},
                                  lambda: self.client.call("PUT", f"/api/database/{db['id']}", body=body)) or db
                out["changed"] = sorted(body)
            elif not action:
                raise PolicyError("nothing to change")
        if action:
            self._change(f"{action} database", {"database": db.get("name")},
                         lambda: self.client.call("POST", f"/api/database/{db['id']}/{actions[action]}", plain=True))
            out["started"] = action
        self._dbs = None
        return {**out, "id": db.get("id"), "name": db.get("name"), "engine": db.get("engine"),
                "details": masked(db.get("details") or {})}

    def save_metadata(self, database: Any, table: Any, *, column: str = "", description: Optional[str] = None,
                      display_name: Optional[str] = None, visibility: Optional[str] = None,
                      semantic_type: Optional[str] = None, references: Any = None) -> Dict[str, Any]:
        self.need("admin")
        db = self.database(database)
        meta = self.client.call("GET", f"/api/database/{db['id']}/metadata", query={"include_hidden": "true"}) or {}
        text = str(table or "").strip().lower()
        hits = [t for t in meta.get("tables") or [] if text in (
            str(t.get("id")), str(t.get("name", "")).lower(), f"{t.get('schema')}.{t.get('name')}".lower())]
        if len(hits) != 1:
            raise PolicyError(f"{'no' if not hits else 'more than one'} table {table!r} in {db.get('name')}"
                              + (" (use schema.table or the id)" if hits else ""))
        target, body, path = hits[0], {}, f"/api/table/{hits[0]['id']}"
        if column:
            fields = [f for f in self.client.call("GET", f"/api/table/{hits[0]['id']}/query_metadata", query={
                "include_sensitive_fields": "true", "include_hidden_fields": "true"}).get("fields") or []
                      if column.strip().lower() in (str(f.get("id")), str(f.get("name", "")).lower())]
            if len(fields) != 1:
                raise PolicyError(f"no column {column!r} in table {target.get('name')}")
            target, path = fields[0], f"/api/field/{fields[0]['id']}"
            if semantic_type is not None:
                body["semantic_type"] = None if semantic_type in ("", "none") else (
                    semantic_type if semantic_type.startswith("type/") else f"type/{semantic_type}")
            if references not in (None, ""):
                body["fk_target_field_id"] = _int_id(references, "references (a field id)")
                body.setdefault("semantic_type", "type/FK")
            if visibility:
                if visibility not in ("normal", "details-only", "sensitive"):
                    raise PolicyError("a column's visibility must be normal, details-only or sensitive")
                body["visibility_type"] = visibility
        else:
            if semantic_type is not None or references not in (None, ""):
                raise PolicyError("semantic_type and references are for a column")
            if visibility:
                if visibility not in ("normal", "hidden", "technical", "cruft"):
                    raise PolicyError("a table's visibility must be normal, hidden, technical or cruft")
                body["visibility_type"] = None if visibility == "normal" else visibility
        if description is not None:
            body["description"] = description or None
        if display_name:
            body["display_name"] = display_name
        if not body:
            raise PolicyError("nothing to change")
        what = f"{hits[0].get('name')}.{target.get('name')}" if column else str(target.get("name"))
        self._change("change metadata", {"database": db.get("name"), "of": what, **body},
                     lambda: self.client.call("PUT", path, body=body))
        return {"changed": what, "database": db.get("name"), "to": body}

    # ------------------------------------------------------------------ settings
    def settings(self, search: str = "") -> Dict[str, Any]:
        self.need("admin")
        needle = search.strip().lower()
        found = [s for s in self.client.call("GET", "/api/setting") or []
                 if needle in str(s.get("key", "")).lower() or needle in str(s.get("description") or "").lower()]
        out: Dict[str, Any] = {"settings": [
            {"key": s.get("key"), "value": _short(masked(s).get("value")), "default": _short(masked(s).get("default")),
             "description": str(s.get("description") or "")[:200],
             **({"fixed_by": s.get("env_name")} if s.get("is_env_setting") else {})} for s in found[:60]],
            "count": len(found)}
        if len(found) > 60:
            out["truncated"] = "only the first 60 are shown; narrow it with search"
        return out

    def set_setting(self, key: str, value: Any) -> Dict[str, Any]:
        self.need("admin")
        self.check_setting(key)
        known = next((s for s in self.client.call("GET", "/api/setting") or [] if s.get("key") == key), None)
        if known is None:
            raise PolicyError(f"there is no setting {key!r} this Metabase user may change (metabase_settings)")
        if known.get("is_env_setting"):
            raise PolicyError(f"{key} is fixed by the server's environment ({known.get('env_name')})")
        secret = is_secret_key(key)
        if secret and isinstance(value, str) and not value.startswith("env:"):
            self.client.hide(value)
        sent = self.with_secrets(value) if secret else value
        self._change("change setting", {"key": key, "from": MASK if secret else _short(known.get("value")),
                                        "to": MASK if secret else _short(value)},
                     lambda: self.client.call("PUT", f"/api/setting/{key}", body={"value": sent}))
        return {"changed": key, "from": MASK if secret else _short(known.get("value")),
                "to": MASK if secret else _short(value)}

    def check_setting(self, key: str) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9?!-]*", key or ""):
            raise PolicyError(f"{key!r} is not the name of a setting")
        if _SHARING_SETTING.search(key):
            self.need_switch("allow_sharing")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _short(value: Any) -> Any:
    text = str(value)
    return value if len(text) <= 300 else text[:300] + "…"


def _schedule(given: Any) -> Dict[str, Any]:
    _want(given, dict, "schedule")
    given = dict(given or {})
    out = {"every": str(given.pop("every", "")).lower(), "hour": _between(given.pop("hour", None), 8, 0, 23, "hour"),
           "day": str(given.pop("day", None) or "mon").lower()[:3], "week": given.pop("week_of_month", None) or "first"}
    if out["every"] not in ("hour", "day", "week", "month"):
        raise PolicyError("schedule.every must be hour, day, week or month")
    if out["day"] not in _DAYS:
        raise PolicyError(f"schedule.day must be one of {', '.join(_DAYS)}")
    if out["week"] not in ("first", "last"):
        raise PolicyError("schedule.week_of_month must be first or last")
    if given:
        raise PolicyError(f"schedule has no {', '.join(given)}")
    return out


def _cron(given: Any) -> str:
    """Metabase's Quartz form: second minute hour day-of-month month day-of-week year."""
    s = _schedule(given)
    day = _DAYS.index(s["day"]) + 1
    return {"hour": "0 0 * * * ? *", "day": f"0 0 {s['hour']} * * ? *", "week": f"0 0 {s['hour']} ? * {day} *",
            "month": f"0 0 {s['hour']} ? * {day}{'#1' if s['week'] == 'first' else 'L'} *"}[s["every"]]


def _pulse_schedule(given: Any) -> Dict[str, Any]:
    s = _schedule(given)
    return {"schedule_type": {"hour": "hourly", "day": "daily", "week": "weekly", "month": "monthly"}[s["every"]],
            "schedule_hour": None if s["every"] == "hour" else s["hour"],
            "schedule_day": s["day"] if s["every"] in ("week", "month") else None,
            "schedule_frame": s["week"] if s["every"] == "month" else None}


def _handler(handler: Dict[str, Any]) -> Dict[str, Any]:
    return {"channel": str(handler.get("channel_type", "")).replace("channel/", ""),
            "recipients": [(r.get("details") or {}).get("value") or (r.get("user") or {}).get("email")
                           or r.get("user_id") for r in handler.get("recipients") or []]}


def _subscription(p: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": p.get("id"), "name": p.get("name"), "dashboard_id": p.get("dashboard_id"),
            "active": not p.get("archived"), "to": [
                {"channel": c.get("channel_type"), "every": c.get("schedule_type"), "hour": c.get("schedule_hour"),
                 "day": c.get("schedule_day"), "recipients": [r.get("email") or r.get("id")
                                                              for r in c.get("recipients") or []]
                 or (c.get("details") or {}).get("channel")} for c in p.get("channels") or []]}


__all__ = ["Metabase", "masked", "is_secret_key", "MASK", "ADMINISTRATORS"]
