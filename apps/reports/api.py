import datetime as dt
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common import periods
from apps.common.api import AtomicOnlyForWritesMixin, HasWorkspaceMembership, WorkspaceScopedViewSet

from . import services
from .models import MonthlySnapshot

def _Money(**kwargs):
    return serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True, **kwargs)


class MonthlySnapshotSerializer(serializers.ModelSerializer):
    class Meta:
        model = MonthlySnapshot
        fields = (
            "id", "month", "year", "total_net_worth", "total_income",
            "total_expenses", "created_at",
        )
        read_only_fields = fields


class MonthlySnapshotViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    """
    Histórico mensual del workspace activo. Solo lectura: los snapshots los
    genera la tarea de cierre de mes (Celery Beat), no el cliente.
    """

    serializer_class = MonthlySnapshotSerializer
    permission_classes = WorkspaceScopedViewSet.permission_classes
    queryset = MonthlySnapshot.objects.select_related("workspace").all()

    def get_queryset(self):
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(self.request.workspace, "net_worth_history")
        return super().get_queryset().filter(workspace=self.request.workspace)


# ---------------------------------------------------------------------------
# Serializers de salida de los reportes (dan tipos al esquema OpenAPI y
# fuerzan el formato string de los montos, como el resto del API)
# ---------------------------------------------------------------------------
class NetWorthByPurposeSerializer(serializers.Serializer):
    spending = _Money()
    savings = _Money()
    debt = _Money()
    asset = _Money()


class NetWorthSerializer(serializers.Serializer):
    net = _Money()
    by_purpose = NetWorthByPurposeSerializer()
    base_currency = serializers.CharField()


_PERIOD_START = OpenApiParameter(
    "period_start", str,
    description="YYYY-MM-DD dentro del período deseado (default: hoy). "
    "Se ajusta server-side al inicio real según `workspace.budget_period`.",
)


class BudgetRowSerializer(serializers.Serializer):
    category = serializers.UUIDField()
    category_name = serializers.CharField(allow_null=True)
    budgeted = _Money()
    spent = _Money()
    remaining = _Money()
    provision = _Money()
    # Meta de ahorro: `spent` es lo apartado y pasarse de `budgeted` es bueno.
    is_savings = serializers.BooleanField()


class BudgetTotalsSerializer(serializers.Serializer):
    budgeted = _Money()
    # Lo acumulado de períodos anteriores: `remaining` ya lo incluye.
    provision = _Money()
    spent = _Money()
    remaining = _Money()


class BudgetGroupSerializer(serializers.Serializer):
    group = serializers.UUIDField(allow_null=True)
    group_name = serializers.CharField()
    is_savings = serializers.BooleanField()
    budgeted = _Money()
    provision = _Money()
    spent = _Money()
    remaining = _Money()
    rows = BudgetRowSerializer(many=True)


class BudgetReportSerializer(serializers.Serializer):
    period_start = serializers.DateField()
    period_end = serializers.DateField()
    base_currency = serializers.CharField()
    rows = BudgetRowSerializer(many=True)
    groups = BudgetGroupSerializer(many=True)
    # Sólo gasto; las metas de ahorro se suman aparte.
    totals = BudgetTotalsSerializer()
    savings = BudgetTotalsSerializer()
    # Gastado en el período pero marcado "fuera de presupuesto".
    off_budget = _Money()


class ScheduledItemSerializer(serializers.Serializer):
    date = serializers.DateField()
    kind = serializers.ChoiceField(choices=["recurring", "installment", "card_payment", "debt_due"])
    # income/expense/transfer -- de un recurrente puede salir cualquiera de
    # los 3 (ver `RecurringExpense.type`); las otras 3 `kind` siempre son
    # salidas de dinero ("expense").
    type = serializers.ChoiceField(choices=["income", "expense", "transfer"])
    source_id = serializers.UUIDField()
    description = serializers.CharField()
    amount = _Money()
    category = serializers.UUIDField(allow_null=True)
    category_name = serializers.CharField(allow_null=True)
    wallet = serializers.UUIDField()
    wallet_name = serializers.CharField()
    # Solo un recurrente de tipo transferencia (p. ej. aporte automático a
    # una cartera de ahorro con meta) los trae.
    to_wallet = serializers.UUIDField(allow_null=True)
    to_wallet_name = serializers.CharField(allow_null=True)


class CashflowPointSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    month = serializers.IntegerField()
    income = _Money()
    expenses = _Money()
    net = _Money()
    # Lo apartado menos lo retirado: no está en `income` ni en `expenses`.
    savings = _Money()


class SpendRowSerializer(serializers.Serializer):
    category = serializers.UUIDField()
    category_name = serializers.CharField(allow_null=True)
    spent = _Money()


class DashboardSummarySerializer(serializers.Serializer):
    month = CashflowPointSerializer()
    # `allow_null`: en el gratis (sin la feature "net_worth", ver
    # DashboardSummaryView.get) el patrimonio neto no se calcula ni se manda
    # -- el cliente lo trata como "sin patrimonio en tu plan", no como 0.
    net_worth = serializers.DecimalField(
        max_digits=16, decimal_places=2, read_only=True, allow_null=True
    )
    base_currency = serializers.CharField()
    pending_email_imports = serializers.IntegerField()
    top_expense_categories = SpendRowSerializer(many=True)


class TrendMonthSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    month = serializers.IntegerField()


class CategoryTrendSerializer(serializers.Serializer):
    category = serializers.UUIDField()
    category_name = serializers.CharField(allow_null=True)
    # Un monto por mes, en el mismo orden que `months` de la respuesta.
    amounts = serializers.ListField(child=_Money())
    # Mes en curso vs. el anterior -- puede ser negativo (bajó).
    change = serializers.DecimalField(max_digits=16, decimal_places=2, read_only=True)
    change_pct = serializers.FloatField(allow_null=True, read_only=True)


class CategoryTrendsSerializer(serializers.Serializer):
    months = TrendMonthSerializer(many=True)
    categories = CategoryTrendSerializer(many=True)


# ---------------------------------------------------------------------------
# Endpoints de agregación (solo lectura, workspace del header)
# ---------------------------------------------------------------------------
class _BaseReportView(AtomicOnlyForWritesMixin, APIView):
    permission_classes = [IsAuthenticated, HasWorkspaceMembership]

    def budget_period_start(self, request):
        """Cualquier fecha dentro del período deseado (default: hoy),
        ajustada al inicio real del período según `workspace.budget_period`
        -- mismo criterio que `CategoryBudgetSerializer.validate_period_start`."""
        raw = request.query_params.get("period_start")
        if raw is None:
            d = timezone.localdate()
        else:
            try:
                d = dt.date.fromisoformat(raw)
            except ValueError:
                raise ValidationError({"period_start": "Debe ser una fecha YYYY-MM-DD."})
        ws = request.workspace
        return periods.period_start(d, ws.budget_period, ws.week_start_day)


class BudgetReportView(_BaseReportView):
    """Presupuesto vs. gasto real por categoría, para el período de
    `workspace.budget_period` que contiene a `?period_start=` (default: hoy)."""

    @extend_schema(parameters=[_PERIOD_START], responses=BudgetReportSerializer)
    def get(self, request):
        period_start = self.budget_period_start(request)
        data = services.budget_vs_actual(request.workspace, request.user, period_start)
        return Response(BudgetReportSerializer(data).data)


class NetWorthView(_BaseReportView):
    """Desglose del patrimonio neto actual."""

    @extend_schema(responses=NetWorthSerializer)
    def get(self, request):
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(request.workspace, "net_worth")
        data = services.net_worth_breakdown(request.workspace, request.user)
        return Response(NetWorthSerializer(data).data)


class CashflowView(_BaseReportView):
    """Serie mensual de ingresos/gastos/neto. `?months=` (default 6, máx 24)."""

    @extend_schema(
        parameters=[OpenApiParameter("months", int, description="1-24 (default 6)")],
        responses=CashflowPointSerializer(many=True),
    )
    def get(self, request):
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(request.workspace, "advanced_reports")
        try:
            months = int(request.query_params.get("months", 6))
        except (TypeError, ValueError):
            raise ValidationError({"months": "Debe ser un entero."})
        months = max(1, min(months, 24))
        data = services.monthly_cashflow(request.workspace, request.user, months=months)
        return Response(CashflowPointSerializer(data, many=True).data)


