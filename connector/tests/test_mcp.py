import datetime
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from budget.models import Month, MonthAllocation, MonthLine, SavingsDestination, SavingsEntry
from budget.tests.factories import add_line, by_name, make_month
from connector import tools
from connector.models import AccessToken
from expenses.api.authentication import issue_token
from expenses.models import Device, Operation
from expenses.tests.test_analytics import AnalyticsFixture

D = Decimal
NOV = datetime.date(2025, 11, 1)
DEC = datetime.date(2025, 12, 1)


class McpClientMixin:
    def setUp(self):
        super().setUp()
        self.access = AccessToken(name="Claude")
        self.token = issue_token(self.access)
        self.access.save()
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.url = reverse("mcp")

    def rpc(self, method, params=None, **headers):
        message = {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}
        return self.client.post(self.url, message, format="json", **headers)

    def call(self, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments}).json()["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def failure(self, name, **arguments) -> str:
        result = self.rpc("tools/call", {"name": name, "arguments": arguments}).json()["result"]
        self.assertTrue(result["isError"], result)
        return result["content"][0]["text"]


class AccessTests(McpClientMixin, TestCase):
    def test_only_an_active_connector_token_opens_the_server(self):
        response = APIClient().post(self.url, {}, format="json")
        self.assertEqual((response.status_code, response["WWW-Authenticate"]), (401, "Bearer"))

        device = Device(name="Pixel")
        phone_token = issue_token(device)
        device.save()
        phone = APIClient()
        phone.credentials(HTTP_AUTHORIZATION=f"Bearer {phone_token}")
        self.assertEqual(phone.post(self.url, {}, format="json").status_code, 401)

        admin = APIClient()
        admin.force_login(User.objects.create_superuser("admin", password="x"))
        self.assertEqual(admin.post(self.url, {}, format="json").status_code, 401)

        self.assertEqual(self.rpc("ping").status_code, 200)
        AccessToken.objects.update(is_active=False)
        self.assertEqual(self.rpc("ping").status_code, 401)

    def test_connector_token_does_not_open_other_apis(self):
        self.assertEqual(self.client.get(reverse("expenses-sync")).status_code, 401)
        self.assertEqual(self.client.get(reverse("month-list")).status_code, 403)

    def test_last_use_is_recorded(self):
        self.rpc("ping")
        self.access.refresh_from_db()
        self.assertIsNotNone(self.access.last_used_at)

    def test_foreign_origin_is_rejected(self):
        self.assertEqual(self.rpc("ping", HTTP_ORIGIN="https://evil.example").status_code, 403)
        self.assertEqual(self.rpc("ping", HTTP_ORIGIN="https://claude.ai").status_code, 200)


class ProtocolTests(McpClientMixin, TestCase):
    def test_handshake(self):
        response = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        result = response.json()["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertIn("tools", result["capabilities"])
        newer = self.rpc("initialize", {"protocolVersion": "2099-01-01"}).json()["result"]
        self.assertEqual(newer["protocolVersion"], "2025-11-25")

        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        response = self.client.post(self.url, notification, format="json", HTTP_ACCEPT="application/json, text/event-stream")
        self.assertEqual((response.status_code, response.content), (202, b""))

    def test_works_without_trailing_slash(self):
        response = self.client.post("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, format="json")
        self.assertEqual(response.json(), {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_newer_client_is_sent_back_to_initialize(self):
        response = self.rpc("server/discover", HTTP_MCP_PROTOCOL_VERSION="2026-07-28")
        self.assertEqual(response.status_code, 400)
        # Коди -32020 і -32022 новий клієнт сприйняв би як сервер нової версії.
        self.assertEqual(response.json()["error"]["code"], -32600)

    def test_errors(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        broken = self.client.post(self.url, "{", content_type="application/json")
        self.assertEqual((broken.status_code, broken.json()["error"]["code"]), (400, -32700))
        self.assertEqual(self.client.post(self.url, [], format="json").json()["error"]["code"], -32600)
        self.assertEqual(self.rpc("resources/list").json()["error"]["code"], -32601)
        self.assertEqual(self.rpc("tools/call", {"name": "drop"}).json()["error"]["code"], -32602)
        self.assertEqual(self.rpc("tools/call", {"name": ["x"]}).json()["error"]["code"], -32602)

    def test_tools_are_described_as_read_only(self):
        listed = self.rpc("tools/list").json()["result"]["tools"]
        self.assertEqual({tool["name"] for tool in listed}, set(tools.TOOLS))
        for tool in listed:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            arguments = tools.TOOLS[tool["name"]].arguments().fields
            self.assertEqual(set(tool["inputSchema"]["properties"]), set(arguments))

    def test_bad_arguments_are_explained(self):
        self.assertIn("month", self.failure("budget_months", month="2025-11"))
        self.assertIn("start", self.failure("budget_months", start="листопад"))
        self.assertIn("start", self.failure("budget_months", start="2025-12", end="2025-11"))
        self.assertIn("limit", self.failure("search_operations", limit=10_000))

    def test_unexpected_failure_hides_details(self):
        with mock.patch.object(tools, "last_sync", side_effect=RuntimeError("secret")), self.assertLogs("connector.views"):
            self.assertNotIn("secret", self.failure("search_operations"))


class BudgetToolTests(McpClientMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.november = make_month(NOV)
        self.december = make_month(DEC, salary="60000")
        MonthAllocation.objects.filter(month=self.november, category=by_name("Їжа")).update(actual=D("12000"))

    def test_months(self):
        expense = MonthLine.line_type.field.related_model.objects.filter(kind="expense").first()
        add_line(self.november, expense.name, "700")
        add_line(self.november, expense.name, "50.50")
        SavingsEntry.objects.create(month=self.november, amount=D("200"), currency="USD")
        answer = self.call("budget_months", end="2025-11")
        self.assertEqual(len(answer["months"]), 1)
        row = answer["months"][0]
        self.assertEqual((row["month"], row["salary"], row["total_expenses"]), ("2025-11", "50000.00", "750.50"))
        self.assertEqual(row["expense_lines"], {expense.name: "750.50"})
        self.assertEqual(row["saved"], {"USD": "200.00"})
        self.assertEqual([m["month"] for m in self.call("budget_months")["months"]], ["2025-11", "2025-12"])

    def test_categories(self):
        answer = self.call("budget_categories", category="їжа")
        self.assertEqual([m["month"] for m in answer["months"]], ["2025-11", "2025-12"])
        food = answer["months"][0]["categories"][0]
        self.assertEqual((food["actual"], food["limit"], food["left"]), ("12000.00", "10000.00", "-2000.00"))
        self.assertEqual(food["mark"], "red")
        self.assertIn("Їжа", self.failure("budget_categories", category="нема такої"))
        with mock.patch.object(tools, "MAX_CATEGORY_MONTHS", 1):
            self.assertIn("2", self.failure("budget_categories"))

    def test_savings(self):
        crypto, _ = SavingsDestination.objects.get_or_create(name="Crypto")
        SavingsEntry.objects.create(month=self.november, amount=D("2000"), destination=crypto)
        SavingsEntry.objects.create(month=self.december, amount=D("300"), currency="USD", destination=crypto)
        SavingsEntry.objects.create(month=self.december, raw_text="(щось) | інше")
        answer = self.call("savings")
        self.assertEqual(answer["totals"], {"UAH": "2000.00", "USD": "300.00"})
        self.assertEqual(answer["by_destination"], [{"destination": "Crypto", "totals": answer["totals"]}])
        self.assertEqual((len(answer["entries"]), answer["entries_without_amount"]), (2, 1))

    def test_free_text_of_the_budget_is_not_exposed(self):
        secret = "ТАЄМНИЦЯ"
        Month.objects.update(notes=secret)
        MonthAllocation.objects.update(note=secret)
        line = add_line(self.november, MonthLine.line_type.field.related_model.objects.first().name, "1")
        MonthLine.objects.filter(pk=line.pk).update(note=secret)
        SavingsEntry.objects.create(month=self.november, amount=D("1"), note=secret, raw_text=secret)
        for name in ["budget_months", "budget_categories", "savings"]:
            self.assertNotIn(secret, json.dumps(self.call(name), ensure_ascii=False))


class ExpensesToolTests(McpClientMixin, AnalyticsFixture):
    def setUp(self):
        super().setUp()
        self.operation(self.cafe, 12550, datetime.date(2025, 11, 5))
        self.operation(self.shop, 30000, datetime.date(2025, 11, 30))
        self.operation(self.transport, 80000, datetime.date(2025, 12, 1))
        self.operation(self.transport, 99999, datetime.date(2025, 12, 1), deleted=True)
        self.operation(self.salary, 5000000, datetime.date(2025, 12, 1))
        Operation.objects.filter(category=self.cafe).update(description="Кава з Другом (50%)", is_starred=True)

    def test_breakdown(self):
        answer = self.call("expense_breakdown", start="2025-11-01", end="2025-11-30")
        self.assertEqual(D(answer["total"]), D("425.50"))
        self.assertEqual([c["category"] for c in answer["categories"][0]["subcategories"]], ["Магазин", "Кафе"])

        months = self.call("expense_breakdown", start="2025-11-10", by_month=True)["months"]
        self.assertEqual([(m["month"], D(m["total"])) for m in months], [("2025-11", D("300")), ("2025-12", D("800"))])

    def test_breakdown_defaults_to_the_current_month(self):
        with mock.patch.object(tools.timezone, "localdate", return_value=datetime.date(2025, 12, 20)):
            self.assertEqual(D(self.call("expense_breakdown")["total"]), D("800"))

    def test_search(self):
        found = self.call("search_operations", text="КАВА З друГОМ (50%)")
        self.assertEqual((found["matched"], D(found["expenses_total"])), (1, D("125.50")))
        self.assertEqual(found["operations"][0]["category"], "Їжа › Кафе")
        self.assertEqual(self.call("search_operations", category="їжа")["matched"], 2)
        self.assertEqual(self.call("search_operations", starred=True)["matched"], 1)
        self.assertEqual(self.call("search_operations", starred=False)["matched"], 3)
        self.assertEqual(self.call("search_operations", min_amount=300, max_amount=800.0)["matched"], 2)
        self.assertEqual(self.call("search_operations", type="income")["matched"], 1)

        page = self.call("search_operations", type="expense", sort="largest", limit=1)
        self.assertEqual((page["matched"], page["has_more"], D(page["operations"][0]["amount"])), (3, True, D("800")))
        self.assertFalse(self.call("search_operations", type="expense", limit=1, offset=2)["has_more"])


class AdminTests(TestCase):
    def test_token_is_shown_once_and_can_be_replaced(self):
        self.client.force_login(User.objects.create_superuser("admin", password="x"))
        response = self.client.post(
            reverse("admin:connector_accesstoken_add"), {"name": "Claude", "is_active": "on"}, follow=True
        )
        access = AccessToken.objects.get()
        self.assertContains(response, access.token_hint)
        self.assertContains(response, "http://testserver/mcp/")
        old_hash = access.token_hash
        change = reverse("admin:connector_accesstoken_change", args=[access.pk])
        self.assertNotContains(self.client.get(change), "select-all")
        self.client.get(reverse("admin:connector_accesstoken_rotate_token", args=[access.pk]))
        access.refresh_from_db()
        self.assertNotEqual(access.token_hash, old_hash)
