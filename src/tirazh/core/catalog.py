from datetime import datetime, timedelta, timezone

from .models import Offer, RequestDetails
from .profiles import CatalogProfile, PriceRow, Product, get_catalogs


MOSCOW = timezone(timedelta(hours=3))


def resolve_product(profile: CatalogProfile, details: RequestDetails) -> tuple[str, Product] | None:
    product_id = details.product_id
    if product_id is None and len(profile.products) == 1:
        return next(iter(profile.products.items()))
    if product_id in profile.products:
        return product_id, profile.products[product_id]
    return None


def requested_attributes(details: RequestDetails) -> dict[str, str | None]:
    legacy = {key: str(value) for key in ("format", "color", "sides") if (value := getattr(details, key)) is not None}
    return {**legacy, **details.attributes}


def display_attribute(key: str, value: str) -> str:
    if key == "color":
        return {"color": "Цветная печать", "bw": "Ч/б печать"}.get(value, value)
    return value


def matching_prices(catalog: str, details: RequestDetails, now: datetime) -> list[tuple[PriceRow, datetime]]:
    profile = get_catalogs()[catalog]
    product = resolve_product(profile, details)
    if product is None:
        return []
    product_id, _ = product
    attributes = requested_attributes(details)
    matches = []
    for row in profile.prices:
        if row.product_id != product_id or any(value.casefold() != (attributes.get(key) or "").casefold()
                                                for key, value in row.attributes.items()):
            continue
        ready_at = (now + timedelta(days=row.days)).replace(hour=row.hour, minute=0, second=0, microsecond=0)
        if ready_at > now:
            matches.append((row, ready_at))
    return matches


def find_offers(catalog: str, details: RequestDetails, now: datetime) -> list[Offer]:
    if details.deadline is None or details.deadline.tzinfo is None:
        raise ValueError("Для расчёта нужны дата и время с часовым поясом.")

    exact = []
    alternatives = {}
    profile = get_catalogs()[catalog]
    for row, ready_at in matching_prices(catalog, details, now):
        quantity, price = row.quantity, row.price_rub
        differences = {}
        if quantity != details.quantity:
            differences["quantity"] = f"Тираж {quantity} вместо {details.quantity} шт."
        if details.budget_rub is not None and price > details.budget_rub:
            differences["price"] = f"На {price - details.budget_rub} ₽ выше бюджета"
        if ready_at > details.deadline:
            differences["time"] = "Готовность позже указанного срока"
        product = profile.products[row.product_id]
        offer = Offer(
            id=row.id, product_id=row.product_id, product_title=product.title, format=row.attributes.get("format"),
            color=row.attributes.get("color"),
            sides=int(row.attributes["sides"]) if row.attributes.get("sides") in {"1", "2"} else None,
            specifications={product.attributes[key]: display_attribute(key, value) for key, value in row.attributes.items()},
            quantity=quantity, price_rub=price, ready_at=ready_at,
            change=next(iter(differences.values()), "Все условия соблюдены"),
        )
        if not differences:
            exact.append(offer)
        if len(differences) == 1:
            field = next(iter(differences))
            rank = {
                "quantity": abs(quantity - details.quantity),
                "price": price,
                "time": ready_at.timestamp(),
            }[field]
            candidate = (rank, price, ready_at)
            if field not in alternatives or candidate < alternatives[field][0]:
                alternatives[field] = (candidate, offer)
    if exact:
        return sorted(exact, key=lambda offer: (offer.price_rub, offer.ready_at))[:3]
    return [alternatives[key][1] for key in ("quantity", "price", "time") if key in alternatives]
