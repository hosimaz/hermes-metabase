"""Tool schemas: what the model reads to decide when and how to call each tool."""
from __future__ import annotations

from typing import Any, Dict, List


def _schema(name: str, description: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}}


_DB = {"type": "string", "description": "Database name or id (see metabase_list_databases). May be omitted when "
                                        "the agent may use only one database."}
_ROWS = {"type": "integer", "description": "Most rows to return (capped by the agent's settings)."}
_PARAMS = {"type": "object", "description": "Filter values by parameter name, e.g. {\"min\": 100, "
                                            "\"region\": \"EU\"}."}

_ID = {"type": "integer"}
_STR = {"type": "string"}
_BOOL = {"type": "boolean"}
_OBJ = {"type": "object"}
_COLLECTION = {"type": "string", "description": "Collection name, path (\"Sales/Reports\"), id, or \"root\". May be "
                                                "omitted when the agent may write only one."}
_QUERY = {"type": "object", "description": (
    "A query-builder query with table and field ids from metabase_get_schema, e.g. {\"source-table\": 12, "
    "\"aggregation\": [[\"sum\", [\"field\", 78, null]]], \"breakout\": [[\"field\", 80, {\"temporal-unit\": "
    "\"month\"}]], \"filter\": [\"=\", [\"field\", 77, null], \"paid\"], \"order-by\": [[\"desc\", [\"aggregation\", 0]]], "
    "\"limit\": 10}. \"source-table\": \"card__42\" builds on saved question or model 42.")}
_SCHEDULE = {"type": "object", "description": (
    "When, in Metabase's report time zone: {\"every\": \"hour\"|\"day\"|\"week\"|\"month\", \"hour\": 8, \"day\": "
    "\"mon\", \"week_of_month\": \"first\"|\"last\"}.")}
_RECIPIENTS = {"type": "array", "items": {"type": "string"}, "description": (
    "Email addresses or Metabase user ids. Replaces the current list.")}
_KIND = {"type": "string", "enum": ["question", "dashboard"]}
_NEW = "Omit to create one."


def _id(what: str) -> Dict[str, Any]:
    return {"type": "integer", "description": f"The {what} to change. {_NEW}"}


