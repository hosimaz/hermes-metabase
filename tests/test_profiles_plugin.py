"""Profiles, registration, the manifest and `hermes metabase`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import conftest
import pytest
import yaml
from conftest import configure, use

import hermes_metabase
from hermes_metabase import account, cli, tools

ROOT = Path(__file__).resolve().parent.parent


def keys_used(fake):
    found = set()
    for _, _, headers in fake.requests:
        found |= {v for k, v in headers.items() if k.lower() == "x-api-key"}
    return found


def test_each_profile_uses_its_own_account(fake, monkeypatch, clean_env):
    ka = fake.add_user("alpha", dbs={2: True})
    kb = fake.add_user("beta", dbs={1: True})
    monkeypatch.setenv("METABASE_API_KEY", fake.add_user("boss", admin=True))  # never read by the plugin
    configure("alpha", fake.url, key=ka)
    configure("beta", fake.url, key=kb)
    for name, key, db in (("alpha", ka, "Shop"), ("beta", kb, "Sample Database")):
        use(name)
        fake.requests.clear()
        assert [d["name"] for d in json.loads(tools.metabase_list_databases({}))["databases"]] == [db]
        assert keys_used(fake) == {key}
    use("gamma")
    fake.requests.clear()
    out = json.loads(tools.metabase_list_databases({}))
    assert out["kind"] == "not_configured" and "'gamma'" in out["error"] and fake.requests == []
    assert not tools.read_available() and not tools.status_available()


def test_a_profile_with_a_url_but_no_credential(fake, clean_env):
    configure("half", fake.url)
    assert tools.status_available() and not tools.read_available()
    out = json.loads(tools.metabase_status({}))
    assert out["kind"] == "not_configured" and "METABASE_API_KEY" in out["error"]


def run_cli(capsys, *args):
    rc = cli.run(list(args))
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_cli(fake, clean_env, tmp_path, capsys, monkeypatch):
    key = fake.add_user("alpha", dbs={2: True})
    home = configure("alpha", fake.url, key=key)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "slack")
    rc, out, err = run_cli(capsys, "sql", "--db", "Shop", "--query", "select 1")
    assert rc == 0 and json.loads(out)["rows"] and key not in out + err
    assert run_cli(capsys, "sql", "--db", "Shop", "--query", "delete from t")[0] == 4
    assert run_cli(capsys, "sql", "--db", "Shop", "--query", "select nosuchcol")[0] == 6
    dest = tmp_path / "all.csv"
    rc, out, _ = run_cli(capsys, "sql", "--db", "Shop", "--query", "select * from orders", "--out", str(dest))
    assert rc == 0 and json.loads(out)["rows"] == 5000 and len(dest.read_text().splitlines()) == 5001
    conftest.hermes().settings["alpha"]["export_rows"] = 10
    rc, out, _ = run_cli(capsys, "sql", "--db", "Shop", "--query", "select * from orders", "--out", str(dest),
                         "--format", "json")
    assert json.loads(out)["rows"] == 10 and len(json.loads(dest.read_text())) == 10
    log = [json.loads(x) for x in (home / "plugin-data" / "metabase" / "audit.log").read_text().splitlines()]
    assert log[-1]["action"] == "export" and log[-1]["by"] == {"profile": "alpha", "platform": "slack"}
    use("nobody")
    with pytest.raises(SystemExit) as info:
        cli.handle(cli.build_parser().parse_args(["databases"]))
    assert info.value.code == 5


class Ctx(conftest.FakeHermes):
    def __init__(self, root):
        super().__init__(root)
        self.tools, self.skills, self.cli = {}, {}, {}

    def register_tool(self, **kw):
        self.tools[kw["name"]] = kw

    def register_skill(self, name, path, description=""):
        self.skills[name] = Path(path)

    def register_cli_command(self, **kw):
        self.cli[kw["name"]] = kw


def test_register_and_manifest(tmp_path):
    ctx = Ctx(tmp_path)
    hermes_metabase.register(ctx)
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    assert manifest["name"] == "metabase" and manifest["kind"] == "standalone"
    assert manifest["manifest_version"] == 2 and manifest["requires_hermes"].startswith(">=")
    assert sorted(manifest["provides_tools"]) == sorted(ctx.tools)
    assert manifest["config_schema"] == account.SETTINGS
    assert not any(spec.get("required") for spec in account.SETTINGS.values() if spec["type"] == "secret")
    assert all(kw["toolset"] == "metabase" and kw["schema"]["name"] == n for n, kw in ctx.tools.items())
    assert ctx.skills["metabase"].is_file() and "metabase" in ctx.cli
    assert (ROOT / "subagent-skills" / "metabase" / "SKILL.md").read_text().startswith("---\nname: metabase-data\n")
    parser = argparse.ArgumentParser()
    ctx.cli["metabase"]["setup_fn"](parser)
    assert parser.parse_args(["run-question", "4", "--param", "min=3"]).metabase_command == "run-question"


def test_handlers_record_the_session(fake, clean_env):
    fake_hermes = conftest.hermes()
    ctx = Ctx(clean_env)
    hermes_metabase.register(ctx)
    account.bind(fake_hermes)
    home = configure("ops", fake.url, key=fake.add_user("u"))
    out = json.loads(ctx.tools["metabase_run_sql"]["handler"]({"database": "Shop", "sql": "select 1"},
                                                             task_id="t", session_id="sess-42"))
    assert out["rows"]
    entry = json.loads((home / "plugin-data" / "metabase" / "audit.log").read_text().splitlines()[-1])
    assert entry["by"] == {"profile": "ops", "session": "sess-42"}


@pytest.mark.parametrize("how", ["key", "password"])
def test_setup(fake, clean_env, capsys, monkeypatch, how):
    key = fake.add_user("u", password="pw-123456")
    use("new")
    answers = iter([fake.url, how] + (["u@example.test"] if how == "password" else []) + ["Shop", "Agent reports", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": key if how == "key" else "pw-123456")
    saved = {}

    def save(name, value):
        saved[name] = value
        conftest.hermes().secrets.setdefault("new", {})[name] = value
        return True

    monkeypatch.setattr(cli, "_save_secret", save)
    assert cli.cmd_setup() == 0
    settings = conftest.hermes().settings["new"]
    assert settings["url"] == fake.url and settings["databases"] == "Shop"
    assert settings["access"] == "content"
    assert saved == ({"METABASE_API_KEY": key} if how == "key" else {"METABASE_PASSWORD": "pw-123456"})
    assert key not in capsys.readouterr().out


def test_install_subagent_skill(tmp_path):
    assert cli.cmd_install_subagent_skill([tmp_path / "skills"]) == 0
    assert (tmp_path / "skills" / "metabase-data" / "SKILL.md").is_file()
    assert cli.cmd_install_subagent_skill([tmp_path / "skills"]) == 0
    other = tmp_path / "other" / "metabase-data"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text("---\nname: metabase-data\n---\nsomeone else's\n")
    assert cli.cmd_install_subagent_skill([tmp_path / "other"]) == 1
