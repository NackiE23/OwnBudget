import datetime
import json
from decimal import Decimal

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from budget import calculations, services
from budget.models import LineType, Month, SavingsDestination, SavingsEntry
from budget.models import AllocationCategory
from budget.overview import (
    Overview,
    OverviewError,
    actual_field,
    category_delta,
    category_progress,
    change_entry,
    description_field,
    limit_field,
    line_field,
    month_panel,
    save_month,
)
from budget.exports import months_queryset
from budget.expressions import ExpressionError, parse_amount
from budget.parsing import entry_text, parse_income_line, parse_savings_line
from budget.tests.factories import add_line, by_name, category, make_month

D = Decimal
SEP = datetime.date(2025, 9, 1)
OCT = datetime.date(2025, 10, 1)


class MarkTests(SimpleTestCase):
    def mark(self, actual, limit, more_is_better=False):
        return calculations.allocation_mark(
            D(actual) if actual is not None else None, D(limit) if limit is not None else None, more_is_better=more_is_better
        )

    def test_within_tolerance_is_green(self):
        for actual in ["9000", "10000", "11000"]:
            self.assertEqual(self.mark(actual, "10000"), "green", actual)
            self.assertEqual(self.mark(actual, "10000", more_is_better=True), "green", actual)

    def test_spending_less_than_limit_is_gold(self):
        self.assertEqual(self.mark("8999.99", "10000"), "gold")
        self.assertEqual(self.mark("11000.01", "10000"), "red")

    def test_saving_more_than_target_is_gold(self):
        self.assertEqual(self.mark("11000.01", "10000", more_is_better=True), "gold")
        self.assertEqual(self.mark("8999.99", "10000", more_is_better=True), "red")

    def test_no_mark_without_both_values(self):
        self.assertEqual(self.mark(None, "10000"), "")
        self.assertEqual(self.mark("10000", None), "")


class ParsingTests(TestCase):
    def test_entry_text_round_trips(self):
        month = make_month(SEP)
        crypto = SavingsDestination.objects.get(name="Crypto")
        entries = [
            SavingsEntry(month=month, amount=D("113.00"), currency="USD", destination=SavingsDestination.objects.get(name="моно")),
            SavingsEntry(month=month, amount=D("110.50"), currency="EUR"),
            SavingsEntry(month=month, amount=D("200"), currency="PLN"),
            SavingsEntry(month=month, amount=D("2000"), currency="UAH", destination=crypto, note="на USDT"),
            SavingsEntry(month=month, amount=None, raw_text="4000 (-1500)"),
        ]
        texts = [entry_text(entry) for entry in entries]
        self.assertEqual(texts, ["$113 моно", "€110.5", "200zl", "2000 Crypto на USDT", "4000 (-1500)"])
        # Оригінальний рядок лишається, якщо він дає той самий запис.
        bonds = SavingsDestination.objects.get(name="облігації")
        original = SavingsEntry(month=month, amount=D("6000"), currency="UAH", destination=bonds, raw_text="2000+4000 облігації")
        self.assertEqual(entry_text(original), "2000+4000 облігації")
        two = SavingsEntry(month=month, amount=D("8000"), currency="UAH", raw_text="8000 + $200")
        self.assertEqual(entry_text(two), "8000")
        parsed = [parse_savings_line(text)[0] for text in texts[:3]]
        self.assertEqual([(p.amount, p.currency) for p in parsed], [(D("113"), "USD"), (D("110.5"), "EUR"), (D("200"), "PLN")])

    def test_parse_amount(self):
        self.assertEqual(parse_amount(""), (None, ""))
        self.assertEqual(parse_amount("1 200,50"), (D("1200.50"), ""))
        self.assertEqual(parse_amount("=54815+33545"), (D("88360"), "=54815+33545"))
        self.assertEqual(parse_amount("100 * 1.5"), (D("150.0"), "=100*1.5"))

    def test_expression_rejects_code(self):
        for text in ["__import__('os')", "abc", "1+"]:
            with self.assertRaises(ExpressionError, msg=text):
                parse_amount(text)


