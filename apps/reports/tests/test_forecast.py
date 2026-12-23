"""Cómo cierra el mes y el plan mensual de las metas de ahorro."""
import datetime as dt
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.transactions.models import (
    Category, CategoryBudget, InstallmentPurchase, RecurringExpense, Transaction,
)
from apps.workspaces.models import Membership, Workspace

TODAY = dt.date(2026, 6, 21)  # quedan 10 días contando hoy
D = Decimal


class ForecastBase(APITestCase):
    def setUp(self):
        p = patch("django.utils.timezone.localdate", return_value=TODAY)
        p.start()
        self.addCleanup(p.stop)
        self.user = get_user_model().objects.create_user("ana", "ana@example.com", "pw")
        self.other = get_user_model().objects.create_user("leo", "leo@example.com", "pw")
        self.ws = Workspace.objects.create(name="Casa")
        Membership.objects.create(workspace=self.ws, user=self.user, role="owner")
        Membership.objects.create(workspace=self.ws, user=self.other)
        self.bank = self.wallet("Banco", opening_balance=D("1000"))
        self.food = self.category("Comida")
        self.pay = self.category("Sueldo", type="income")
        self.client.force_authenticate(self.user)
        self.client.credentials(HTTP_X_WORKSPACE_ID=str(self.ws.id))

    def wallet(self, name, purpose="spending", **kw):
        return Wallet.objects.create(workspace=self.ws, name=name, purpose=purpose, **kw)

    def category(self, name, type="expense", **kw):
        return Category.objects.create(workspace=self.ws, name=name, type=type, **kw)

    def txn(self, amount, date, type="expense", **kw):
        kw.setdefault("wallet", self.bank)
        if type != "transfer":
            kw.setdefault("category", self.food if type == "expense" else self.pay)
        return Transaction.objects.create(type=type, amount=D(amount), date=date, **kw)

    def recurring(self, amount, day, type="expense", **kw):
        kw.setdefault("wallet", self.bank)
        if type != "transfer":
            kw.setdefault("category", self.food if type == "expense" else self.pay)
        return RecurringExpense.objects.create(
            workspace=self.ws, type=type, amount=D(amount), frequency="monthly",
            next_due_date=dt.date(2026, 6, day), **kw,
        )

    def forecast(self):
        resp = self.client.get("/api/v1/reports/forecast/")
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.data

    def plans(self):
        resp = self.client.get("/api/v1/reports/savings-plan/")
        self.assertEqual(resp.status_code, 200, resp.data)
        return {p["name"]: p for p in resp.data}

    def thirty_days_of(self, amount):
        for n in range(1, 31):
            self.txn(amount, TODAY - dt.timedelta(days=n))


