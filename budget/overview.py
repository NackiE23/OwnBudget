"""
Головна сторінка: місяці в розкладці Excel (B-10). Над кожною категорією
заголовок, під ним «Як Є» і «Ціль/Межа»; комірка «Як Є» розфарбована за
позначкою. Відкриті місяці редагуються просто в таблиці, крім відсотків.
Доходи (Additional incomes), Savings і Notes це списки записів: кожен запис
додається, редагується й видаляється окремо, у вікні поверх таблиці.
Біля «Як Є» і Total expenses відкритого місяця є підказка: витрати
OwnExpenses за цей місяць за категоріями, з яких можна скласти суму.
У «Знято з накопичень» є ще стовпець «Опис»: на що зняли гроші.
"""

import datetime
import json
import re
from collections.abc import Iterable, Mapping
import dataclasses
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction

from budget import calculations, services
from budget.exports import table_columns
from budget.models import (
    AllocationCategory,
    Currency,
    LineType,
    Month,
    MonthAllocation,
    MonthLine,
    SavingsDestination,
    SavingsEntry,
)
from budget.expressions import ExpressionError, parse_amount, plain_number
from budget.parsing import PREFIX_SYMBOLS, SUFFIX_SYMBOLS

SALARY = "salary"
SALARY_THRESHOLD = "salary_threshold"
TOTAL_EXPENSES = "total_expenses"
SAVINGS = "savings"
NOTES = "notes"
THRESHOLD_LABEL = "Поріг Salary для обрахунку відсотків"
THRESHOLD_SHORT_LABEL = "Поріг для відсотків"  # для вузької плитки


def money_display(value: Decimal | None) -> str:
    """Сума з пробілом між тисячами, як в Excel: 12 500.00. Порожньо, якщо суми немає."""
    if value is None:
        return ""
    return f"{value:,.2f}".replace(",", " ")


def amount_value(value: Decimal | None) -> str:
    return "" if value is None else plain_number(value)


def line_field(line_type_id: int) -> str:
    return f"line-{line_type_id}"


def actual_field(category_id: int) -> str:
    return f"actual-{category_id}"


def limit_field(category_id: int) -> str:
    return f"limit-{category_id}"


def description_field(category_id: int) -> str:
    return f"description-{category_id}"


DESCRIPTION = "Опис"
DESCRIPTION_MAX_LENGTH = 2000


def limit_label(category: AllocationCategory) -> str:
    return "Ціль" if category.kind == AllocationCategory.Kind.SAVINGS_POOL else "Межа"


def formula_display(expression: str) -> str:
    """Формула під сумою: пробіли навколо дій, щоб довга формула переносилась між доданками."""
    return re.sub(r"(?<=[\d)])\s*([-+*/])\s*", r" \1 ", expression.strip())


def shown(value: Decimal | None, expression: str = "") -> str:
    """Значення для історії: сума, а за нею формула, з якої вона вийшла."""
    if value is None:
        return "порожньо"
    return f"{money_display(value)} ({expression})" if expression else money_display(value)


def note_lines(month: Month) -> list[str]:
    """Нотатки місяця як записи: кожен непорожній рядок окремо."""
    return [line.strip() for line in month.notes.splitlines() if line.strip()]


def savings_amount_display(entry: SavingsEntry) -> str:
    if entry.amount is None:
        return ""
    return f"{PREFIX_SYMBOLS.get(entry.currency, '')}{money_display(entry.amount)}{SUFFIX_SYMBOLS.get(entry.currency, '')}"


@dataclass
class HeaderCell:
    label: str
    colspan: int = 1
    rowspan: int = 1


@dataclass
class SubHeader:
    """Нижній рядок заголовків: стовпець усередині категорії."""

    label: str
    first: bool = False  # перший стовпець категорії: з лінією зліва
    kind: str = "number"


@dataclass
class Entry:
    """Запис у комірці-списку: дохід, накопичення або нотатка."""

    key: str  # pk запису; для нотаток номер рядка
    amount: str = ""
    text: str = ""
    formula: str = ""  # вираз, з якого вийшла сума, щоб його було видно під сумою
    values: dict[str, str] = field(default_factory=dict)  # початкові значення форми редагування

    @property
    def summary(self) -> str:
        return " ".join(part for part in (self.amount, self.text) if part)

    @property
    def values_json(self) -> str:
        return json.dumps(self.values, ensure_ascii=False)


