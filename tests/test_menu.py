import asyncio
from unittest.mock import AsyncMock, patch
from aiogram import Bot
from aiogram.types import Update
import pytest
from monitor.menu import change, view, dispatcher, tons, OPTIONS, PAGE
from monitor.source import Config


def test_controls():
    cfg = Config()
    for action in (
        "regions:151",
        "regions:1",
        "bodies:1",
        "tons:3,5-20",
        "interval:120",
    ):
        change(cfg, action)
    assert cfg.filters.regions == [151, 1] and cfg.filters.bodies == ["тентованный"]
    assert cfg.filters.min_tons == 3.5 and cfg.filters.max_tons == 20
    assert cfg.interval_seconds == 120
    change(cfg, "regions:151")
    assert cfg.filters.regions == [1]
    change(cfg, "reset")
    assert cfg == Config()
    for value in ("0-10", "10-2", "-", "nan", "10", "-0"):
        with pytest.raises(ValueError):
            tons(value)
    for screen, values in OPTIONS.items():
        for page in range((len(values) + PAGE - 1) // PAGE):
            for row in view(cfg, screen, page)["reply_markup"].inline_keyboard:
                assert all(len(b.callback_data.encode()) <= 64 for b in row)


async def test_dispatch():
    cfg = Config()
    wake = asyncio.Event()
    bot = Bot("555555:fake")
    dp = dispatcher(None, cfg, 42, wake)

    async def save(db, defaults, change=None):
        if change:
            change(cfg)
        return cfg

    async def feed(uid, content):
        user = {"id": uid, "is_bot": False, "first_name": "Test"}
        msg = {
            "message_id": 9,
            "from": user,
            "chat": {"id": uid, "type": "private"},
            "date": 1797427700,
            "text": content,
        }
        event = (
            {"message": msg}
            if not content.startswith("cr:")
            else {
                "callback_query": {
                    "id": "1",
                    "from": user,
                    "message": msg,
                    "data": content,
                    "chat_instance": "1",
                }
            }
        )
        await dp.feed_update(bot, Update.model_validate(dict(update_id=1, **event)))

    with (
        patch("monitor.menu.settings", save),
        patch.object(Bot, "__call__", new_callable=AsyncMock) as api,
    ):
        await feed(41, "/settings")
        await feed(41, "cr:set:0:regions:151")
        assert not api.called and not cfg.filters.regions
        await feed(42, "/settings")
        assert api.await_count == 1
        await feed(42, "cr:set:0:regions:151")
        assert cfg.filters.regions == [151] and wake.is_set()
        await feed(42, "cr:page:weight:0")
        await feed(42, "2,5-10")
        assert cfg.filters.min_tons == 2.5
        await feed(42, "cr:set:0:reset")
        assert cfg == Config()
