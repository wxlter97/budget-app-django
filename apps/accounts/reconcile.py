"""Cuadrar una cartera: comparar lo registrado con lo que dice el banco y proponer qué
movimiento explica la diferencia. Sólo lee; quien decide qué corregir es el usuario."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from .models import Wallet
from .services import _balance_as_of, credit_card_statement

MAX_PER_REASON = 5
OTHER_WALLET_DAYS = 90


def _effect_q(wallet, effect):
    """Movimientos que le sumaron (o restaron) exactamente ``effect`` a ``wallet``."""
    from apps.transactions.models import Transaction

    if effect > 0:
        return Q(wallet=wallet, type=Transaction.TYPE_INCOME, amount=effect) | Q(
            to_wallet=wallet, type=Transaction.TYPE_TRANSFER, amount=effect
        )
    return Q(
        wallet=wallet,
        type__in=[Transaction.TYPE_EXPENSE, Transaction.TYPE_TRANSFER],
        amount=-effect,
    )


def reconcile(wallet, user, real_balance: Decimal) -> dict:
    """``difference`` es lo que hay que sumarle a lo registrado para llegar a
    ``real_balance``. Lo fechado después de hoy no cuenta: el banco todavía no lo tiene."""
    today = timezone.localdate()
    recorded = _balance_as_of(wallet, today)
    difference = real_balance - recorded
    statement = credit_card_statement(wallet, as_of=today)
    return {
        "recorded": recorded,
        "difference": difference,
        "installments_not_due": statement["installments_not_due"] if statement else Decimal("0"),
        "candidates": _candidates(wallet, user, difference, today) if difference else [],
    }


def _candidates(wallet, user, difference, today):
    from apps.email_import.models import EmailImportLog
    from apps.transactions.models import Transaction
    from apps.transactions.services import visible_transactions

    found = []

    # Lo que está por revisar todavía no cuenta en el saldo. Son todos gastos: sólo
    # explican que el banco tenga menos.
    if difference < 0:
        logs = [
            log
            for log in EmailImportLog.objects.filter(
                workspace=wallet.workspace,
                wallet=wallet,
                status=EmailImportLog.STATUS_PENDING,
                extracted_amount__isnull=False,
            ).order_by("-created_at")
            if not log.is_other_currency
        ]
        logs.sort(key=lambda log: log.extracted_amount != -difference)  # la exacta primero
        found += [
            {
                "reason": "pending_import",
                "id": log.id,
                "description": log.extracted_merchant or log.raw_email_subject,
                "date": log.extracted_date,
                "amount": log.extracted_amount,
                "type": Transaction.TYPE_EXPENSE,
                "wallet_name": wallet.name,
                "exact": log.extracted_amount == -difference,
            }
            for log in logs[:MAX_PER_REASON]
        ]

    def add(reason, queryset):
        rows = queryset.select_related("wallet", "category").order_by("-date", "-created_at")
        for txn in rows[:MAX_PER_REASON]:
            found.append({
                "reason": reason,
                "id": txn.id,
                "description": txn.description or (txn.category.name if txn.category else ""),
                "date": txn.date,
                "amount": txn.amount,
                "type": txn.type,
                "wallet_name": txn.wallet.name,
                "exact": True,
            })

    visible = visible_transactions(wallet.workspace, user).filter(date__lte=today)
    # Repetido, o que el banco nunca tuvo: sin él, cuadra.
    add("extra", visible.filter(_effect_q(wallet, -difference)))
    # Anotado al revés (gasto por ingreso): darlo vuelta mueve el saldo el doble.
    half = -difference / 2
    if half == half.quantize(Decimal("0.01")):
        add("reversed", visible.filter(_effect_q(wallet, half)).exclude(type=Transaction.TYPE_TRANSFER))
    # Es de esta cartera, pero quedó anotado en otra.
    add(
        "other_wallet",
        visible.filter(
            type=Transaction.TYPE_INCOME if difference > 0 else Transaction.TYPE_EXPENSE,
            amount=abs(difference),
            wallet__currency=wallet.currency,
            wallet__is_deleted=False,
            date__gte=today - timedelta(days=OTHER_WALLET_DAYS),
        ).exclude(wallet=wallet),
    )
    return found


def is_group(wallet) -> bool:
    return Wallet.objects.filter(parent=wallet).exists()
