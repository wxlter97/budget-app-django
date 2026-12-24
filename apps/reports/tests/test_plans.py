"""Lo acumulado en el tiempo, seguir un plan de deudas, el saldo día a día y repartir un
ingreso."""
import datetime as dt
from decimal import Decimal as D
from unittest.mock import patch

from dateutil.relativedelta import relativedelta
from django.utils import timezone

from apps.accounts.models import Wallet
from apps.reports.cashplan import daily_balance, split_income
from apps.reports.closing import active_debt_plan, period_review
from apps.reports.provisions import provisions_at, recalculate
from apps.reports.services import budget_vs_actual, close_previous_budget_period
from apps.transactions.models import (
    Category,
    CategoryBudget,
    CategoryProvision,
    RecurringExpense,
    Transaction,
)
from apps.workspaces.models import Membership
from apps.workspaces.services import export_backup, import_backup

from .test_closing import ClosingBase, User

APRIL = dt.date(2026, 4, 3)


class PlansBase(ClosingBase):
    def at(self, date):
        mock = patch("django.utils.timezone.localdate", return_value=date)
        mock.start()
        self.addCleanup(mock.stop)

    def accumulated(self, category=None):
        row = CategoryProvision.objects.filter(category=category or self.food).first()
        return row.accumulated_amount if row else D("0")

    def recurring(self, amount, date, type="expense", wallet=None, **kwargs):
        if type != "transfer":
            kwargs.setdefault("category", self.food if type == "expense" else self.salary())
        return RecurringExpense.objects.create(
            workspace=self.ws, wallet=wallet or self.cash, amount=D(amount), next_due_date=date,
            type=type, **kwargs,
        )

    def salary(self):
        return Category.objects.get_or_create(
            workspace=self.ws, name="Sueldo", type=Category.TYPE_INCOME
        )[0]


class ProvisionHistoryTests(PlansBase):
    def setUp(self):
        super().setUp()
        self.at(APRIL)
        for month, spent in ((1, "60"), (2, "90"), (3, "120")):
            self.budget("100", month)
            self.spend(spent, dt.date(2026, month, 10))
        for month in (2, 3, 4):
            close_previous_budget_period(self.ws, as_of=dt.date(2026, month, 1))

    def test_a_closed_period_does_not_count_its_own_surplus_twice(self):
        self.assertEqual(self.accumulated(), 30)  # 40, 50, 30
        starts = [dt.date(2026, m, 1) for m in (1, 2, 3, 4)]
        self.assertEqual(
            [provisions_at(self.ws, s)[self.food.id] for s in starts], [0, 40, 50, 30]
        )
        row = budget_vs_actual(self.ws, self.user, starts[1])["rows"][0]
        self.assertEqual((row["provision"], row["remaining"]), (40, 50))

    def test_recalculate_previews_then_saves(self):
        CategoryProvision.objects.update(accumulated_amount=D("500"))
        url = f"/api/v1/workspaces/{self.ws.id}/recalculate-provisions/"
        expected = [{
            "category": str(self.food.id), "category_name": "Comida",
            "current": "500.00", "recalculated": "30.00",
        }]
        self.assertEqual(self.client.get(url).data["changes"], expected)
        self.assertEqual(self.accumulated(), 500)
        self.assertEqual(self.client.post(url).data["changes"], expected)
        self.assertEqual(self.accumulated(), 30)
        self.assertEqual(self.client.get(url).data["changes"], [])

    def test_closing_again_with_stale_data_does_not_add_twice(self):
        stale = type(self.ws).objects.get(pk=self.ws.pk)
        stale.budget_period_closed_through = dt.date(2026, 2, 1)
        close_previous_budget_period(stale, as_of=APRIL)
        self.assertEqual(self.accumulated(), 30)

    def test_only_the_owner_recalculates(self):
        bob = User.objects.create_user("bob", "bob@e.com", "pw")
        Membership.objects.create(workspace=self.ws, user=bob)
        self.client.force_authenticate(bob)
        url = f"/api/v1/workspaces/{self.ws.id}/recalculate-provisions/"
        self.assertEqual(self.client.get(url).status_code, 403)


