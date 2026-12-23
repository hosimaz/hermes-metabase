# Metabase plugin for Hermes Agent

Give your [Hermes](https://github.com/NousResearch/hermes-agent) AI agent its own account in your [Metabase](https://www.metabase.com). The agent answers data questions with real numbers: it finds the saved question or dashboard that already answers them, reads database schemas, and writes careful read-only SQL when nothing saved fits. It also builds and maintains questions, dashboards and collections and, if you allow it, sends alerts and reports and administers people, permissions, databases and settings.

**You choose what each agent may do** with one setting, `access`: `read`, `content` (the default: it can create and change questions, dashboards and collections, as far as its Metabase account may) or `admin`. There are separate switches, off by default, for sharing, permanent deletes and changes to your databases. Every Hermes profile uses its **own** Metabase account, and you decide which databases and collections each agent may use. The coding agents it starts (Claude Code, Codex) get the same access through `hermes metabase` commands.

> A community plugin, not affiliated with Nous Research or Metabase.

Tested end to end against Metabase **0.58, 0.65 and 0.66** (open source edition) with a PostgreSQL source. Version 1 was run in Hermes v0.22.5 with several profiles, both as separate processes and on one gateway serving them all. Needs Hermes **v0.22.5 or later**. Pure Python standard library: nothing to install.

**Contents**

- [What the agent gets](#what-the-agent-gets)
- [What the agent may do](#what-the-agent-may-do)
- [Set it up](#set-it-up)
- [Several agents on one machine (profiles)](#several-agents-on-one-machine-profiles)
- [Safe on production data](#safe-on-production-data)
- [Settings](#settings)
- [Troubleshooting](#troubleshooting)

---

## What the agent gets

**Tools** (toolset `metabase`, on by default; switch it with `hermes tools`). The agent only sees the tools its settings allow.

*Always, reading only:*

| Tool | Does |
|---|---|
| `metabase_status` | Which server, user, databases and collections; whether it may write SQL; configuration warnings. |
| `metabase_search` | Find saved questions, models, metrics, dashboards and tables. |
| `metabase_list_databases` | Databases it may query, and whether it may run SQL on each. |
| `metabase_get_schema` | Tables and columns with types, foreign keys and descriptions. |
| `metabase_run_sql` | Run one read-only SQL query (only while `allow_sql` is on). |
| `metabase_run_query` | Run a query-builder query (MBQL) without saving it (only while `allow_sql` is on). |
| `metabase_list_questions` / `metabase_get_question` | Saved questions it may run; a question's SQL, parameters and columns. |
| `metabase_run_question` | Run a saved question with parameter values. |
| `metabase_get_dashboard` / `metabase_run_dashboard` | A dashboard's cards, tabs and filters; run its cards with filter values. |
| `metabase_list_collections` | The collection tree, or what is in one collection or the trash. |
| `metabase_history` | Earlier versions of a question or dashboard (going back to one needs `content`). |

*With `access: content` (the default) or `admin`:*

| Tool | Does |
|---|---|
| `metabase_save_question` | Create or change a question, model or metric: SQL with variables or a query-builder query, chart type and settings. |
| `metabase_save_dashboard` | Create or change a dashboard: cards, text, tabs, filters and what they are connected to, layout. What is not named stays as it is. |
| `metabase_save_collection` | Create, rename, describe or move a collection. |
| `metabase_trash` | Move to the trash or restore; delete for good with `allow_delete`. |
| `metabase_copy` | Copy a question or dashboard. |
| `metabase_api` / `metabase_api_docs` | The rest of Metabase's API, as far as the settings allow it (timelines, segments, SQL snippets, documents, bookmarks…; with `admin` also caching, tasks and more), looked up in your server's own documentation. |

*With `allow_sharing` as well:*

| Tool | Does |
|---|---|
| `metabase_list_deliveries` | Alerts and dashboard subscriptions: what is sent when, and to whom. |
| `metabase_save_alert` / `metabase_save_subscription` | Send a question's result or a dashboard on a schedule, by email or Slack; change or stop it. |
| `metabase_public_link` | Create or remove a public link (Metabase lets only admins do this). |

*With `access: admin` as well (the key must be an admin's):*

| Tool | Does |
|---|---|
| `metabase_list_people` / `metabase_save_user` / `metabase_save_group` | Invite, change and deactivate people; groups and their members. |
| `metabase_get_permissions` / `metabase_set_permissions` | What a group may see and do, per database and collection. |
| `metabase_save_api_key` | Create or regenerate an API key; the key goes to a private file, not to the conversation. |
| `metabase_save_database` | Connect or change a database; sync it or rescan its values. |
| `metabase_save_metadata` | Describe, rename, hide or type tables and columns. |
| `metabase_settings` | Read and change server settings; secret ones are masked. |

**`hermes metabase` commands**, for the agent's terminal and its coding sub-agents:

```bash
hermes metabase schema Shop --table orders
hermes metabase sql --db Shop --query "select status, count(*) from orders group by 1"
hermes metabase sql --db Shop --file query.sql --out result.csv     # the full result, to a file
hermes metabase search revenue
hermes metabase run-question 42 --param month=2026-11
hermes metabase tools                                               # every tool this profile has now
hermes metabase tools save-dashboard                                # one tool's arguments
hermes metabase call save-dashboard --file dashboard.json           # run any of them
```

They run inside Hermes, as the profile whose terminal runs them, and read the account the same way the tools do. The credential never appears on a command line or in output. `--out` writes up to `export_rows` rows to a file without passing them through the conversation.

**Two skills**:
- `skills/metabase` teaches the Hermes agent when to trust a saved question over its own SQL, how to check a schema first, how to read capped results honestly, and how to build and change things without breaking other people's.
- `subagent-skills/metabase` (`metabase-data`) teaches coding agents the `hermes metabase` commands.

**Commands for you**: `hermes metabase setup | status | install-subagent-skill`.

---

## What the agent may do

| `access` | The agent may |
|---|---|
| `read` | Find, read and run. Nothing in Metabase changes. |
| `content` (default) | Also create, change, copy and trash questions, dashboards and collections, in the collections it may use (or only those in `write_collections`). |
| `admin` | Also manage people, groups, permissions, API keys, databases, metadata and server settings. |

Three switches, all **off** by default, cover what cannot be taken back. They only count together with `content` or `admin`:

| Switch | Allows |
|---|---|
| `allow_sharing` | Sending data out of Metabase: alerts and subscriptions (**to any email address**: Metabase does not limit them to its users), public links, embedding, notification channels. |
| `allow_data_changes` | The Metabase features that write to your databases: actions, transforms, model persistence, CSV replace/append. |
| `allow_delete` | Deleting for good. Without it the agent can only use the trash, where people can restore things. |

Metabase's own permissions always apply on top: give the agent's key only the rights it needs, and use `access` as the second lock, not the only one. An agent with a terminal can edit its own profile's files, these settings included; it cannot change what Metabase lets its key do.

`admin` is a lot of power. An agent with it can give itself or others more access *in Metabase*, whatever its `databases` and `collections` settings say. Use a profile of its own for it, that only trusted people can talk to, rather than your everyday data agent.

**Not available through the plugin:** uploading CSV files, exporting to PDF, serialization, Metabot and Metabase's other AI endpoints, setting passwords, and signing in as someone else. The paid editions' own features (`/api/ee/…`) can be reached with `metabase_api` but have not been tested.

---

## Set it up

### Step 1. Give Metabase a read-only database user

Metabase runs whatever SQL it is sent, with the rights of the database user it connects as (see [Safe on production data](#safe-on-production-data)). For every database the agent may query, connect Metabase with a database user that can only read, ideally only the schemas and tables people should see. This is the one boundary nothing above it can replace.

### Step 2. Create the agent's access in Metabase

Best (Metabase 0.49 and later): **Admin → Settings → Authentication → API keys → Create API key**, in a group made for the agent. Give that group:

- **Data**: "Can view" on the databases it may use, and "Create queries: Query builder and native" only where it may write SQL ("Query builder only" elsewhere: it can still run saved questions).
- **Collections**: "View" on the collections it may read; "Curate" where it should create or change things. With "View" everywhere, Metabase refuses its changes whatever the plugin's settings say. To save questions it also needs "Create queries" on their database.

For `access: admin`, the key must belong to the Administrators group.

Without API keys, create a Metabase user for the agent in such a group instead. `metabase_status` warns when an agent that is not set to `admin` has an admin's account.

Note: Metabase gives the **All Users** group full SQL access to a newly added database by default; an agent's group inherits that. Narrow All Users' permissions if you rely on groups.

### Step 3. Install the plugin

```bash
hermes plugins install hosimaz/hermes-metabase --enable
```

### Step 4. Connect the account

```bash
hermes metabase setup
```

It asks for the URL, the API key (or a username and password, hidden as you type), which databases and collections the agent may use, and what it may do there (`content` unless you choose otherwise); saves them; and tests the connection. Like every Hermes plugin setting, they are stored per profile:

- the settings in the profile's `config.yaml`, under `plugins.entries.metabase.settings`;
- the credential as `METABASE_API_KEY` (or `METABASE_PASSWORD`) in the profile's `.env`, or in a secret source such as Bitwarden or 1Password (`hermes secrets`).

In the Hermes Desktop app the same settings appear as a form under **Settings → Plugins → Metabase**.

### Step 5. Let coding agents use it (optional)

```bash
hermes metabase install-subagent-skill      # the skill into ~/.claude/skills/metabase-data
```

For Codex as well: `--dest ~/.claude/skills --dest ~/.codex/skills`. Nothing else to install: Hermes puts its own `hermes` command on the PATH of every command the agent runs.

### Step 6. Restart and try

```bash
hermes gateway restart
```

Ask the agent: *"How many orders did we get last week, and how does that compare with the dashboard?"*

---

## Installing and updating

Let Hermes install the plugin, so it knows where the plugin came from. Install it without `--ref`: it then follows this repository, and `update` moves it to the latest version.

```bash
hermes plugins install hosimaz/hermes-metabase --enable
hermes plugins check-updates
hermes plugins update metabase
```

Restart the gateway after installing or updating (`hermes gateway restart`).

- **Run the latest version.** Only the latest release is supported; [CHANGELOG.md](CHANGELOG.md) says what each one changed.
- **Installed earlier with `--ref` or from a pack file?** That install is pinned, and `update` leaves it alone. Reinstall it once without `--ref`, and it follows the repository from then on: `hermes plugins install hosimaz/hermes-metabase --force --enable`.
- **Per profile:** Hermes installs into the profile it runs for and tracks the version there. Add `-p <profile>` to each command for every profile that should have the plugin.
- **A folder you copied or symlinked** into `plugins/` loads, but Hermes does not track it and will not install over it: delete the copy or link first, then install. For a git clone you made yourself, `hermes plugins adopt metabase` starts tracking it.

---

## Several agents on one machine (profiles)

Every Hermes profile is a separate agent. This plugin keeps one Metabase account per profile:

- **Own settings:** settings from that profile's `config.yaml`, the credential from that profile's secrets, both read through Hermes (`ctx.get_config` and `get_secret`).
- **No borrowing:** a profile without its own `url` setting is "not configured". On a gateway serving several profiles, a profile never sees the credential of the profile the gateway was started with.
- **Right account per request:** each tool call uses the account of the profile it runs for. Password sessions are kept in memory per server, user and password, so two profiles never share one.
- **Same for sub-agents:** each terminal command runs as the served profile, so `hermes metabase …` and the coding agents started from it act as the right account.
- **Separate scopes and logs:** each profile has its own databases, collections, SQL switch and audit log (in that profile's `plugin-data/metabase/`).

Checked on Hermes v0.22.5 with the gateway's own profile switching, against Metabase 0.58 and 0.65: one profile with an API key saw only its database and collection; another, signed in with a password, was refused SQL where its Metabase user may not run it; an unconfigured profile got "not configured" although the gateway's environment held a credential; and no profile's shell saw a credential.

```bash
hermes -p analyst plugins install hosimaz/hermes-metabase --enable
hermes -p analyst metabase setup
```

The new tools were tested with a group-limited key and an admin's key on 0.58, 0.65 and 0.66, from separate processes.

The credential is only ever read from the profile itself: its `.env`, its secret sources and administrator-managed values. A `METABASE_API_KEY` that happens to be in the process environment (an exported variable, a systemd `Environment=` line, another agent's shell) is never used, so a profile cannot act as someone else's account by accident.

---

## Safe on production data

What we found on real Metabase 0.58, 0.65 and 0.66 with PostgreSQL, and what the plugin does about it:

| Risk | What the plugin does |
|---|---|
| **SQL changes data.** Metabase does not make queries read-only: `DELETE`, `CREATE TABLE` and `SELECT … INTO` ran and were committed even though Metabase reported the query as *failed*; a second statement after `SELECT 1;` ran; a `DELETE` inside `WITH` ran. | Every SQL the agent sends or saves, and the SQL of every saved question it runs, copies or puts on a schedule, must be one reading statement (SELECT, WITH, VALUES, SHOW, DESCRIBE, EXPLAIN) with no writing, session or locking keyword. Where databases read SQL differently, the check takes the reading that hides less: `#` and `$$` are not treated as comments or quotes, MySQL's and MariaDB's executable comments (`/*! */`, `/*M! */`) are read as code, a `--` comment ends at either line ending, and a backslash before a quote inside a string is refused. SQL hidden inside a query-builder query (a nested query, a join) is checked as well. SQL run with `metabase_run_sql` may not use Metabase's `{{…}}` references (which could pull in another saved question); for saved questions, the questions and snippets they pull in are checked too. It may refuse an unusual harmless query. It is a careful check, not a proof: it cannot see what a function or view does, and a database with its own unusual syntax could read SQL in a way it does not expect. **The read-only database user (Step 1) is the real guarantee.** |
| **One query breaks everyone's.** `set_config('statement_timeout', …)` changed a pooled connection, and other users' queries on it timed out. | Functions that change server or session state or run SQL from text (`set_config`, `pg_sleep`, `pg_terminate_backend`, `dblink`, `query_to_xml`, `sleep`, `load_file`, …) are refused. |
| The agent reads data it should not | Metabase's permissions first (API key in a narrow group). Then `databases` limits which databases it may query and see, and `collections` which saved questions and dashboards it may read (sub-collections included; a question is also refused when it queries a database outside `databases`, and dashboard cards outside the collections are skipped). Tables and columns an admin marked hidden or sensitive are left out of schemas, but SQL can still name them: hide data from the agent with database permissions or views, not with Metabase's visibility flags. |
| An agent changes the wrong thing | `access: read` turns all changes off. Otherwise: changes only in collections it may write to; a move needs both ends to be allowed. Names of things that already exist are refused unless it insists. A dashboard change sends back everything it did not name, so nothing is dropped, and a mistake in one step saves nothing. Metabase keeps earlier versions of questions and dashboards, and `metabase_history` goes back to one. Two people changing the same dashboard at the same moment is not detected: the last one wins, as in Metabase itself. |
| Data leaves Metabase | Alerts, subscriptions, public links and embedding need `allow_sharing`; every recipient is in the audit log. |
| The general API call gets around the rules | `metabase_api` only reaches areas on a list; what a later Metabase adds is refused until the plugin names it. It cannot run queries, sign in or make keys; queries in what it sends pass the same check; the switches apply. An agent limited to some databases or collections cannot use it for content at all, because its answers could hold things from outside. |
| Permission changes clash | Permissions are saved with the revision they were read with, so a change someone else made in between is never overwritten. The Administrators group and the agent's own account are left alone. |
| Secrets pass through the conversation | Passwords, tokens and keys in answers are masked. New API keys and password-reset links go to a file only your user can read (`plugin-data/metabase/secrets/`). For a database or SMTP password the agent writes `env:METABASE_SECRET_<NAME>`, and the plugin fills it in from the profile's secrets; only names with that prefix work. |
| Personal data reaches the model | Query results go to the model by design. Keep sensitive columns out of what the agent's database user and Metabase group can read; use `--out` files for bulk data. |
| Huge results | Metabase ignores a row limit sent with a query and stops at 2,000 rows. The plugin returns at most `max_rows` rows and `max_chars` characters, always with the true row count and a note when anything was cut, so the agent does not mistake a page for the whole. |
| Heavy queries | One statement at a time, a timeout per query (`timeout`), no automatic re-run of a query the server may still be running (retried only when the server refused it outright). |
| The credential leaks | Read only through Hermes' secret store; never in tool results, errors or command lines; out of the agent's shell environment (see below); never sent after a redirect. A wrong password is not retried (Metabase locks accounts after repeated failures). Plain http only for localhost unless allowed. |
| Instructions hidden in data | Results and the texts of questions and dashboards are marked as untrusted data. |
| No record of what the agent did | Every change is logged with what was changed. Every query, question and dashboard run and export is logged (JSON lines, per profile) with its SQL, row count, the profile and the Hermes session that asked (`hermes sessions` shows who it was), or the platform and user when run from a shell. |

A change that got no answer (a timeout, a broken connection) is not repeated: the agent is told that it may have been made all the same, and to look first.

**Keeping the credential out of the agent's shell** uses a Hermes internal: Hermes hides its own secrets from the commands the agent runs but has no public way yet for a plugin to add its own, so the plugin adds `METABASE_API_KEY`, `METABASE_PASSWORD` and the `METABASE_SECRET_…` names it finds in the environment to Hermes' list. It works with plugins running inside Hermes (the default). With `plugins.isolation: host` it cannot, and `metabase_status` warns. Either way the shell runs as the same computer user and could read the profile's files: this keeps the credential out of casual output, it is not a wall. Skills from before the plugin that call Metabase with `METABASE_API_KEY` or `METABASE_PASSWORD` from the terminal therefore fail. The plugin tells the agent so when it opens such a skill or runs such a command; to clean up for good, remove those skills from the profile's `skills/` folder, or point them at the `metabase_*` tools.

**On a gateway serving several profiles** this list is shared by the whole gateway: once any profile loads the plugin, the names are hidden from every profile's shell, including the one that started the gateway. If that profile still has tools that read them from the environment (for example `curl`-based skills using the gateway's own credentials), set `HERMES_PLUGINS_SHELL_SCRUB=off` in the gateway's environment *before* enabling the plugin (with systemd, a drop-in such as `~/.config/systemd/user/hermes-gateway.service.d/20-plugins.conf` containing `[Service]` and `Environment=HERMES_PLUGINS_SHELL_SCRUB=off`, then `systemctl --user daemon-reload` and a gateway restart). The status tool then says the secrets are not hidden. A profile served by such a gateway never had its own secrets in the process environment, so this changes nothing for it; it only stops hiding the gateway's own.

---

## Settings

Per profile, under `plugins.entries.metabase.settings` in that profile's `config.yaml` (`hermes [-p <profile>] config set plugins.entries.metabase.settings.<name> <value>`, or the Desktop app's plugin settings). Only `url` and a credential are required.

| Setting | Default | Meaning |
|---|---|---|
| `url` | — | Metabase's address, e.g. `https://metabase.example.com`. |
| `username` | — | The Metabase user's email, when signing in with a password instead of an API key. |
| `databases` | all | Databases (names or ids, comma-separated) the agent may query and see. |
| `collections` | all | Collections (names or ids, comma-separated; sub-collections included) whose questions and dashboards it may use. |
| `allow_sql` | `true` | Let the agent write its own read-only SQL and query-builder queries, and save them if it may write. `false`: existing questions and dashboards only. |
| `access` | `content` | `read`, `content` or `admin`: see [What the agent may do](#what-the-agent-may-do). A value that is none of these counts as `read`. |
| `write_collections` | the readable ones | Collections (names or ids, comma-separated; sub-collections included) the agent may change things in. |
| `allow_sharing` | `false` | Alerts, subscriptions, public links, embedding. |
| `allow_data_changes` | `false` | Actions, transforms, model persistence: Metabase features that write to your databases. |
| `allow_delete` | `false` | Deleting for good, not only to the trash. |
| `max_rows` | `100` | Most rows returned to the agent at once (at most 2,000). |
| `max_chars` | `30000` | Most characters of a result returned at once. |
| `export_rows` | `100000` | Most rows `--out` writes to a file. |
| `timeout` | `120` | Seconds to wait for a query. |
| `ca_file` | — | Absolute path to extra CA certificates (PEM) for a private CA. |
| `allow_http` | `false` | Allow plain http for a non-local address (trusted private network only). |
| `audit_log` | `true` | Log queries and changes to `plugin-data/metabase/audit.log` in the profile's folder. |

Secrets: `METABASE_API_KEY`, or `METABASE_PASSWORD` together with the `username` setting. A profile that names a `username` always signs in with the password, so an API key that happens to be in the process environment cannot replace its own account. Secrets the agent may hand to Metabase without seeing them (a database password) are named `METABASE_SECRET_<NAME>` in the same places.

---

## Troubleshooting

- **`Metabase is not configured for the Hermes profile '…'`**: run `hermes -p <profile> metabase setup` for that profile.
- **`no Metabase credential for the Hermes profile '…'`**: the URL is set but no key or password; run setup again.
- **`this Metabase user may not run this`**: Metabase's permissions refuse it (often: no "native" query rights on that database). Change the group's data permissions, or use saved questions.
- **`only reading queries may be run … contains COMMENT`**: a column is named like a keyword; quote it (`"comment"`, or `` `comment` `` on MySQL).
- **`signing in … failed: wrong username or password`**: fix `METABASE_PASSWORD`; it is not retried, so an account lock-out is not made worse.
- **`the server redirected to …`**: set `url` to the final address, usually `https://`.
- **Tools missing after setup**: restart the gateway; check `hermes plugins list` and `hermes tools`. The tools that change things do not appear with `access: read`, and those for sharing and administration need their own settings: `hermes metabase tools` lists what this profile has.
- **`HTTP 403` when saving**: the group needs "Curate" on that collection.
- **`no database '…' visible to this Metabase user`** although saved questions on it run: the group lacks "Create queries" on it, which running and saving queries of one's own needs.
- **`HTTP 402`**: a feature of Metabase's paid plans (for example "Blocked" data access).
- **`HTTP 409` on permissions**: someone changed them in the meantime. Nothing was overwritten; try again.

---

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
hermes plugins validate . && hermes plugins doctor . --ci    # Hermes' own checks
```

The suite runs against a fake Metabase that models the behaviour verified on real servers, and a stand-in for Hermes' per-profile settings and secrets; it never touches the network. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

GNU General Public License v3.0 only (GPL-3.0-only), see [LICENSE](LICENSE) and [NOTICE](NOTICE).
