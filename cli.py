"""``hermes metabase …``: this profile's Metabase account, from a shell.

For the operator (``setup``, ``status``) and for the agent's terminal and the
coding sub-agents it starts (Claude Code, Codex, …), which need real schemas and
sample rows while they write code. ``call`` runs any of the agent's tools with its
arguments as JSON, so what the agent may build or manage, it may from here too. It runs inside Hermes, so the account is the
one of the profile it runs under (``hermes -p <profile> metabase …``, or the
profile whose terminal runs it), read the same way the tools read it. The
credential never appears on a command line, in output or in errors. ``--out``
writes a full result to a file instead of the screen.

Exit codes: 0 ok · 1 Metabase/API error · 2 usage · 4 not allowed by this
agent's settings or rules · 5 not configured · 6 the query failed (fix the SQL).
"""
from __future__ import annotations

import argparse
import getpass
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import account, tools
from .api import Metabase
from .client import VERSION, MetabaseError
from .ops import PolicyError

_EXIT_BY_KIND = {"not_allowed": 4, "not_configured": 5, "query_failed": 6}
EXIT_ERROR, EXIT_USAGE, EXIT_POLICY, EXIT_CONFIG, EXIT_QUERY = 1, 2, 4, 5, 6
PLUGIN_DIR = Path(__file__).resolve().parent
SUBAGENT_SKILL_DIR = PLUGIN_DIR / "subagent-skills" / "metabase"
SUBAGENT_SKILL_NAME = "metabase-data"
_MARKER = "source: hermes-metabase"


