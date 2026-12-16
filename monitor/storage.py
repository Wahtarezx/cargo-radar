import os
import logging
from datetime import timedelta
from aiogram.exceptions import (
    TelegramRetryAfter,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramUnauthorizedError,
)
from sqlalchemy import func, or_, BigInteger, Boolean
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
    Column("status", Text, nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("due", DateTime(timezone=True)),
    Column("error", Text),
    Column("telegram_id", BigInteger),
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
        await c.execute(text("SELECT pg_advisory_xact_lock(187260)"))
        await c.run_sync(meta.create_all)
        await c.execute(
            text("""ALTER TABLE events
          ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'pending',
          ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0,
          ADD COLUMN IF NOT EXISTS due timestamptz,
          ADD COLUMN IF NOT EXISTS error text,
          ADD COLUMN IF NOT EXISTS telegram_id bigint""")
        )
        await c.execute(
            text(
                "UPDATE events SET status='sent' WHERE sent IS NOT NULL AND status='pending'"
            )
        )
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


SOURCES = (0, 1)
jobs = Table(
    "backfills",
    meta,
    pk(),
    Column("since", DateTime(timezone=True)),
    Column("until", DateTime(timezone=True)),
    Column("updated", DateTime(timezone=True), server_default=func.now()),
    Column("cursor", Integer, server_default="0"),
    Column("kind", Integer),
    Column("filters", JSONB),
    Column("done", Boolean, server_default="false"),
)


async def apply(db, found, filters, cities, *, recovery=False, gap_seconds=300):
    async with db.begin() as c:
        await c.execute(select(state).with_for_update())
        last = await c.scalar(
            select(runs.c.created).order_by(runs.c.id.desc()).limit(1)
        )
        initial = last is None
        now = await c.scalar(select(func.now()))
        if last and (recovery or (now - last).total_seconds() > gap_seconds):
            for source_kind in SOURCES:
                await c.execute(
                    insert(jobs).values(
                        since=last,
                        until=now,
                        kind=source_kind,
                        filters=filters.model_dump(),
                    )
                )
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


async def recover_inflight(db):
    # Only the holder of the singleton monitor lock may recover interrupted sends.
    async with db.begin() as c:
        result = await c.execute(
            update(events)
            .where(events.c.status == "sending")
            .values(status="uncertain", error="Interrupted")
        )
        if result.rowcount:
            logging.warning(
                "Проверить доставку %s событий через queue", result.rowcount
            )


async def queue(db, action=None, event_id=None):
    async with db.begin() as c:
        if action:
            if action not in ("retry", "confirm"):
                raise ValueError("retry | confirm")
            values = (
                dict(status="pending", attempts=0, due=None, error=None)
                if action == "retry"
                else dict(status="sent", sent=func.now(), error="Confirmed manually")
            )
            result = await c.execute(
                update(events)
                .where(
                    events.c.id == event_id,
                    events.c.status.in_(["uncertain", "failed"]),
                )
                .values(**values)
            )
            if not result.rowcount:
                raise ValueError("Нет такого события для ручной проверки")
        for r in await c.execute(
            select(
                events.c.id,
                events.c.tender,
                events.c.kind,
                events.c.status,
                events.c.attempts,
                events.c.due,
                events.c.error,
            )
            .where(events.c.sent.is_(None))
            .order_by(events.c.id)
        ):
            print(*r)


async def deliver(db, send):
    async with db.begin() as c:
        row = (
            await c.execute(
                select(events)
                .where(
                    events.c.sent.is_(None),
                    events.c.status.in_(["pending", "retry"]),
                    or_(events.c.due.is_(None), events.c.due <= func.now()),
                )
                .order_by(events.c.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        ).first()
        if not row:
            return False
        attempt = row.attempts + 1
        await c.execute(
            update(events)
            .where(events.c.id == row.id)
            .values(status="sending", attempts=attempt, due=None)
        )
    try:
        msg = await send(row.body)
    except Exception as exc:
        # A timeout may happen after Telegram has already accepted the message.
        retryable = isinstance(
            exc,
            (
                TelegramRetryAfter,
                TelegramBadRequest,
                TelegramForbiddenError,
                TelegramUnauthorizedError,
                ConnectionRefusedError,
            ),
        )
        status = ("retry" if attempt < 4 else "failed") if retryable else "uncertain"
        delay = max(
            getattr(exc, "retry_after", 0), [10, 60, 300, 300][min(attempt - 1, 3)]
        )
        values = dict(
            status=status,
            error=type(exc).__name__,
            due=datetime.now(timezone.utc) + timedelta(seconds=delay)
            if status == "retry"
            else None,
        )
        logging.warning(
            "Событие %s, попытка %s: %s (%s)",
            row.id,
            attempt,
            status,
            type(exc).__name__,
        )
        async with db.begin() as c:
            await c.execute(
                update(events).where(events.c.id == row.id).values(**values)
            )
        if isinstance(exc, TelegramRetryAfter):
            raise
        return False
    mid = getattr(msg, "message_id", None)
    async with db.begin() as c:
        await c.execute(
            update(events)
            .where(events.c.id == row.id)
            .values(
                sent=func.now(),
                status="sent",
                error=None,
                telegram_id=mid if isinstance(mid, int) else None,
            )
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
        for ev in sent.values():
            if ev.kind == "recovered" or ev.status in (
                "failed",
                "uncertain",
                "sending",
            ):
                print("Событие", ev.id, "тендер", ev.tender, ev.kind, ev.status)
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
