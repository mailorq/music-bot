import asyncio
import os
from time import monotonic

import pytest
from sqlalchemy import text

from music_bot.storage.postgres import create_async_sessions

pytestmark = pytest.mark.integration


async def test_cancelled_query_discards_connection_and_releases_pool() -> None:
    _, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            driver = raw.driver_connection
            query = asyncio.create_task(connection.execute(text("select pg_sleep(10)")))
            await asyncio.sleep(0.1)
            started = monotonic()
            query.cancel()
            with pytest.raises(asyncio.CancelledError):
                await query
            assert monotonic() - started < 1
            assert driver.is_closed()
        async with engine.connect() as connection:
            assert await connection.scalar(text("select 1")) == 1
        assert engine.pool.checkedout() == 0
    finally:
        await engine.dispose()
