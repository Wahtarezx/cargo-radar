from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from pathlib import Path
import json
import pytest
from monitor.archive import page
from monitor.source import Filters


async def test_closed_dates_and_types():
    sample = json.loads(Path(__file__).with_name("sample.json").read_text())["64544"]
    end = datetime(2026, 12, 16, 14, tzinfo=timezone.utc)
    since = end - timedelta(hours=1)

    def row(i, when):
        return {
            "tender": dict(
                sample, id=i, tender_type=1, status=4, close_date=when.isoformat()
            )
        }

    src = AsyncMock()
    src.request.return_value = {
        "count": 503,
        "tenders": [row(1, since), row(2, end), row(3, end + timedelta(seconds=1))],
    }
    selected, offset, _ = await page(src, since, end, 500, 1, Filters())
    assert list(selected) == [2] and offset is None
    assert src.request.await_args.args[1]["skip"] == 500
    src.request.return_value = {
        "count": 700,
        "tenders": [row(4, since - timedelta(days=1))],
    }
    assert await page(src, since, end, 0, 1, Filters()) == ({}, None, 1)
    with pytest.raises(ValueError):
        await page(src, since, end, 0, 0, Filters())


async def test_incomplete_archive():
    src = AsyncMock()
    now = datetime.now(timezone.utc)
    for result in [
        {"count": 1, "tenders": []},
        {"count": 0, "tenders": [], "is_boards_service_unavailable": True},
    ]:
        src.request.return_value = result
        with pytest.raises(ValueError):
            await page(src, now, now, 0, 0, Filters())
