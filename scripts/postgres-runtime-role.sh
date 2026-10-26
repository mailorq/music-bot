#!/bin/sh
set -eu
: "${POSTGRES_RUNTIME_PASSWORD:?set runtime database password}"
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv runtime_password POSTGRES_RUNTIME_PASSWORD
select format('create role music_runtime login password %L', :'runtime_password')
where not exists (select 1 from pg_roles where rolname = 'music_runtime')
\gexec
do $$ begin
if exists (select 1 from pg_roles where rolname = 'music_runtime'
and (rolsuper or rolcreatedb or rolcreaterole or rolreplication or rolbypassrls))
or exists (select 1 from pg_auth_members where member = 'music_runtime'::regrole) then
raise exception 'runtime role has elevated privileges';
end if;
end $$;
grant connect on database music to music_runtime;
grant usage on schema public to music_runtime;
revoke create on schema public from public;
alter default privileges for role music in schema public
revoke all on tables from music_runtime;
revoke all on all tables in schema public from music_runtime;
select 'grant select, insert, update, delete on public.download_jobs to music_runtime'
where to_regclass('public.download_jobs') is not null
\gexec
select 'grant select, insert on public.download_request_aliases to music_runtime'
where to_regclass('public.download_request_aliases') is not null
\gexec
SQL
