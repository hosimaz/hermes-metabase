"""Keep the Metabase API key and password out of the agent's shell (best effort).

Hermes strips its own provider and platform secrets from every process the
agent spawns, but has no public way for a standalone plugin to add its own. In
a single-profile process Hermes loads the profile's ``.env`` into its
environment, so without this every terminal command would see ``METABASE_API_KEY`` or
``METABASE_PASSWORD``.
The agent does not need them there: the tools call Metabase in-process,
and ``hermes metabase …`` reads them through Hermes.

This adds the name to the sets Hermes consults at spawn time
(``_HERMES_PROVIDER_ENV_BLOCKLIST`` for terminal and script children,
``_ALWAYS_STRIP_KEYS`` / ``_ALWAYS_STRIP_FOLDED`` for every spawn, including
sub-agents that inherit credentials) in whichever module layout this Hermes
has. Anything unexpected is a silent no-op, never an import failure;
``covered()`` reports whether it took effect, and ``metabase_status`` warns when it
did not (for example when the plugin runs in a separate plugin host process,
``plugins.isolation: host``, where it cannot reach the agent's spawn code).

Defence in depth, not isolation: the shell runs as the same OS user and can read
the profile's files.
"""
from __future__ import annotations

import importlib
import logging
import os
import sys
from typing import Optional

logger = logging.getLogger(__name__)

# METABASE_SECRET_*: passwords the agent may use by name (``env:METABASE_SECRET_…``) but not see. Their
# names are the operator's choice, so the ones in the environment at load time are taken.
SECRET_ENV_KEYS = frozenset({"METABASE_API_KEY", "METABASE_PASSWORD"}
                            | {name for name in os.environ if name.startswith("METABASE_SECRET_")})
_MODULES = ("tools.environments.local_env_policy", "tools.environments.local")
_SETS = ("_HERMES_PROVIDER_ENV_BLOCKLIST", "_ALWAYS_STRIP_KEYS", "_ALWAYS_STRIP_FOLDED")
_HOST_PROCESS_ENV = "HERMES_PLUGIN_HOST_PROCESS"
# Process-wide off switch, set in the gateway's environment (e.g. a systemd drop-in). The sets
# changed here are global to the process: on a gateway serving several profiles, scrubbing also
# hides these names from the profile that started the gateway. Turn it off where that profile's
# own tools still read them from the environment.
SWITCH_ENV = "HERMES_PLUGINS_SHELL_SCRUB"
_COVERED: Optional[bool] = None
_REASON = ""


def switched_off() -> bool:
    return os.environ.get(SWITCH_ENV, "").strip().lower() in ("off", "0", "false", "no")


def install() -> bool:
    """Extend Hermes' spawn-time scrub sets. Idempotent. True when covered."""
    global _COVERED, _REASON
    if switched_off():
        _COVERED, _REASON = False, f"turned off for this Hermes process ({SWITCH_ENV}=off)"
        return False
    if os.environ.get(_HOST_PROCESS_ENV):
        _COVERED = False  # a plugin host is not the process that spawns the agent's commands
        _REASON = "the plugin runs in a separate plugin host (plugins.isolation: host)"
        return False
    covered = False
    for module_name in _MODULES:
        module = sys.modules.get(module_name)
        if module is None:
            try:
                module = importlib.import_module(module_name)
            except Exception:
                continue
        for attr in _SETS:
            current = getattr(module, attr, None)
            if not isinstance(current, (frozenset, set)):
                continue
            if not SECRET_ENV_KEYS <= current:
                setattr(module, attr, frozenset(current) | SECRET_ENV_KEYS)
            covered = True
    _COVERED = covered
    _REASON = "" if covered else "this Hermes version has no spawn-time list to extend"
    return covered


def reason() -> str:
    """Why the secrets are not hidden ("" when they are)."""
    return _REASON


def covered() -> Optional[bool]:
    """True when the key is stripped from spawned commands, False when it could not be, None outside Hermes."""
    if _COVERED is False and "tools" not in sys.modules and not os.environ.get(_HOST_PROCESS_ENV) \
            and not switched_off():
        return None  # not running inside Hermes (tests, imports)
    return _COVERED


try:
    install()
except Exception:  # pragma: no cover - defensive
    logger.debug("metabase: could not extend the shell env scrub", exc_info=True)
