"""Lo acumulado de cada categoría a lo largo del tiempo.

`CategoryProvision` sólo guarda el valor de hoy. Acá se reconstruye el de un período
pasado, se recalcula desde el historial y se pasa a ahorro lo que sobró."""
from collections import defaultdict
from decimal import Decimal

from django.db import transaction as db_transaction
from django.utils import timezone

from apps.common import periods
from apps.transactions.models import (
    Category,
    CategoryBudget,
    CategoryProvision,
    ProvisionMove,
    Transaction,
)
from apps.transactions.services import NET_AMOUNT
from apps.workspaces.currency import convert, get_rate_map

ZERO = Decimal("0")


def current_provisions(workspace):
    return dict(
        CategoryProvision.objects.filter(category__workspace=workspace)
        .values_list("category_id", "accumulated_amount")
    )


def _nested():
    return defaultdict(lambda: defaultdict(Decimal))


def _moves(workspace, since=None):
    """{período: {categoría: lo que se pasó a ahorro}}, sin las transferencias borradas."""
    result = _nested()
    moves = ProvisionMove.objects.filter(
        category__workspace=workspace, transaction__is_deleted=False
    )
    if since is not None:
        moves = moves.filter(date__gte=since)
    for move in moves:
        start = periods.period_start(move.date, workspace.budget_period, workspace.week_start_day)
        result[start][move.category_id] += move.amount
    return result


def _ledger(workspace, start, end):
    """Presupuesto y gasto por período y categoría, de `start` a `end` (dos inicios)."""
    from .services import _BUDGET_Q

    cadence, week_start = workspace.budget_period, workspace.week_start_day
    rate_map = get_rate_map(workspace)
    budgets, spent = _nested(), _nested()
    for period, category, amount in CategoryBudget.objects.filter(
        workspace=workspace, period_start__gte=start, period_start__lte=end
    ).values_list("period_start", "category_id", "amount"):
        budgets[period][category] = amount
    for row in Transaction.objects.filter(
        _BUDGET_Q, category__workspace=workspace, counts_toward_budget=True,
        date__gte=start, date__lte=periods.period_end(end, cadence),
    ).values("category", "currency", "date", net=NET_AMOUNT):
        amount = convert(row["net"], row["currency"], rate_map)
        if amount is not None:
            period = periods.period_start(row["date"], cadence, week_start)
            spent[period][row["category"]] += amount
    return budgets, spent


def provisions_at(workspace, period_start):
    """Lo acumulado con lo que se contaba durante `period_start`.

    Un período ya cerrado sumó su sobrante a lo de hoy: usar lo de hoy lo contaría dos
    veces. Se deshacen los cierres uno por uno. Donde quedó en cero no se sabe cuánto
    había antes, y se toma cero."""
    acc = current_provisions(workspace)
    closed = workspace.budget_period_closed_through
    if closed is None or period_start > closed:
        return acc
    cadence, week_start = workspace.budget_period, workspace.week_start_day
    budgets, spent = _ledger(workspace, period_start, closed)
    moves = _moves(workspace, since=period_start)
    cursor = periods.next_period_start(closed, cadence)
    while cursor > period_start:
        acc = {c: v + moves[cursor][c] for c, v in acc.items()}
        cursor = periods.previous_period_start(cursor, cadence, week_start)
        acc = {
            c: max(ZERO, v - budgets[cursor][c] + spent[cursor][c]) if v > 0 else ZERO
            for c, v in acc.items()
        }
    return acc


def recalculate(workspace, apply=False, today=None):
    """Lo que tendría acumulado cada categoría si siempre se hubiera cerrado con la regla
    actual, desde su primer presupuesto. Devuelve sólo las que cambian."""
    from .services import close_previous_budget_period

    with db_transaction.atomic():
        close_previous_budget_period(workspace, as_of=today)
        closed = workspace.budget_period_closed_through
        cadence, week_start = workspace.budget_period, workspace.week_start_day
        # Los de una cadencia anterior no caen en la grilla actual.
        first = next(
            (
                d for d in CategoryBudget.objects.filter(workspace=workspace)
                .order_by("period_start").values_list("period_start", flat=True).distinct()
                if periods.period_start(d, cadence, week_start) == d
            ),
            None,
        )
        if not workspace.rollover_surplus or closed is None or first is None:
            return []
        categories = {
            c.id: c for c in Category.objects.filter(
                workspace=workspace, rollover_surplus=True, is_savings=False,
                type=Category.TYPE_EXPENSE,
            )
        }
        acc = dict.fromkeys(categories, ZERO)
        moves = _moves(workspace)
        if first <= closed:
            budgets, spent = _ledger(workspace, first, closed)
            cursor = first
            while cursor <= closed:
                for c in acc:
                    start = max(ZERO, acc[c] - moves[cursor][c])
                    acc[c] = max(ZERO, start + budgets[cursor][c] - spent[cursor][c])
                cursor = periods.next_period_start(cursor, cadence)
            for c in acc:
                acc[c] = max(ZERO, acc[c] - moves[cursor][c])

        current = current_provisions(workspace)
        changes = [
            {
                "category": c,
                "category_name": categories[c].name,
                "current": current.get(c, ZERO),
                "recalculated": amount,
            }
            for c, amount in acc.items() if amount != current.get(c, ZERO)
        ]
        changes.sort(key=lambda r: -abs(r["recalculated"] - r["current"]))
        if apply:
            for row in changes:
                CategoryProvision.objects.update_or_create(
                    category_id=row["category"],
                    defaults={"accumulated_amount": row["recalculated"]},
                )
        return changes


def movable_surplus(workspace, period_start, surplus):
    """De lo que sobró, lo que se puede pasar a ahorro: sigue acumulado y no se está
    apartando para un pago que llega cada tanto."""
    from apps.transactions.services import reserved_by_category

    if not workspace.rollover_surplus:
        return []
    allowed = {
        str(i) for i in Category.objects.filter(
            workspace=workspace, rollover_surplus=True, is_savings=False
        ).values_list("id", flat=True)
    } - {str(i) for i in reserved_by_category(workspace)}
    closed = workspace.budget_period_closed_through
    is_closed = closed is not None and period_start <= closed
    current = {str(c): v for c, v in current_provisions(workspace).items()}
    result = []
    for row in surplus:
        if row["category"] not in allowed:
            continue
        # Sin cerrar todavía, el sobrante aún no pasó a lo acumulado.
        amount = min(row["amount"], current.get(row["category"], ZERO)) if is_closed else row["amount"]
        if amount > 0:
            result.append({**row, "amount": amount})
    return result


def take_from_provisions(movable, amount, transaction):
    """Descuenta `amount` de lo acumulado, empezando por la categoría con más."""
    today = timezone.localdate()
    for row in sorted(movable, key=lambda r: -r["amount"]):
        part = min(row["amount"], amount)
        if part <= 0:
            break
        provision = CategoryProvision.objects.select_for_update().get(category_id=row["category"])
        provision.accumulated_amount = max(ZERO, provision.accumulated_amount - part)
        provision.save(update_fields=["accumulated_amount", "last_updated", "updated_at"])
        ProvisionMove.objects.create(
            category_id=row["category"], transaction=transaction, amount=part, date=today
        )
        amount -= part