@dataclass
class Cell:
    display: str = ""
    kind: str = "number"  # number, plain, text або entries
    mark: str = ""
    field: str = ""  # ім'я поля форми; порожнє означає, що комірка не редагується
    value: str = ""
    title: str = ""
    formula: str = ""  # вираз суми; показується під сумою, коли комірка не редагується
    entry_type: str = ""  # income, savings або notes для комірок-списків
    label: str = ""
    # dataclasses.field: ім'я field у цьому класі зайняте полем форми.
    entries: list[Entry] = dataclasses.field(default_factory=list)
    total: str = ""
    suggest: bool = False  # чи є витрати OwnExpenses, з яких підказати суму

    @property
    def section_title(self) -> str:
        """Заголовок списку на сторінці місяця."""
        return {"savings": "Накопичення", "notes": "Нотатки"}.get(self.entry_type, self.label)


@dataclass
class Row:
    month: Month
    editable: bool
    cells: list[Cell] = field(default_factory=list)


class Overview:
    def __init__(self, months: Iterable[Month], suggest_periods: Iterable[datetime.date] = ()):
        self.months = list(months)
        self.line_types, self.categories = table_columns(self.months)
        # Місяці, для яких є витрати OwnExpenses: там біля сум є кнопка підказки.
        self.suggest_periods = set(suggest_periods)

    @property
    def header_top(self) -> list[HeaderCell]:
        """Верхній рядок заголовків без «Month»: категорії займають два стовпці."""
        cells = [HeaderCell("Total expenses", rowspan=2), HeaderCell("Salary", rowspan=2)]
        cells += [HeaderCell(line_type.name, rowspan=2) for line_type in self.line_types]
        cells += [HeaderCell("Savings", rowspan=2), HeaderCell("Notes", rowspan=2)]
        cells += [HeaderCell(category.name, colspan=3 if category.has_description else 2) for category in self.categories]
        cells += [HeaderCell("Нерозподілено", rowspan=2), HeaderCell("Статус", rowspan=2)]
        return cells

    @property
    def header_bottom(self) -> list[SubHeader]:
        labels = []
        for category in self.categories:
            labels += [SubHeader("Як Є", first=True), SubHeader(limit_label(category))]
            if category.has_description:
                labels.append(SubHeader(DESCRIPTION, kind="text"))
        return labels

    @property
    def rows(self) -> list[Row]:
        return [self.row(month) for month in self.months]

    def row(self, month: Month) -> Row:
        row = Row(month=month, editable=not month.is_closed)
        suggest = row.editable and month.period in self.suggest_periods
        row.cells.append(total_expenses_cell(month, suggest))
        row.cells.append(salary_cell(month))
        lines = lines_by_type(month)
        for line_type in self.line_types:
            own = lines.get(line_type.pk, [])
            if line_type.kind == LineType.Kind.INCOME:
                row.cells.append(income_cell(line_type, own))
            else:
                row.cells.append(expense_line_cell(line_type, own))

        row.cells.append(savings_cell(month))
        row.cells.append(notes_cell(month))

        allocations = allocations_by_category(month)
        for category in self.categories:
            allocation = allocations.get(category.pk)
            row.cells.append(actual_cell(category, allocation, suggest))
            row.cells.append(limit_cell(category, allocation))
            if category.has_description:
                row.cells.append(description_cell(category, allocation))

        row.cells.append(Cell(display=money_display(month.unallocated)))
        row.cells.append(Cell(display=month.get_status_display(), kind="plain"))
        return row


# --- комірки, спільні для таблиці й сторінки місяця ---------------------------


def lines_by_type(month: Month) -> dict[int, list[MonthLine]]:
    lines: dict[int, list[MonthLine]] = {}
    for line in month.lines.all():
        lines.setdefault(line.line_type_id, []).append(line)
    return lines


def allocations_by_category(month: Month) -> dict[int, MonthAllocation]:
    return {a.category_id: a for a in month.allocations.all()}


def total_expenses_cell(month: Month, suggest: bool) -> Cell:
    return Cell(
        display=money_display(month.total_expenses_effective),
        field=TOTAL_EXPENSES,
        value=amount_value(month.total_expenses),
        title="" if month.total_expenses is not None else "Порожньо: показано суму рядків витрат.",
        label="Total expenses",
        suggest=suggest,
    )


def salary_cell(month: Month) -> Cell:
    return Cell(
        display=money_display(month.salary),
        field=SALARY,
        value=month.salary_expression or amount_value(month.salary),
        title=month.salary_expression,
        formula=formula_display(month.salary_expression),
        label="Salary",
    )


def threshold_cell(month: Month) -> Cell:
    return Cell(
        display=money_display(month.salary_threshold),
        field=SALARY_THRESHOLD,
        value=amount_value(month.salary_threshold),
        label=THRESHOLD_LABEL,
    )


