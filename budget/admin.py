from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.db.models import Prefetch
from django.http import HttpRequest, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action, display
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm
from unfold.widgets import BASE_INPUT_CLASSES, UnfoldAdminTextareaWidget

from budget import exports, overview, services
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
from expenses import analytics


OVERVIEW_ALL_YEARS = "all"


def fmt(value: Decimal | None) -> str:
    """Сума з пробілом між тисячами, як в Excel: 12 500.00."""
    if value is None:
        return "—"
    return f"{value:,.2f}".replace(",", " ")


# --- Доступ ---------------------------------------------------------------

admin.site.unregister(User)
admin.site.unregister(Group)


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    pass


# --- Довідники --------------------------------------------------------------


@admin.register(AllocationCategory)
class AllocationCategoryAdmin(ModelAdmin):
    list_display = ["name", "kind", "default_percent", "sort_order", "is_active"]
    list_editable = ["default_percent", "sort_order", "is_active"]
    list_filter = ["kind", "is_active"]


@admin.register(LineType)
class LineTypeAdmin(ModelAdmin):
    list_display = ["name", "kind", "sort_order", "is_active"]
    list_editable = ["sort_order", "is_active"]
    list_filter = ["kind", "is_active"]


@admin.register(SavingsDestination)
class SavingsDestinationAdmin(ModelAdmin):
    list_display = ["name", "is_active"]
    list_editable = ["is_active"]
    search_fields = ["name"]


# --- Місяць -----------------------------------------------------------------


MARK_LABELS = {"Золотий": "warning", "Зелений": "success", "Червоний": "danger"}


class WholeNumberStepMixin:
    """
    Числові поля змінюються стрілками й коліщатком на 1, а не на 0.01, як Django ставить
    для DecimalField з двома знаками. step="any", а не "1": тоді копійки (12.50) лишаються
    допустимими й браузер не підсвічує їх як помилку.
    """

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if isinstance(db_field, models.DecimalField) and formfield is not None:
            formfield.widget.attrs["step"] = "any"
        return formfield