class OverviewTableTests(TestCase):
    def test_grouped_headers(self):
        table = Overview([make_month(SEP)])
        groups = {h.label: h.colspan for h in table.header_top if h.colspan > 1}
        self.assertEqual(groups["Загальні Накопичення"], 2)
        # «Знято з накопичень»: окрім суми й Межі ще й опис, на що зняли.
        self.assertEqual(groups["Знято з накопичень"], 3)
        labels = [h.label for h in table.header_bottom]
        self.assertEqual(labels[:4], ["Як Є", "Ціль", "Як Є", "Межа"])
        self.assertEqual(labels.count("Опис"), 1)
        self.assertEqual(labels[-3:], ["Як Є", "Межа", "Опис"])
        self.assertEqual(sum(h.colspan for h in table.header_top if h.colspan > 1), len(labels))
        # Total expenses одразу після Month, перед Salary.
        self.assertEqual([h.label for h in table.header_top[:2]], ["Total expenses", "Salary"])
        self.assertEqual([c.field for c in table.rows[0].cells[:2]], ["total_expenses", "salary"])

    def test_cells_carry_marks_and_editable_fields(self):
        month = make_month(SEP)
        pool = month.savings_pool_allocation()
        pool.actual = D("20000")  # ціль 15 000: накопичили більше
        pool.save()

        row = Overview([month]).row(month)
        cells = {cell.field: cell for cell in row.cells if cell.field}
        pool_cell = cells[actual_field(pool.category_id)]
        self.assertEqual((pool_cell.display, pool_cell.mark), ("20 000.00", "gold"))
        # Ліміт з відсотка не редагується, лише показується.
        self.assertNotIn(limit_field(pool.category_id), cells)
        self.assertTrue(row.editable)

        services.close_month(month)
        self.assertFalse(Overview([month]).row(month).editable)


