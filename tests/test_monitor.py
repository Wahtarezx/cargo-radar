import json
from pathlib import Path
from unittest.mock import AsyncMock
import pytest
from monitor.domain import matches, message, price
from monitor.source import Filters, ATI


@pytest.fixture
def rows():
    return json.loads(Path(__file__).with_name("sample.json").read_text())


def test_passenger(rows):
    assert not matches(rows["61474"], Filters())
    assert matches(rows["64544"], Filters())
    assert not matches(
        dict(rows["64544"], tender_subject="Доставка сотрудников"), Filters()
    )


def test_filters(rows):
    t = rows["64544"]
    assert matches(t, Filters(regions=[151], min_tons=4, bodies=["тентованный"]))
    assert not matches(t, Filters(min_tons=5))
    assert not matches(t, Filters(regions=[99]))
    r = t["trips"][0]["routes"][0]
    r["from_country_id"] = 2
    assert matches(t, Filters())
    r["to_country_id"] = 2
    assert not matches(t, Filters())


def test_price(rows):
    assert "107,70" in price(rows["64485"])
    t = rows["64544"]
    assert "Недостаточно" in price(t)
    assert "100 ₽/рейс" in price(dict(t, contract_value=70000))
    assert "Недостаточно" in price(
        dict(t, contract_value=70000, contract_volume_unit_id=2)
    )


def test_change(rows):
    t = rows["64544"]
    assert "ТНП → &lt;тест&gt;" in message(dict(t, cargo_type_name="<тест>"), {}, t)
    assert 'href="https://ati.su/tenders/64544"' in message(t, {})
    assert "18.12.2026 23:00 МСК" in message(t, {})


async def test_partial(rows):
    source = ATI(None, None)
    page = {"count": 2, "tenders": [{"tender": rows["64544"]}]}
    source.request = AsyncMock(return_value=page)
    with pytest.raises(ValueError):
        await source.scan()
    source.request = AsyncMock(
        side_effect=[page, dict(page, tenders=[{"tender": rows["64485"]}])]
    )
    assert len(await source.scan()) == 2
