# Security policy

This plugin holds a credential for your Metabase and lets an AI agent query the
databases behind it and, where allowed, change things in Metabase, so security
reports are taken seriously.

## Reporting a vulnerability

Please report privately through GitHub's
[security advisory form](../../security/advisories/new) for this repository
rather than in a public issue. Include what an attacker can do, the steps that
reproduce it, and the Hermes, Metabase and database versions.

You should get an acknowledgement within a week. Fixes are released as a patch
version with a CHANGELOG entry that credits the reporter, unless you prefer not
to be named.

## Scope

In scope: SQL that gets past the read-only check and changes data or server or
session state; anything that lets one Hermes profile use another profile's
Metabase account; that exposes the API key, password or session (tool results,
command lines, the agent's shell environment, errors, logs, redirects); that
bypasses the database or collection allowlists, the `access` level or one of the
`allow_…` switches (also through `metabase_api`); that puts a secret of Metabase or
of the profile into a tool result or the audit log; or that makes the plugin call
a host other than the configured server.

Out of scope: what the database user Metabase connects as may do through
functions or views the check cannot see into (connect Metabase with a read-only
user, see *Safe on production data* in the README); data the agent's Metabase
user is allowed to read reaching the model; an agent with shell access reading
its own profile's files; an agent given `access: admin` changing what groups in
Metabase may do; and people who can talk to the agent asking it to use
the access it was given.