class SaveMonthTests(TestCase):
    def setUp(self):
        self.september = make_month(SEP)
        self.month = make_month(OCT)
        self.rent = add_line(self.month, "Rent", "15000")
        self.food = by_name("Їжа")

    def test_saves_fields_and_recalculates(self):
        save_month(
            self.month,
            {
                "salary": "=30000+30000",
                "total_expenses": "",
                line_field(self.rent.line_type_id): "15500",
                line_field(LineType.objects.get(name="Taxes").pk): "1200",
                actual_field(self.food.pk): "9 000",
            },
        )
        self.month.refresh_from_db()
        self.assertEqual((self.month.salary, self.month.salary_expression), (D("60000.00"), "=30000+30000"))
        self.assertIsNone(self.month.total_expenses)
        lines = {line.line_type.name: line.amount for line in self.month.lines.select_related("line_type")}
        self.assertEqual(lines, {"Rent": D("15500.00"), "Taxes": D("1200.00")})
        food = self.month.allocations.get(category=self.food)
        # Ліміт перераховано з нового Salary: 20% від 60 000.
        self.assertEqual((food.actual, food.limit_amount, food.mark), (D("9000.00"), D("12000.00"), "gold"))

    def test_returns_old_and_new_values_of_changed_fields(self):
        taxes = LineType.objects.get(name="Taxes")
        changes = save_month(
            self.month,
            {
                "salary": "50000",  # без змін
                "total_expenses": "",
                line_field(self.rent.line_type_id): "=15000+500",
                line_field(taxes.pk): "",  # порожньо й було порожньо
                actual_field(self.food.pk): "9000",
            },
        )
        self.assertEqual(
            changes,
            [
                "Rent: 15 000.00 → 15 500.00 (=15000+500)",
                "Їжа: Як Є: порожньо → 9 000.00",
            ],
        )
        self.assertEqual(save_month(self.month, {line_field(self.rent.line_type_id): "=15000+500"}), [])

    def test_changes_in_several_categories(self):
        # Рядок огляду надсилає всі категорії: кожна має потрапити в історію.
        vacation = by_name("На відпустку")
        changes = save_month(self.month, {actual_field(self.food.pk): "9000", actual_field(vacation.pk): "=1000+500"})
        self.assertEqual(
            changes, ["Їжа: Як Є: порожньо → 9\xa0000.00", "На відпустку: Як Є: порожньо → 1\xa0500.00 (=1000+500)"]
        )

    def test_percent_limits_are_not_editable(self):
        save_month(self.month, {limit_field(self.food.pk): "1"})
        self.assertEqual(self.month.allocations.get(category=self.food).limit_amount, D("10000.00"))

    def test_manual_limit_for_category_without_percent(self):
        vacation = by_name("На відпустку")
        self.month.allocations.filter(category=vacation).update(percent=None)
        save_month(self.month, {limit_field(vacation.pk): "7000"})
        self.assertEqual(self.month.allocations.get(category=vacation).limit_amount, D("7000.00"))

    def test_withdrawal_description(self):
        withdrawal = category(AllocationCategory.Kind.WITHDRAWAL)
        changes = save_month(
            self.month,
            {
                actual_field(withdrawal.pk): "14000",
                limit_field(withdrawal.pk): "6000",
                description_field(withdrawal.pk): "  ремонт   авто\r\n\r\n подарунок мамі ",
            },
        )
        description = "ремонт авто\nподарунок мамі"
        allocation = self.month.allocations.get(category=withdrawal)
        self.assertEqual(
            (allocation.actual, allocation.limit_amount, allocation.note), (D("14000.00"), D("6000.00"), description)
        )
        self.assertIn(f"Знято з накопичень: Опис: «порожньо» → «{description}»", changes)
        cell = next(c for c in Overview([self.month]).row(self.month).cells if c.field == description_field(withdrawal.pk))
        self.assertEqual((cell.kind, cell.value), ("text", description))
        # Без змін нічого не пишеться в історію.
        self.assertEqual(save_month(self.month, {description_field(withdrawal.pk): description}), [])

    def test_description_only_for_withdrawal(self):
        save_month(self.month, {description_field(self.food.pk): "не треба"})
        self.assertEqual(self.month.allocations.get(category=self.food).note, "")
        fields = {c.field for c in Overview([self.month]).row(self.month).cells}
        self.assertNotIn(description_field(self.food.pk), fields)

    def test_too_long_description_saves_nothing(self):
        withdrawal = category(AllocationCategory.Kind.WITHDRAWAL)
        with self.assertRaises(OverviewError):
            save_month(self.month, {"salary": "1000", description_field(withdrawal.pk): "x" * 2001})
        self.month.refresh_from_db()
        self.assertEqual(self.month.salary, D("50000.00"))

    def test_income_is_not_saved_as_row_field(self):
        incomes = LineType.objects.get(name="Additional incomes")
        save_month(self.month, {line_field(incomes.pk): "5000"})
        self.assertFalse(self.month.lines.filter(line_type=incomes).exists())

    def test_error_saves_nothing(self):
        with self.assertRaises(OverviewError) as caught:
            save_month(self.month, {"salary": "1000", "total_expenses": "abc"})
        self.assertIn("Total expenses", caught.exception.messages[0])
        self.month.refresh_from_db()
        self.assertEqual(self.month.salary, D("50000.00"))

    def test_closed_month_is_rejected(self):
        services.close_month(self.month)
        with self.assertRaises(Exception):
            save_month(self.month, {"salary": "1"})


