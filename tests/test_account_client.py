"""Settings, the HTTP client's safety rules, and sign-in."""
from __future__ import annotations

import pytest
from conftest import configure, use

from hermes_metabase import account, env_scrub
from hermes_metabase.client import MetabaseClient, MetabaseError


# --------------------------------------------------------------------------- account
def test_unconfigured_profile(clean_env):
    use("ops")
    assert account.resolve() is None
    with pytest.raises(account.ConfigError, match="not configured for the Hermes profile 'ops'"):
        account.require()


def test_outside_hermes_there_is_no_secret(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setenv("METABASE_API_KEY", "ambient-key")
    assert account.get_secret("METABASE_API_KEY") is None


def test_a_named_username_means_password_sign_in(clean_env):
    # a key next to it (for example inherited from the process environment) does not override the choice
    configure("a", "https://mb.example.com", key="mb_key_123456", username="u@example.test", password="pw123456")
    acct = account.require()
    assert acct.auth_kind == "password" and acct.credentials()["username"] == "u@example.test"
    configure("k", "https://mb.example.com", key="mb_key_123456")
    assert account.require().credentials() == {"api_key": "mb_key_123456"}
    configure("n", "https://mb.example.com", key="mb_key_123456", username="u@example.test")
    with pytest.raises(account.ConfigError, match="METABASE_PASSWORD"):
        account.require().credentials()
    configure("b", "https://mb.example.com", username="u@example.test", password="pw123456")
    assert account.require().credentials() == {"username": "u@example.test", "password": "pw123456"}
    configure("c", "https://mb.example.com", password="pw123456")  # no username
    acct = account.require()
    assert not acct.has_credentials
    with pytest.raises(account.ConfigError, match="no Metabase credential for the Hermes profile 'c'"):
        acct.credentials()


@pytest.mark.parametrize("url,extra,ok", [
    ("https://mb.example.com", {}, True),
    ("http://mb.internal", {}, False),
    ("http://mb.internal", {"allow_http": True}, True),
    ("http://127.0.0.1:3000", {}, True),
    ("https://mb.example.com", {"ca_file": "certs/ca.pem"}, False),
])
def test_url_and_ca_rules(clean_env, url, extra, ok):
    configure("a", url, key="k" * 10, **extra)
    if ok:
        account.require()
    else:
        with pytest.raises(account.ConfigError):
            account.require()


def test_limits_are_bounded(clean_env):
    configure("a", "https://mb.example.com", key="k" * 10, max_rows="999999", timeout="1", allow_sql="false")
    acct = account.require()
    assert acct.max_rows == 2000 and acct.timeout == 5 and not acct.allow_sql


def test_env_scrub_covers_the_secrets():
    assert {"METABASE_API_KEY", "METABASE_PASSWORD"} <= env_scrub.SECRET_ENV_KEYS
    assert "_ALWAYS_STRIP_FOLDED" in env_scrub._SETS


# --------------------------------------------------------------------------- client
def test_redirects_are_not_followed(fake):
    key = fake.add_user("u")
    fake.redirect_to = "http://127.0.0.1:9/steal"
    with pytest.raises(MetabaseError, match="redirect"):
        MetabaseClient(fake.url, {"api_key": key}).call("GET", "/api/database")


def test_credential_never_in_errors(fake):
    key = fake.add_user("u")
    c = MetabaseClient(fake.url, {"api_key": key})
    c.url = "http://127.0.0.1:9/" + key
    with pytest.raises(MetabaseError) as info:
        c.call("GET", "/api/database")
    assert key not in str(info.value)


@pytest.mark.parametrize("failed_status", [202, 400])
def test_a_failed_query_is_an_error_on_both_versions(fake, failed_status):
    key = fake.add_user("u")
    fake.failed_status = failed_status
    with pytest.raises(MetabaseError) as info:
        MetabaseClient(fake.url, {"api_key": key}).call(
            "POST", "/api/dataset", body={"database": 2, "type": "native", "native": {"query": "select nosuchcol"}})
    assert info.value.query_error and "nosuchcol" in str(info.value)


def test_session_is_reused_and_renewed_once(fake):
    fake.add_user("p", key=False, password="pw-123456")
    creds = {"username": "p@example.test", "password": "pw-123456"}
    c = MetabaseClient(fake.url, creds)
    c.call("GET", "/api/database")
    MetabaseClient(fake.url, creds).call("GET", "/api/database")
    assert fake.logins == 1
    fake.expire_sessions = True
    c.call("GET", "/api/database")
    assert fake.logins == 2


def test_wrong_password_is_not_retried(fake):
    fake.add_user("p", key=False, password="right-pass")
    c = MetabaseClient(fake.url, {"username": "p@example.test", "password": "wrong-pass"})
    with pytest.raises(MetabaseError, match="wrong username or password"):
        c.call("GET", "/api/database")
    assert fake.logins == 1


def test_sessions_are_not_shared_between_accounts(fake):
    fake.add_user("p", key=False, password="pw-aaaaaa")
    fake.add_user("q", key=False, password="pw-bbbbbb")
    MetabaseClient(fake.url, {"username": "p@example.test", "password": "pw-aaaaaa"}).call("GET", "/api/user/current")
    me = MetabaseClient(fake.url, {"username": "q@example.test", "password": "pw-bbbbbb"}).call("GET", "/api/user/current")
    assert me["email"] == "q@example.test" and fake.logins == 2


def test_gets_retry_queries_only_when_refused(fake):
    key = fake.add_user("u")
    c = MetabaseClient(fake.url, {"api_key": key})
    fake.fail[("GET", "/api/database")] = [503, 2]
    assert c.call("GET", "/api/database")["data"]
    fake.fail[("POST", "/api/dataset")] = [502, 1]
    with pytest.raises(MetabaseError, match="502"):
        c.call("POST", "/api/dataset", body={"database": 2, "type": "native", "native": {"query": "select 1"}})
    fake.fail[("POST", "/api/dataset")] = [503, 1]
    c.call("POST", "/api/dataset", body={"database": 2, "type": "native", "native": {"query": "select 1"}})


def test_env_scrub_can_be_switched_off(monkeypatch):
    import sys
    mod = next(sys.modules[m] for m in list(sys.modules) if m.startswith("hermes_") and m.endswith(".env_scrub"))
    fake = type(sys)("tools.environments.local_env_policy")
    fake._ALWAYS_STRIP_KEYS = frozenset({"GH_TOKEN"})
    monkeypatch.setitem(sys.modules, "tools", type(sys)("tools"))
    monkeypatch.setitem(sys.modules, "tools.environments.local_env_policy", fake)
    monkeypatch.setenv(mod.SWITCH_ENV, "off")
    assert mod.install() is False and mod.covered() is False and mod.SWITCH_ENV in mod.reason()
    assert fake._ALWAYS_STRIP_KEYS == frozenset({"GH_TOKEN"})          # nothing touched
    monkeypatch.delenv(mod.SWITCH_ENV)
    assert mod.install() is True and mod.SECRET_ENV_KEYS <= fake._ALWAYS_STRIP_KEYS
