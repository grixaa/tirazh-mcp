import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..core.catalog import CATALOGS, MOSCOW, find_offers
from ..core.models import Offer, RequestDetails
from ..integrations.llm import interpret
from ..integrations.yookassa import ReceiptRequiredError, call_payment_tool, check_payment, payment_link
from ..storage.payments import load_payment, mark_receipt_rejected, reserve_payment, save_payment, update_status


INDEX = Path(__file__).resolve().parents[1] / "web" / "index.html"
log = logging.getLogger(__name__)
router = APIRouter()


@dataclass
class Conversation:
    catalog: str
    details: RequestDetails = field(default_factory=RequestDetails)
    offers: list[Offer] = field(default_factory=list)
    selected: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


conversations: dict[str, Conversation] = {}


class NewConversation(BaseModel):
    catalog: Literal["central", "north"]


class ChatMessage(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@router.get("/", include_in_schema=False)
async def home():
    return HTMLResponse(INDEX.read_text(encoding="utf-8"))


@router.post("/api/conversations")
async def create_conversation(request: NewConversation):
    session_id = uuid4().hex
    conversations[session_id] = Conversation(request.catalog)
    return {"id": session_id, "catalog": CATALOGS[request.catalog]}


def get_conversation(session_id: str) -> Conversation:
    if session_id not in conversations:
        raise HTTPException(404, "Начните новый заказ.")
    return conversations[session_id]


def conversation_view(conversation: Conversation, message: str):
    return {"message": message, "offers": conversation.offers, "selected": conversation.selected}


@router.post("/api/conversations/{session_id}/messages")
async def chat(session_id: str, request: ChatMessage):
    conversation = get_conversation(session_id)
    async with conversation.lock:
        if conversation.selected:
            return conversation_view(conversation, "Вариант выбран. Проверьте условия или начните новый заказ.")

        now = datetime.now(MOSCOW)
        try:
            result = await interpret(request.message, conversation.details, conversation.offers, now)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            log.warning("Провайдер модели вернул HTTP %d", status)
            messages = {
                401: "Провайдер отклонил ключ модели. Проверьте LLM_API_KEY.",
                403: "Провайдер запретил доступ к модели. Проверьте доступ для ключа.",
                404: "Провайдер не нашёл модель или адрес API. Проверьте LLM_MODEL и LLM_BASE_URL.",
                429: "Провайдер ограничил запросы к модели. Проверьте квоту или попробуйте позднее.",
                503: "Провайдер модели временно недоступен. Повторите сообщение.",
            }
            raise HTTPException(502, messages.get(status, "Провайдер вернул ошибку при запросе к модели.")) from exc
        except Exception as exc:
            log.warning("Не удалось обработать сообщение: %s", type(exc).__name__)
            if not os.getenv("LLM_BASE_URL") or not os.getenv("LLM_MODEL"):
                raise HTTPException(503, "Укажите LLM_BASE_URL и LLM_MODEL в локальном .env.") from exc
            raise HTTPException(502, "Модель не ответила корректно. Повторите сообщение.") from exc

        if result.unsupported_request:
            conversation.offers = []
            return conversation_view(conversation, "Сейчас здесь можно оформить печать листовок.")
        if result.selected_offer_id and any(offer.id == result.selected_offer_id for offer in conversation.offers):
            conversation.selected = result.selected_offer_id
            return conversation_view(conversation, "Вариант выбран. Проверьте тираж, сумму и срок перед оплатой.")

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
            return conversation_view(conversation, f"Уточните, пожалуйста: {', '.join(missing)}.")

        conversation.offers = find_offers(conversation.catalog, details, now)
        if not conversation.offers:
            return conversation_view(conversation, "В прайсе нет подходящего варианта. Можно изменить параметры заказа.")
        message = (
            "Нашлись варианты по вашим условиям. Какой выбираете?"
            if conversation.offers[0].change == "Все условия соблюдены"
            else "Все условия одновременно выполнить нельзя. Вот варианты, где меняется одно условие."
        )
        return conversation_view(conversation, message)


@router.post("/api/conversations/{session_id}/payment")
async def start_payment(session_id: str):
    conversation = get_conversation(session_id)
    offer = next((offer for offer in conversation.offers if offer.id == conversation.selected), None)
    if offer is None:
        raise HTTPException(409, "Сначала выберите вариант заказа.")
    if not os.getenv("YOOKASSA_MCP_TOKEN"):
        raise HTTPException(503, "Укажите YOOKASSA_MCP_TOKEN в локальном .env.")

    claimed, payment = reserve_payment(session_id, offer.price_rub)
    if not claimed:
        if payment and payment["payment_id"]:
            return {key: payment[key] for key in ("status", "payment_id", "url")}
        raise HTTPException(409, "Платёж уже запрошен. Проверьте результат перед повтором.")

    try:
        payload = await asyncio.wait_for(call_payment_tool("create_payment", {
            "amount": {"value": f"{offer.price_rub}.00", "currency": "RUB"},
            "description": f"Тираж {session_id} · Листовки {offer.format}, {offer.quantity} шт.",
        }), timeout=25)
        check_payment(payload, offer.price_rub)
        url = payment_link(payload)
        payment = save_payment(session_id, payload["id"], payload["status"], url)
    except ReceiptRequiredError as exc:
        mark_receipt_rejected(session_id)
        raise HTTPException(
            422,
            "ЮKassa отклонила платёж из-за чека. В тестовом магазине откройте Настройки → Онлайн-касса, "
            "выключите режим проверки чеков, сохраните изменения и повторите запрос.",
        ) from exc
    except Exception as exc:
        log.warning("Создание платежа %s требует сверки: %s", session_id[:8], type(exc).__name__)
        return {"status": "creating", "tools": ["create_payment"]}
    return {"status": payment["status"], "payment_id": payment["payment_id"], "url": payment["url"],
            "tools": ["create_payment"]}


async def recover_payment(session_id: str, amount_rub: int) -> dict:
    reference = f"Тираж {session_id} · "
    arguments = {"limit": 50}
    matches = set()
    for _ in range(2):
        page = await call_payment_tool("get_payments", arguments)
        for item in page["items"]:
            if item.get("id") and str(item.get("description", "")).startswith(reference):
                check_payment(item, amount_rub)
                matches.add(item["id"])
        if not page.get("next_cursor"):
            break
        arguments["cursor"] = page["next_cursor"]
    if not matches:
        return {"status": "creating", "tools": ["get_payments"]}
    if len(matches) != 1:
        raise ValueError("Найдено несколько платежей с номером заказа.")

    payment_id = matches.pop()
    payload = await call_payment_tool("get_payment", {"id": payment_id})
    check_payment(payload, amount_rub, payment_id)
    payment = save_payment(session_id, payment_id, payload["status"], payment_link(payload))
    return {"status": payment["status"], "payment_id": payment["payment_id"], "url": payment["url"],
            "tools": ["get_payments", "get_payment"], "recovered": True}


@router.get("/api/conversations/{session_id}/payment")
async def payment_status(session_id: str):
    payment = load_payment(session_id)
    if not payment or payment["status"] == "receipt_rejected":
        raise HTTPException(404, "Зарегистрированный платёж пока не найден.")
    try:
        if not payment["payment_id"]:
            return await asyncio.wait_for(recover_payment(session_id, payment["amount_rub"]), timeout=15)
        payload = await asyncio.wait_for(call_payment_tool("get_payment", {"id": payment["payment_id"]}), timeout=15)
        check_payment(payload, payment["amount_rub"], payment["payment_id"])
    except Exception as exc:
        raise HTTPException(502, "ЮKassa не подтвердила статус. Повторите проверку.") from exc
    status = update_status(session_id, payload["status"])
    return {"status": status, "payment_id": payment["payment_id"], "url": payment["url"], "tools": ["get_payment"]}
