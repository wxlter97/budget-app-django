import datetime as dt
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.notifications.models import NotificationLog
from apps.notifications.services import notify_period_review, notify_price_increases
from apps.reports.closing import (
    emergency_fund,
    fixed_costs,
    period_review,
    price_increases,
    simulate_payoff,
    year_review,
)
from apps.transactions.models import Category, CategoryBudget, RecurringExpense, Transaction
from apps.workspaces.models import Membership, Workspace

User = get_user_model()
TODAY = dt.date(2026, 4, 3)


class ClosingBase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user("ana", "ana@e.com", "pw")
        self.ws = Workspace.objects.create(name="Casa")
        Membership.objects.create(workspace=self.ws, user=self.user, role=Membership.ROLE_OWNER)
        self.cash = self.wallet("Banco")
        self.food = self.category("Comida")
        self.client.force_authenticate(self.user)
        self.client.credentials(HTTP_X_WORKSPACE_ID=str(self.ws.id))

    def wallet(self, name, **kwargs):
        return Wallet.objects.create(
            workspace=self.ws, name=name, **{"purpose": Wallet.PURPOSE_SPENDING, **kwargs}
        )

    def category(self, name, **kwargs):
        return Category.objects.create(
            workspace=self.ws, name=name, type=Category.TYPE_EXPENSE, **kwargs
        )

    def spend(self, amount, date, category=None, **kwargs):
        return Transaction.objects.create(
            wallet=self.cash, category=category or self.food, amount=D(amount), date=date,
            type=Transaction.TYPE_EXPENSE, **kwargs,
        )

    def budget(self, amount, month, category=None):
        CategoryBudget.objects.create(
            workspace=self.ws, category=category or self.food, amount=D(amount),
            period_start=dt.date(2026, month, 1),
        )


class PeriodReviewTests(ClosingBase):
    def test_reviews_the_last_closed_period_and_suggests_from_the_average(self):
        fun = self.category("Ocio")
        for month, amount in ((1, "90"), (2, "120"), (3, "150.50")):
            self.budget("100", month)
            self.spend(amount, dt.date(2026, month, 10))
        self.budget("100", 4)
        self.budget("50", 3, fun)
        self.spend("10", dt.date(2026, 3, 5), fun)

        data = period_review(self.ws, self.user, today=TODAY)
        self.assertEqual((data["period_start"], data["next_start"]), (dt.date(2026, 3, 1), dt.date(2026, 4, 1)))
        self.assertTrue(data["is_closed"])
        self.assertEqual((data["expenses"], data["previous_expenses"]), (D("160.50"), 120))
        [over] = data["over"]
        self.assertEqual((over["category_name"], over["amount"], over["times"]), ("Comida", D("50.50"), 2))
        self.assertEqual([(s["category_name"], s["amount"]) for s in data["surplus"]], [("Ocio", 40)])
        # Ocio tuvo un solo gasto en tres meses: no es una costumbre.
        [suggestion] = data["suggestions"]
        self.assertEqual((suggestion["current"], suggestion["suggested"]), (100, 121))

    def test_months_before_the_first_movement_do_not_lower_the_average(self):
        self.spend("80", dt.date(2026, 3, 10))
        data = period_review(self.ws, self.user, today=TODAY)
        self.assertEqual(data["periods_compared"], 1)
        self.assertEqual(data["suggestions"][0]["suggested"], 80)
        self.assertIsNone(data["previous_expenses"])

    def test_old_period_adjusts_from_the_current_one_and_covers_what_was_spent(self):
        self.budget("100", 2)
        for month in (1, 2):
            self.spend("80", dt.date(2026, month, 10))
        self.spend("130.20", dt.date(2026, 4, 2))
        data = period_review(self.ws, self.user, dt.date(2026, 2, 1), today=TODAY)
        self.assertEqual(data["next_start"], dt.date(2026, 4, 1))
        self.assertEqual(data["suggestions"][0]["suggested"], 131)

    def test_endpoint(self):
        res = self.client.get("/api/v1/reports/period-review/?period_start=2026-02-15")
        self.assertEqual((res.status_code, res.data["period_start"]), (200, "2026-02-01"))

    @patch("apps.notifications.services.send_push")
    def test_notifies_once_on_the_first_day(self, _push):
        self.budget("100", 3)
        notify_period_review(today=TODAY)
        self.assertFalse(NotificationLog.objects.exists())
        notify_period_review(today=dt.date(2026, 4, 1))
        notify_period_review(today=dt.date(2026, 4, 1))
        self.assertEqual(NotificationLog.objects.get().kind, NotificationLog.KIND_PERIOD_REVIEW)


