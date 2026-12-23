"""Which Metabase account the active Hermes profile uses, and its settings.

Every Hermes profile has its own Metabase account, read only through Hermes:

* **Settings** live in the profile's ``config.yaml`` under
  ``plugins.entries.metabase.settings``. ``plugin.yaml`` declares them as
  ``config_schema``, so the Desktop app shows them as a form. The plugin reads
  them with ``ctx.get_config``, which resolves the profile being served on every
  call, also on a gateway that serves several profiles.
* **The credential** is a secret in the profile's ``.env`` (or a secret source
  such as a vault), read with ``agent.secret_scope.get_secret``: either
  ``METABASE_API_KEY`` (preferred), or the ``username`` setting plus
  ``METABASE_PASSWORD``. On a multiplexed gateway a profile only ever sees its
  own values.

Set them with ``hermes -p <profile> metabase setup``, or by hand::

    hermes -p ops config set plugins.entries.metabase.settings.url https://metabase.example.com
    hermes -p ops config set plugins.entries.metabase.settings.databases "Shop"
    # and METABASE_API_KEY in that profile's .env

A profile without its own ``url`` setting is "not configured".
"""
from __future__ import annotations

import ipaddress
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

PLUGIN_ID = "metabase"
KEY_ENV = "METABASE_API_KEY"
PASSWORD_ENV = "METABASE_PASSWORD"
# Other secrets the agent may use without seeing them: ``env:METABASE_SECRET_<NAME>`` in a tool call.
SECRET_PREFIX = "METABASE_SECRET_"
ACCESS_LEVELS = ("read", "content", "admin")
_TRUE = ("1", "true", "yes", "on")

# Mirrors plugin.yaml's config_schema (a test keeps the two identical).
SETTINGS: Dict[str, Dict[str, Any]] = {
    "url": {"type": "str", "default": "", "label": "Metabase URL", "required": True,
            "description": "Base URL of the Metabase server, e.g. https://metabase.example.com"},
    "username": {"type": "str", "default": "", "label": "Username",
                 "description": "Email of the Metabase user for this agent, when signing in with a password "
                                "instead of an API key."},
    "databases": {"type": "str", "default": "", "label": "Databases",
                  "description": "Databases (names or ids, comma-separated) the agent may query and see the "
                                 "schema of. Empty: every database its Metabase user can query."},
    "collections": {"type": "str", "default": "", "label": "Collections",
                    "description": "Collections (names or ids, comma-separated; sub-collections included) whose "
                                   "questions and dashboards the agent may read and run. Empty: all its user "
                                   "can see."},
    "allow_sql": {"type": "bool", "default": True, "label": "Allow own queries",
                  "description": "Let the agent write and run its own read-only SQL and query-builder queries, and "
                                 "save them if it may write. Off: existing questions and dashboards only."},
    "access": {"type": "str", "default": "content", "choices": ["read", "content", "admin"], "label": "Access",
               "description": "read: look and run only. content: also create, change and trash questions, "
                              "dashboards and collections. admin: also people, groups, permissions, databases, "
                              "metadata and settings (needs an admin's key)."},
    "write_collections": {"type": "str", "default": "", "label": "Writable collections",
                          "description": "Collections (names or ids, comma-separated; sub-collections included) the "
                                         "agent may change content in. Empty: the readable collections."},
    "allow_sharing": {"type": "bool", "default": False, "label": "Allow sharing",
                      "description": "Let the agent send data out of Metabase: alerts, dashboard subscriptions, public "
                                     "links and embedding. Needs access content or admin."},
    "allow_data_changes": {"type": "bool", "default": False, "label": "Allow data changes",
                           "description": "Let the agent use the Metabase features that write to your databases: "
                                          "actions, transforms, model persistence. Needs access content or admin."},
    "allow_delete": {"type": "bool", "default": False, "label": "Allow permanent delete",
                     "description": "Let the agent delete permanently. Off: it can only move things to the trash. "
                                    "Needs access content or admin."},
    "max_rows": {"type": "int", "default": 100, "label": "Max rows",
                 "description": "Most rows of a result returned to the agent at once."},
    "max_chars": {"type": "int", "default": 30000, "label": "Max characters",
                  "description": "Most characters of a result returned to the agent at once."},
    "export_rows": {"type": "int", "default": 100000, "label": "Max export rows",
                    "description": "Most rows `hermes metabase … --out FILE` writes to a file."},
    "timeout": {"type": "int", "default": 120, "label": "Timeout (seconds)",
                "description": "Seconds to wait for a query."},
    "ca_file": {"type": "str", "default": "", "label": "CA file",
                "description": "Absolute path to extra CA certificates (PEM) for a server with a private CA."},
    "allow_http": {"type": "bool", "default": False, "label": "Allow plain http",
                   "description": "Allow a plain-http URL that is not localhost (trusted private networks only)."},
    "audit_log": {"type": "bool", "default": True, "label": "Audit log",
                  "description": "Log every query the agent runs and every change it makes in the profile's "
                                 "plugin-data folder."},
    "api_key": {"type": "secret", "env": KEY_ENV, "label": "API key",
                "description": "A Metabase API key for this agent (Admin → Settings → Authentication → API "
                               "keys), in a group with only the access it needs."},
    "password": {"type": "secret", "env": PASSWORD_ENV, "label": "Password",
                 "description": "Password of the username above, if not using an API key."},
}