def expense_line_cell(line_type: LineType, own: list[MonthLine]) -> Cell:
    total = sum((line.amount for line in own), Decimal("0")) if own else None
    cell = Cell(
        display=money_display(total),
        title="; ".join(text for line in own for text in (line.amount_expression, line.note) if text),
        formula="; ".join(formula_display(line.amount_expression) for line in own if line.amount_expression),
        label=line_type.name,
    )
    if len(own) <= 1:
        cell.field = line_field(line_type.pk)
        cell.value = (own[0].amount_expression or amount_value(own[0].amount)) if own else ""
    else:
        cell.title = "Кілька рядків цього типу: редагуй на сторінці місяця."
    return cell


def actual_cell(category: AllocationCategory, allocation: MonthAllocation | None, suggest: bool) -> Cell:
    actual = allocation.actual if allocation else None
    expression = allocation.actual_expression if allocation else ""
    return Cell(
        display=money_display(actual),
        mark=allocation.mark if allocation else "",
        field=actual_field(category.pk),
        value=expression or amount_value(actual),
        title=" · ".join(text for text in (expression, allocation.mark_label if allocation else "") if text),
        formula=formula_display(expression),
        label=f"{category.name}: Як Є",
        suggest=suggest,
    )


def limit_formula(allocation: MonthAllocation) -> str:
    """Звідки взялася межа, задана відсотком, з урахуванням порога Salary місяця."""
    percent = f"{plain_number(allocation.percent)}%"
    month = allocation.month
    threshold = month.salary_threshold
    if threshold is None or allocation.category.kind == AllocationCategory.Kind.WITHDRAWAL:
        return f"{percent}: рахується автоматично."
    if month.salary < threshold:
        return f"{percent} від Salary {money_short(month.salary)}: поріг {money_short(threshold)} ще не досягнуто."
    text = f"{percent} від порога {money_short(threshold)}"
    if allocation.category.kind == AllocationCategory.Kind.SAVINGS_POOL and month.over_threshold:
        text += f" + {money_short(month.over_threshold)} понад поріг"
    return f"{text}."


def limit_cell(category: AllocationCategory, allocation: MonthAllocation | None) -> Cell:
    limit = allocation.limit_amount if allocation else None
    cell = Cell(display=money_display(limit), value=amount_value(limit), label=f"{category.name}: {limit_label(category)}")
    if allocation and allocation.percent is not None:
        cell.title = limit_formula(allocation)
    else:
        cell.field = limit_field(category.pk)
    return cell


def description_cell(category: AllocationCategory, allocation: MonthAllocation | None) -> Cell:
    description = allocation.note if allocation else ""
    return Cell(
        display=description,
        kind="text",
        field=description_field(category.pk),
        value=description,
        label=f"{category.name}: {DESCRIPTION}",
    )


# --- сторінка одного місяця ----------------------------------------------------
# Огляд у вигляді банківського застосунку: один місяць, підсумок угорі, категорії
# з прогресом «Як Є / Межа», списки доходів, накопичень і нотаток. Кожна сума
# редагується окремо у вікні (на телефоні шторка знизу) і зберігається одразу.

MONTH_NAMES = (
    "Січень", "Лютий", "Березень", "Квітень", "Травень", "Червень",
    "Липень", "Серпень", "Вересень", "Жовтень", "Листопад", "Грудень",
)  # fmt: skip
UAH_SIGN = "₴"


def month_name(month: Month) -> str:
    return MONTH_NAMES[month.period.month - 1]


def month_title(month: Month) -> str:
    return f"{month_name(month)} {month.period.year}"


def money_short(value: Decimal | None) -> str:
    """Сума для карток: без копійок, якщо їх немає (12 500), інакше 12 500.50."""
    text = money_display(value)
    return text.removesuffix(".00")


def category_progress(actual: Decimal | None, limit: Decimal | None) -> int | None:
    """Скільки відсотків межі вже є (0–100) для смужки; None, якщо порівнювати нема з чим."""
    if actual is None or limit is None:
        return None
    if limit <= 0:
        return 100 if actual > 0 else 0
    return max(0, min(100, int(actual * 100 / limit)))


def category_delta(category: AllocationCategory, actual: Decimal | None, limit: Decimal | None) -> str:
    """Підпис під смужкою: скільки лишилось або на скільки вийшли за межу чи ціль."""
    if actual is None or limit is None:
        return ""
    difference = calculations.money(actual - limit)
    if category.kind == AllocationCategory.Kind.SAVINGS_POOL:
        if difference > 0:
            return f"більше цілі на {money_short(difference)}"
        return "ціль досягнуто" if difference == 0 else f"до цілі {money_short(-difference)}"
    if difference > 0:
        return f"перевищено на {money_short(difference)}"
    return "рівно по межі" if difference == 0 else f"лишилось {money_short(-difference)}"


