from datetime import date as date_cls
from decimal import Decimal

from django.db import transaction as db_transaction
from django.db.models import Q
from django.utils import timezone
from django_filters import rest_framework as filters
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.common.api import WorkspaceScopedViewSet
from apps.workspaces.models import Membership

from .models import Wallet, WalletCard
from .services import (
    aggregated_balances,
    credit_card_statement,
    credit_card_statements_summary,
    guidance_from,
    goal_projection,
    recompute_wallet_balance,
    savings_interest_projection,
    statement_cycles,
    unbilled_activity,
    wallet_card_spending,
    wallet_period_summary,
)


def _parse_as_of(request):
    """(fecha, ok). `ok=False` si viene un ?as_of= inválido."""
    raw = request.query_params.get("as_of")
    if not raw:
        return timezone.localdate(), True
    try:
        return date_cls.fromisoformat(raw), True
    except ValueError:
        return None, False


class WalletCardSerializer(serializers.Serializer):
    """Un plástico adicional (ver docstring de `WalletCard`). Sin `id`: el
    cliente manda la lista completa y se reemplaza entera (ver
    `WalletSerializer.update`), igual que `tag_names` en transacciones."""

    last4 = serializers.RegexField(r"^\d{4}$", error_messages={"invalid": "Deben ser 4 dígitos."})
    label = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")


class GoalContributionRowSerializer(serializers.Serializer):
    user = serializers.IntegerField(allow_null=True)
    name = serializers.CharField()
    contributed = serializers.DecimalField(max_digits=16, decimal_places=2)
    withdrawn = serializers.DecimalField(max_digits=16, decimal_places=2)
    net = serializers.DecimalField(max_digits=16, decimal_places=2)
    share_pct = serializers.FloatField()


class GoalContributionsSerializer(serializers.Serializer):
    opening_balance = serializers.DecimalField(max_digits=16, decimal_places=2)
    total_contributed = serializers.DecimalField(max_digits=16, decimal_places=2)
    goal_amount = serializers.DecimalField(max_digits=16, decimal_places=2, allow_null=True)
    members = GoalContributionRowSerializer(many=True)


