# Changelog

Versions follow [SemVer](https://semver.org): a new tool or setting is a minor
version, a fix is a patch.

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
