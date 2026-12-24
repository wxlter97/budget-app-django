"""Reportes que terminan en una decisión: cerrar un período de presupuesto, revisar los
pagos fijos y elegir en qué orden salir de las deudas."""
import datetime as dt
from collections import defaultdict
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from dateutil.relativedelta import relativedelta
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.models import Wallet
from apps.accounts.services import installment_status, minimum_payment
from apps.common import periods
from apps.transactions.models import InstallmentPurchase, RecurringExpense, Transaction
from apps.transactions.services import (
    EXPENSE_Q,
    INCOME_Q,
    _display_name,
    _subscription_label,
    recurring_per_year,
    reserved_by_category,
    visible_transactions,
)
from apps.workspaces.currency import convert, get_rate_map

from .models import DebtPlan
from .provisions import movable_surplus
from .services import (
    _sum_converted,
    budget_vs_actual,
    monthly_cashflow,
    savings_net,
    spending_by_category,
)

ZERO = Decimal("0")
CENT = Decimal("0.01")

# ---------------------------------------------------------------------------
# Cierre del período
# ---------------------------------------------------------------------------
REVIEW_PERIODS = 3
# Un cambio más chico que esto no vale la pena proponerlo.
SUGGESTION_MIN_CHANGE = Decimal("5")
SUGGESTION_MIN_PCT = Decimal("0.10")


def _visible_wallets(workspace, user):
    return [
        w for w in Wallet.objects.filter(workspace=workspace, is_archived=False)
        if w.visibility == Wallet.VISIBILITY_SHARED or w.owner_id == user.id
    ]


def _available(row):
    return row["budgeted"] + row["provision"]


