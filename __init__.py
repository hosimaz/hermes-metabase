"""Metabase plugin for Hermes Agent: registration.

Gives each Hermes profile its own Metabase account: agent tools to find and run
saved questions and dashboards, read schemas and run read-only SQL; to build
questions, dashboards and collections (unless ``access`` is ``read``); and, where a
profile's settings allow it, to send alerts and subscriptions and administer
Metabase. All under database and
collection allowlists, with bounded results and an audit log; and ``hermes
metabase …`` for the operator and the agent's coding sub-agents.

Modules (standard library only):
  * ``schemas``   — what the model reads about each tool
  * ``tools``     — the tool handlers
  * ``ops``       — reading, with the plugin's rules (shared by tools and CLI)
  * ``content``   — creating and changing questions, dashboards, collections
  * ``admin``     — sharing; people, permissions, databases, settings
  * ``api``       — the rest of Metabase's API, under a list of what it may reach
  * ``sqlguard``  — the read-only SQL check
  * ``client``    — the HTTP client (API key or session, no redirects)
  * ``account``   — the active profile's settings and credential, through Hermes
  * ``cli``       — ``hermes metabase …``
  * ``env_scrub`` — keeps the credential out of the agent's shell
  * ``old_instructions`` — points the agent here when an older skill uses that key
"""
from __future__ import annotations

import functools
import logging
from pathlib import Path
from typing import Any, Callable

try:  # keep the credential out of the agent's shell; never block loading
    from . import env_scrub as _env_scrub  # noqa: F401
except Exception:  # pragma: no cover
    pass

from . import account, cli, old_instructions, ops  # noqa: E402
from .schemas import SCHEMAS  # noqa: E402
from .tools import TOOLS, TOOLSET  # noqa: E402

logger = logging.getLogger(__name__)

PLUGIN_DIR = Path(__file__).resolve().parent
SKILL_PATH = PLUGIN_DIR / "skills" / "metabase" / "SKILL.md"


def _with_session(handler: Callable[..., str]) -> Callable[..., str]:
    """Record the Hermes session of each call for the audit log."""

    @functools.wraps(handler)
    def call(args: Any, **kwargs: Any) -> str:
        token = ops.set_session(str(kwargs.get("session_id") or ""))
        try:
            return handler(args, **kwargs)
        finally:
            ops._SESSION.reset(token)

    return call


def register(ctx: Any) -> None:
    account.bind(ctx)
    try:
        old_instructions.register(ctx)
    except Exception:  # a missing note must not cost the tools
        logger.warning("metabase: could not register the note for older skills", exc_info=True)
    for name, handler, available, emoji in TOOLS:
        schema = SCHEMAS[name]
        try:
            ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=_with_session(handler),
                              check_fn=available, description=schema["description"], emoji=emoji)
        except Exception:  # one tool failing must not take the others down
            logger.warning("metabase: could not register %s", name, exc_info=True)
    if SKILL_PATH.exists():
        ctx.register_skill("metabase", SKILL_PATH,
                           description="Answer data questions from the team's Metabase with real numbers, and build and "
                                       "manage its questions, dashboards and settings.")
    ctx.register_cli_command(
        name="metabase", help="This profile's Metabase account: setup, status, and data commands for sub-agents",
        setup_fn=cli.build_parser, handler_fn=cli.handle,
        description="Each Hermes profile has its own Metabase account. Use `hermes -p <profile> metabase …` for "
                    "a named profile.")


__all__ = ["register"]
