import datetime as dt
import io
import mimetypes
import re
import uuid
from decimal import Decimal

from django.db import transaction as db_transaction
from django.db.models import Case, Count, DecimalField, Exists, F, Max, Min, OuterRef, Q, Sum, When
from django.db.models.deletion import ProtectedError
from django.http import FileResponse
from django.utils import timezone
from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from apps.accounts.models import Wallet
from apps.common import periods
from apps.common.api import WorkspaceScopedSerializerMixin, WorkspaceScopedViewSet
from apps.loyalty.models import LoyaltyEarning, LoyaltyProgram

from . import services
from . import xlsx_import as xlsx
from .models import (
    Category,
    CategoryBudget,
    CategoryProvision,
    InstallmentPurchase,
    MerchantRule,
    Person,
    RecurringExpense,
    Tag,
    Transaction,
    TransactionShare,
)

_MONEY = DecimalField(max_digits=14, decimal_places=2)


def _visible_wallets(workspace, user):
    return Wallet.objects.filter(workspace=workspace).filter(
        Q(visibility=Wallet.VISIBILITY_SHARED) | Q(owner=user)
    )


def _reject_if_group_wallet(wallet, field):
    """Una cartera con hijas es puramente un contenedor -- su saldo mostrado
    es la suma de sus hijas, nunca uno propio (ver `Wallet.aggregated_balance`).
    Igual que un grupo de categoría, no se le puede cargar nada directamente:
    si tuviera transacciones propias además de las de sus hijas, ese saldo
    "propio" quedaría escondido del usuario en vez de sumado."""
    if wallet is not None and Wallet.objects.filter(parent_id=wallet.id).exists():
        raise serializers.ValidationError(
            {field: "Esta cartera agrupa a otras (tiene hijas); elegí una de sus hijas."}
        )


# ---------------------------------------------------------------------------
# Category
# ---------------------------------------------------------------------------
class CategorySerializer(serializers.ModelSerializer):
    is_group = serializers.BooleanField(read_only=True)
    # Cantidad de transacciones vivas con esta categoría: la usa el cliente
    # para mostrar primero las más usadas al elegir categoría en una
    # transacción (ver `CategoryViewSet.get_queryset`). `default=0` cubre las
    # acciones que no la anotan (p. ej. `deleted`/`restore`).
    usage_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Category
        fields = (
            "id", "name", "icon", "color", "type", "parent", "sort_order",
            "category_type", "rollover_surplus", "is_savings", "is_group", "usage_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "is_group", "usage_count", "created_at", "updated_at")

    def validate_parent(self, parent):
        if parent is None:
            return parent
        if parent.workspace_id != self.context["workspace"].id:
            raise serializers.ValidationError("La categoría padre es de otro workspace.")
        if parent.parent_id is not None:
            raise serializers.ValidationError(
                "El padre debe ser un grupo (una categoría de primer nivel)."
            )
        if self.instance is not None and parent.id == self.instance.id:
            raise serializers.ValidationError("Una categoría no puede ser su propio grupo.")
        return parent

    def validate(self, attrs):
        # Si la categoría tiene subcategorías, no puede volverse hija de otra
        # (solo se permiten 2 niveles).
        parent = attrs.get("parent", getattr(self.instance, "parent", None))
        if (
            parent is not None
            and self.instance is not None
            and self.instance.subcategories.exists()
        ):
            raise serializers.ValidationError(
                {"parent": "Este grupo tiene subcategorías; no puede volverse subcategoría."}
            )
        if parent is not None:
            attrs.setdefault("type", parent.type if not self.instance else self.instance.type)
        # Dentro de un grupo de ahorro todo es ahorro; un ingreso nunca lo es.
        if parent is not None and parent.is_savings:
            attrs["is_savings"] = True
        if attrs.get("type", getattr(self.instance, "type", None)) != Category.TYPE_EXPENSE:
            attrs["is_savings"] = False
        return attrs

    def create(self, validated_data):
        validated_data["workspace"] = self.context["workspace"]
        return super().create(validated_data)

    def update(self, instance, validated_data):
        was_savings = instance.is_savings
        instance = super().update(instance, validated_data)
        if instance.is_savings != was_savings and instance.parent_id is None:
            instance.subcategories.filter(type=Category.TYPE_EXPENSE).update(
                is_savings=instance.is_savings, updated_at=timezone.now()
            )
        return instance


class CategoryReorderSerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)