def _emit(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n")


def _params(pairs: Optional[List[str]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise PolicyError(f"--param takes name=value, got {pair!r}")
        name, _, value = pair.partition("=")
        try:
            out[name.strip()] = json.loads(value)
        except ValueError:
            out[name.strip()] = value
    return out


def _sql(a: argparse.Namespace) -> str:
    if a.query:
        return a.query
    if a.file:
        return sys.stdin.read() if a.file == "-" else Path(a.file).expanduser().read_text(encoding="utf-8")
    raise PolicyError("give the SQL with --query or --file ('-' = stdin)")


def build_parser(p: Optional[argparse.ArgumentParser] = None) -> argparse.ArgumentParser:
    """The ``hermes metabase`` command tree (on ``p``, or a standalone parser for tests)."""
    p = p or argparse.ArgumentParser(prog="hermes metabase")
    p.description = ("Metabase for this Hermes profile. Use `hermes -p <profile> metabase …` for another "
                     "profile.")
    p.epilog = "Exit codes: 0 ok, 1 error, 2 usage, 4 not allowed, 5 not configured, 6 the query failed."
    sub = p.add_subparsers(dest="metabase_command")

    sub.add_parser("setup", help="configure this profile's Metabase account")
    s = sub.add_parser("install-subagent-skill", help="copy the sub-agent skill for Claude Code / Codex")
    s.add_argument("--dest", action="append", help="skills folder (repeatable; default ~/.claude/skills)")
    s.add_argument("--force", action="store_true", help="replace a metabase-data skill this plugin did not install")
    s = sub.add_parser("status", help="server, user, databases, collections and warnings")
    s.add_argument("--json", action="store_true")
    sub.add_parser("version")

    sub.add_parser("databases", help="databases this agent may query")
    s = sub.add_parser("schema", help="tables and columns of a database")
    s.add_argument("database", nargs="?", default="", help="name or id (optional when only one is allowed)")
    s.add_argument("--table", default="", help="only tables whose name contains this")
    s = sub.add_parser("search", help="find questions, models, dashboards and tables")
    s.add_argument("query")
    s.add_argument("--type", action="append", choices=["question", "model", "metric", "dashboard", "table"])

    s = sub.add_parser("sql", help="run one read-only SQL query")
    s.add_argument("--db", default="", help="database name or id")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--query", help="the SQL")
    g.add_argument("--file", help="a file with the SQL ('-' = stdin)")
    s.add_argument("--max-rows", type=int)
    s.add_argument("--out", help="write the full result to this file instead (up to export_rows rows)")
    s.add_argument("--format", choices=["csv", "json"], default="csv")

    s = sub.add_parser("questions", help="saved questions this agent may run")
    s.add_argument("--name", default="")
    s.add_argument("--collection", default="")
    s = sub.add_parser("question", help="a saved question's definition")
    s.add_argument("id")
    s = sub.add_parser("run-question", help="run a saved question")
    s.add_argument("id")
    s.add_argument("--param", action="append", metavar="NAME=VALUE")
    s.add_argument("--max-rows", type=int)
    s.add_argument("--out", help="write the full result to this file instead")
    s.add_argument("--format", choices=["csv", "json"], default="csv")

    s = sub.add_parser("dashboard", help="a dashboard's cards and filters")
    s.add_argument("id")
    s = sub.add_parser("run-dashboard", help="run a dashboard's cards")
    s.add_argument("id")
    s.add_argument("--param", action="append", metavar="FILTER=VALUE")
    s.add_argument("--question", action="append", type=int, help="only these question ids")

    s = sub.add_parser("tools", help="the tools this agent has now, for `call`")
    s.add_argument("name", nargs="?", default="", help="show one tool's arguments")
    s = sub.add_parser("call", help="run one of the agent's tools, e.g. `call save-dashboard --file dash.json`")
    s.add_argument("tool", help="a name from `hermes metabase tools`")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--args", dest="tool_args", help="the arguments, a JSON object")
    g.add_argument("--file", help="a file with the arguments as JSON ('-' = stdin)")
    return p


def run_args(args: argparse.Namespace) -> int:
    cmd = getattr(args, "metabase_command", None) or "status"
    if cmd == "version":
        print(VERSION)
        return 0
    if cmd == "setup":
        return cmd_setup()
    if cmd == "install-subagent-skill":
        dests = [Path(d) for d in (args.dest or [str(Path.home() / ".claude" / "skills")])]
        return cmd_install_subagent_skill(dests, force=args.force)
    if cmd in ("tools", "call"):
        return cmd_tools(args.name) if cmd == "tools" else cmd_call(args.tool, args.tool_args, args.file)
    try:
        m = Metabase(account.require(), via="cli")
        return _dispatch(m, cmd, args)
    except account.ConfigError as exc:
        print(f"hermes metabase: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except PolicyError as exc:
        print(f"hermes metabase: not allowed: {exc}", file=sys.stderr)
        return EXIT_POLICY
    except MetabaseError as exc:
        print(f"hermes metabase: {exc}", file=sys.stderr)
        return EXIT_QUERY if exc.query_error else EXIT_ERROR
    except OSError as exc:
        print(f"hermes metabase: {exc}", file=sys.stderr)
        return EXIT_ERROR


def run(argv: Optional[List[str]] = None) -> int:
    """Parse and run (tests)."""
    return run_args(build_parser().parse_args(argv))


def handle(args: argparse.Namespace) -> None:
    """``hermes metabase`` entry point. Hermes ignores a command's return value, so exit with it."""
    rc = run_args(args)
    if rc:
        sys.exit(rc)


def _dispatch(m: Metabase, cmd: str, a: argparse.Namespace) -> int:
    if cmd == "status":
        st = m.status()
        if getattr(a, "json", False):
            _emit(st)
        else:
            for k, v in st.items():
                if isinstance(v, list):
                    v = "\n" + "\n".join(f"  - {i}" for i in v) if k == "warnings" else \
                        ", ".join(json.dumps(i, default=str) if isinstance(i, dict) else str(i) for i in v)
                print(f"{k + ':':16} {v}")
    elif cmd == "databases":
        _emit(m.list_databases())
    elif cmd == "schema":
        _emit(m.schema(a.database, a.table))
    elif cmd == "search":
        models = [{"question": "card", "model": "dataset"}.get(t, t) for t in a.type or []] or None
        _emit(m.search(a.query, models))
    elif cmd == "sql":
        if a.out:
            _emit(m.export_sql(a.db, _sql(a), Path(a.out), a.format))
        else:
            _emit(m.run_sql(a.db, _sql(a), a.max_rows))
    elif cmd == "questions":
        _emit(m.list_questions(a.name, a.collection))
    elif cmd == "question":
        _emit(m.get_question(a.id))
    elif cmd == "run-question":
        if a.out:
            _emit(m.export_question(a.id, _params(a.param), Path(a.out), a.format))
        else:
            _emit(m.run_question(a.id, _params(a.param), a.max_rows))
    elif cmd == "dashboard":
        _emit(m.get_dashboard(a.id))
    elif cmd == "run-dashboard":
        _emit(m.run_dashboard(a.id, _params(a.param), a.question))
    else:  # pragma: no cover - argparse rejects unknown commands
        return EXIT_USAGE
    return 0


# --------------------------------------------------------------------------- #
# the agent's tools from a shell
# --------------------------------------------------------------------------- #
def _tool(name: str):
    wanted = "metabase_" + name.strip().lower().replace("-", "_").replace("metabase_", "", 1)
    return next((t for t in tools.TOOLS if t[0] == wanted), None)


def cmd_tools(name: str = "") -> int:
    from .schemas import SCHEMAS
    if name:
        tool = _tool(name)
        if tool is None:
            print(f"hermes metabase: there is no tool {name!r}", file=sys.stderr)
            return EXIT_USAGE
        _emit({"tool": tool[0], "available": tool[2](), "about": SCHEMAS[tool[0]]["description"],
               "arguments": SCHEMAS[tool[0]]["parameters"]})
        return 0
    if account.resolve() is None:
        print(f"hermes metabase: {account.not_configured_message()}", file=sys.stderr)
        return EXIT_CONFIG
    _emit([{"tool": t[0][len("metabase_"):].replace("_", "-"), "about": SCHEMAS[t[0]]["description"].split(". ")[0]}
           for t in tools.TOOLS if t[2]()])
    return 0


def cmd_call(name: str, args: Optional[str], file: Optional[str]) -> int:
    tool = _tool(name)
    if tool is None:
        print(f"hermes metabase: there is no tool {name!r} (see `hermes metabase tools`)", file=sys.stderr)
        return EXIT_USAGE
    try:
        if file:
            args = sys.stdin.read() if file == "-" else Path(file).expanduser().read_text(encoding="utf-8")
        given = json.loads(args or "{}")
        if not isinstance(given, dict):
            raise ValueError("a JSON object is needed")
    except (ValueError, OSError) as exc:
        print(f"hermes metabase: the arguments could not be read: {exc}", file=sys.stderr)
        return EXIT_USAGE
    token = tools.VIA.set("cli")
    try:
        out = json.loads(tool[1](given))
    finally:
        tools.VIA.reset(token)
    if isinstance(out, dict) and set(out) == {"error", "kind"}:
        print(f"hermes metabase: {out['error']}", file=sys.stderr)
        return _EXIT_BY_KIND.get(out["kind"], EXIT_ERROR)
    _emit(out)
    return 0


# --------------------------------------------------------------------------- #
# setup
# --------------------------------------------------------------------------- #
def _save_secret(name: str, value: str) -> bool:
    """Store a secret in the active profile's .env with Hermes' own writer."""
    try:
        from hermes_cli.config import save_env_value
    except Exception:
        return False
    try:
        save_env_value(name, value)
        return True
    except Exception as exc:
        print(f"could not save {name}: {exc}", file=sys.stderr)
        return False


def _ask_access() -> Optional[str]:
    current = _current_access()
    print("\nWhat may this agent do in Metabase?")
    print("  read     look and run only")
    print("  content  also create, change and trash questions, dashboards and collections")
    print("  admin    also people, groups, permissions, databases, metadata and settings")
    level = input(f"Access [read/content/admin] ({current}): ").strip().lower() or current
    if level not in account.ACCESS_LEVELS:
        print("Access must be read, content or admin.", file=sys.stderr)
        return None
    return level


def _current_access() -> str:
    acct = account.resolve()
    return acct.access if acct is not None else account.SETTINGS["access"]["default"]


def cmd_setup() -> int:
    ctx = account._CTX
    if ctx is None or not callable(getattr(ctx, "set_config", None)):
        print("hermes metabase setup must run inside Hermes (`hermes [-p <profile>] metabase setup`).",
              file=sys.stderr)
        return EXIT_CONFIG
    print(f"Metabase account for the Hermes profile '{account.profile_name()}'")
    print("Best: an API key (Admin -> Settings -> Authentication -> API keys) in a group that may see only the")
    print("databases and collections this agent needs. Otherwise a Metabase user of its own. (An admin's key only")
    print("for an agent that is to administer Metabase.)")
    print("Connect Metabase to your databases with a READ-ONLY database user: Metabase runs any SQL it is given.\n")
    url = input("Metabase URL (e.g. https://metabase.example.com): ").strip().rstrip("/")
    if not url.startswith(("https://", "http://")):
        print("The URL must start with https://", file=sys.stderr)
        return EXIT_USAGE
    how = (input("Sign in with an API key or a password? [key/password] (key): ").strip().lower() or "key")
    secrets: Dict[str, str] = {}
    if how.startswith("p"):
        username = input("Username (email): ").strip()
        password = getpass.getpass("Password (hidden): ").strip()
        if not username or not password:
            print("A username and a password are required.", file=sys.stderr)
            return EXIT_USAGE
        ctx.set_config("username", username)
        secrets[account.PASSWORD_ENV] = password
    else:
        ctx.set_config("username", "")
        key = getpass.getpass("API key (hidden; empty keeps the current one): ").strip()
        if key:
            secrets[account.KEY_ENV] = key
    dbs = input("Databases it may query (names or ids, comma-separated; empty = all its user can query): ").strip()
    cols = input("Collections it may use (names or ids; empty = all its user can see): ").strip()
    level = _ask_access()
    if level is None:
        return EXIT_USAGE
    ctx.set_config("access", level)
    ctx.set_config("url", url)
    ctx.set_config("databases", dbs)
    ctx.set_config("collections", cols)
    for name, value in secrets.items():
        if not _save_secret(name, value):
            print(f"\nSet {name} in this profile's .env yourself (or in the Desktop app's plugin settings); it was "
                  "not saved.", file=sys.stderr)
            return EXIT_CONFIG
    acct = account.resolve()
    if acct is None or not acct.has_credentials:
        print(f"No credential yet: set {account.KEY_ENV} (or username + {account.PASSWORD_ENV}).", file=sys.stderr)
        return EXIT_CONFIG
    print("\nSaved: settings in plugins.entries.metabase.settings, the credential in this profile's .env.")
    print("More switches, all in plugins.entries.metabase.settings (`hermes config set … true|false`):")
    print("  allow_sql           its own SQL and queries (on)")
    print("  allow_sharing       alerts, subscriptions, public links (off)")
    print("  allow_data_changes  actions, transforms, model persistence (off)")
    print("  allow_delete        delete permanently, not only to the trash (off)")
    print("Testing...\n")
    return run(["status"])


def cmd_install_subagent_skill(dests: List[Path], force: bool = False) -> int:
    for dest in dests:
        target = dest.expanduser() / SUBAGENT_SKILL_NAME
        if target.exists():
            skill = target / "SKILL.md"
            ours = skill.exists() and _MARKER in skill.read_text(encoding="utf-8", errors="replace")
            if not ours and not force:
                print(f"{target} exists and was not installed by this plugin; leaving it alone "
                      "(re-run with --force to replace it)", file=sys.stderr)
                return EXIT_ERROR
            shutil.rmtree(target)
        shutil.copytree(SUBAGENT_SKILL_DIR, target)
        print(f"installed {target}")
    return 0
