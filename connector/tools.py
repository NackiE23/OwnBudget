"""
Інструменти, які бачить Claude. Усі лише читають. Вільний текст бюджету (Notes
місяця, примітки до доходів, накопичень і категорій) не віддається навмисно;
з OwnExpenses віддаються описи операцій, бо за ними шукають.
"""

import datetime
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Count, Q, QuerySet, Sum
from django.utils import timezone
from rest_framework import serializers

from budget.models import LineType, Month, SavingsEntry
from expenses.analytics import CategoryTotal, category_breakdown
from expenses.models import Device, Operation, OperationType

INSTRUCTIONS = (
    "OwnBudget: особистий бюджет користувача, лише для читання. Є два незалежні джерела. "
    "1) Місячний бюджет (budget_months, budget_categories, savings): Salary, межі категорій і факт, внесені вручну. "
    "2) Щоденні операції з телефона, OwnExpenses (expense_breakdown, search_operations). "
    "Категорії цих джерел різні й не прив'язані одна до одної: не додавай їхні суми разом. "
    "Суми в гривнях, якщо валюту не вказано; різні валюти не додавай. "
    "Поточний місяць зазвичай неповний, зважай на це в порівняннях."
)

MAX_BREAKDOWN_MONTHS = 36
MAX_CATEGORY_MONTHS = 36
MAX_OPERATIONS = 200


class ToolError(Exception):
    """Помилка, текст якої отримує модель."""


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    properties: dict
    arguments: type[serializers.Serializer]
    run: Callable[[dict], dict]

    def describe(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": {"type": "object", "properties": self.properties, "additionalProperties": False},
            "annotations": {
                "title": self.title,
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }

    def call(self, arguments) -> dict:
        if not isinstance(arguments, dict):
            raise ToolError("Аргументи мають бути об'єктом.")
        if unknown := sorted(arguments.keys() - self.properties.keys()):
            raise ToolError(f"Невідомі аргументи: {', '.join(unknown)}. Можливі: {', '.join(self.properties)}.")
        serializer = self.arguments(data=arguments)
        if not serializer.is_valid():
            problems = [
                f"{name}: {' '.join(str(error) for error in errors)}" for name, errors in serializer.errors.items()
            ]
            raise ToolError("; ".join(problems))
        return self.run(serializer.validated_data)


# --- аргументи ------------------------------------------------------------


class RangeArguments(serializers.Serializer):
    def validate(self, data):
        start, end = data.get("start"), data.get("end")
        if start and end and start > end:
            raise serializers.ValidationError({"start": "Початок пізніший за кінець."})
        return data


class MonthRange(RangeArguments):
    start = serializers.DateField(required=False, input_formats=["%Y-%m"])
    end = serializers.DateField(required=False, input_formats=["%Y-%m"])


class CategoryArguments(MonthRange):
    category = serializers.CharField(required=False, max_length=100)


class DateRange(RangeArguments):
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)


class BreakdownArguments(DateRange):
    type = serializers.ChoiceField(choices=OperationType.values, default=OperationType.EXPENSE)
    by_month = serializers.BooleanField(default=False)


class SearchArguments(DateRange):
    SORTS = {"newest": "-date", "oldest": "date", "largest": "-amount_minor", "smallest": "amount_minor"}

    text = serializers.CharField(required=False, max_length=200)
    category = serializers.CharField(required=False, max_length=100)
    type = serializers.ChoiceField(choices=OperationType.values, required=False)
    min_amount = serializers.DecimalField(required=False, max_digits=14, decimal_places=2, min_value=0)
    max_amount = serializers.DecimalField(required=False, max_digits=14, decimal_places=2, min_value=0)
    starred = serializers.BooleanField(required=False, allow_null=True, default=None)
    sort = serializers.ChoiceField(choices=list(SORTS), default="newest")
    limit = serializers.IntegerField(default=50, min_value=1, max_value=MAX_OPERATIONS)
    offset = serializers.IntegerField(default=0, min_value=0, max_value=1_000_000)


MONTH_PROPERTIES = {
    "start": {"type": "string", "description": "Перший місяць, YYYY-MM. Без нього від початку історії."},
    "end": {"type": "string", "description": "Останній місяць включно, YYYY-MM. Без нього до кінця історії."},
}
TYPE_PROPERTY = {"type": "string", "enum": OperationType.values, "description": "expense витрати, income надходження."}


# --- спільне ----------------------------------------------------------------


def month_key(date: datetime.date) -> str:
    return f"{date:%Y-%m}"


def within(queryset: QuerySet, field: str, arguments: dict) -> QuerySet:
    if start := arguments.get("start"):
        queryset = queryset.filter(**{f"{field}__gte": start})
    if end := arguments.get("end"):
        queryset = queryset.filter(**{f"{field}__lte": end})
    return queryset


def contains(field: str, text: str) -> Q:
    # icontains у SQLite не вміє порівнювати кирилицю без урахування регістру, а iregex (re з Python) вміє.
    return Q(**{f"{field}__iregex": re.escape(text)})