class CategoryViewSet(WorkspaceScopedViewSet):
    serializer_class = CategorySerializer
    queryset = Category.objects.select_related("workspace", "parent").all()
    filterset_fields = {"type": ["exact"], "parent": ["exact", "isnull"]}

    def get_queryset(self):
        return super().get_queryset().annotate(
            usage_count=Count(
                "transactions", filter=Q(transactions__is_deleted=False), distinct=True
            )
        )

    @action(detail=False, methods=["post"])
    def reorder(self, request):
        """`{"ids": [...]}` — fija `sort_order` según el orden recibido."""
        ser = CategoryReorderSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        ids = [str(i) for i in ser.validated_data["ids"]]
        owned = {
            str(c.id): c
            for c in Category.objects.filter(
                workspace=request.workspace, id__in=ids
            )
        }
        for position, cid in enumerate(ids):
            cat = owned.get(cid)
            if cat and cat.sort_order != position:
                cat.sort_order = position
                cat.save(update_fields=["sort_order", "updated_at"])
        return Response({"reordered": len(owned)})

    @action(detail=True, methods=["post"], url_path="reset-provision")
    def reset_provision(self, request, pk=None):
        """Pone en cero lo acumulado de esta categoría (provisión). No toca
        el presupuesto ni el interruptor `rollover_surplus`."""
        category = self.get_object()
        CategoryProvision.objects.filter(category=category).update(
            accumulated_amount=0, last_updated=timezone.localdate()
        )
        return Response({"category": str(category.id), "accumulated_amount": "0.00"})

    @action(detail=False, methods=["get"])
    def deleted(self, request):
        """Categorías soft-deleted del workspace (para restaurarlas)."""
        qs = Category.all_objects.filter(
            workspace=request.workspace, is_deleted=True
        ).select_related("parent")
        return Response(CategorySerializer(qs, many=True, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None):
        cat = Category.all_objects.filter(
            workspace=request.workspace, id=pk, is_deleted=True
        ).first()
        if cat is None:
            return Response({"detail": "No encontrada."}, status=404)
        cat.is_deleted = False
        cat.save(update_fields=["is_deleted", "updated_at"])
        return Response(CategorySerializer(cat, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["delete"], url_path="purge")
    def purge(self, request, pk=None):
        """Borra DEFINITIVAMENTE una categoría ya eliminada (soft-delete) --
        para poder vaciar "Eliminadas", que si no se va acumulando para
        siempre. Sólo opera sobre lo que ya está soft-deleted, y sólo si no
        queda nada real colgando de ella (si no, 400 en vez de arrastrar un
        borrado en cascada silencioso sobre presupuestos/recurrentes)."""
        cat = Category.all_objects.filter(
            workspace=request.workspace, id=pk, is_deleted=True
        ).first()
        if cat is None:
            return Response({"detail": "No encontrada."}, status=404)
        if cat.subcategories.filter(is_deleted=False).exists():
            raise ValidationError("Tiene subcategorías activas; eliminalas primero.")
        if (
            cat.budgets.exists()
            or cat.recurring_expenses.exists()
            or cat.installment_purchases.exists()
        ):
            raise ValidationError(
                "Tiene presupuestos o recurrentes asociados; no se puede borrar del todo."
            )
        try:
            cat.delete()
        except ProtectedError:
            raise ValidationError("Tiene movimientos asociados; no se puede borrar del todo.")
        return Response(status=204)


# ---------------------------------------------------------------------------
# Tag
# ---------------------------------------------------------------------------
class TagSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = ("id", "name", "created_at")
        read_only_fields = ("id", "created_at")

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Requerido.")
        workspace = self.context["workspace"]
        qs = Tag.objects.filter(workspace=workspace, name__iexact=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("Ya existe una etiqueta con ese nombre.")
        return value

    def create(self, validated_data):
        validated_data["workspace"] = self.context["workspace"]
        return super().create(validated_data)


class MerchantRuleSerializer(serializers.ModelSerializer):
    category = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.none(), required=False, allow_null=True
    )
    category_name = serializers.CharField(source="category.name", read_only=True, default=None)
    # Con cartera, el pago se registra como transferencia hacia ella.
    to_wallet = serializers.PrimaryKeyRelatedField(
        queryset=Wallet.objects.none(), required=False, allow_null=True
    )
    to_wallet_name = serializers.CharField(source="to_wallet.name", read_only=True, default=None)
    # Condiciones: sólo los pagos con esta cartera, o de este monto exacto.
    wallet = serializers.PrimaryKeyRelatedField(
        queryset=Wallet.objects.none(), required=False, allow_null=True
    )
    wallet_name = serializers.CharField(source="wallet.name", read_only=True, default=None)
    # Sólo uno de los plásticos de `wallet`. Con él, `merchant` puede ir vacío (cualquiera).
    card_last4 = serializers.RegexField(
        r"^\d{4}$", required=False, allow_blank=True,
        error_messages={"invalid": "Deben ser 4 dígitos."},
    )
    # Los correos con esta regla se registran sin confirmar, a nombre de quien lo activó.
    auto_confirm = serializers.BooleanField(required=False)

    class Meta:
        model = MerchantRule
        fields = (
            "id", "merchant", "category", "category_name", "to_wallet", "to_wallet_name",
            "wallet", "wallet_name", "card_last4", "amount", "auto_confirm",
            "created_at",
        )
        read_only_fields = ("id", "created_at")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "workspace" in self.context:
            self.fields["category"].queryset = Category.objects.filter(
                workspace=self.context["workspace"]
            )
            for name in ("to_wallet", "wallet"):
                self.fields[name].queryset = Wallet.objects.filter(
                    workspace=self.context["workspace"]
                )

    def validate_merchant(self, value):
        value = value.strip()
        # Con una sola letra calzaría medio historial.
        if value and len(services.merchant_key(value)) < 2:
            raise serializers.ValidationError("Escribe al menos dos letras o números.")
        return value

    def validate_amount(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError("Tiene que ser mayor que 0.")
        return value

    def validate_wallet(self, value):
        return self._check_wallet(value, "wallet")

    def validate_category(self, value):
        if value is not None and value.subcategories.filter(is_deleted=False).exists():
            raise serializers.ValidationError("Elige una subcategoría, no un grupo.")
        return value

    def validate_to_wallet(self, value):
        return self._check_wallet(value, "to_wallet")

    def _check_wallet(self, value, field):
        if value is not None:
            if not services.can_use_wallet(value, self.context["request"].user):
                raise serializers.ValidationError("No podés usar una cartera privada ajena.")
            _reject_if_group_wallet(value, field)
        return value

    def validate(self, attrs):
        def value(name):
            return attrs.get(name, getattr(self.instance, name, None))

        if value("category") is None and value("to_wallet") is None:
            raise serializers.ValidationError({"category": "Elegí una categoría."})
        if value("wallet") is not None and value("wallet") == value("to_wallet"):
            raise serializers.ValidationError(
                {"to_wallet": "La cartera destino debe ser distinta de la origen."}
            )
        card_last4 = value("card_last4") or ""
        if card_last4 and value("wallet") is None:
            raise serializers.ValidationError({"wallet": "Elegí la cartera de esa tarjeta."})
        if not value("merchant") and not card_last4:
            raise serializers.ValidationError(
                {"merchant": "Escribí el comercio, o elegí una tarjeta."}
            )
        self._same = MerchantRule.objects.filter(
            workspace=self.context["workspace"], key=services.merchant_key(value("merchant")),
            wallet=value("wallet"), card_last4=card_last4, amount=value("amount"),
        ).exclude(pk=getattr(self.instance, "pk", None))
        if services.live_merchant_rules().filter(pk__in=self._same.values("pk")).exists():
            raise serializers.ValidationError(
                {"merchant": "Ya tenés una regla igual para ese comercio."}
            )
        return attrs

    def save(self, **kwargs):
        # Las que quedan con las mismas condiciones apuntan a algo eliminado: no se ven,
        # pero ocupan el lugar.
        self._same.update(is_deleted=True)
        auto = self.validated_data.pop("auto_confirm", None)
        # Editar otra cosa no cambia a nombre de quién se registra.
        if auto is False:
            kwargs["auto_by"] = None
        elif auto and getattr(self.instance, "auto_by_id", None) is None:
            kwargs["auto_by"] = self.context["request"].user
        return super().save(**kwargs)

    def create(self, validated_data):
        validated_data["workspace"] = self.context["workspace"]
        return super().create(validated_data)


class MerchantRuleViewSet(WorkspaceScopedViewSet):
    """Qué categoría lleva cada comercio, o a qué cartera se transfiere. Se aplican al
    sugerir; no tocan las transacciones ya registradas."""

    serializer_class = MerchantRuleSerializer
    queryset = MerchantRule.objects.all()

    def get_queryset(self):
        usable = _visible_wallets(self.request.workspace, self.request.user)
        return services.live_merchant_rules().filter(
            Q(to_wallet__isnull=True) | Q(to_wallet__in=usable),
            Q(wallet__isnull=True) | Q(wallet__in=usable),
            workspace=self.request.workspace,
        )


class TagSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    income = serializers.DecimalField(max_digits=16, decimal_places=2)
    expense = serializers.DecimalField(max_digits=16, decimal_places=2)
    count = serializers.IntegerField()
    first_date = serializers.DateField(allow_null=True)
    last_date = serializers.DateField(allow_null=True)


class TagViewSet(WorkspaceScopedViewSet):
    """Etiquetas libres del workspace. La asignación a transacciones va por
    `TransactionSerializer.tag_names` (get-or-create), no por acá -- esto es
    solo para listar, renombrar, borrar y ver el total de cada una."""

    serializer_class = TagSerializer
    queryset = Tag.objects.all()

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Ingresos/gastos acumulados y cantidad de transacciones por
        etiqueta (visibles para `request.user`) -- "cuánto llevo gastado en
        el viaje X", sin importar en qué categoría cayó cada gasto."""
        visible = services.visible_transactions(request.workspace, request.user)
        rows = []
        for tag in Tag.objects.filter(workspace=request.workspace):
            agg = visible.filter(tags=tag).aggregate(
                income=Sum(
                    Case(When(services.INCOME_Q, then=F("amount")), default=Decimal("0"), output_field=_MONEY)
                ),
                expense=Sum(
                    Case(When(services.EXPENSE_Q, then=services.NET_AMOUNT), default=Decimal("0"), output_field=_MONEY)
                ),
                count=Count("id"),
                first_date=Min("date"),
                last_date=Max("date"),
            )
            rows.append(
                {
                    "id": tag.id,
                    "name": tag.name,
                    "income": agg["income"] or Decimal("0"),
                    "expense": agg["expense"] or Decimal("0"),
                    "count": agg["count"] or 0,
                    "first_date": agg["first_date"],
                    "last_date": agg["last_date"],
                }
            )
        rows.sort(key=lambda r: (r["expense"], r["income"]), reverse=True)
        return Response(TagSummarySerializer(rows, many=True).data)


# ---------------------------------------------------------------------------
# Person (para dividir transacciones entre varias personas)
# ---------------------------------------------------------------------------
class PersonSerializer(serializers.ModelSerializer):
    is_me = serializers.SerializerMethodField()

    class Meta:
        model = Person
        fields = ("id", "name", "member", "is_me", "created_at")
        read_only_fields = ("id", "member", "is_me", "created_at")

    def get_is_me(self, obj) -> bool:
        membership = self.context.get("membership")
        return bool(membership and obj.member_id == membership.id)

    def create(self, validated_data):
        validated_data["workspace"] = self.context["workspace"]
        return super().create(validated_data)


class PersonViewSet(WorkspaceScopedViewSet):
    """Gente con la que se dividen transacciones (ver TransactionShare). No
    incluye `member`: los miembros del workspace se agregan solos como
    Person la primera vez que participan de un split (ver
    `services.get_or_create_self_person`) -- acá sólo se crean a mano las
    personas externas (amigos sin cuenta)."""

    serializer_class = PersonSerializer
    queryset = Person.objects.select_related("member__user").all()

    def perform_create(self, serializer):
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "split_people")
        serializer.save()

    def perform_destroy(self, instance):
        if instance.transaction_shares.exists() or instance.paid_transactions.exists():
            raise ValidationError(
                "Esta persona tiene transacciones divididas asociadas; no se puede borrar."
            )
        super().perform_destroy(instance)


class TransactionShareSerializer(serializers.ModelSerializer):
    person_name = serializers.CharField(source="person.name", read_only=True)

    class Meta:
        model = TransactionShare
        fields = ("id", "person", "person_name", "amount", "is_settled", "settled_at")
        read_only_fields = ("id", "person_name", "settled_at")


class SplitPeoplePartSerializer(serializers.Serializer):
    person = serializers.PrimaryKeyRelatedField(queryset=Person.objects.all())
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Tiene que ser mayor que 0.")
        return value


class SplitPeopleSerializer(serializers.Serializer):
    """Body de la acción `split-people`: quién puso el dinero (por defecto,
    el usuario autenticado) y cómo se reparte entre las demás personas. La
    suma de `participants` no tiene que agotar el monto total -- lo normal
    es que el pagador se quede con su propia parte sin una fila explícita
    (ver `TransactionViewSet.split_people`)."""

    paid_by = serializers.PrimaryKeyRelatedField(queryset=Person.objects.all(), required=False)
    participants = SplitPeoplePartSerializer(many=True)

    def validate_participants(self, participants):
        if len(participants) < 1:
            raise serializers.ValidationError("Hace falta al menos una persona.")
        seen = set()
        for p in participants:
            if p["person"].id in seen:
                raise serializers.ValidationError("Una misma persona no puede repetirse.")
            seen.add(p["person"].id)
        return participants


class SettleShareSerializer(serializers.Serializer):
    is_settled = serializers.BooleanField()


class PersonBalanceSerializer(serializers.Serializer):
    from_person = PersonSerializer()
    to_person = PersonSerializer()
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)


class SettleBalanceSerializer(serializers.Serializer):
    from_person = serializers.PrimaryKeyRelatedField(queryset=Person.objects.all())
    to_person = serializers.PrimaryKeyRelatedField(queryset=Person.objects.all())


# ---------------------------------------------------------------------------
# Transaction
# ---------------------------------------------------------------------------
class TransactionSerializer(serializers.ModelSerializer):
    # `type` es opcional al escribir: si se omite en income/expense se deduce
    # de la categoría. Requerido para transferencias.
    type = serializers.ChoiceField(
        choices=Transaction.TYPE_CHOICES, required=False
    )
    # El archivo en sí no viaja acá (se sube/lee por la acción `receipt`,
    # ver más abajo) — esto es sólo para que el cliente sepa si mostrar el
    # ícono de "tiene recibo" sin pedir el binario.
    has_receipt = serializers.SerializerMethodField()
    tags = TagSerializer(many=True, read_only=True)
    # Nombres de etiqueta tal como los escribe el usuario: si ya existe una
    # con ese nombre en el workspace (sin distinguir mayúsculas) se reusa, si
    # no se crea al vuelo -- no hace falta un paso previo de "crear etiqueta".
    tag_names = serializers.ListField(
        child=serializers.CharField(max_length=40), write_only=True, required=False
    )
    # Descuento sugerido aplicado a mano por el cliente (ver
    # `IMPORTANT`/docstring de la clase): sólo se manda si el usuario tocó el
    # botón "aplicar descuento" del formulario. Van los dos juntos o ninguno.
    discount_program = serializers.PrimaryKeyRelatedField(
        queryset=LoyaltyProgram.objects.filter(kind=LoyaltyProgram.KIND_DISCOUNT, is_active=True),
        write_only=True, required=False, allow_null=True,
    )
    pre_discount_amount = serializers.DecimalField(
        max_digits=14, decimal_places=2, write_only=True, required=False, allow_null=True,
    )
    # Sólo lo manda el cliente al registrar a mano una ocurrencia de
    # "Programado" (ver `openScheduledItem`/`ScheduledItem.source_id` en el
    # frontend, `kind: "recurring"`): avanza `next_due_date` de la regla para
    # que el job automático no la vuelva a crear al día siguiente.
    recurring_expense = serializers.PrimaryKeyRelatedField(
        queryset=RecurringExpense.objects.filter(is_active=True),
        write_only=True, required=False, allow_null=True,
    )
    # Lo genera el cliente y queda como id: reenviar un alta que no se supo si llegó
    # (p. ej. guardada sin internet) devuelve la que ya existe. Ver `create` del viewset.
    client_id = serializers.UUIDField(write_only=True, required=False)
    loyalty_earnings = serializers.SerializerMethodField()
    paid_by_name = serializers.CharField(source="paid_by.name", read_only=True, default=None)
    shares = TransactionShareSerializer(many=True, read_only=True)
    # Sólo poblado en la transacción de INGRESO que reembolsa a otra (ver
    # `services.register_refund`) -- el id del gasto original.
    refund_of = serializers.PrimaryKeyRelatedField(read_only=True)
    # Sólo poblado en el GASTO ya reembolsado -- el id de esa transacción de
    # ingreso, para poder mostrarla/enlazarla ("reembolsado el 3 sep, $50").
    refund_transaction_id = serializers.SerializerMethodField()
    # "in" / "out" / null: si aparta dinero en un ahorro o lo saca (ver el modelo).
    savings_flow = serializers.CharField(read_only=True, allow_null=True)

    class Meta:
        model = Transaction
        fields = (
            "id",
            "type",
            "wallet",
            "to_wallet",
            "category",
            "amount",
            "currency",
            "description",
            "date",
            "has_receipt",
            "counts_toward_budget",
            "is_autopay",
            "merchant",
            "source",
            "category_guessed",
            "client_id",
            "is_recurring",
            "is_refundable",
            "is_refunded",
            "refunded_amount",
            "refund_of",
            "refund_transaction_id",
            "savings_flow",
            "split_group",
            "paid_by",
            "paid_by_name",
            "shares",
            "tags",
            "tag_names",
            "discount_program",
            "pre_discount_amount",
            "recurring_expense",
            "loyalty_earnings",
            "created_by",
            "created_at",
            "updated_at",
        )
        # split_group/paid_by/shares no se mandan nunca a mano: sólo los
        # asigna la acción `split`/`split-people` (ver más abajo).
        read_only_fields = (
            "id", "currency", "category_guessed", "split_group", "paid_by", "paid_by_name", "shares",
            "created_by", "created_at", "updated_at",
            # `is_refunded` sólo lo pone `services.register_refund` -- ver el
            # hallazgo en `Transaction.is_refunded` (models.py). Antes era
            # editable a mano acá, sin que eso moviera un centavo.
            "is_refunded", "refunded_amount", "refund_of",
        )

    def get_has_receipt(self, obj) -> bool:
        return bool(obj.receipt)

    def get_refund_transaction_id(self, obj) -> str | None:
        # `.all()` y no `.first()`: `.first()` ignora el prefetch y consulta por
        # fila. Con `refund_transactions` prefetcheado (ver el viewset) no hay
        # consulta; sin prefetch es una sola. Mismo orden que `.first()` (el del Meta).
        refund = next(iter(obj.refund_transactions.all()), None)
        return str(refund.id) if refund else None

    def _loyalty_enabled(self) -> bool:
        """El gate depende del workspace, no de la fila: `has_feature_for_workspace`
        son ~3 consultas (owner, suscripción, plan por defecto), así que se calcula
        una sola vez por request y se guarda en el contexto, que comparten todas
        las filas de un listado. Calculado por fila fue el N+1 de /transactions/
        (Sentry, release budget-api-00074)."""
        from apps.billing.services import has_feature_for_workspace

        context = self.context
        if "_loyalty_enabled" not in context:
            context["_loyalty_enabled"] = has_feature_for_workspace(
                context["workspace"], "loyalty"
            )
        return context["_loyalty_enabled"]

    def get_loyalty_earnings(self, obj) -> list[dict]:
        """Puntos/cashback/descuento que generó esta transacción -- de sólo
        lectura, ver `apps.loyalty`. Mismo gate que `LoyaltyEarningViewSet`:
        sin la función Pro `loyalty`, la transacción sigue guardando sus
        earnings (por si más tarde se pasa a Pro), pero no los expone acá."""
        if not self._loyalty_enabled():
            return []
        return [
            {
                "kind": e.kind,
                "program": str(e.program_id),
                "program_name": e.program.name,
                "points": e.points,
                "amount": e.amount,
                "original_amount": e.original_amount,
                "saved_amount": e.discount_saved_amount,
            }
            # `.all()` sobre el manager prefetcheado; un `.select_related()`
            # encima descarta el prefetch y consulta de nuevo por fila.
            for e in obj.loyalty_earnings.all()
        ]

    def validate_tag_names(self, value):
        if len(value) > 8:
            raise serializers.ValidationError("Máximo 8 etiquetas por transacción.")
        return value

    def _resolve_tags(self, names):
        """Get-or-create, sin duplicar por mayúsculas/espacios."""
        workspace = self.context["workspace"]
        result = []
        seen = set()
        for raw in names:
            name = raw.strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            tag = Tag.objects.filter(workspace=workspace, name__iexact=name).first()
            if tag is None:
                tag = Tag.objects.create(workspace=workspace, name=name)
            result.append(tag)
        return result

    def _check_wallet(self, wallet, workspace, user, field):
        if wallet is None:
            return
        if wallet.workspace_id != workspace.id:
            raise serializers.ValidationError({field: "La cartera es de otro workspace."})
        if (
            wallet.visibility == Wallet.VISIBILITY_PRIVATE
            and wallet.owner_id != user.id
        ):
            raise serializers.ValidationError(
                {field: "No podés usar una cartera privada ajena."}
            )
        _reject_if_group_wallet(wallet, field)

    def validate(self, attrs):
        workspace = self.context["workspace"]
        user = self.context["request"].user
        inst = self.instance

        wallet = attrs.get("wallet") or getattr(inst, "wallet", None)
        to_wallet = attrs.get("to_wallet", getattr(inst, "to_wallet", None))
        category = attrs.get("category", getattr(inst, "category", None))
        txn_type = attrs.get("type") or getattr(inst, "type", None)

        # Deduce el tipo de la categoría si no viene y no es transferencia.
        if not txn_type and category is not None:
            txn_type = category.type
            attrs["type"] = txn_type
        if not txn_type:
            raise serializers.ValidationError(
                {"type": "Requerido (o enviá una categoría de la que deducirlo)."}
            )

        self._check_wallet(wallet, workspace, user, "wallet")

        if txn_type == Transaction.TYPE_TRANSFER:
            if to_wallet is None:
                raise serializers.ValidationError(
                    {"to_wallet": "Requerida en una transferencia."}
                )
            if wallet is not None and to_wallet.id == wallet.id:
                raise serializers.ValidationError(
                    {"to_wallet": "La cartera destino debe ser distinta de la origen."}
                )
            self._check_wallet(to_wallet, workspace, user, "to_wallet")
            attrs["to_wallet"] = to_wallet
            # La categoría es opcional en transferencias (p. ej. mover a
            # "Ahorro"). Si viene, se valida su workspace; su `type` no importa.
            if category is not None:
                if category.workspace_id != workspace.id:
                    raise serializers.ValidationError(
                        {"category": "La categoría es de otro workspace."}
                    )
            else:
                attrs["counts_toward_budget"] = False
        else:
            if category is None:
                raise serializers.ValidationError(
                    {"category": "Requerida en ingresos y gastos."}
                )
            if category.workspace_id != workspace.id:
                raise serializers.ValidationError(
                    {"category": "La categoría es de otro workspace."}
                )
            if category.type != txn_type:
                raise serializers.ValidationError(
                    {"category": f"La categoría no es de tipo «{txn_type}»."}
                )
            attrs["to_wallet"] = None

        recurring_expense = attrs.get("recurring_expense")
        if recurring_expense is not None and recurring_expense.workspace_id != workspace.id:
            raise serializers.ValidationError(
                {"recurring_expense": "Es de otro workspace."}
            )

        discount_program = attrs.get("discount_program")
        pre_discount_amount = attrs.get("pre_discount_amount")
        if discount_program is not None or pre_discount_amount is not None:
            if discount_program is None or pre_discount_amount is None:
                raise serializers.ValidationError(
                    {"discount_program": "Mandá el programa y el monto original juntos, o ninguno."}
                )
            if wallet is not None and discount_program.card_product_id != wallet.card_product_id:
                raise serializers.ValidationError(
                    {"discount_program": "No corresponde a la tarjeta de esta transacción."}
                )
            amount = attrs.get("amount", getattr(inst, "amount", None))
            if amount is not None and pre_discount_amount < amount:
                raise serializers.ValidationError(
                    {"pre_discount_amount": "Tiene que ser mayor o igual al monto final."}
                )

        return attrs

    def _sync_discount(self, instance, discount_program, pre_discount_amount):
        if discount_program is None and pre_discount_amount is None:
            return
        LoyaltyEarning.objects.update_or_create(
            transaction=instance,
            program=discount_program,
            defaults={
                "workspace": self.context["workspace"],
                "kind": LoyaltyProgram.KIND_DISCOUNT,
                "original_amount": pre_discount_amount,
            },
        )

    def create(self, validated_data):
        validated_data["created_by"] = self.context["request"].user
        tag_names = validated_data.pop("tag_names", None)
        discount_program = validated_data.pop("discount_program", None)
        pre_discount_amount = validated_data.pop("pre_discount_amount", None)
        recurring_expense = validated_data.pop("recurring_expense", None)
        client_id = validated_data.pop("client_id", None)
        if client_id:
            validated_data["id"] = client_id
        instance = super().create(validated_data)
        if tag_names is not None:
            instance.tags.set(self._resolve_tags(tag_names))
        self._sync_discount(instance, discount_program, pre_discount_amount)
        if recurring_expense is not None:
            services.register_manual_recurring_occurrence(recurring_expense, instance.date)
        return instance

    def update(self, instance, validated_data):
        tag_names = validated_data.pop("tag_names", None)
        discount_program = validated_data.pop("discount_program", None)
        pre_discount_amount = validated_data.pop("pre_discount_amount", None)
        # Editar una transacción ya creada no debe volver a avanzar la regla
        # recurrente -- sólo aplica al alta (ver `create`).
        validated_data.pop("recurring_expense", None)
        validated_data.pop("client_id", None)
        if "category" in validated_data:
            validated_data["category_guessed"] = False
        instance = super().update(instance, validated_data)
        if tag_names is not None:
            instance.tags.set(self._resolve_tags(tag_names))
        self._sync_discount(instance, discount_program, pre_discount_amount)
        return instance


class TransactionSplitPartSerializer(serializers.Serializer):
    category = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all())
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Tiene que ser mayor que 0.")
        return value


