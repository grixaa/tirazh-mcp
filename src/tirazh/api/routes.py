import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..core.catalog import MOSCOW
from ..core.checkout import DISCOUNT_REPLY, apply_interpretation
from ..core.models import Conversation, Message
from ..core.profiles import catalog_context, get_catalogs
from ..integrations.llm import interpret
from ..integrations.yookassa import ReceiptRequiredError, call_payment_tool, check_payment, payment_link
from ..storage import conversations
from ..storage.payments import load_payment, mark_receipt_rejected, reserve_payment, save_payment, update_status
from .browser_session import browser_key, require_order_access


INDEX = Path(__file__).resolve().parents[1] / "web" / "index.html"
log = logging.getLogger(__name__)
router = APIRouter()


class NewConversation(BaseModel):
    catalog: str = Field(min_length=1, max_length=48)


class ChatMessage(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class PaymentConfirmation(BaseModel):
    offer_id: str = Field(min_length=1, max_length=80)
    price_rub: int = Field(gt=0)


@router.get("/", include_in_schema=False)
async def home():
    return HTMLResponse(INDEX.read_text(encoding="utf-8"))


@router.post("/api/conversations")
async def create_conversation(payload: NewConversation, request: Request, response: Response):
    profile = get_catalogs().get(payload.catalog)
    if profile is None:
        raise HTTPException(404, "Типография не найдена. Выберите профиль из списка.")
    session_id = uuid4().hex
    conversations.create_conversation(session_id, Conversation(catalog=payload.catalog), browser_key(request, response))
    return {"id": session_id, "catalog": profile.title}


@router.get("/api/catalogs")
async def list_catalogs():
    return [{"id": profile_id, "title": profile.title, **({"example_request": profile.example_request} if profile.example_request else {})}
            for profile_id, profile in get_catalogs().items()]


@router.get("/api/history")
async def order_history(request: Request, response: Response, before: int | None = Query(default=None, ge=1)):
    response.headers["Cache-Control"] = "private, no-store"
    owner = browser_key(request)
    page_size = 20
    records = conversations.list_history(owner, before, page_size + 1) if owner else []
    page = records[:page_size]
    next_cursor = page[-1]["position"] if len(records) > page_size else None
    profiles = get_catalogs()
    items = []
    for item in page:
        public = {key: value for key, value in item.items() if key != "position"}
        catalog = profiles.get(item["catalog"])
        public["catalog_title"] = catalog.title if catalog else item["catalog"]
        items.append(public)
    return {"items": items, "next_cursor": next_cursor}


def get_conversation(session_id: str) -> tuple[Conversation, int]:
    stored = conversations.load_conversation(session_id)
    if stored is None:
        raise HTTPException(404, "Начните новый заказ.")
    return stored


@router.get("/api/conversations/{session_id}", dependencies=[Depends(require_order_access)])
async def conversation_status(session_id: str, response: Response):
    conversation, _ = get_conversation(session_id)
    response.headers["Cache-Control"] = "no-store"
    return {
        "catalog": conversation.catalog, "messages": conversation.messages,
        "offers": conversation.offers, "selected": conversation.selected,
        "remembered": conversations.get_conversation_owner(session_id) is not None,
    }


@router.post("/api/conversations/{session_id}/remember", dependencies=[Depends(require_order_access)])
async def remember_order(session_id: str, request: Request, response: Response):
    owner = browser_key(request, response)
    if not conversations.remember_conversation(session_id, owner):
        raise HTTPException(404, "Заказ недоступен в этом браузере.")
    return {"remembered": True}


@router.post("/api/conversations/{session_id}/messages", dependencies=[Depends(require_order_access)])
async def chat(session_id: str, request: ChatMessage):
    conversation, revision = get_conversation(session_id)
    text = request.message.strip()
    if not text:
        raise HTTPException(422, "Введите сообщение.")
    had_selection = conversation.selected is not None
    payment = load_payment(session_id) if had_selection else None
    payment_locked = bool(payment and payment["status"] != "receipt_rejected")
    profile = get_catalogs().get(conversation.catalog)
    if profile is None:
        raise HTTPException(409, "Профиль этого заказа отключён. Выберите типографию и начните новый заказ.")
    try:
        result = await interpret(text, conversation.details, conversation.offers, datetime.now(MOSCOW), catalog_context(profile))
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


    if payment_locked and result.intent in {"update", "select", "stop"}:
        message = "Платёж уже запрошен. Чтобы изменить условия, начните новый заказ."
    else:
        message = apply_interpretation(conversation, result, text, datetime.now(MOSCOW))
    if result.asks_discount and result.intent != "discount":
        message += f" {DISCOUNT_REPLY}"

    conversation.messages.extend((Message(text=text, customer=True), Message(text=message, customer=False)))
    if not conversations.save_conversation(session_id, revision, conversation, require_unpaid=had_selection and not payment_locked):
        raise HTTPException(409, "Переписка обновилась в другой вкладке. Обновите страницу и повторите сообщение.")
    return {"message": message, "offers": conversation.offers, "selected": conversation.selected}


@router.post("/api/conversations/{session_id}/payment", dependencies=[Depends(require_order_access)])
async def start_payment(session_id: str, confirmation: PaymentConfirmation | None = None):
    existing = load_payment(session_id)
    if existing and existing["payment_id"]:
        return {key: existing[key] for key in ("status", "payment_id", "url")}
    conversation, revision = get_conversation(session_id)
    offer = next((offer for offer in conversation.offers if offer.id == conversation.selected), None)
    if offer is None:
        raise HTTPException(409, "Сначала выберите вариант заказа.")
    if confirmation and (confirmation.offer_id, confirmation.price_rub) != (offer.id, offer.price_rub):
        raise HTTPException(409, "Показанный вариант изменился. Обновите страницу и подтвердите актуальную сумму.")
    if offer.ready_at <= datetime.now(MOSCOW):
        raise HTTPException(409, "Срок готовности уже прошёл. Начните новый заказ с актуальным сроком.")
    if not os.getenv("YOOKASSA_MCP_TOKEN"):
        raise HTTPException(503, "Укажите YOOKASSA_MCP_TOKEN в локальном .env.")

    claimed, payment = reserve_payment(session_id, offer.price_rub, revision)
    if not claimed:
        if payment and payment["payment_id"]:
            return {key: payment[key] for key in ("status", "payment_id", "url")}
        if payment is None or payment["status"] == "receipt_rejected":
            raise HTTPException(409, "Условия заказа изменились. Обновите страницу и проверьте выбранный вариант.")
        raise HTTPException(409, "Платёж уже запрошен. Проверьте результат перед повтором.")

    try:
        product = f"{offer.product_title} {offer.format}" if offer.format else offer.product_title
        payload = await asyncio.wait_for(call_payment_tool("create_payment", {
            "amount": {"value": f"{offer.price_rub}.00", "currency": "RUB"},
            "description": f"Тираж {session_id} · {product[:64]}, {offer.quantity} шт.",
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


@router.get("/api/conversations/{session_id}/payment", dependencies=[Depends(require_order_access)])
async def payment_status(session_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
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