class FixedCostsTests(ClosingBase):
    def recurring(self, amount, frequency="monthly", **kwargs):
        return RecurringExpense.objects.create(
            workspace=self.ws, wallet=self.cash, amount=D(amount), frequency=frequency,
            next_due_date=dt.date(2026, 9, 1), **{"category": self.food, **kwargs},
        )

    def charges(self, *amounts, description="NETFLIX.COM"):
        for month, amount in enumerate(amounts, start=1):
            self.spend(amount, dt.date(2026, month, 2), description=f"{description} {month}")

    def test_monthly_and_yearly_totals(self):
        self.recurring("10")
        self.recurring("120", "yearly", name="Seguro")
        self.recurring("99", is_active=False)
        self.recurring("500", type="income", category=None)
        data = self.client.get("/api/v1/reports/fixed-costs/").data
        self.assertEqual((data["monthly"], data["yearly"]), ("20.00", "240.00"))
        by_name = {i["name"]: i["reserve"] for i in data["items"]}
        self.assertEqual(by_name, {"Comida": None, "Seguro": "10.00"})

    def test_first_shortfall_counts_the_periods_left(self):
        rec = self.recurring("120", "yearly")
        rec.next_due_date = dt.date(2026, 6, 10)
        rec.save()
        # Abril, mayo y junio: 3 × 10.
        [item] = fixed_costs(self.ws, self.user, today=TODAY)["items"]
        self.assertEqual(item["first_shortfall"], 90)

    def test_price_increase(self):
        rec = self.recurring("7.99")
        self.charges("7.99", "7.99", "9.99")
        [item] = price_increases(self.ws, self.user, today=TODAY)
        self.assertEqual((item["old_amount"], item["new_amount"]), (D("7.99"), D("9.99")))
        self.assertEqual(item["recurring"], rec.id)
        with patch("apps.notifications.services.send_push"), patch(
            "apps.reports.closing.timezone.localdate", return_value=TODAY
        ):
            notify_price_increases()
            notify_price_increases()
        self.assertEqual(
            NotificationLog.objects.filter(kind=NotificationLog.KIND_PRICE_INCREASE).count(), 1
        )

    def test_price_increase_goes_away_once_the_recurring_is_updated(self):
        self.recurring("9.99")
        self.charges("7.99", "7.99", "9.99")
        self.assertEqual(price_increases(self.ws, self.user, today=TODAY), [])

    def test_variable_bills_and_several_charges_a_month_are_not_increases(self):
        self.charges("40", "43", "51", description="LUZ")
        self.charges("5", "5", "6", description="CAFE")
        self.spend("5", dt.date(2026, 2, 20), description="CAFE")
        self.assertEqual(price_increases(self.ws, self.user, today=TODAY), [])

    # --- apartar para un pago anual ---------------------------------------------
    def reserve(self, rec, enabled=True):
        return self.client.post(f"/api/v1/recurring-expenses/{rec.id}/reserve/", {"enabled": enabled})

    def amounts(self, category=None):
        return set(CategoryBudget.objects.filter(category=category or self.food).values_list("amount", flat=True))

    def test_reserve_adds_its_share_and_can_be_undone(self):
        self.food.rollover_surplus = False
        self.food.save()
        self.client.post("/api/v1/category-budgets/set-forward/", {
            "category": str(self.food.id), "amount": "50", "period_start": dt.date.today().isoformat(),
        })
        rec = self.recurring("120", "yearly")
        self.assertEqual(self.reserve(rec).data["reserved_amount"], "10.00")
        self.assertEqual(self.amounts(), {D("60")})
        self.food.refresh_from_db()
        self.assertTrue(self.food.rollover_surplus)
        # Repetirlo no suma dos veces.
        self.reserve(rec)
        self.assertEqual(self.amounts(), {D("60")})
        self.reserve(rec, False)
        self.assertEqual(self.amounts(), {D("50")})

    def test_reserve_follows_edits_and_deletion(self):
        rec, other = self.recurring("120", "yearly"), self.category("Auto")
        self.reserve(rec)
        url = f"/api/v1/recurring-expenses/{rec.id}/"
        self.assertEqual(self.client.patch(url, {"amount": "240", "category": str(other.id)}).status_code, 200)
        self.assertEqual((self.amounts(), self.amounts(other)), ({D("0")}, {D("20")}))
        self.client.delete(url)
        self.assertEqual(self.amounts(other), {D("0")})

    def test_reserve_rejects_monthly_payments_and_needs_rollover(self):
        self.assertEqual(self.reserve(self.recurring("10")).status_code, 400)
        self.ws.rollover_surplus = False
        self.ws.save()
        self.assertEqual(self.reserve(self.recurring("120", "yearly")).status_code, 400)