class CategoryTrendsView(_BaseReportView):
    """Gasto por categoría mes a mes + cuáles crecieron más. `?months=` (default 6, máx 24)."""

    @extend_schema(
        parameters=[OpenApiParameter("months", int, description="1-24 (default 6)")],
        responses=CategoryTrendsSerializer,
    )
    def get(self, request):
        from apps.billing.services import require_feature_for_workspace

        require_feature_for_workspace(request.workspace, "advanced_reports")
        try:
            months = int(request.query_params.get("months", 6))
        except (TypeError, ValueError):
            raise ValidationError({"months": "Debe ser un entero."})
        months = max(1, min(months, 24))
        data = services.category_trends(request.workspace, request.user, months=months)
        return Response(CategoryTrendsSerializer(data).data)


class DashboardSummaryView(_BaseReportView):
    """Resumen para la pantalla principal: mes actual, patrimonio, pendientes, top gastos."""

    @extend_schema(responses=DashboardSummarySerializer)
    def get(self, request):
        from apps.billing.services import has_feature_for_workspace

        data = services.dashboard_summary(request.workspace, request.user)
        # El resto del resumen (mes, pendientes, top gastos) es del gratis --
        # sólo el patrimonio neto se calló acá (no se elimina todo el
        # endpoint, que sería tirar el resumen entero por una sola cifra).
        if not has_feature_for_workspace(request.workspace, "net_worth"):
            data["net_worth"] = None
        return Response(DashboardSummarySerializer(data).data)


class ScheduledView(_BaseReportView):
    """Transacciones programadas (recurrentes, cuotas, pago de tarjeta,
    vencimiento de deuda) en el rango pedido, sin crear nada.

    `?until=YYYY-MM-DD` (default: fin del mes actual), `?since=YYYY-MM-DD`
    (default: hoy) -- cualquier rango, no sólo hacia adelante (lo usa
    también el calendario financiero para navegar meses).

    Sin gate de `"calendar"` a propósito: alimenta también la tarjeta
    "PROGRAMADO" y los marcadores de la lista normal, que SÍ están en el
    gratis -- gatearla acá rompería esas dos cosas para todo el mundo. La
    pestaña Calendario del gratis se gatea sólo del lado del frontend (ver
    moneyapp, dashboard.tsx).
    """

    @extend_schema(
        parameters=[
            OpenApiParameter("until", str, description="Fecha límite (default: fin de mes)"),
            OpenApiParameter("since", str, description="Desde (default: hoy)"),
        ],
        responses=ScheduledItemSerializer(many=True),
    )
    def get(self, request):
        from datetime import date

        def _parse(name):
            raw = request.query_params.get(name)
            if not raw:
                return None
            try:
                return date.fromisoformat(raw)
            except ValueError:
                raise ValidationError({name: "Fecha ISO inválida (YYYY-MM-DD)."})

        data = services.upcoming_scheduled(
            request.workspace, request.user, until=_parse("until"), since=_parse("since")
        )
        return Response(ScheduledItemSerializer(data, many=True).data)


# ---------------------------------------------------------------------------
# Planificación (ver `planning.py`)
# ---------------------------------------------------------------------------
class MemberSpendingRowSerializer(serializers.Serializer):
    user = serializers.IntegerField(allow_null=True)
    name = serializers.CharField()
    spent = _Money()
    count = serializers.IntegerField()
    share_pct = serializers.FloatField()


class MemberSpendingSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    month = serializers.IntegerField()
    base_currency = serializers.CharField()
    total = _Money()
    members = MemberSpendingRowSerializer(many=True)


