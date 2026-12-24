from decimal import Decimal

from django.core import exceptions as django_exceptions
from django.db import transaction as db_transaction
from django.db.models import Count
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.common.api import HasWorkspaceMembership
from apps.transactions.models import Category, Transaction
from apps.email_import.models import EmailImportLog
from apps.email_import.services import (
    claim_auto_registered,
    notify_pending_import,
    register_import,
    resolve_pending_notification,
    settle_email_with,
)
from apps.transactions.services import (
    find_possible_duplicates,
    suggest_category,
    visible_transactions,
)

from .authentication import PersonalAccessTokenAuthentication
from .models import PersonalAccessToken
from .parsing import notification_currency, parse_amount, parse_currency, parse_notification

AUTO_CATEGORY = "auto"
MAX_AMOUNT = Decimal(10) ** 12
PENDING_DETAIL = {
    "category": "Quedó en Importaciones para que elijas la categoría.",
    "duplicate": "Hay un gasto igual en estas fechas. Quedó en Importaciones para que lo revises.",
    "currency": "Fue en otra moneda. Quedó en Importaciones para que pongas el monto.",
}


# ---------------------------------------------------------------------------
# Gestión de tokens (JWT normal, desde la app — Herramientas → Atajos)
# ---------------------------------------------------------------------------
class PersonalAccessTokenSerializer(serializers.ModelSerializer):
    wallet_name = serializers.CharField(source="wallet.name", read_only=True)
    # Sólo viene poblado justo en la respuesta de `create()` (ver más abajo);
    # ni siquiera el dueño puede volver a leer el valor real después de esto.
    token = serializers.SerializerMethodField()

    class Meta:
        model = PersonalAccessToken
        fields = (
            "id", "name", "wallet", "wallet_name", "prefix", "token",
            "last_used_at", "created_at",
        )
        read_only_fields = ("id", "prefix", "token", "last_used_at", "created_at")

    def get_token(self, obj) -> str | None:
        return getattr(obj, "_raw_token", None)

    def validate_wallet(self, wallet):
        if wallet.workspace_id != self.context["workspace"].id:
            raise serializers.ValidationError("La cartera es de otro workspace.")
        return wallet

    def create(self, validated_data):
        instance, raw = PersonalAccessToken.issue(
            user=self.context["request"].user,
            workspace=self.context["workspace"],
            wallet=validated_data["wallet"],
            name=validated_data["name"],
        )
        instance._raw_token = raw
        return instance


@extend_schema(tags=["quick-add"])
class PersonalAccessTokenViewSet(
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """
    Tokens personales para clientes externos (Atajos de Apple Shortcuts).
    Cada usuario sólo ve y borra los suyos propios dentro del workspace activo.
    """

    serializer_class = PersonalAccessTokenSerializer
    permission_classes = [IsAuthenticated, HasWorkspaceMembership]
    # Sin filtrar: sólo para que drf-spectacular derive el modelo sin invocar
    # get_queryset() (que necesita request.workspace, ausente al introspectar
    # el schema). El filtrado real por usuario/workspace vive abajo.
    queryset = PersonalAccessToken.objects.all()

    def get_queryset(self):
        return PersonalAccessToken.objects.filter(
            workspace=self.request.workspace, user=self.request.user
        ).select_related("wallet")

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["workspace"] = self.request.workspace
        return context

    def perform_create(self, serializer):
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "quick_add")
        serializer.save()

    def perform_destroy(self, instance):
        # Borrado real, no soft-delete: un token revocado no tiene "papelera".
        instance.delete()


# ---------------------------------------------------------------------------
# Alta rápida (el POST que hace el Atajo)
# ---------------------------------------------------------------------------
def _find_category(*, workspace, txn_type, requested):
    """La ``Category`` con ese id o nombre exacto, o ``None``."""
    assignable = Category.objects.filter(
        workspace=workspace, type=txn_type, parent__isnull=False
    )

    try:
        match = assignable.filter(pk=requested).first()
    except (ValueError, django_exceptions.ValidationError):
        match = None
    return match or assignable.filter(name__iexact=requested).first()


MAX_CATEGORY_OPTIONS = 4  # los botones que muestra un aviso del iPhone


