"""
Ingesta de correos bancarios entrantes.

Flujo: el webhook normaliza el correo a ``(to, sender, subject, text)`` y
llama a :func:`ingest_inbound_email`, que:

1. resuelve el workspace por el token de la dirección ``import+<token>@...``;
2. busca un :class:`BankEmailSchema` activo cuyo ``sender_pattern`` (regex)
   matchee el remitente;
3. corre el parser registrado para ese banco;
4. crea un :class:`EmailImportLog` — ``pending`` si todo salió bien (queda
   esperando la confirmación manual del usuario), ``failed`` en cualquier
   otro caso, con el motivo en ``error_message``.

Solo crea una Transaction si una regla lo pide (:func:`auto_register`); si no, eso
ocurre al confirmar el log.
"""
import logging
import re
from datetime import timedelta
from urllib.parse import urlparse

import requests
from django.db import transaction as db_transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify

from apps.accounts.models import Wallet
from apps.transactions.models import Transaction
from apps.transactions.services import (
    can_use_wallet,
    find_possible_duplicates,
    merchant_rules,
    suggest_category,
)
from apps.workspaces.models import Workspace

from .bank_parsers import ParseError, get_parser
from .models import BankEmailSchema, EmailImportLog

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"\+([A-Za-z0-9_-]+)@")

# Gmail exige "verificar" una direccion de reenvio haciendo click en un link
# que manda... a esa misma direccion (nuestro webhook). Como nadie lee esa
# casilla, sin este auto-clic ningun usuario de Gmail podria activar nunca el
# reenvio automatico nativo -- lo seguimos nosotros mismos (un GET, lo mismo
# que haria un click humano) apenas detectamos el remitente de Gmail.
_GMAIL_FORWARDING_SENDER_RE = re.compile(r"forwarding-noreply@google\.com", re.IGNORECASE)
# Cuánto puede tardar el atajo (o el correo) en llegar después del otro.
SHORTCUT_WINDOW = timedelta(minutes=30)

_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def _confirm_gmail_forwarding_link(text):
    """Busca en ``text`` un link de google.com y lo sigue con un GET.

    Devuelve True si encontro y siguio un link; False si no habia ninguno
    reconocible o si el request fallo (queda como `failed` para revision).
    """
    for url in _URL_RE.findall(text or ""):
        host = urlparse(url).netloc.lower()
        if host == "google.com" or host.endswith(".google.com"):
            try:
                requests.get(url, timeout=10)
            except requests.RequestException:
                return False
            return True
    return False


class WorkspaceNotResolved(Exception):
    """La dirección de destino no corresponde a ningún workspace."""


def resolve_workspace(to_addresses):
    """Devuelve el Workspace a partir del token de ``import+<token>@dominio``.

    ``to_addresses`` puede ser un string o una lista (un correo reenviado
    suele tener varias direcciones en el ``To``).
    """
    if isinstance(to_addresses, str):
        to_addresses = [to_addresses]

    for address in to_addresses:
        match = _TOKEN_RE.search(address or "")
        if not match:
            continue
        try:
            # `iexact`, no `=`: casi todos los proveedores de correo entrante
            # (Mailgun incluido) normalizan el destinatario a minúsculas antes
            # de mandarlo, y el token guardado puede tener mayúsculas (viene
            # de `secrets.token_urlsafe`) — una comparación exacta pierde el
            # workspace real y esto se ve como un 404 "misterioso".
            return Workspace.objects.get(inbound_token__iexact=match.group(1))
        except Workspace.DoesNotExist:
            continue
    raise WorkspaceNotResolved(f"Sin workspace para {to_addresses!r}")


def _match_schema(sender):
    for schema in BankEmailSchema.objects.filter(is_active=True):
        try:
            if re.search(schema.sender_pattern, sender or "", re.IGNORECASE):
                return schema
        except re.error:
            # patrón mal escrito: tratarlo como substring literal
            if schema.sender_pattern.lower() in (sender or "").lower():
                return schema
    return None


# Encabezado que Gmail, Apple Mail y Outlook ponen arriba del correo original al
# reenviarlo a mano ("From: Banco <avisos@banco.com>", con o sin negrita o ">").
_FORWARDED_FROM_RE = re.compile(r"^[\s>*]*(?:From|De)\s*:[\s*]*(.+@.+)$", re.IGNORECASE | re.MULTILINE)


def _forwarded_sender(text):
    """El remitente original de un correo reenviado a mano, donde el ``From`` es el
    del usuario. ``None`` si no parece un reenvío."""
    match = _FORWARDED_FROM_RE.search(text or "")
    return match.group(1).strip() if match else None


