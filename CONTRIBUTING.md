# Contributing

Thanks for helping. Bug reports, fixes and well-scoped features are welcome.

## Before you start

- For anything larger than a small fix, open an issue first so we can agree on
  the approach.
- **Content by default, nothing beyond it.** `access` is `content` when not set,
  and an unknown value counts as `read`. Every change goes through `need` or
  `need_switch` and `_change` (the audit log), and checks the allowlists of
  both what it changes and where that goes. What cannot be taken back has a
  switch of its own, off by default.
- **`metabase_api` is a list of what is allowed**, never of what is not. A new
  area needs its level, its switch, whether the allowlists are about it, and a test.
- **SQL only reads.** Every SQL path, run or saved, goes through
  `sqlguard.check`; a change to the check needs tests for what it lets through
  and what it refuses, including text one database reads as a comment or string and another runs as code.
- **Zero core edits, documented routes only.** The plugin talks to Hermes through
  the plugin API (`ctx.register_tool`, `ctx.register_skill`,
  `ctx.register_cli_command`, `ctx.get_config`/`ctx.set_config`), reads its
  credential with `agent.secret_scope.get_secret` and keeps data in
  `plugin_data_dir()`. It never reads `.env` or other credential files itself.
  The one exception is `env_scrub.py` (see its docstring), which must stay a
  silent no-op when Hermes changes.
- **The credential stays out of everything.** No tool result, log line, error,
  command-line argument or child environment may carry it. The same goes for
  secrets Metabase returns: mask them, or write them to a private file.
- **Standard library only.** Add no dependencies.
- **One account per profile.** Settings come from `ctx.get_config` and the
  credential from `get_secret`, at call time. Never cache them across calls
  (password sessions are cached per server, user and password only).

## Running the tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
```

The suite never touches the network: `tests/conftest.py` runs a fake Metabase
that models behaviour verified on real servers (0.58, 0.65, 0.66). When you change how
the plugin talks to Metabase, check the real behaviour first and update the fake
to match.

Before a release, also run Hermes' own checks against a Hermes install:

```bash
hermes plugins validate /path/to/hermes-metabase
hermes plugins doctor /path/to/hermes-metabase --ci
```

Every behaviour change needs a test. A bug fix starts with a test that fails
without it.