class MemberSpendingView(_BaseReportView):
    """Gasto del mes por miembro: quién pagó (si la transacción se dividió
    entre personas) o quién la cargó. `?year=&month=` (default: el actual)."""

    @extend_schema(
        parameters=[
            OpenApiParameter("year", int, description="Año (default: el actual)"),
            OpenApiParameter("month", int, description="1-12 (default: el actual)"),
        ],
        responses=MemberSpendingSerializer,
    )
    def get(self, request):
        from . import planning

        today = timezone.localdate()
        try:
            year = int(request.query_params.get("year", today.year))
            month = int(request.query_params.get("month", today.month))
        except (TypeError, ValueError):
            raise ValidationError({"detail": "year y month tienen que ser enteros."})
        if not (1 <= month <= 12) or not (2000 <= year <= 2100):
            raise ValidationError({"detail": "Mes o año fuera de rango."})
        data = planning.member_spending(request.workspace, request.user, year, month)
        return Response(MemberSpendingSerializer(data).data)


class CanAffordCategorySerializer(serializers.Serializer):
    category = serializers.UUIDField()
    category_name = serializers.CharField()
    budgeted = _Money()
    spent = _Money()
    remaining_before = _Money()
    remaining_after = _Money()
    has_budget = serializers.BooleanField()


class CanAffordSerializer(serializers.Serializer):
    amount = _Money()
    base_currency = serializers.CharField()
    period_start = serializers.DateField()
    period_end = serializers.DateField()
    days_left = serializers.IntegerField()
    basis = serializers.ChoiceField(choices=["budget", "cashflow"])
    committed = _Money()
    available_before = _Money()
    available_after = _Money()
    category = CanAffordCategorySerializer(allow_null=True)
    verdict = serializers.ChoiceField(choices=["ok", "tight", "over"])


class CanAffordInputSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))
    category = serializers.UUIDField(required=False, allow_null=True)


class CanAffordView(_BaseReportView):
    """"¿Me alcanza?": cómo quedarían la categoría y el presupuesto del
    período si hoy se gastara `?amount=` (moneda base), opcionalmente en
    `?category=`. No crea nada."""

    @extend_schema(
        parameters=[
            OpenApiParameter("amount", str, required=True, description="Monto, en la moneda base"),
            OpenApiParameter("category", str, description="UUID de una categoría de gasto"),
        ],
        responses=CanAffordSerializer,
    )
    def get(self, request):
        from apps.transactions.models import Category

        from . import planning

        params = CanAffordInputSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        category = None
        category_id = params.validated_data.get("category")
        if category_id:
            category = Category.objects.filter(
                id=category_id, workspace=request.workspace
            ).first()
            if category is None:
                raise ValidationError({"category": "No existe en este presupuesto."})
        data = planning.can_afford(
            request.workspace, request.user, params.validated_data["amount"], category=category
        )
        return Response(CanAffordSerializer(data).data)


class ReviewItemSerializer(serializers.Serializer):
    category = serializers.UUIDField()
    category_name = serializers.CharField(allow_null=True)
    amount = _Money()


class ReviewOverSerializer(ReviewItemSerializer):
    # En cuántos de los períodos comparados se pasó.
    times = serializers.IntegerField()


class BudgetSuggestionSerializer(serializers.Serializer):
    category = serializers.UUIDField()
    category_name = serializers.CharField(allow_null=True)
    current = _Money()
    average = _Money()
    suggested = _Money()


class PeriodReviewSerializer(serializers.Serializer):
    period_start = serializers.DateField()
    period_end = serializers.DateField()
    next_start = serializers.DateField()
    is_closed = serializers.BooleanField()
    periods_compared = serializers.IntegerField()
    base_currency = serializers.CharField()
    income = _Money()
    expenses = _Money()
    savings = _Money()
    net = _Money()
    previous_expenses = _Money(allow_null=True)
    budget = BudgetTotalsSerializer()
    over = ReviewOverSerializer(many=True)
    surplus = ReviewItemSerializer(many=True)
    surplus_total = _Money()
    # Lo que se puede pasar a ahorro, descontándolo de lo acumulado (ver el POST).
    movable = ReviewItemSerializer(many=True)
    movable_total = _Money()
    rollover_surplus = serializers.BooleanField()
    suggestions = BudgetSuggestionSerializer(many=True)