def _category_options(token, *, txn_type, exclude=None):
    """Las categorías que más usa esta persona, para elegir otra desde el aviso."""
    used = list(
        visible_transactions(token.workspace, token.user)
        .filter(
            type=txn_type,
            category__is_deleted=False,
            category__parent__isnull=False,
            category__is_savings=False,
            date__gte=timezone.localdate() - timezone.timedelta(days=180),
        )
        .exclude(category=exclude)
        .values("category", "category__name")
        .annotate(n=Count("id"))
        .order_by("-n", "category__name")[:MAX_CATEGORY_OPTIONS]
    )
    return [{"id": c["category"], "name": c["category__name"]} for c in used]


class CategoryOptionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class QuickAddSerializer(serializers.Serializer):
    # Texto y no `DecimalField`: el iPhone manda «$12.50».
    amount = serializers.CharField(max_length=40, required=False, allow_blank=True)
    merchant = serializers.CharField(max_length=255, required=False, allow_blank=True)
    # En vez de monto y comercio, una notificación tal cual llegó: se leen del texto.
    title = serializers.CharField(max_length=255, required=False, default="", allow_blank=True)
    text = serializers.CharField(max_length=2000, required=False, default="", allow_blank=True)
    # Id de categoría, nombre exacto, o "auto" (default) para adivinar por comercio.
    category = serializers.CharField(required=False, default=AUTO_CATEGORY, allow_blank=True)
    type = serializers.ChoiceField(
        choices=[Transaction.TYPE_EXPENSE, Transaction.TYPE_INCOME],
        default=Transaction.TYPE_EXPENSE,
    )
    date = serializers.DateField(required=False)
    # Lo genera el cliente y queda como id de lo que se cree: reenviar el mismo gasto
    # (se cortó la red y no se supo si llegó) devuelve el que ya existe.
    client_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        attrs["currency"] = parse_currency(attrs.get("amount"))
        if attrs["title"] or attrs["text"]:
            amount, merchant = parse_notification(attrs["title"], attrs["text"])
            attrs["from_notification"] = True
            attrs["merchant"] = attrs.get("merchant") or merchant
            attrs["currency"] = attrs["currency"] or notification_currency(attrs["title"], attrs["text"])
            attrs["amount"] = parse_amount(attrs.get("amount")) or amount
            return attrs
        attrs["from_notification"] = False
        attrs["amount"] = parse_amount(attrs.get("amount"))
        if not attrs["amount"]:
            raise ValidationError({"amount": "Falta un monto mayor que 0."})
        if attrs["amount"] >= MAX_AMOUNT:
            raise ValidationError({"amount": "El monto es demasiado grande."})
        if not attrs.get("merchant"):
            raise ValidationError({"merchant": "Falta el comercio."})
        return attrs


class QuickAddResultSerializer(serializers.Serializer):
    transaction_id = serializers.UUIDField()
    category = serializers.CharField()
    category_id = serializers.UUIDField(allow_null=True)
    category_guessed = serializers.BooleanField()
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    wallet = serializers.CharField()
    # Otras categorías posibles, para corregirla sin abrir la app.
    options = CategoryOptionSerializer(many=True)


def _registered(token, txn, status):
    return Response(
        {
            "transaction_id": txn.id,
            # En una transferencia, a dónde fue: el aviso del iPhone dice «$12 en …».
            "category": (txn.to_wallet or txn.category).name,
            "category_id": txn.category_id,
            "category_guessed": txn.category_guessed,
            "amount": txn.amount,
            "wallet": txn.wallet.name,
            "options": (
                [] if txn.to_wallet
                else _category_options(token, txn_type=txn.type, exclude=txn.category_id)
            ),
        },
        status=status,
    )


def _pending(token, log, reason):
    return Response(
        {
            "status": "pending",
            "reason": reason,
            "detail": PENDING_DETAIL[reason],
            "import_id": log.id,
            "options": (
                _category_options(token, txn_type=Transaction.TYPE_EXPENSE)
                if reason == "category" else []
            ),
        },
        status=202,
    )