def period_review(workspace, user, period_start=None, today=None):
    """Cómo terminó un período (por defecto, el último cerrado) y qué cambiar en el
    siguiente: en qué te pasaste, qué sobró y un monto por categoría según lo que de
    verdad se gastó en los últimos `REVIEW_PERIODS` períodos."""
    today = today or timezone.localdate()
    cadence, week_start = workspace.budget_period, workspace.week_start_day
    current = periods.period_start(today, cadence, week_start)
    if period_start is None:
        period_start = periods.previous_period_start(current, cadence, week_start)
    period_end = periods.period_end(period_start, cadence)
    # Al mirar uno viejo no se tocan los que ya pasaron: se ajusta desde el actual.
    next_start = max(periods.next_period_start(period_start, cadence), current)
    rate_map = get_rate_map(workspace)

    transactions = visible_transactions(workspace, user)
    first = transactions.order_by("date").values_list("date", flat=True).first()

    def flows(start, end):
        qs = transactions.filter(date__gte=start, date__lte=end)
        return (
            _sum_converted(qs.filter(INCOME_Q), rate_map),
            _sum_converted(qs.filter(EXPENSE_Q), rate_map),
            savings_net(qs, rate_map),
        )

    # Del más reciente al más viejo; sin contar los de antes de empezar a usar la app.
    starts, cursor = [period_start], period_start
    while len(starts) < REVIEW_PERIODS:
        cursor = periods.previous_period_start(cursor, cadence, week_start)
        if first is None or periods.period_end(cursor, cadence) < first:
            break
        starts.append(cursor)
    reports = [budget_vs_actual(workspace, user, start) for start in starts]
    report = reports[0]

    income, expenses, savings = flows(period_start, period_end)
    previous_expenses = flows(starts[1], periods.period_end(starts[1], cadence))[1] if len(starts) > 1 else None

    history = defaultdict(list)
    for past in reports:
        for row in past["rows"]:
            if not row["is_savings"]:
                history[row["category"]].append(row)

    over, surplus = [], []
    for row in report["rows"]:
        if row["is_savings"] or _available(row) <= 0:
            continue
        item = {"category": row["category"], "category_name": row["category_name"]}
        if row["remaining"] < 0:
            times = sum(
                1 for r in history[row["category"]] if _available(r) > 0 and r["remaining"] < 0
            )
            over.append({**item, "amount": -row["remaining"], "times": times})
        elif row["remaining"] > 0:
            surplus.append({**item, "amount": row["remaining"]})
    over.sort(key=lambda r: -r["amount"])
    surplus.sort(key=lambda r: -r["amount"])

    upcoming = {
        r["category"]: r
        for r in budget_vs_actual(workspace, user, next_start)["rows"]
    }
    # Lo que se aparta para un gasto anual no se ve en lo gastado: no proponer quitarlo.
    reserved = defaultdict(
        Decimal, {str(c): amount for c, amount in reserved_by_category(workspace).items()}
    )
    movable = movable_surplus(workspace, period_start, surplus) if period_end < today else []

    suggestions = []
    for category, rows in history.items():
        spent = [r["spent"] for r in rows if r["spent"] > 0]
        # Un gasto de una sola vez no es una costumbre.
        if len(spent) < min(2, len(starts)):
            continue
        average = sum(spent, ZERO) / len(starts)
        row = upcoming.get(category)
        budgeted, already = (row["budgeted"], row["spent"]) if row else (ZERO, ZERO)
        # Con el período empezado, menos de lo ya gastado sería pasarse al aceptarlo.
        suggested = max(average, already).quantize(Decimal("1"), rounding=ROUND_CEILING)
        suggested += reserved[category]
        change = abs(suggested - budgeted)
        if change < SUGGESTION_MIN_CHANGE or change < budgeted * SUGGESTION_MIN_PCT:
            continue
        suggestions.append({
            "category": category,
            "category_name": rows[0]["category_name"],
            "current": budgeted,
            "average": average.quantize(CENT, rounding=ROUND_HALF_UP),
            "suggested": suggested,
        })
    suggestions.sort(key=lambda s: -abs(s["suggested"] - s["current"]))

    return {
        "period_start": period_start,
        "period_end": period_end,
        "next_start": next_start,
        "is_closed": period_end < today,
        "periods_compared": len(starts),
        "base_currency": workspace.base_currency,
        "income": income,
        "expenses": expenses,
        "savings": savings,
        "net": income - expenses - savings,
        "previous_expenses": previous_expenses,
        "budget": report["totals"],
        "over": over,
        "surplus": surplus,
        "surplus_total": sum((s["amount"] for s in surplus), ZERO),
        "movable": movable,
        "movable_total": sum((m["amount"] for m in movable), ZERO),
        "rollover_surplus": workspace.rollover_surplus,
        "suggestions": suggestions,
    }


# ---------------------------------------------------------------------------
# Pagos fijos
# ---------------------------------------------------------------------------
PRICE_LOOKBACK_DAYS = 130
PRICE_RECENT_DAYS = 45


def price_increases(workspace, user, today=None):
    """Cobros mensuales que venían iguales y el último subió: Netflix de 7.99 a 9.99.

    Mira lo que de verdad se cobró, no lo que genera un recurrente (que siempre repite su
    monto). Pide dos cobros anteriores iguales, para no confundir la luz con una suba."""
    today = today or timezone.localdate()
    groups = defaultdict(list)
    for txn in (
        visible_transactions(workspace, user)
        .filter(type=Transaction.TYPE_EXPENSE, date__gte=today - dt.timedelta(days=PRICE_LOOKBACK_DAYS),
                date__lte=today)
        .exclude(source__in=[Transaction.SOURCE_RECURRING, Transaction.SOURCE_INSTALLMENT])
        .select_related("merchant", "wallet")
        .order_by("date", "created_at")
    ):
        label = _subscription_label(txn)
        if label:
            groups[(txn.wallet_id, label)].append(txn)

    active = list(RecurringExpense.objects.filter(
        workspace=workspace, is_active=True, type=RecurringExpense.TYPE_EXPENSE
    ))
    result = []
    for (wallet_id, label), txns in groups.items():
        if len({(t.date.year, t.date.month) for t in txns}) != len(txns) or len(txns) < 3:
            continue
        *before, last = txns
        old = before[-1].amount
        if any(t.amount != old for t in before[-2:]) or (today - last.date).days > PRICE_RECENT_DAYS:
            continue
        if last.amount - old < Decimal("0.25") or last.amount > old * 2:
            continue
        related = [
            r for r in active if r.wallet_id == wallet_id and r.category_id == last.category_id
        ]
        recurring = next((r for r in related if r.amount == old), None)
        # Ya lo pusieron al día: no hay nada más que avisar.
        if recurring is None and any(r.amount == last.amount for r in related):
            continue
        result.append({
            "key": f"{wallet_id}:{label}:{last.amount}",
            "name": _display_name(last),
            "currency": last.wallet.currency,
            "old_amount": old,
            "new_amount": last.amount,
            "date": last.date,
            "transaction": last.id,
            "recurring": recurring.id if recurring else None,
        })
    result.sort(key=lambda r: -(r["new_amount"] - r["old_amount"]))
    return result