class TransactionSplitSerializer(serializers.Serializer):
    """Body de la acción `split`: al menos 2 partes, cada una con su propia
    categoría y monto. La suma exacta contra el monto original se valida
    en la vista (ahí ya se conoce la transacción a dividir)."""

    parts = TransactionSplitPartSerializer(many=True)

    def validate_parts(self, parts):
        if len(parts) < 2:
            raise serializers.ValidationError("Hacen falta al menos 2 partes.")
        return parts


class RegisterRefundSerializer(serializers.Serializer):
    """Body de la acción `register-refund`. `wallet` es opcional -- por
    default acredita a la misma cartera del gasto original (ver la vista)."""

    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    date = serializers.DateField()
    wallet = serializers.PrimaryKeyRelatedField(queryset=Wallet.objects.all(), required=False)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Tiene que ser mayor a cero.")
        return value


_AMOUNT_TEXT = re.compile(r"^(?:\d[\d,]*(?:\.\d*)?|\.\d+)$")


def normalize_amount_text(value: str) -> str | None:
    """Lo que alguien teclea buscando un monto ("$1,234.5", "12,50", "45.") como lo
    guarda la base ("1234.5", "12.50", "45."), o None si no parece un monto."""
    text = re.sub(r"[\s$€]", "", value or "")
    # Coma seguida de uno o dos dígitos al final: es decimal, no de miles.
    if "." not in text:
        text = re.sub(r",(\d{1,2})$", r".\1", text)
    return text.replace(",", "") if _AMOUNT_TEXT.match(text) else None


