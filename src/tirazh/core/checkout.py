from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from .catalog import find_offers, matching_prices, requested_attributes, resolve_product
from .models import Conversation, Interpretation, RequestDetails
from .profiles import CatalogProfile, get_catalogs


DISCOUNT_REPLY = "Скидки в прайсе не указаны. Могу поискать более дешёвый вариант по сроку или тиражу."


def format_rubles(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " ₽"


def describe_unit_price(conversation: Conversation, details: RequestDetails, now: datetime) -> str:
    profile = get_catalogs()[conversation.catalog]
    product = resolve_product(profile, details)
    if product is None:
        return product_question(profile)
    product_id, item = product
    prices = [row for row, _ in matching_prices(conversation.catalog, details, now)]
    selected = next((offer for offer in conversation.offers
                     if offer.id == conversation.selected and offer.product_id == product_id), None)
    if selected:
        basis = selected
    else:
        if not prices:
            missing = missing_attributes(item.attributes, details)
            if not missing:
                return "Для таких параметров печати в прайсе нет цены за тираж."
            return f"Чтобы посчитать цену за штуку, уточните: {', '.join(missing)}."
        same_quantity = [row for row in prices if row.quantity == details.quantity]
        basis = min(same_quantity or prices, key=lambda row: row.price_rub)

    average = (Decimal(basis.price_rub) / basis.quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    per_copy = f"{average:,.2f}".replace(",", " ").rstrip("0").rstrip(".").replace(".", ",")
    answer = f"В тираже {basis.quantity} шт. за {format_rubles(basis.price_rub)} {item.unit_label} стоит {per_copy} ₽."
    if not any(row.quantity == 1 for row in prices):
        answer += " В прайсе нет отдельной цены на одну штуку."
    return answer


def describe_price(conversation: Conversation, details: RequestDetails, now: datetime) -> str:
    profile = get_catalogs()[conversation.catalog]
    product = resolve_product(profile, details)
    if product is None:
        return product_question(profile)
    missing = missing_attributes(product[1].attributes, details)
    if details.quantity is None:
        missing.append("тираж")
    if missing:
        return f"Чтобы назвать цену, уточните: {', '.join(missing)}."
    prices = matching_prices(conversation.catalog, details, now)
    if not prices:
        return "Для такого формата, цветности и числа сторон в прайсе нет цены."
    exact = [(row, ready_at) for row, ready_at in prices if row.quantity == details.quantity]
    if exact:
        row, ready_at = min(exact, key=lambda item: (item[0].price_rub, item[1]))
        return f"{row.quantity} шт. — от {format_rubles(row.price_rub)}. Готовность {ready_at:%d.%m к %H:%M} мск."
    nearest = min((row for row, _ in prices), key=lambda row: (abs(row.quantity - details.quantity), row.price_rub))
    return (
        f"Для {details.quantity} шт. в прайсе нет цены. "
        f"Ближайший тираж — {nearest.quantity} шт., от {format_rubles(nearest.price_rub)}."
    )


def missing_attributes(labels: dict[str, str], details: RequestDetails) -> list[str]:
    values = requested_attributes(details)
    return [label.lower() for key, label in labels.items() if not values.get(key)]


def product_question(profile: CatalogProfile) -> str:
    names = ", ".join(item.title for item in profile.products.values())
    return f"Какой товар вам нужен? В этом каталоге доступны: {names}."


def apply_interpretation(
    conversation: Conversation, result: Interpretation, text: str, now: datetime
) -> str:
    if result.intent == "greeting":
        return "Здравствуйте! Что хотите напечатать?"
    if result.intent == "small_talk":
        return "Всё хорошо, спасибо! Могу помочь подобрать тираж и срок печати."
    if result.intent == "discount":
        return DISCOUNT_REPLY
    if result.intent == "unsupported":
        return product_question(get_catalogs()[conversation.catalog])
    if result.intent == "stop":
        conversation.details = RequestDetails()
        conversation.offers = []
        conversation.selected = None
        return "Хорошо, остановимся. Если решите посчитать другой тираж, просто напишите."
    if result.intent == "select":
        return select_offer(conversation, result, text, now)
    details = merge_details(get_catalogs()[conversation.catalog], conversation.details, result.details)
    if result.intent == "unit_price":
        return describe_unit_price(conversation, details, now)
    if result.intent == "price":
        return describe_price(conversation, details, now)

    conversation.details = details
    conversation.selected = None
    if result.invalid_budget:
        conversation.details.budget_rub = None
        conversation.offers = []
        return "Бюджет должен быть больше нуля. Какую сумму учитывать?"
    return quote_order(conversation, now)


def merge_details(profile: CatalogProfile, previous: RequestDetails, changes: RequestDetails) -> RequestDetails:
    updates = changes.model_dump(exclude_unset=True)
    current_product = resolve_product(profile, previous)
    requested = changes.product_id
    if requested is not None and (current_product is None or requested != current_product[0]):
        previous = previous.model_copy(update={"attributes": {}, "format": None, "color": None, "sides": None, "quantity": None})
    if "attributes" in updates:
        updates["attributes"] = {**previous.attributes, **updates["attributes"]}
    if changes.deadline_date is not None:
        updates["deadline"] = None
    elif changes.deadline is not None:
        updates["deadline_date"] = None
    return previous.model_copy(update=updates)


def select_offer(conversation: Conversation, result: Interpretation, text: str, now: datetime) -> str:
    evidence = (result.confirmation_text or "").strip().casefold()
    if not evidence or evidence not in text.casefold() or "?" in text:
        return "Уточните, какой вариант вы хотите выбрать."
    choice = next((offer for offer in conversation.offers if offer.id == result.selected_offer_id), None)
    if choice is None:
        return "Уточните тираж или срок из показанных вариантов."
    if choice.ready_at <= now:
        conversation.offers = []
        conversation.selected = None
        return "Прежний срок готовности уже прошёл. Укажите новый срок, и я пересчитаю заказ."
    conversation.selected = choice.id
    return "Вариант выбран. Проверьте тираж, сумму и срок. До оплаты условия можно изменить сообщением."


def quote_order(conversation: Conversation, now: datetime) -> str:
    details = conversation.details
    profile = get_catalogs()[conversation.catalog]
    product = resolve_product(profile, details)
    if product is None:
        conversation.offers = []
        return product_question(profile)
    missing = missing_attributes(product[1].attributes, details)
    if details.quantity is None:
        missing.append("тираж")
    if details.deadline is None or details.deadline.tzinfo is None:
        missing.append("дату и время готовности")
    if missing:
        conversation.offers = []
        if missing == ["дату и время готовности"] and details.deadline_date is not None:
            return f"К какому времени {details.deadline_date:%d.%m} нужен заказ?"
        return f"Уточните, пожалуйста: {', '.join(missing)}."
    if details.deadline <= now:
        conversation.offers = []
        return "Указанный срок уже прошёл. На какую дату и время пересчитать заказ?"

    if details.budget_rub is not None:
        prices = matching_prices(conversation.catalog, details, now)
        if prices:
            row, ready_at = min(prices, key=lambda item: (item[0].price_rub, item[1]))
            if row.price_rub > details.budget_rub:
                conversation.offers = []
                missing_quantity = (
                    f"В прайсе нет тиража {details.quantity} шт. "
                    if all(price.quantity != details.quantity for price, _ in prices) else ""
                )
                return (
                    f"{missing_quantity}В бюджет {format_rubles(details.budget_rub)} ни один вариант не укладывается. "
                    f"Самый доступный — {row.quantity} шт. за {format_rubles(row.price_rub)}, "
                    f"готовность {ready_at:%d.%m к %H:%M} мск."
                )
    conversation.offers = find_offers(conversation.catalog, details, now)
    if not conversation.offers:
        return "В прайсе нет подходящего варианта. Можно изменить параметры заказа."
    if conversation.offers[0].change == "Все условия соблюдены":
        deadline = f"{details.deadline:%d.%m, %H:%M} мск"
        if len(conversation.offers) == 1:
            return f"Этот вариант укладывается в срок до {deadline}. Подходит?"
        return f"Эти варианты укладываются в срок до {deadline}. Какой выбираете?"
    return "Все условия одновременно выполнить нельзя. Вот варианты, где меняется одно условие."