def fixed_costs(workspace, user, today=None):
    """Todos los gastos recurrentes activos llevados a su costo por mes y por año, y
    cuánto habría que apartar en cada período para los que no son mensuales."""
    today = today or timezone.localdate()
    rate_map = get_rate_map(workspace)
    visible = {w.id for w in _visible_wallets(workspace, user)}
    periods_per_year = PERIODS_PER_YEAR[workspace.budget_period]
    items = []
    for rec in RecurringExpense.objects.filter(
        workspace=workspace, is_active=True, type=RecurringExpense.TYPE_EXPENSE,
        wallet__in=visible,
    ).select_related("category", "wallet"):
        if rec.category and rec.category.is_savings:
            continue
        amount = convert(rec.amount, rec.wallet.currency, rate_map)
        if amount is None:
            continue
        yearly = amount * recurring_per_year(rec.frequency)
        # Se aparta sólo para lo que se paga menos seguido que el presupuesto.
        can_reserve = recurring_per_year(rec.frequency) < periods_per_year
        quota = reserve_quota(rec, rate_map) if can_reserve else None
        items.append({
            "id": rec.id,
            "name": rec.name or (rec.category.name if rec.category else ""),
            "category": rec.category_id,
            "category_name": rec.category.name if rec.category else None,
            "amount": amount,
            "frequency": rec.frequency,
            "next_due_date": rec.next_due_date,
            "monthly": (yearly / 12).quantize(CENT, rounding=ROUND_HALF_UP),
            "yearly": yearly.quantize(CENT, rounding=ROUND_HALF_UP),
            "reserve": quota,
            "first_shortfall": (
                max(ZERO, amount - quota * _periods_until(workspace, today, rec.next_due_date))
                if can_reserve else None
            ),
            "is_reserved": rec.reserved_amount > 0,
        })
    items.sort(key=lambda i: -i["yearly"])
    yearly = sum((i["yearly"] for i in items), ZERO)
    return {
        "base_currency": workspace.base_currency,
        "budget_period": workspace.budget_period,
        "monthly": (yearly / 12).quantize(CENT, rounding=ROUND_HALF_UP),
        "yearly": yearly,
        "items": items,
        "price_increases": price_increases(workspace, user, today=today),
    }


def _periods_until(workspace, today, due):
    """Cuántos períodos de presupuesto hay de hoy a `due`, contando los dos extremos."""
    cadence = workspace.budget_period
    cursor = periods.period_start(today, cadence, workspace.week_start_day)
    count = 1
    while periods.period_end(cursor, cadence) < due:
        cursor = periods.next_period_start(cursor, cadence)
        count += 1
    return count


PERIODS_PER_YEAR = {
    periods.DAILY: 365,
    periods.WEEKLY: 52,
    periods.BIWEEKLY: 24,
    periods.MONTHLY: 12,
    periods.YEARLY: 1,
}


def reserve_quota(recurring, rate_map):
    """Cuánto apartar por período de presupuesto para juntar un pago que llega cada tanto."""
    amount = convert(recurring.amount, recurring.wallet.currency, rate_map)
    if amount is None:
        return None
    per_period = (
        amount * recurring_per_year(recurring.frequency)
        / PERIODS_PER_YEAR[recurring.workspace.budget_period]
    )
    return per_period.quantize(CENT, rounding=ROUND_CEILING)


