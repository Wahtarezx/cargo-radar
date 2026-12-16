"""Public closed tenders. Work through one page between active polls."""

from datetime import datetime
import logging
from sqlalchemy import select, insert, update
from .domain import matches, message
from .storage import SOURCES, jobs, items, state, events, runs
from .source import Filters


def closed_at(t):
    raw = (
        t.get("close_date")
        or t.get("deletion_date")
        or next((p["end_date"] for p in t["phases"] if p["phase_type"] == 0), None)
    )
    return datetime.fromisoformat(raw) if raw else None


async def page(source, since, end, offset, kind, filters):
    data = await source.request(
        "tenders/public/v1/tenders/search",
        dict(
            take=500, skip=offset, order_by=0, tender_statuses=[3, 4], tender_type=kind
        ),
    )
    rows = [row["tender"] for row in data["tenders"]]
    if data.get("is_boards_service_unavailable") or (
        not rows and data["count"] > offset
    ):
        raise ValueError("Неполный ответ архива")
    if any(t["status"] not in (3, 4) or t["tender_type"] != kind for t in rows):
        raise ValueError("Неожиданный тип архивной записи")
    candidates = {}
    older = True
    for t in rows:
        stop = closed_at(t)
        if not stop:
            older = False
            continue
        if stop >= since:
            older = False
        if since < stop <= end and matches(t, filters):
            candidates[t["id"]] = t
    # Public search is ordered by publication, not by closing date.
    # An entire older page is a heuristic boundary, not proof of completeness.
    more = not older and offset + len(rows) < data["count"]
    return candidates, offset + len(rows) if more else None, len(rows)


async def recover_page(db, source):
    async with db.connect() as c:
        job = (
            await c.execute(
                select(jobs)
                .where(jobs.c.done.is_(False))
                .order_by(jobs.c.updated, jobs.c.id)
                .limit(1)
            )
        ).first()
    if not job:
        return
    try:
        candidates, cursor, size = await page(
            source,
            job.since,
            job.until,
            job.cursor,
            job.kind,
            Filters.model_validate(job.filters),
        )
    except Exception:
        async with db.begin() as c:
            await c.execute(
                update(jobs)
                .where(jobs.c.id == job.id)
                .values(updated=datetime.now(job.since.tzinfo))
            )
        raise
    async with db.begin() as c:
        cities = await c.scalar(select(state.c.cities).with_for_update())
        current = (
            await c.execute(select(jobs).where(jobs.c.id == job.id).with_for_update())
        ).one()
        if current.done or current.cursor != job.cursor:
            return
        added = []
        for i, t in candidates.items():
            if await c.scalar(select(items.c.id).where(items.c.id == i)) is not None:
                continue
            body = message(t, cities).replace(
                "Новый тендер", "Из архива · тендер уже закрыт", 1
            )
            await c.execute(insert(items).values(id=i, data=t, missing=2))
            await c.execute(
                insert(events).values(tender=i, kind="recovered", payload=t, body=body)
            )
            added.append(i)
        await c.execute(
            update(jobs)
            .where(jobs.c.id == job.id)
            .values(
                cursor=cursor if cursor is not None else job.cursor + size,
                done=cursor is None,
                updated=datetime.now(job.since.tzinfo),
            )
        )
    logging.info(
        "Сверка %s: записей %s, восстановлено %s, завершена %s",
        job.id,
        size,
        added,
        cursor is None,
    )


async def reconcile(db, source, since, filters):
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
        recovered = set(
            (
                await c.execute(
                    select(events.c.tender).where(events.c.kind == "recovered")
                )
            ).scalars()
        )
    start, end = scans[0].created, scans[-1].created
    for kind in SOURCES:
        offset = 0
        candidates = set()
        count = 0
        while offset is not None:
            rows, offset, n = await page(source, start, end, offset, kind, filters)
            candidates.update(rows)
            count += n
        print(
            start,
            end,
            "источник",
            kind,
            "проверено",
            count,
            "восстановлены",
            sorted((candidates - seen) & recovered),
            "проверить",
            sorted(candidates - seen - recovered),
        )