class ChangeEntryTests(TestCase):
    def setUp(self):
        self.month = make_month(OCT)
        self.incomes = LineType.objects.get(name="Additional incomes")
        self.kind = line_field(self.incomes.pk)

    def incomes_of(self):
        return list(self.month.lines.filter(line_type=self.incomes).order_by("pk").values_list("amount", "amount_expression", "note"))

    def test_income_add_edit_delete(self):
        change_entry(self.month, self.kind, "add", {"amount": "3500", "note": "  мама  "})
        change_entry(self.month, self.kind, "add", {"amount": "=1048+5408", "note": "облігації"})
        self.assertEqual(self.incomes_of(), [(D("3500.00"), "", "мама"), (D("6456.00"), "=1048+5408", "облігації")])

        first = self.month.lines.filter(line_type=self.incomes).order_by("pk").first()
        change_entry(self.month, self.kind, "edit", {"entry": str(first.pk), "amount": "4000", "note": "мама папа"})
        change_entry(self.month, self.kind, "delete", {"entry": str(first.pk + 1)})
        self.assertEqual(self.incomes_of(), [(D("4000.00"), "", "мама папа")])

        cell = next(cell for cell in Overview([self.month]).row(self.month).cells if cell.field == self.kind)
        self.assertEqual((cell.entry_type, [(e.amount, e.text) for e in cell.entries]), ("income", [("4\xa0000.00", "мама папа")]))

    def test_describes_the_change(self):
        added = change_entry(self.month, self.kind, "add", {"amount": "3500", "note": "мама"})
        self.assertEqual(added, "Additional incomes: додано «3 500.00 · мама»")
        line = self.month.lines.get(line_type=self.incomes)
        edit = {"entry": str(line.pk), "amount": "=3000+1000", "note": "мама"}
        self.assertEqual(
            change_entry(self.month, self.kind, "edit", edit),
            "Additional incomes: «3 500.00 · мама» → «4 000.00 (=3000+1000) · мама»",
        )
        self.assertEqual(change_entry(self.month, self.kind, "edit", edit), "")
        self.assertEqual(
            change_entry(self.month, self.kind, "delete", {"entry": str(line.pk)}),
            "Additional incomes: видалено «4 000.00 (=3000+1000) · мама»",
        )
        self.assertEqual(
            change_entry(self.month, "notes", "add", {"text": "-300 кава"}), "Notes: додано «-300 кава»"
        )

    def test_income_requires_amount(self):
        for amount in ["", "abc"]:
            with self.assertRaises(OverviewError, msg=amount):
                change_entry(self.month, self.kind, "add", {"amount": amount, "note": "мама"})
        self.assertEqual(self.incomes_of(), [])

    def test_expense_column_is_not_a_list(self):
        rent = LineType.objects.get(name="Rent")
        with self.assertRaises(OverviewError):
            change_entry(self.month, line_field(rent.pk), "add", {"amount": "1"})

    def test_savings_entries(self):
        change_entry(self.month, "savings", "add", {"amount": "113", "currency": "USD", "destination": "МОНО", "note": ""})
        change_entry(self.month, "savings", "add", {"amount": "500", "currency": "UAH", "destination": "нова картка", "note": "на подарунок"})
        entries = list(self.month.savings_entries.order_by("pk"))
        self.assertEqual(
            [(e.amount, e.currency, e.destination.name, e.note) for e in entries],
            [(D("113.00"), "USD", "моно", ""), (D("500.00"), "UAH", "нова картка", "на подарунок")],
        )

        legacy = SavingsEntry.objects.create(month=self.month, amount=None, raw_text="4000 (-1500)")
        change_entry(self.month, "savings", "edit", {"entry": str(legacy.pk), "amount": "2500", "currency": "UAH", "destination": ""})
        legacy.refresh_from_db()
        self.assertEqual((legacy.amount, legacy.raw_text, legacy.destination), (D("2500.00"), "", None))

        change_entry(self.month, "savings", "delete", {"entry": str(entries[0].pk)})
        self.assertEqual(self.month.savings_entries.count(), 2)
        with self.assertRaises(OverviewError):
            change_entry(self.month, "savings", "add", {"amount": "1", "currency": "BTC"})

    def test_notes_entries(self):
        self.month.notes = "-2000 лампа\n\n-500 книги"
        self.month.save()
        change_entry(self.month, "notes", "add", {"text": "-300  кава\n"})
        change_entry(self.month, "notes", "edit", {"entry": "0", "original": "-2000 лампа", "text": "-2100 лампа"})
        change_entry(self.month, "notes", "delete", {"entry": "1", "original": "-500 книги"})
        self.month.refresh_from_db()
        self.assertEqual(self.month.notes, "-2100 лампа\n-300 кава")
        # Рядок, що вже змінився, не чіпаємо.
        with self.assertRaises(OverviewError):
            change_entry(self.month, "notes", "delete", {"entry": "0", "original": "-2000 лампа"})

    def test_closed_month_is_rejected(self):
        services.close_month(self.month)
        with self.assertRaises(Exception):
            change_entry(self.month, "notes", "add", {"text": "x"})

    def test_parse_income_line(self):
        cases = {
            "3500 мама": (D("3500"), "мама"),
            "1048 + 5408 облігації": (D("6456"), "облігації"),
            "1100 Петро + Іра": (D("1100"), "Петро + Іра"),
            "3500 + 100€ мама": (D("3500"), "3500 + 100€ мама"),
            "Петро дав 100": (None, "Петро дав 100"),
        }
        for line, expected in cases.items():
            parsed = parse_income_line(line)
            self.assertEqual((parsed.amount, parsed.note), expected, line)


