import asyncio
import time
from datetime import datetime
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    regions: list[int] = []
    min_tons: float | None = Field(None, ge=0)
    max_tons: float | None = Field(None, ge=0)
    bodies: list[str] = []

    @model_validator(mode="after")
    def validate_range(self):
        if (
            self.min_tons is not None
            and self.max_tons is not None
            and self.min_tons > self.max_tons
        ):
            raise ValueError("Неверные границы тоннажа")
        return self


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interval_seconds: int = Field(65, ge=60)
    filters: Filters = Filters()

    @classmethod
    def load(cls):
        with open("config.yaml", encoding="utf8") as f:
            return cls.model_validate(yaml.safe_load(f))


def parse_page(data):
    if data.get("is_boards_service_unavailable"):
        raise ValueError("Площадки временно недоступны")
    rows = [row["tender"] for row in data["tenders"]]
    for t in rows:
        if (
            not isinstance(t["id"], int)
            or t["status"] not in (1, 2)
            or not isinstance(t["trips"], list)
        ):
            raise ValueError("Неожиданный формат тендера")
        datetime.fromisoformat(t["change_date"])
    return rows


class ATI:
    def __init__(self, session, reserve):
        self.session = session
        self.reserve = reserve

    async def request(self, path, payload=None):
        while (delay := await self.reserve(time.time())) > 0:
            await asyncio.sleep(delay)
        async with self.session.request(
            "GET" if payload is None else "POST",
            "https://ati.su/gw/" + path,
            json=payload,
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            return await response.json()

    async def scan(self):
        found = {}
        total = None
        while total is None or len(found) < total:
            data = await self.request(
                "tenders/public/v1/tenders/search",
                dict(
                    take=500,
                    skip=len(found),
                    order_by=0,
                    tender_statuses=[1, 2],
                    tender_type=None,
                ),
            )
            rows = parse_page(data)
            if total is None:
                total = data["count"]
            if (
                total != data["count"]
                or not rows
                or any(t["id"] in found for t in rows)
                or len({t["id"] for t in rows}) != len(rows)
            ):
                raise ValueError("Пустой или несогласованный снимок ATI")
            found.update({t["id"]: t for t in rows})
        if len(found) != total:
            raise ValueError("Неполный снимок ATI")
        return found
