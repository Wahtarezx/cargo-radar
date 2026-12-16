"""Run inside the Compose network. Only a temporary schema is used."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
from sqlalchemy import text, event, select, insert, update, func
from types import SimpleNamespace
from monitor.archive import recover_page
from monitor.storage import jobs, events, runs, queue, recover_inflight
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
        assert not await deliver(db, AsyncMock(side_effect=TimeoutError))
        async with db.connect() as c:
            first = (await c.execute(select(events))).one()
            assert first.status == "uncertain"
        assert not await deliver(db, AsyncMock())
        await queue(db, "retry", first.id)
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
        await check_recovery(db, data, rows)
        await check_queue(db)
        print("PostgreSQL OK")
    finally:
        async with db.begin() as c:
            await c.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await db.dispose()


async def check_recovery(db, data, rows):
    async with db.begin() as c:
        await c.execute(
            update(runs).values(created=func.now() - text("interval '2 hours'"))
        )
    assert await apply(db, data, Filters(), {}) == (1, 0)
    async with db.connect() as c:
        job = (await c.execute(select(jobs).order_by(jobs.c.id))).first()
    close = (job.since + (job.until - job.since) / 2).isoformat()

    def entry(i, kind=0):
        return {
            "tender": dict(
                rows["64544"], id=i, status=4, tender_type=kind, close_date=close
            )
        }

    def response(offset, kind):
        if kind == 1:
            return dict(count=0, tenders=[])
        if offset == 0:
            return dict(
                count=501,
                tenders=[entry(64544)] + [entry(100000 + i) for i in range(499)],
            )
        assert offset == 500
        return dict(count=501, tenders=[entry(200000)])

    # Keep one valid new ID on the second page and exclude passenger traffic.
    def fetch(path, payload):
        result = response(payload["skip"], payload["tender_type"])
        for record in result["tenders"][1:]:
            record["tender"]["cargo_type_name"] = "Пассажирские перевозки"
        return result

    src = AsyncMock()
    src.request.side_effect = TimeoutError
    try:
        await recover_page(db, src)
    except TimeoutError:
        pass
    async with db.connect() as c:
        assert await c.scalar(select(func.sum(jobs.c.cursor))) == 0
    src.request.side_effect = fetch
    for _ in range(3):
        await recover_page(db, src)
        await db.dispose()
    async with db.begin() as c:
        assert (
            await c.execute(select(events.c.tender).where(events.c.kind == "recovered"))
        ).scalars().all() == [200000]
        assert (
            await c.scalar(select(func.count()).select_from(jobs).where(jobs.c.done))
            == 2
        )
        await c.execute(
            update(jobs).where(jobs.c.kind == 0).values(done=False, cursor=500)
        )
    await recover_page(db, src)
    send = AsyncMock(return_value=SimpleNamespace(message_id=178))
    assert await deliver(db, send)
    assert "уже закрыт" in send.await_args.args[0].body
    assert not await deliver(db, send)
    print("Archive OK: failure, resume, 501 entries, deduplication")


async def check_queue(db):
    async with db.begin() as c:
        for i in [1, 2, 3]:
            await c.execute(insert(events).values(body=str(i), kind="test", tender=i))
    failed = AsyncMock(side_effect=ConnectionRefusedError)
    assert not await deliver(db, failed)
    ok = AsyncMock(return_value=SimpleNamespace(message_id=42))
    assert await deliver(db, ok)
    assert ok.await_args.args[0].body == "2"

    async def crash(row):
        assert row.body == "3"
        raise asyncio.CancelledError

    try:
        await deliver(db, crash)
    except asyncio.CancelledError:
        pass
    await db.dispose()
    await recover_inflight(db)
    for _ in range(3):
        async with db.begin() as c:
            await c.execute(
                update(events).where(events.c.status == "retry").values(due=func.now())
            )
        assert not await deliver(db, failed)
    assert failed.await_count == 4
    assert not await deliver(db, ok)
    async with db.connect() as c:
        records = (
            await c.execute(
                select(events).where(events.c.kind == "test").order_by(events.c.id)
            )
        ).all()
        assert [x.status for x in records] == ["failed", "sent", "uncertain"]
        assert records[1].telegram_id == 42
    await queue(db, "confirm", records[2].id)
    assert not await deliver(db, ok)
    print("Queue OK: bypass, retry limit, interrupted delivery, manual confirmation")


if __name__ == "__main__":
    asyncio.run(main())