def edit_field(cell: Cell, label: str, **extra) -> dict:
    """Поле вікна редагування: ім'я поля форми, підпис, початкове значення."""
    return {"name": cell.field, "label": label, "value": cell.value, "kind": "amount", **extra}


def edit_json(title: str, fields: list[dict]) -> str:
    return json.dumps({"title": title, "fields": fields}, ensure_ascii=False)


@dataclass
class CategoryCard:
    category: AllocationCategory
    actual: Cell
    limit: Cell
    description: Cell | None
    progress: int | None
    delta: str
    actual_short: str = ""
    limit_short: str = ""
    edit: str = ""  # JSON для вікна редагування; порожнє, якщо місяць не редагується

    @property
    def name(self) -> str:
        return self.category.name

    @property
    def mark(self) -> str:
        return self.actual.mark

    @property
    def limit_label(self) -> str:
        return limit_label(self.category)

    @property
    def is_empty(self) -> bool:
        return not self.actual.display


@dataclass
class Metric:
    """Одна сума сторінки місяця (Salary, Total expenses, рядок витрат)."""

    label: str
    cell: Cell
    short: str  # сума для показу, без зайвих копійок
    hint: str = ""
    edit: str = ""
    progress: int | None = None  # смужка під сумою: скільки порога вже набрала Salary


@dataclass
class MonthPanel:
    month: Month
    editable: bool
    salary: Metric
    threshold: Metric | None  # None: закритий місяць без порога, показувати нічого
    total_expenses: Metric
    unallocated: str
    savings_total: str
    expense_lines: list[Metric]
    categories: list[CategoryCard]
    incomes: list[Cell]
    savings: Cell
    notes: Cell
    warnings: list[str]

    @property
    def title(self) -> str:
        return month_title(self.month)

    @property
    def entry_lists(self) -> list[Cell]:
        return [*self.incomes, self.savings, self.notes]


def savings_total(month: Month) -> str:
    """Накопичено за місяць, окремо за валютами: «8 000 ₴ · $300»."""
    totals: dict[str, Decimal] = {}
    for entry in month.savings_entries.all():
        if entry.amount is not None:
            totals[entry.currency] = totals.get(entry.currency, Decimal("0")) + entry.amount
    parts = []
    for currency in Currency.values:
        if currency not in totals:
            continue
        amount = money_short(totals[currency])
        if currency == Currency.UAH:
            parts.append(f"{amount} {UAH_SIGN}")
        else:
            parts.append(f"{PREFIX_SYMBOLS.get(currency, '')}{amount}{SUFFIX_SYMBOLS.get(currency, '')}")
    return " · ".join(parts)


def threshold_metric(month: Month) -> Metric:
    metric = Metric(THRESHOLD_SHORT_LABEL, threshold_cell(month), money_short(month.salary_threshold))
    threshold = month.salary_threshold
    if threshold is None:
        metric.hint = "не заданий: межі від усієї Salary"
        return metric
    metric.progress = category_progress(month.salary, threshold)
    if month.over_threshold:
        metric.hint = f"понад поріг {money_short(month.over_threshold)}"
        pool = month.savings_pool_allocation()
        if pool is not None and pool.percent is not None:
            metric.hint += " → у накопичення"
    elif month.salary == threshold:
        metric.hint = "поріг досягнуто"
    else:
        metric.hint = f"до порога {money_short(threshold - month.salary)}, межі від Salary"
    return metric


