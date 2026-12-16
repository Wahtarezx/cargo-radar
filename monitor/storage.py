import os
from datetime import datetime, timezone
from sqlalchemy import (
    URL,
    Column,
    Integer,
    Text,
    Float,
    DateTime,
    MetaData,
    Table,
    select,
    insert,
    update,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import create_async_engine
from .domain import TRACK, link, message, matches

meta = MetaData()


def pk():
    return Column("id", Integer, primary_key=True)


def stamp():
    return Column("created", DateTime(timezone=True), server_default=text("now()"))


state = Table(
    "state",
    meta,
    pk(),
    Column("next_request", Float, nullable=False),
    Column("cities", JSONB, nullable=False),
)
items = Table("tenders", meta, pk(), Column("data", JSONB), Column("missing", Integer))
runs = Table(
    "scans",
    meta,
    pk(),
    stamp(),
    Column("source_ids", JSONB),
    Column("matched_ids", JSONB),
    Column("event_ids", JSONB),
)
events = Table(
    "events",
    meta,
    pk(),
    stamp(),
    Column("tender", Integer),
    Column("kind", Text),
    Column("payload", JSONB),
    Column("body", Text),
    Column("sent", DateTime(timezone=True)),
)


def engine():
    return create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username="monitor",
            password=os.environ["POSTGRES_PASSWORD"],
            host=os.getenv("DB_HOST", "db"),
            database="monitor",
        ),
        pool_pre_ping=True,
    )


async def setup(db):
    async with db.begin() as c:
        await c.run_sync(meta.create_all)
        await c.execute(
            text("INSERT INTO state VALUES(1,0,'{}') ON CONFLICT DO NOTHING")
        )


async def reserve(db, now):
    async with db.begin() as c:
        due = await c.scalar(select(state.c.next_request).with_for_update())
        if due > now:
            return due - now
        await c.execute(update(state).values(next_request=now + 61))
        return 0


async def apply(db, found, filters, cities):
    async with db.begin() as c:
        await c.execute(select(state).with_for_update())
        initial = await c.scalar(select(runs.c.id).limit(1)) is None
        previous = {
            row.id: row
            for row in await c.execute(select(items).where(items.c.missing < 2))
        }
        matched = {i for i, t in found.items() if matches(t, filters)}
        actions = []

        async def record(i, kind, t, body):
            event_id = await c.scalar(
                insert(events)
                .values(tender=i, kind=kind, payload=t, body=body)
                .returning(events.c.id)
            )
            actions.append(event_id)

        for i, t in found.items():
            row = previous.get(i)
            old = row.data if row else None
            changed = old is None or any(t.get(k) != old.get(k) for k in TRACK)
            if changed or row.missing:
                from sqlalchemy.dialects.postgresql import insert as upsert

                await c.execute(
                    upsert(items)
                    .values(id=i, data=t, missing=0)
                    .on_conflict_do_update(
                        index_elements=["id"], set_=dict(data=t, missing=0)
                    )
                )
            if initial or not changed:
                continue
            if i in matched:
                await record(
                    i, "new" if old is None else "changed", t, message(t, cities, old)
                )
            elif old and matches(old, filters):
                await record(
                    i, "filtered", t, f"№{i} больше не подходит под фильтры. {link(i)}"
                )
        for i in previous.keys() - found.keys():
            row = previous[i]
            await c.execute(
                update(items).where(items.c.id == i).values(missing=row.missing + 1)
            )
            if row.missing == 1 and matches(row.data, filters):
                await record(
                    i,
                    "inactive",
                    row.data,
                    f"№{i} больше нет в активных тендерах. {link(i)}",
                )
        await c.execute(update(state).values(cities=cities))
        await c.execute(
            insert(runs).values(
                source_ids=sorted(found), matched_ids=sorted(matched), event_ids=actions
            )
        )
        return len(matched), len(actions)


