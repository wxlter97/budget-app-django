from django.conf import settings
from django.db import models

from apps.common.models import BaseModel
from apps.workspaces.models import Workspace


class MonthlySnapshot(BaseModel):
    """
    Fotografia del estado financiero del workspace al cierre de un mes.
    Se genera automaticamente (Celery Beat, dia 1 a las 00:05) y sirve de
    base para el historial mes a mes en la app.
    """
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="monthly_snapshots")
    month = models.PositiveSmallIntegerField()
    year = models.PositiveSmallIntegerField()
    total_net_worth = models.DecimalField(max_digits=14, decimal_places=2)
    total_income = models.DecimalField(max_digits=14, decimal_places=2)
    total_expenses = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "month", "year"], name="unique_snapshot_per_month")
        ]
        ordering = ["-year", "-month"]

    def __str__(self):
        return f"{self.workspace} {self.month}/{self.year}"


class DebtPlan(BaseModel):
    """El plan de deudas que alguien decidió seguir, para comparar lo que debe con lo que
    esperaba deber (ver `closing.active_debt_plan`). Es de cada quien: las deudas en
    carteras privadas no las ve el resto."""

    AVALANCHE = "avalanche"
    SNOWBALL = "snowball"
    STRATEGY_CHOICES = [(AVALANCHE, "Menos intereses"), (SNOWBALL, "La más chica")]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="debt_plans")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="debt_plans")
    strategy = models.CharField(max_length=10, choices=STRATEGY_CHOICES, default=AVALANCHE)
    # En la moneda base, por mes, además de los mínimos.
    extra = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    started_on = models.DateField()
    wallets = models.JSONField(default=list)
    # Lo que se debería al empezar y al final de cada mes.
    expected = models.JSONField(default=list)
    # El pago extra programado, si lo pidió.
    recurring = models.ForeignKey(
        "transactions.RecurringExpense", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="debt_plans",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "user"], name="unique_debt_plan_per_user")
        ]

    def __str__(self):
        return f"{self.workspace}: {self.strategy} desde {self.started_on}"