class ConfigError(Exception):
    """The profile's Metabase settings are missing or invalid. Safe to show."""


# --------------------------------------------------------------------------- #
# Hermes routes (bound in register(); replaceable in tests)
# --------------------------------------------------------------------------- #
_CTX: Any = None


def bind(ctx: Any) -> None:
    """Remember the plugin context, whose ``get_config`` reads this plugin's settings."""
    global _CTX
    _CTX = ctx


def _get_config(key: str) -> Any:
    getter = getattr(_CTX, "get_config", None)
    if not callable(getter):
        return None
    try:
        return getter(key, default=None)
    except Exception:  # pragma: no cover - defensive
        logger.debug("metabase: could not read setting %s", key, exc_info=True)
        return None


_OWN_SCOPES: Dict[str, Any] = {}
_OWN_SCOPE_TTL = 60.0  # seconds; a secret source can change without ``.env`` changing


def _routed_scope(secret_scope) -> Optional[Any]:
    """The scope Hermes bound, when it belongs to a profile OTHER than the process's own; else None.

    Hermes builds a routed profile's scope from that profile's files alone, so it is the answer. The
    scope it binds for the process's own (launch) profile on a gateway serving several profiles also
    carries the launch environment, so that profile's files are read directly instead. A Hermes that
    cannot say whose scope it is keeps the scope as the answer.
    """
    scope = secret_scope.current_secret_scope()
    if scope is None:
        return None
    try:
        import hermes_constants
        stamped = secret_scope.current_secret_scope_home()
        if not stamped:
            return None
        if Path(stamped).resolve() == Path(hermes_constants.get_process_hermes_home()).resolve():
            return None
    except Exception:
        pass
    return scope


def _own_scope(secret_scope, home: Path) -> Any:
    """``home``'s own secrets (``.env``, secret sources, managed values), built by Hermes and kept for a
    short time, or until its ``.env`` changes, so a tool call does not rebuild it for every read."""
    import time
    try:
        stat = (home / ".env").stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = (-1, -1)
    now = time.monotonic()
    cached = _OWN_SCOPES.get(str(home))
    if cached is not None and cached[0] == stamp and now - cached[1] < _OWN_SCOPE_TTL:
        return cached[2]
    scope = secret_scope.build_profile_secret_scope(home)
    _OWN_SCOPES[str(home)] = (stamp, now, scope)
    return scope


def get_secret(name: str) -> Optional[str]:
    """The active profile's OWN secret, through Hermes: its ``.env``, secret sources and managed values.

    Never the process environment. Hermes' ``get_secret`` falls back to ``os.environ`` for the profile a
    process serves as its own, so ``hermes -p echo metabase …`` run from a shell holding someone else's
    ``METABASE_API_KEY`` would act as that account. A profile must never act as another account, so the
    plugin reads the profile's secret mapping itself: the scope Hermes installed for a routed profile, or, with
    none installed (a single-profile process such as ``hermes metabase`` in a terminal), a fresh build of
    the profile's own scope.

    On a gateway serving several profiles, a call with no scope installed belongs to no profile:
    like Hermes' own ``get_secret`` (which raises there), it gets nothing, unless a profile home is
    explicitly bound to the current context.
    """
    try:
        from agent import secret_scope
    except Exception:  # not running inside Hermes
        return None
    try:
        scope = _routed_scope(secret_scope)
        if scope is None:
            import hermes_constants
            if secret_scope.is_multiplex_active():
                home = hermes_constants.get_hermes_home_override()
                if not home:
                    return None  # no profile to speak for: never the gateway's default profile
            else:
                home = hermes_constants.get_hermes_home()
            scope = _own_scope(secret_scope, Path(home))
        value = scope.get(name)
    except Exception:  # pragma: no cover - defensive: no secret is better than a wrong one
        logger.debug("metabase: could not read the profile's secrets", exc_info=True)
        return None
    value = None if value is None else str(value).strip()
    return value or None


def profile_name() -> str:
    try:
        return str(getattr(_CTX, "profile_name", "") or "default")
    except Exception:  # pragma: no cover - defensive
        return "default"


def data_dir() -> Optional[Path]:
    """This plugin's data folder in the active profile (survives updates and removal)."""
    try:
        from plugins.plugin_storage import plugin_data_dir
    except Exception:
        return None
    try:
        return Path(plugin_data_dir(PLUGIN_ID))
    except Exception:  # pragma: no cover - defensive
        logger.debug("metabase: no plugin data dir", exc_info=True)
        return None