def month_panel(month: Month, *, editable: bool, suggest: bool = False) -> MonthPanel:
    """
    Сторінка одного місяця. month має бути з prefetch, як у months_queryset.
    editable: місяць відкритий і користувач може його змінювати.
    """
    editable = editable and not month.is_closed
    suggest = editable and suggest
    title = month_title(month)
    line_types, categories = table_columns([month])

    salary = Metric("Salary", salary_cell(month), money_short(month.salary))
    total = total_expenses_cell(month, suggest)
    total_expenses = Metric(
        "Total expenses",
        total,
        money_short(month.total_expenses_effective),
        hint="сума рядків витрат" if month.total_expenses is None else "",
    )
    mismatch = month.total_expenses_mismatch
    if mismatch:
        total_expenses.hint = f"відрізняється від рядків на {money_short(mismatch)}"

    lines = lines_by_type(month)
    expense_lines, incomes = [], []
    for line_type in line_types:
        own = lines.get(line_type.pk, [])
        if line_type.kind == LineType.Kind.INCOME:
            incomes.append(income_cell(line_type, own))
        else:
            cell = expense_line_cell(line_type, own)
            total_value = sum((line.amount for line in own), Decimal("0")) if own else None
            expense_lines.append(Metric(line_type.name, cell, money_short(total_value), hint="" if cell.field else cell.title))

    allocations = allocations_by_category(month)
    cards = []
    for category in categories:
        allocation = allocations.get(category.pk)
        actual = actual_cell(category, allocation, suggest)
        limit = limit_cell(category, allocation)
        description = description_cell(category, allocation) if category.has_description else None
        actual_value = allocation.actual if allocation else None
        limit_value = allocation.limit_amount if allocation else None
        cards.append(
            CategoryCard(
                category=category,
                actual=actual,
                limit=limit,
                description=description,
                progress=category_progress(actual_value, limit_value),
                delta=category_delta(category, actual_value, limit_value),
                actual_short=money_short(actual_value),
                limit_short=money_short(limit_value),
            )
        )

    panel = MonthPanel(
        month=month,
        editable=editable,
        salary=salary,
        threshold=threshold_metric(month) if editable or month.salary_threshold is not None else None,
        total_expenses=total_expenses,
        unallocated=money_short(month.unallocated),
        savings_total=savings_total(month),
        expense_lines=expense_lines,
        categories=cards,
        incomes=incomes,
        savings=savings_cell(month),
        notes=notes_cell(month),
        warnings=[month.percent_warning] if month.percent_warning else [],
    )
    if editable:
        add_edits(panel, title)
    return panel


def add_edits(panel: MonthPanel, title: str) -> None:
    """Дані вікон редагування для всього, що можна змінити на сторінці місяця."""
    panel.salary.edit = edit_json(f"Salary · {title}", [edit_field(panel.salary.cell, "Salary")])
    panel.threshold.edit = edit_json(
        f"{THRESHOLD_SHORT_LABEL} · {title}",
        [
            edit_field(
                panel.threshold.cell,
                THRESHOLD_LABEL,
                hint=(
                    "Заробити можна й більше: поріг лише не дає межам категорій рости разом із Salary. Усе понад поріг додається до цілі "
                    "накопичень. Порожнє поле вимикає поріг. Нові місяці беруть поріг попереднього."
                ),
            )
        ],
    )
    total = panel.total_expenses.cell
    panel.total_expenses.edit = edit_json(
        f"Total expenses · {title}",
        [
            edit_field(
                total,
                "Total expenses",
                suggest=total.suggest,
                suggest_label=total.label,
                hint="Порожнє поле означає суму рядків витрат.",
            )
        ],
    )
    for metric in panel.expense_lines:
        if metric.cell.field:
            metric.edit = edit_json(f"{metric.label} · {title}", [edit_field(metric.cell, metric.label)])
    for card in panel.categories:
        fields = [edit_field(card.actual, "Як Є", suggest=card.actual.suggest, suggest_label=card.actual.label)]
        if card.limit.field:
            fields.append(edit_field(card.limit, card.limit_label))
        else:
            limit = money_short(Decimal(card.limit.value)) if card.limit.value else "—"
            fields.append({"kind": "note", "label": card.limit_label, "value": f"{limit} · {card.limit.title}"})
        if card.description is not None:
            fields.append(
                edit_field(
                    card.description,
                    "На що зняли",
                    kind="text",
                    maxlength=DESCRIPTION_MAX_LENGTH,
                )
            )
        card.edit = edit_json(f"{card.name} · {title}", fields)


@dataclass
class MonthListItem:
    month: Month
    salary: str
    marks: list[str]
    selected: bool

    @property
    def name(self) -> str:
        return month_name(self.month)


def month_list(months: Iterable[Month], selected: Month | None) -> list[MonthListItem]:
    """Ліва колонка сторінки: місяці з Salary і кольорами категорій."""
    items = []
    for month in months:
        marks = [a.mark for a in month.allocations.all() if a.mark]
        items.append(
            MonthListItem(
                month=month,
                salary=money_short(month.salary),
                marks=marks,
                selected=selected is not None and month.pk == selected.pk,
            )
        )
    return items