class WalletSerializer(serializers.ModelSerializer):
    aggregated_balance = serializers.DecimalField(
        max_digits=16, decimal_places=2, read_only=True
    )
    progress_pct = serializers.FloatField(read_only=True, allow_null=True)
    available_credit = serializers.DecimalField(
        max_digits=16, decimal_places=2, read_only=True, allow_null=True
    )
    bank_name = serializers.CharField(source="bank_schema.bank_name", read_only=True, default=None)
    card_product_name = serializers.CharField(source="card_product.name", read_only=True, default=None)
    card_bank_name = serializers.CharField(source="card_product.bank.name", read_only=True, default=None)
    extra_cards = WalletCardSerializer(many=True, required=False)

    class Meta:
        model = Wallet
        fields = (
            "id",
            "name",
            "purpose",
            "kind",
            "color",
            "parent",
            "currency",
            "opening_balance",
            "current_balance",
            "aggregated_balance",
            "counts_toward_net_worth",
            "low_balance_threshold",
            "credit_limit",
            "available_credit",
            "goal_amount",
            "goal_date",
            "monthly_contribution",
            "is_emergency_fund",
            "savings_interest_rate",
            "savings_interest_rate_period",
            "savings_interest_compounding",
            "progress_pct",
            "card_last4",
            "extra_cards",
            "billing_cycle_day",
            "payment_due_day",
            "interest_rate",
            "min_payment_pct",
            "min_payment_floor",
            "due_date",
            "counterparty",
            "bank_schema",
            "bank_name",
            "card_product",
            "card_product_name",
            "card_bank_name",
            "visibility",
            "owner",
            "is_active",
            "is_archived",
            "sort_order",
            "is_default",
            "created_at",
            "updated_at",
        )
        # current_balance lo mantienen los signals / recompute, no el cliente.
        read_only_fields = ("id", "current_balance", "created_at", "updated_at")

    def to_representation(self, instance):
        # `aggregated_balance` recorre el árbol con una consulta por nodo. Se
        # calcula una vez por workspace y por request (el contexto lo comparten
        # todas las filas de un listado) y se le pasa a cada cartera.
        cache = self.context.setdefault("_aggregated_balances", {})
        if instance.workspace_id not in cache:
            cache[instance.workspace_id] = aggregated_balances(instance.workspace_id)
        instance._aggregated_balance = cache[instance.workspace_id].get(instance.id)
        return super().to_representation(instance)

    def validate_owner(self, user):
        if user is None:
            return user
        workspace = self.context["workspace"]
        if not Membership.objects.filter(workspace=workspace, user=user).exists():
            raise serializers.ValidationError("El owner debe ser miembro del workspace.")
        return user

    def validate_parent(self, parent):
        if parent is None:
            return parent
        workspace = self.context["workspace"]
        if parent.workspace_id != workspace.id:
            raise serializers.ValidationError("La cartera padre es de otro workspace.")
        # sin ciclos: subir por la cadena de padres
        node = parent
        seen = {self.instance.id} if self.instance else set()
        while node is not None:
            if node.id in seen:
                raise serializers.ValidationError("Eso crearía un ciclo de carteras.")
            seen.add(node.id)
            node = node.parent
        # Una cartera padre es puramente un contenedor: su saldo mostrado es
        # la suma de sus hijas, nunca uno propio. Si ya tiene saldo o
        # movimientos propios, agregarle una hija ahora los dejaría
        # escondidos en vez de sumados -- hay que "dividirla" primero (acción
        # `split`, que le pasa toda su actividad a una cuenta nueva).
        if self.instance is None or self.instance.parent_id != parent.id:
            from apps.transactions.models import InstallmentPurchase, RecurringExpense, Transaction

            has_own_activity = (
                bool(parent.opening_balance)
                or Transaction.objects.filter(Q(wallet=parent) | Q(to_wallet=parent)).exists()
                or RecurringExpense.objects.filter(Q(wallet=parent) | Q(to_wallet=parent)).exists()
                or InstallmentPurchase.objects.filter(wallet=parent).exists()
            )
            if has_own_activity:
                raise serializers.ValidationError(
                    "Esa cartera ya tiene saldo o movimientos propios; antes de "
                    "agregarle una hija, dividila (acción \"Dividir cartera\") para "
                    "pasar su actividad a una cuenta nueva."
                )
        return parent

    def validate(self, attrs):
        visibility = attrs.get(
            "visibility",
            getattr(self.instance, "visibility", Wallet.VISIBILITY_SHARED),
        )
        owner = attrs.get("owner", getattr(self.instance, "owner", None))
        if visibility == Wallet.VISIBILITY_PRIVATE and owner is None:
            attrs["owner"] = self.context["request"].user
        if visibility == Wallet.VISIBILITY_SHARED:
            attrs["owner"] = None

        kind = attrs.get("kind", getattr(self.instance, "kind", None))
        card_product = attrs.get("card_product", getattr(self.instance, "card_product", None))
        if card_product is not None and kind != Wallet.KIND_CREDIT:
            raise serializers.ValidationError(
                {"card_product": "Sólo aplica a tarjetas de crédito."}
            )

        purpose = attrs.get("purpose", getattr(self.instance, "purpose", None))
        savings_interest_rate = attrs.get(
            "savings_interest_rate", getattr(self.instance, "savings_interest_rate", None)
        )
        if savings_interest_rate is not None and purpose != Wallet.PURPOSE_SAVINGS:
            raise serializers.ValidationError(
                {"savings_interest_rate": "Sólo aplica a carteras de ahorro."}
            )
        pct = attrs.get("min_payment_pct")
        if pct is not None and not (0 < pct <= 100):
            raise serializers.ValidationError({"min_payment_pct": "Debe estar entre 0 y 100."})
        floor = attrs.get("min_payment_floor")
        if floor is not None and floor < 0:
            raise serializers.ValidationError({"min_payment_floor": "No puede ser negativo."})
        return attrs

    def _sync_extra_cards(self, instance, extra_cards):
        # Reemplazo completo (igual que `tag_names` con `.set()`): el
        # cliente manda la lista final, no altas/bajas incrementales.
        instance.extra_cards.all().delete()
        WalletCard.objects.bulk_create(
            WalletCard(wallet=instance, last4=c["last4"], label=c.get("label", ""))
            for c in extra_cards
        )

    def create(self, validated_data):
        validated_data["workspace"] = self.context["workspace"]
        extra_cards = validated_data.pop("extra_cards", None)
        instance = super().create(validated_data)
        if extra_cards is not None:
            self._sync_extra_cards(instance, extra_cards)
        return instance

    def update(self, instance, validated_data):
        opening_changed = (
            "opening_balance" in validated_data
            and validated_data["opening_balance"] != instance.opening_balance
        )
        extra_cards = validated_data.pop("extra_cards", None)
        instance = super().update(instance, validated_data)
        if opening_changed:
            recompute_wallet_balance(instance)
        if extra_cards is not None:
            self._sync_extra_cards(instance, extra_cards)
        return instance