class ForecastTests(ForecastBase):
    def test_projects_the_end_of_the_month(self):
        self.thirty_days_of("10")  # el saldo queda en 700
        self.recurring("500", 30, type="income")
        self.recurring("50", 25)
        self.recurring("40", 28, wallet=self.wallet("Ahorro", "savings"), type="income")
        data = self.forecast()
        self.assertEqual(
            {k: data[k] for k in ("days_left", "available", "income", "bills", "daily_pace", "everyday")},
            {"days_left": 10, "available": "700.00", "income": "500.00", "bills": "50.00",
             "daily_pace": "10.00", "everyday": "90.00"},
        )
        self.assertEqual(data["closing"], "1060.00")
        self.assertEqual((data["safe_daily"], data["safe_daily_basis"]), ("115.00", "balance"))

    def test_without_a_week_of_history_there_is_no_closing(self):
        self.txn("10", TODAY - dt.timedelta(days=2))
        data = self.forecast()
        self.assertIsNone(data["closing"])
        self.assertIsNone(data["daily_pace"])
        self.assertEqual(data["safe_daily"], "99.00")

    def test_card_debt_counts_when_spent_not_when_paid(self):
        card = self.wallet(
            "Tarjeta", "debt", kind="credit", billing_cycle_day=15, payment_due_day=28,
            credit_limit=D("2000"),
        )
        self.txn("200", dt.date(2026, 6, 10), wallet=card)
        before = self.forecast()
        self.assertEqual(before["available"], "800.00")
        self.assertEqual(before["bills"], "0.00")
        self.txn("200", TODAY, type="transfer", to_wallet=card)
        after = self.forecast()
        self.assertEqual(after["closing"], before["closing"])

    def test_installments_count_only_what_falls_due(self):
        card = self.wallet("Tarjeta", "debt", kind="credit", billing_cycle_day=25)
        purchase = InstallmentPurchase.objects.create(
            workspace=self.ws, wallet=card, category=self.food, description="Refri",
            total_amount=D("1200"), installments_total=12, start_date=dt.date(2026, 5, 28),
        )
        self.txn("1200", dt.date(2026, 5, 28), wallet=card, source="installment",
                 installment_purchase=purchase)
        data = self.forecast()
        self.assertEqual((data["available"], data["bills"]), ("1000.00", "100.00"))
        self.assertEqual(data["daily_pace"], "0.00")

    def test_pace_is_only_everyday_spending(self):
        self.thirty_days_of("10")
        day = TODAY - dt.timedelta(days=5)
        self.txn("400", day)  # excepcional
        self.txn("90", day, counts_toward_budget=False)
        self.txn("90", day, is_refundable=True)
        self.txn("90", day, is_recurring=True, source="recurring")
        self.txn("90", day, category=self.category("Ahorro", is_savings=True))
        data = self.forecast()
        self.assertEqual((data["daily_pace"], data["unusual_count"]), ("10.00", 1))

    def test_budget_limits_the_daily_amount(self):
        CategoryBudget.objects.create(
            workspace=self.ws, category=self.food, amount=D("300"), period_start=dt.date(2026, 6, 1)
        )
        self.txn("50", dt.date(2026, 6, 5))
        self.recurring("50", 25)
        data = self.forecast()
        self.assertEqual((data["safe_daily"], data["safe_daily_basis"]), ("20.00", "budget"))
        self.txn("500", TODAY)
        self.assertEqual(self.forecast()["safe_daily"], "0.00")

    def test_overdue_recurring_is_still_pending(self):
        self.recurring("75", 18)
        self.assertEqual(self.forecast()["bills"], "75.00")

    def test_goal_and_its_scheduled_transfer_are_not_added_twice(self):
        trip = self.wallet("Viaje", "savings", goal_amount=D("600"), goal_date=dt.date(2026, 11, 30))
        self.assertEqual(self.forecast()["savings"], "100.00")
        self.recurring("60", 28, type="transfer", to_wallet=trip)
        self.assertEqual(self.forecast()["savings"], "100.00")
        self.txn("100", TODAY, type="transfer", to_wallet=trip)
        self.assertEqual(self.forecast()["savings"], "60.00")

    def test_ignores_private_wallets_of_others(self):
        self.wallet("De Leo", opening_balance=D("9000"), visibility="private", owner=self.other)
        self.wallet("Meta de Leo", "savings", goal_amount=D("600"), visibility="private",
                    owner=self.other, monthly_contribution=D("50"))
        data = self.forecast()
        self.assertEqual((data["available"], data["savings"]), ("1000.00", "0.00"))
        self.assertEqual(self.plans(), {})

    def test_works_without_wallets_or_movements(self):
        Wallet.objects.all().delete()
        data = self.forecast()
        self.assertEqual((data["available"], data["closing"]), ("0.00", None))


class SavingsPlanTests(ForecastBase):
    def test_monthly_amount_stays_put_while_you_save(self):
        trip = self.wallet(
            "Viaje", "savings", goal_amount=D("1000"), goal_date=dt.date(2026, 12, 31),
            opening_balance=D("300"),
        )
        plan = self.plans()["Viaje"]
        self.assertEqual((plan["months_left"], plan["monthly"], plan["pending"]), (7, "100.00", "100.00"))
        self.txn("40", TODAY, type="transfer", to_wallet=trip)
        plan = self.plans()["Viaje"]
        self.assertEqual(
            (plan["monthly"], plan["contributed"], plan["pending"]), ("100.00", "40.00", "60.00")
        )

    def test_statuses(self):
        self.wallet("Lista", "savings", goal_amount=D("100"), opening_balance=D("100"))
        self.wallet("Vencida", "savings", goal_amount=D("100"), goal_date=dt.date(2026, 6, 1))
        self.wallet("Suelta", "savings", goal_amount=D("100"))
        self.wallet("Fija", "savings", goal_amount=D("100"), monthly_contribution=D("250"))
        self.wallet("Sin meta", "savings")
        plans = self.plans()
        self.assertEqual(
            {n: (p["status"], p["monthly"]) for n, p in plans.items()},
            {"Lista": ("reached", None), "Vencida": ("overdue", None),
             "Suelta": ("no_plan", None), "Fija": ("active", "100.00")},
        )
