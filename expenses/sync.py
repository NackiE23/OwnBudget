"""
Прийом даних з OwnExpenses (лише телефон → сервер).

Протокол описано в README («Синхронізація з OwnExpenses»). Коротко:
- Відправка має batch_id: повтор тієї самої відправки нічого не змінює вдруге
  й отримує збережений результат.
- Категорії приходять повним списком щоразу (їх небагато): чого в списку
  немає, те видалено на телефоні.
- Операції приходять лише змінені з минулої відправки, видалені окремим
  списком (tombstone). Запис упізнається за UUID; з двох версій перемагає та,
  що новіша за часом зміни на телефоні, тож запізніла копія не перезапише
  свіжу й не воскресить видалену.
- Витрата, що вперше приходить із зірочкою (нова або змінена з «без зірочки»),
  додає в Notes свого місяця рядок «-<сума> <опис>». Нотатка ні до чого не
  прив'язана: подальші зміни витрати її не чіпають.
"""

import datetime
import logging
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from budget import services
from budget.models import Month
from expenses.models import Category, Device, Operation, OperationType, SyncBatch

logger = logging.getLogger(__name__)

# Журнал синхронізацій тримаємо лише за останній час: лічильники старших відправок нікому не потрібні.
BATCH_RETENTION = datetime.timedelta(days=90)


class SyncConflict(ValueError):
    """Дані не можна прийняти: наприклад, UUID уже належить іншому пристрою."""


@dataclass
class Counts:
    created: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    stale: int = 0  # прийшла старша версія, ніж уже є на сервері

    def as_dict(self) -> dict[str, int]:
        return dict(self.__dict__)


@dataclass
class SyncResult:
    categories: Counts = field(default_factory=Counts)
    operations: Counts = field(default_factory=Counts)

    def as_dict(self) -> dict:
        return {"categories": self.categories.as_dict(), "operations": self.operations.as_dict()}


def from_millis(value: int) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(value / 1000, tz=datetime.timezone.utc)


def apply_batch(device: Device, data: dict) -> dict:
    """
    Застосовує перевірену відправку (див. SyncRequestSerializer). Усе або
    нічого: помилка скасовує всю відправку. Повертає лічильники й прапорець
    duplicate для повтору вже прийнятої відправки.
    """
    try:
        with transaction.atomic():
            previous = SyncBatch.objects.filter(device=device, batch_id=data["batch_id"]).first()
            if previous:
                return {"batch_id": str(previous.batch_id), "duplicate": True, **previous.result}

            result = SyncResult()
            categories = _sync_categories(device, data["categories"], result.categories)
            starred = _sync_operations(device, data["operations"], categories, result.operations)
            _delete_operations(device, data["deleted_operations"], result.operations)
            _add_month_notes(device, starred)

            now = timezone.now()
            SyncBatch.objects.create(
                device=device, batch_id=data["batch_id"], app_version=data["app_version"], result=result.as_dict()
            )
            device.last_sync_at = now
            device.app_version = data["app_version"]
            device.save(update_fields=["last_sync_at", "app_version"])
            SyncBatch.objects.filter(device=device, received_at__lt=now - BATCH_RETENTION).delete()
    except IntegrityError:
        # Та сама відправка паралельно: перша вже записала batch, віддаємо її результат.
        previous = SyncBatch.objects.filter(device=device, batch_id=data["batch_id"]).first()
        if previous is None:
            raise
        return {"batch_id": str(previous.batch_id), "duplicate": True, **previous.result}
    return {"batch_id": str(data["batch_id"]), "duplicate": False, **result.as_dict()}


def _foreign(model, uuids: set[uuid.UUID], device: Device) -> None:
    taken = model.objects.filter(uuid__in=uuids).exclude(device=device).values_list("uuid", flat=True)
    if taken:
        raise SyncConflict(f"UUID уже належить іншому пристрою: {', '.join(sorted(map(str, taken)))}.")


def _sync_categories(device: Device, items: list[dict], counts: Counts) -> dict[uuid.UUID, Category]:
    """Повний список категорій телефона. Повертає категорії за UUID для операцій."""
    incoming = {item["id"]: item for item in items}
    _foreign(Category, set(incoming), device)
    existing = {category.uuid: category for category in Category.objects.filter(device=device)}
    now = timezone.now()
    untouched = set()  # категорії без змін у першому проході: зміна батька зробить їх оновленими

    for key, item in incoming.items():
        values = {
            "name": item["name"],
            "type": item["type"],
            "is_archived": item["archived"],
            "sort_order": item["sort_order"],
            "deleted_at": None,
        }
        category = existing.get(key)
        if category is None:
            existing[key] = Category.objects.create(uuid=key, device=device, **values)
            counts.created += 1
            continue
        changed = [name for name, value in values.items() if getattr(category, name) != value]
        for name in changed:
            setattr(category, name, values[name])
        if changed:
            category.save(update_fields=[*changed, "synced_at"])
            counts.updated += 1
        else:
            untouched.add(key)

    # Батьків ставимо другим проходом: батьківська категорія може йти в списку пізніше.
    for key, item in incoming.items():
        category = existing[key]
        parent = existing[item["parent_id"]] if item["parent_id"] else None
        if category.parent_id != (parent.pk if parent else None):
            category.parent = parent
            category.save(update_fields=["parent", "synced_at"])
            if key in untouched:
                untouched.discard(key)
                counts.updated += 1
    counts.unchanged += len(untouched)

    for key, category in existing.items():
        if key not in incoming and category.deleted_at is None:
            category.deleted_at = now
            category.save(update_fields=["deleted_at", "synced_at"])
            counts.deleted += 1
    return {key: existing[key] for key in incoming}


