import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import asyncio
from aiogram import Bot
from aiogram.types import Update
from aiogram.methods import EditMessageText
from monitor.menu import dispatcher
from monitor.source import Config
from monitor.route_menu import render, expand


def example(count=57):
    t = json.loads(Path(__file__).with_name("sample.json").read_text())["64544"]
    p = t["trips"][0]
    p["routes"] = [dict(p["routes"][0], distance=10000 + i) for i in range(count)]
    return SimpleNamespace(
        id=12, tender=t["id"], body="Карточка", kind="new", payload=t, telegram_id=9
    )


def test_route_pages():
    event = example()
    assert expand(example(6)) is None
    assert expand(event).inline_keyboard[0][0].callback_data == "route:12:0"
    pages = [render(event, {"72": "А&Б"}, i) for i in range(10)]
    assert all('href="https://ati.su/tenders/64544"' in text for text, _ in pages)
    assert "55–57 из 57" in pages[-1][0]
    assert "А&amp;Б" in pages[0][0]
    joined = "".join(p[0] for p in pages)
    for i in range(57):
        assert joined.count(f"{10000 + i} км") == 1
    assert render(event, {}, -1) == (event.body, expand(event))


async def test_group_pages():
    dp = dispatcher(None, Config(), 42, asyncio.Event(), -10)
    bot = Bot("555555:fake")

    async def click(chat, page):
        msg = dict(
            message_id=9,
            chat=dict(id=chat, type="group"),
            date=1797427700,
            text="Карточка",
        )
        user = dict(id=51, is_bot=False, first_name="Test")
        cb = {
            "id": "1",
            "from": user,
            "message": msg,
            "data": f"route:12:{page}",
            "chat_instance": "a",
        }
        await dp.feed_update(
            bot, Update.model_validate(dict(update_id=1, callback_query=cb))
        )

    with (
        patch(
            "monitor.route_menu.read_event",
            new_callable=AsyncMock,
            return_value=(example(), {}),
        ),
        patch.object(Bot, "__call__", new_callable=AsyncMock) as api,
    ):
        await click(-11, 1)
        assert not api.called
        await click(-10, 1)
        edit = api.await_args.args[0]
        assert isinstance(edit, EditMessageText) and "7–12" in edit.text
        await click(-10, -1)
        assert api.await_args.args[0].text == "Карточка"