class WalletFilter(filters.FilterSet):
    class Meta:
        model = Wallet
        fields = {
            "purpose": ["exact"],
            "kind": ["exact"],
            "parent": ["exact", "isnull"],
            "is_active": ["exact"],
            "is_archived": ["exact"],
            "counts_toward_net_worth": ["exact"],
        }


class WalletReorderSerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)


class GoalProjectionSerializer(serializers.Serializer):
    remaining = serializers.DecimalField(max_digits=16, decimal_places=2)
    monthly_rate = serializers.DecimalField(max_digits=16, decimal_places=2, allow_null=True)
    months_to_goal = serializers.IntegerField(allow_null=True)
    projected_date = serializers.DateField(allow_null=True)
    on_track = serializers.BooleanField(allow_null=True)


class StatementInstallmentLineSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    description = serializers.CharField()
    installments_pending = serializers.IntegerField()
    installments_total = serializers.IntegerField()
    amount_pending = serializers.DecimalField(max_digits=16, decimal_places=2)
    next_installment_amount = serializers.DecimalField(max_digits=16, decimal_places=2)
    next_installment_cutoff = serializers.DateField()


class CreditCardStatementSerializer(serializers.Serializer):
    cutoff_date = serializers.DateField()
    next_cutoff_date = serializers.DateField()
    payment_due_date = serializers.DateField(allow_null=True)
    credit_limit = serializers.DecimalField(max_digits=16, decimal_places=2, allow_null=True)
    available = serializers.DecimalField(max_digits=16, decimal_places=2, allow_null=True)
    used = serializers.DecimalField(max_digits=16, decimal_places=2)
    installments_not_due = serializers.DecimalField(max_digits=16, decimal_places=2)
    payoff_today = serializers.DecimalField(max_digits=16, decimal_places=2)
    total_due = serializers.DecimalField(max_digits=16, decimal_places=2)
    installment_lines = StatementInstallmentLineSerializer(many=True)


_M = {"max_digits": 16, "decimal_places": 2}


class StatementCycleSerializer(serializers.Serializer):
    period_start = serializers.DateField()
    cutoff_date = serializers.DateField()
    payment_due_date = serializers.DateField(allow_null=True)
    previous_balance = serializers.DecimalField(**_M)
    purchases = serializers.DecimalField(**_M)
    installments_charged = serializers.DecimalField(**_M)
    payments = serializers.DecimalField(**_M)
    adjustments = serializers.DecimalField(**_M)
    statement_balance = serializers.DecimalField(**_M)
    minimum_payment = serializers.DecimalField(**_M, allow_null=True)
    paid_since_cutoff = serializers.DecimalField(**_M)
    paid_on_time = serializers.DecimalField(**_M)
    remaining = serializers.DecimalField(**_M)
    minimum_remaining = serializers.DecimalField(**_M, allow_null=True)
    status = serializers.CharField()
    interest_if_minimum = serializers.DecimalField(**_M, allow_null=True)
    interest_if_unpaid = serializers.DecimalField(**_M, allow_null=True)