# ---------------------------------------------------------------------------
# Plan de deudas
# ---------------------------------------------------------------------------
MAX_MONTHS = 600


def _debts(workspace, user):
    """Lo que se debe hoy, en la moneda base. Las cuotas a plazo que aún no vencen quedan
    fuera: ya tienen su calendario y no se adelantan pagando la tarjeta."""
    rate_map = get_rate_map(workspace)
    # Lo extra del plan no es la cuota del préstamo.
    extras = DebtPlan.objects.filter(workspace=workspace, recurring__isnull=False).values("recurring")
    debts = []
    for wallet in _visible_wallets(workspace, user):
        is_card = wallet.kind == Wallet.KIND_CREDIT
        if not is_card and wallet.purpose != Wallet.PURPOSE_DEBT:
            continue
        owed = -wallet.current_balance
        if is_card:
            for purchase in InstallmentPurchase.objects.filter(wallet=wallet):
                owed -= installment_status(purchase)["remaining_amount"]
        balance = convert(owed, wallet.currency, rate_map) if owed > 0 else None
        if not balance:
            continue
        rate = wallet.interest_rate or ZERO

        minimum = minimum_payment(wallet, owed)
        if not minimum:
            # Un préstamo que se paga con una transferencia programada: esa es su cuota.
            scheduled = RecurringExpense.objects.filter(
                workspace=workspace, is_active=True, to_wallet=wallet,
                type=RecurringExpense.TYPE_TRANSFER,
            ).exclude(id__in=extras)
            minimum = sum((r.amount * recurring_per_year(r.frequency) / 12 for r in scheduled), ZERO)
        estimated = not minimum
        if estimated:
            # Lo usual en tarjetas: los intereses del mes más 1% de lo que se debe.
            minimum = max(Decimal("10"), owed * (rate / 1200 + CENT))
        minimum = min(convert(minimum, wallet.currency, rate_map), balance)
        debts.append({
            "wallet": wallet.id,
            "name": wallet.name,
            "balance": balance.quantize(CENT, rounding=ROUND_HALF_UP),
            "interest_rate": wallet.interest_rate,
            "minimum": minimum.quantize(CENT, rounding=ROUND_CEILING),
            "minimum_estimated": estimated,
        })
    return debts


def simulate_payoff(debts, order, budget):
    """Mes a mes: se pagan los mínimos y todo lo demás del `budget` va a la primera deuda
    de `order` que siga viva. Al terminar una, lo suyo pasa a la siguiente.

    `months` es `None` si con ese monto no se termina nunca."""
    balances = {d["wallet"]: d["balance"] for d in debts}
    by_id = {d["wallet"]: d for d in debts}
    interest = ZERO
    paid_off = {}
    totals = [sum(balances.values(), ZERO)]
    for month in range(1, MAX_MONTHS + 1):
        for wallet, balance in balances.items():
            if balance > 0:
                charge = (balance * (by_id[wallet]["interest_rate"] or ZERO) / 1200).quantize(
                    CENT, rounding=ROUND_HALF_UP
                )
                balances[wallet] += charge
                interest += charge
        left = budget
        for wallet in order:
            payment = min(by_id[wallet]["minimum"], balances[wallet], left)
            balances[wallet] -= payment
            left -= payment
        for wallet in order:
            payment = min(balances[wallet], left)
            balances[wallet] -= payment
            left -= payment
        totals.append(sum(balances.values(), ZERO))
        for wallet in order:
            if balances[wallet] <= 0 and wallet not in paid_off:
                paid_off[wallet] = month
        if len(paid_off) == len(debts):
            return {
                "months": month,
                "interest": interest,
                "totals": totals,
                "order": [
                    {"wallet": w, "name": by_id[w]["name"], "month": m}
                    for w, m in sorted(paid_off.items(), key=lambda kv: (kv[1], order.index(kv[0])))
                ],
            }
    return {"months": None, "interest": None, "order": []}