def expense_suggestions(months: Iterable[Month], breakdowns: Mapping[datetime.date, object]) -> dict[str, dict]:
    """
    Дані для вікна підказки: витрати OwnExpenses кожного місяця за категоріями,
    ключ це pk місяця. breakdowns дає expenses.analytics.monthly_expenses.
    """

    def item(total) -> dict:
        return {"key": total.key, "name": total.name, "amount": plain_number(total.amount), "count": total.count}

    result = {}
    for month in months:
        breakdown = breakdowns.get(month.period)
        if breakdown is None:
            continue
        result[str(month.pk)] = {
            "label": str(month),
            "total": plain_number(breakdown.total),
            "groups": [
                {**item(group), "children": [item(child) for child in group.children]} for group in breakdown.groups
            ],
        }
    return result


def income_cell(line_type: LineType, lines: list[MonthLine]) -> Cell:
    entries = [
        Entry(
            key=str(line.pk),
            amount=money_display(line.amount),
            text=line.note,
            formula=formula_display(line.amount_expression),
            values={"amount": line.amount_expression or amount_value(line.amount), "note": line.note},
        )
        for line in lines
    ]
    total = sum((line.amount for line in lines), Decimal("0"))
    return Cell(
        kind="entries",
        field=line_field(line_type.pk),
        entry_type="income",
        label=line_type.name,
        entries=entries,
        total=money_display(total) if len(lines) > 1 else "",
    )


def savings_cell(month: Month) -> Cell:
    entries = []
    for entry in month.savings_entries.all():
        destination = entry.destination.name if entry.destination else ""
        text = " · ".join(part for part in (destination, entry.note) if part)
        if entry.amount is None:
            # Рядок з Excel, який не вдалося розібрати: показуємо як є.
            text = entry.raw_text or text
        entries.append(
            Entry(
                key=str(entry.pk),
                amount=savings_amount_display(entry),
                text=text,
                values={
                    "amount": amount_value(entry.amount),
                    "currency": entry.currency,
                    "destination": destination,
                    "note": entry.note if entry.amount is not None else (entry.raw_text or entry.note),
                },
            )
        )
    return Cell(kind="entries", field=SAVINGS, entry_type="savings", label="Savings", entries=entries)


def notes_cell(month: Month) -> Cell:
    entries = [Entry(key=str(index), text=line, values={"text": line}) for index, line in enumerate(note_lines(month))]
    return Cell(kind="entries", field=NOTES, entry_type="notes", label="Notes", entries=entries)


def entries_cell(month: Month, kind: str) -> Cell:
    """Комірка-список одного місяця; month має бути з prefetch, як у months_queryset."""
    if kind == SAVINGS:
        return savings_cell(month)
    if kind == NOTES:
        return notes_cell(month)
    line_type = income_type(kind)
    return income_cell(line_type, [line for line in month.lines.all() if line.line_type_id == line_type.pk])


# --- збереження рядка ------------------------------------------------------


class OverviewError(ValueError):
    def __init__(self, messages: list[str]):
        super().__init__("; ".join(messages))
        self.messages = messages