class UnbilledActivitySerializer(serializers.Serializer):
    since = serializers.DateField()
    next_cutoff_date = serializers.DateField()
    purchases = serializers.DecimalField(**_M)
    installments_next = serializers.DecimalField(**_M)
    total = serializers.DecimalField(**_M)


class PaymentGuidanceSerializer(serializers.Serializer):
    phase = serializers.CharField()
    status = serializers.CharField()
    amount = serializers.DecimalField(**_M)
    statement_balance = serializers.DecimalField(**_M)
    minimum_remaining = serializers.DecimalField(**_M, allow_null=True)
    cutoff_date = serializers.DateField()
    due_date = serializers.DateField(allow_null=True)
    days_left = serializers.IntegerField(allow_null=True)
    next_cutoff_date = serializers.DateField()
    next_statement_so_far = serializers.DecimalField(**_M)
    payoff_today = serializers.DecimalField(**_M)


class ReconcileCandidateSerializer(serializers.Serializer):
    # "pending_import" (por revisar), "extra" (de más), "reversed" (al revés) u
    # "other_wallet" (anotado en otra cartera).
    reason = serializers.CharField()
    id = serializers.UUIDField()  # del movimiento, o de la importación en "pending_import"
    description = serializers.CharField()
    date = serializers.DateField(allow_null=True)
    amount = serializers.DecimalField(**_M)
    type = serializers.CharField()
    wallet_name = serializers.CharField()
    exact = serializers.BooleanField()  # explica la diferencia entera


class ReconcileSerializer(serializers.Serializer):
    recorded = serializers.DecimalField(**_M)
    difference = serializers.DecimalField(**_M)
    installments_not_due = serializers.DecimalField(**_M)
    candidates = ReconcileCandidateSerializer(many=True)


class _PreviousPeriodSerializer(serializers.Serializer):
    date_after = serializers.DateField()
    date_before = serializers.DateField()
    inflows = serializers.DecimalField(**_M)
    outflows = serializers.DecimalField(**_M)


class CardSpentSerializer(serializers.Serializer):
    last4 = serializers.CharField()
    label = serializers.CharField(allow_blank=True)
    total = serializers.DecimalField(**_M)
    count = serializers.IntegerField()


class UnknownCardSpentSerializer(serializers.Serializer):
    total = serializers.DecimalField(**_M)
    count = serializers.IntegerField()


class WalletCardSpendingSerializer(serializers.Serializer):
    cards = CardSpentSerializer(many=True)
    # Lo que salió sin que un correo diga con qué plástico.
    unknown = UnknownCardSpentSerializer()


class WalletPeriodSummarySerializer(serializers.Serializer):
    date_after = serializers.DateField()
    date_before = serializers.DateField()
    opening_balance = serializers.DecimalField(**_M)
    inflows = serializers.DecimalField(**_M)
    outflows = serializers.DecimalField(**_M)
    closing_balance = serializers.DecimalField(**_M)
    count = serializers.IntegerField()
    previous = _PreviousPeriodSerializer()


class SavingsInterestProjectionSerializer(serializers.Serializer):
    opening_balance = serializers.DecimalField(max_digits=16, decimal_places=2)
    closing_balance = serializers.DecimalField(max_digits=16, decimal_places=2)
    annual_rate_pct = serializers.DecimalField(max_digits=6, decimal_places=2)
    compounding = serializers.CharField()
    estimated_interest = serializers.DecimalField(max_digits=16, decimal_places=2)
    is_partial_month = serializers.BooleanField()


class CreditCardStatementSummarySerializer(CreditCardStatementSerializer):
    statement_balance = serializers.DecimalField(max_digits=16, decimal_places=2)
    remaining = serializers.DecimalField(max_digits=16, decimal_places=2)
    minimum_remaining = serializers.DecimalField(max_digits=16, decimal_places=2, allow_null=True)
    minimum_payment = serializers.DecimalField(max_digits=16, decimal_places=2, allow_null=True)
    status = serializers.CharField()
    guidance = PaymentGuidanceSerializer()
    wallet_id = serializers.UUIDField()
    wallet_name = serializers.CharField()
    currency = serializers.CharField()
    card_last4 = serializers.CharField(allow_null=True, allow_blank=True)