class TransferPartSerializer(serializers.Serializer):
    to_wallet = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))


class MoveSurplusSerializer(serializers.Serializer):
    period_start = serializers.DateField()
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))
    from_wallet = serializers.UUIDField()
    to_wallet = serializers.UUIDField()


def _create_transfer(request, from_wallet, to_wallet, amount, description):
    """Una transferencia de hoy en la moneda base, con las validaciones de siempre."""
    from apps.accounts.models import Wallet
    from apps.transactions.api import TransactionSerializer

    base = request.workspace.base_currency
    if Wallet.objects.filter(
        workspace=request.workspace, id__in=[from_wallet, to_wallet]
    ).exclude(currency=base).exists():
        raise ValidationError({"detail": f"Las dos carteras tienen que estar en {base}."})
    serializer = TransactionSerializer(
        data={
            "type": "transfer", "wallet": from_wallet, "to_wallet": to_wallet,
            "amount": amount, "date": timezone.localdate(), "description": description,
        },
        context={"request": request, "workspace": request.workspace},
    )
    serializer.is_valid(raise_exception=True)
    return serializer.save()


class PeriodReviewView(_BaseReportView):
    """Cierre guiado de un período (default: el último terminado): en qué te pasaste, qué
    sobró y qué presupuesto poner en el siguiente."""

    @extend_schema(parameters=[_PERIOD_START], responses=PeriodReviewSerializer)
    def get(self, request):
        from . import closing

        start = self.budget_period_start(request) if "period_start" in request.query_params else None
        data = closing.period_review(request.workspace, request.user, start)
        return Response(PeriodReviewSerializer(data).data)

    @extend_schema(request=MoveSurplusSerializer, responses=PeriodReviewSerializer)
    def post(self, request):
        """Pasa a ahorro lo que sobró: crea la transferencia y lo descuenta de lo
        acumulado, para no contarlo dos veces."""
        from . import closing, provisions

        serializer = MoveSurplusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        ws = request.workspace
        start = periods.period_start(data["period_start"], ws.budget_period, ws.week_start_day)
        with transaction.atomic():
            # El sobrante tiene que estar ya en lo acumulado para poder descontarlo. Esto
            # además bloquea el presupuesto: dos toques seguidos no lo pasan dos veces.
            services.close_previous_budget_period(ws)
            review = closing.period_review(ws, request.user, start)
            if data["amount"] > review["movable_total"]:
                raise ValidationError(
                    {"amount": f"De ese período quedan {review['movable_total']:.2f} para pasar."}
                )
            transfer = _create_transfer(
                request, data["from_wallet"], data["to_wallet"], data["amount"],
                "Lo que sobró del presupuesto",
            )
            provisions.take_from_provisions(review["movable"], data["amount"], transfer)
        return Response(
            PeriodReviewSerializer(closing.period_review(ws, request.user, start)).data
        )


class FixedCostSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    category = serializers.UUIDField(allow_null=True)
    category_name = serializers.CharField(allow_null=True)
    amount = _Money()
    frequency = serializers.CharField()
    next_due_date = serializers.DateField()
    monthly = _Money()
    yearly = _Money()
    # Cuánto apartar por período de presupuesto; null si ya se paga así de seguido.
    reserve = _Money(allow_null=True)
    # Empezando hoy, lo que faltaría la primera vez que se pague.
    first_shortfall = _Money(allow_null=True)
    is_reserved = serializers.BooleanField()


class PriceIncreaseSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    currency = serializers.CharField()
    old_amount = _Money()
    new_amount = _Money()
    date = serializers.DateField()
    transaction = serializers.UUIDField()
    recurring = serializers.UUIDField(allow_null=True)


class FixedCostsSerializer(serializers.Serializer):
    base_currency = serializers.CharField()
    budget_period = serializers.CharField()
    monthly = _Money()
    yearly = _Money()
    items = FixedCostSerializer(many=True)
    price_increases = PriceIncreaseSerializer(many=True)