def _failed(**fields):
    log = EmailImportLog.objects.create(status=EmailImportLog.STATUS_FAILED, **fields)
    notify_failed_import(log)
    return log


def ingest_inbound_email(*, to, sender, subject="", text="", workspace=None):
    if workspace is None:
        workspace = resolve_workspace(to)

    base = dict(
        workspace=workspace,
        raw_email_subject=(subject or "")[:255],
        raw_email_body=text or "",
    )

    if _GMAIL_FORWARDING_SENDER_RE.search(sender or ""):
        if _confirm_gmail_forwarding_link(text):
            return EmailImportLog.objects.create(status=EmailImportLog.STATUS_AUTO_HANDLED, **base)
        return EmailImportLog.objects.create(
            status=EmailImportLog.STATUS_FAILED,
            error_message="Correo de confirmación de reenvío de Gmail sin link reconocible.",
            **base,
        )

    schema = _match_schema(sender) or _match_schema(_forwarded_sender(text))
    if schema is None:
        return _failed(
            error_message=f"Remitente no reconocido: {sender}"[:500],
            **base,
        )

    base["bank_schema"] = schema
    parser = get_parser(slugify(schema.bank_name))
    if parser is None:
        return _failed(
            error_message=f"Sin parser para '{schema.bank_name}'."[:500],
            **base,
        )

    try:
        parsed = parser(subject, text, sender)
    except ParseError as exc:
        return _failed(
            error_message=str(exc)[:500],
            **base,
        )

    wallet = None
    if parsed.card_last4:
        # Además del `card_last4` principal, una cartera puede tener
        # plásticos adicionales (titular + adicionales de la misma cuenta,
        # ver `Wallet.extra_cards`) -- cualquiera de los dos hace caer el
        # correo en la misma cartera.
        wallet = Wallet.objects.filter(
            Q(card_last4=parsed.card_last4) | Q(extra_cards__last4=parsed.card_last4),
            workspace=workspace,
        ).first()
    if wallet is None:
        # Fallback por banco: si el correo no trae los últimos 4 dígitos (o
        # no matchean ninguna cartera) y el workspace tiene EXACTAMENTE una
        # cartera activa marcada con este banco, asumimos que es esa -- con
        # dos o más queda ambiguo y se deja sin asignar (el usuario la elige
        # a mano al confirmar).
        candidates = list(
            Wallet.objects.filter(workspace=workspace, bank_schema=schema, is_active=True)
        )
        if len(candidates) == 1:
            wallet = candidates[0]

    log = EmailImportLog.objects.create(
        status=EmailImportLog.STATUS_PENDING,
        wallet=wallet,
        extracted_amount=parsed.amount,
        extracted_currency=parsed.currency,
        extracted_merchant=(parsed.merchant or "")[:255],
        extracted_date=parsed.date,
        extracted_last4=parsed.card_last4 or "",
        **base,
    )
    if not _settle_with_shortcut(log) and not auto_register(log):
        notify_pending_import(log)
    return log


def auto_register(log):
    """Registra la candidata sin que nadie la confirme, si su regla lo pide (`auto_by`).
    Con cualquier duda (repetida, otra moneda, falta un dato) devuelve False y queda por
    revisar, como siempre."""
    from apps.billing.services import has_feature_for_workspace
    from apps.common.services import disabled_modules

    wallet = log.wallet
    if (
        wallet is None
        or log.extracted_amount is None
        or log.extracted_date is None
        or log.is_other_currency
        or wallet.children.filter(is_deleted=False).exists()
        or "email_import" in disabled_modules()
        or not has_feature_for_workspace(log.workspace, "import_email")
    ):
        return False

    rules = merchant_rules(log.workspace)
    members = {
        m.user_id: m.user
        for m in log.workspace.memberships.filter(is_deleted=False).select_related("user")
    }
    for user_id in {r.auto_by_id for r in rules if r.auto_by_id in members}:
        user = members[user_id]
        # Lo que esa persona vería sugerido: si gana otra regla, no es ésta la que decide.
        guess = suggest_category(
            workspace=log.workspace, txn_type=Transaction.TYPE_EXPENSE,
            merchant=log.extracted_merchant, rules=rules, user=user, wallet=wallet,
            card_last4=log.extracted_last4, amount=log.extracted_amount,
        )
        if guess.rule is None or guess.rule.auto_by_id != user_id:
            continue
        if not can_use_wallet(wallet, user) or find_possible_duplicates(
            wallet=wallet, amount=log.extracted_amount, date=log.extracted_date
        ).exists():
            return False
        try:
            with db_transaction.atomic():
                log.auto_registered = True
                log.save(update_fields=["auto_registered", "updated_at"])
                txn = register_import(
                    log, user, wallet=wallet, category=guess.category, to_wallet=guess.to_wallet,
                    amount=log.extracted_amount, date=log.extracted_date,
                    description=log.extracted_merchant,
                )
        except Exception:
            # El correo no se puede perder por esto: queda por revisar.
            logger.exception("No se pudo registrar sola la importación %s", log.id)
            log.refresh_from_db()
            return False
        _notify_registered(log, txn)
        return True
    return False


