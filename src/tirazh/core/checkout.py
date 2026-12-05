from datetime import datetime

from .catalog import find_offers
from .models import Conversation, Interpretation


def apply_interpretation(conversation: Conversation, result: Interpretation, now: datetime) -> str:
    if result.unsupported_request:
        conversation.offers = []
        return "Сейчас здесь можно оформить печать листовок."

    choice = next((offer for offer in conversation.offers if offer.id == result.selected_offer_id), None)
    if choice:
        if choice.ready_at <= now:
            conversation.offers = []
            return "Прежний срок готовности уже прошёл. Укажите новый срок, и я пересчитаю заказ."
        conversation.selected = choice.id
        return "Вариант выбран. Проверьте тираж, сумму и срок перед оплатой."
    if result.selected_offer_id:
        return "Не удалось связать выбор с предложением. Уточните тираж или срок из показанных вариантов."

    details = result.details
    conversation.details = details
    missing = [
        label for value, label in (
            (details.format, "формат"), (details.color, "цветность"),
            (details.sides, "число сторон"), (details.quantity, "тираж"),
            (details.deadline and details.deadline.tzinfo, "дату и время готовности"),
        ) if value is None
    ]
    if missing:
        conversation.offers = []
        return f"Уточните, пожалуйста: {', '.join(missing)}."
    if details.deadline <= now:
        conversation.offers = []
        return "Указанный срок уже прошёл. На какую дату и время пересчитать заказ?"

    conversation.offers = find_offers(conversation.catalog, details, now)
    if not conversation.offers:
        return "В прайсе нет подходящего варианта. Можно изменить параметры заказа."
    if conversation.offers[0].change == "Все условия соблюдены":
        return "Нашлись варианты по вашим условиям. Какой выбираете?"
    return "Все условия одновременно выполнить нельзя. Вот варианты, где меняется одно условие."