class FixedCostsView(_BaseReportView):
    """Suscripciones y pagos fijos: cuánto suman al mes y al año, cuáles subieron de
    precio y cuánto apartar para los que no son mensuales."""

    @extend_schema(responses=FixedCostsSerializer)
    def get(self, request):
        from . import closing

        return Response(
            FixedCostsSerializer(closing.fixed_costs(request.workspace, request.user)).data
        )


class DebtSerializer(serializers.Serializer):
    wallet = serializers.UUIDField()
    name = serializers.CharField()
    balance = _Money()
    interest_rate = _Money(allow_null=True)
    minimum = _Money()
    # La tarjeta no tiene configurado su mínimo: es una aproximación.
    minimum_estimated = serializers.BooleanField()


class PayoffStepSerializer(serializers.Serializer):
    wallet = serializers.UUIDField()
    name = serializers.CharField()
    month = serializers.IntegerField()


class PayoffSerializer(serializers.Serializer):
    # null: con ese pago no se termina nunca.
    months = serializers.IntegerField(allow_null=True)
    interest = _Money(allow_null=True)
    order = PayoffStepSerializer(many=True)


class DebtPlanSerializer(serializers.Serializer):
    base_currency = serializers.CharField()
    debts = DebtSerializer(many=True)
    total = _Money()
    minimums = _Money()
    extra = _Money()
    missing_rate = serializers.BooleanField()
    minimums_only = PayoffSerializer(allow_null=True)
    avalanche = PayoffSerializer(allow_null=True)
    snowball = PayoffSerializer(allow_null=True)


class DebtPlanInputSerializer(serializers.Serializer):
    extra = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=Decimal("0"), required=False,
        default=Decimal("0"),
    )


class DebtPlanView(_BaseReportView):
    """Qué deuda pagar primero, en cuánto se termina y cuántos intereses cuesta, pagando
    los mínimos más `?extra=` al mes."""

    @extend_schema(
        parameters=[OpenApiParameter("extra", str, description="Monto extra al mes, moneda base")],
        responses=DebtPlanSerializer,
    )
    def get(self, request):
        from . import closing

        params = DebtPlanInputSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        data = closing.debt_plan(request.workspace, request.user, params.validated_data["extra"])
        return Response(DebtPlanSerializer(data).data)


class PlanTargetSerializer(serializers.Serializer):
    wallet = serializers.UUIDField()
    name = serializers.CharField()


class ActiveDebtPlanSerializer(serializers.Serializer):
    strategy = serializers.CharField()
    extra = _Money()
    started_on = serializers.DateField()
    ends_on = serializers.DateField()
    starting_total = _Money()
    actual_total = _Money()
    expected_total = _Money()
    difference = _Money()
    status = serializers.ChoiceField(choices=["on_track", "ahead", "behind", "done"])
    recurring = serializers.UUIDField(allow_null=True)
    target = PlanTargetSerializer(allow_null=True)
    needs_retarget = serializers.BooleanField()


class DebtPlanStatusSerializer(serializers.Serializer):
    plan = ActiveDebtPlanSerializer(allow_null=True)


class FollowDebtPlanSerializer(serializers.Serializer):
    strategy = serializers.ChoiceField(choices=["avalanche", "snowball"])
    extra = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0"))
    # Con cartera, el pago extra queda programado cada mes desde `first_payment`.
    from_wallet = serializers.UUIDField(required=False, allow_null=True)
    first_payment = serializers.DateField(required=False)

    def validate(self, attrs):
        if attrs.get("from_wallet"):
            if attrs["extra"] <= 0:
                raise serializers.ValidationError({"extra": "Poné cuánto vas a pagar de más."})
            if attrs.get("first_payment", timezone.localdate()) < timezone.localdate():
                raise serializers.ValidationError({"first_payment": "Elegí una fecha de hoy en adelante."})
        return attrs


