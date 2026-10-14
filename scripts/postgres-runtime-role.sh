#!/bin/sh
set -eu
: "${POSTGRES_RUNTIME_PASSWORD:?set runtime database password}"
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv runtime_password POSTGRES_RUNTIME_PASSWORD
select format('create role music_runtime login password %L', :'runtime_password')
where not exists (select 1 from pg_roles where rolname = 'music_runtime')
\gexec
grant connect on database music to music_runtime;
grant usage on schema public to music_runtime;
revoke create on schema public from public;
alter default privileges for role music in schema public
grant select, insert, update, delete on tables to music_runtime;
grant select, insert, update, delete on all tables in schema public to music_runtime;
SQL