@extend_schema(
    tags=["quick-add"],
    request=QuickAddSerializer,
    responses={201: QuickAddResultSerializer},
)
class QuickAddView(APIView):
    """
    Alta rápida de una transacción desde un cliente externo (el Atajo de
    Apple Shortcuts que lee la notificación de Apple Pay). Autenticación por
    ``PersonalAccessToken`` — se genera en Herramientas → Atajos; ese mismo
    token trae fijos el workspace y la cartera, así el body sólo necesita
    monto y comercio.

    También acepta una notificación completa (``title`` y ``text``), de la que
    lee el monto y el comercio.

    Sin ``category`` (o con ``"auto"``) la adivina. Un gasto no se pierde nunca: si no
    puede adivinarla, si parece repetido o si es en otra moneda, queda pendiente en la
    bandeja de importaciones y responde 202 con el motivo en ``reason``. Una
    ``category`` que no existe responde 400 con la lista de categorías.
    """

    authentication_classes = [PersonalAccessTokenAuthentication]
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "quick_add"

    def post(self, request):
        from apps.billing.services import require_feature_for_workspace

        serializer = QuickAddSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        token: PersonalAccessToken = request.quickadd_token
        workspace = token.workspace
        wallet = token.wallet
        txn_type = data["type"]

        # Re-chequeado acá y no sólo al crear el token: si el workspace bajó
        # a Free después (venció la suscripción), un token viejo no debe
        # seguir funcionando.
        require_feature_for_workspace(workspace, "quick_add")

        if data["amount"] is None or not 0 < data["amount"] < MAX_AMOUNT:
            # Una app también avisa cosas sin monto (promociones, inicios de sesión).
            return Response({"status": "ignored", "detail": "La notificación no trae un monto."})

        client_id = data.get("client_id")
        if client_id:
            replay = self._already_received(token, client_id)
            if replay is not None:
                return replay

        requested = data.get("category") or AUTO_CATEGORY
        guessed = False
        to_wallet = None
        if requested == AUTO_CATEGORY:
            suggestion = suggest_category(
                workspace=workspace, txn_type=txn_type, merchant=data["merchant"],
                user=token.user, wallet=wallet,
                amount=data["amount"] if data["currency"] in ("", wallet.currency) else None,
            )
            category, to_wallet = suggestion.category, suggestion.to_wallet
            guessed = not suggestion.is_clear
            # Un aviso con monto puede no ser una compra (un abono, una promoción):
            # sólo se registra solo si el comercio ya es conocido.
            if data["from_notification"] and not suggestion.is_clear:
                category = None
        else:
            category = _find_category(
                workspace=workspace, txn_type=txn_type, requested=requested
            )
        # La bandeja sólo registra gastos: un ingreso sin categoría pide elegirla.
        is_expense = txn_type == Transaction.TYPE_EXPENSE
        if category is None and not (is_expense and requested == AUTO_CATEGORY):
            options = Category.objects.filter(
                workspace=workspace, type=txn_type, parent__isnull=False
            ).values("id", "name")
            raise ValidationError({
                "category": "No pude adivinar la categoría — elegí una y reintentá con su id.",
                "categories": list(options),
            })

        date = data.get("date") or timezone.localdate()
        if data["currency"] and data["currency"] != wallet.currency:
            if not is_expense:
                raise ValidationError({"amount": f"La cartera está en {wallet.currency}."})
            return self._leave_pending(token, data, date, "currency")

        duplicate = find_possible_duplicates(wallet=wallet, amount=data["amount"], date=date).first()
        if duplicate is not None and is_expense:
            claimed = claim_auto_registered(wallet=wallet, amount=data["amount"])
            if claimed is not None:
                return _registered(token, claimed, status=200)
            # Dos cafés iguales son dos gastos: que lo decida quien pagó.
            return self._leave_pending(token, data, date, "duplicate")
        if duplicate is not None:
            return Response(
                {
                    "error": "duplicate",
                    "detail": "Ya existe una transacción igual (misma cartera, monto y fecha cercana).",
                    "transaction_id": duplicate.id,
                },
                status=409,
            )

        if category is None and to_wallet is None:
            return self._leave_pending(token, data, date, "category")

        txn = Transaction.objects.create(
            **({"id": client_id} if client_id else {}),
            type=Transaction.TYPE_TRANSFER if to_wallet else txn_type,
            wallet=wallet,
            to_wallet=to_wallet,
            category=category,
            amount=data["amount"],
            currency=wallet.currency,
            description=data["merchant"],
            date=date,
            created_by=token.user,
            source=Transaction.SOURCE_QUICK_ADD,
            category_guessed=guessed,
        )
        if is_expense:
            settle_email_with(txn)
        return _registered(token, txn, status=201)

    def _already_received(self, token, client_id):
        """Lo que se respondió la primera vez, aunque después se haya borrado."""
        txn = Transaction.all_objects.filter(id=client_id).select_related("wallet", "category").first()
        log = None if txn else EmailImportLog.all_objects.filter(id=client_id).first()
        if txn is None and log is None:
            return None
        if (txn.wallet if txn else log).workspace_id != token.workspace_id:
            raise ValidationError({"client_id": "Ya está en uso."})
        return _registered(token, txn, status=200) if txn else _pending(token, log, "category")

    def _leave_pending(self, token, data, date, reason):
        client_id = data.get("client_id")
        # Sin `client_id` no se distingue otra compra igual del mismo aviso enviado dos veces.
        pending = None if client_id else EmailImportLog.objects.filter(
            workspace=token.workspace,
            wallet=token.wallet,
            status=EmailImportLog.STATUS_PENDING,
            extracted_amount=data["amount"],
            extracted_merchant=data["merchant"],
            extracted_date=date,
        ).first()
        if pending is None:
            pending = EmailImportLog.objects.create(
                **({"id": client_id} if client_id else {}),
                workspace=token.workspace,
                wallet=token.wallet,
                raw_email_subject=data["title"] or "Atajo del iPhone",
                raw_email_body=data["text"],
                extracted_amount=data["amount"],
                extracted_currency=data["currency"] if reason == "currency" else "",
                extracted_merchant=data["merchant"],
                extracted_date=date,
            )
            notify_pending_import(pending, title="Gasto por revisar")
        return _pending(token, pending, reason)