def _minimums_only(debts):
    """Sin pagar nada extra: cada deuda por su lado, sin pasar lo de una a otra."""
    runs = [simulate_payoff([d], [d["wallet"]], d["minimum"]) for d in debts]
    if any(r["months"] is None for r in runs):
        return {"months": None, "interest": None, "order": []}
    return {
        "months": max(r["months"] for r in runs),
        "interest": sum((r["interest"] for r in runs), ZERO),
        "order": sorted((r["order"][0] for r in runs), key=lambda o: o["month"]),
    }


def debt_plan(workspace, user, extra=ZERO):
    """En qué orden pagar. `avalanche` ataca primero la tasa más alta (la que menos
    intereses cuesta) y `snowball` la deuda más chica (la que antes se termina)."""
    debts = _debts(workspace, user)
    result = {
        "base_currency": workspace.base_currency,
        "debts": debts,
        "total": sum((d["balance"] for d in debts), ZERO),
        "minimums": sum((d["minimum"] for d in debts), ZERO),
        "extra": extra,
        "missing_rate": any(d["interest_rate"] is None for d in debts),
        "minimums_only": None,
        "avalanche": None,
        "snowball": None,
    }
    if not debts:
        return result
    budget = result["minimums"] + extra
    result["minimums_only"] = _minimums_only(debts)
    for strategy in (DebtPlan.AVALANCHE, DebtPlan.SNOWBALL):
        result[strategy] = simulate_payoff(debts, _payoff_order(debts, strategy), budget)
    return result


def _payoff_order(debts, strategy):
    def key(d):
        rate = -(d["interest_rate"] or ZERO)
        return (rate, d["balance"]) if strategy == DebtPlan.AVALANCHE else (d["balance"], rate)

    return [d["wallet"] for d in sorted(debts, key=key)]


# Menos que esto no es ir adelantado ni atrasado.
PLAN_MIN_DIFFERENCE = Decimal("5")


def active_debt_plan(workspace, user, today=None):
    """Cómo va el plan que se está siguiendo, o `None`.

    Se compara contra el último mes cumplido, no contra el día de hoy: el pago de este mes
    puede no haber tocado todavía. Va adelantado si ya debe menos de lo que esperaba deber
    al terminar el mes en curso."""
    today = today or timezone.localdate()
    plan = (
        DebtPlan.objects.filter(workspace=workspace, user=user)
        .select_related("recurring__to_wallet").first()
    )
    if plan is None:
        return None
    debts = [d for d in _debts(workspace, user) if str(d["wallet"]) in plan.wallets]
    actual = sum((d["balance"] for d in debts), ZERO)
    expected = [Decimal(v) for v in plan.expected]
    delta = relativedelta(today, plan.started_on)
    month = delta.years * 12 + delta.months
    due = expected[min(month, len(expected) - 1)]
    ahead_of = expected[min(month + 1, len(expected) - 1)]
    if not debts:
        status, difference = "done", ZERO
    elif actual > due + PLAN_MIN_DIFFERENCE:
        status, difference = "behind", actual - due
    elif actual < ahead_of - PLAN_MIN_DIFFERENCE:
        status, difference = "ahead", ahead_of - actual
    else:
        status, difference = "on_track", ZERO

    recurring = plan.recurring
    if recurring and (recurring.is_deleted or not recurring.is_active):
        recurring = None
    by_id = {d["wallet"]: d for d in debts}
    order = _payoff_order(debts, plan.strategy)
    # No saltar de una a otra a medio pagar porque cambió el orden.
    paying = recurring.to_wallet_id if recurring else None
    target = paying if paying in by_id else next(iter(order), None)
    return {
        "strategy": plan.strategy,
        "extra": plan.extra,
        "started_on": plan.started_on,
        "ends_on": plan.started_on + relativedelta(months=len(expected) - 1),
        "starting_total": expected[0],
        "actual_total": actual,
        "expected_total": due,
        "difference": difference,
        "status": status,
        "recurring": recurring.id if recurring else None,
        "target": {"wallet": target, "name": by_id[target]["name"]} if target else None,
        # Terminó la deuda a la que iba lo extra: toca pasarlo a la siguiente.
        "needs_retarget": bool(recurring and target and paying != target),
    }


