"""El ahorro no es ingreso ni gasto: ni en totales, ni en presupuesto, ni en avisos."""
from decimal import Decimal
from importlib import import_module

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.gamification.services import monthly_savings_percentage
from apps.reports.planning import can_afford, member_spending
from apps.reports.services import budget_vs_actual, monthly_cashflow, spending_by_category
from apps.transactions.models import Category, CategoryBudget, Transaction
from apps.transactions.services import SAVINGS_IN_Q, SAVINGS_OUT_Q, seed_default_categories
from apps.workspaces.models import Membership, Workspace


class SavingsTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("a", "a@example.com", "pw")
        cls.ws = Workspace.objects.create(name="W", budget_period="monthly")
        Membership.objects.create(workspace=cls.ws, user=cls.user, role=Membership.ROLE_OWNER)
        cls.today = timezone.localdate()
        cls.start = cls.today.replace(day=1)

        def wallet(name, purpose):
            return Wallet.objects.create(workspace=cls.ws, name=name, purpose=purpose)

        def category(name, type="expense", **kw):
            return Category.objects.create(workspace=cls.ws, name=name, type=type, **kw)

        cls.bank, cls.pot = wallet("Banco", "spending"), wallet("Alcancía", "savings")
        cls.pot2 = wallet("Viaje", "savings")
        cls.food, cls.pay = category("Comida"), category("Sueldo", "income")
        cls.save_cat = category("Ahorro", is_savings=True)

    def setUp(self):
        self.client.force_authenticate(self.user)

    def txn(self, amount, category=None, wallet=None, to=None, **kw):
        return Transaction.objects.create(
            amount=Decimal(amount), category=category, wallet=wallet or self.bank, to_wallet=to,
            type="transfer" if to else category.type, date=self.today, created_by=self.user, **kw,
        )

    def month(self):
        self.txn("1000", self.pay)
        self.txn("300", self.food)
        self.txn("100", self.save_cat)                  # registrado como gasto
        self.txn("60", to=self.pot)                     # transferencia sin categoría
        self.txn("50", self.save_cat, to=self.pot)      # transferencia con categoría
        self.txn("10", wallet=self.pot, to=self.bank)   # retiro
        self.txn("25", wallet=self.pot, to=self.pot2)   # entre ahorros: nada

    def get(self, path, **params):
        res = self.client.get(f"/api/v1/{path}", params, HTTP_X_WORKSPACE_ID=str(self.ws.id))
        self.assertEqual(res.status_code, 200)
        return res.data

    def test_property_and_queries_agree(self):
        self.month()
        for t in Transaction.objects.all():
            expected = (
                "in" if Transaction.objects.filter(SAVINGS_IN_Q, pk=t.pk).exists()
                else "out" if Transaction.objects.filter(SAVINGS_OUT_Q, pk=t.pk).exists()
                else None
            )
            self.assertEqual(t.savings_flow, expected, t)
        flows = sorted(str(r["savings_flow"]) for r in self.get("transactions/")["results"])
        self.assertEqual(flows, ["None", "None", "None", "in", "in", "in", "out"])

    def test_cashflow_and_totals_keep_savings_apart(self):
        self.month()
        point = monthly_cashflow(self.ws, self.user, months=1)[0]
        self.assertEqual(
            [point[k] for k in ("income", "expenses", "net", "savings")], [1000, 300, 700, 200]
        )
        row = self.get("transactions/totals/")[0]
        self.assertEqual([row[k] for k in ("income", "expenses", "savings")], [1000, 300, 200])
        cats = {r["category"]: r for r in self.get("transactions/breakdown/")["categories"]}
        self.assertEqual(cats[self.save_cat.id]["expenses"], 0)
        self.assertEqual(cats[self.save_cat.id]["savings"], 150)
        self.assertEqual(cats[None]["savings"], 50)

    def test_reports_do_not_count_it_as_spending(self):
        self.month()
        spent = spending_by_category(self.ws, self.user, self.today.year, self.today.month)
        self.assertEqual([r["category_name"] for r in spent], ["Comida"])
        members = member_spending(self.ws, self.user, self.today.year, self.today.month)
        self.assertEqual(members["total"], 300)
        self.assertEqual(
            monthly_savings_percentage(self.ws, self.today.year, self.today.month), Decimal("70.0")
        )

    def test_budget_total_ignores_savings_goals(self):
        for cat, amount in ((self.food, 400), (self.save_cat, 100)):
            CategoryBudget.objects.create(
                workspace=self.ws, category=cat, amount=amount, period_start=self.start
            )
        self.month()
        report = budget_vs_actual(self.ws, self.user, self.start)
        self.assertEqual(report["totals"], {"budgeted": 400, "provision": 0, "spent": 300, "remaining": 100})
        self.assertEqual(report["savings"], {"budgeted": 100, "provision": 0, "spent": 150, "remaining": -50})
        self.assertEqual(
            {g["group_name"]: g["is_savings"] for g in report["groups"]},
            {"Ahorro": True, "Comida": False},
        )
        # 400 - 300: la meta de ahorro ni suma ni resta margen para gastar.
        self.assertEqual(can_afford(self.ws, self.user, Decimal("1"))["available_before"], 100)

    def test_without_budget_saved_money_is_not_available(self):
        self.month()
        # 1000 - 300 - 200 ahorrados
        self.assertEqual(can_afford(self.ws, self.user, Decimal("1"))["available_before"], 500)

    def test_withdrawal_with_the_savings_category_lowers_the_goal(self):
        self.txn("50", self.save_cat, to=self.pot)
        self.txn("20", self.save_cat, wallet=self.pot, to=self.bank)
        self.assertEqual(budget_vs_actual(self.ws, self.user, self.start)["savings"]["spent"], 30)

    def test_children_follow_their_group(self):
        headers = {"HTTP_X_WORKSPACE_ID": str(self.ws.id)}
        res = self.client.post(
            "/api/v1/categories/", {"name": "Casa", "type": "expense", "parent": str(self.save_cat.id)},
            format="json", **headers,
        )
        self.assertEqual((res.status_code, res.data["is_savings"]), (201, True))
        self.client.patch(
            f"/api/v1/categories/{self.save_cat.id}/", {"is_savings": False}, format="json", **headers
        )
        self.assertFalse(Category.objects.get(id=res.data["id"]).is_savings)
        res = self.client.post(
            "/api/v1/categories/", {"name": "Renta", "type": "income", "is_savings": True},
            format="json", **headers,
        )
        self.assertFalse(res.data["is_savings"])

    def test_default_categories(self):
        ws = Workspace.objects.create(name="Nuevo")
        seed_default_categories(ws)
        self.assertEqual(
            set(Category.objects.filter(workspace=ws, is_savings=True).values_list("name", flat=True)),
            {"Ahorro"},
        )

    def test_migration_marks_what_already_was_savings(self):
        def cat(name, **kw):
            return Category.objects.create(workspace=self.ws, name=name, type="expense", **kw)

        group = cat("Ahorros")
        child, trip, mixed = cat("Casa", parent=group), cat("Viaje"), cat("Regalos")
        self.txn("5", trip, to=self.pot)
        self.txn("5", mixed, to=self.pot)
        self.txn("5", mixed)
        module = import_module("apps.transactions.migrations.0033_category_is_savings")
        module.mark_existing(django_apps, None)
        marked = set(Category.objects.filter(is_savings=True).values_list("id", flat=True))
        self.assertEqual(marked, {self.save_cat.id, group.id, child.id, trip.id})