class UUIDInFilter(filters.BaseInFilter, filters.UUIDFilter):
    """Varios ids separados por coma: cumple el que coincida con cualquiera."""


class TransactionFilter(filters.FilterSet):
    """Filtros de querystring para la lista de transacciones.

    Ej.: ``?date_after=2026-08-01&date_before=2026-08-31&source=manual``
    """

    date_after = filters.DateFilter(field_name="date", lookup_expr="gte")
    date_before = filters.DateFilter(field_name="date", lookup_expr="lte")
    amount_min = filters.NumberFilter(field_name="amount", lookup_expr="gte")
    amount_max = filters.NumberFilter(field_name="amount", lookup_expr="lte")
    tag = filters.UUIDFilter(field_name="tags__id")
    search = filters.CharFilter(method="filter_search")
    # `wallet` matchea tanto si la cartera es el origen como si es el destino
    # de una transferencia -- si no, el historial de una cartera que solo
    # recibe transferencias (nunca aparece como `wallet` en esas filas) se
    # ve vacío pese a tener saldo. `to_wallet` (abajo, en Meta.fields) queda
    # disponible aparte para quien de verdad quiera solo "las que entran".
    wallet = filters.UUIDFilter(method="filter_wallet")
    # Los plurales aceptan varios ids separados por coma.
    wallets = UUIDInFilter(method="filter_wallets")
    categories = UUIDInFilter(field_name="category", lookup_expr="in")
    tags = UUIDInFilter(method="filter_tags")
    # Parte del monto tal como se escribe: "45.9" encuentra 45.90 y 145.99.
    amount_text = filters.CharFilter(method="filter_amount_text")
    refund = filters.ChoiceFilter(
        method="filter_refund",
        choices=[
            ("refundable", "Reembolsable, devuelto o no"),
            ("pending", "Reembolsable y todavía sin devolver"),
            ("refunded", "Ya reembolsado"),
            ("refund", "El ingreso que devuelve la plata"),
        ],
    )
    has_receipt = filters.BooleanFilter(method="filter_has_receipt")
    is_installment = filters.BooleanFilter(method="filter_is_installment")
    # Dividida entre categorías (`split_group`) y entre personas (`shares`): son
    # independientes, ver el modelo.
    is_split = filters.BooleanFilter(field_name="split_group", lookup_expr="isnull", exclude=True)
    is_shared = filters.BooleanFilter(method="filter_is_shared")
    off_budget = filters.BooleanFilter(method="filter_off_budget")

    def filter_wallet(self, queryset, name, value):
        return self.filter_wallets(queryset, name, [value])

    def filter_wallets(self, queryset, name, value):
        return queryset.filter(Q(wallet__in=value) | Q(to_wallet__in=value))

    def filter_tags(self, queryset, name, value):
        # `Exists` y no un join: con dos etiquetas de la misma transacción el join la
        # repite, y `totals`/`breakdown` la sumarían dos veces.
        through = Transaction.tags.through
        return queryset.filter(
            Exists(through.objects.filter(transaction_id=OuterRef("pk"), tag_id__in=value))
        )

    def filter_amount_text(self, queryset, name, value):
        text = normalize_amount_text(value)
        return queryset.none() if text is None else queryset.filter(amount__icontains=text)

    def filter_refund(self, queryset, name, value):
        return queryset.filter(**{
            "refundable": {"is_refundable": True},
            "pending": {"is_refundable": True, "is_refunded": False},
            "refunded": {"is_refunded": True},
            "refund": {"refund_of__isnull": False},
        }[value])

    def filter_has_receipt(self, queryset, name, value):
        without = Q(receipt="") | Q(receipt__isnull=True)
        return queryset.exclude(without) if value else queryset.filter(without)

    def filter_is_installment(self, queryset, name, value):
        by_source = Q(source=Transaction.SOURCE_INSTALLMENT)
        return queryset.filter(by_source if value else ~by_source)

    def filter_is_shared(self, queryset, name, value):
        shared = Exists(TransactionShare.objects.filter(transaction_id=OuterRef("pk")))
        return queryset.filter(shared if value else ~shared)

    def filter_off_budget(self, queryset, name, value):
        # Los ingresos nunca cuentan contra un presupuesto y las transferencias casi
        # nunca: no son lo que busca quien pregunta "qué dejé fuera".
        if value:
            return queryset.filter(type=Transaction.TYPE_EXPENSE, counts_toward_budget=False)
        return queryset.filter(counts_toward_budget=True).exclude(type=Transaction.TYPE_INCOME)

    def filter_search(self, queryset, name, value):
        """Coincidencia parcial sobre descripción, categoría, cartera o monto."""
        match = (
            Q(description__icontains=value)
            | Q(category__name__icontains=value)
            | Q(wallet__name__icontains=value)
        )
        amount = normalize_amount_text(value)
        if amount is not None:
            match |= Q(amount__icontains=amount)
        return queryset.filter(match)

    class Meta:
        model = Transaction
        fields = {
            "type": ["exact"],
            "to_wallet": ["exact"],
            "category": ["exact"],
            "source": ["exact"],
            "is_recurring": ["exact"],
            "is_autopay": ["exact"],
            "category_guessed": ["exact"],
            "counts_toward_budget": ["exact"],
            "split_group": ["exact"],
            "is_refundable": ["exact"],
            "is_refunded": ["exact"],
        }


# Ingresos, gastos y ahorro de un grupo de transacciones, sumados en la base.
_COUNTED_Q = (
    services.INCOME_Q
    | services.EXPENSE_Q
    | services.SAVINGS_IN_Q
    | services.SAVINGS_OUT_Q
)
_MONEY_SUMS = {
    "income_sum": Sum("amount", filter=services.INCOME_Q),
    "expenses_sum": Sum(services.NET_AMOUNT, filter=services.EXPENSE_Q),
    "saved_sum": Sum("amount", filter=services.SAVINGS_IN_Q),
    "withdrawn_sum": Sum("amount", filter=services.SAVINGS_OUT_Q),
}