class OverviewViewTests(TestCase):
    def setUp(self):
        user = User.objects.create_superuser("owner", "owner@example.com", "a-long-test-password")
        self.client.force_login(user)
        self.closed = make_month(SEP)
        services.close_month(self.closed)
        self.open = make_month(OCT)

    def test_page_shows_inputs_only_for_open_month(self):
        response = self.client.get(reverse("admin:budget_month_overview_table") + "?year=all")
        self.assertContains(response, 'id="month-form-%d"' % self.open.pk)
        self.assertNotContains(response, 'id="month-form-%d"' % self.closed.pk)
        self.assertContains(response, reverse("admin:budget_month_change", args=[self.closed.pk]))
        self.assertContains(response, 'colspan="2"')

    def test_empty_cells_of_closed_month_show_dash(self):
        content = self.client.get(reverse("admin:budget_month_overview_table") + "?year=all").content.decode()
        start = content.index(f'id="month-{self.open.pk}"')
        open_row = content[start : content.index("</tr>", start)]
        start = content.index(f'id="month-{self.closed.pk}"')
        closed_row = content[start : content.index("</tr>", start)]
        # Закритий місяць без рядків витрат, доходів, Savings і Notes: прочерки.
        self.assertGreaterEqual(closed_row.count('class="overview-empty"'), 5)
        self.assertNotIn("overview-empty", open_row)

    def test_closed_month_shows_formula_under_amount(self):
        self.closed.salary, self.closed.salary_expression = D("74098.00"), "=40000+34098"
        self.closed.save()
        content = self.client.get(reverse("admin:budget_month_overview_table") + "?year=all").content.decode()
        start = content.index(f'id="month-{self.closed.pk}"')
        closed_row = content[start : content.index("</tr>", start)]
        self.assertIn('<div class="overview-formula">=40000 + 34098</div>', closed_row)

    def test_current_year_is_selected_by_default(self):
        this_year = timezone.localdate().year
        current = make_month(datetime.date(this_year, 1, 1))
        response = self.client.get(reverse("admin:budget_month_overview_table"))
        self.assertEqual(response.context["selected_year"], str(this_year))
        self.assertEqual([row.month for row in response.context["table"].rows], [current])

        response = self.client.get(reverse("admin:budget_month_overview_table") + "?year=all")
        self.assertEqual(response.context["selected_year"], "all")
        self.assertEqual(len(response.context["table"].months), 3)

    def test_save_redirects_back_with_year(self):
        url = reverse("admin:budget_month_overview_save", args=[self.open.pk])
        response = self.client.post(url, {"salary": "60000", "year": "2025"})
        self.assertRedirects(
            response, reverse("admin:budget_month_overview_table") + f"?year=2025#month-{self.open.pk}", fetch_redirect_response=False
        )
        self.open.refresh_from_db()
        self.assertEqual(self.open.salary, D("60000.00"))

    def test_changes_are_logged_to_month_history(self):
        save_url = reverse("admin:budget_month_overview_save", args=[self.open.pk])
        self.client.post(save_url, {"salary": "60000"})
        self.client.post(save_url, {"salary": "60000"})  # без змін: запису немає
        entry_url = reverse("admin:budget_month_overview_entry", args=[self.open.pk, "notes"])
        self.client.post(entry_url, {"action": "add", "text": "-2000 лампа"})

        response = self.client.get(reverse("admin:budget_month_history", args=[self.open.pk]))
        self.assertContains(response, "Огляд: Salary: 50 000.00 → 60 000.00")
        self.assertContains(response, "Огляд: Notes: додано «-2000 лампа»")
        self.assertEqual(LogEntry.objects.filter(object_id=str(self.open.pk)).count(), 2)

    def test_entry_endpoint_returns_cell(self):
        url = reverse("admin:budget_month_overview_entry", args=[self.open.pk, "notes"])
        response = self.client.post(url, {"action": "add", "text": "-2000 лампа"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("-2000 лампа", response.json()["html"])
        self.assertIn("Додати запис", response.json()["html"])

        response = self.client.post(url, {"action": "add", "text": " "})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["errors"], ["Нотатка порожня."])

        closed_url = reverse("admin:budget_month_overview_entry", args=[self.closed.pk, "notes"])
        response = self.client.post(closed_url, {"action": "add", "text": "x"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("закритий", response.json()["errors"][0])

    def test_closed_month_is_not_saved(self):
        url = reverse("admin:budget_month_overview_save", args=[self.closed.pk])
        response = self.client.post(url, {"salary": "1"}, follow=True)
        self.assertContains(response, "закритий")
        self.closed.refresh_from_db()
        self.assertEqual(self.closed.salary, D("50000.00"))

    def test_non_numeric_month_id_is_not_a_server_error(self):
        response = self.client.get(f"/{reverse('admin:budget_month_changelist').strip('/')}/overview/{self.open.pk}/change/")
        self.assertLess(response.status_code, 500)


class MonthPanelTests(TestCase):
    def test_progress_and_delta(self):
        food = by_name("Їжа")
        pool = category(AllocationCategory.Kind.SAVINGS_POOL)
        self.assertEqual(category_progress(D("50"), D("200")), 25)
        self.assertEqual(category_progress(D("300"), D("200")), 100)
        self.assertIsNone(category_progress(None, D("200")))
        self.assertEqual(category_delta(food, D("14980"), D("12000")), "перевищено на 2\xa0980")
        self.assertEqual(category_delta(food, D("3120"), D("6000")), "лишилось 2\xa0880")
        self.assertEqual(category_delta(pool, D("5000"), D("6000")), "до цілі 1\xa0000")
        self.assertEqual(category_delta(pool, D("6000"), D("6000")), "ціль досягнуто")

    def test_panel_of_open_month(self):
        month = make_month(OCT)
        add_line(month, "Rent", "10000")
        SavingsEntry.objects.create(month=month, amount=D("113"), currency="USD")
        SavingsEntry.objects.create(month=month, amount=D("5000"), currency="UAH")
        month = months_queryset().get(pk=month.pk)
        panel = month_panel(month, editable=True)
        self.assertEqual(panel.title, "Жовтень 2025")
        self.assertEqual(panel.salary.short, "50\xa0000")
        self.assertEqual(panel.savings_total, "5\xa0000 ₴ · $113")
        self.assertEqual([line.label for line in panel.expense_lines][:1], ["Rent"])
        food = next(card for card in panel.categories if card.name == "Їжа")
        spec = json.loads(food.edit)
        self.assertEqual(spec["fields"][0]["name"], actual_field(food.category.pk))
        # Межа з відсотка не редагується: у вікні лише підпис.
        self.assertEqual(spec["fields"][1]["kind"], "note")
        withdrawal = next(card for card in panel.categories if card.category.has_description)
        self.assertEqual(json.loads(withdrawal.edit)["fields"][-1]["name"], description_field(withdrawal.category.pk))

    def test_closed_month_panel_is_read_only(self):
        month = make_month(SEP)
        services.close_month(month)
        panel = month_panel(months_queryset().get(pk=month.pk), editable=True)
        self.assertFalse(panel.editable)
        self.assertEqual(panel.salary.edit, "")
        self.assertTrue(all(not card.edit for card in panel.categories))


class ThresholdPanelTests(TestCase):
    def panel(self, salary: str, threshold: str | None = "97000", close: bool = False):
        Month.objects.all().delete()
        month = make_month(OCT, salary=salary)
        month.salary_threshold = D(threshold) if threshold else None
        month.save()
        month.recalculate()
        if close:
            services.close_month(month)
        return month_panel(months_queryset().get(pk=month.pk), editable=True)

    def formula(self, panel, name: str) -> str:
        return next(card for card in panel.categories if card.name == name).limit.title.replace("\xa0", " ")

    def test_over_threshold(self):
        panel = self.panel("120253")
        self.assertEqual(self.formula(panel, "Загальні Накопичення"), "30% від порога 97 000 + 23 253 понад поріг.")
        self.assertEqual(self.formula(panel, "Їжа"), "20% від порога 97 000.")
        self.assertEqual(panel.threshold.hint.replace("\xa0", " "), "понад поріг 23 253 → у накопичення")
        self.assertEqual(panel.threshold.progress, 100)

    def test_partial_salary(self):
        panel = self.panel("38800")
        for name in ("Загальні Накопичення", "Їжа"):
            self.assertIn("% від Salary 38 800: поріг 97 000 ще не досягнуто.", self.formula(panel, name))
        self.assertEqual(panel.threshold.hint.replace("\xa0", " "), "до порога 58 200, межі від Salary")
        self.assertEqual(panel.threshold.progress, 40)

    def test_without_threshold(self):
        panel = self.panel("120253", None)
        self.assertEqual(self.formula(panel, "Загальні Накопичення"), "30%: рахується автоматично.")
        self.assertTrue(panel.threshold.edit)
        self.assertIsNone(self.panel("120253", None, close=True).threshold)

    def test_closed_month_shows_its_threshold(self):
        panel = self.panel("120253", close=True)
        self.assertEqual(panel.threshold.edit, "")
        self.assertIn("понад поріг", self.formula(panel, "Загальні Накопичення"))

    def test_save(self):
        month = make_month(SEP, salary="120253")
        changes = save_month(month, {"salary_threshold": "97000"})
        self.assertEqual(len(changes), 1)
        self.assertTrue(changes[0].startswith("Поріг Salary для обрахунку відсотків:"))
        self.assertEqual(month.savings_pool_allocation().limit_amount, D("52353.00"))
        for wrong in ("0", "-5"):
            with self.assertRaises(OverviewError):
                save_month(Month.objects.get(pk=month.pk), {"salary_threshold": wrong})
        month = Month.objects.get(pk=month.pk)
        self.assertEqual(month.salary_threshold, D("97000"))
        save_month(month, {"salary_threshold": ""})
        self.assertIsNone(month.salary_threshold)
        self.assertEqual(month.savings_pool_allocation().limit_amount, D("36075.90"))


class MonthPageTests(TestCase):
    def setUp(self):
        user = User.objects.create_superuser("owner", "owner@example.com", "a-long-test-password")
        self.client.force_login(user)
        self.closed = make_month(SEP)
        services.close_month(self.closed)
        self.open = make_month(OCT)
        self.url = reverse("admin:budget_month_overview")

    def test_newest_open_month_by_default(self):
        response = self.client.get(self.url)
        self.assertEqual(response.context["panel"].month, self.open)
        self.assertEqual(response.context["selected_year"], "2025")
        self.assertEqual([item.month for item in response.context["month_list"]], [self.open, self.closed])
        self.assertEqual(response.context["older"], self.closed)
        self.assertIsNone(response.context["newer"])
        self.assertContains(response, 'id="field-dialog"')

    def test_current_month_by_default(self):
        current = make_month(timezone.localdate().replace(day=1))
        services.close_month(current)
        response = self.client.get(self.url)
        self.assertEqual(response.context["panel"].month, current)

    def test_month_parameter(self):
        response = self.client.get(self.url + f"?month={self.closed.pk}")
        self.assertEqual(response.context["panel"].month, self.closed)
        self.assertNotContains(response, "data-edit=")
        self.assertNotContains(response, 'id="field-dialog"')
        self.assertEqual(self.client.get(self.url + "?month=999999").status_code, 404)
        self.assertEqual(self.client.get(self.url + "?month=abc").context["panel"].month, self.open)

    def test_year_without_months(self):
        response = self.client.get(self.url + "?year=2019")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context.get("panel"))
        self.assertContains(response, "Місяців 2019 року ще немає.")

    def test_field_endpoint_saves_only_sent_fields(self):
        food = by_name("Їжа")
        url = reverse("admin:budget_month_overview_field", args=[self.open.pk])
        response = self.client.post(url, {actual_field(food.pk): "=100+200"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn('id="ob-panel"', payload["panel"])
        self.assertIn("ob-month-item", payload["item"])
        self.open.refresh_from_db()
        self.assertEqual(self.open.salary, D("50000.00"))
        allocation = self.open.allocations.get(category=food)
        self.assertEqual((allocation.actual, allocation.actual_expression), (D("300.00"), "=100+200"))
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.open.pk), change_message__contains="Їжа: Як Є").exists())

    def test_field_endpoint_errors(self):
        url = reverse("admin:budget_month_overview_field", args=[self.open.pk])
        response = self.client.post(url, {"salary": "=1+"})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()["errors"][0].startswith("Salary:"))

        closed_url = reverse("admin:budget_month_overview_field", args=[self.closed.pk])
        response = self.client.post(closed_url, {"salary": "1"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("закритий", response.json()["errors"][0])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_entry_endpoint_returns_panel(self):
        url = reverse("admin:budget_month_overview_entry", args=[self.open.pk, "savings"])
        response = self.client.post(url, {"action": "add", "amount": "100", "currency": "USD", "layout": "panel"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("$100", response.json()["panel"])