class ActiveDebtPlanView(_BaseReportView):
    """El plan de deudas que se está siguiendo: empezarlo, ver cómo va y dejarlo."""

    def _respond(self, request):
        from . import closing

        plan = closing.active_debt_plan(request.workspace, request.user)
        return Response(DebtPlanStatusSerializer({"plan": plan}).data)

    @extend_schema(responses=DebtPlanStatusSerializer)
    def get(self, request):
        return self._respond(request)

    @extend_schema(request=FollowDebtPlanSerializer, responses=DebtPlanStatusSerializer)
    def post(self, request):
        from . import closing

        serializer = FollowDebtPlanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            closing.follow_debt_plan(request, **serializer.validated_data)
        return self._respond(request)

    @extend_schema(request=None, responses=DebtPlanStatusSerializer)
    def patch(self, request):
        """Pasa el pago extra programado a la siguiente deuda."""
        from . import closing

        closing.retarget_debt_plan(request.workspace, request.user)
        return self._respond(request)

    @extend_schema(responses=DebtPlanStatusSerializer)
    def delete(self, request):
        """Deja el plan y quita su pago extra programado. Lo ya pagado queda."""
        from . import closing

        with transaction.atomic():
            closing.leave_debt_plan(request.workspace, request.user)
        return self._respond(request)


class EmergencyWalletSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    balance = _Money()
    is_emergency_fund = serializers.BooleanField()


class EmergencyFundSerializer(serializers.Serializer):
    base_currency = serializers.CharField()
    months_averaged = serializers.IntegerField()
    # null sin un mes cerrado de historial.
    monthly_expenses = _Money(allow_null=True)
    wallets = EmergencyWalletSerializer(many=True)


class EmergencyFundView(_BaseReportView):
    """El gasto de un mes típico y los ahorros que podrían cubrirlo."""

    @extend_schema(responses=EmergencyFundSerializer)
    def get(self, request):
        from . import closing

        data = closing.emergency_fund(request.workspace, request.user)
        return Response(EmergencyFundSerializer(data).data)


class YearBiggestSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    date = serializers.DateField()
    amount = _Money()


class YearCategorySerializer(serializers.Serializer):
    category = serializers.UUIDField()
    category_name = serializers.CharField(allow_null=True)
    spent = _Money()


class YearReviewSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    until = serializers.DateField()
    is_closed = serializers.BooleanField()
    base_currency = serializers.CharField()
    income = _Money()
    expenses = _Money()
    savings = _Money()
    net = _Money()
    # El mismo tramo del año anterior; null si no hay gastos de entonces.
    previous_expenses = _Money(allow_null=True)
    transactions = serializers.IntegerField()
    months = CashflowPointSerializer(many=True)
    best_month = serializers.IntegerField(allow_null=True)
    priciest_month = serializers.IntegerField(allow_null=True)
    categories = YearCategorySerializer(many=True)
    biggest = YearBiggestSerializer(many=True)


class YearInputSerializer(serializers.Serializer):
    year = serializers.IntegerField(min_value=2000, max_value=2100, required=False)


class YearReviewView(_BaseReportView):
    """El año en números. `?year=` (default: el actual)."""

    @extend_schema(
        parameters=[OpenApiParameter("year", int, description="Default: el actual")],
        responses=YearReviewSerializer,
    )
    def get(self, request):
        from . import closing

        params = YearInputSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        year = params.validated_data.get("year")
        if year and year > timezone.localdate().year:
            raise ValidationError({"year": "Ese año todavía no empieza."})
        data = closing.year_review(request.workspace, request.user, year)
        return Response(YearReviewSerializer(data).data)


class MonthForecastSerializer(serializers.Serializer):
    base_currency = serializers.CharField()
    month_end = serializers.DateField()
    days_left = serializers.IntegerField()
    available = _Money()
    income = _Money()
    bills = _Money()
    savings = _Money()
    daily_pace = _Money(allow_null=True)
    everyday = _Money(allow_null=True)
    unusual_count = serializers.IntegerField()
    closing = _Money(allow_null=True)
    safe_daily = _Money()
    safe_daily_basis = serializers.ChoiceField(choices=["balance", "budget"])


class MonthForecastView(_BaseReportView):
    """Con cuánto cierra el mes a este ritmo y cuánto se puede gastar por día."""

    @extend_schema(responses=MonthForecastSerializer)
    def get(self, request):
        from . import planning

        data = planning.month_forecast(request.workspace, request.user)
        return Response(MonthForecastSerializer(data).data)