def _money_sums(row) -> dict:
    zero = Decimal("0")
    return {
        "income": row["income_sum"] or zero,
        "expenses": row["expenses_sum"] or zero,
        "savings": (row["saved_sum"] or zero) - (row["withdrawn_sum"] or zero),
    }


def _uuid_or_none(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


class TransactionViewSet(WorkspaceScopedViewSet):
    """Transacciones del workspace activo (scoping vía wallet__workspace)."""

    serializer_class = TransactionSerializer
    workspace_field = "wallet__workspace"
    filterset_class = TransactionFilter
    queryset = Transaction.objects.select_related(
        "wallet", "to_wallet", "category", "created_by", "paid_by"
    ).prefetch_related(
        "loyalty_earnings__program", "shares__person", "tags", "refund_transactions"
    ).all()

    def get_queryset(self):
        user = self.request.user
        # `-id` desempata: con `-date, -created_at` solos, dos filas con el mismo
        # instante podían saltarse o repetirse entre páginas de `limit/offset`.
        return super().get_queryset().filter(
            Q(wallet__visibility=Wallet.VISIBILITY_SHARED) | Q(wallet__owner=user)
        ).order_by("-date", "-created_at", "-id")

    def create(self, request, *args, **kwargs):
        client_id = _uuid_or_none(request.data.get("client_id"))
        existing = client_id and Transaction.all_objects.filter(id=client_id).first()
        if existing:
            if existing.is_deleted:
                # Se registró y después se borró: que el cliente la saque de su cola.
                return Response({"id": str(existing.id), "is_deleted": True})
            # `get_queryset` limita a lo que esta persona puede ver.
            visible = self.get_queryset().filter(id=client_id).first()
            if visible is None:
                raise ValidationError({"client_id": "Ya está en uso."})
            return Response(self.get_serializer(visible).data)
        return super().create(request, *args, **kwargs)

    @action(detail=False, methods=["get"])
    def totals(self, request):
        """
        Ingresos y gastos que cumplen los mismos filtros que la lista, por moneda.

        Existe porque la lista se pagina: sumar en el cliente sólo lo cargado daría
        un total distinto según cuánto se haya desplazado. Las transferencias no
        cuentan ni como ingreso ni como gasto (igual que en el cliente); lo que se
        ahorra va aparte, en `savings` (lo apartado menos lo retirado).
        """
        qs = self.filter_queryset(self.get_queryset()).order_by()
        rows = qs.filter(_COUNTED_Q).values("currency").annotate(**_MONEY_SUMS)
        return Response([
            {"currency": r["currency"], **_money_sums(r)}
            for r in sorted(rows, key=lambda r: r["currency"])
        ])

    @action(detail=False, methods=["get"])
    def breakdown(self, request):
        """Cuántos movimientos cumplen los mismos filtros que la lista, y sus
        ingresos/gastos por categoría y moneda (de mayor a menor). Para el
        "ver por categoría" de una búsqueda: igual que `totals`, sumar en el
        cliente sólo lo cargado daría un número distinto según el scroll."""
        qs = self.filter_queryset(self.get_queryset()).order_by()
        count = qs.values("id").distinct().count()
        rows = (
            qs.filter(_COUNTED_Q)
            .values("category", "currency")
            .annotate(**_MONEY_SUMS, n=Count("id", distinct=True))
        )
        groups = [
            {
                "category": r["category"], "currency": r["currency"],
                **_money_sums(r), "count": r["n"],
            }
            for r in rows
        ]
        ordered = sorted(groups, key=lambda g: -(g["income"] + g["expenses"] + abs(g["savings"])))
        return Response({"count": count, "categories": ordered})

    # Definidas en `services` porque el mismo archivo entra también por
    # `/ai/receipt/` y las dos puertas tienen que aceptar lo mismo.
    RECEIPT_MAX_SIZE = services.RECEIPT_MAX_SIZE
    RECEIPT_CONTENT_TYPES = services.RECEIPT_CONTENT_TYPES
    IMPORT_MAX_SIZE = 5 * 1024 * 1024  # 5 MB -- de sobra para miles de filas de texto

    # Una sola URL (`/transactions/{id}/receipt/`), tres métodos: subir
    # (reemplaza si ya había uno), ver el archivo, y borrarlo. `get_object()`
    # ya aplica el scoping de workspace del viewset — no hace falta repetirlo.
    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser])
    def receipt(self, request, pk=None):
        txn = self.get_object()
        file = request.FILES.get("file")
        if not file:
            raise ValidationError({"file": "Requerido."})
        if file.size > self.RECEIPT_MAX_SIZE:
            raise ValidationError({"file": "El archivo pesa más de 8 MB."})
        if file.content_type not in self.RECEIPT_CONTENT_TYPES:
            raise ValidationError({"file": "Formato no soportado (usá JPG, PNG, WEBP, HEIC o PDF)."})

        if txn.receipt:
            txn.receipt.delete(save=False)
        txn.receipt.save(file.name, file, save=True)
        return Response(self.get_serializer(txn).data)

    @receipt.mapping.get
    def receipt_download(self, request, pk=None):
        txn = self.get_object()
        if not txn.receipt:
            raise NotFound("Esta transacción no tiene recibo.")
        content_type = mimetypes.guess_type(txn.receipt.name)[0] or "application/octet-stream"
        return FileResponse(txn.receipt.open("rb"), content_type=content_type)

    @receipt.mapping.delete
    def receipt_remove(self, request, pk=None):
        txn = self.get_object()
        if txn.receipt:
            txn.receipt.delete(save=False)
            txn.receipt = None
            txn.save(update_fields=["receipt", "updated_at"])
        return Response(status=204)

    @action(detail=True, methods=["post"], url_path="register-refund")
    def register_refund(self, request, pk=None):
        """
        Crea la transacción de ingreso que devuelve la plata de este gasto
        y lo marca `is_refunded` (ver `services.register_refund`). Antes de
        esto, "reembolsado" era sólo un flag sin ningún movimiento de
        dinero real detrás.
        """
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "refunds")
        txn = self.get_object()
        serializer = RegisterRefundSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        wallet = data.get("wallet") or txn.wallet
        if wallet.workspace_id != self.request.workspace.id:
            raise ValidationError({"wallet": "La cartera es de otro workspace."})
        if wallet.visibility == Wallet.VISIBILITY_PRIVATE and wallet.owner_id != request.user.id:
            raise ValidationError({"wallet": "No podés usar una cartera privada ajena."})
        _reject_if_group_wallet(wallet, "wallet")

        refund = services.register_refund(
            original=txn, amount=data["amount"], date=data["date"],
            wallet=wallet, created_by=request.user,
        )
        return Response(self.get_serializer(refund).data, status=201)

    def perform_destroy(self, instance):
        # Si esto ES una transacción de reembolso (`refund_of` puesto), el
        # gasto que reembolsaba deja de estar "reembolsado" -- sin esto,
        # borrar el ingreso dejaría el flag prendido con el dinero de vuelta
        # ya no representado por ninguna transacción real (el mismo
        # problema que esta feature vino a arreglar).
        original = instance.refund_of
        instance.soft_delete()
        if original is not None and not original.refund_transactions.exists():
            original.is_refunded = False
            original.save(update_fields=["is_refunded", "updated_at"])

    @action(detail=True, methods=["post"])
    def split(self, request, pk=None):
        """
        Divide esta transacción (gasto o ingreso, no transferencia) en
        varias partes, cada una con su propia categoría y monto -- p. ej.
        una compra de supermercado repartida entre "Comida" e "Higiene".
        Las partes tienen que sumar exactamente el monto original.

        Reemplaza la transacción original (soft-delete) por N transacciones
        nuevas, mismas cartera/fecha, unidas por `split_group` -- el saldo
        de la cartera y los reportes por categoría no necesitan ningún caso
        especial: cada parte es una Transaction real e independiente.
        """
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "split_categories")
        txn = self.get_object()
        if txn.type == Transaction.TYPE_TRANSFER:
            raise ValidationError("No se puede dividir una transferencia.")
        if txn.split_group:
            raise ValidationError("Esta transacción ya está dividida.")

        serializer = TransactionSplitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        parts = serializer.validated_data["parts"]

        workspace = self.request.workspace
        for p in parts:
            cat = p["category"]
            if cat.workspace_id != workspace.id:
                raise ValidationError({"parts": "Una categoría es de otro workspace."})
            if cat.type != txn.type:
                raise ValidationError(
                    {"parts": f"Una categoría no es de tipo «{txn.type}»."}
                )

        total = sum((p["amount"] for p in parts), Decimal("0"))
        if total != txn.amount:
            raise ValidationError(
                {"parts": f"Las partes suman {total}, pero la transacción es de {txn.amount}."}
            )

        group_id = uuid.uuid4()
        original_tags = list(txn.tags.all())
        with db_transaction.atomic():
            new_parts = [
                Transaction.objects.create(
                    type=txn.type,
                    wallet=txn.wallet,
                    category=p["category"],
                    amount=p["amount"],
                    description=p.get("description") or txn.description,
                    date=txn.date,
                    counts_toward_budget=txn.counts_toward_budget,
                    created_by=txn.created_by,
                    source=txn.source,
                    split_group=group_id,
                )
                for p in parts
            ]
            if original_tags:
                for part in new_parts:
                    part.tags.set(original_tags)
            txn.soft_delete()

        return Response(self.get_serializer(new_parts, many=True).data, status=201)

    @action(detail=True, methods=["post"], url_path="split-people")
    def split_people(self, request, pk=None):
        """
        Divide esta transacción (gasto, no transferencia) entre varias
        personas -- p. ej. una cena pagada por mí que reparto con 2 amigos.
        A diferencia de `split` (que reemplaza la transacción por varias),
        acá la transacción original NO se toca en monto/categoría: sólo se
        le agregan `paid_by` (quién puso el dinero, por defecto yo) y una
        `TransactionShare` por cada participante indicado -- lo que no
        alcanza a cubrir esas partes queda como la parte del pagador,
        implícita (no hace falta una fila propia para "mi parte").

        Reemplaza cualquier división anterior de esta misma transacción
        (llamar de nuevo con una lista distinta corrige el reparto).
        """
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "split_people")
        txn = self.get_object()
        if txn.type == Transaction.TYPE_TRANSFER:
            raise ValidationError("No se puede dividir una transferencia entre personas.")

        serializer = SplitPeopleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        participants = serializer.validated_data["participants"]
        paid_by = serializer.validated_data.get("paid_by") or services.get_or_create_self_person(
            request.workspace, request.membership
        )

        workspace = request.workspace
        if paid_by.workspace_id != workspace.id:
            raise ValidationError({"paid_by": "Es de otro workspace."})
        for p in participants:
            if p["person"].workspace_id != workspace.id:
                raise ValidationError({"participants": "Una persona es de otro workspace."})

        total_shares = sum((p["amount"] for p in participants), Decimal("0"))
        if total_shares > txn.amount:
            raise ValidationError(
                {"participants": f"Las partes suman {total_shares}, más que el monto de la transacción ({txn.amount})."}
            )

        with db_transaction.atomic():
            txn.shares.all().delete()
            txn.paid_by = paid_by
            txn.save(update_fields=["paid_by", "updated_at"])
            TransactionShare.objects.bulk_create(
                [
                    TransactionShare(transaction=txn, person=p["person"], amount=p["amount"])
                    for p in participants
                ]
            )

        # Refresca desde cero: `txn` todavía trae en caché el prefetch de
        # `shares` de antes de borrarlas/crearlas (ver `get_object()`).
        txn = self.get_queryset().get(pk=txn.pk)
        return Response(self.get_serializer(txn).data)

    @action(detail=True, methods=["post"], url_path="settle-share/(?P<share_id>[^/.]+)")
    def settle_share(self, request, pk=None, share_id=None):
        """Marca (o desmarca) como liquidada la parte de una persona en esta
        transacción dividida -- para saber quién ya pagó su parte."""
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "split_people")
        txn = self.get_object()
        share = txn.shares.filter(id=share_id).first()
        if share is None:
            raise NotFound("Esa persona no tiene una parte en esta transacción.")

        serializer = SettleShareSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        share.is_settled = serializer.validated_data["is_settled"]
        share.settled_at = timezone.now() if share.is_settled else None
        share.save(update_fields=["is_settled", "settled_at", "updated_at"])

        txn = self.get_queryset().get(pk=txn.pk)
        return Response(self.get_serializer(txn).data)

    @action(detail=False, methods=["get"])
    def balances(self, request):
        """Quién le debe cuánto a quién en el workspace activo, entre las
        divisiones por persona sin liquidar (ver `services.person_balances`)."""
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(request.workspace, "split_people")
        data = services.person_balances(request.workspace)
        return Response(
            PersonBalanceSerializer(data, many=True, context=self.get_serializer_context()).data
        )

    @action(detail=False, methods=["post"], url_path="settle-balance")
    def settle_balance(self, request):
        """Salda de una sola vez la deuda neta entre dos personas (una fila
        de `balances`) -- marca como liquidadas todas las `TransactionShare`
        sin liquidar entre ellas, en cualquier dirección (ver
        `services.settle_balance`). Devuelve la lista de saldos actualizada."""
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(request.workspace, "split_people")
        serializer = SettleBalanceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        a = serializer.validated_data["from_person"]
        b = serializer.validated_data["to_person"]
        workspace = request.workspace
        if a.workspace_id != workspace.id or b.workspace_id != workspace.id:
            raise ValidationError("Alguna de las personas es de otro workspace.")

        services.settle_balance(workspace, a, b)
        data = services.person_balances(workspace)
        return Response(
            PersonBalanceSerializer(data, many=True, context=self.get_serializer_context()).data
        )

    @action(detail=False, methods=["get"], url_path="check-duplicate")
    def check_duplicate(self, request):
        """Transacciones existentes que podrían ser la misma que se está por
        cargar a mano (mismo monto y cartera, fecha cercana) -- para que el
        formulario avise antes de guardar. No bloquea nada: sólo informa."""
        wallet_id = request.query_params.get("wallet")
        amount = request.query_params.get("amount")
        date_str = request.query_params.get("date")
        if not (wallet_id and amount and date_str):
            raise ValidationError("Requiere wallet, amount y date.")

        wallet = Wallet.objects.filter(id=wallet_id, workspace=request.workspace).first()
        if wallet is None:
            raise ValidationError({"wallet": "No encontrada."})
        try:
            amount = Decimal(amount)
            date = dt.date.fromisoformat(date_str)
        except (ValueError, ArithmeticError):
            raise ValidationError("amount o date inválidos.")

        exclude_id = request.query_params.get("exclude")
        matches = services.find_possible_duplicates(
            wallet=wallet, amount=amount, date=date, exclude_id=exclude_id
        )
        return Response(self.get_serializer(matches, many=True).data)

    @action(detail=False, methods=["get"], url_path="import-template")
    def import_template(self, request):
        """Plantilla .xlsx para cargar transacciones en lote (ver acción
        `import`), con los nombres reales de carteras/categorías del
        workspace en hojas de referencia."""
        wallets = _visible_wallets(request.workspace, request.user).filter(is_archived=False)
        categories = Category.objects.filter(workspace=request.workspace)
        content = xlsx.build_template(wallets, categories)
        response = FileResponse(
            io.BytesIO(content),
            as_attachment=True,
            filename="plantilla-transacciones.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        return response

    @action(detail=False, methods=["post"], url_path="import", parser_classes=[MultiPartParser])
    def import_xlsx(self, request):
        """Crea transacciones en lote desde el .xlsx de `import-template`
        (ya editado por el usuario). Es "todo lo que se pueda": cada fila
        se valida por su cuenta con el mismo `TransactionSerializer` de
        siempre, así que una fila con error no frena a las demás -- se
        crean las válidas y se reportan los errores fila por fila."""
        from apps.billing.services import require_feature_for_workspace
        from apps.common.services import require_module_enabled

        require_feature_for_workspace(request.workspace, "import_excel")
        # Aparte del plan: si `xlsx.parse_workbook` empieza a fallar/mal
        # interpretar filas, un admin apaga "excel_import" desde el admin sin
        # deploy (ver `apps.common.models.ModuleFlag`).
        require_module_enabled("excel_import")

        file = request.FILES.get("file")
        if not file:
            raise ValidationError({"file": "Requerido."})
        if file.size > self.IMPORT_MAX_SIZE:
            raise ValidationError({"file": "El archivo pesa más de 5 MB."})

        try:
            rows = xlsx.parse_workbook(file)
        except xlsx.InvalidWorkbook:
            raise ValidationError(
                {"file": "No se pudo leer el archivo -- ¿es un .xlsx válido descargado desde acá?"}
            )

        wallets_by_name = xlsx.index_wallets_by_name(
            _visible_wallets(request.workspace, request.user).filter(is_archived=False)
        )
        categories_by_name = xlsx.index_categories_by_name(
            Category.objects.filter(workspace=request.workspace)
        )

        context = self.get_serializer_context()
        created = []
        errors = []
        with db_transaction.atomic():
            for row_number, values in rows:
                try:
                    payload = xlsx.row_to_payload(values, wallets_by_name, categories_by_name)
                except xlsx.RowError as exc:
                    errors.append({"row": row_number, "message": str(exc)})
                    continue
                serializer = TransactionSerializer(data=payload, context=context)
                if not serializer.is_valid():
                    message = "; ".join(
                        f"{field}: {', '.join(str(m) for m in msgs)}"
                        for field, msgs in serializer.errors.items()
                    )
                    errors.append({"row": row_number, "message": message})
                    continue
                created.append(serializer.save())

        return Response(
            {
                "created": len(created),
                "errors": errors,
                "transactions": TransactionSerializer(created, many=True, context=context).data,
            },
            status=200,
        )


# ---------------------------------------------------------------------------
# CategoryBudget
# ---------------------------------------------------------------------------
class CategoryBudgetSerializer(serializers.ModelSerializer):
    reserved = serializers.SerializerMethodField()

    class Meta:
        model = CategoryBudget
        fields = ("id", "category", "amount", "reserved", "period_start", "created_at", "updated_at")
        read_only_fields = ("id", "created_at", "updated_at")

    def validate_category(self, category):
        if category.workspace_id != self.context["workspace"].id:
            raise serializers.ValidationError("La categoría es de otro workspace.")
        # Un grupo SIN subcategorías puede presupuestarse directamente (es su
        # propia unidad, como cualquier categoría hoja). Uno CON subcategorías
        # no: su presupuesto es la suma de las suyas, no algo aparte.
        if category.parent_id is None and category.subcategories.filter(is_deleted=False).exists():
            raise serializers.ValidationError(
                "Este grupo tiene subcategorías; presupuéstalas a ellas en vez de al grupo."
            )
        return category

    def validate_period_start(self, value):
        # El cliente puede mandar cualquier fecha dentro del período que
        # quiere (más simple que pedirle que calcule el inicio exacto) --
        # acá se ajusta al inicio real según el `budget_period` vigente del
        # workspace, igual que hace `set_forward`.
        ws = self.context["workspace"]
        return periods.period_start(value, ws.budget_period, ws.week_start_day)

    def validate(self, attrs):
        category = attrs.get("category") or getattr(self.instance, "category", None)
        period_start = attrs.get("period_start", getattr(self.instance, "period_start", None))
        qs = CategoryBudget.objects.filter(category=category, period_start=period_start)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                "Ya existe un presupuesto para esa categoría en ese período."
            )
        if "amount" in attrs:
            services.check_reserved(category, period_start, attrs["amount"])
        return attrs

    def get_reserved(self, obj) -> str:
        """La parte de `amount` que se aparta para un pago que no llega todos los períodos."""
        workspace = obj.workspace
        if "_reserved" not in self.context:
            self.context["_reserved"] = (
                periods.period_start(
                    timezone.localdate(), workspace.budget_period, workspace.week_start_day
                ),
                services.reserved_by_category(workspace),
            )
        current, reserved = self.context["_reserved"]
        amount = reserved.get(obj.category_id, 0) if obj.period_start >= current else 0
        return f"{min(amount, obj.amount):.2f}"

    def create(self, validated_data):
        validated_data["workspace"] = self.context["workspace"]
        return super().create(validated_data)

    def update(self, instance, validated_data):
        if "amount" in validated_data:
            instance.moved_amount = 0  # El monto elegido a mano reemplaza lo movido.
        return super().update(instance, validated_data)