class WalletViewSet(WorkspaceScopedViewSet):
    """Carteras del workspace activo. Las privadas solo las ve su owner."""

    serializer_class = WalletSerializer
    filterset_class = WalletFilter
    queryset = (
        Wallet.objects.select_related(
            "workspace", "owner", "parent", "bank_schema", "card_product__bank"
        )
        .prefetch_related("extra_cards")
        .all()
    )

    def get_queryset(self):
        user = self.request.user
        qs = (
            super()
            .get_queryset()
            .filter(Q(visibility=Wallet.VISIBILITY_SHARED) | Q(owner=user))
        )
        # Las archivadas se ocultan salvo que se pidan explícitamente
        # (?is_archived=true o ?is_archived=false lo maneja el FilterSet).
        if "is_archived" not in self.request.query_params:
            qs = qs.filter(is_archived=False)
        return qs

    def _owned_wallet(self, pk):
        """Cartera del workspace (incluye archivadas), respetando privacidad."""
        user = self.request.user
        return (
            Wallet.objects.filter(workspace=self.request.workspace, id=pk)
            .filter(Q(visibility=Wallet.VISIBILITY_SHARED) | Q(owner=user))
            .first()
        )

    @action(detail=True, methods=["post"])
    def archive(self, request, pk=None):
        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        wallet.is_archived = True
        wallet.is_default = False
        wallet.save(update_fields=["is_archived", "is_default", "updated_at"])
        return Response(self.get_serializer(wallet).data)

    @action(detail=True, methods=["post"])
    def unarchive(self, request, pk=None):
        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        wallet.is_archived = False
        wallet.save(update_fields=["is_archived", "updated_at"])
        return Response(self.get_serializer(wallet).data)

    @action(detail=True, methods=["post"])
    def split(self, request, pk=None):
        """Convierte esta cartera en un grupo: crea una cuenta nueva (hija)
        con el nombre pedido y le pasa TODO lo propio de esta cartera --
        saldo de apertura, transacciones (como origen y como destino),
        recurrentes y compras a plazo -- dejando a esta en 0, puramente un
        contenedor cuyo saldo mostrado pasa a ser la suma de sus hijas (ver
        `_reject_if_group_wallet` en transactions/api.py, que es lo que
        impide cargarle algo nuevo directamente de acá en adelante).

        Para cuando una cartera que ya tenía actividad propia necesita
        empezar a agrupar otras (p. ej. separar "Multimoney" en el banco
        real + un fondo de ahorro aparte, ambos bajo el mismo grupo)."""
        from apps.billing.services import require_feature_for_workspace
        from apps.transactions.models import InstallmentPurchase, RecurringExpense, Transaction

        require_feature_for_workspace(self.request.workspace, "wallet_split")
        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)

        name = (request.data.get("name") or "").strip()
        if not name:
            raise serializers.ValidationError({"name": "Requerido."})

        with db_transaction.atomic():
            child = Wallet.objects.create(
                workspace=wallet.workspace,
                parent=wallet,
                name=name,
                purpose=wallet.purpose,
                kind=wallet.kind,
                color=wallet.color,
                currency=wallet.currency,
                opening_balance=wallet.opening_balance,
                counts_toward_net_worth=wallet.counts_toward_net_worth,
                credit_limit=wallet.credit_limit,
                goal_amount=wallet.goal_amount,
                goal_date=wallet.goal_date,
                monthly_contribution=wallet.monthly_contribution,
                card_last4=wallet.card_last4,
                billing_cycle_day=wallet.billing_cycle_day,
                payment_due_day=wallet.payment_due_day,
                interest_rate=wallet.interest_rate,
                due_date=wallet.due_date,
                counterparty=wallet.counterparty,
                visibility=wallet.visibility,
                owner=wallet.owner,
                is_active=wallet.is_active,
                is_archived=wallet.is_archived,
                sort_order=wallet.sort_order,
            )

            Transaction.all_objects.filter(wallet=wallet).update(wallet=child)
            Transaction.all_objects.filter(to_wallet=wallet).update(to_wallet=child)
            RecurringExpense.objects.filter(wallet=wallet).update(wallet=child)
            RecurringExpense.objects.filter(to_wallet=wallet).update(to_wallet=child)
            InstallmentPurchase.objects.filter(wallet=wallet).update(wallet=child)

            if wallet.is_default:
                # save() de Wallet desmarca sola a `wallet` acá (una sola
                # default por workspace) -- sincronizamos el objeto en
                # memoria para que el guardado de abajo no la vuelva a
                # marcar (leería is_default=True viejo si no).
                child.is_default = True
                child.save(update_fields=["is_default", "updated_at"])
                wallet.is_default = False

            wallet.opening_balance = Decimal("0")
            wallet.save(update_fields=["opening_balance", "updated_at"])
            wallet.refresh_from_db()

            recompute_wallet_balance(wallet)
            recompute_wallet_balance(child)

        return Response(
            {
                "parent": self.get_serializer(wallet).data,
                "child": self.get_serializer(child).data,
            },
            status=201,
        )

    @action(detail=True, methods=["get"])
    def projection(self, request, pk=None):
        """Proyección de la meta de ahorro de esta cartera -- ver
        `services.goal_projection`. 404 si no es una cartera de ahorro con
        meta (nada que proyectar)."""
        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        data = goal_projection(wallet)
        if data is None:
            return Response(
                {"detail": "Esta cartera no tiene una meta de ahorro."}, status=404
            )
        return Response(GoalProjectionSerializer(data).data)

    @action(detail=True, methods=["get"])
    def contributions(self, request, pk=None):
        """Aportes por miembro a una cartera de ahorro -- ver
        `services.goal_contributions`. 404 si no es de ahorro."""
        from .services import goal_contributions

        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        data = goal_contributions(wallet)
        if data is None:
            return Response({"detail": "Esta cartera no es de ahorro."}, status=404)
        return Response(GoalContributionsSerializer(data).data)

    @action(detail=True, methods=["get"])
    def statement(self, request, pk=None):
        """Estado de cuenta de esta tarjeta a una fecha dada (`?as_of=`,
        hoy por defecto) -- ver `services.credit_card_statement`."""
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "statements")
        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        as_of, ok = _parse_as_of(request)
        if not ok:
            return Response({"detail": "Fecha inválida."}, status=400)
        data = credit_card_statement(wallet, as_of=as_of)
        if data is None:
            return Response(
                {
                    "detail": "Esta cartera no es una tarjeta de crédito con fecha de corte configurada."
                },
                status=404,
            )
        return Response(CreditCardStatementSerializer(data).data)

    @action(detail=True, methods=["get"], url_path="statement-cycles")
    def statement_cycles(self, request, pk=None):
        """Los últimos estados de cuenta de esta tarjeta, uno por corte (el
        más reciente primero; `?count=` 1-24, 6 por defecto), más lo que ya
        va al próximo estado -- ver `services.statement_cycle`."""
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "statements")
        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        if wallet.kind != Wallet.KIND_CREDIT or not wallet.billing_cycle_day:
            return Response(
                {"detail": "Esta cartera no es una tarjeta de crédito con fecha de corte configurada."},
                status=404,
            )
        try:
            count = min(max(int(request.query_params.get("count", 6)), 1), 24)
        except ValueError:
            return Response({"detail": "count inválido."}, status=400)
        cycles = statement_cycles(wallet, count=count)
        unbilled = unbilled_activity(wallet)
        today = timezone.localdate()
        guidance = guidance_from(cycles[0], credit_card_statement(wallet, as_of=today), unbilled, today)
        return Response(
            {
                "cycles": StatementCycleSerializer(cycles, many=True).data,
                "unbilled": UnbilledActivitySerializer(unbilled).data,
                "guidance": PaymentGuidanceSerializer(guidance).data,
            }
        )

    @extend_schema(
        parameters=[OpenApiParameter("balance", OpenApiTypes.DECIMAL, required=True)],
        responses=ReconcileSerializer,
    )
    @action(detail=True, methods=["get"])
    def reconcile(self, request, pk=None):
        """Diferencia entre lo registrado y `?balance=` (el saldo del banco, negativo si
        se debe), con los movimientos que la pueden explicar -- ver `reconcile.py`."""
        from .reconcile import is_group, reconcile

        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        if is_group(wallet):
            raise serializers.ValidationError(
                {"detail": "Esta cartera agrupa a otras: cuadrá cada una por separado."}
            )
        field = serializers.DecimalField(**_M)
        try:
            balance = field.run_validation(request.query_params.get("balance"))
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"balance": exc.detail})
        return Response(ReconcileSerializer(reconcile(wallet, request.user, balance)).data)

    @action(detail=True, methods=["get"], url_path="period-summary")
    def period_summary(self, request, pk=None):
        """Saldo inicial / entradas / salidas / saldo final de esta cartera
        entre `?date_after=` y `?date_before=` (inclusive), más el período
        anterior para comparar -- ver `services.wallet_period_summary`."""
        return self._for_period(
            pk, lambda *args: WalletPeriodSummarySerializer(wallet_period_summary(*args)).data
        )

    @extend_schema(responses=WalletCardSpendingSerializer)
    @action(detail=True, methods=["get"], url_path="card-spending")
    def card_spending(self, request, pk=None):
        """Cuánto se gastó con cada plástico de esta cartera entre `?date_after=` y
        `?date_before=` (inclusive) -- ver `services.wallet_card_spending`."""
        return self._for_period(
            pk, lambda *args: WalletCardSpendingSerializer(wallet_card_spending(*args)).data
        )

    def _for_period(self, pk, build):
        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        try:
            start = date_cls.fromisoformat(self.request.query_params["date_after"])
            end = date_cls.fromisoformat(self.request.query_params["date_before"])
        except (KeyError, ValueError):
            return Response({"detail": "date_after y date_before son obligatorias (AAAA-MM-DD)."}, status=400)
        if end < start or (end - start).days > 3660:
            return Response({"detail": "Rango de fechas inválido."}, status=400)
        return Response(build(wallet, start, end))

    @action(detail=True, methods=["get"], url_path="interest-projection")
    def interest_projection(self, request, pk=None):
        """Reporte de interés estimado a ganar en un mes dado (`?year=&month=`,
        el mes en curso por defecto) para una cartera de ahorro con
        `savings_interest_rate` configurada -- ver
        `services.savings_interest_projection`."""
        wallet = self._owned_wallet(pk)
        if wallet is None:
            return Response({"detail": "No encontrada."}, status=404)
        if wallet.purpose != Wallet.PURPOSE_SAVINGS:
            return Response(
                {"detail": "Esta cartera no es de ahorro."}, status=404
            )
        if not wallet.savings_interest_rate:
            return Response(
                {"detail": "Esta cartera no tiene una tasa de interés configurada."},
                status=404,
            )
        today = timezone.localdate()
        try:
            year = int(request.query_params.get("year", today.year))
            month = int(request.query_params.get("month", today.month))
        except ValueError:
            return Response({"detail": "year/month inválidos."}, status=400)
        if not 1 <= month <= 12:
            return Response({"detail": "year/month inválidos."}, status=400)
        data = savings_interest_projection(wallet, year, month)
        return Response(SavingsInterestProjectionSerializer(data).data)

    @action(detail=False, methods=["get"])
    def statements(self, request):
        """Estado de cuenta de todas las tarjetas de crédito del workspace
        (siempre a hoy) -- para el listado en Herramientas."""
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(request.workspace, "statements")
        data = credit_card_statements_summary(request.workspace, request.user)
        return Response(CreditCardStatementSummarySerializer(data, many=True).data)

    @action(detail=False, methods=["post"])
    def reorder(self, request):
        ser = WalletReorderSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        ids = [str(i) for i in ser.validated_data["ids"]]
        owned = {str(w.id): w for w in self.get_queryset().filter(id__in=ids)}
        for position, wid in enumerate(ids):
            wallet = owned.get(wid)
            if wallet and wallet.sort_order != position:
                wallet.sort_order = position
                wallet.save(update_fields=["sort_order", "updated_at"])
        return Response({"reordered": len(owned)})
