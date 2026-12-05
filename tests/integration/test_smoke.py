import asyncio
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from tirazh.api import routes
from tirazh.api.browser_session import COOKIE
from tirazh.app import app
from tirazh.core.catalog import MOSCOW, find_offers
from tirazh.core.models import Conversation, Interpretation, Offer, RequestDetails
from tirazh.integrations.yookassa import ReceiptRequiredError
from tirazh.storage import conversations, database
from tirazh.storage.payments import reserve_payment, save_payment


class CheckoutSmokeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"TIRAZH_CATALOG_CONFIG": ""}))

    async def test_conflicting_offer_can_be_paid_once(self):
        calls = []

        async def model(message, details, offers, now, catalog_products):
            if message == "80 хватит, беру":
                return Interpretation(intent="select", selected_offer_id="central-80-fast", confirmation_text=message)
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
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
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
                restored = (await client.get(root)).json()
                self.assertEqual(restored["selected"], "central-80-fast")
                self.assertEqual(restored["messages"][-2]["text"], "80 хватит, беру")
                stale = await client.post(f"{root}/payment", json={"offer_id": "central-80-fast", "price_rub": 4000})
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(calls, [])
                rejected = await client.post(f"{root}/payment")
                self.assertEqual(rejected.status_code, 422)
                attempts = await asyncio.gather(client.post(f"{root}/payment"), client.post(f"{root}/payment"))
                self.assertEqual(sorted(response.status_code for response in attempts), [200, 409])
                repeated = await client.post(f"{root}/payment")
                self.assertEqual(repeated.json()["payment_id"], "test-payment")
                locked = await client.post(f"{root}/messages", json={"message": "Уменьшите бюджет"})
                self.assertIn("Платёж уже запрошен", locked.json()["message"])
                self.assertEqual(locked.json()["selected"], "central-80-fast")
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

        conversation = Conversation(catalog="central")
        conversation.offers = [Offer(
            id="central-80-fast", format="A5", color="color", sides=2, quantity=80,
            price_rub=4800, ready_at=datetime.now(MOSCOW) + timedelta(days=1), change="Тираж 80 шт.",
        )]
        conversation.selected = "central-80-fast"
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "call_payment_tool", mcp),
            patch.dict(os.environ, {"YOOKASSA_MCP_TOKEN": "test-fixture"}),
        ):
            conversations.create_conversation(order_id, conversation)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                self.assertEqual((await client.post(order_url)).json()["status"], "creating")
                self.assertEqual((await client.get(order_url)).json()["status"], "creating")
                self.assertEqual((await client.post(order_url)).status_code, 409)
                recovered = (await client.get(order_url)).json()
                self.assertTrue(recovered["recovered"])
                self.assertEqual(recovered["url"], pay["confirmation_url"])
                self.assertEqual((await client.post(order_url)).json()["payment_id"], pay["id"])
        self.assertEqual(calls, ["create_payment", "get_payments", "get_payments", "get_payment"])

    async def test_two_parallel_messages_cannot_overwrite_the_same_revision(self):
        pending = 0
        ready = asyncio.Event()

        async def model(*args):
            nonlocal pending
            pending += 1
            if pending == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=3)
            return Interpretation()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                order = await client.post("/api/conversations", json={"catalog": "central"})
                order_url = f"/api/conversations/{order.json()['id']}"
                requests = [client.post(f"{order_url}/messages", json={"message": text}) for text in ("А5", "А4")]
                self.assertEqual(sorted(response.status_code for response in await asyncio.gather(*requests)), [200, 409])
                self.assertEqual(len((await client.get(order_url)).json()["messages"]), 2)

    async def test_expired_offer_cannot_start_a_payment(self):
        order_id = uuid4().hex
        offer = Offer(
            id="expired", format="A5", color="color", sides=2, quantity=80, price_rub=4800,
            ready_at=datetime.now(MOSCOW) - timedelta(hours=1), change="",
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "call_payment_tool") as mcp,
        ):
            conversations.create_conversation(order_id, Conversation(catalog="central", offers=[offer], selected=offer.id))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                result = await client.post(f"/api/conversations/{order_id}/payment")
        self.assertEqual(result.status_code, 409)
        mcp.assert_not_called()

    async def test_external_configuration_drives_quote_and_payment(self):
        example = Path(__file__).resolve().parents[2] / "examples" / "typography" / "profiles.toml"

        async def model(message, details, offers, now, catalog_products):
            if message == "Беру":
                return Interpretation(intent="select", selected_offer_id="vector-a5-100-fast", confirmation_text=message)
            return Interpretation(details=RequestDetails(
                format="A5", color="color", sides=2, quantity=100, budget_rub=5000,
                deadline=(now + timedelta(days=1)).replace(hour=12, minute=0),
            ))

        async def mcp(tool, arguments):
            self.assertEqual(tool, "create_payment")
            self.assertEqual(arguments["amount"], {"value": "4700.00", "currency": "RUB"})
            return {
                "id": "vector-payment", "status": "pending", "amount": arguments["amount"],
                "confirmation_url": "https://example.com/vector-payment",
            }

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
            patch.object(routes, "call_payment_tool", mcp),
            patch.dict(os.environ, {"TIRAZH_CATALOG_CONFIG": str(example), "YOOKASSA_MCP_TOKEN": "fixture"}),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                self.assertEqual((await client.get("/api/catalogs")).json(), [{"id": "vector", "title": "Типография Вектор"}])
                self.assertEqual((await client.post("/api/conversations", json={"catalog": "central"})).status_code, 404)
                order = await client.post("/api/conversations", json={"catalog": "vector"})
                self.assertEqual(order.json()["catalog"], "Типография Вектор")
                root = f"/api/conversations/{order.json()['id']}"
                quote = await client.post(f"{root}/messages", json={"message": "100 листовок"})
                self.assertEqual([offer["price_rub"] for offer in quote.json()["offers"]], [4700])
                await client.post(f"{root}/messages", json={"message": "Беру"})
                payment = await client.post(f"{root}/payment")
                self.assertEqual(payment.json()["payment_id"], "vector-payment")

    async def test_greeting_refusal_invalid_budget_and_price_question(self):
        model_calls = []

        async def model(message, details, offers, now, catalog_products):
            model_calls.append(message)
            if message == "привет":
                return Interpretation(intent="greeting")
            if message == "не хочу":
                return Interpretation(intent="stop")
            if "-5 000" in message:
                return Interpretation(invalid_budget=True, details=RequestDetails(
                    format="A5", color="color", sides=2, quantity=100,
                    deadline=(now + timedelta(days=1)).replace(hour=12, minute=0),
                ))
            if "3000" in message:
                self.assertEqual(details.quantity, 100)
                self.assertIsNone(details.budget_rub)
                return Interpretation(details=details.model_copy(update={"budget_rub": 3000}))
            return Interpretation(intent="price", details=RequestDetails(quantity=50))

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                order = await client.post("/api/conversations", json={"catalog": "central"})
                messages = f"/api/conversations/{order.json()['id']}/messages"
                turns = (
                    ("привет", "Здравствуйте!"),
                    ("не хочу", "Хорошо, остановимся."),
                    ("Нужно 100 цветных двусторонних листовок А5 завтра к 12:00. Бюджет до -5 000 ₽.", "Бюджет должен быть больше нуля"),
                    ("бюджет стал меньше, 3000", "В бюджет 3 000 ₽ ни один вариант не укладывается"),
                    ("а 50 листовок, сколько по цене?", "Для 50 шт. в прайсе нет цены. Ближайший тираж — 80 шт., от 3 600 ₽."),
                )
                for text, expected in turns:
                    response = await client.post(messages, json={"message": text})
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(expected, response.json()["message"])
                    self.assertEqual(response.json()["offers"], [])
                self.assertEqual(len(model_calls), 5)

    async def test_repeating_a_quote_does_not_select_it_and_prepayment_edits_are_allowed(self):
        async def model(message, details, offers, now, catalog_products):
            if message == "как дела?":
                return Interpretation(intent="small_talk")
            if message == "будет скидка?":
                return Interpretation(intent="discount")
            if "послезавтра" in message:
                return Interpretation(
                    details=RequestDetails(deadline_date=(now + timedelta(days=2)).date()), asks_discount=True,
                )
            standard = RequestDetails(
                format="A5", color="color", sides=2, quantity=100,
                deadline=(now + timedelta(days=1)).replace(hour=16, minute=0),
                budget_rub=4000 if "4000" in message else 5000,
            )
            if message == "Беру":
                self.assertTrue(offers)
                return Interpretation(intent="select", selected_offer_id="central-100-standard", confirmation_text=message)
            return Interpretation(details=standard, selected_offer_id="central-100-standard")

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                order = (await client.post("/api/conversations", json={"catalog": "central"})).json()["id"]
                root = f"/api/conversations/{order}"

                async def send(text):
                    response = await client.post(f"{root}/messages", json={"message": text})
                    self.assertEqual(response.status_code, 200)
                    return response.json()

                self.assertIn("спасибо", (await send("как дела?"))["message"])
                self.assertIsNone((await send("Нужно 100 листовок завтра к 16:00"))["selected"])
                self.assertIsNone((await send("Нужно 100 листовок завтра к 16:00"))["selected"])
                later = await send("время изменилось, нужно к послезавтра\nбудет скидка?")
                self.assertIn("К какому времени", later["message"])
                self.assertIn("Скидки в прайсе не указаны", later["message"])
                self.assertEqual(later["offers"], [])
                self.assertEqual((await send("будет скидка?"))["offers"], [])
                await send("Нужно 100 листовок завтра к 16:00")
                self.assertEqual((await send("Беру"))["selected"], "central-100-standard")
                _, old_revision = conversations.load_conversation(order)
                revised = await send("бюджет еще меньше 4000")
                self.assertIsNone(revised["selected"])
                self.assertEqual(conversations.load_conversation(order)[0].details.budget_rub, 4000)
                self.assertEqual(reserve_payment(order, 4400, old_revision), (False, None))
                self.assertEqual((await client.post(f"{root}/payment")).status_code, 409)

    async def test_date_without_time_stays_unresolved_across_budget_and_quantity_updates(self):
        now = datetime(2026, 12, 5, 14, tzinfo=MOSCOW)

        async def model(text, details, offers, current_time, catalog_products):
            if text == "дата поменялась на 10.12.26":
                return Interpretation(details=RequestDetails(deadline_date=date(2026, 12, 10)))
            if text == "бюджет увеличился до 10000":
                return Interpretation(details=RequestDetails(budget_rub=10_000))
            if text == "нужно 200 листовок":
                return Interpretation(details=RequestDetails(quantity=200))
            self.assertEqual(details.deadline_date, date(2026, 12, 10))
            return Interpretation(details=RequestDetails(deadline=datetime(2026, 12, 10, 12, tzinfo=MOSCOW)))

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
            patch.object(routes, "datetime") as clock,
        ):
            clock.now.return_value = now
            order_id = uuid4().hex
            conversations.create_conversation(order_id, Conversation(catalog="central", details=RequestDetails(
                format="A5", color="color", sides=2, quantity=100, budget_rub=5000,
                deadline=datetime(2026, 12, 6, 12, tzinfo=MOSCOW),
            )))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                root = f"/api/conversations/{order_id}/messages"
                for text in ("дата поменялась на 10.12.26", "бюджет увеличился до 10000", "нужно 200 листовок"):
                    response = (await client.post(root, json={"message": text})).json()
                    self.assertIn("К какому времени 10.12", response["message"])
                    self.assertEqual(response["offers"], [])
                offer = (await client.post(root, json={"message": "к 12:00"})).json()
                self.assertIn("до 10.12, 12:00", offer["message"])
                self.assertEqual(offer["offers"][0]["price_rub"], 6800)
                self.assertTrue(offer["offers"][0]["ready_at"].startswith("2026-12-07T16:00"))

    async def test_unit_price_with_typo_uses_catalog_without_changing_draft(self):
        calls = []
        now = datetime(2026, 12, 5, 14, tzinfo=MOSCOW)

        async def model(text, details, offers, current_time, catalog_products):
            calls.append(text)
            if "лситовка" in text:
                return Interpretation(intent="unit_price")
            return Interpretation(details=RequestDetails(quantity=20, budget_rub=1000))

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
            patch.object(routes, "datetime") as clock,
        ):
            clock.now.return_value = now
            order_id = uuid4().hex
            conversations.create_conversation(order_id, Conversation(catalog="central", details=RequestDetails(
                format="A5", color="color", sides=2, quantity=100, budget_rub=5000,
                deadline=datetime(2026, 12, 6, 12, tzinfo=MOSCOW),
            )))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                root = f"/api/conversations/{order_id}/messages"
                revised = (await client.post(root, json={"message": "количество изменилось: нужно 20 листовок\nбюджет 1000"})).json()
                self.assertIn("В прайсе нет тиража 20 шт.", revised["message"])
                self.assertEqual(revised["offers"], [])
                answer = (await client.post(root, json={"message": "сколько одна лситовка стоит?"})).json()
                self.assertIn("В тираже 80 шт. за 3 600 ₽ одна листовка стоит 45 ₽", answer["message"])
                self.assertEqual(answer["offers"], [])
                self.assertIsNone(answer["selected"])
            details = conversations.load_conversation(order_id)[0].details
            self.assertEqual((details.quantity, details.budget_rub), (20, 1000))
            self.assertEqual(len(calls), 2)

    async def test_merch_catalog_switches_product_attributes_and_prices(self):
        async def model(message, details, offers, now, catalog_products):
            self.assertEqual(set(catalog_products), {"tshirt", "mug"})
            if message == "футболки":
                return Interpretation(details=RequestDetails(
                    product_id="tshirt", quantity=10, budget_rub=12000,
                    deadline=(now + timedelta(days=1)).replace(hour=16, minute=0),
                    attributes={"shirt_size": "M", "base_color": "белый", "print_side": "спереди"},
                ))
            if message == "а на кружках?":
                return Interpretation(details=RequestDetails(product_id="mug"))
            if message == "беру за 4900":
                return Interpretation(intent="select", selected_offer_id="mug-white-330-10", confirmation_text=message)
            return Interpretation(details=RequestDetails(quantity=10, attributes={"volume": "330 мл", "base_color": "белый"}))

        async def mcp(tool, arguments):
            self.assertEqual(tool, "create_payment")
            self.assertEqual(arguments["amount"], {"currency": "RUB", "value": "4900.00"})
            self.assertIn("Кружки с принтом", arguments["description"])
            return {
                "id": "mug-payment", "status": "pending", "amount": arguments["amount"],
                "confirmation_url": "https://example.com/mug-payment",
            }

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
            patch.object(routes, "call_payment_tool", mcp),
            patch.dict(os.environ, {"YOOKASSA_MCP_TOKEN": "fixture"}),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                profiles = (await client.get("/api/catalogs")).json()
                self.assertTrue(any(profile["id"] == "merch" and "футболок" in profile["example_request"] for profile in profiles))
                order = (await client.post("/api/conversations", json={"catalog": "merch"})).json()["id"]
                root = f"/api/conversations/{order}"

                async def send(message):
                    response = await client.post(f"{root}/messages", json={"message": message})
                    self.assertEqual(response.status_code, 200, response.text)
                    return response.json()

                shirts = (await send("футболки"))["offers"]
                self.assertEqual(shirts[0]["price_rub"], 9500)
                self.assertEqual(shirts[0]["specifications"]["Размер"], "M")
                changed = await send("а на кружках?")
                self.assertIn("объём", changed["message"])
                self.assertNotIn("размер", changed["message"])
                self.assertEqual(conversations.load_conversation(order)[0].details.attributes, {})
                mugs = (await send("10 белых 330 мл"))["offers"]
                self.assertEqual(mugs[0]["specifications"], {"Объём": "330 мл", "Цвет основы": "белый"})
                self.assertEqual((await send("беру за 4900"))["selected"], "mug-white-330-10")
                payment = await client.post(f"{root}/payment", json={"offer_id": "mug-white-330-10", "price_rub": 4900})
                self.assertEqual(payment.json()["payment_id"], "mug-payment")

    async def test_external_product_can_define_its_own_attributes(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "profiles.toml"
            config.write_text(
                '[profiles.shop]\ntitle="Значки"\ncsv="price.csv"\n'
                '[profiles.shop.products.badge]\ntitle="Значок"\n'
                'attributes={diameter="Диаметр", finish="Покрытие"}\n', encoding="utf-8",
            )
            config.with_name("price.csv").write_text(
                "id,product_id,quantity,price_rub,days,hour,diameter,finish\n"
                "matte,badge,50,5000,1,10,40 мм,матовое\n"
                "gloss,badge,50,6000,1,10,40 мм,глянцевое\n", encoding="utf-8",
            )
            now = datetime(2026, 12, 5, 14, tzinfo=MOSCOW)
            details = RequestDetails(quantity=50, deadline=now + timedelta(days=1),
                                     attributes={"diameter": "40 мм", "finish": "глянцевое"})
            with patch.dict(os.environ, {"TIRAZH_CATALOG_CONFIG": str(config)}):
                offers = find_offers("shop", details, now)
            self.assertEqual([(offer.id, offer.price_rub) for offer in offers], [("gloss", 6000)])
            self.assertEqual(offers[0].specifications, {"Диаметр": "40 мм", "Покрытие": "глянцевое"})

    async def test_history_persists_by_browser_and_orders_are_private(self):
        async def model(*args):
            return Interpretation(intent="greeting")

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"),
            patch.object(routes, "interpret", model),
        ):
            transport = httpx.ASGITransport(app=app)
            base = "http://localhost"
            async with httpx.AsyncClient(transport=transport, base_url=base) as owner:
                created = await owner.post("/api/conversations", json={"catalog": "central"})
                order_id = created.json()["id"]
                cookie = owner.cookies.get(COOKIE)
                self.assertTrue(cookie)
                self.assertIn("HttpOnly", created.headers["set-cookie"])
                root = f"/api/conversations/{order_id}"
                await owner.post(f"{root}/messages", json={"message": "Привет"})
                _, revision = conversations.load_conversation(order_id)
                self.assertTrue(reserve_payment(order_id, 4800, revision)[0])
                save_payment(order_id, "private-payment", "succeeded", None)
                await owner.post("/api/conversations", json={"catalog": "central"})
            async with httpx.AsyncClient(transport=transport, base_url=base, cookies={COOKIE: cookie}) as reopened:
                response = await reopened.get("/api/history")
                self.assertEqual(response.headers["cache-control"], "private, no-store")
                rows = response.json()["items"]
                self.assertEqual([(row["id"], row["status"], row["amount_rub"]) for row in rows], [(order_id, "succeeded", 4800)])
                self.assertEqual((await reopened.get(root)).json()["messages"][0]["text"], "Привет")
            async with httpx.AsyncClient(transport=transport, base_url=base) as other:
                await other.post("/api/conversations", json={"catalog": "north"})
                self.assertEqual((await other.get("/api/history")).json()["items"], [])
                self.assertEqual((await other.get(root)).status_code, 404)
                self.assertEqual((await other.get(f"{root}/payment")).status_code, 404)
                self.assertEqual((await other.post(f"{root}/messages", json={"message": "Привет"})).status_code, 404)
                self.assertEqual((await other.post(f"{root}/remember")).status_code, 404)

    async def test_legacy_conversation_can_be_remembered_once(self):
        order_id = uuid4().hex
        root = f"/api/conversations/{order_id}"
        with tempfile.TemporaryDirectory() as directory, patch.object(database, "DATABASE", Path(directory) / "test.sqlite3"):
            conversations.create_conversation(order_id, Conversation(catalog="north"))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                self.assertFalse((await client.get(root)).json()["remembered"])
                self.assertTrue((await client.post(f"{root}/remember")).json()["remembered"])
                self.assertTrue((await client.get(root)).json()["remembered"])
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as other:
                self.assertEqual((await other.post(f"{root}/remember")).status_code, 404)