class SetForwardBudgetSerializer(serializers.Serializer):
    category = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all())
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    # Cualquier fecha dentro del período deseado -- se ajusta al inicio real
    # server-side (ver `CategoryBudgetViewSet.set_forward`).
    period_start = serializers.DateField()


class CoverBudgetSerializer(serializers.Serializer):
    from_category = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all())
    to_category = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all())
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))
    period_start = serializers.DateField()

    def validate(self, attrs):
        workspace = self.context["workspace"]
        source, target = attrs["from_category"], attrs["to_category"]
        if source.id == target.id:
            raise serializers.ValidationError("Elegí dos categorías distintas.")
        for field in ("from_category", "to_category"):
            category = attrs[field]
            if category.workspace_id != workspace.id:
                raise serializers.ValidationError({field: "La categoría es de otro workspace."})
            if category.parent_id is None and category.subcategories.filter(is_deleted=False).exists():
                raise serializers.ValidationError({field: "Elegí una de sus subcategorías."})
        attrs["period_start"] = periods.period_start(
            attrs["period_start"], workspace.budget_period, workspace.week_start_day
        )
        return attrs


class CategoryBudgetViewSet(WorkspaceScopedViewSet):
    serializer_class = CategoryBudgetSerializer
    queryset = CategoryBudget.objects.select_related("workspace", "category").all()
    filterset_fields = {"period_start": ["exact"], "category": ["exact"]}

    def perform_destroy(self, instance):
        services.check_reserved(instance.category, instance.period_start, Decimal("0"))
        super().perform_destroy(instance)

    @action(detail=False, methods=["post"], url_path="set-forward")
    def set_forward(self, request):
        """
        Fija el presupuesto de una categoría para un período y lo propaga a
        los siguientes: cada período futuro que no tenía presupuesto propio,
        o que coincidía con el monto anterior de este, se actualiza al nuevo
        monto -- hasta el primero que el usuario ya haya personalizado con
        un valor distinto, donde se corta la propagación. Los períodos
        anteriores nunca se tocan, así se conserva el histórico.
        """
        serializer = SetForwardBudgetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        category = serializer.validated_data["category"]
        if category.workspace_id != request.workspace.id:
            raise ValidationError({"category": "La categoría es de otro workspace."})
        if category.parent_id is None and category.subcategories.filter(is_deleted=False).exists():
            raise ValidationError(
                {"category": "Este grupo tiene subcategorías; presupuéstalas a ellas en vez de al grupo."}
            )
        amount = serializer.validated_data["amount"]
        budget_period = request.workspace.budget_period
        start = periods.period_start(
            serializer.validated_data["period_start"], budget_period, request.workspace.week_start_day
        )
        services.check_reserved(category, start, amount)

        current = CategoryBudget.objects.filter(category=category, period_start=start).first()
        # Sin lo que se movió con `cover`: eso es de este período y no hace que los
        # siguientes parezcan personalizados.
        old_amount = current.amount - current.moved_amount if current else None
        if current:
            current.amount = amount
            current.moved_amount = 0
            current.save(update_fields=["amount", "moved_amount"])
        else:
            current = CategoryBudget.objects.create(
                workspace=request.workspace, category=category,
                period_start=start, amount=amount,
            )

        periods_touched = 1
        cursor = start
        for _ in range(services.FORWARD_HORIZON_BY_PERIOD[budget_period]):
            cursor = periods.next_period_start(cursor, budget_period)
            future = CategoryBudget.objects.filter(category=category, period_start=cursor).first()
            if future is None:
                CategoryBudget.objects.create(
                    workspace=request.workspace, category=category,
                    period_start=cursor, amount=amount,
                )
                periods_touched += 1
            elif old_amount is not None and future.amount == old_amount:
                future.amount = amount
                future.save(update_fields=["amount"])
                periods_touched += 1
            else:
                break  # período ya personalizado por el usuario: no seguimos

        data = CategoryBudgetSerializer(current).data
        data["periods_touched"] = periods_touched
        return Response(data)

    @extend_schema(request=CoverBudgetSerializer, responses=CategoryBudgetSerializer(many=True))
    @action(detail=False, methods=["post"])
    def cover(self, request):
        """Pasa presupuesto de una categoría a otra, sólo en ese período. Deshacerlo
        es llamarlo al revés."""
        serializer = CoverBudgetSerializer(
            data=request.data, context={"workspace": request.workspace}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        amount, start = data["amount"], data["period_start"]

        with db_transaction.atomic():
            budgets = {
                b.category_id: b
                for b in CategoryBudget.objects.select_for_update().filter(
                    category__in=[data["from_category"], data["to_category"]], period_start=start
                ).order_by("category_id")
            }
            source = budgets.get(data["from_category"].id)
            if source is None or source.amount < amount:
                raise ValidationError({"amount": "Esa categoría no tiene tanto presupuesto."})
            target = budgets.get(data["to_category"].id) or CategoryBudget(
                workspace=request.workspace, category=data["to_category"],
                period_start=start, amount=Decimal("0"),
            )
            source.amount -= amount
            source.moved_amount -= amount
            target.amount += amount
            target.moved_amount += amount
            source.save()
            target.save()
        return Response(CategoryBudgetSerializer([source, target], many=True).data)


# ---------------------------------------------------------------------------
# RecurringExpense
# ---------------------------------------------------------------------------
class RecurringExpenseSerializer(WorkspaceScopedSerializerMixin, serializers.ModelSerializer):
    """`type` es opcional al escribir: si se omite y viene `category`, se
    deduce de ahí (igual que TransactionSerializer) -- así el cliente
    viejo que sólo mandaba category/wallet sigue funcionando igual. Para
    una transferencia hay que mandar `type: "transfer"` explícito + `to_wallet`
    (no hay categoría de la que deducirlo)."""

    workspace_child_fields = ("category", "wallet", "to_wallet")
    type = serializers.ChoiceField(choices=RecurringExpense.TYPE_CHOICES, required=False)

    class Meta:
        model = RecurringExpense
        fields = (
            "id", "type", "name", "category", "wallet", "to_wallet", "amount", "frequency",
            "next_due_date", "is_active", "reserved_amount", "created_at", "updated_at",
        )
        read_only_fields = ("id", "reserved_amount", "created_at", "updated_at")

    def validate(self, attrs):
        attrs = super().validate(attrs)
        inst = self.instance

        wallet = attrs.get("wallet") or getattr(inst, "wallet", None)
        to_wallet = attrs.get("to_wallet", getattr(inst, "to_wallet", None))
        category = attrs.get("category", getattr(inst, "category", None))
        txn_type = attrs.get("type") or getattr(inst, "type", None)

        # `max_active_recurring` sólo importa cuando esto ACTIVA un recurrente
        # nuevo: crear uno (inst is None) o reactivar uno pausado (was_active
        # False -> True). Editar/pausar uno ya activo, o un create explícito
        # con is_active=False, no suma a la cuenta -- ver `can_add_recurring`.
        was_active = getattr(inst, "is_active", False)
        will_be_active = attrs.get("is_active", was_active if inst is not None else True)
        if will_be_active and not was_active:
            from apps.billing.services import can_add_recurring, plan_for_workspace

            workspace = self.context.get("workspace") or getattr(inst, "workspace", None)
            if workspace is not None and not can_add_recurring(workspace):
                plan = plan_for_workspace(workspace)
                limit = plan.max_active_recurring if plan is not None else None
                if limit == 0:
                    message = (
                        "Los gastos recurrentes son parte de Plus -- pasate a Plus para activarlos."
                    )
                else:
                    message = (
                        f"Tu plan permite hasta {limit} recurrente(s) activo(s) -- "
                        "pausá uno o pasate a un plan con más lugar."
                    )
                raise serializers.ValidationError({"non_field_errors": [message]})

        _reject_if_group_wallet(wallet, "wallet")

        if not txn_type and category is not None:
            txn_type = category.type
            attrs["type"] = txn_type
        if not txn_type:
            raise serializers.ValidationError(
                {"type": "Requerido (o enviá una categoría de la que deducirlo)."}
            )

        if txn_type == RecurringExpense.TYPE_TRANSFER:
            if to_wallet is None:
                raise serializers.ValidationError(
                    {"to_wallet": "Requerida en una transferencia."}
                )
            if wallet is not None and to_wallet.id == wallet.id:
                raise serializers.ValidationError(
                    {"to_wallet": "La cartera destino debe ser distinta de la origen."}
                )
            _reject_if_group_wallet(to_wallet, "to_wallet")
            attrs["category"] = None
        else:
            if category is None:
                raise serializers.ValidationError(
                    {"category": "Requerida en ingresos y gastos."}
                )
            if category.type != txn_type:
                raise serializers.ValidationError(
                    {"category": f"La categoría no es de tipo «{txn_type}»."}
                )
            attrs["to_wallet"] = None

        next_due = attrs.get("next_due_date")
        current = getattr(self.instance, "next_due_date", None)
        # Sólo rechaza si de verdad está ELIGIENDO una fecha pasada nueva --
        # si no cambió (p. ej. ya estaba vencido y sólo se edita el monto),
        # no bloquea: eso lo resuelve el job de generación, no este form.
        if next_due is not None and next_due != current and next_due < timezone.localdate():
            raise serializers.ValidationError(
                {"next_due_date": "No puede ser una fecha pasada."}
            )
        return attrs


class RecurringSuggestionSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=Transaction.TYPE_CHOICES)
    category = serializers.UUIDField()
    category_name = serializers.CharField()
    wallet = serializers.UUIDField()
    wallet_name = serializers.CharField()
    # Comercio o descripción que se repite ("Netflix"); vacío si el patrón
    # sólo se ve por categoría + cartera.
    name = serializers.CharField(allow_blank=True)
    suggested_amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    occurrences = serializers.IntegerField()
    last_date = serializers.DateField()
    suggested_next_due_date = serializers.DateField()


