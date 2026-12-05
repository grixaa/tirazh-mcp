import csv
import os
import re
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError


DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "catalogs" / "profiles.toml"
PROFILE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")


class PriceRow(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    quantity: int = Field(gt=0, le=100_000)
    price_rub: int = Field(gt=0, le=10_000_000)
    days: int = Field(ge=0, le=365)
    hour: int = Field(ge=0, le=23)
    product_id: str
    attributes: dict[str, str]


class Product(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    aliases: list[str] = Field(default_factory=list)
    attributes: dict[str, str] = Field(default_factory=dict)
    unit_label: str = Field(default="одна единица", max_length=80)


@dataclass(frozen=True)
class CatalogProfile:
    title: str
    prices: tuple[PriceRow, ...]
    products: dict[str, Product]
    example_request: str = ""


BASE_COLUMNS = {"id", "quantity", "price_rub", "days", "hour"}
LEGACY_ATTRIBUTES = {"format": "Формат", "color": "Цветность", "sides": "Стороны"}
LEGACY_PRODUCT = Product(title="Листовки", aliases=["листовка"], attributes=LEGACY_ATTRIBUTES, unit_label="одна листовка")


def _read_prices(path: Path, products: dict[str, Product], legacy: bool) -> tuple[PriceRow, ...]:
    prices = []
    ids = set()
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        columns = BASE_COLUMNS | ({"product_id"} if not legacy else set())
        columns.update(key for product in products.values() for key in product.attributes)
        if reader.fieldnames is None or set(reader.fieldnames) != columns or len(reader.fieldnames) != len(columns):
            raise ValueError(f"В прайсе {path.name} ожидаются колонки {', '.join(sorted(columns))}.")
        for row in reader:
            product_id = "flyers" if legacy else (row.get("product_id") or "").strip()
            product = products.get(product_id)
            if product is None:
                raise ValueError(f"Прайс {path.name}, строка {reader.line_num}: неизвестный товар {product_id!r}.")
            attributes = {key: (row.get(key) or "").strip() for key in product.attributes}
            if any(not value for value in attributes.values()):
                raise ValueError(f"Прайс {path.name}, строка {reader.line_num}: заполните поля товара {product_id!r}.")
            if legacy and (
                attributes["format"] not in {"A4", "A5", "A6"}
                or attributes["color"] not in {"color", "bw"} or attributes["sides"] not in {"1", "2"}
            ):
                raise ValueError(f"Прайс {path.name}, строка {reader.line_num}: неверные параметры листовок.")
            try:
                price = PriceRow.model_validate({**row, "product_id": product_id, "attributes": attributes})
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


def _read_products(settings: dict, profile_id: str) -> tuple[dict[str, Product], bool]:
    if "products" not in settings:
        return {"flyers": LEGACY_PRODUCT}, True
    raw = settings["products"]
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"В профиле {profile_id!r} нужна хотя бы одна секция products.")
    products = {}
    for product_id, data in raw.items():
        if not PROFILE_ID.fullmatch(product_id):
            raise ValueError(f"Неверный идентификатор товара {product_id!r}.")
        product = Product.model_validate(data)
        if any(not PROFILE_ID.fullmatch(key) or key in BASE_COLUMNS | {"product_id"} for key in product.attributes):
            raise ValueError(f"В товаре {product_id!r} есть недопустимое имя параметра.")
        products[product_id] = product
    return products, False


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
        products, legacy = _read_products(settings, profile_id)
        example = settings.get("example_request", "")
        if not isinstance(example, str):
            raise ValueError(f"В профиле {profile_id!r} example_request должен быть строкой.")
        catalogs[profile_id] = CatalogProfile(title.strip(), _read_prices(config.parent / csv_file, products, legacy), products, example)
    return catalogs


def get_catalogs() -> dict[str, CatalogProfile]:
    configured_path = os.getenv("TIRAZH_CATALOG_CONFIG")
    return _load_catalogs(Path(configured_path).resolve() if configured_path else DEFAULT_CONFIG)


def catalog_context(profile: CatalogProfile) -> dict:
    result = {}
    for product_id, product in profile.products.items():
        rows = [row for row in profile.prices if row.product_id == product_id]
        result[product_id] = {
            "title": product.title,
            "aliases": product.aliases,
            "attributes": {
                key: {"label": label, "values": sorted({row.attributes[key] for row in rows})}
                for key, label in product.attributes.items()
            },
        }
    return result