class ClosedMonthInlineMixin:
    """Інлайни закритого місяця лише для читання."""

    def _editable(self, obj: Month | None) -> bool:
        return obj is None or not obj.is_closed

    def has_add_permission(self, request, obj=None):
        return self._editable(obj) and super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return self._editable(obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._editable(obj) and super().has_delete_permission(request, obj)


class MonthAllocationInline(WholeNumberStepMixin, ClosedMonthInlineMixin, TabularInline):
    model = MonthAllocation
    extra = 0
    fields = ["category", "percent", "limit_amount", "actual", "difference_display", "mark_display", "note"]
    readonly_fields = ["difference_display", "mark_display"]
    tab = True

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # Опис у рядку таблиці: невисокий, розтягується за потреби.
        if db_field.name == "note":
            kwargs["widget"] = UnfoldAdminTextareaWidget(attrs={"rows": 2})
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @display(description="Залишок")
    def difference_display(self, obj: MonthAllocation) -> str:
        return fmt(obj.difference)

    @display(description="Позначка", label=MARK_LABELS)
    def mark_display(self, obj: MonthAllocation) -> str:
        return obj.mark_label


class MonthLineInline(WholeNumberStepMixin, ClosedMonthInlineMixin, TabularInline):
    model = MonthLine
    extra = 0
    fields = ["line_type", "amount", "note"]
    tab = True


class SavingsEntryInline(WholeNumberStepMixin, ClosedMonthInlineMixin, TabularInline):
    model = SavingsEntry
    extra = 0
    fields = ["amount", "currency", "destination", "note", "raw_text"]
    tab = True


class YearListFilter(admin.SimpleListFilter):
    title = "рік"
    parameter_name = "year"

    def lookups(self, request, model_admin):
        years = Month.objects.dates("period", "year", order="DESC")
        return [(str(year.year), str(year.year)) for year in years]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(period__year=self.value())
        return queryset


STATUS_LABELS = {"Відкритий": "info", "Закритий": "success"}
@admin.register(Month)
class MonthAdmin(WholeNumberStepMixin, ModelAdmin):
    inlines = [MonthAllocationInline, MonthLineInline, SavingsEntryInline]
    list_display = [
        "period_display",
        "salary_display",
        "total_expenses_display",
        "unallocated_display",
        "status_display",
        "mark_display",
    ]
    list_display_links = ["period_display"]
    list_filter = [YearListFilter, "status", "mark"]
    actions = ["close_selected", "reopen_selected", "export_selected_csv"]
    actions_list = ["create_next_month", "open_overview", "export_all_csv"]
    actions_detail = ["close_month", "reopen_month"]
    summary_fields = [
        "status",
        "allocated_display",
        "unallocated_display",
        "percent_total_display",
        "withdrawal_display",
        "expense_lines_display",
        "total_expenses_mismatch_display",
        "income_lines_display",
    ]
    fieldsets = [
        ("Місяць", {"fields": ["period", "salary", "salary_expression", "salary_threshold", "total_expenses", "mark", "notes"]}),
        ("Підсумки", {"fields": summary_fields}),
    ]
    warn_unsaved_form = True

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .prefetch_related(
                Prefetch("allocations", queryset=MonthAllocation.objects.select_related("category")),
                Prefetch("lines", queryset=MonthLine.objects.select_related("line_type")),
            )
        )

    def get_readonly_fields(self, request, obj=None):
        readonly = list(self.summary_fields)
        if obj is not None and obj.is_closed:
            readonly += ["period", "salary", "salary_expression", "salary_threshold", "total_expenses"]
        return readonly

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            # Підсумки для нового місяця з'являться після збереження.
            return self.fieldsets[:1]
        return self.fieldsets

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.is_closed:
            return False
        return super().has_delete_permission(request, obj)

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        initial.setdefault("period", services.next_period())
        initial.setdefault("salary_threshold", services.inherited_threshold(services.next_period()))
        return initial

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        month = form.instance
        if not change:
            services.add_blank_rows(month)
        services.recalculate_with_following(month)
        self.message_month_checks(request, month)

    @staticmethod
    def month_checks(month: Month) -> list[tuple[int, str]]:
        """Попередження про місяць: (рівень повідомлення, текст)."""
        checks = []
        if month.percent_warning:
            checks.append((messages.WARNING, f"{month}: {month.percent_warning} Нерозподілено {fmt(month.unallocated)}."))
        mismatch = month.total_expenses_mismatch
        if mismatch:
            checks.append(
                (messages.INFO, f"{month}: Total expenses відрізняється від суми рядків витрат на {fmt(mismatch)}.")
            )
        return checks

    def message_month_checks(self, request: HttpRequest, month: Month) -> None:
        for level, text in self.month_checks(month):
            messages.add_message(request, level, text)

    # --- колонки й підсумки ----------------------------------------------

    @display(description="Місяць", ordering="period")
    def period_display(self, obj: Month) -> str:
        return str(obj)

    @display(description="Salary", ordering="salary")
    def salary_display(self, obj: Month) -> str:
        return fmt(obj.salary)

    @display(description="Total expenses")
    def total_expenses_display(self, obj: Month) -> str:
        return fmt(obj.total_expenses_effective)

    @display(description="Нерозподілено")
    def unallocated_display(self, obj: Month) -> str:
        return fmt(obj.unallocated)

    @display(description="Статус", ordering="status", label=STATUS_LABELS)
    def status_display(self, obj: Month) -> str:
        return obj.get_status_display()

    @display(description="Позначка", ordering="mark", label=MARK_LABELS)
    def mark_display(self, obj: Month) -> str:
        return obj.get_mark_display() if obj.mark else ""

    @display(description="Виділено")
    def allocated_display(self, obj: Month) -> str:
        return fmt(obj.allocated_total)

    @display(description="Сума відсотків")
    def percent_total_display(self, obj: Month) -> str:
        total = obj.percent_total
        if total is None:
            return "ліміти задані сумами"
        return f"{total}%" + (" ⚠ має бути 100%" if obj.percent_warning else "")

    @display(description="Знято з накопичень")
    def withdrawal_display(self, obj: Month) -> str:
        allocation = obj.withdrawal_allocation()
        if allocation is None:
            return "—"
        previous = obj.previous()
        base = obj.withdrawal_base()
        if allocation.percent is not None and base is not None:
            return f"{fmt(allocation.limit_amount)} ({allocation.percent}% від {fmt(base)} за {previous})"
        return fmt(allocation.limit_amount)

    @display(description="Сума рядків витрат")
    def expense_lines_display(self, obj: Month) -> str:
        return fmt(obj.expense_lines_total)

    @display(description="Розбіжність Total expenses")
    def total_expenses_mismatch_display(self, obj: Month) -> str:
        return fmt(obj.total_expenses_mismatch) if obj.total_expenses_mismatch else "немає"

    @display(description="Сума додаткових доходів")
    def income_lines_display(self, obj: Month) -> str:
        return fmt(obj.income_lines_total)

    # --- дії ----------------------------------------------------------------

    def _change_url(self, month: Month) -> str:
        return reverse("admin:budget_month_change", args=[month.pk])

    @action(description="Створити наступний місяць", icon="add_circle", url_path="create-next")
    def create_next_month(self, request: HttpRequest):
        month = services.create_next_month()
        messages.success(request, f"Створено місяць {month}. Розподіл скопійовано з попереднього.")
        return HttpResponseRedirect(self._change_url(month))

    @action(description="Огляд", icon="table_chart", url_path="go-overview")
    def open_overview(self, request: HttpRequest):
        return HttpResponseRedirect(reverse("admin:budget_month_overview"))

    @action(description="Експорт у CSV", icon="download", url_path="export-csv")
    def export_all_csv(self, request: HttpRequest):
        return exports.months_csv()

    def _has_status_permission(self, request: HttpRequest, object_id, status: str) -> bool:
        if not self.has_change_permission(request):
            return False
        if object_id is None:
            return True
        # Нечисловий id (наприклад «overview/39/change/») не місяць, а не помилка сервера.
        if not str(object_id).isdigit():
            return False
        return Month.objects.filter(pk=object_id, status=status).exists()

    def has_close_permission(self, request: HttpRequest, object_id=None) -> bool:
        return self._has_status_permission(request, object_id, Month.Status.OPEN)

    def has_reopen_permission(self, request: HttpRequest, object_id=None) -> bool:
        return self._has_status_permission(request, object_id, Month.Status.CLOSED)

    @action(description="Закрити місяць", icon="lock", url_path="close", permissions=["close"])
    def close_month(self, request: HttpRequest, object_id):
        month = Month.objects.get(pk=object_id)
        services.close_month(month)
        messages.success(request, f"Місяць {month} закрито, суми зафіксовано.")
        return HttpResponseRedirect(self._change_url(month))

    @action(description="Відкрити місяць", icon="lock_open", url_path="reopen", permissions=["reopen"])
    def reopen_month(self, request: HttpRequest, object_id):
        month = Month.objects.get(pk=object_id)
        services.reopen_month(month)
        messages.success(request, f"Місяць {month} знову відкритий.")
        return HttpResponseRedirect(self._change_url(month))

    @admin.action(description="Закрити вибрані місяці")
    def close_selected(self, request, queryset):
        for month in queryset.order_by("period"):
            services.close_month(month)
        messages.success(request, f"Закрито місяців: {queryset.count()}.")

    @admin.action(description="Відкрити вибрані місяці")
    def reopen_selected(self, request, queryset):
        for month in queryset.order_by("period"):
            services.reopen_month(month)
        messages.success(request, f"Відкрито місяців: {queryset.count()}.")

    @admin.action(description="Експорт вибраних у CSV")
    def export_selected_csv(self, request, queryset):
        return exports.months_csv(queryset)

    # --- огляд (B-10) -----------------------------------------------------

    def get_urls(self):
        urls = [
            path(
                "overview/",
                self.admin_site.admin_view(self.overview_view),
                name="budget_month_overview",
            ),
            path(
                "overview/table/",
                self.admin_site.admin_view(self.overview_table_view),
                name="budget_month_overview_table",
            ),
            path(
                "overview/<int:object_id>/field/",
                self.admin_site.admin_view(self.overview_field_view),
                name="budget_month_overview_field",
            ),
            path(
                "overview/<int:object_id>/save/",
                self.admin_site.admin_view(self.overview_save_view),
                name="budget_month_overview_save",
            ),
            path(
                "overview/<int:object_id>/entries/<str:kind>/",
                self.admin_site.admin_view(self.overview_entry_view),
                name="budget_month_overview_entry",
            ),
        ]
        return urls + super().get_urls()

    def overview_context(self, request: HttpRequest) -> dict:
        """Спільне для сторінки місяця й таблиці року."""
        return {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            # Поточний рік є серед кнопок, навіть поки в ньому немає жодного місяця.
            "years": sorted(
                {d.year for d in Month.objects.dates("period", "year")} | {timezone.localdate().year}, reverse=True
            ),
            "input_classes": " ".join(BASE_INPUT_CLASSES),
            "can_change": self.has_change_permission(request),
            "currencies": Currency.values,
            "destinations": SavingsDestination.objects.filter(is_active=True).values_list("name", flat=True),
        }

    def overview_view(self, request: HttpRequest):
        """
        Огляд у вигляді банківського застосунку: один місяць. На ПК зліва місяці
        року, на телефоні місяці гортаються стрілками чи свайпом.
        """
        today = timezone.localdate()
        month_id = request.GET.get("month", "")
        year_param = request.GET.get("year", "")
        if month_id.isdigit():
            selected = get_object_or_404(Month, pk=month_id)
        else:
            candidates = Month.objects.order_by("-period")
            if year_param.isdigit():
                candidates = candidates.filter(period__year=int(year_param))
            # Поточний місяць, інакше найновіший відкритий, інакше найновіший.
            selected = (
                candidates.filter(period=today.replace(day=1)).first()
                or candidates.filter(status=Month.Status.OPEN).first()
                or candidates.first()
            )
        if selected is not None:
            year = selected.period.year
        else:
            year = int(year_param) if year_param.isdigit() else today.year

        months = list(exports.months_queryset(Month.objects.filter(period__year=year)))
        context = {**self.overview_context(request), "title": "Огляд", "selected_year": str(year)}
        context["month_list"] = overview.month_list(months, selected)
        if selected is not None:
            selected = next(month for month in months if month.pk == selected.pk)
            context.update(self.overview_panel_context(request, selected))
            context["older"] = selected.previous()
            context["newer"] = selected.following()
        return TemplateResponse(request, "admin/budget/month/overview.html", context)

    def overview_panel_context(self, request: HttpRequest, month: Month) -> dict:
        """Панель місяця; month має бути з prefetch, як у months_queryset."""
        editable = self.has_change_permission(request, month) and not month.is_closed
        # Підказки з OwnExpenses лише там, де суму можна вписати: відкритий місяць.
        breakdowns = analytics.monthly_expenses([month.period]) if editable else {}
        return {
            "panel": overview.month_panel(month, editable=editable, suggest=month.period in breakdowns),
            "expense_suggestions": overview.expense_suggestions([month], breakdowns),
        }

    def overview_panel_payload(self, request: HttpRequest, month: Month) -> dict:
        """Відповідь на зміну з панелі: нова панель, рядок місяця в списку й попередження."""
        month = exports.months_queryset(Month.objects.filter(pk=month.pk)).get()
        context = self.overview_panel_context(request, month)
        item = overview.month_list([month], month)[0]
        return {
            "panel": render_to_string("admin/budget/month/overview_panel.html", context, request=request),
            "item": render_to_string("admin/budget/month/overview_month_item.html", {"item": item}, request=request),
            "messages": [text for _, text in self.month_checks(month)],
        }

    def overview_field_view(self, request: HttpRequest, object_id: int):
        """Зберігає суми одного вікна панелі (Salary, Як Є й межу категорії тощо) і повертає нову панель."""
        month = get_object_or_404(Month, pk=object_id)
        if request.method != "POST" or not self.has_change_permission(request, month):
            raise PermissionDenied
        try:
            changes = overview.save_month(month, request.POST)
        except (overview.OverviewError, ValidationError) as error:
            return JsonResponse({"errors": error.messages}, status=400)
        self.log_overview_change(request, month, "; ".join(changes))
        return JsonResponse(self.overview_panel_payload(request, month))

    def overview_table_view(self, request: HttpRequest):
        queryset = Month.objects.all()
        # Без параметра показуємо поточний рік; «Усі роки» це ?year=all.
        year = request.GET.get("year") or str(timezone.localdate().year)
        if year.isdigit():
            queryset = queryset.filter(period__year=int(year))
        else:
            year = OVERVIEW_ALL_YEARS
        months = list(exports.months_queryset(queryset))
        can_change = self.has_change_permission(request)
        # Підказки з OwnExpenses лише там, де суму можна вписати: відкриті місяці.
        breakdowns = analytics.monthly_expenses([m.period for m in months if not m.is_closed]) if can_change else {}
        table = overview.Overview(months, suggest_periods=breakdowns)
        context = {
            **self.overview_context(request),
            "title": "Таблиця місяців",
            "selected_year": year,
            "table": table,
            "expense_suggestions": overview.expense_suggestions(months, breakdowns),
        }
        return TemplateResponse(request, "admin/budget/month/overview_table.html", context)

    def overview_save_view(self, request: HttpRequest, object_id: int):
        month = get_object_or_404(Month, pk=object_id)
        if request.method != "POST" or not self.has_change_permission(request, month):
            raise PermissionDenied
        try:
            changes = overview.save_month(month, request.POST)
        except overview.OverviewError as error:
            for message in error.messages:
                messages.error(request, f"{month}: {message}")
        except ValidationError as error:
            for message in error.messages:
                messages.error(request, f"{month}: {message}")
        else:
            self.log_overview_change(request, month, "; ".join(changes))
            month.refresh_from_db()
            messages.success(request, f"{month}: збережено.")
            self.message_month_checks(request, month)

        url = reverse("admin:budget_month_overview_table")
        year = request.POST.get("year", "")
        if year.isdigit() or year == OVERVIEW_ALL_YEARS:
            url += f"?year={year}"
        return HttpResponseRedirect(f"{url}#month-{month.pk}")

    def log_overview_change(self, request: HttpRequest, month: Month, change: str) -> None:
        """Запис в історії місяця (/history/) про зміну з огляду, зі старим і новим значенням."""
        if change:
            # Префікс ще й не дає Django прочитати повідомлення, що почалось з «[», як JSON.
            self.log_change(request, month, f"Огляд: {change}")

    def overview_entry_view(self, request: HttpRequest, object_id: int, kind: str):
        """
        Додає, змінює чи видаляє запис у стовпці-списку огляду (доходи, Savings,
        Notes). Відповідає JSON з новим вмістом комірки таблиці, щоб не втратити
        незбережені зміни в інших полях рядка; з layout=panel — новою панеллю місяця.
        """
        month = get_object_or_404(Month, pk=object_id)
        if request.method != "POST" or not self.has_change_permission(request, month):
            raise PermissionDenied
        try:
            change = overview.change_entry(month, kind, request.POST.get("action", ""), request.POST)
        except (overview.OverviewError, ValidationError) as error:
            return JsonResponse({"errors": error.messages}, status=400)
        self.log_overview_change(request, month, change)
        if request.POST.get("layout") == "panel":
            return JsonResponse(self.overview_panel_payload(request, month))
        month = exports.months_queryset(Month.objects.filter(pk=month.pk)).get()
        cell = overview.entries_cell(month, kind)
        html = render_to_string(
            "admin/budget/month/overview_entries.html", {"cell": cell, "editable": True}, request=request
        )
        return JsonResponse({"html": html})