class MoveSurplusTests(PlansBase):
    url = "/api/v1/reports/period-review/"

    def setUp(self):
        super().setUp()
        self.at(APRIL)
        self.savings = self.wallet("Ahorro", purpose=Wallet.PURPOSE_SAVINGS)
        self.budget("100", 3)
        self.budget("100", 4)
        self.spend("40", dt.date(2026, 3, 10))

    def move(self, amount, **kwargs):
        return self.client.post(self.url, {
            "period_start": "2026-03-01", "amount": amount, "from_wallet": self.cash.id,
            "to_wallet": self.savings.id, **kwargs,
        }, format="json")

    def test_moves_the_money_and_takes_it_from_the_accumulated_once(self):
        response = self.move("45")
        self.assertEqual(response.status_code, 200, response.data)
        self.savings.refresh_from_db()
        self.assertEqual((self.savings.current_balance, self.accumulated()), (45, 15))
        # Sigue diciendo cuánto sobró, y cuánto queda por pasar.
        self.assertEqual(response.data["surplus_total"], "60.00")
        self.assertEqual(response.data["movable_total"], "15.00")
        self.assertEqual(self.move("16").status_code, 400)
        self.savings.refresh_from_db()
        self.assertEqual(self.savings.current_balance, 45)
        # Recalcular no devuelve lo que ya se fue; si se borra la transferencia, sí.
        self.assertEqual(recalculate(self.ws), [])
        Transaction.objects.get(type="transfer").soft_delete()
        self.assertEqual(recalculate(self.ws)[0]["recalculated"], 60)

    def test_money_set_aside_for_a_payment_is_not_offered(self):
        insurance = self.recurring("360", dt.date(2026, 9, 1), frequency="yearly")
        self.client.post(
            f"/api/v1/recurring-expenses/{insurance.id}/reserve/", {"enabled": True}, format="json"
        )
        review = period_review(self.ws, self.user)
        self.assertEqual((review["surplus_total"], review["movable_total"]), (60, 0))

    def test_other_currency_is_rejected_and_nothing_changes(self):
        euros = self.wallet("Euros", purpose=Wallet.PURPOSE_SAVINGS, currency="EUR")
        self.assertEqual(self.move("10", to_wallet=euros.id).status_code, 400)
        self.assertFalse(Transaction.objects.filter(type="transfer").exists())


class ReservedBudgetTests(PlansBase):
    def test_cannot_drop_below_what_is_set_aside(self):
        self.at(APRIL)
        self.budget("100", 4)
        self.budget("100", 5)
        insurance = self.recurring("360", dt.date(2026, 9, 1), frequency="yearly")
        self.client.post(
            f"/api/v1/recurring-expenses/{insurance.id}/reserve/", {"enabled": True}, format="json"
        )
        budgets = "/api/v1/category-budgets/"
        listed = self.client.get(f"{budgets}?period_start=2026-04-01").data
        row = (listed["results"] if isinstance(listed, dict) else listed)[0]
        self.assertEqual((row["amount"], row["reserved"]), ("130.00", "30.00"))

        def forward(amount):
            return self.client.post(f"{budgets}set-forward/", {
                "category": self.food.id, "amount": amount, "period_start": "2026-04-01",
            }, format="json").status_code

        self.assertEqual(forward("20"), 400)
        self.assertEqual(self.client.delete(f"{budgets}{row['id']}/").status_code, 400)
        self.assertEqual(
            self.client.patch(f"{budgets}{row['id']}/", {"amount": "5"}, format="json").status_code, 400
        )
        self.assertEqual(forward("80"), 200)
        self.assertEqual(
            CategoryBudget.objects.get(category=self.food, period_start=dt.date(2026, 5, 1)).amount, 80
        )


