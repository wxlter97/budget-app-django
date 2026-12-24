"""Un mismo gasto da el mismo número en Inicio, Presupuesto y Tendencias; el sobrante se
gasta; un reembolso baja el gasto; y "Cubrir" mueve presupuesto sólo en el período."""
import datetime as dt
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.notifications.models import NotificationLog
from apps.notifications.services import notify_budget_thresholds
from apps.reports.services import (
    budget_vs_actual,
    close_previous_budget_period,
    monthly_cashflow,
    spending_by_category,
)
from apps.transactions.models import Category, CategoryBudget, CategoryProvision, Transaction
from apps.transactions.services import register_refund
from apps.workspaces.models import Membership, Workspace

User = get_user_model()
JAN, FEB, MAR = dt.date(2026, 1, 1), dt.date(2026, 2, 1), dt.date(2026, 3, 1)


class BudgetConsistencyTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user("ana", "ana@e.com", "pw")
        self.ws = Workspace.objects.create(name="Casa")
        Membership.objects.create(workspace=self.ws, user=self.user, role=Membership.ROLE_OWNER)
        self.cash = Wallet.objects.create(workspace=self.ws, name="A", purpose=Wallet.PURPOSE_SPENDING)
        self.other = Wallet.objects.create(workspace=self.ws, name="B", purpose=Wallet.PURPOSE_SPENDING)
        self.food = self._category("Comida")
        self.fun = self._category("Ocio")
        self.client.force_authenticate(self.user)
        self.client.credentials(HTTP_X_WORKSPACE_ID=str(self.ws.id))

    def _category(self, name, **kwargs):
        return Category.objects.create(
            workspace=self.ws, name=name, type=Category.TYPE_EXPENSE, **kwargs
        )

    def _spend(self, amount, date=dt.date(2026, 1, 10), category=None, **kwargs):
        return Transaction.objects.create(
            wallet=self.cash, category=category or self.food, amount=Decimal(amount), date=date,
            **{"type": Transaction.TYPE_EXPENSE, **kwargs},
        )

    def _budget(self, amount, start=JAN, category=None):
        return CategoryBudget.objects.create(
            workspace=self.ws, category=category or self.food, amount=Decimal(amount),
            period_start=start,
        )

    def _report(self, start=JAN):
        return budget_vs_actual(self.ws, self.user, start)

    def _row(self, start=JAN, category=None):
        wanted = str((category or self.food).id)
        return next(r for r in self._report(start)["rows"] if r["category"] == wanted)

    def _breakdown(self):
        rows = self.client.get("/api/v1/transactions/breakdown/").data["categories"]
        return next(r for r in rows if r["category"] == self.food.id)

    # --- un solo criterio de gasto -------------------------------------------
    def test_categorized_transfer_is_spending_everywhere(self):
        self._spend("100")
        self._spend("30", type=Transaction.TYPE_TRANSFER, to_wallet=self.other)
        self.assertEqual(self._row()["spent"], 130)
        self.assertEqual(spending_by_category(self.ws, self.user, 2026, 1)[0]["spent"], 130)
        self.assertEqual(monthly_cashflow(self.ws, self.user, 1, JAN)[0]["expenses"], 130)
        self.assertEqual(self._breakdown()["expenses"], 130)
        totals = self.client.get("/api/v1/transactions/totals/").data
        self.assertEqual(totals[0]["expenses"], 130)

    def test_plain_transfer_is_not_spending(self):
        Transaction.objects.create(
            wallet=self.cash, to_wallet=self.other, amount=50, date=JAN,
            type=Transaction.TYPE_TRANSFER,
        )
        self.assertEqual(monthly_cashflow(self.ws, self.user, 1, JAN)[0]["expenses"], 0)

    def test_off_budget_spending_is_reported_apart(self):
        self._spend("100")
        self._spend("20", counts_toward_budget=False)
        report = self._report()
        self.assertEqual(report["totals"]["spent"], 100)
        self.assertEqual(report["off_budget"], 20)

    # --- reembolsos ------------------------------------------------------------
    def _refund(self, original, amount):
        return register_refund(
            original=original, amount=Decimal(amount), date=dt.date(2026, 1, 20),
            wallet=self.cash, created_by=self.user,
        )

    def test_refund_lowers_the_expense_and_is_not_income(self):
        txn = self._spend("80")
        self._refund(txn, "30")
        self.assertEqual(self._row()["spent"], 50)
        month = monthly_cashflow(self.ws, self.user, 1, JAN)[0]
        self.assertEqual((month["income"], month["expenses"]), (0, 50))
        self.assertEqual(self._breakdown()["expenses"], 50)
        # El saldo sí mueve las dos.
        self.cash.refresh_from_db()
        self.assertEqual(self.cash.current_balance, -50)

    def test_editing_or_deleting_a_refund_updates_the_expense(self):
        txn = self._spend("80")
        refund = self._refund(txn, "80")
        refund.amount = Decimal("10")
        refund.save()
        self.assertEqual(self._row()["spent"], 70)
        self.assertEqual(self.client.delete(f"/api/v1/transactions/{refund.id}/").status_code, 204)
        self.assertEqual(self._row()["spent"], 80)
        txn.refresh_from_db()
        self.assertFalse(txn.is_refunded)

    # --- sobrante acumulado ------------------------------------------------------
    def test_accumulated_surplus_gets_spent(self):
        self._budget("100", JAN)
        self._budget("100", FEB)
        self._spend("50", dt.date(2026, 1, 5))
        close_previous_budget_period(self.ws, as_of=FEB)
        self._spend("130", dt.date(2026, 2, 5))
        row = self._row(FEB)
        self.assertEqual((row["provision"], row["remaining"]), (50, 20))
        self.assertEqual(self._report(FEB)["totals"]["remaining"], 20)
        self.assertEqual(self._report(FEB)["groups"][0]["remaining"], 20)

        close_previous_budget_period(self.ws, as_of=MAR)
        self.assertEqual(CategoryProvision.objects.get(category=self.food).accumulated_amount, 20)

    def test_surplus_never_goes_below_zero_and_is_spent_without_budget(self):
        CategoryProvision.objects.create(category=self.food, accumulated_amount=40)
        self._spend("100")
        close_previous_budget_period(self.ws, as_of=FEB)
        self.assertEqual(CategoryProvision.objects.get(category=self.food).accumulated_amount, 0)

    # --- avisos ------------------------------------------------------------------
    @patch("apps.notifications.services.send_push")
    def test_going_over_warns_again_after_the_almost_warning(self, _push):
        today = timezone.localdate()
        self._budget("100", today.replace(day=1))
        self._spend("95", today)
        notify_budget_thresholds()
        self._spend("15", today)
        notify_budget_thresholds()
        notify_budget_thresholds()
        self.assertEqual(
            NotificationLog.objects.filter(kind=NotificationLog.KIND_BUDGET_THRESHOLD).count(), 2
        )

    # --- cubrir --------------------------------------------------------------------
    def _cover(self, amount, source=None, target=None):
        return self.client.post("/api/v1/category-budgets/cover/", {
            "from_category": str((source or self.fun).id), "to_category": str((target or self.food).id),
            "amount": amount, "period_start": "2026-01-15",
        })

    def test_cover_moves_budget_only_in_that_period(self):
        self._budget("100")
        self._budget("60", category=self.fun)
        self._budget("60", FEB, self.fun)
        self.assertEqual(self._cover("25").status_code, 200)
        self.assertEqual(self._row()["budgeted"], 125)
        self.assertEqual(self._row(category=self.fun)["budgeted"], 35)
        self.assertEqual(self._row(FEB, self.fun)["budgeted"], 60)

        # Cambiar después el monto mensual sigue llegando a los próximos meses.
        self.client.post("/api/v1/category-budgets/set-forward/", {
            "category": str(self.fun.id), "amount": "80", "period_start": "2026-01-01",
        })
        self.assertEqual(self._row(FEB, self.fun)["budgeted"], 80)

    def test_cover_can_be_undone_and_creates_missing_budget(self):
        self._budget("60", category=self.fun)
        self.assertEqual(self._cover("25").status_code, 200)
        self.assertEqual(self._row()["budgeted"], 25)
        self.assertEqual(self._cover("25", self.food, self.fun).status_code, 200)
        self.assertEqual(self._row(category=self.fun)["budgeted"], 60)

    def test_cover_rejects_more_than_budgeted_and_foreign_categories(self):
        self._budget("60", category=self.fun)
        self.assertEqual(self._cover("61").status_code, 400)
        foreign = Category.objects.create(
            workspace=Workspace.objects.create(name="Otro"), name="X", type=Category.TYPE_EXPENSE
        )
        self.assertEqual(self._cover("5", target=foreign).status_code, 400)