@transaction.atomic
def save_month(month: Month, data: Mapping[str, str]) -> list[str]:
    """
    Зберігає рядок огляду. Оброблюються лише поля, що прийшли у формі.
    Помилка в будь-якому полі скасовує все збереження. Повертає зміни
    «поле: було → стало» для історії місяця.
    """
    month.ensure_open()
    errors: list[str] = []
    changes: list[str] = []

    def record_change(label: str, old: tuple[Decimal | None, str], new: tuple[Decimal | None, str]) -> None:
        if old != new:
            changes.append(f"{label}: {shown(*old)} → {shown(*new)}")

    def amount(name: str, label: str) -> tuple[Decimal | None, str]:
        try:
            value, expression = parse_amount(data[name])
        except ExpressionError as error:
            errors.append(f"{label}: {error}")
            return None, ""
        return (calculations.money(value) if value is not None else None), expression

    if SALARY in data:
        salary, expression = amount(SALARY, "Salary")
        salary = salary if salary is not None else Decimal("0")
        record_change("Salary", (month.salary, month.salary_expression), (salary, expression))
        month.salary, month.salary_expression = salary, expression
    if SALARY_THRESHOLD in data:
        threshold, _ = amount(SALARY_THRESHOLD, THRESHOLD_LABEL)
        if threshold is not None and threshold <= 0:
            errors.append(f"{THRESHOLD_LABEL}: має бути більший за нуль. Щоб вимкнути поріг, лишіть поле порожнім.")
        record_change(THRESHOLD_LABEL, (month.salary_threshold, ""), (threshold, ""))
        month.salary_threshold = threshold
    if TOTAL_EXPENSES in data:
        total_expenses, _ = amount(TOTAL_EXPENSES, "Total expenses")
        record_change("Total expenses", (month.total_expenses, ""), (total_expenses, ""))
        month.total_expenses = total_expenses

    line_values = {}
    lines: dict[int, list[MonthLine]] = {}
    for line in month.lines.select_related("line_type"):
        lines.setdefault(line.line_type_id, []).append(line)
    line_types = {lt.pk: lt for lt in table_columns([month])[0]}
    for pk, line_type in line_types.items():
        name = line_field(pk)
        # Доходи редагуються записами (change_entry), а не полем рядка.
        if name in data and len(lines.get(pk, [])) <= 1 and line_type.kind == LineType.Kind.EXPENSE:
            line_values[pk] = amount(name, line_type.name)

    allocation_values = {}
    allocations = {a.category_id: a for a in month.allocations.select_related("category")}
    for category in table_columns([month])[1]:
        actual_name, limit_name = actual_field(category.pk), limit_field(category.pk)
        allocation = allocations.get(category.pk)
        values = {}
        if actual_name in data:
            values["actual"], values["actual_expression"] = amount(actual_name, f"{category.name}: Як Є")
        if limit_name in data and (allocation is None or allocation.percent is None):
            values["limit_amount"] = amount(limit_name, f"{category.name}: ліміт")[0]
        description_name = description_field(category.pk)
        if description_name in data and category.has_description:
            values["note"] = description_text(data[description_name])
            if len(values["note"]) > DESCRIPTION_MAX_LENGTH:
                errors.append(f"{category.name}: опис довший за {DESCRIPTION_MAX_LENGTH} символів.")
        if values:
            allocation_values[category] = values

    if errors:
        raise OverviewError(errors)

    month.full_clean(exclude=["period"])
    month.save()

    for pk, (value, expression) in line_values.items():
        own = lines.get(pk, [])
        old = (own[0].amount, own[0].amount_expression) if own else (None, "")
        new = (value or Decimal("0"), expression) if own or value is not None else (None, "")
        record_change(line_types[pk].name, old, new)
        if own:
            own[0].amount = value or Decimal("0")
            own[0].amount_expression = expression
            own[0].save(update_fields=["amount", "amount_expression"])
        elif value is not None:
            MonthLine.objects.create(month=month, line_type=line_types[pk], amount=value, amount_expression=expression)

    for category, values in allocation_values.items():
        allocation = allocations.get(category.pk)
        if "actual" in values:
            old = (allocation.actual, allocation.actual_expression) if allocation else (None, "")
            record_change(f"{category.name}: Як Є", old, (values["actual"], values["actual_expression"]))
        if "limit_amount" in values:
            old = (allocation.limit_amount if allocation else None, "")
            record_change(f"{category.name}: {limit_label(category)}", old, (values["limit_amount"], ""))
        if "note" in values:
            old_note = allocation.note if allocation else ""
            if old_note != values["note"]:
                changes.append(f"{category.name}: {DESCRIPTION}: «{old_note or 'порожньо'}» → «{values['note'] or 'порожньо'}»")
        if allocation is None:
            if all(value in (None, "") for value in values.values()):
                continue
            MonthAllocation.objects.create(month=month, category=category, **values)
            continue
        changed = [name for name, value in values.items() if getattr(allocation, name) != value]
        for name in changed:
            setattr(allocation, name, values[name])
        if changed:
            allocation.save(update_fields=changed)

    services.recalculate_with_following(month)
    return changes


def description_text(text: str) -> str:
    """Опис як його ввели, але без зайвих пробілів і порожніх рядків."""
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


# --- записи в комірках-списках ----------------------------------------------

ADD, EDIT, DELETE = "add", "edit", "delete"
NOTE_MAX_LENGTH = 255
LINE_PREFIX = line_field(0).removesuffix("0")


def income_type(kind: str) -> LineType:
    """Тип доходу за ім'ям поля («line-7»); OverviewError, якщо це не дохід."""
    pk = kind.removeprefix(LINE_PREFIX)
    line_type = LineType.objects.filter(pk=pk, kind=LineType.Kind.INCOME).first() if pk.isdigit() else None
    if line_type is None:
        raise OverviewError(["Невідомий стовпець."])
    return line_type


@transaction.atomic
def change_entry(month: Month, kind: str, action: str, data: Mapping[str, str]) -> str:
    """
    Додає (add), змінює (edit) чи видаляє (delete) один запис у стовпці
    доходу, Savings або Notes. data["entry"] вказує запис для edit і delete.
    Повертає опис зміни для історії місяця; порожньо, якщо нічого не змінилось.
    """
    month.ensure_open()
    if action not in (ADD, EDIT, DELETE):
        raise OverviewError(["Невідома дія."])
    if kind == SAVINGS:
        label = "Savings"
        old, new = _change_savings(month, action, data)
    elif kind == NOTES:
        label = "Notes"
        old, new = _change_note(month, action, data)
    else:
        line_type = income_type(kind)
        label = line_type.name
        old, new = _change_income(month, line_type, action, data)
    if old == new:
        return ""
    if action == ADD:
        return f"{label}: додано «{new}»"
    if action == DELETE:
        return f"{label}: видалено «{old}»"
    return f"{label}: «{old}» → «{new}»"


