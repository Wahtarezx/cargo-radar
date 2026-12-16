"""Show the route snapshot that belongs to a particular notification."""

from html import escape
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from .domain import link, route_lines, routes
from .storage import events, state

PAGE_SIZE = 6


def button(label, event_id, page):
    return InlineKeyboardButton(text=label, callback_data=f"route:{event_id}:{page}")


def expand(event):
    if (
        event.kind in ("new", "recovered", "changed")
        and len(routes(event.payload)) > PAGE_SIZE
    ):
        return InlineKeyboardMarkup(
            inline_keyboard=[[button("Показать все маршруты", event.id, 0)]]
        )
    return None


def render(event, cities, page):
    if page == -1:
        return event.body, expand(event)
    lines = route_lines(event.payload, cities)
    total = len(lines)
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    if not 0 <= page < pages:
        raise ValueError("Нет такой страницы")
    start = page * PAGE_SIZE
    end = min(total, start + PAGE_SIZE)
    text = f"<b>Тендер №{event.tender} · маршруты {start + 1}–{end} из {total}</b>\n\n"
    text += "\n\n".join(
        f"<b>{n + 1}.</b> {escape(lines[n])}" for n in range(start, end)
    )
    text += "\n\n" + link(event.tender)
    nav = []
    if page:
        nav.append(button("← Назад", event.id, page - 1))
    if page + 1 < pages:
        nav.append(button("Далее →", event.id, page + 1))
    rows = [nav] if nav else []
    rows.append([button("К уведомлению", event.id, -1)])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def read_event(db, event_id):
    async with db.connect() as c:
        event = (await c.execute(select(events).where(events.c.id == event_id))).first()
        cities = await c.scalar(select(state.c.cities))
    return event, cities


async def navigate(query, db):
    _, event_id, page = query.data.split(":")
    event, cities = await read_event(db, int(event_id))
    if not event or event.telegram_id != query.message.message_id:
        await query.answer("Уведомление недоступно", show_alert=True)
        return
    try:
        text, markup = render(event, cities, int(page))
    except ValueError:
        await query.answer("Страница недоступна")
        return
    await query.answer()
    try:
        await query.message.edit_text(
            text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise
