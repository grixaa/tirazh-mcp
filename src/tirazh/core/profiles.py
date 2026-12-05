import csv
import os
import re
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError


DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "catalogs" / "profiles.toml"
PROFILE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")


class PriceRow(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    format: Literal["A4", "A5", "A6"]
    color: Literal["color", "bw"]
    sides: int = Field(ge=1, le=2)
    quantity: int = Field(gt=0, le=100_000)
    price_rub: int = Field(gt=0, le=10_000_000)
    days: int = Field(ge=0, le=365)
    hour: int = Field(ge=0, le=23)


@dataclass(frozen=True)
class CatalogProfile:
    title: str
    prices: tuple[PriceRow, ...]


def _read_prices(path: Path) -> tuple[PriceRow, ...]:
    prices = []
    ids = set()
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames is None or set(reader.fieldnames) != set(PriceRow.model_fields):
            raise ValueError(f"В прайсе {path.name} ожидаются колонки {', '.join(PriceRow.model_fields)}.")
        for row in reader:
            try:
                price = PriceRow.model_validate(row)
            except ValidationError as error:
                column = error.errors(include_input=False)[0]["loc"][0]
                raise ValueError(f"Прайс {path.name}, строка {reader.line_num}: проверьте поле {column}.") from error
            if not price.id.strip() or price.id in ids:
                raise ValueError(f"Прайс {path.name}, строка {reader.line_num}: нужен уникальный id позиции.")
            ids.add(price.id)
            prices.append(price)
    if not prices:
        raise ValueError(f"В прайсе {path.name} нужна хотя бы одна позиция.")
    return tuple(prices)


@lru_cache(maxsize=8)
def _load_catalogs(config: Path) -> dict[str, CatalogProfile]:
    with config.open("rb") as file:
        profiles = tomllib.load(file).get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError(f"В {config.name} нужна хотя бы одна секция [profiles.<id>].")

    catalogs = {}
    for profile_id, settings in profiles.items():
        if not PROFILE_ID.fullmatch(profile_id) or not isinstance(settings, dict):
            raise ValueError(f"В {config.name} неверный идентификатор профиля {profile_id!r}.")
        title, csv_file = settings.get("title"), settings.get("csv")
        if not isinstance(title, str) or not title.strip() or not isinstance(csv_file, str) or not csv_file.strip():
            raise ValueError(f"В профиле {profile_id!r} нужны непустые поля title и csv.")
        catalogs[profile_id] = CatalogProfile(title.strip(), _read_prices(config.parent / csv_file))
    return catalogs


def get_catalogs() -> dict[str, CatalogProfile]:
    configured_path = os.getenv("TIRAZH_CATALOG_CONFIG")
    return _load_catalogs(Path(configured_path).resolve() if configured_path else DEFAULT_CONFIG)