def undo_auto_register(log):
    """Borra lo que se registró solo y lo deja por revisar. Devuelve False si ya no hay
    nada que deshacer (se borró o se dividió a mano)."""
    from apps.notifications.models import Notification
    from apps.notifications.services import resolve_notifications

    with db_transaction.atomic():
        log = EmailImportLog.objects.select_for_update().get(pk=log.pk)
        txn = Transaction.objects.filter(pk=log.resulting_transaction_id).first()
        if not log.auto_registered or txn is None:
            return False
        txn.soft_delete()
        log.auto_registered = False
        log.resulting_transaction = None
        log.status = EmailImportLog.STATUS_PENDING
        log.save(
            update_fields=["auto_registered", "resulting_transaction", "status", "updated_at"]
        )
    resolve_notifications(Notification.KIND_IMPORT_REGISTERED, log.id)
    return True


def claim_auto_registered(*, wallet, amount):
    """El correo le ganó al atajo y ya se registró solo: es la misma compra. Pasa a ser la
    del atajo, así una segunda compra igual ya no la encuentra."""
    log = (
        EmailImportLog.objects.filter(
            wallet=wallet, auto_registered=True, extracted_amount=amount,
            created_at__gte=timezone.now() - SHORTCUT_WINDOW,
            resulting_transaction__is_deleted=False,
            resulting_transaction__source=Transaction.SOURCE_EMAIL_IMPORT,
        )
        .select_related("resulting_transaction")
        .order_by("created_at")
        .first()
    )
    if log is None:
        return None
    txn = log.resulting_transaction
    txn.source = Transaction.SOURCE_QUICK_ADD
    txn.save(update_fields=["source", "updated_at"])
    return txn


def _settle(log, txn):
    log.status = EmailImportLog.STATUS_CONFIRMED
    log.resulting_transaction = txn
    log.save(update_fields=["status", "resulting_transaction", "updated_at"])


def _settle_with_shortcut(log):
    """La compra ya la registró el atajo al pagar: el correo es la misma, no otra por
    revisar. Cada gasto sólo salda un correo, así que una segunda compra igual sí queda
    pendiente."""
    if log.wallet is None or log.is_other_currency:
        return False
    txn = find_possible_duplicates(
        wallet=log.wallet, amount=log.extracted_amount, date=log.extracted_date
    ).filter(source=Transaction.SOURCE_QUICK_ADD, import_log__isnull=True).last()
    if txn is None:
        return False
    _settle(log, txn)
    return True


def settle_email_with(txn):
    """Al revés: el correo llegó unos segundos antes que el atajo. Sólo mira los recién
    llegados, para no saldar uno de otra compra igual."""
    log = next(
        (
            log
            for log in EmailImportLog.objects.filter(
                workspace=txn.wallet.workspace,
                wallet=txn.wallet,
                bank_schema__isnull=False,
                status=EmailImportLog.STATUS_PENDING,
                extracted_amount=txn.amount,
                created_at__gte=timezone.now() - SHORTCUT_WINDOW,
            ).order_by("created_at")
            if not log.is_other_currency
        ),
        None,
    )
    if log is not None:
        _settle(log, txn)
        resolve_pending_notification(log)


def import_source(log):
    return Transaction.SOURCE_QUICK_ADD if log.is_from_shortcut else Transaction.SOURCE_EMAIL_IMPORT


def register_import(log, user, *, wallet, category, amount, date, description, to_wallet=None):
    """Crea la transacción de una importación pendiente y la da por confirmada. Con
    `to_wallet` es una transferencia; si no, el tipo sale de la categoría."""
    txn = Transaction.objects.create(
        type=Transaction.TYPE_TRANSFER if to_wallet else category.type,
        wallet=wallet, to_wallet=to_wallet, category=category, amount=amount,
        description=description, date=date, created_by=user, source=import_source(log),
    )
    link_import(log, txn)
    return txn