async def deliver(db, send):
    async with db.begin() as c:
        row = (
            await c.execute(
                select(events)
                .where(events.c.sent.is_(None))
                .order_by(events.c.id)
                .limit(1)
                .with_for_update()
            )
        ).first()
        if not row:
            return False
        await send(row.body)
        await c.execute(
            update(events)
            .where(events.c.id == row.id)
            .values(sent=datetime.now(timezone.utc))
        )
        return True


async def audit(db, since):
    async with db.connect() as c:
        scans = (
            await c.execute(
                select(runs).where(runs.c.created >= since).order_by(runs.c.id)
            )
        ).all()
        prior = (
            await c.execute(
                select(runs)
                .where(runs.c.created < since)
                .order_by(runs.c.id.desc())
                .limit(1)
            )
        ).first()
        sent = {
            r.id: r
            for r in await c.execute(select(events).where(events.c.created >= since))
        }
        for scan in scans:
            expected = (
                (set(scan.source_ids) - set(prior.source_ids)) & set(scan.matched_ids)
                if prior
                else set()
            )
            rows = [sent[i] for i in scan.event_ids if i in sent]
            print(
                scan.created.isoformat(),
                "ATI",
                len(scan.source_ids),
                "подходят",
                len(scan.matched_ids),
                "новые без события",
                sorted(expected - {r.tender for r in rows}),
                "не отправлены",
                [r.tender for r in rows if not r.sent],
            )
            prior = scan
        if not scans:
            print("Нет снимков за период")


async def reconcile(db, source, since, filters):
    """Compare archived ATI offers against stored observations, without enqueuing."""
    async with db.connect() as c:
        scans = (
            await c.execute(
                select(runs).where(runs.c.created >= since).order_by(runs.c.id)
            )
        ).all()
        if not scans:
            print("Нет снимков за период")
            return
        seen = {i for scan in scans for i in scan.source_ids}
        end = scans[-1].created
    data = await source.request(
        "tenders/public/v1/tenders/search",
        dict(take=500, skip=0, order_by=0, tender_type=None),
    )
    if data.get("is_boards_service_unavailable") or not data["tenders"]:
        raise ValueError("Архив не доступен")
    candidates = set()
    for row in data["tenders"]:
        t = row["tender"]
        if t.get("close_date") and datetime.fromisoformat(t["close_date"]) < max(
            since, scans[0].created
        ):
            continue
        for phase in t["phases"]:
            if (
                phase["phase_type"] != 0
                or not phase["start_date"]
                or not phase["end_date"]
            ):
                continue
            if (
                datetime.fromisoformat(phase["start_date"]) <= end
                and datetime.fromisoformat(phase["end_date"])
                >= max(since, scans[0].created)
                and matches(t, filters)
            ):
                candidates.add(t["id"])
    print(
        "Период снимков",
        scans[0].created.isoformat(),
        end.isoformat(),
        "Записей в выборке ATI",
        len(data["tenders"]),
        "Из них подходят по срокам и фильтрам",
        len(candidates),
        "Не встречались в снимках, проверить вручную",
        sorted(candidates - seen),
    )


preferences = Table("preferences", meta, pk(), Column("config", JSONB, nullable=False))


async def settings(db, defaults, change=None):
    from .source import Config

    async with db.begin() as c:
        if change:
            await c.execute(select(state.c.id).with_for_update())
        value = await c.scalar(
            select(preferences.c.config).where(preferences.c.id == 1)
        )
        cfg = Config.model_validate(value) if value else defaults.model_copy(deep=True)
        if change:
            change(cfg)
            cfg = Config.model_validate(cfg.model_dump())
            from sqlalchemy.dialects.postgresql import insert as upsert

            stmt = upsert(preferences).values(id=1, config=cfg.model_dump())
            await c.execute(
                stmt.on_conflict_do_update(
                    index_elements=["id"], set_={"config": stmt.excluded.config}
                )
            )
        return cfg
