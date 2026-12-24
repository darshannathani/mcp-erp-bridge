#!/bin/bash
# The users of the bridge and of the approval page, and all that each may do.
: "${BRIDGE_DB_PASSWORD:?}"
: "${APPROVAL_DB_PASSWORD:?}"

# The passwords are read inside psql, so they are not on a command line.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv bridge_password BRIDGE_DB_PASSWORD
\getenv approval_password APPROVAL_DB_PASSWORD

CREATE ROLE bridge_app LOGIN PASSWORD :'bridge_password';
CREATE ROLE approval_app LOGIN PASSWORD :'approval_password';

GRANT SELECT, INSERT ON changes TO bridge_app;
-- Progress only: what was proposed and who decided can not be rewritten.
GRANT UPDATE (state, detail, resend_count, checking_since, finished_at) ON changes TO bridge_app;
-- Not id and not at: the database numbers and dates the rows.
GRANT INSERT (actor_kind, actor, action, change_id, request, result) ON audit_log TO bridge_app;

GRANT SELECT ON changes TO approval_app;
GRANT EXECUTE ON FUNCTION decide_change(uuid, text, text) TO approval_app;
SQL