def _summary(*parts: str) -> str:
    return " · ".join(part for part in parts if part)


def _stale() -> OverviewError:
    return OverviewError(["Запис не знайдено: можливо, його вже змінили. Оновіть сторінку."])


def _required_amount(text: str) -> tuple[Decimal, str]:
    try:
        value, expression = parse_amount(text)
    except ExpressionError as error:
        raise OverviewError([f"Сума: {error}"]) from error
    if value is None:
        raise OverviewError(["Вкажіть суму."])
    return calculations.money(value), expression


def _note(data: Mapping[str, str]) -> str:
    note = " ".join(data.get("note", "").split())
    if len(note) > NOTE_MAX_LENGTH:
        raise OverviewError([f"Примітка довша за {NOTE_MAX_LENGTH} символів."])
    return note


def _income_text(line: MonthLine) -> str:
    return _summary(shown(line.amount, line.amount_expression), line.note)


def _change_income(month: Month, line_type: LineType, action: str, data: Mapping[str, str]) -> tuple[str, str]:
    line = None
    if action != ADD:
        key = data.get("entry", "")
        line = month.lines.filter(line_type=line_type, pk=key).first() if key.isdigit() else None
        if line is None:
            raise _stale()
    old = _income_text(line) if line else ""
    if action == DELETE:
        line.delete()
        return old, ""
    amount, expression = _required_amount(data.get("amount", ""))
    note = _note(data)
    line = line or MonthLine(month=month, line_type=line_type)
    line.amount, line.amount_expression, line.note = amount, expression, note
    line.save()
    return old, _income_text(line)


def _savings_text(entry: SavingsEntry) -> str:
    if entry.amount is None:
        return entry.raw_text or entry.note
    return _summary(savings_amount_display(entry), entry.destination.name if entry.destination else "", entry.note)


def _change_savings(month: Month, action: str, data: Mapping[str, str]) -> tuple[str, str]:
    entry = None
    if action != ADD:
        key = data.get("entry", "")
        entry = month.savings_entries.filter(pk=key).first() if key.isdigit() else None
        if entry is None:
            raise _stale()
    old = _savings_text(entry) if entry else ""
    if action == DELETE:
        entry.delete()
        return old, ""
    amount, _ = _required_amount(data.get("amount", ""))
    currency = data.get("currency") or Currency.UAH
    if currency not in Currency.values:
        raise OverviewError(["Невідома валюта."])
    note = _note(data)
    destination = _destination(" ".join(data.get("destination", "").split()))
    entry = entry or SavingsEntry(month=month)
    entry.amount, entry.currency, entry.destination, entry.note = amount, currency, destination, note
    # Запис тепер структурований: рядок з Excel йому більше не відповідає.
    entry.raw_text = ""
    entry.save()
    return old, _savings_text(entry)


def _destination(name: str) -> SavingsDestination | None:
    """Призначення за назвою без урахування регістру; нова назва стає новим призначенням."""
    if not name:
        return None
    if len(name) > 100:
        raise OverviewError(["Призначення довше за 100 символів."])
    # Порівняння в Python: iexact у SQLite не знає регістру кирилиці.
    existing = next((d for d in SavingsDestination.objects.all() if d.name.casefold() == name.casefold()), None)
    return existing or SavingsDestination.objects.create(name=name)


def _change_note(month: Month, action: str, data: Mapping[str, str]) -> tuple[str, str]:
    lines = note_lines(month)
    index = -1
    if action != ADD:
        key = data.get("entry", "")
        index = int(key) if key.isdigit() else -1
        # Нотатки адресуються номером рядка, тож перевіряємо, що рядок той самий.
        if not 0 <= index < len(lines) or lines[index] != data.get("original", "").strip():
            raise _stale()
    old = lines[index] if action != ADD else ""
    new = ""
    if action == DELETE:
        del lines[index]
    else:
        new = " ".join(data.get("text", "").split())
        if not new:
            raise OverviewError(["Нотатка порожня."])
        if action == ADD:
            lines.append(new)
        else:
            lines[index] = new
    month.notes = "\n".join(lines)
    month.save(update_fields=["notes", "updated_at"])
    return old, new
