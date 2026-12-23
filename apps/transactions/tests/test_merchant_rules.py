from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.transactions.models import Category, MerchantRule, Transaction
from apps.transactions.services import merchant_key, set_merchant_rule, suggest_category
from apps.workspaces.models import Membership, Workspace
from apps.workspaces.services import export_backup, import_backup

URL = "/api/v1/merchant-rules/"


class MerchantRuleTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("ana", "ana@example.com", "pw")
        self.ws = Workspace.objects.create(name="Casa")
        Membership.objects.create(workspace=self.ws, user=self.user, role="owner")
        self.wallet = Wallet.objects.create(workspace=self.ws, name="Banco")
        self.group = self.category("Vida", None)
        self.food = self.category("Comida")
        self.ride = self.category("Transporte")
        self.client.force_authenticate(self.user)
        self.client.credentials(HTTP_X_WORKSPACE_ID=str(self.ws.id))

    def category(self, name, parent="group", ws=None, **kw):
        kw.setdefault("type", "expense")
        return Category.objects.create(
            workspace=ws or self.ws, name=name, parent=self.group if parent == "group" else parent, **kw
        )

    def buy(self, description, category, times=1):
        for _ in range(times):
            Transaction.objects.create(
                wallet=self.wallet, category=category, amount="5", date="2026-06-01",
                description=description,
            )

    def suggest(self, merchant, txn_type="expense"):
        s = suggest_category(workspace=self.ws, txn_type=txn_type, merchant=merchant)
        return s.category, s.source, s.is_clear

    def test_rule_beats_history_and_the_most_specific_wins(self):
        self.buy("UBER *TRIP", self.food, times=5)
        set_merchant_rule(self.ws, "Uber", self.ride)
        self.assertEqual(self.suggest("UBER *TRIP 8821"), (self.ride, "rule", True))
        set_merchant_rule(self.ws, "Uber Eats", self.food)
        self.assertEqual(self.suggest("UBER   EATS SV"), (self.food, "rule", True))

    def test_matches_from_the_start_of_a_word_ignoring_accents(self):
        set_merchant_rule(self.ws, "Café", self.food)
        self.assertEqual(self.suggest("EL CAFE 12")[0], self.food)
        self.assertEqual(self.suggest("DESCAFEINADO")[0], None)
        self.assertEqual(merchant_key(" Súper-Selectos #12 "), "super selectos 12")

    def test_rule_only_applies_to_its_type(self):
        set_merchant_rule(self.ws, "Uber", self.ride)
        self.assertEqual(self.suggest("UBER", "income"), (None, None, False))

    def test_history_is_clear_only_when_consistent(self):
        self.buy("PIZZA", self.food)
        self.assertEqual(self.suggest("PIZZA"), (self.food, "history", False))
        self.buy("PIZZA", self.food, times=3)
        self.assertEqual(self.suggest("PIZZA"), (self.food, "history", True))
        self.buy("PIZZA", self.ride, times=2)
        self.assertEqual(self.suggest("PIZZA"), (self.food, "history", False))

    def test_crud_and_validation(self):
        resp = self.client.post(URL, {"merchant": " Uber ", "category": str(self.ride.id)})
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual((resp.data["merchant"], resp.data["category_name"]), ("Uber", "Transporte"))
        rule = resp.data["id"]
        for bad in (
            {"merchant": "UBER!", "category": str(self.food.id)},
            {"merchant": "*", "category": str(self.food.id)},
            {"merchant": "Pizza", "category": str(self.group.id)},
            {"merchant": "Pizza", "category": str(self.category("X", None, Workspace.objects.create(name="Otro")).id)},
        ):
            self.assertEqual(self.client.post(URL, bad).status_code, 400, bad)
        resp = self.client.patch(f"{URL}{rule}/", {"category": str(self.food.id)})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.suggest("UBER")[0], self.food)
        self.assertEqual(self.client.delete(f"{URL}{rule}/").status_code, 204)
        self.assertEqual(self.suggest("UBER")[0], None)
        again = self.client.post(URL, {"merchant": "Uber", "category": str(self.ride.id)})
        self.assertEqual(again.status_code, 201, again.data)

    def test_rule_of_a_deleted_category_does_not_block_the_merchant(self):
        set_merchant_rule(self.ws, "Uber", self.ride)
        self.ride.soft_delete()
        self.assertEqual(self.suggest("UBER")[0], None)
        self.assertEqual(self.client.get(URL).data["results"], [])
        resp = self.client.post(URL, {"merchant": "uber", "category": str(self.food.id)})
        self.assertEqual(resp.status_code, 201, resp.data)

    def test_rules_are_private_to_the_workspace(self):
        other = Workspace.objects.create(name="Otro")
        set_merchant_rule(other, "Uber", self.category("T", None, other))
        self.assertEqual(self.client.get(URL).data["results"], [])
        self.assertEqual(self.suggest("UBER")[0], None)

    def test_survives_a_backup(self):
        set_merchant_rule(self.ws, "Café", self.food)
        data = export_backup(self.ws)
        import_backup(self.ws, data, self.user)
        rule = MerchantRule.objects.get(workspace=self.ws)
        self.assertEqual((rule.merchant, rule.key, rule.category_id), ("Café", "cafe", self.food.id))