class QuickAddCategorySerializer(serializers.Serializer):
    category = serializers.UUIDField()


@extend_schema(
    tags=["quick-add"],
    request=QuickAddCategorySerializer,
    responses={200: QuickAddResultSerializer},
)
class QuickAddCategoryView(APIView):
    """
    La categoría elegida en el aviso del iPhone, sin abrir la app. ``id`` es el del gasto
    registrado o el de la importación pendiente (que con esto queda registrada). El token
    sólo alcanza a lo que entró por el alta rápida en su propia cartera.
    """

    authentication_classes = [PersonalAccessTokenAuthentication]
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "quick_add"

    def post(self, request, pk):
        from apps.billing.services import require_feature_for_workspace

        serializer = QuickAddCategorySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token: PersonalAccessToken = request.quickadd_token
        require_feature_for_workspace(token.workspace, "quick_add")

        with db_transaction.atomic():
            log = (
                EmailImportLog.objects.select_for_update()
                .filter(id=pk, wallet=token.wallet, bank_schema__isnull=True)
                .first()
            )
            txn_id = log.resulting_transaction_id if log else pk
            txn = Transaction.objects.filter(
                id=txn_id, wallet=token.wallet, source=Transaction.SOURCE_QUICK_ADD
            ).first() if txn_id else None
            is_pending = log is not None and log.status == EmailImportLog.STATUS_PENDING
            if txn is None and not is_pending:
                raise NotFound("Ese gasto ya no está.")

            category = Category.objects.filter(
                workspace=token.workspace,
                type=txn.type if txn else Transaction.TYPE_EXPENSE,
                parent__isnull=False,
                id=serializer.validated_data["category"],
            ).first()
            if category is None:
                raise ValidationError({"category": "Esa categoría ya no existe."})

            if txn is not None:
                txn.category = category
                txn.category_guessed = False
                txn.save()
                return _registered(token, txn, status=200)

            if log.is_other_currency:
                return _pending(token, log, "currency")
            if find_possible_duplicates(
                wallet=log.wallet, amount=log.extracted_amount, date=log.extracted_date
            ).exists():
                return _pending(token, log, "duplicate")
            txn = register_import(
                log, token.user, wallet=log.wallet, category=category,
                amount=log.extracted_amount, date=log.extracted_date,
                description=log.extracted_merchant,
            )
            resolve_pending_notification(log)
            return _registered(token, txn, status=200)
