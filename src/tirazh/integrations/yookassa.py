import json
import os
from decimal import Decimal


MCP_URL = "https://mcp.yookassa.ru/hackathon"


class ReceiptRequiredError(RuntimeError):
    """ЮKassa отклонила создание платежа из-за отсутствующего или некорректного чека."""


async def call_payment_tool(name: str, arguments: dict) -> dict:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    token = os.environ["YOOKASSA_MCP_TOKEN"]
    async with streamablehttp_client(MCP_URL, headers={"Authorization": f"Bearer {token}"}) as (
        read, write, _
    ):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(name, arguments)

    if result.isError:
        error_fields = {item.text.strip().casefold() for item in result.content if item.type == "text"}
        if name == "create_payment" and {"invalid_request", "receipt"} <= error_fields:
            raise ReceiptRequiredError("ЮKassa отклонила платёж из-за данных чека.")
        raise RuntimeError(f"ЮKassa вернула ошибку инструмента {name}.")
    if isinstance(result.structuredContent, dict) and "id" in result.structuredContent:
        return result.structuredContent
    for item in result.content:
        if item.type == "text":
            try:
                value = json.loads(item.text)
            except ValueError:
                continue
            if isinstance(value, dict) and "id" in value:
                return value
    raise RuntimeError("Ответ ЮKassa не содержит объекта платежа.")


def check_payment(payload: dict, amount: int, payment_id: str | None = None):
    if not payload.get("id") or (payment_id and payload["id"] != payment_id):
        raise ValueError("Не совпадает идентификатор платежа.")
    if payload["amount"]["currency"] != "RUB" or Decimal(payload["amount"]["value"]) != amount:
        raise ValueError("Не совпадает сумма платежа.")
    if payload["status"] not in {"pending", "waiting_for_capture", "succeeded", "canceled"}:
        raise ValueError("Неизвестный статус платежа.")
