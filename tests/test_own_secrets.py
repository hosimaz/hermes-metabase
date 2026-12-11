"""The plugin reads a profile's OWN secrets, never the process environment."""
from __future__ import annotations

import sys
import types
from pathlib import Path

from hermes_metabase import account

ENV = "METABASE_API_KEY"
DECOY = "decoy-value-of-another-account"


def _real(monkeypatch, scope, built, multiplex=False, override=None):
    """The real ``account.get_secret`` (the autouse fixture replaces it) against a stand-in Hermes,
    with another account's value sitting in the process environment."""
    monkeypatch.undo()
    monkeypatch.setenv(ENV, DECOY)
    agent = types.ModuleType("agent")
    ss = types.ModuleType("agent.secret_scope")
    ss.current_secret_scope = lambda: scope
    ss.is_multiplex_active = lambda: multiplex
    ss.build_profile_secret_scope = lambda home: built.setdefault(str(home), {ENV: f"built-{home}"})
    agent.secret_scope = ss
    hc = types.ModuleType("hermes_constants")
    hc.get_hermes_home = lambda: Path("/profiles/echo")
    hc.get_hermes_home_override = lambda: override
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", ss)
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    return account.get_secret


def test_secret_comes_from_the_installed_scope_never_the_environment(monkeypatch):
    get = _real(monkeypatch, {"OTHER": "x"}, {})
    assert get(ENV) is None  # in os.environ (the decoy), not in the scope
    get = _real(monkeypatch, {ENV: "scoped"}, {})
    assert get(ENV) == "scoped"


def test_without_a_scope_the_profile_own_secrets_are_built(monkeypatch):
    built = {}
    get = _real(monkeypatch, None, built)
    assert get(ENV) == "built-/profiles/echo" and list(built) == ["/profiles/echo"]
    assert get("SOMETHING_ELSE") is None


def test_unscoped_call_on_a_multiplexed_gateway_gets_nothing(monkeypatch):
    """With several profiles in one process, an unscoped call must not get the default profile's secret."""
    built = {}
    get = _real(monkeypatch, None, built, multiplex=True)
    assert get(ENV) is None and built == {}
    get = _real(monkeypatch, None, built, multiplex=True, override="/profiles/beta")
    assert get(ENV) == "built-/profiles/beta"


def test_a_failing_hermes_gives_no_secret(monkeypatch):
    get = _real(monkeypatch, None, {})
    sys.modules["agent.secret_scope"].build_profile_secret_scope = lambda home: 1 / 0
    assert get(ENV) is None
