import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import Offer, RequestDetails


MOSCOW = timezone(timedelta(hours=3))
CATALOGS = {"central": "Центральная типография", "north": "Северная типография"}
CATALOG_DIR = Path(__file__).resolve().parents[1] / "catalogs"


def find_offers(catalog: str, details: RequestDetails, now: datetime) -> list[Offer]:
    if details.deadline is None or details.deadline.tzinfo is None:
        raise ValueError("Для расчёта нужны дата и время с часовым поясом.")

    exact = []
    alternatives = {}
    with (CATALOG_DIR / f"{catalog}.csv").open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            if (row["format"], row["color"], int(row["sides"])) != (
                details.format, details.color, details.sides
            ):
                continue
            quantity, price = int(row["quantity"]), int(row["price_rub"])
            ready_at = (now + timedelta(days=int(row["days"]))).replace(
                hour=int(row["hour"]), minute=0, second=0, microsecond=0
            )
            differences = {}
            if quantity != details.quantity:
                differences["quantity"] = f"Тираж {quantity} вместо {details.quantity} шт."
            if details.budget_rub is not None and price > details.budget_rub:
                differences["price"] = f"На {price - details.budget_rub} ₽ выше бюджета"
            if ready_at > details.deadline:
                differences["time"] = "Готовность позже указанного срока"
            offer = Offer(
                id=row["id"], format=row["format"], color=row["color"],
                sides=int(row["sides"]), quantity=quantity, price_rub=price,
                ready_at=ready_at, change=next(iter(differences.values()), "Все условия соблюдены"),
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
