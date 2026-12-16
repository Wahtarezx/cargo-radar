import re
import json
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from html import escape

NAMES = json.loads(Path(__file__).with_name("names.json").read_text())
BODIES = {int(k): v for k, v in NAMES["car_types"].items()}
PASSENGER = re.compile(
    r"пассажир(?!ск\w*\s+(?:шин|сиден|вагон))|перевозк\w*\s+(?:людей|детей|работник|сотрудник|персонал|учащих|спортсмен|турист)|доставк\w*\s+(?:сотрудник|работник|персонал)|вахтов\w+ автобус|заказн\w+ автобус|услуги такси",
    re.I,
)


def body_names(truck):
    mask = int(truck.get("car_types") or 0)
    return [v for k, v in BODIES.items() if k and mask & k == k]


def routes(t):
    return [(p, r) for p in t["trips"] for r in p["routes"]]


def matches(t, f):
    if PASSENGER.search(
        " ".join(t.get(k) or "" for k in ("cargo_type_name", "tender_subject"))
    ):
        return False
    for p, r in routes(t):
        if not any(
            r.get(s + "_country_id") == 1
            and (not f.regions or r.get(s + "_region_id") in f.regions)
            for s in ("from", "to")
        ):
            continue
        if not f.bodies and f.min_tons is None and f.max_tons is None:
            return True
        for truck in p["trucks"]:
            tons = truck.get("loading_capacity")
            if f.min_tons is not None and (not tons or tons < f.min_tons):
                continue
            if f.max_tons is not None and (not tons or tons > f.max_tons):
                continue
            if not f.bodies or set(f.bodies).intersection(body_names(truck)):
                return True
    return False


def money(n):
    return f"{n:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00")


def price(t):
    rs = routes(t)
    if t["currency_id"] == 1 and len(rs) == 1:
        r = rs[0][1]
        if (r.get("starting_bet_for_truck") or 0) > 0 and (r.get("distance") or 0) > 0:
            return f"По стартовой ставке ≈ {money(r['starting_bet_for_truck'] / r['distance'])} ₽/км"
        if (
            t["contract_volume_unit_id"] == 1
            and (t["contract_volume"] or 0) > 0
            and (t["contract_value"] or 0) > 0
        ):
            return f"В среднем ≈ {money(t['contract_value'] / t['contract_volume'])} ₽/рейс"
    return "Недостаточно данных для расчёта цены рейса в ₽"


def date(s):
    return (
        datetime.fromisoformat(s)
        .astimezone(ZoneInfo("Europe/Moscow"))
        .strftime("%d.%m.%Y %H:%M")
        if s
        else "—"
    )


def link(i):
    return f'<a href="https://ati.su/tenders/{int(i)}">Открыть тендер на ATI.SU</a>'


def route_lines(t, cities):
    def point(r, s):
        i = r.get(s + "_city_id")
        return cities.get(str(i)) or (
            f"город №{i}" if i else f"регион №{r.get(s + '_region_id') or '—'}"
        )

    currency = NAMES["currencies"].get(str(t["currency_id"]), "валюта не указана")
    lines = []
    for p, r in routes(t):
        line = f"{point(r, 'from')} → {point(r, 'to')} · {r.get('distance') or '—'} км · {r.get('number_of_trucks') or '—'} маш."
        if r.get("starting_bet_for_truck"):
            line += f" · старт {money(r['starting_bet_for_truck'])} {currency}/маш."
        trucks = []
        for tr in p["trucks"]:
            mask = int(tr.get("car_types") or 0)
            name = BODIES.get(mask) or ", ".join(body_names(tr)) or "кузов не указан"
            trucks.append(
                f"{name}, {tr.get('loading_capacity') or '—'} т, {tr.get('volume') or '—'} м³"
            )
        lines.append(line + "\n" + " / ".join(trucks)[:220])
    return lines


def describe(t, cities):
    lines = route_lines(t, cities)
    currency = NAMES["currencies"].get(str(t["currency_id"]), "валюта не указана")
    phase = {p["phase_type"]: p for p in t["phases"]}
    period = phase.get(1, {})
    freq = str(t["intensity_min"] or "—")
    if t["intensity_max"]:
        freq += "–" + str(t["intensity_max"])
    unit = NAMES["volume_units"].get(str(t["intensity_unit_id"]), "")
    interval = NAMES["intensity_periods"].get(str(t["intensity_period_id"]), "")
    info = {
        "Груз": t["cargo_type_name"] or "не указан",
        "Предмет": (t["tender_subject"] or "")[:350],
        "Маршруты": "\n".join(lines[:6])
        + (f"\nЕщё {len(lines) - 6} по кнопке ниже" if len(lines) > 6 else ""),
        "Интенсивность": f"{freq} {unit} {interval}"
        if t["intensity_min"]
        else "не указана",
        "Контракт": f"{money(t['contract_value'])} {currency}"
        if t["contract_value"]
        else "",
        "Цена": price(t),
        "Приём до": date(phase.get(0, {}).get("end_date")) + " МСК",
        "Перевозки": date(period.get("start_date"))[:10]
        + " — "
        + date(period.get("end_date"))[:10],
    }
    return info


def message(t, cities, old=None):
    info = describe(t, cities)
    if old is None:
        title = "Новый тендер"
        lines = [f"{k}: {v}" for k, v in info.items() if v]
    else:
        title = "Изменён тендер"
        before = describe(old, cities)
        lines = [
            f"{k}: {before[k] or '—'} → {v or '—'}"[:260]
            for k, v in info.items()
            if before[k] != v
        ]
        if not lines:
            lines = [
                "Изменены "
                + ", ".join(
                    label for k, label in TRACK.items() if old.get(k) != t.get(k)
                )
            ]
    text = "\n".join(lines)
    if len(text) > 3000:
        text = text[:2200] + "…\n" + text[-700:]
    return f"<b>{title} №{t['id']}</b>\n{escape(text)}\n{link(t['id'])}"


TRACK = dict(
    trips="маршруты или транспорт",
    phases="этапы",
    cargo_type_name="груз",
    cargo_adr="ADR",
    contract_value="сумма",
    currency_id="валюта",
    contract_volume="объём",
    contract_volume_unit_id="единица объёма",
    intensity_min="частота",
    intensity_max="частота",
    intensity_unit_id="единица интенсивности",
    intensity_period_id="периодичность",
    tender_subject="предмет",
    status="статус",
    active_status="этап",
    documents_count="количество документов",
    cashless_with_vat="НДС",
    cashless_without_vat="оплата без НДС",
    cash="наличная оплата",
)
