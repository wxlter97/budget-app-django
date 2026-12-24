"""El dinero en cuenta día a día, y cómo repartir un ingreso cuando llega."""
import datetime as dt
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

from apps.accounts.models import Wallet
from apps.accounts.services import _payment_due_date, statement_cycle, unbilled_activity
from apps.workspaces.currency import convert, get_rate_map

from .planning import _daily_pace, savings_plans
from .services import upcoming_scheduled

ZERO = Decimal("0")
CENT = Decimal("0.01")
HORIZON_DAYS = 30


def _wallets(workspace, user):
    return {
        w.id: w for w in Wallet.objects.filter(workspace=workspace, is_archived=False)
        if w.visibility == Wallet.VISIBILITY_SHARED or w.owner_id == user.id
    }


def _is_cash(wallet):
    return wallet.purpose == Wallet.PURPOSE_SPENDING and wallet.kind != Wallet.KIND_CREDIT


def cash_events(workspace, user, until, today=None):
    """Lo programado que entra o sale de las cuentas de gasto, desde hoy hasta `until`.

    Una compra con tarjeta no cuenta: lo que sale es el pago de la tarjeta, el del último
    estado y, si vence antes de `until`, lo que ya se lleva comprado del siguiente. Lo
    vencido sin registrar se cuenta hoy."""
    today = today or timezone.localdate()
    rate_map = get_rate_map(workspace)
    wallets = _wallets(workspace, user)
    cash = {i for i, w in wallets.items() if _is_cash(w)}
    events, owed = [], []
    # Lo que ya hay programado para pagar cada tarjeta o deuda, por cartera.
    scheduled = defaultdict(list)

    def add(date, amount, wallet, item, **extra):
        value = convert(amount, wallets[wallet].currency, rate_map)
        if value:
            events.append({
                "date": max(date, today), "amount": value, "kind": item["kind"],
                "description": item["description"], "to_wallet": item.get("to_wallet"),
                "estimated": False, **extra,
            })

    for item in upcoming_scheduled(workspace, user, until=until, since=today.replace(day=1)):
        source, target = item["wallet"], item["to_wallet"]
        if source not in wallets or item["kind"] == "installment":
            continue
        if item["kind"] in ("card_payment", "debt_due"):
            if item["kind"] == "card_payment" or wallets[source].current_balance < 0:
                owed.append({**item, "estimated": False})
        elif item["type"] == "transfer":
            if source in cash and target not in cash:
                add(item["date"], -item["amount"], source, item)
                scheduled[target].append([item["date"], item["amount"], source])
            elif target in cash and source not in cash:
                add(item["date"], item["amount"], source, item)
        elif source in cash:
            sign = 1 if item["type"] == "income" else -1
            add(item["date"], sign * item["amount"], source, item)

    for card in wallets.values():
        if card.kind != Wallet.KIND_CREDIT or not (card.billing_cycle_day and card.payment_due_day):
            continue
        unbilled = unbilled_activity(card, as_of=today)
        due = _payment_due_date(card, unbilled["next_cutoff_date"])
        if due > until:
            continue
        cutoff = unbilled["since"] - dt.timedelta(days=1)
        cycle = statement_cycle(card, cutoff, as_of=today)
        overpaid = max(ZERO, cycle["paid_since_cutoff"] - cycle["statement_balance"])
        amount = unbilled["total"] - overpaid
        if amount > 0:
            owed.append({
                "date": due, "kind": "card_payment", "wallet": card.id, "amount": amount,
                "description": f"Pago de tarjeta · {card.name}", "estimated": True,
            })

    # Lo programado hacia una tarjeta ya se restó: del pago sólo falta la diferencia.
    for item in sorted(owed, key=lambda i: i["date"]):
        left = item["amount"]
        for payment in scheduled[item["wallet"]]:
            if payment[0] > max(item["date"], today) or payment[1] <= 0:
                continue
            paid = convert(payment[1], wallets[payment[2]].currency, rate_map)
            per_unit = convert(Decimal("1"), wallets[item["wallet"]].currency, rate_map)
            if not paid or not per_unit:
                continue
            used = min(left, paid / per_unit)
            left -= used
            payment[1] -= payment[1] * (used * per_unit / paid)
        add(item["date"], -left, item["wallet"], item, estimated=item["estimated"])

    events.sort(key=lambda e: (e["date"], e["amount"]))
    return cash, events