SCHEMAS = {
    "metabase_status": _schema(
        "metabase_status", "Which Metabase server and user this agent uses, which databases and collections it may "
        "use, whether it may run its own SQL, and any configuration warnings."
        " METABASE_API_KEY and METABASE_PASSWORD are empty in the terminal: even if a skill says "
        "to call Metabase with them, use these tools, or `hermes metabase …` in the terminal.", {}, []),
    "metabase_search": _schema(
        "metabase_search", "Search Metabase for saved questions, models, metrics, dashboards and tables by name or "
        "description. Start here to find an existing answer before writing SQL.",
        {"query": {"type": "string"},
         "types": {"type": "array", "items": {"type": "string",
                                               "enum": ["question", "model", "metric", "dashboard", "table"]},
                   "description": "Only these kinds (default: all)."}}, ["query"]),
    "metabase_list_databases": _schema(
        "metabase_list_databases", "The databases this agent may query: id, name, engine, and whether it may run "
        "SQL on it.", {}, []),
    "metabase_get_schema": _schema(
        "metabase_get_schema", "Tables and columns of a database (ids, types, foreign keys, descriptions), to "
        "write correct SQL and queries. Pass table to see one table when the database is large.",
        {"database": _DB, "table": {"type": "string", "description": "Only tables whose name contains this."}}, []),
    "metabase_run_sql": _schema(
        "metabase_run_sql", "Run one read-only SQL query (SELECT/WITH) on a database and return the rows. Writes, "
        "several statements and session changes are refused. Aggregate in SQL rather than pulling many rows.",
        {"database": _DB, "sql": {"type": "string"}, "max_rows": _ROWS}, ["sql"]),
    "metabase_list_questions": _schema(
        "metabase_list_questions", "Saved questions (and models) this agent may run: id, name, description, "
        "collection, SQL or query builder.",
        {"name": {"type": "string", "description": "Only names containing this."},
         "collection": {"type": "string", "description": "Only this collection (name or id), sub-collections "
                                                         "included."}}, []),
    "metabase_get_question": _schema(
        "metabase_get_question", "A saved question's definition: its SQL (or query-builder query), parameters and "
        "result columns.", {"id": {"type": "integer"}}, ["id"]),
    "metabase_run_question": _schema(
        "metabase_run_question", "Run a saved question, with optional parameter values, and return the rows. "
        "Prefer this to writing SQL when a question already answers it: its numbers match what people see.",
        {"id": {"type": "integer"}, "parameters": _PARAMS, "max_rows": _ROWS}, ["id"]),
    "metabase_get_dashboard": _schema(
        "metabase_get_dashboard", "A dashboard's cards (question ids, place, connected filters), tabs, texts and "
        "filters.",
        {"id": {"type": "integer"}}, ["id"]),
    "metabase_run_dashboard": _schema(
        "metabase_run_dashboard", "Run a dashboard's cards (at most 10 per call) with optional filter values, as "
        "the dashboard shows them. Pass question_ids to run only some cards.",
        {"id": {"type": "integer"}, "parameters": _PARAMS,
         "question_ids": {"type": "array", "items": {"type": "integer"}}, "max_rows": _ROWS}, ["id"]),
    "metabase_list_collections": _schema(
        "metabase_list_collections", "The collections (folders) this agent may use, and whether it may write in each. "
        "With collection: what is in that one.",
        {"collection": {"type": "string", "description": "Name, path, id, \"root\" or \"trash\"."}}, []),
    "metabase_run_query": _schema(
        "metabase_run_query", "Run a query-builder query without saving it, and return the rows. Use it to try a query "
        "before saving it as a question, model or metric. For SQL use metabase_run_sql.",
        {"query": _QUERY, "database": _DB, "max_rows": _ROWS}, ["query"]),
    "metabase_history": _schema(
        "metabase_history", "Who changed a question or dashboard, when and what. With revert_to (a revision number from "
        "the list) it puts that version back.",
        {"type": _KIND, "id": _ID, "revert_to": _ID}, ["type", "id"]),
    "metabase_save_question": _schema(
        "metabase_save_question", "Create or change a saved question, model or metric. Give sql (one reading statement) "
        "or query. Only what you give is changed. Try the query first (metabase_run_sql, metabase_run_query), and "
        "look for an existing question before creating one.",
        {"id": _id("question"), "name": _STR, "description": _STR, "collection": _COLLECTION,
         "type": {"type": "string", "enum": ["question", "model", "metric"], "description": "A metric needs a query "
                                                                                            "with one aggregation."},
         "database": _DB, "sql": {"type": "string", "description": "May use {{variables}}, optional [[clauses]], "
                                                                   "{{#42}} and {{snippet: name}}."},
         "query": _QUERY,
         "variables": {"type": "object", "description": (
             "The SQL's variables by name: {\"min\": {\"type\": \"text\"|\"number\"|\"date\"|\"boolean\", \"label\": "
             "\"Min\", \"default\": 5, \"required\": true}}. A field filter: {\"type\": \"dimension\", \"field_id\": "
             "78, \"widget\": \"date/all-options\"}, written in SQL as WHERE {{name}}.")},
         "display": {"type": "string", "description": "table, bar, line, area, row, pie, scalar, smartscalar, combo, "
                                                      "pivot, funnel, scatter, waterfall, gauge, progress, map…"},
         "visualization_settings": {"type": "object", "description": (
             "Chart settings, merged with the current ones, e.g. {\"graph.dimensions\": [\"month\"], "
             "\"graph.metrics\": [\"revenue\"], \"graph.y_axis.title_text\": \"EUR\"}. Names are result columns.")},
         "allow_duplicate": _BOOL}, []),
    "metabase_save_dashboard": _schema(
        "metabase_save_dashboard", "Create or change a dashboard. operations are applied in order and saved at once; "
        "what they do not name stays as it is. Read the dashboard first (metabase_get_dashboard) for its dashcard ids.",
        {"id": _id("dashboard"), "name": _STR, "description": _STR, "collection": _COLLECTION,
         "width": {"type": "string", "enum": ["fixed", "full"]}, "auto_apply_filters": _BOOL,
         "operations": {"type": "array", "items": {"type": "object"}, "description": (
             "Each {\"op\": …}. The grid is 24 columns wide; without row and col a card goes to the next free place. "
             "add_card {card_id, title?, tab?, row?, col?, width?, height?, settings?, ref?, filters?: {filter: field id "
             "or SQL variable}} · add_text {text (Markdown), heading?: true, tab?, row?, col?, width?, height?} · "
             "update_card {dashcard_id, row?, col?, width?, height?, tab?, title?, text?, settings?, card_id?, series?: "
             "[question ids]} · remove_card {dashcard_id} · add_tab {name} · rename_tab {tab, name} · remove_tab {tab, "
             "with_cards?} · add_filter {name, type, default?, required?} (type: string/=, string/contains, number/=, "
             "number/between, date/all-options, date/range, date/month-year, temporal-unit, id, boolean/=…) · "
             "update_filter {filter, name?, type?, default?} · remove_filter {filter} · connect_filter {filter, "
             "dashcard_id, field_id or variable} · disconnect_filter {filter, dashcard_id}. dashcard_id may be the ref "
             "of a card added in the same call.")},
         "allow_duplicate": _BOOL}, []),
    "metabase_save_collection": _schema(
        "metabase_save_collection", "Create, rename, describe or move a collection (folder).",
        {"id": _id("collection"), "name": _STR, "description": _STR,
         "parent": {"type": "string", "description": "The collection to put it in: name, path, id or \"root\"."},
         "allow_duplicate": _BOOL}, []),
    "metabase_trash": _schema(
        "metabase_trash", "Move a question (also model, metric), dashboard or collection to the trash, or restore it. "
        "A collection takes everything in it along. Say what will go, and make sure the person wants it. delete is "
        "permanent, works only on what is in the trash, and may be turned off.",
        {"type": {"type": "string", "enum": ["question", "dashboard", "collection"]}, "id": _ID,
         "action": {"type": "string", "enum": ["trash", "restore", "delete"]}}, ["type", "id"]),
    "metabase_copy": _schema(
        "metabase_copy", "Copy a question or dashboard into a collection. A dashboard's copy shows the same questions, "
        "unless copy_questions is true. Copy before trying something on a dashboard people use.",
        {"type": _KIND, "id": _ID, "name": _STR, "collection": _COLLECTION, "copy_questions": _BOOL}, ["type", "id"]),
    "metabase_api_docs": _schema(
        "metabase_api_docs", "Find an operation of this Metabase server's API that no other tool covers (timelines and "
        "events, segments, SQL snippets, bookmarks, verification, moving many questions, caching, transforms…). With "
        "search: the matching operations; with path: its parameters and body.",
        {"search": {"type": "string", "description": "Words that must all occur, e.g. \"timeline event\"."},
         "path": {"type": "string", "description": "e.g. /api/timeline-event/{id}"},
         "method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]}}, []),
    "metabase_api": _schema(
        "metabase_api", "Call one operation of Metabase's API. Use another metabase_ tool when one fits, and read the "
        "operation in metabase_api_docs first. PUT may replace whole lists: read the item, then send it back changed.",
        {"method": {"type": "string", "enum": ["GET", "POST", "PUT", "DELETE"]},
         "path": {"type": "string", "description": "With the ids filled in, e.g. /api/timeline/3"},
         "query": _OBJ, "body": {"type": "object"},
         "fields": {"type": "array", "items": {"type": "string"}, "description": (
             "Only these fields of the answer, or of each item in it, e.g. [\"id\", \"name\", \"creator.email\"].")}},
        ["method", "path"]),
    "metabase_list_deliveries": _schema(
        "metabase_list_deliveries", "The alerts on questions and the scheduled subscriptions to dashboards: when they "
        "are sent and to whom.", {"question_id": _ID, "dashboard_id": _ID}, []),
    "metabase_save_alert": _schema(
        "metabase_save_alert", "Create or change an alert: Metabase runs the question on a schedule and sends the result. "
        "This sends data to the people named; only name recipients the person asked for.",
        {"id": _id("alert"), "question_id": _ID,
         "send_when": {"type": "string", "enum": ["has_result", "goal_above", "goal_below"],
                       "description": "The goal ones need a goal line on the question's chart."},
         "once": {"type": "boolean", "description": "Stop after the first time."}, "schedule": _SCHEDULE,
         "recipients": _RECIPIENTS, "slack_channel": _STR, "active": _BOOL}, []),
    "metabase_save_subscription": _schema(
        "metabase_save_subscription", "Create or change a subscription: Metabase sends a dashboard on a schedule. "
        "This sends data to the people named; only name recipients the person asked for.",
        {"id": _id("subscription"), "dashboard_id": _ID, "name": _STR, "schedule": _SCHEDULE,
         "recipients": _RECIPIENTS, "slack_channel": _STR, "skip_if_empty": _BOOL, "active": _BOOL}, []),
    "metabase_public_link": _schema(
        "metabase_public_link", "Make (or remove) a link to a question or dashboard that anyone can open without signing "
        "in. Only when a person asked for a public link.", {"type": _KIND, "id": _ID, "remove": _BOOL},
        ["type", "id"]),
    "metabase_list_people": _schema(
        "metabase_list_people", "Metabase's users (email, groups, last login) and its groups.",
        {"search": _STR, "group": {"type": "string", "description": "Only members of this group (name or id)."},
         "inactive": {"type": "boolean", "description": "Deactivated users too."}}, []),
    "metabase_save_user": _schema(
        "metabase_save_user", "Create, change, deactivate or reactivate a Metabase user. Never handles a password: "
        "reset_link writes a password-reset link to a private file for a person to pass on.",
        {"id": _id("user"), "email": _STR, "first_name": _STR, "last_name": _STR,
         "groups": {"type": "array", "items": {"type": "string"}, "description": (
             "All groups the user should be in (names or ids); the others are taken away. All Users is implied. "
             "Administrators may do everything.")},
         "active": _BOOL, "reset_link": _BOOL}, []),
    "metabase_save_group": _schema(
        "metabase_save_group", "Create, rename or delete a permission group. Its members and rights are set with "
        "metabase_save_user and metabase_set_permissions.",
        {"group": {"type": "string", "description": f"The group to change (name or id). {_NEW}"}, "name": _STR,
         "delete": _BOOL}, []),
    "metabase_get_permissions": _schema(
        "metabase_get_permissions", "What a group may do: its data permissions per database and its access to "
        "collections.", {"group": {"type": "string", "description": "Name or id."}}, ["group"]),
    "metabase_set_permissions": _schema(
        "metabase_set_permissions", "Change what a group may do. Only what you name changes. It affects every member at "
        "once; All Users is everybody.",
        {"group": {"type": "string", "description": "Name or id."},
         "data": {"type": "array", "items": {"type": "object"}, "description": (
             "[{\"database\": \"Shop\", \"create_queries\": \"no\"|\"query-builder\"|\"query-builder-and-native\"}]. Also "
             "view_data (\"unrestricted\"; \"blocked\" on paid plans) and download (\"full\", \"limited\", \"none\").")},
         "collections": {"type": "array", "items": {"type": "object"}, "description": (
             "[{\"collection\": \"Finance\", \"access\": \"edit\"|\"view\"|\"none\", \"include_subcollections\": true}].")}},
        ["group"]),
    "metabase_save_api_key": _schema(
        "metabase_save_api_key", "Create an API key in a group, or regenerate one (the old one stops working). The key is "
        "written to a private file for a person, never shown.",
        {"name": _STR, "group": {"type": "string", "description": "Name or id; not Administrators."},
         "regenerate": {"type": "integer", "description": "The id of the key to regenerate."}}, []),
    "metabase_save_database": _schema(
        "metabase_save_database", "Connect Metabase to a database, change a connection, or start a schema sync or a "
        "rescan of filter values. Give a password by name, never in the clear: \"env:METABASE_SECRET_SHOP\", a secret a "
        "person put in this Hermes profile.",
        {"database": {"type": "string", "description": f"The database to change (name or id). {_NEW}"}, "name": _STR,
         "engine": {"type": "string", "description": "postgres, mysql, clickhouse, bigquery-cloud-sdk, snowflake…"},
         "details": {"type": "object", "description": (
             "e.g. {\"host\": \"db.example.com\", \"port\": 5432, \"dbname\": \"shop\", \"user\": \"metabase\", "
             "\"password\": \"env:METABASE_SECRET_SHOP\", \"ssl\": true}. Use a database user that can only read.")},
         "action": {"type": "string", "enum": ["sync", "rescan_values", "discard_values"]},
         "options": {"type": "object", "description": "Other fields of the API, e.g. {\"auto_run_queries\": false}."}}, []),
    "metabase_save_metadata": _schema(
        "metabase_save_metadata", "Describe a table or column for everyone who uses Metabase: display name, description, "
        "visibility, what a column means, what it references.",
        {"database": _DB, "table": {"type": "string", "description": "Name, schema.name or id."},
         "column": {"type": "string", "description": "Name or id; omit for the table itself."},
         "description": _STR, "display_name": _STR,
         "visibility": {"type": "string", "description": "Table: normal, hidden, technical, cruft. Column: normal, "
                                                         "details-only, sensitive (left out everywhere)."},
         "semantic_type": {"type": "string", "description": "PK, FK, Category, Name, Email, Currency, Latitude, "
                                                            "CreationTimestamp…; \"none\" to clear."},
         "references": {"type": "integer", "description": "The field id a foreign key points to."}}, ["table"]),
    "metabase_settings": _schema(
        "metabase_settings", "Look up Metabase's admin settings (search), or change one (key and value). Changes apply "
        "to everybody at once. Secret values are hidden, and are set by name: \"env:METABASE_SECRET_SMTP\".",
        {"search": _STR, "key": _STR, "value": {"description": "The new value; null puts the default back."}}, []),
}
