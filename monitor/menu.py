import logging
import re
from aiogram import Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    BotCommand,
    BotCommandScopeChat,
)
from aiogram.exceptions import TelegramBadRequest
from .domain import BODIES, NAMES
from .source import Filters
from .storage import settings
from .route_menu import navigate

REGIONS = {int(k): v for k, v in NAMES["regions"].items()}
OPTIONS = {"regions": REGIONS, "bodies": BODIES}
INTERVALS = (65, 90, 120, 180, 240)
PAGE = 8


def tons(text):
    text = text.strip().replace(",", ".")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)?\s*[-–—]\s*(\d+(?:\.\d+)?)?", text)
    if not match or not any(match.groups()):
        raise ValueError
    low, high = [float(x) if x else None for x in match.groups()]
    if any(n is not None and not 0 < n <= 10000 for n in (low, high)) or (
        low and high and low > high
    ):
        raise ValueError
    return low, high


def change(cfg, action):
    kind, _, arg = action.partition(":")
    f = cfg.filters
    if kind == "reset":
        cfg.filters = Filters()
        cfg.interval_seconds = 65
    elif kind == "interval" and int(arg) in INTERVALS:
        cfg.interval_seconds = int(arg)
    elif kind == "tons":
        f.min_tons, f.max_tons = tons(arg) if arg else (None, None)
    elif kind in OPTIONS:
        values = getattr(f, kind)
        if not arg:
            values.clear()
        else:
            key = int(arg)
            label = OPTIONS[kind][key]
            value = key if kind == "regions" else label
            if value in values:
                values.remove(value)
            else:
                values.append(value)
    else:
        raise ValueError


def button(text, action):
    return InlineKeyboardButton(text=text, callback_data="cr:" + action)


def view(cfg, screen="home", page=0):
    f = cfg.filters
    rows = []

    def add(label, action):
        rows.append([button(label, action)])

    weight = (
        " ".join(
            f"{word} {v:g} т"
            for word, v in [("от", f.min_tons), ("до", f.max_tons)]
            if v is not None
        )
        or "любой"
    )
    if screen in OPTIONS:
        options = sorted(OPTIONS[screen].items(), key=lambda x: x[1].casefold())
        selected = getattr(f, screen)
        pages = (len(options) + PAGE - 1) // PAGE
        title = (
            "Регионы погрузки или выгрузки" if screen == "regions" else "Типы кузова"
        )
        text = f"{title} · {page + 1}/{pages}\nМожно выбрать несколько. Изменения сохраняются сразу.\nВыбрано: {len(selected) or 'все'}"
        for key, label in options[page * PAGE : (page + 1) * PAGE]:
            checked = (key if screen == "regions" else label) in selected
            add(("✅ " if checked else "") + label, f"set:{page}:{screen}:{key}")
        rows.append(
            [
                button("← Назад", f"page:{screen}:{(page - 1) % pages}"),
                button("Далее →", f"page:{screen}:{(page + 1) % pages}"),
            ]
        )
        add("Снять ограничения", f"set:0:{screen}:")
    elif screen == "weight":
        text = f"Грузоподъёмность · {weight}\n\nВыбери диапазон или пришли свой в тоннах.\nПримеры: 3,5-20, 5- (от 5 т), -10 (до 10 т)."
        rows.append(
            [
                button(v + " т", "set:0:tons:" + v)
                for v in ["-3", "3-10", "10-20", "20-"]
            ]
        )
        add("Любой тоннаж", "set:0:tons:")
    elif screen == "time":
        text = f"Интервал опроса · {cfg.interval_seconds} сек.\nОбщий лимит ATI действует и для справочников."
        for v in INTERVALS:
            add(
                ("✅ " if cfg.interval_seconds == v else "") + str(v) + " сек.",
                f"set:0:interval:{v}",
            )
    elif screen == "confirm":
        text = "Снять ограничения по регионам, тоннажу и кузову и вернуть интервал 65 секунд?"
        add("Да, сбросить", "set:0:reset")
    else:

        def summary(values):
            return (
                ", ".join(values[:4])
                + (f" и ещё {len(values) - 4}" if len(values) > 4 else "")
                if values
                else "все"
            )

        text = f"Cargo Radar · Настройки\n\nРегионы: {summary([REGIONS.get(i, str(i)) for i in f.regions])}\nТоннаж: {weight}\nКузова: {summary(f.bodies)}\nИнтервал: {cfg.interval_seconds} сек.\n\nФильтры действуют со следующей проверки. Старые тендеры повторно не рассылаются."
        for label, target in [
            ("📍 Регионы", "regions"),
            ("⚖️ Тоннаж", "weight"),
            ("🚛 Кузова", "bodies"),
            ("⏱ Интервал", "time"),
            ("Сбросить настройки", "confirm"),
        ]:
            add(label, "page:" + target + ":0")
    if screen != "home":
        add("‹ К настройкам", "page:home:0")
    return dict(text=text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def dispatcher(db, defaults, owner, wake, chat=None):
    dp = Dispatcher()
    waiting = False
    dp.message.filter(F.chat.id == owner, F.from_user.id == owner)

    @dp.callback_query(
        F.message.chat.id == (chat or owner),
        F.data.regexp(r"^route:[0-9]{1,10}:(?:-1|[0-9]{1,6})$"),
    )
    async def route_click(query):
        await navigate(query, db)

    @dp.message(Command("settings", "start", "filters"))
    async def open_menu(msg):
        nonlocal waiting
        waiting = False
        await msg.answer(**view(await settings(db, defaults)))

    @dp.callback_query(
        F.from_user.id == owner, F.message.chat.id == owner, F.data.startswith("cr:")
    )
    async def click(query):
        nonlocal waiting
        parts = query.data.split(":", 3)
        try:
            if parts[1] == "set":
                action = parts[3]
                cfg = await settings(db, defaults, lambda c: change(c, action))
                wake.set()
                screen = action.split(":")[0]
                if screen not in OPTIONS:
                    screen = "home"
                page = int(parts[2])
                await query.answer("Сохранено")
            else:
                screen, page = parts[2], int(parts[3])
                cfg = await settings(db, defaults)
                await query.answer()
            waiting = screen == "weight"
            await query.message.edit_text(**view(cfg, screen, page))
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise

    @dp.message(F.text)
    async def custom(msg):
        nonlocal waiting
        if not waiting:
            return
        try:
            cfg = await settings(db, defaults, lambda c: change(c, "tons:" + msg.text))
        except ValueError:
            await msg.answer(
                "Проверь границы. Например, 3,5-20. Для отмены отправь /settings."
            )
            return
        waiting = False
        wake.set()
        await msg.answer(**view(cfg))

    return dp


async def listen(db, bot, defaults, owner, wake, chat):
    dp = dispatcher(db, defaults, owner, wake, chat)
    try:
        if owner > 0:
            await bot.set_my_commands(
                [BotCommand(command="settings", description="Настройки мониторинга")],
                scope=BotCommandScopeChat(chat_id=owner),
                request_timeout=10,
            )
    except Exception as e:
        logging.warning("Не удалось зарегистрировать меню: %s", type(e).__name__)
    await dp.start_polling(
        bot,
        handle_signals=False,
        close_bot_session=False,
        handle_as_tasks=False,
        allowed_updates=["message", "callback_query"],
    )