# --------------------------------------------------------------------------- #
# The account
# --------------------------------------------------------------------------- #
@dataclass
class Account:
    profile: str
    values: Dict[str, Any] = field(default_factory=dict)
    secret: Callable[[str], Optional[str]] = field(default=lambda name: get_secret(name))

    def get(self, key: str) -> str:
        value = self.values.get(key)
        if value is None:
            value = SETTINGS.get(key, {}).get("default", "")
        if isinstance(value, (list, tuple)):
            return ",".join(str(v) for v in value)
        return str(value).strip()

    def flag(self, key: str) -> bool:
        value = self.values.get(key)
        if value is None:
            return bool(SETTINGS[key]["default"])
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in _TRUE

    @property
    def url(self) -> str:
        return self.get("url").rstrip("/")

    @property
    def username(self) -> str:
        return self.get("username")

    @property
    def databases(self) -> List[str]:
        return _csv(self.get("databases"))

    @property
    def collections(self) -> List[str]:
        return _csv(self.get("collections"))

    @property
    def allow_sql(self) -> bool:
        return self.flag("allow_sql")

    @property
    def write_collections(self) -> List[str]:
        return _csv(self.get("write_collections"))

    @property
    def access(self) -> str:
        """``content`` when not set. A value that is not a level is ``read``: a typo must not open a door."""
        value = self.get("access").lower() or SETTINGS["access"]["default"]
        return value if value in ACCESS_LEVELS else "read"

    def may(self, level: str) -> bool:
        return ACCESS_LEVELS.index(self.access) >= ACCESS_LEVELS.index(level)

    def switch(self, name: str) -> bool:
        """``allow_sharing``, ``allow_data_changes`` or ``allow_delete``; never on for a read-only agent."""
        return self.may("content") and self.flag(name)

    @property
    def max_rows(self) -> int:
        return _int(self.get("max_rows"), 100, 1, 2000)

    @property
    def max_chars(self) -> int:
        return _int(self.get("max_chars"), 30_000, 2_000, 1_000_000)

    @property
    def export_rows(self) -> int:
        return _int(self.get("export_rows"), 100_000, 1, 1_000_000)

    @property
    def timeout(self) -> float:
        return float(_int(self.get("timeout"), 120, 5, 900))

    @property
    def audit_path(self) -> Optional[Path]:
        if not self.flag("audit_log"):
            return None
        folder = data_dir()
        return folder / "audit.log" if folder is not None else None

    @property
    def ca_file(self) -> Optional[str]:
        value = self.get("ca_file")
        return os.path.expanduser(value) if value else None

    @property
    def auth_kind(self) -> str:
        """``password`` when the profile names a username (an explicit choice, so an API key found in
        the environment of the process cannot override it), else ``api-key``; or ``missing``."""
        if self.username:
            return "password" if self.secret(PASSWORD_ENV) else "missing"
        return "api-key" if self.secret(KEY_ENV) else "missing"

    @property
    def has_credentials(self) -> bool:
        return self.auth_kind != "missing"

    def credentials(self) -> Dict[str, str]:
        """``{"api_key": …}`` or ``{"username": …, "password": …}``."""
        if self.username:
            password = self.secret(PASSWORD_ENV)
            if password:
                return {"username": self.username, "password": password}
        else:
            key = self.secret(KEY_ENV)
            if key:
                return {"api_key": key}
        raise ConfigError(
            f"no Metabase credential for the Hermes profile '{self.profile}': "
            + (f"the username setting is {self.username!r}, so set {PASSWORD_ENV} in that profile's secrets"
               if self.username else f"set {KEY_ENV} in that profile's secrets (or the username setting plus "
                                     f"{PASSWORD_ENV})") + " (`hermes metabase setup`)")

    def validate(self) -> None:
        parsed = urlparse(self.url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ConfigError(f"the Metabase url setting must be an http(s) URL, got {self.url!r}")
        if parsed.scheme == "http" and not (_is_local(parsed.hostname) or self.flag("allow_http")):
            raise ConfigError(
                "the Metabase url setting uses plain http, which would send data and credentials unencrypted. "
                "Use https, or turn on allow_http for a trusted private network.")
        ca = self.ca_file
        if ca and not os.path.isabs(ca):
            raise ConfigError(f"the Metabase ca_file setting must be an absolute path, got {ca!r}")


def _is_local(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _csv(value: str) -> List[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _int(value: str, default: int, lo: int, hi: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def resolve() -> Optional[Account]:
    """The active profile's account, or None when this profile has no Metabase URL."""
    values = {key: _get_config(key) for key, spec in SETTINGS.items() if spec["type"] != "secret"}
    values = {k: v for k, v in values.items() if v is not None}
    if not str(values.get("url") or "").strip():
        return None
    return Account(profile_name(), values)


def require() -> Account:
    acct = resolve()
    if acct is None:
        raise ConfigError(not_configured_message())
    acct.validate()
    return acct


def not_configured_message() -> str:
    return (f"Metabase is not configured for the Hermes profile '{profile_name()}'. Run `hermes metabase setup` "
            f"in that profile (or set plugins.entries.metabase.settings.url and {KEY_ENV}).")