def last_sync() -> str | None:
    """Коли телефон востаннє надсилав дані: новіших операцій сервер не знає."""
    latest = Device.objects.filter(last_sync_at__isnull=False).order_by("-last_sync_at").first()
    return timezone.localtime(latest.last_sync_at).isoformat(timespec="minutes") if latest else None


def currency_totals(entries: list[SavingsEntry]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for entry in entries:
        if entry.amount is not None:
            totals[entry.currency] = totals.get(entry.currency, Decimal("0")) + entry.amount
    return totals


# --- бюджет -----------------------------------------------------------------


def budget_months(arguments: dict) -> dict:
    months = within(Month.objects.order_by("period"), "period", arguments).prefetch_related(
        "allocations__category", "lines__line_type", "savings_entries"
    )
    rows = []
    for month in months:
        expense_lines: dict[str, Decimal] = {}
        for line in month.lines.all():
            if line.line_type.kind == LineType.Kind.EXPENSE:
                name = line.line_type.name
                expense_lines[name] = expense_lines.get(name, Decimal("0")) + line.amount
        rows.append(
            {
                "month": month_key(month.period),
                "closed": month.is_closed,
                "salary": month.salary,
                "salary_threshold": month.salary_threshold,
                "additional_incomes": month.income_lines_total,
                "total_expenses": month.total_expenses_effective,
                "expense_lines": expense_lines,
                "allocated": month.allocated_total,
                "unallocated": month.unallocated,
                "saved": currency_totals(month.savings_entries.all()),
            }
        )
    return {"months": rows}


def budget_categories(arguments: dict) -> dict:
    months = list(
        within(Month.objects.order_by("period"), "period", arguments).prefetch_related("allocations__category")
    )
    wanted = arguments.get("category", "").casefold()
    if not wanted and len(months) > MAX_CATEGORY_MONTHS:
        raise ToolError(
            f"Забагато місяців ({len(months)}): звузьте період до {MAX_CATEGORY_MONTHS} або вкажіть category."
        )
    rows, names = [], set()
    for month in months:
        categories = []
        for allocation in month.allocations.all():
            names.add(allocation.category.name)
            if wanted and wanted not in allocation.category.name.casefold():
                continue
            if allocation.actual is None and allocation.limit_amount is None:
                continue
            categories.append(
                {
                    "category": allocation.category.name,
                    "kind": allocation.category.kind,
                    "actual": allocation.actual,
                    "limit": allocation.limit_amount,
                    "percent": allocation.percent,
                    "left": allocation.difference,
                    "mark": allocation.mark or None,
                }
            )
        if categories:
            rows.append({"month": month_key(month.period), "closed": month.is_closed, "categories": categories})
    if wanted and months and not any(wanted in name.casefold() for name in names):
        raise ToolError(f"Немає такої категорії за цей період. Є: {', '.join(sorted(names)) or 'жодної'}.")
    return {"months": rows}


def savings(arguments: dict) -> dict:
    entries = list(
        within(SavingsEntry.objects.select_related("destination", "month"), "month__period", arguments).order_by(
            "month__period", "pk"
        )
    )
    by_destination: dict[str | None, list[SavingsEntry]] = {}
    for entry in entries:
        by_destination.setdefault(entry.destination.name if entry.destination else None, []).append(entry)
    return {
        "totals": currency_totals(entries),
        "by_destination": [
            {"destination": name, "totals": totals}
            for name, own in by_destination.items()
            if (totals := currency_totals(own))
        ],
        "entries": [
            {
                "month": month_key(entry.month.period),
                "amount": entry.amount,
                "currency": entry.currency,
                "destination": entry.destination.name if entry.destination else None,
            }
            for entry in entries
            if entry.amount is not None
        ],
        # Рядки з Excel, які не вдалося розібрати: у суми вони не входять.
        "entries_without_amount": sum(entry.amount is None for entry in entries),
    }


# --- OwnExpenses --------------------------------------------------------------


def _group(total: CategoryTotal) -> dict:
    row = {"category": total.name, "amount": total.amount, "count": total.count, "share_percent": total.share}
    if total.children:
        row["subcategories"] = [_group(child) for child in total.children]
    return row


def expense_breakdown(arguments: dict) -> dict:
    start, end = arguments.get("start"), arguments.get("end")
    if not start and not end:
        start = timezone.localdate().replace(day=1)
    operations = within(Operation.objects.alive(), "date", {"start": start, "end": end})
    operation_type = arguments["type"]

    def result(queryset) -> dict:
        breakdown = category_breakdown(queryset, operation_type)
        return {"total": breakdown.total, "categories": [_group(group) for group in breakdown.groups]}

    answer = {"type": operation_type, "start": start, "end": end, "last_sync_at": last_sync()}
    if not arguments["by_month"]:
        return {**answer, **result(operations)}
    periods = list(operations.filter(type=operation_type).order_by("date").dates("date", "month"))
    if len(periods) > MAX_BREAKDOWN_MONTHS:
        raise ToolError(f"Забагато місяців ({len(periods)}): звузьте період до {MAX_BREAKDOWN_MONTHS}.")
    return {
        **answer,
        "months": [
            {
                "month": month_key(period),
                **result(operations.filter(date__year=period.year, date__month=period.month)),
            }
            for period in periods
        ],
    }


def search_operations(arguments: dict) -> dict:
    operations = within(Operation.objects.alive(), "date", arguments)
    if text := arguments.get("text"):
        operations = operations.filter(contains("description", text))
    if category := arguments.get("category"):
        operations = operations.filter(contains("category__name", category) | contains("category__parent__name", category))
    if operation_type := arguments.get("type"):
        operations = operations.filter(type=operation_type)
    if arguments.get("min_amount") is not None:
        operations = operations.filter(amount_minor__gte=int(arguments["min_amount"] * 100))
    if arguments.get("max_amount") is not None:
        operations = operations.filter(amount_minor__lte=int(arguments["max_amount"] * 100))
    if arguments["starred"] is not None:
        operations = operations.filter(is_starred=arguments["starred"])

    sums = operations.order_by().aggregate(
        count=Count("pk"),
        expenses=Sum("amount_minor", filter=Q(type=OperationType.EXPENSE)),
        incomes=Sum("amount_minor", filter=Q(type=OperationType.INCOME)),
    )
    offset, limit = arguments["offset"], arguments["limit"]
    page = operations.select_related("category__parent").order_by(SearchArguments.SORTS[arguments["sort"]], "-pk")
    rows = [
        {
            "date": operation.date,
            "type": operation.type,
            "amount": operation.amount,
            "category": str(operation.category),
            "description": operation.description,
            "starred": operation.is_starred,
        }
        for operation in page[offset : offset + limit]
    ]
    return {
        "last_sync_at": last_sync(),
        "matched": sums["count"],
        "expenses_total": Decimal(sums["expenses"] or 0) / 100,
        "incomes_total": Decimal(sums["incomes"] or 0) / 100,
        "has_more": offset + len(rows) < sums["count"],
        "operations": rows,
    }


TOOLS = {
    tool.name: tool
    for tool in [
        Tool(
            "budget_months",
            "Місяці бюджету",
            "Підсумок кожного місяця бюджету: Salary, додаткові доходи, загальні витрати, витрати за типами рядків, "
            "розподілено й нерозподілено, відкладено за валютами. Для трендів і порівняння місяців.",
            MONTH_PROPERTIES,
            MonthRange,
            budget_months,
        ),
        Tool(
            "budget_categories",
            "Категорії бюджету",
            "Категорії бюджету по місяцях: actual (факт), limit (межа, а для kind=savings_pool ціль), percent від "
            "Salary, left (limit мінус actual), mark: green у межах плану, gold краще, red гірше. Якщо в "
            "місяця є salary_threshold (див. budget_months), percent рахується від Salary, але не більше за цей поріг, "
            "а все понад нього додається до цілі savings_pool. Для "
            "kind=withdrawal (знято з накопичень) percent рахується від накопичень попереднього місяця.",
            {
                **MONTH_PROPERTIES,
                "category": {"type": "string", "description": "Назва категорії бюджету або її частина."},
            },
            CategoryArguments,
            budget_categories,
        ),
        Tool(
            "savings",
            "Накопичення",
            "Записи накопичень: сума, валюта, призначення й місяць, з підсумками за валютами та призначеннями. "
            "Це внески за період, а не поточний баланс.",
            MONTH_PROPERTIES,
            MonthRange,
            savings,
        ),
        Tool(
            "expense_breakdown",
            "Витрати за категоріями",
            "Суми операцій OwnExpenses за категоріями й підкатегоріями, з частками. Без дат: поточний місяць. "
            "by_month=true дає окрему розбивку на кожен місяць.",
            {
                "start": {"type": "string", "description": "Перший день, YYYY-MM-DD."},
                "end": {"type": "string", "description": "Останній день включно, YYYY-MM-DD."},
                "type": {**TYPE_PROPERTY, "default": "expense"},
                "by_month": {"type": "boolean", "default": False, "description": "Розбити за місяцями."},
            },
            BreakdownArguments,
            expense_breakdown,
        ),
        Tool(
            "search_operations",
            "Пошук операцій",
            "Окремі операції OwnExpenses за описом, категорією, датою, сумою чи зірочкою. matched і суми "
            "рахуються для всіх знайдених, а не лише для показаної сторінки.",
            {
                "start": {"type": "string", "description": "Перший день, YYYY-MM-DD."},
                "end": {"type": "string", "description": "Останній день включно, YYYY-MM-DD."},
                "text": {"type": "string", "description": "Частина опису, без урахування регістру."},
                "category": {"type": "string", "description": "Назва категорії чи підкатегорії або її частина."},
                "type": TYPE_PROPERTY,
                "min_amount": {"type": "number", "minimum": 0},
                "max_amount": {"type": "number", "minimum": 0},
                "starred": {"type": "boolean", "description": "true: лише визначні (із зірочкою)."},
                "sort": {"type": "string", "enum": list(SearchArguments.SORTS), "default": "newest"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_OPERATIONS, "default": 50},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            SearchArguments,
            search_operations,
        ),
    ]
}
