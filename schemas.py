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

SCHEMAS = {
    "metabase_status": _schema(
        "metabase_status", "Which Metabase server and user this agent uses, which databases and collections it may "
        "use, whether it may run its own SQL, and any configuration warnings.", {}, []),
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
        "metabase_get_schema", "Tables and columns of a database (types, foreign keys, descriptions), to write "
        "correct SQL. Pass table to see one table when the database is large.",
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
        "metabase_get_dashboard", "A dashboard's cards (question ids) and filters.",
        {"id": {"type": "integer"}}, ["id"]),
    "metabase_run_dashboard": _schema(
        "metabase_run_dashboard", "Run a dashboard's cards (at most 10 per call) with optional filter values, as "
        "the dashboard shows them. Pass question_ids to run only some cards.",
        {"id": {"type": "integer"}, "parameters": _PARAMS,
         "question_ids": {"type": "array", "items": {"type": "integer"}}, "max_rows": _ROWS}, ["id"]),
}
