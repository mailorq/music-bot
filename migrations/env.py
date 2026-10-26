from contextlib import ExitStack

from alembic import context
from sqlalchemy import create_engine, pool, text

from music_bot.config import DatabaseSettings
from music_bot.storage.postgres import Base

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=DatabaseSettings().database_sync_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    with ExitStack() as stack:
        engine = create_engine(DatabaseSettings().database_sync_url, poolclass=pool.NullPool)
        stack.callback(engine.dispose)
        connection = stack.enter_context(engine.connect())
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
            connection.execute(
                text(
                    "do $$ begin if exists (select 1 from pg_roles "
                    "where rolname = 'music_runtime') then "
                    "if to_regclass('public.download_jobs') is not null then "
                    "grant select, insert, update, delete "
                    "on public.download_jobs to music_runtime; "
                    "end if; if to_regclass('public.download_request_aliases') is not null then "
                    "grant select, insert on public.download_request_aliases to music_runtime; "
                    "end if; if to_regclass('public.alembic_version') is not null then "
                    "revoke all on public.alembic_version from music_runtime; "
                    "end if; end if; end $$"
                )
            )


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
