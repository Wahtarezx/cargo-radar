import asyncio
import logging
import os
import sys
import time
from datetime import datetime
from functools import partial
from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiohttp import ClientSession, ClientTimeout
from dotenv import load_dotenv
from sqlalchemy import select, text
from .domain import BODIES, routes
from .source import ATI, Config
from .menu import listen
from .route_menu import expand
from .archive import reconcile, recover_page
from .storage import (
    settings,
    queue,
    recover_inflight,
    engine,
    setup,
    state,
    reserve,
    apply,
    deliver,
    audit,
)

log = logging.getLogger("monitor")


async def poll(db, source, config, once, wake=None):
    wake = wake or asyncio.Event()
    recovery = True
    while True:
        start = time.monotonic()
        try:
            found = await source.scan()
            async with db.connect() as c:
                cities = await c.scalar(select(state.c.cities))
            ids = {
                r.get(s + "_city_id")
                for t in found.values()
                for _, r in routes(t)
                for s in ("from", "to")
            }
            missing = sorted(i for i in ids if i and str(i) not in cities)
            if missing:
                try:
                    data = await source.request(
                        "gis-dict/public/v1/geo/cities/by-ids", {"ids": missing[:100]}
                    )
                    cities.update(
                        {str(x["city_id"]): x["name"] for x in data["cities"] if x}
                    )
                except Exception:
                    log.exception("Справочник недоступен, показываю ID городов")
            active = await settings(db, config)
            selected, count = await apply(
                db,
                found,
                active.filters,
                cities,
                recovery=recovery,
                gap_seconds=max(180, active.interval_seconds + 90),
            )
            recovery = False
            log.info(
                "В выдаче %d, подходят %d, уведомлений %d", len(found), selected, count
            )
        except Exception:
            recovery = True
            if once:
                raise
            log.exception("Снимок пропущен, состояние сохранено")
        else:
            try:
                await recover_page(db, source)
            except Exception:
                log.exception("Ошибка архива, повтор после активного опроса")
        if once:
            return
        while True:
            wake.clear()
            try:
                active = await settings(db, config)
                delay = max(1, active.interval_seconds - (time.monotonic() - start))
                await asyncio.wait_for(wake.wait(), delay)
            except TimeoutError:
                break
            except Exception:
                log.exception("Ошибка чтения настроек")
                await asyncio.sleep(10)
                break


async def sender(db, bot, chat):
    async def send(event):
        return await bot.send_message(
            chat,
            event.body,
            reply_markup=expand(event),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    while True:
        try:
            if await deliver(db, send):
                log.info("Уведомление отправлено")
            await asyncio.sleep(3.2)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except Exception as e:
            log.error("Сбой отправки (%s), повтор через 30 с", type(e).__name__)
            await asyncio.sleep(30)


async def main():
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    config = Config.load()
    if set(config.filters.bodies) - set(BODIES.values()):
        raise ValueError("Неизвестный кузов, см. monitor/names.json")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd not in ("run", "once", "audit", "reconcile", "queue"):
        raise SystemExit("run | once | audit <ISO date> | reconcile <ISO date>")
    db = engine()
    try:
        await setup(db)
        if cmd == "queue":
            if len(sys.argv) == 2:
                return await queue(db)
            return await queue(db, sys.argv[2], int(sys.argv[3]))
        if cmd in ("audit", "reconcile"):
            since = datetime.fromisoformat(sys.argv[2])
            if not since.tzinfo:
                raise ValueError("Укажите часовой пояс")
            if cmd == "audit":
                return await audit(db, since)
            async with ClientSession(timeout=ClientTimeout(total=25)) as session:
                return await reconcile(
                    db,
                    ATI(session, partial(reserve, db)),
                    since,
                    (await settings(db, config)).filters,
                )
        async with (
            db.connect() as lock,
            ClientSession(timeout=ClientTimeout(total=25)) as session,
        ):
            if not await lock.scalar(text("SELECT pg_try_advisory_lock(731004)")):
                raise SystemExit("Монитор уже запущен")
            await lock.commit()
            source = ATI(session, partial(reserve, db))
            if cmd == "once":
                return await poll(db, source, config, True)
            if not os.getenv("TELEGRAM_CHAT_ID") or not os.getenv("TELEGRAM_BOT_TOKEN"):
                raise SystemExit("Заполните Telegram в .env")
            await recover_inflight(db)
            async with Bot(os.environ["TELEGRAM_BOT_TOKEN"]) as bot:
                async with asyncio.TaskGroup() as group:
                    wake = asyncio.Event()
                    owner = int(
                        os.getenv("TELEGRAM_ADMIN_ID") or os.environ["TELEGRAM_CHAT_ID"]
                    )
                    group.create_task(
                        listen(
                            db,
                            bot,
                            config,
                            owner,
                            wake,
                            int(os.environ["TELEGRAM_CHAT_ID"]),
                        )
                    )
                    group.create_task(poll(db, source, config, False, wake))
                    group.create_task(sender(db, bot, os.environ["TELEGRAM_CHAT_ID"]))
    finally:
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(main())