def _create_extra_payment(request, plan, target, from_wallet, date):
    from apps.transactions.api import RecurringExpenseSerializer

    workspace = request.workspace
    wallets = {w.id: w for w in _visible_wallets(workspace, request.user)}
    source = wallets.get(from_wallet)
    if source is None or source.kind == Wallet.KIND_CREDIT:
        raise ValidationError({"from_wallet": "Elegí una cuenta tuya de donde pagar."})
    if {source.currency, wallets[target].currency} != {workspace.base_currency}:
        raise ValidationError(
            {"from_wallet": f"Sólo se puede programar entre carteras en {workspace.base_currency}."}
        )
    serializer = RecurringExpenseSerializer(
        data={
            "type": RecurringExpense.TYPE_TRANSFER, "name": "Pago extra del plan de deudas",
            "wallet": source.id, "to_wallet": target, "amount": plan.extra,
            "frequency": RecurringExpense.FREQUENCY_MONTHLY, "next_due_date": date,
        },
        context={"request": request, "workspace": workspace},
    )
    serializer.is_valid(raise_exception=True)
    return serializer.save()


def follow_debt_plan(request, strategy, extra, from_wallet=None, first_payment=None):
    """Empieza a seguir un plan (y deja el anterior, si había)."""
    workspace, user = request.workspace, request.user
    leave_debt_plan(workspace, user)
    debts = _debts(workspace, user)
    if not debts:
        raise ValidationError({"detail": "No tenés deudas."})
    order = _payoff_order(debts, strategy)
    run = simulate_payoff(debts, order, sum((d["minimum"] for d in debts), ZERO) + extra)
    if run["months"] is None:
        raise ValidationError({"extra": "Con ese monto no se termina nunca. Probá con uno más alto."})
    today = timezone.localdate()
    plan = DebtPlan(
        workspace=workspace, user=user, strategy=strategy, extra=extra, started_on=today,
        wallets=[str(d["wallet"]) for d in debts], expected=[str(t) for t in run["totals"]],
    )
    if from_wallet:
        plan.recurring = _create_extra_payment(
            request, plan, order[0], from_wallet, first_payment or today
        )
    plan.save()
    return plan


def leave_debt_plan(workspace, user):
    # Borrado de verdad: sólo hay uno por persona y no guarda historial.
    for plan in DebtPlan.all_objects.filter(workspace=workspace, user=user).select_related("recurring"):
        if plan.recurring and not plan.recurring.is_deleted:
            plan.recurring.soft_delete()
        plan.delete()


def retarget_debt_plan(workspace, user):
    status = active_debt_plan(workspace, user)
    if not status or not status["needs_retarget"]:
        return
    recurring = RecurringExpense.objects.select_related("wallet").get(id=status["recurring"])
    target = Wallet.objects.get(id=status["target"]["wallet"])
    if target.currency != recurring.wallet.currency:
        raise ValidationError({"detail": f"{target.name} está en otra moneda."})
    recurring.to_wallet = target
    recurring.save(update_fields=["to_wallet", "updated_at"])


# ---------------------------------------------------------------------------
# Fondo de emergencia
# ---------------------------------------------------------------------------
EMERGENCY_MONTHS = 3


