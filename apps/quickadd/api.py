from decimal import Decimal

from django.core import exceptions as django_exceptions
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.common.api import HasWorkspaceMembership
from apps.transactions.models import Category, Transaction
from apps.email_import.models import EmailImportLog
from apps.email_import.services import notify_pending_import
from apps.transactions.services import find_possible_duplicates, suggest_category

from .authentication import PersonalAccessTokenAuthentication
from .models import PersonalAccessToken
from .parsing import parse_amount, parse_notification

AUTO_CATEGORY = "auto"
MAX_AMOUNT = Decimal(10) ** 12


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

    def validate(self, attrs):
        if attrs["title"] or attrs["text"]:
            amount, merchant = parse_notification(attrs["title"], attrs["text"])
            attrs["from_notification"] = True
            attrs["merchant"] = attrs.get("merchant") or merchant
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
    category_id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    wallet = serializers.CharField()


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

    Sin ``category`` (o con ``"auto"``) la adivina. Si no puede, el gasto no se
    pierde: queda pendiente en la bandeja de importaciones y responde 202. Una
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

        requested = data.get("category") or AUTO_CATEGORY
        if requested == AUTO_CATEGORY:
            suggestion = suggest_category(
                workspace=workspace, txn_type=txn_type, merchant=data["merchant"]
            )
            category = suggestion.category
            # Un aviso con monto puede no ser una compra (un abono, una promoción):
            # sólo se registra solo si el comercio ya es conocido.
            if data["from_notification"] and not suggestion.is_clear:
                category = None
        else:
            category = _find_category(
                workspace=workspace, txn_type=txn_type, requested=requested
            )
        # La bandeja sólo registra gastos: un ingreso sin categoría pide elegirla.
        to_inbox = requested == AUTO_CATEGORY and txn_type == Transaction.TYPE_EXPENSE
        if category is None and not to_inbox:
            options = Category.objects.filter(
                workspace=workspace, type=txn_type, parent__isnull=False
            ).values("id", "name")
            raise ValidationError({
                "category": "No pude adivinar la categoría — elegí una y reintentá con su id.",
                "categories": list(options),
            })

        date = data.get("date") or timezone.localdate()
        duplicate = find_possible_duplicates(wallet=wallet, amount=data["amount"], date=date).first()
        if duplicate is not None:
            return Response(
                {
                    "error": "duplicate",
                    "detail": "Ya existe una transacción igual (misma cartera, monto y fecha cercana).",
                    "transaction_id": duplicate.id,
                },
                status=409,
            )

        if category is None:
            return self._leave_pending(token, data, date)

        txn = Transaction.objects.create(
            type=txn_type,
            wallet=wallet,
            category=category,
            amount=data["amount"],
            currency=wallet.currency,
            description=data["merchant"],
            date=date,
            created_by=token.user,
            source=Transaction.SOURCE_QUICK_ADD,
        )
        return Response(
            {
                "transaction_id": txn.id,
                "category": category.name,
                "category_id": category.id,
                "amount": txn.amount,
                "wallet": wallet.name,
            },
            status=201,
        )

    def _leave_pending(self, token, data, date):
        pending = EmailImportLog.objects.filter(
            workspace=token.workspace,
            wallet=token.wallet,
            status=EmailImportLog.STATUS_PENDING,
            extracted_amount=data["amount"],
            extracted_merchant=data["merchant"],
            extracted_date=date,
        ).first()
        if pending is None:  # el Atajo puede dispararse dos veces por el mismo aviso
            pending = EmailImportLog.objects.create(
                workspace=token.workspace,
                wallet=token.wallet,
                raw_email_subject=data["title"] or "Atajo del iPhone",
                raw_email_body=data["text"],
                extracted_amount=data["amount"],
                extracted_merchant=data["merchant"],
                extracted_date=date,
            )
            notify_pending_import(pending, title="Gasto por revisar")
        return Response(
            {
                "status": "pending",
                "detail": "Quedó en Importaciones para que elijas la categoría.",
                "import_id": pending.id,
            },
            status=202,
        )
