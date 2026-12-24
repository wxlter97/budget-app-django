from decimal import Decimal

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

    def test_a_rule_can_transfer(self):
        home = Wallet.objects.create(workspace=self.ws, name="Apartamento")
        self.assertEqual(self.client.post(URL, {"merchant": "Anda"}).status_code, 400)
        resp = self.client.post(URL, {"merchant": "Anda", "to_wallet": str(home.id)})
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual((resp.data["category"], resp.data["to_wallet_name"]), (None, "Apartamento"))

        def to_wallet(**kw):
            return suggest_category(
                workspace=self.ws, txn_type="expense", merchant="ANDA PAGO", **kw
            ).to_wallet

        self.assertEqual(to_wallet(user=self.user, wallet=self.wallet), home)
        self.assertEqual(to_wallet(user=self.user), home)
        # A la misma cartera del pago no se puede, y quien sólo crea gastos no la ve.
        self.assertIsNone(to_wallet(user=self.user, wallet=home))
        self.assertIsNone(to_wallet())

        home.visibility, home.owner = "private", get_user_model().objects.create_user("beto")
        home.save()
        self.assertIsNone(to_wallet(user=self.user, wallet=self.wallet))
        self.assertEqual(self.client.get(URL).data["results"], [])

    def test_conditions_and_the_most_specific_wins(self):
        card = Wallet.objects.create(workspace=self.ws, name="ePay")
        home = Wallet.objects.create(workspace=self.ws, name="Apartamento")
        for extra in (
            {"category": self.food},
            {"category": self.ride, "wallet": card},
            {"to_wallet": home, "amount": "31.12"},
            {"to_wallet": self.wallet, "amount": "31.12", "wallet": card},
        ):
            body = {k: str(getattr(v, "id", v)) for k, v in extra.items()}
            resp = self.client.post(URL, {"merchant": "Anda", **body})
            self.assertEqual(resp.status_code, 201, resp.data)
            # Con las mismas condiciones, no.
            self.assertEqual(self.client.post(URL, {"merchant": "ANDA", **body}).status_code, 400)

        def target(wallet=None, amount=None):
            s = suggest_category(
                workspace=self.ws, txn_type="expense", merchant="ANDA PAGO", user=self.user,
                wallet=wallet, amount=amount and Decimal(amount),
            )
            return s.to_wallet or s.category

        self.assertEqual(target(), self.food)
        self.assertEqual(target(self.wallet, "2.39"), self.food)
        self.assertEqual(target(card, "2.39"), self.ride)
        self.assertEqual(target(self.wallet, "31.12"), home)
        self.assertEqual(target(card, "31.12"), self.wallet)

        rules = {r["amount"]: r for r in self.client.get(URL).data["results"] if r["wallet"]}
        self.assertEqual(rules["31.12"]["wallet_name"], "ePay")
        # Quitarle la condición la volvería igual a otra.
        url = f"{URL}{rules[None]['id']}/"
        self.assertEqual(self.client.patch(url, {"wallet": None}, format="json").status_code, 400)
        self.assertEqual(
            self.client.patch(url, {"to_wallet": str(card.id)}, format="json").status_code, 400
        )
        import_backup(self.ws, export_backup(self.ws), self.user)
        self.assertEqual(target(card, "31.12"), self.wallet)

        card.soft_delete()
        self.assertEqual(len(self.client.get(URL).data["results"]), 2)

    def test_a_card_of_the_wallet_with_any_merchant(self):
        uno = Wallet.objects.create(workspace=self.ws, name="UNO", card_last4="1111")
        home = Wallet.objects.create(workspace=self.ws, name="Apartamento")
        rule = {"category": str(self.food.id), "to_wallet": str(home.id)}
        # Sin plástico el comercio es obligatorio, y el plástico pide su cartera.
        for bad in (
            {"merchant": ""},
            {"merchant": "", "wallet": str(uno.id)},
            {"merchant": "", "card_last4": "2222"},
            {"merchant": "", "wallet": str(uno.id), "card_last4": "91"},
        ):
            self.assertEqual(self.client.post(URL, {**rule, **bad}).status_code, 400, bad)
        resp = self.client.post(
            URL, {**rule, "merchant": "", "wallet": str(uno.id), "card_last4": "2222"}
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        url = f"{URL}{resp.data['id']}/"
        self.assertEqual(self.client.patch(url, {"card_last4": ""}, format="json").status_code, 400)
        set_merchant_rule(self.ws, "Uber", self.ride)

        def target(merchant, last4):
            s = suggest_category(
                workspace=self.ws, txn_type="expense", merchant=merchant, user=self.user,
                wallet=uno, card_last4=last4,
            )
            return s.to_wallet or s.category

        import_backup(self.ws, export_backup(self.ws), self.user)
        self.assertEqual(target("PUMA 12", "2222"), home)
        self.assertEqual(target("UBER", "2222"), home)
        self.assertEqual(target("UBER", "1111"), self.ride)
        self.assertIsNone(target("PUMA 12", "1111"))
        self.assertIsNone(target("PUMA 12", ""))

    def test_rule_of_a_deleted_or_grouped_wallet_does_not_block_the_merchant(self):
        for spoil in ("group", "delete"):
            home = Wallet.objects.create(workspace=self.ws, name="Apartamento")
            set_merchant_rule(self.ws, "Anda", None, to_wallet=home)
            if spoil == "group":
                Wallet.objects.create(workspace=self.ws, name="Cuarto", parent=home)
            else:
                home.soft_delete()
            self.assertEqual(self.client.get(URL).data["results"], [])
            resp = self.client.post(URL, {"merchant": "anda", "category": str(self.food.id)})
            self.assertEqual(resp.status_code, 201, resp.data)

    def test_a_transfer_rule_survives_a_backup(self):
        home = Wallet.objects.create(workspace=self.ws, name="Apartamento")
        set_merchant_rule(self.ws, "Anda", None, to_wallet=home)
        import_backup(self.ws, export_backup(self.ws), self.user)
        rule = MerchantRule.objects.get(workspace=self.ws)
        self.assertEqual((rule.category_id, rule.to_wallet_id), (None, home.id))

    def test_survives_a_backup(self):
        set_merchant_rule(self.ws, "Café", self.food)
        data = export_backup(self.ws)
        import_backup(self.ws, data, self.user)
        rule = MerchantRule.objects.get(workspace=self.ws)
        self.assertEqual((rule.merchant, rule.key, rule.category_id), ("Café", "cafe", self.food.id))