def link_import(log, txn):
    """Da por confirmada la importación con la transacción que salió de ella."""
    log.resulting_transaction = txn
    log.wallet = txn.wallet
    log.status = EmailImportLog.STATUS_CONFIRMED
    log.save(update_fields=["resulting_transaction", "wallet", "status", "updated_at"])


def resolve_pending_notification(log):
    """Saca del centro de notificaciones (de TODOS los miembros que la tenían) el
    "por revisar" de `log`, confirmado o rechazado."""
    from apps.notifications.models import Notification
    from apps.notifications.services import resolve_notifications

    resolve_notifications(Notification.KIND_EMAIL_IMPORT_PENDING, log.id)


def visible_import_logs(queryset, workspace, user):
    """Lo de una cartera privada sólo lo ve su dueño, como sus transacciones."""
    return queryset.filter(workspace=workspace).filter(
        Q(wallet__isnull=True)
        | Q(wallet__visibility=Wallet.VISIBILITY_SHARED)
        | Q(wallet__owner=user)
    )


def _members_who_see(log):
    """Los miembros que pueden ver la cartera de `log` (no hay un dueño único)."""
    from apps.workspaces.models import Membership

    members = Membership.objects.filter(
        workspace=log.workspace, is_deleted=False
    ).select_related("user")
    if log.wallet and log.wallet.visibility == Wallet.VISIBILITY_PRIVATE:
        members = members.filter(user=log.wallet.owner)
    return [m.user for m in members]


def _what(log):
    """"PUMA: 25.00 USD"."""
    from apps.notifications.services import _money_text

    what = log.extracted_merchant or log.raw_email_subject or "Nuevo movimiento"
    if log.extracted_amount is None:
        return what
    currency = log.extracted_currency or (log.wallet.currency if log.wallet else "")
    return f"{what}: {_money_text(log.extracted_amount, currency).strip()}"


def _notify_import(log, user, *, kind, title, body, push=True):
    """En el centro de notificaciones y, si no lo apagó, por push."""
    from apps.notifications.services import _get_preference, notify_user, push_later

    data = {"type": kind, "workspace": str(log.workspace_id), "log_id": str(log.id)}
    body = body[:500]
    notify_user(
        user, kind=kind, title=title, body=body, workspace=log.workspace, data=data,
        related_object_id=log.id,
    )
    if push and _get_preference(user).push_imports:
        push_later(user, workspace=log.workspace, title=title, body=body, data=data)


def notify_pending_import(log, title="Correo bancario por revisar"):
    """Lo del atajo no lleva push porque el propio iPhone ya avisa al pagar."""
    # Import diferido: evita el ciclo apps.email_import <-> apps.notifications.
    from apps.notifications.models import Notification

    for user in _members_who_see(log):
        _notify_import(
            log, user, kind=Notification.KIND_EMAIL_IMPORT_PENDING, title=title,
            body=f"{_what(log)} — {log.workspace.name}", push=not log.is_from_shortcut,
        )


def _notify_registered(log, txn):
    from apps.notifications.models import Notification

    for user in _members_who_see(log):
        where = txn.category.name if txn.category else ""
        # El nombre de una cartera privada sólo lo ve su dueño.
        if txn.to_wallet and can_use_wallet(txn.to_wallet, user):
            where = f"{txn.wallet.name} → {txn.to_wallet.name}" + (f", {where}" if where else "")
        _notify_import(
            log, user, kind=Notification.KIND_IMPORT_REGISTERED, title="Registrado solo",
            body=" · ".join(filter(None, [_what(log), where])),
        )


def notify_failed_import(log):
    """Un correo que no se pudo leer puede ser una compra que se pierde (p. ej. el banco
    cambió el formato). Uno por banco y día: del mismo remitente también llegan avisos que
    no son compras."""
    from apps.notifications.models import NotificationLog
    from apps.notifications.services import _mark_sent

    source = log.bank_schema_id or "desconocido"
    dedupe_key = f"{log.workspace_id}:{source}:{timezone.localdate().isoformat()}"
    bank = log.bank_schema.bank_name if log.bank_schema else "Remitente desconocido"
    for user in _members_who_see(log):
        if _mark_sent(user, log.workspace, NotificationLog.KIND_IMPORT_FAILED, dedupe_key):
            continue
        _notify_import(
            log, user, kind=NotificationLog.KIND_IMPORT_FAILED,
            title="No se pudo leer un correo del banco",
            body=f"{bank}: «{log.raw_email_subject or 'sin asunto'}». "
            "Si era una compra, registrala a mano.",
        )