class CashEventSerializer(serializers.Serializer):
    date = serializers.DateField()
    kind = serializers.CharField()
    description = serializers.CharField()
    # Negativo si sale.
    amount = _Money()
    # El próximo pago de una tarjeta que todavía no corta.
    estimated = serializers.BooleanField()


class DailyPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    balance = _Money()
    events = CashEventSerializer(many=True)


class DailyBalanceSerializer(serializers.Serializer):
    base_currency = serializers.CharField()
    start_balance = _Money()
    # null sin una semana de historial.
    daily_pace = _Money(allow_null=True)
    days = DailyPointSerializer(many=True)
    lowest = DailyPointSerializer()
    first_negative = serializers.DateField(allow_null=True)
    next_income = CashEventSerializer(allow_null=True)


class DailyBalanceView(_BaseReportView):
    """Con cuánto se termina cada uno de los próximos 30 días en las cuentas de gasto."""

    @extend_schema(responses=DailyBalanceSerializer)
    def get(self, request):
        from . import cashplan

        data = cashplan.daily_balance(request.workspace, request.user)
        return Response(DailyBalanceSerializer(data).data)


class IncomePartSerializer(serializers.Serializer):
    wallet = serializers.UUIDField()
    name = serializers.CharField()
    kind = serializers.ChoiceField(choices=["debt", "savings"])
    amount = _Money()
    # Lo que pedía el plan, aunque no alcance.
    wanted = _Money()


class SplitIncomeSerializer(serializers.Serializer):
    base_currency = serializers.CharField()
    amount = _Money()
    until = serializers.DateField()
    days = serializers.IntegerField()
    next_income = serializers.DateField(allow_null=True)
    bills = CashEventSerializer(many=True)
    bills_total = _Money()
    shortfall = _Money()
    transfers = IncomePartSerializer(many=True)
    free = _Money()


class SplitIncomeInputSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"))


class ApplySplitSerializer(serializers.Serializer):
    from_wallet = serializers.UUIDField()
    transfers = TransferPartSerializer(many=True, allow_empty=False, max_length=30)


class AppliedSplitSerializer(serializers.Serializer):
    created = serializers.IntegerField()


class SplitIncomeView(_BaseReportView):
    """Cómo repartir un ingreso. GET propone; POST crea las transferencias, todas o ninguna."""

    @extend_schema(
        parameters=[OpenApiParameter("amount", str, required=True, description="Moneda base")],
        responses=SplitIncomeSerializer,
    )
    def get(self, request):
        from . import cashplan

        params = SplitIncomeInputSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        data = cashplan.split_income(
            request.workspace, request.user, params.validated_data["amount"]
        )
        return Response(SplitIncomeSerializer(data).data)

    @extend_schema(request=ApplySplitSerializer, responses=AppliedSplitSerializer)
    def post(self, request):
        serializer = ApplySplitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            for part in data["transfers"]:
                _create_transfer(
                    request, data["from_wallet"], part["to_wallet"], part["amount"],
                    "Reparto del ingreso",
                )
        return Response({"created": len(data["transfers"])}, status=201)


class SavingsPlanSerializer(serializers.Serializer):
    wallet = serializers.UUIDField()
    name = serializers.CharField()
    currency = serializers.CharField()
    goal_amount = _Money()
    goal_date = serializers.DateField(allow_null=True)
    balance = _Money()
    status = serializers.ChoiceField(choices=["active", "reached", "overdue", "no_plan"])
    basis = serializers.ChoiceField(choices=["date", "contribution"], allow_null=True)
    months_left = serializers.IntegerField(allow_null=True)
    monthly = _Money(allow_null=True)
    contributed = _Money()
    pending = _Money(allow_null=True)


class SavingsPlanView(_BaseReportView):
    """Cuánto apartar este mes para cada cartera de ahorro con meta."""

    @extend_schema(responses=SavingsPlanSerializer(many=True))
    def get(self, request):
        from . import planning

        data = planning.savings_plans(request.workspace, request.user)
        return Response(SavingsPlanSerializer(data, many=True).data)