def _sync_operations(
    device: Device, items: list[dict], categories: dict[uuid.UUID, Category], counts: Counts
) -> list[Operation]:
    """Зберігає операції. Повертає витрати, які щойно отримали зірочку: їм потрібна нотатка місяця."""
    incoming = {item["id"]: item for item in items}
    _foreign(Operation, set(incoming), device)
    existing = {operation.uuid: operation for operation in Operation.objects.filter(device=device, uuid__in=incoming)}

    new, changed_operations, changed_fields, starred = [], [], set(), []
    for key, item in incoming.items():
        updated_at = from_millis(item["updated_at"])
        values = {
            "category": categories[item["category_id"]],
            "type": item["type"],
            "amount_minor": item["amount_minor"],
            "date": item["date"],
            "description": item["description"] or "",
            "is_starred": item["starred"],
            "client_created_at": from_millis(item["created_at"]),
            "client_updated_at": updated_at,
            "deleted_at": None,
        }
        operation = existing.get(key)
        if operation is None:
            operation = Operation(uuid=key, device=device, **values)
            new.append(operation)
            counts.created += 1
            if _gets_note(operation, was_starred=False):
                starred.append(operation)
            continue
        if updated_at < operation.client_updated_at:
            counts.stale += 1
            continue
        was_starred = operation.is_starred
        changed = [name for name, value in values.items() if getattr(operation, name) != value]
        if not changed:
            counts.unchanged += 1
            continue
        for name in changed:
            setattr(operation, name, values[name])
        changed_operations.append(operation)
        changed_fields.update(changed)
        counts.updated += 1
        if _gets_note(operation, was_starred):
            starred.append(operation)

    Operation.objects.bulk_create(new)
    if changed_operations:
        # bulk_update не чіпає auto_now: synced_at ставимо самі.
        now = timezone.now()
        for operation in changed_operations:
            operation.synced_at = now
        Operation.objects.bulk_update(changed_operations, [*changed_fields, "synced_at"])
    return starred


def _gets_note(operation: Operation, was_starred: bool) -> bool:
    """Нотатку дає лише витрата, яка саме зараз отримала зірочку (нова чи змінена)."""
    return operation.is_starred and not was_starred and operation.type == OperationType.EXPENSE


def note_text(operation: Operation) -> str:
    """Рядок Notes, як їх пишуть вручну: «-1505 Навушники», копійки лише якщо вони є."""
    amount = Decimal(operation.amount_minor) / 100
    amount_text = f"{amount:.0f}" if amount == amount.to_integral_value() else f"{amount:.2f}"
    description = " ".join(operation.description.split())
    return f"-{amount_text} {description}".strip()


def _add_month_notes(device: Device, operations: list[Operation]) -> None:
    """
    Дописує нотатки витрат із зірочкою в Notes їхніх місяців. Місяць, якого ще
    немає, створюється порожнім; закритий теж отримує нотатку (вона не змінює
    сум). Кожна зміна пишеться в історію місяця, як зміни з огляду.
    """
    by_period: dict[datetime.date, list[str]] = {}
    for operation in sorted(operations, key=lambda o: (o.date, o.client_created_at)):
        by_period.setdefault(services.first_day(operation.date), []).append(note_text(operation))

    for period, notes in by_period.items():
        month = Month.objects.filter(period=period).first()
        if month is None:
            month = services.create_month(period)
            _log(month, ADDITION, f"OwnExpenses ({device}): місяць створено для нотатки визначної витрати")
        lines = [line for line in month.notes.splitlines() if line.strip()]
        month.notes = "\n".join([*lines, *notes])
        month.save(update_fields=["notes", "updated_at"])
        for note in notes:
            _log(month, CHANGE, f"OwnExpenses ({device}): Notes: додано «{note}»")


def _log(month: Month, action_flag: int, message: str) -> None:
    """
    Запис в історії місяця (/history/). Історії потрібен користувач, а синхронізацію
    робить телефон: запис іде від власника (першого суперкористувача).
    """
    logger.info("%s: %s", month, message)
    owner = get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("pk").first()
    if owner is None:
        logger.warning("Немає суперкористувача: зміну місяця %s не записано в його історію.", month)
        return
    LogEntry.objects.log_actions(owner.pk, [month], action_flag, message, single_object=True)


def _delete_operations(device: Device, items: list[dict], counts: Counts) -> None:
    incoming = {item["id"]: from_millis(item["deleted_at"]) for item in items}
    _foreign(Operation, set(incoming), device)
    for operation in Operation.objects.filter(device=device, uuid__in=incoming):
        deleted_at = incoming[operation.uuid]
        if operation.deleted_at is not None:
            counts.unchanged += 1
        elif deleted_at < operation.client_updated_at:
            # Операцію змінили вже після цього видалення (наприклад, undo).
            counts.stale += 1
        else:
            operation.deleted_at = deleted_at
            operation.client_updated_at = deleted_at
            operation.save(update_fields=["deleted_at", "client_updated_at", "synced_at"])
            counts.deleted += 1
    # Видалення операції, якої сервер ще не бачив, нічого не змінює: її просто не буде.