class DebtPlanTests(ClosingBase):
    def debt(self, name, balance, rate, minimum):
        return self.wallet(
            name, kind=Wallet.KIND_CREDIT, opening_balance=-D(balance), interest_rate=D(rate),
            min_payment_floor=D(minimum), min_payment_pct=None,
        )

    def test_avalanche_costs_less_interest_and_snowball_finishes_one_sooner(self):
        self.debt("Cara", "2000", "40", "80")
        self.debt("Chica", "300", "10", "20")
        data = self.client.get("/api/v1/reports/debt-plan/?extra=100").data
        self.assertEqual((data["total"], data["minimums"]), ("2300.00", "100.00"))
        self.assertEqual(data["avalanche"]["order"][-1]["name"], "Chica")
        self.assertEqual(data["snowball"]["order"][0]["name"], "Chica")
        self.assertLess(D(data["avalanche"]["interest"]), D(data["snowball"]["interest"]))
        self.assertLess(D(data["snowball"]["interest"]), D(data["minimums_only"]["interest"]))
        self.assertLess(data["snowball"]["order"][0]["month"], data["avalanche"]["order"][-1]["month"])

    def test_simulation_matches_a_hand_calculation(self):
        debt = {"wallet": 1, "name": "X", "balance": D("100"), "interest_rate": D("12"), "minimum": D("60")}
        # 100 → 101 - 60 = 41 → 41.41 - 41.41 = 0
        plan = simulate_payoff([debt], [1], D("60"))
        self.assertEqual((plan["months"], plan["interest"]), (2, D("1.41")))

    def test_never_ends_if_the_payment_does_not_cover_interest(self):
        self.debt("Eterna", "1000", "60", "50")
        data = self.client.get("/api/v1/reports/debt-plan/").data
        self.assertIsNone(data["avalanche"]["months"])
        self.assertIsNotNone(self.client.get("/api/v1/reports/debt-plan/?extra=50").data["avalanche"]["months"])

    def test_estimates_minimum_and_flags_missing_rate(self):
        self.wallet("Préstamo", purpose=Wallet.PURPOSE_DEBT, opening_balance=D("-500"))
        data = self.client.get("/api/v1/reports/debt-plan/").data
        self.assertTrue(data["missing_rate"])
        self.assertEqual((data["debts"][0]["minimum"], data["debts"][0]["minimum_estimated"]), ("10.00", True))

    def test_scheduled_transfer_is_the_loan_payment_and_others_private_debts_are_hidden(self):
        loan = self.wallet("Préstamo", purpose=Wallet.PURPOSE_DEBT, opening_balance=D("-500"))
        RecurringExpense.objects.create(
            workspace=self.ws, type="transfer", wallet=self.cash, to_wallet=loan, amount=D("75"),
            next_due_date=TODAY,
        )
        other = User.objects.create_user("leo", "leo@e.com", "pw")
        self.wallet("De Leo", purpose=Wallet.PURPOSE_DEBT, opening_balance=D("-9"),
                    visibility="private", owner=other)
        [debt] = self.client.get("/api/v1/reports/debt-plan/").data["debts"]
        self.assertEqual((debt["name"], debt["minimum"]), ("Préstamo", "75.00"))

    def test_without_debts(self):
        data = self.client.get("/api/v1/reports/debt-plan/").data
        self.assertEqual((data["debts"], data["avalanche"]), ([], None))


class EmergencyFundTests(ClosingBase):
    def test_averages_closed_months_only(self):
        self.wallet("Colchón", purpose=Wallet.PURPOSE_SAVINGS, opening_balance=D("900"))
        self.wallet("Vacía", purpose=Wallet.PURPOSE_SAVINGS)
        self.spend("200", dt.date(2026, 2, 10))
        self.spend("400", dt.date(2026, 3, 10))
        self.spend("999", dt.date(2026, 4, 1))
        data = emergency_fund(self.ws, self.user, today=TODAY)
        self.assertEqual((data["months_averaged"], data["monthly_expenses"]), (2, 300))
        self.assertEqual([(w["name"], w["balance"]) for w in data["wallets"]], [("Colchón", 900)])

    def test_without_history(self):
        self.assertIsNone(self.client.get("/api/v1/reports/emergency-fund/").data["monthly_expenses"])


class YearReviewTests(ClosingBase):
    def test_compares_the_same_stretch_of_last_year(self):
        self.spend("100", dt.date(2025, 2, 1))
        self.spend("5000", dt.date(2025, 11, 1))
        self.spend("300", dt.date(2026, 1, 5), description="Silla")
        self.spend("80", dt.date(2026, 2, 5), self.category("Ocio"))
        self.spend("900", dt.date(2026, 4, 2))
        self.spend("70", dt.date(2026, 4, 20))
        data = year_review(self.ws, self.user, today=TODAY)
        self.assertEqual((data["expenses"], data["previous_expenses"]), (1280, 100))
        self.assertFalse(data["is_closed"])
        self.assertEqual(len(data["months"]), 4)
        # Abril va a medias.
        self.assertEqual((data["priciest_month"], data["best_month"]), (1, 2))
        self.assertEqual([c["category_name"] for c in data["categories"]], ["Comida", "Ocio"])
        self.assertEqual([b["amount"] for b in data["biggest"]], [900, 300, 80])

    def test_closed_year(self):
        self.spend("100", dt.date(2025, 2, 1))
        data = year_review(self.ws, self.user, 2025, today=TODAY)
        self.assertEqual((data["is_closed"], len(data["months"]), data["previous_expenses"]), (True, 12, None))

    def test_endpoint(self):
        self.assertEqual(self.client.get("/api/v1/reports/year-review/").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/reports/year-review/?year=2099").status_code, 400)
