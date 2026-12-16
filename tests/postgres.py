"""Run inside the Compose network. Only a temporary schema is used."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
from sqlalchemy import text, event
from monitor.source import Filters, Config
from monitor.storage import settings
from monitor.storage import engine, setup, apply, deliver, reserve


async def main():
    db = engine()
    schema = "test_" + uuid4().hex
    async with db.begin() as c:
        await c.execute(text(f"CREATE SCHEMA {schema}"))
    try:

        @event.listens_for(db.sync_engine, "begin")
        def use_schema(conn):
            conn.exec_driver_sql(f"SET LOCAL search_path TO {schema}")

        await setup(db)
        default = Config()
        await settings(db, default, lambda cfg: cfg.filters.regions.append(151))
        await db.dispose()
        assert (await settings(db, default)).filters.regions == [151]
        assert not default.filters.regions
        assert await reserve(db, 100) == 0 and await reserve(db, 103) == 58
        rows = json.loads(Path(__file__).with_name("sample.json").read_text())
        data = {64544: rows["64544"]}

        async def scan():
            return await apply(db, data, Filters(), {})

        assert await scan() == (1, 0)
        data[64485] = rows["64485"]
        assert await scan() == (2, 1)
        await db.dispose()
        assert await scan() == (2, 0)
        try:
            await deliver(db, AsyncMock(side_effect=TimeoutError))
        except TimeoutError:
            pass
        send = AsyncMock()
        assert await deliver(db, send)
        assert not await deliver(db, send)
        data[64485]["contract_value"] = 12345
        assert await scan() == (2, 1)
        del data[64485]
        assert await scan() == (1, 0)
        assert await scan() == (1, 1)
        assert await scan() == (1, 0)
        while await deliver(db, send):
            pass
        assert send.await_count == 3
        print("PostgreSQL OK")
    finally:
        async with db.begin() as c:
            await c.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(main())
