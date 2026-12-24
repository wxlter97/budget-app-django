"""Reportes para decidir: quién gastó cuánto en un presupuesto compartido,
"¿me alcanza?" antes de una compra, el resumen de la semana y cómo cierra el mes.

Van aparte de `services.py` (que ya es largo y es sobre todo cierre de mes e
insights) pero usan las mismas piezas: `visible_transactions` para respetar
las carteras privadas, `budget_vs_actual` para el presupuesto y
`upcoming_scheduled` para lo que ya está comprometido.
"""
import datetime as dt
from decimal import Decimal
from statistics import median

from django.utils import timezone

from apps.accounts.models import Wallet
from apps.accounts.services import goal_plan, installment_status
from apps.common import periods
from apps.transactions.models import Category, InstallmentPurchase, Transaction
from apps.transactions.services import EXPENSE_Q, INCOME_Q, NET_AMOUNT, visible_transactions
from apps.workspaces.currency import convert, get_rate_map
from apps.workspaces.models import Membership

from .services import budget_vs_actual, savings_net, upcoming_scheduled

ZERO = Decimal("0")


def _month_bounds(year, month):
    start = dt.date(year, month, 1)
    end = (start + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    return start, end


def member_spending(workspace, user, year, month):
    """Gasto del mes por miembro del workspace.

    "Quién gastó" es quien PAGÓ si la transacción tiene `paid_by` ligado a un
    miembro (una división entre personas), y si no, quien la cargó
    (`created_by`). Lo que no tiene ninguno de los dos (importaciones viejas,
    recurrentes creados sin usuario) va a un renglón "Sin asignar" para que la
    suma cierre con el gasto total del mes.
    """
    start, end = _month_bounds(year, month)
    rate_map = get_rate_map(workspace)

    members = {
        m.user_id: m
        for m in Membership.objects.filter(workspace=workspace).select_related("user")
    }
    rows = {
        uid: {
            "user": uid,
            "name": m.user.get_full_name() or m.user.username,
            "spent": ZERO,
            "count": 0,
        }
        for uid, m in members.items()
    }
    unassigned = {"user": None, "name": "Sin asignar", "spent": ZERO, "count": 0}

    qs = (
        visible_transactions(workspace, user)
        .filter(date__gte=start, date__lte=end)
        .filter(EXPENSE_Q)
        .values("currency", "created_by_id", "paid_by__member__user_id", net=NET_AMOUNT)
    )
    total = ZERO
    for t in qs:
        amount = convert(t["net"], t["currency"], rate_map)
        if amount is None:
            continue
        who = t["paid_by__member__user_id"] or t["created_by_id"]
        row = rows.get(who, unassigned)
        row["spent"] += amount
        row["count"] += 1
        total += amount

    result = sorted(rows.values(), key=lambda r: -r["spent"])
    if unassigned["count"]:
        result.append(unassigned)
    for r in result:
        r["share_pct"] = float(r["spent"] / total * 100) if total else 0.0
    return {
        "year": year,
        "month": month,
        "base_currency": workspace.base_currency,
        "total": total,
        "members": result,
    }


def _committed_until(workspace, user, until, include_savings=False):
    """Gastos programados (recurrentes y cuotas) desde hoy hasta `until` que
    todavía no se registraron. No entran el pago de tarjeta ni el vencimiento
    de una deuda: eso es pagar algo que ya se gastó, no gasto nuevo."""
    total = ZERO
    savings = set(
        Category.objects.filter(workspace=workspace, is_savings=True).values_list("id", flat=True)
    )
    for item in upcoming_scheduled(workspace, user, until=until):
        if not include_savings and item["category"] in savings:
            continue
        if item["kind"] in ("recurring", "installment") and item["type"] == "expense":
            total += item["amount"]
    return total


def can_afford(workspace, user, amount, category=None, today=None):
    """¿Me alcanza para gastar `amount` (en la moneda base) hoy?

    Mira tres cosas, de la más concreta a la más general:

    1. La categoría: cuánto le queda de presupuesto en el período y cuánto le
       quedaría después (con la provisión acumulada, igual que el aviso de
       presupuesto).
    2. El presupuesto entero del período, menos lo programado que falta
       (recurrentes y cuotas hasta fin de período).
    3. Si no hay ningún presupuesto cargado, el flujo del mes: ingresos menos
       gastos menos lo programado.

    `verdict`: "ok", "tight" (alcanza pero deja la categoría o el total por
    debajo del 10%) u "over" (no alcanza).
    """
    today = today or timezone.localdate()
    period_start = periods.period_start(today, workspace.budget_period)
    period_end = periods.period_end(period_start, workspace.budget_period)
    report = budget_vs_actual(workspace, user, period_start)
    committed = _committed_until(workspace, user, period_end)

    category_info = None
    if category is not None:
        row = next((r for r in report["rows"] if r["category"] == str(category.id)), None)
        budgeted = (row["budgeted"] + row["provision"]) if row else ZERO
        spent = row["spent"] if row else ZERO
        category_info = {
            "category": str(category.id),
            "category_name": category.name,
            "budgeted": budgeted,
            "spent": spent,
            "remaining_before": budgeted - spent,
            "remaining_after": budgeted - spent - amount,
            "has_budget": budgeted > 0,
        }

    # Sin las metas de ahorro: `totals` tampoco las trae.
    total_budgeted = sum(
        (r["budgeted"] + r["provision"] for r in report["rows"] if not r["is_savings"]), ZERO
    )
    if total_budgeted > 0:
        basis = "budget"
        available = total_budgeted - report["totals"]["spent"] - committed
        reference = total_budgeted
    else:
        # Sin presupuesto: lo que entró este mes menos lo que salió.
        basis = "cashflow"
        start, end = _month_bounds(today.year, today.month)
        rate_map = get_rate_map(workspace)
        income = expense = ZERO
        month = visible_transactions(workspace, user).filter(date__gte=start, date__lte=end)
        for t in month.filter(INCOME_Q | EXPENSE_Q).values(
            "type", "currency", net=NET_AMOUNT
        ):
            value = convert(t["net"], t["currency"], rate_map)
            if value is None:
                continue
            if t["type"] == Transaction.TYPE_INCOME:
                income += value
            else:
                expense += value
        # Lo ahorrado no se gastó, pero ya no está disponible para gastar.
        expense += savings_net(month, rate_map)
        committed = _committed_until(workspace, user, end, include_savings=True)
        available = income - expense - committed
        reference = income

    available_after = available - amount

    verdict = "ok"
    if available_after < 0 or (
        category_info and category_info["has_budget"] and category_info["remaining_after"] < 0
    ):
        verdict = "over"
    else:
        tight_total = reference > 0 and available_after < reference * Decimal("0.10")
        tight_category = (
            category_info
            and category_info["has_budget"]
            and category_info["remaining_after"] < category_info["budgeted"] * Decimal("0.10")
        )
        if tight_total or tight_category:
            verdict = "tight"

    return {
        "amount": amount,
        "base_currency": workspace.base_currency,
        "period_start": period_start,
        "period_end": period_end,
        "days_left": (period_end - today).days + 1,
        "basis": basis,
        "committed": committed,
        "available_before": available,
        "available_after": available_after,
        "category": category_info,
        "verdict": verdict,
    }


def weekly_summary(workspace, user, today=None):
    """Datos del resumen de la semana que terminó ayer (lunes a domingo, si
    corre el lunes): total gastado, comparación con la semana anterior, la
    categoría donde más se fue y cuántas categorías ya pasaron su
    presupuesto. `None` si en la semana no hubo gastos (no se avisa nada)."""
    today = today or timezone.localdate()
    week_end = today - dt.timedelta(days=1)
    week_start = week_end - dt.timedelta(days=6)
    prev_start = week_start - dt.timedelta(days=7)
    rate_map = get_rate_map(workspace)

    def spent_between(start, end):
        by_cat = {}
        total = ZERO
        for t in (
            visible_transactions(workspace, user)
            .filter(date__gte=start, date__lte=end)
            .filter(EXPENSE_Q)
            .values("currency", "category_id", net=NET_AMOUNT)
        ):
            value = convert(t["net"], t["currency"], rate_map)
            if value is None:
                continue
            total += value
            by_cat[t["category_id"]] = by_cat.get(t["category_id"], ZERO) + value
        return total, by_cat

    total, by_cat = spent_between(week_start, week_end)
    if total <= 0:
        return None
    prev_total, _ = spent_between(prev_start, week_start - dt.timedelta(days=1))

    top_category_name, top_amount = None, ZERO
    if by_cat:
        top_id, top_amount = max(by_cat.items(), key=lambda kv: kv[1])
        if top_id:
            top_category_name = (
                Category.objects.filter(id=top_id).values_list("name", flat=True).first()
            )

    report = budget_vs_actual(
        workspace, user, periods.period_start(today, workspace.budget_period)
    )
    over_budget = [
        r["category_name"]
        for r in report["rows"]
        if not r["is_savings"] and (r["budgeted"] + r["provision"]) > 0 and r["spent"] > r["budgeted"] + r["provision"]
    ]

    change_pct = float((total - prev_total) / prev_total * 100) if prev_total > 0 else None
    return {
        "week_start": week_start,
        "week_end": week_end,
        "total": total,
        "previous_total": prev_total,
        "change_pct": change_pct,
        "top_category_name": top_category_name,
        "top_category_amount": top_amount,
        "over_budget": over_budget,
    }


# ---------------------------------------------------------------------------
# Cómo cierra el mes
# ---------------------------------------------------------------------------
PACE_DAYS = 30
PACE_MIN_DAYS = 7


def _is_visible(wallet, user):
    return wallet.visibility == Wallet.VISIBILITY_SHARED or wallet.owner_id == user.id


def _daily_pace(workspace, user, wallet_ids, rate_map, today):
    """Gasto diario típico: el promedio de los últimos `PACE_DAYS` días completos.

    Sólo el día a día. Quedan fuera los recurrentes y las compras a plazo (la
    proyección los suma aparte), lo marcado fuera de presupuesto o por reembolsar,
    y las compras excepcionales: una refrigeradora no se compra todos los días.
    Es excepcional la que pasa 10 veces la mediana y un cuarto del total.

    Devuelve `(ritmo, excepcionales)`; el ritmo es `None` sin una semana de historial.
    """
    mine = visible_transactions(workspace, user).filter(wallet__in=wallet_ids)
    first = mine.order_by("date").values_list("date", flat=True).first()
    days = min(PACE_DAYS, (today - first).days) if first else 0
    if days < PACE_MIN_DAYS:
        return None, 0
    rows = (
        mine.filter(EXPENSE_Q, type=Transaction.TYPE_EXPENSE, date__gte=today - dt.timedelta(days=days), date__lt=today)
        .filter(counts_toward_budget=True, is_refundable=False, is_recurring=False)
        .exclude(source__in=[Transaction.SOURCE_RECURRING, Transaction.SOURCE_INSTALLMENT])
        .annotate(net=NET_AMOUNT)
        .values_list("net", "currency")
    )
    amounts = [a for a in (convert(amount, cur, rate_map) for amount, cur in rows) if a is not None]
    total = sum(amounts, ZERO)
    unusual = []
    if len(amounts) >= 10:
        typical = median(amounts)
        unusual = [a for a in amounts if a > typical * 10 and a > total / 4]
    return (total - sum(unusual, ZERO)) / days, len(unusual)


def savings_plans(workspace, user, today=None):
    """El plan del mes (`goal_plan`) de cada cartera de ahorro con meta."""
    wallets = Wallet.objects.filter(
        workspace=workspace, purpose=Wallet.PURPOSE_SAVINGS, is_archived=False,
        goal_amount__gt=0,
    )
    return [goal_plan(w, today=today) for w in wallets if _is_visible(w, user)]


def month_forecast(workspace, user, today=None):
    """Con cuánto se cierra el mes a este ritmo y cuánto se puede gastar por día.

        cierre = disponible + por entrar - pagos - ahorro - ritmo x días que faltan

    `available` es el dinero propio de hoy: carteras de gasto menos lo que se debe en
    tarjetas. Por eso pagar la tarjeta no cambia el cierre, y gastar con ella sí. Una
    compra a plazo carga su total a la tarjeta el primer día: se descuentan las cuotas
    que aún no vencen y las de este mes entran en `bills`.

    `safe_daily` reparte lo que queda entre los días que faltan, contando hoy. Con
    presupuesto manda lo más estricto de los dos (`safe_daily_basis`).
    """
    today = today or timezone.localdate()
    start, end = _month_bounds(today.year, today.month)
    days_left = (end - today).days + 1
    rate_map = get_rate_map(workspace)

    wallets = {
        w.id: w for w in Wallet.objects.filter(workspace=workspace) if _is_visible(w, user)
    }
    pool = {
        w.id for w in wallets.values()
        if w.kind == Wallet.KIND_CREDIT or w.purpose == Wallet.PURPOSE_SPENDING
    }

    def base(amount, wallet_id):
        return convert(amount, wallets[wallet_id].currency, rate_map) or ZERO

    available = sum((base(wallets[i].current_balance, i) for i in pool), ZERO)
    for purchase in InstallmentPurchase.objects.filter(wallet__in=pool):
        status = installment_status(purchase, as_of=today)
        available += base(status["remaining_amount"], purchase.wallet_id)

    income = bills = savings = budget_committed = ZERO
    scheduled_savings = {}
    savings_categories = set(
        Category.objects.filter(workspace=workspace, is_savings=True).values_list("id", flat=True)
    )
    period_start = periods.period_start(today, workspace.budget_period, workspace.week_start_day)
    period_end = periods.period_end(period_start, workspace.budget_period)

    # Desde el día 1: un recurrente vencido que todavía no se registró sigue pendiente.
    for item in upcoming_scheduled(workspace, user, until=max(end, period_end), since=start):
        kind, source, target = item["kind"], item["wallet"], item["to_wallet"]
        if source not in wallets:
            continue
        amount = base(item["amount"], source)
        is_saving = item["category"] in savings_categories
        if (
            kind == "recurring" and item["type"] == "expense" and not is_saving
            and item["date"] <= period_end
        ):
            budget_committed += amount
        if item["date"] > end:
            continue
        if kind == "debt_due":
            if wallets[source].current_balance < 0:
                bills += amount
        elif kind == "installment":
            bills += amount
        elif kind != "recurring":
            continue  # Pago de tarjeta: lo que se debe ya está restado en `available`.
        elif item["type"] == "transfer":
            if source in pool and target not in pool:
                if target in wallets and wallets[target].purpose == Wallet.PURPOSE_SAVINGS:
                    savings += amount
                    scheduled_savings[target] = scheduled_savings.get(target, ZERO) + amount
                else:
                    bills += amount
            elif target in pool and source not in pool:
                income += amount
        elif source not in pool:
            continue
        elif item["type"] == "income":
            income += amount
        elif is_saving:
            savings += amount
        else:
            bills += amount

    # Lo que falta apartar para las metas, sin repetir lo ya programado.
    for plan in savings_plans(workspace, user, today=today):
        if plan["pending"]:
            pending = base(plan["pending"], plan["wallet"])
            savings += max(ZERO, pending - scheduled_savings.get(plan["wallet"], ZERO))

    pace, unusual = _daily_pace(workspace, user, pool, rate_map, today)
    free = available + income - bills - savings
    everyday = None if pace is None else pace * (days_left - 1)
    closing = None if pace is None else free - everyday

    safe_daily, basis = free / days_left, "balance"
    report = budget_vs_actual(workspace, user, period_start)
    budgeted = sum(
        (r["budgeted"] + r["provision"] for r in report["rows"] if not r["is_savings"]), ZERO
    )
    if budgeted > 0:
        left = budgeted - report["totals"]["spent"] - budget_committed
        by_budget = left / ((period_end - today).days + 1)
        if by_budget < safe_daily:
            safe_daily, basis = by_budget, "budget"

    return {
        "base_currency": workspace.base_currency,
        "month_end": end,
        "days_left": days_left,
        "available": available,
        "income": income,
        "bills": bills,
        "savings": savings,
        "daily_pace": pace,
        "everyday": everyday,
        "unusual_count": unusual,
        "closing": closing,
        "safe_daily": max(ZERO, safe_daily),
        "safe_daily_basis": basis,
    }