class FollowDebtPlanTests(PlansBase):
    url = "/api/v1/reports/debt-plan/active/"

    def setUp(self):
        super().setUp()
        self.small = self.debt("Chica", "-100", interest_rate=D("0"), min_payment_floor=D("10"))
        self.big = self.debt("Grande", "-1000", interest_rate=D("0"), min_payment_floor=D("50"))

    def debt(self, name, balance, **kwargs):
        return self.wallet(
            name, purpose=Wallet.PURPOSE_DEBT, kind=Wallet.KIND_BANK,
            opening_balance=D(balance), current_balance=D(balance), **kwargs,
        )

    def follow(self, **kwargs):
        return self.client.post(
            self.url, {"strategy": "snowball", "extra": "40", **kwargs}, format="json"
        )

    def pay(self, wallet, amount):
        Transaction.objects.create(
            type="transfer", wallet=self.cash, to_wallet=wallet, amount=D(amount),
            date=timezone.localdate(),
        )

    def test_tracks_progress_against_the_last_finished_month(self):
        self.assertIsNone(self.client.get(self.url).data["plan"])
        plan = self.follow().data["plan"]
        self.assertEqual((plan["status"], plan["target"]["name"]), ("on_track", "Chica"))
        self.assertIsNone(plan["recurring"])

        today = timezone.localdate()
        # 100 al mes en total: al mes se deberían 1000 de los 1100.
        later = active_debt_plan(self.ws, self.user, today=today + relativedelta(months=1, days=2))
        self.assertEqual((later["status"], later["difference"]), ("behind", 100))
        self.pay(self.small, "100")
        later = active_debt_plan(self.ws, self.user, today=today + relativedelta(months=1, days=2))
        self.assertEqual(later["status"], "on_track")
        self.pay(self.big, "250")
        later = active_debt_plan(self.ws, self.user, today=today + relativedelta(months=1, days=2))
        self.assertEqual((later["status"], later["difference"]), ("ahead", 150))
        self.pay(self.big, "750")
        self.assertEqual(active_debt_plan(self.ws, self.user)["status"], "done")

    def test_schedules_the_extra_and_moves_it_to_the_next_debt(self):
        plan = self.follow(from_wallet=self.cash.id).data["plan"]
        recurring = RecurringExpense.objects.get(id=plan["recurring"])
        self.assertEqual((recurring.to_wallet, recurring.amount), (self.small, 40))
        # Lo extra no se confunde con la cuota.
        debts = self.client.get("/api/v1/reports/debt-plan/").data["debts"]
        self.assertEqual({d["name"]: d["minimum"] for d in debts}, {"Chica": "10.00", "Grande": "50.00"})

        self.pay(self.small, "100")
        self.assertTrue(self.client.get(self.url).data["plan"]["needs_retarget"])
        self.assertFalse(self.client.patch(self.url).data["plan"]["needs_retarget"])
        recurring.refresh_from_db()
        self.assertEqual(recurring.to_wallet, self.big)

        # Cambiar de plan no deja dos pagos programados; dejarlo, ninguno.
        self.assertEqual(self.follow(from_wallet=self.cash.id, extra="60").status_code, 200)
        self.assertEqual(RecurringExpense.objects.count(), 1)
        self.assertIsNone(self.client.delete(self.url).data["plan"])
        self.assertEqual(RecurringExpense.objects.count(), 0)

    def test_rejects_what_never_ends_and_someone_elses_wallet(self):
        self.big.interest_rate = D("90")
        self.big.min_payment_floor = D("1")
        self.big.save()
        self.assertEqual(self.follow(extra="0").status_code, 400)
        bob = User.objects.create_user("bob", "bob@e.com", "pw")
        private = self.wallet("De Bob", visibility=Wallet.VISIBILITY_PRIVATE, owner=bob)
        self.assertEqual(self.follow(extra="500", from_wallet=private.id).status_code, 400)
        self.assertIsNone(self.client.get(self.url).data["plan"])


class DailyBalanceTests(PlansBase):
    def setUp(self):
        super().setUp()
        self.at(APRIL)
        Wallet.objects.filter(pk=self.cash.pk).update(current_balance=D("200"))

    def test_finds_the_low_point_before_the_next_income(self):
        self.recurring("250", dt.date(2026, 4, 10))
        self.recurring("900", dt.date(2026, 4, 15), type="income")
        data = daily_balance(self.ws, self.user)
        self.assertEqual(data["first_negative"], dt.date(2026, 4, 10))
        self.assertEqual((data["lowest"]["date"], data["lowest"]["balance"]), (dt.date(2026, 4, 10), -50))
        self.assertEqual(data["next_income"]["date"], dt.date(2026, 4, 15))
        self.assertEqual(data["days"][-1]["balance"], 850)
        self.assertEqual(len(data["days"]), 31)
        response = self.client.get("/api/v1/reports/daily-balance/")
        self.assertEqual(response.data["first_negative"], "2026-04-10")

    def test_card_purchases_leave_the_account_when_the_card_is_paid(self):
        card = self.wallet("Tarjeta", kind=Wallet.KIND_CREDIT, billing_cycle_day=1, payment_due_day=20)
        Transaction.objects.create(
            wallet=card, category=self.food, amount=D("80"), date=dt.date(2026, 3, 20), type="expense"
        )
        # Después del corte: vence el 20 de mayo, fuera de los 30 días.
        Transaction.objects.create(
            wallet=card, category=self.food, amount=D("30"), date=dt.date(2026, 4, 2), type="expense"
        )
        self.recurring("15", dt.date(2026, 4, 8), wallet=card)
        data = daily_balance(self.ws, self.user)
        events = [(e["date"].day, e["amount"]) for d in data["days"] for e in d["events"]]
        self.assertEqual(events, [(20, -80)])

        # Con el pago ya programado no se cuenta dos veces.
        self.recurring("50", dt.date(2026, 4, 18), type="transfer", to_wallet=card)
        data = daily_balance(self.ws, self.user)
        events = [(e["date"].day, e["amount"]) for d in data["days"] for e in d["events"]]
        self.assertEqual(events, [(18, -50), (20, -30)])

        RecurringExpense.objects.filter(type="transfer").delete()
        later = daily_balance(self.ws, self.user, days=50)
        estimated = [e for d in later["days"] for e in d["events"] if e["estimated"]]
        self.assertEqual([(e["date"], e["amount"]) for e in estimated], [(dt.date(2026, 5, 20), 0 - D("30"))])

    def test_overdue_payments_count_today(self):
        self.recurring("20", dt.date(2026, 4, 1))
        data = daily_balance(self.ws, self.user)
        self.assertEqual(data["days"][0]["balance"], 180)