def emergency_fund(workspace, user, today=None):
    """Cuánto se gasta en un mes típico y cuánto hay ahorrado para vivir de eso.

    El promedio sale de los últimos `EMERGENCY_MONTHS` meses cerrados; el actual va a medias
    y lo bajaría. `is_emergency_fund` marca qué ahorros cuentan: un viaje no lo es."""
    today = today or timezone.localdate()
    rate_map = get_rate_map(workspace)
    first = (
        visible_transactions(workspace, user).order_by("date").values_list("date", flat=True).first()
    )
    last_closed = today.replace(day=1) - relativedelta(months=1)
    months = 0
    if first:
        elapsed = (last_closed.year - first.year) * 12 + last_closed.month - first.month + 1
        months = max(0, min(EMERGENCY_MONTHS, elapsed))
    points = (
        monthly_cashflow(workspace, user, months=months, until=last_closed, rate_map=rate_map)
        if months else []
    )
    wallets = []
    for wallet in _visible_wallets(workspace, user):
        if wallet.purpose != Wallet.PURPOSE_SAVINGS or wallet.current_balance <= 0:
            continue
        balance = convert(wallet.current_balance, wallet.currency, rate_map)
        if balance is not None:
            wallets.append({
                "id": wallet.id, "name": wallet.name, "balance": balance,
                "is_emergency_fund": wallet.is_emergency_fund,
            })
    wallets.sort(key=lambda w: -w["balance"])
    return {
        "base_currency": workspace.base_currency,
        "months_averaged": months,
        "monthly_expenses": (
            (sum((p["expenses"] for p in points), ZERO) / months).quantize(CENT, ROUND_HALF_UP)
            if months else None
        ),
        "wallets": wallets,
    }


# ---------------------------------------------------------------------------
# Resumen del año
# ---------------------------------------------------------------------------
def year_review(workspace, user, year=None, today=None):
    """El año en números. Si todavía no termina, llega hasta hoy y se compara contra el
    mismo tramo del anterior."""
    today = today or timezone.localdate()
    year = year or today.year
    end = min(today, dt.date(year, 12, 31))
    rate_map = get_rate_map(workspace)
    transactions = visible_transactions(workspace, user)

    def flows(start, until):
        qs = transactions.filter(date__gte=start, date__lte=until)
        return _sum_converted(qs.filter(INCOME_Q), rate_map), _sum_converted(qs.filter(EXPENSE_Q), rate_map)

    in_year = transactions.filter(date__gte=dt.date(year, 1, 1), date__lte=end)
    income, expenses = flows(dt.date(year, 1, 1), end)
    savings = savings_net(in_year, rate_map)
    before = (dt.date(year - 1, 1, 1), end - relativedelta(years=1))
    has_previous = transactions.filter(date__range=before).filter(EXPENSE_Q).exists()

    months = (
        monthly_cashflow(workspace, user, months=end.month, until=end, rate_map=rate_map)
        if end.year == year else []
    )
    totals = {}
    for point in months:
        for row in spending_by_category(workspace, user, year, point["month"], rate_map=rate_map):
            item = totals.setdefault(row["category"], {**row, "spent": ZERO})
            item["spent"] += row["spent"]

    biggest = []
    for txn in in_year.filter(EXPENSE_Q).select_related("merchant", "category"):
        amount = convert(txn.amount - txn.refunded_amount, txn.currency, rate_map)
        if amount is not None and amount > 0:
            biggest.append((amount, txn))
    biggest.sort(key=lambda pair: -pair[0])

    # El mes en curso va a medias: no compite.
    closed = [
        p for p in months
        if (p["income"] or p["expenses"]) and (year, p["month"]) != (today.year, today.month)
    ]
    best = max(closed, key=lambda p: p["net"], default=None)
    priciest = max(closed, key=lambda p: p["expenses"], default=None)
    return {
        "year": year,
        "until": end,
        "is_closed": end < today,
        "base_currency": workspace.base_currency,
        "income": income,
        "expenses": expenses,
        "savings": savings,
        "net": income - expenses - savings,
        "previous_expenses": flows(*before)[1] if has_previous else None,
        "transactions": in_year.count(),
        "months": months,
        "best_month": best["month"] if best else None,
        "priciest_month": priciest["month"] if priciest else None,
        "categories": sorted(totals.values(), key=lambda c: -c["spent"])[:6],
        "biggest": [
            {
                "id": txn.id,
                "name": _display_name(txn) or (txn.category.name if txn.category else ""),
                "date": txn.date,
                "amount": amount,
            }
            for amount, txn in biggest[:3]
        ],
    }
