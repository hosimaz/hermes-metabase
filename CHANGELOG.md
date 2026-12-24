# Changelog

Versions follow [SemVer](https://semver.org): a new tool or setting is a minor
version, a fix is a patch, and a change in what an agent can be given is a major one.

## 2.0.5

- Hermes updates this plugin by itself again. Its install scan took a search pattern in
  `old_instructions.py` for a command that prints the environment, and held every update until someone
  approved it. The pattern is written differently and matches the same commands.
- The tests run Hermes' install scan and fail unless its verdict is "safe".

## 2.0.4

- The description in `plugin.yaml` no longer says "read only until switched on". Since 2.0.0 an agent may
  create, change and trash questions, dashboards and collections by default; `access: read` turns that
  off. No behaviour change.

## 2.0.3

- `plugin.yaml` declares the `tool_execution` middleware the plugin has registered since 2.0.2 (the note on
  older skills), so `hermes plugins validate` passes. No behaviour change.

## 2.0.2

- When the agent opens a skill that names one of the plugin's hidden keys, or runs a command that reads
  one, the result now carries a note saying the key is not there and what to use instead. An older skill
  is so corrected as it is opened, before the agent tries it. Nothing is blocked or changed otherwise.

## 2.0.1

- The agent is told, in the tool descriptions and the skills, that `METABASE_API_KEY` and
  `METABASE_PASSWORD` are empty in its terminal and that it should use the plugin instead. Before, an
  older skill that calls Metabase with those variables could still lead it to a first attempt that
  fails.

## 2.0.0

The agent can now work in Metabase, not only read it.

**Upgrade note:** after the update an agent can create, change and trash questions, dashboards and collections,
as far as its Metabase account may ("Curate" on the collection). No setting is needed. To keep an agent
read-only, set this before updating, or right after:
`hermes -p <profile> config set plugins.entries.metabase.settings.access read`. Administration (`access: admin`),
sharing, permanent deletes and changes to your databases stay off until you turn them on.

- New setting `access`: `read`, `content` (the default: questions, dashboards, collections) or `admin` (also people, groups,
  permissions, API keys, databases, metadata, settings). New setting `write_collections`.
- New switches, off by default: `allow_sharing` (alerts, subscriptions, public links, embedding),
  `allow_data_changes` (actions, transforms, model persistence) and `allow_delete` (deleting for good).
- 23 new tools, 33 in all; an agent only sees those its settings allow. `metabase_api` and `metabase_api_docs`
  reach the rest of Metabase's API under a list of allowed areas.
- `allow_sql` now covers query-builder queries of the agent's own too, and saving either kind.
- SQL nested anywhere inside a query-builder query is checked like other SQL, also when running a saved question.
- `hermes metabase tools` and `hermes metabase call <tool>` give the terminal every tool the agent has.
- Schemas now carry table and column ids; dashboards show tabs, positions and what each filter is connected to.
- Secrets never reach the conversation: masked in answers, new keys and reset links written to a private file, and
  database passwords named as `env:METABASE_SECRET_<NAME>`.
- The audit log also records every change.
- Tested against Metabase 0.58, 0.65 and 0.66 (open source edition).

## 1.1.1

- The profile a gateway is started as now follows the same rule as every other profile when the gateway
  serves several profiles. Hermes binds that profile a secret scope that also carries the gateway's
  launch environment, and the plugin used it, so a credential set only in the gateway's environment
  (a systemd `Environment=` or `EnvironmentFile=` line) was accepted there. The profile's own files are
  now read instead. If that profile's credential is only in the gateway's environment, move it into the
  profile's `.env` before upgrading.
- The profile's own secrets are built once and kept for up to a minute (or until its `.env` changes)
  instead of on every read.

## 1.1.0

- A profile's secrets now come only from that profile: its `.env`, its secret sources (`hermes secrets`)
  and administrator-managed values. The plugin no longer falls back to the process environment. Before,
  `hermes -p <profile> metabase …` run from a shell that held another account's `METABASE_API_KEY` acted as that
  account when the profile had no value of its own.
- On a gateway serving several profiles, a call that belongs to no profile gets no secret (it used to
  be refused by Hermes; the result is the same, "not configured").

**Upgrade note:** if you gave Hermes the credential only through the process environment (a systemd
`Environment=` line, `op run`, an exported variable), put it in the profile's `.env` or a secret source
instead: `hermes -p <profile> metabase setup`. `hermes metabase status` shows whether the profile has one.

## 1.0.3

- A profile that names a `username` always signs in with its password. Before, an API key found anywhere
  `get_secret` looks (including the environment of a process the profile's shell inherited) won, so
  `hermes metabase` could act as another account.

## 1.0.2

- `HERMES_PLUGINS_SHELL_SCRUB=off` in the gateway's environment turns off hiding the secrets from the
  agent's shell. The hidden-names list is shared by the whole gateway, so on a gateway serving several
  profiles it also hid the starting profile's own credentials, which its `curl`-based tools still read.
  The status tool says why the secrets are not hidden.

## 1.0.1

The read-only SQL check missed three ways to hide a second statement, found in review
and confirmed on PostgreSQL 16 before the first deployment:

- a backslash before a quote inside a string (`E'\''`, and MySQL's `'\''`) is now refused;
- a `--` comment now ends at a carriage return as well as a line feed;
- MariaDB's executable `/*M! … */` comments are read as code.

Also: the agent's own SQL may not use Metabase's `{{…}}` references (`{{#123}}` would pull
in another saved question); a saved question's referenced questions (SQL tags and
query-builder sources) and SQL snippets are checked like the question itself;
`replace()` is allowed again.

## 1.0.0

First release. Needs Hermes v0.22.5 or later.

- Read-only agent tools (toolset `metabase`): `metabase_status`, `metabase_search`,
  `metabase_list_databases`, `metabase_get_schema`, `metabase_run_sql`,
  `metabase_list_questions`, `metabase_get_question`, `metabase_run_question`,
  `metabase_get_dashboard`, `metabase_run_dashboard`.
- `hermes metabase …` commands for the operator and coding sub-agents, with
  `--out` exports of full results to CSV or JSON files.
- One Metabase account per Hermes profile: settings in the profile's
  `config.yaml` (`plugins.entries.metabase.settings`, a `config_schema` form in
  the Desktop app), the API key or password through Hermes' secret store.
- A read-only SQL check for ad-hoc SQL and saved native questions (Metabase
  itself runs writes, even when it reports them as failed).
- Database and collection allowlists; hidden tables and sensitive columns left
  out of schemas; bounded results with the true row count.
- An audit log per profile; the credential kept out of the agent's shell.
- Tested against Metabase 0.58 and 0.65.