class SplitIncomeTests(PlansBase):
    url = "/api/v1/reports/split-income/"

    def setUp(self):
        super().setUp()
        self.at(APRIL)
        self.trip = self.wallet(
            "Viaje", purpose=Wallet.PURPOSE_SAVINGS, goal_amount=D("1000"), monthly_contribution=D("100")
        )
        self.recurring("300", dt.date(2026, 4, 10))
        self.recurring("50", dt.date(2026, 5, 10))
        self.recurring("900", dt.date(2026, 5, 1), type="income")

    def test_pays_first_then_saves_and_the_rest_is_free(self):
        data = split_income(self.ws, self.user, D("900"))
        self.assertEqual((data["until"], data["bills_total"]), (dt.date(2026, 4, 30), 300))
        self.assertEqual([(t["name"], t["amount"]) for t in data["transfers"]], [("Viaje", 100)])
        self.assertEqual(data["free"], 500)

    def test_when_it_does_not_reach(self):
        data = split_income(self.ws, self.user, D("350"))
        self.assertEqual((data["transfers"][0]["amount"], data["transfers"][0]["wanted"]), (50, 100))
        data = split_income(self.ws, self.user, D("200"))
        self.assertEqual((data["shortfall"], data["free"], data["transfers"][0]["amount"]), (100, 0, 0))

    def test_scheduled_savings_are_not_set_aside_twice(self):
        self.recurring("100", dt.date(2026, 4, 20), type="transfer", to_wallet=self.trip)
        data = split_income(self.ws, self.user, D("900"))
        self.assertEqual((data["bills_total"], data["transfers"][0]["amount"]), (400, 0))

    def test_apply_creates_all_or_nothing(self):
        def post(*parts):
            return self.client.post(self.url, {
                "from_wallet": self.cash.id,
                "transfers": [{"to_wallet": w, "amount": a} for w, a in parts],
            }, format="json")

        self.assertEqual(post((self.trip.id, "100"), (self.cash.id, "5")).status_code, 400)
        self.assertFalse(Transaction.objects.exists())
        self.assertEqual(post((self.trip.id, "100")).status_code, 201)
        self.trip.refresh_from_db()
        self.assertEqual(self.trip.current_balance, 100)
        # Lo ya apartado baja lo que propone la próxima vez.
        response = self.client.get(self.url, {"amount": "900"})
        self.assertEqual(response.data["transfers"][0]["amount"], "0.00")


class EmergencyFlagTests(PlansBase):
    def test_flag_is_saved_reported_and_backed_up(self):
        trip = self.wallet(
            "Viaje", purpose=Wallet.PURPOSE_SAVINGS, opening_balance=D("50"), current_balance=D("50")
        )
        self.client.patch(f"/api/v1/wallets/{trip.id}/", {"is_emergency_fund": False}, format="json")
        wallets = self.client.get("/api/v1/reports/emergency-fund/").data["wallets"]
        self.assertEqual([w["is_emergency_fund"] for w in wallets], [False])
        import_backup(self.ws, export_backup(self.ws), self.user)
        self.assertFalse(Wallet.objects.get(id=trip.id).is_emergency_fund)
