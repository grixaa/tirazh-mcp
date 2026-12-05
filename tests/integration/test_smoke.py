import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from tirazh.api import routes
from tirazh.app import app
from tirazh.core.catalog import MOSCOW
from tirazh.core.models import Interpretation, Offer, RequestDetails
from tirazh.integrations.yookassa import ReceiptRequiredError
from tirazh.storage import payments


class CheckoutSmokeTest(unittest.IsolatedAsyncioTestCase):
    async def test_conflicting_offer_can_be_paid_once(self):
        calls = []

        async def model(message, details, offers, now):
            if message == "80 хватит, беру":
                return Interpretation(selected_offer_id="central-80-fast")
            if message == "Нужны листовки":
                return Interpretation()
            return Interpretation(details=RequestDetails(
                format="A5", color="color", sides=2, quantity=100, budget_rub=5000,
                deadline=(now + timedelta(days=1)).replace(hour=12, minute=0),
            ))

        async def mcp(tool, arguments):
            calls.append(tool)
            if tool == "create_payment":
                self.assertEqual(arguments["amount"], {"value": "4800.00", "currency": "RUB"})
                if len(calls) == 1:
                    raise ReceiptRequiredError("fixture")
                await asyncio.sleep(0.05)
            return {
                "id": "test-payment", "status": "pending" if tool == "create_payment" else "succeeded",
                "amount": {"value": "4800.00", "currency": "RUB"},
                "confirmation_url": "https://example.com/test-payment",
            }

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(payments, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
            patch.object(routes, "call_payment_tool", mcp),
            patch.dict(os.environ, {"YOOKASSA_MCP_TOKEN": "test-fixture"}),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost"
            ) as client:
                self.assertEqual((await client.get("/")).status_code, 200)
                order = await client.post("/api/conversations", json={"catalog": "central"})
                root = f"/api/conversations/{order.json()['id']}"
                self.assertEqual((await client.post(f"{root}/payment")).status_code, 409)

                clarification = await client.post(f"{root}/messages", json={"message": "Нужны листовки"})
                self.assertEqual(clarification.json()["offers"], [])
                quote = await client.post(f"{root}/messages", json={"message": "Пример заявки"})
                self.assertEqual([item["price_rub"] for item in quote.json()["offers"]], [4800, 5600, 4400])

                north = await client.post("/api/conversations", json={"catalog": "north"})
                north_quote = await client.post(
                    f"/api/conversations/{north.json()['id']}/messages", json={"message": "Пример заявки"}
                )
                self.assertEqual([item["price_rub"] for item in north_quote.json()["offers"]], [4900])

                selection = await client.post(f"{root}/messages", json={"message": "80 хватит, беру"})
                self.assertEqual(selection.json()["selected"], "central-80-fast")
                rejected = await client.post(f"{root}/payment")
                self.assertEqual(rejected.status_code, 422)
                attempts = await asyncio.gather(client.post(f"{root}/payment"), client.post(f"{root}/payment"))
                self.assertEqual(sorted(response.status_code for response in attempts), [200, 409])
                repeated = await client.post(f"{root}/payment")
                self.assertEqual(repeated.json()["payment_id"], "test-payment")
                status = await client.get(f"{root}/payment")
                self.assertEqual(status.json()["status"], "succeeded")
                self.assertEqual(calls, ["create_payment", "create_payment", "get_payment"])

    async def test_missing_create_response_recovers_existing_payment_without_recreating(self):
        order_id = uuid4().hex
        order_url = f"/api/conversations/{order_id}/payment"
        calls = []
        pay = {
            "id": "existing-payment", "status": "pending",
            "amount": {"value": "4800.00", "currency": "RUB"},
            "confirmation_url": "https://example.com/payment",
            "description": f"Тираж {order_id} · Листовки A5, 80 шт.",
        }

        async def mcp(tool, arguments):
            calls.append(tool)
            if tool == "create_payment":
                self.assertEqual(arguments["description"], pay["description"])
                raise TimeoutError("response lost")
            if tool == "get_payments":
                if calls.count(tool) == 1:
                    return {"items": [dict(pay, description="Иной заказ с той же суммой")]}
                return {"items": [pay]}
            self.assertEqual(arguments, {"id": pay["id"]})
            return pay

        conversation = routes.Conversation("central")
        conversation.offers = [Offer(
            id="central-80-fast", format="A5", color="color", sides=2, quantity=80,
            price_rub=4800, ready_at=datetime.now(MOSCOW), change="Тираж 80 шт.",
        )]
        conversation.selected = "central-80-fast"
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(payments, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "call_payment_tool", mcp),
            patch.dict(routes.conversations, {order_id: conversation}),
            patch.dict(os.environ, {"YOOKASSA_MCP_TOKEN": "test-fixture"}),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                self.assertEqual((await client.post(order_url)).json()["status"], "creating")
                self.assertEqual((await client.get(order_url)).json()["status"], "creating")
                self.assertEqual((await client.post(order_url)).status_code, 409)
                recovered = (await client.get(order_url)).json()
                self.assertTrue(recovered["recovered"])
                self.assertEqual(recovered["url"], pay["confirmation_url"])
                self.assertEqual((await client.post(order_url)).json()["payment_id"], pay["id"])
        self.assertEqual(calls, ["create_payment", "get_payments", "get_payments", "get_payment"])