class RecurringSuggestionDismissSerializer(serializers.Serializer):
    category = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all())
    wallet = serializers.PrimaryKeyRelatedField(queryset=Wallet.objects.all())
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)


class ReserveSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()


class RecurringExpenseViewSet(WorkspaceScopedViewSet):
    serializer_class = RecurringExpenseSerializer
    queryset = RecurringExpense.objects.select_related(
        "workspace", "category", "wallet"
    ).all()

    @action(detail=False, methods=["get"])
    def suggestions(self, request):
        """Candidatas a recurrente detectadas en el historial -- ver
        `services.detect_recurring_candidates`. No crea nada: para eso,
        `POST /recurring-expenses/` con estos mismos datos."""
        data = services.detect_recurring_candidates(request.workspace, request.user)
        return Response(RecurringSuggestionSerializer(data, many=True).data)

    def perform_update(self, serializer):
        # Lo apartado depende del monto, la frecuencia y la categoría: se saca con los
        # datos viejos y se vuelve a poner con los nuevos.
        reserved = serializer.instance.reserved_amount > 0
        if reserved:
            services.set_reserve(serializer.instance, False)
        recurring = serializer.save()
        if reserved and self._can_reserve(recurring):
            services.set_reserve(recurring, True)

    def perform_destroy(self, instance):
        if instance.reserved_amount:
            services.set_reserve(instance, False)
        super().perform_destroy(instance)

    @staticmethod
    def _can_reserve(recurring):
        from apps.reports.closing import PERIODS_PER_YEAR

        return (
            recurring.is_active
            and recurring.type == RecurringExpense.TYPE_EXPENSE
            and recurring.category_id is not None
            and not recurring.category.is_savings
            and services.recurring_per_year(recurring.frequency)
            < PERIODS_PER_YEAR[recurring.workspace.budget_period]
        )

    @extend_schema(request=ReserveSerializer, responses=RecurringExpenseSerializer)
    @action(detail=True, methods=["post"])
    def reserve(self, request, pk=None):
        """Suma (o quita) al presupuesto de su categoría la parte de este pago que toca
        apartar en cada período."""
        serializer = ReserveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        recurring = self.get_object()
        enabled = serializer.validated_data["enabled"]
        if enabled:
            if not self._can_reserve(recurring):
                raise ValidationError({"detail": "Este pago no necesita apartarse por partes."})
            if not request.workspace.rollover_surplus:
                raise ValidationError(
                    {"detail": "Encendé «Acumular sobrante» en Ajustar presupuesto para poder juntarlo."}
                )
        services.set_reserve(recurring, enabled)
        return Response(self.get_serializer(recurring).data)

    @action(detail=False, methods=["post"], url_path="dismiss-suggestion")
    def dismiss_suggestion(self, request):
        """"No, gracias" a una sugerencia -- no se le vuelve a mostrar."""
        serializer = RecurringSuggestionDismissSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cat = serializer.validated_data["category"]
        wallet = serializer.validated_data["wallet"]
        if cat.workspace_id != request.workspace.id or wallet.workspace_id != request.workspace.id:
            raise ValidationError("La categoría o la cartera son de otro workspace.")
        services.dismiss_recurring_suggestion(
            request.workspace, cat, wallet, serializer.validated_data["amount"]
        )
        return Response(status=204)