# --- Записи накопичень ------------------------------------------------------


class SavingsEntryForm(forms.ModelForm):
    class Meta:
        model = SavingsEntry
        fields = "__all__"

    def clean_month(self):
        month = self.cleaned_data["month"]
        if month.is_closed:
            raise forms.ValidationError("Місяць закритий: спершу відкрийте його.")
        return month


@admin.register(SavingsEntry)
class SavingsEntryAdmin(WholeNumberStepMixin, ModelAdmin):
    form = SavingsEntryForm
    list_display = ["month", "amount", "currency", "destination", "note", "raw_text"]
    list_filter = ["currency", "destination", ("month__period", admin.DateFieldListFilter)]
    list_select_related = ["month", "destination"]
    search_fields = ["raw_text", "note", "destination__name"]
    actions = ["export_selected_csv"]
    actions_list = ["export_all_csv"]

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.month.is_closed:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.month.is_closed:
            return False
        return super().has_delete_permission(request, obj)

    @action(description="Експорт у CSV", icon="download", url_path="export-csv")
    def export_all_csv(self, request: HttpRequest):
        return exports.savings_csv(SavingsEntry.objects.all())

    @admin.action(description="Експорт вибраних у CSV")
    def export_selected_csv(self, request, queryset):
        return exports.savings_csv(queryset)