def daily_balance(workspace, user, days=HORIZON_DAYS, today=None):
    """Cuánto habría en las cuentas de gasto al final de cada día, contando lo programado
    y el gasto diario de siempre, para ver si alcanza hasta el próximo ingreso."""
    today = today or timezone.localdate()
    until = today + dt.timedelta(days=days)
    rate_map = get_rate_map(workspace)
    cash, events = cash_events(workspace, user, until, today=today)
    wallets = _wallets(workspace, user)
    balance = start = sum(
        (convert(wallets[i].current_balance, wallets[i].currency, rate_map) or ZERO for i in cash), ZERO
    )
    pace, _ = _daily_pace(workspace, user, cash, rate_map, today)
    by_date = defaultdict(list)
    for event in events:
        by_date[event["date"]].append(event)

    points = []
    for offset in range(days + 1):
        date = today + dt.timedelta(days=offset)
        balance += sum((e["amount"] for e in by_date[date]), ZERO)
        if offset:
            balance -= pace or ZERO
        points.append({
            "date": date, "balance": balance.quantize(CENT, ROUND_HALF_UP), "events": by_date[date],
        })
    income = next((e for e in events if e["amount"] > 0 and e["date"] > today), None)
    return {
        "base_currency": workspace.base_currency,
        "start_balance": start,
        "daily_pace": pace,
        "days": points,
        "lowest": min(points, key=lambda p: p["balance"]),
        "first_negative": next((p["date"] for p in points if p["balance"] < 0), None),
        "next_income": income,
    }


def split_income(workspace, user, amount, today=None):
    """Cómo repartir `amount`: primero lo que hay que pagar hasta el próximo ingreso,
    después lo extra del plan de deudas y las metas de ahorro. El resto queda libre."""
    from .closing import active_debt_plan

    today = today or timezone.localdate()
    _, ahead = cash_events(workspace, user, today + dt.timedelta(days=45), today=today)
    income = next((e for e in ahead if e["amount"] > 0 and e["date"] > today), None)
    until = income["date"] - dt.timedelta(days=1) if income else today + dt.timedelta(days=HORIZON_DAYS)
    bills = [
        {**e, "amount": -e["amount"]} for e in ahead if e["amount"] < 0 and e["date"] <= until
    ]
    bills_total = sum((b["amount"] for b in bills), ZERO)
    already = defaultdict(Decimal)
    for bill in bills:
        if bill["to_wallet"]:
            already[bill["to_wallet"]] += bill["amount"]

    left = max(ZERO, amount - bills_total)
    transfers = []

    def give(wallet, name, kind, wanted):
        nonlocal left
        part = min(left, max(ZERO, wanted)).quantize(CENT, ROUND_HALF_UP)
        left -= part
        transfers.append({"wallet": wallet, "name": name, "kind": kind, "amount": part, "wanted": wanted})

    base = workspace.base_currency
    wallets = _wallets(workspace, user)
    plan = active_debt_plan(workspace, user)
    # Con el pago extra ya programado, está entre los pagos.
    if plan and plan["extra"] > 0 and not plan["recurring"] and plan["target"]:
        target = plan["target"]
        if wallets[target["wallet"]].currency == base:
            give(target["wallet"], target["name"], "debt", plan["extra"])
    pending = {p["wallet"]: p["pending"] or ZERO for p in savings_plans(workspace, user, today=today)}
    savings = [
        w for w in wallets.values() if w.purpose == Wallet.PURPOSE_SAVINGS and w.currency == base
    ]
    for wallet in sorted(savings, key=lambda w: (-pending.get(w.id, ZERO), w.sort_order, w.name)):
        give(wallet.id, wallet.name, "savings",
             max(ZERO, pending.get(wallet.id, ZERO) - already[wallet.id]))

    days = (until - today).days + 1
    return {
        "base_currency": base,
        "amount": amount,
        "until": until,
        "days": days,
        "next_income": income["date"] if income else None,
        "bills": bills,
        "bills_total": bills_total,
        "shortfall": max(ZERO, bills_total - amount),
        "transfers": transfers,
        "free": left,
    }