# ---------------------------------------------------------------------------
# InstallmentPurchase
# ---------------------------------------------------------------------------
def _installment_txn_description(purchase) -> str:
    return f"{purchase.description} (compra a {purchase.installments_total} cuotas)"


class InstallmentPurchaseSerializer(WorkspaceScopedSerializerMixin, serializers.ModelSerializer):
    """Una compra a plazo genera UNA sola Transaction (el total, contra su
    `wallet`, el día `start_date`) al crearla -- ver `create`/`update` acá
    abajo. Los campos de cuotas (`installments_paid`, `remaining_amount`,
    etc.) son puro cálculo de solo lectura, anclado a los cortes de `wallet`
    (ver `apps.accounts.services.installment_status`); no hay ningún
    contador que el cliente pueda mover a mano.
    """
    workspace_child_fields = ("category", "wallet")
    installments_paid = serializers.SerializerMethodField()
    is_completed = serializers.SerializerMethodField()
    remaining_amount = serializers.SerializerMethodField()
    current_installment_amount = serializers.SerializerMethodField()
    next_due_date = serializers.SerializerMethodField()

    class Meta:
        model = InstallmentPurchase
        fields = (
            "id", "wallet", "category", "description", "total_amount",
            "installments_total", "start_date", "installments_paid",
            "is_completed", "remaining_amount", "current_installment_amount",
            "next_due_date", "created_at", "updated_at",
        )
        read_only_fields = (
            "id", "installments_paid", "is_completed", "remaining_amount",
            "current_installment_amount", "next_due_date",
            "created_at", "updated_at",
        )

    def _status(self, obj):
        from apps.accounts.services import installment_status

        cached = getattr(obj, "_installment_status_cache", None)
        if cached is None:
            cached = installment_status(obj)
            obj._installment_status_cache = cached
        return cached

    def get_installments_paid(self, obj) -> int:
        return self._status(obj)["installments_paid"]

    def get_is_completed(self, obj) -> bool:
        return self._status(obj)["is_completed"]

    def get_remaining_amount(self, obj) -> Decimal:
        return self._status(obj)["remaining_amount"]

    def get_current_installment_amount(self, obj) -> Decimal:
        return self._status(obj)["current_installment_amount"]

    def get_next_due_date(self, obj) -> dt.date | None:
        return self._status(obj)["next_due_date"]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        wallet = attrs.get("wallet") or getattr(self.instance, "wallet", None)
        _reject_if_group_wallet(wallet, "wallet")
        if wallet is not None and (
            wallet.kind != Wallet.KIND_CREDIT or not wallet.billing_cycle_day
        ):
            raise serializers.ValidationError(
                {"wallet": "Elegí una tarjeta de crédito con fecha de corte configurada."}
            )
        return attrs

    def create(self, validated_data):
        purchase = super().create(validated_data)
        request = self.context.get("request")
        Transaction.objects.create(
            wallet=purchase.wallet,
            category=purchase.category,
            amount=purchase.total_amount,
            description=_installment_txn_description(purchase),
            date=purchase.start_date,
            source=Transaction.SOURCE_INSTALLMENT,
            installment_purchase=purchase,
            created_by=getattr(request, "user", None),
        )
        return purchase

    def update(self, instance, validated_data):
        purchase = super().update(instance, validated_data)
        # Mantiene la única Transaction de la compra en sincro con los
        # cambios del formulario (monto, cartera, categoría, fecha…) -- si
        # no, editar la compra dejaría el saldo/reporte reflejando los datos
        # viejos.
        txn = purchase.transactions.filter(is_deleted=False).first()
        if txn is not None:
            txn.wallet = purchase.wallet
            txn.category = purchase.category
            txn.amount = purchase.total_amount
            txn.date = purchase.start_date
            txn.description = _installment_txn_description(purchase)
            txn.save(
                update_fields=[
                    "wallet", "category", "amount", "date", "description",
                    "currency", "updated_at",
                ]
            )
        return purchase


class InstallmentPurchaseViewSet(WorkspaceScopedViewSet):
    serializer_class = InstallmentPurchaseSerializer
    queryset = InstallmentPurchase.objects.select_related(
        "workspace", "category", "wallet"
    ).all()

    def perform_create(self, serializer):
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "installments")
        serializer.save()

    def perform_destroy(self, instance):
        # La compra y su única Transaction son, en la práctica, un mismo
        # registro -- borrar la compra borra (soft-delete) esa transacción
        # también, para que el saldo de la tarjeta refleje el cambio.
        for txn in instance.transactions.filter(is_deleted=False):
            txn.soft_delete()
        super().perform_destroy(instance)
