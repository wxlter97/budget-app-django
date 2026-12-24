from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.email_import.models import EmailImportLog
from apps.notifications.models import Notification
from apps.quickadd.models import PersonalAccessToken
from apps.quickadd.parsing import parse_amount, parse_notification
from apps.transactions.models import Category, MerchantRule, Transaction
from apps.workspaces.models import Membership, Workspace

User = get_user_model()


class QuickAddBaseTestCase(APITestCase):
    QUICK_ADD_URL = "/api/v1/quick-add/"

    def setUp(self):
        self.user = User.objects.create_user("alice", "a@example.com", "pw")
        self.workspace = Workspace.objects.create(name="Casa")
        Membership.objects.create(
            workspace=self.workspace, user=self.user, role=Membership.ROLE_OWNER
        )
        self.wallet = Wallet.objects.create(
            workspace=self.workspace, name="Tarjeta", purpose=Wallet.PURPOSE_SPENDING
        )
        self.groceries = Category.objects.create(
            workspace=self.workspace, name="Comida", type=Category.TYPE_EXPENSE
        )
        # "Comida" es grupo por defecto (sin parent) -- las asignables son
        # las subcategorías, igual que en el resto de la app.
        self.restaurants = Category.objects.create(
            workspace=self.workspace,
            name="Restaurantes",
            type=Category.TYPE_EXPENSE,
            parent=self.groceries,
        )

    def _issue_token(self):
        _, raw = PersonalAccessToken.issue(
            user=self.user, workspace=self.workspace, wallet=self.wallet, name="iPhone"
        )
        return raw

    def _auth(self, raw_token):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_token}")


class QuickAddViewTests(QuickAddBaseTestCase):
    def test_rejects_without_token(self):
        resp = self.client.post(self.QUICK_ADD_URL, {"amount": "5.00", "merchant": "x"})
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_rejects_bogus_token(self):
        self._auth("bt_live_nope")
        resp = self.client.post(self.QUICK_ADD_URL, {"amount": "5.00", "merchant": "x"})
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_explicit_category_id_creates_transaction(self):
        raw = self._issue_token()
        self._auth(raw)
        resp = self.client.post(
            self.QUICK_ADD_URL,
            {"amount": "12.50", "merchant": "Super Selectos", "category": str(self.restaurants.id)},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["category"], "Restaurantes")

        txn = Transaction.objects.get(id=resp.data["transaction_id"])
        self.assertEqual(txn.wallet, self.wallet)
        self.assertEqual(txn.amount, Decimal("12.50"))
        self.assertEqual(txn.description, "Super Selectos")
        self.assertEqual(txn.source, Transaction.SOURCE_QUICK_ADD)
        self.assertEqual(txn.created_by, self.user)

    def test_explicit_category_name_case_insensitive(self):
        raw = self._issue_token()
        self._auth(raw)
        resp = self.client.post(
            self.QUICK_ADD_URL,
            {"amount": "8", "merchant": "x", "category": "restaurantes"},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["category"], "Restaurantes")

    def test_auto_category_learns_from_past_transactions(self):
        Transaction.objects.create(
            wallet=self.wallet, category=self.restaurants, amount=Decimal("9.99"),
            description="Starbucks Reforma", date="2026-01-01", type=Transaction.TYPE_EXPENSE,
        )
        raw = self._issue_token()
        self._auth(raw)
        resp = self.client.post(
            self.QUICK_ADD_URL, {"amount": "6.50", "merchant": "Starbucks"},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data["category"], "Restaurantes")

    def test_unknown_merchant_is_left_pending_only_once(self):
        self._auth(self._issue_token())
        for _ in range(2):
            resp = self.client.post(
                self.QUICK_ADD_URL, {"amount": "$6.50", "merchant": "Comercio nuevo"},
            )
            self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED, resp.data)
        log = EmailImportLog.objects.get()
        self.assertEqual(log.extracted_amount, Decimal("6.50"))
        self.assertEqual(log.wallet, self.wallet)
        self.assertEqual(Notification.objects.filter(user=self.user).count(), 1)
        self.assertFalse(Transaction.objects.exists())

    def test_pending_of_a_private_wallet_is_only_for_its_owner(self):
        bob = User.objects.create_user("bob", "b@example.com", "pw")
        Membership.objects.create(workspace=self.workspace, user=bob, role=Membership.ROLE_MEMBER)
        self.wallet.visibility, self.wallet.owner = Wallet.VISIBILITY_PRIVATE, self.user
        self.wallet.save()
        self._auth(self._issue_token())
        self.client.post(self.QUICK_ADD_URL, {"amount": "5", "merchant": "Regalo"})
        self.assertFalse(Notification.objects.filter(user=bob).exists())
        self.client.credentials()
        for user, count in ((bob, 0), (self.user, 1)):
            self.client.force_authenticate(user)
            resp = self.client.get(
                "/api/v1/email-import-logs/", HTTP_X_WORKSPACE_ID=str(self.workspace.id)
            )
            self.assertEqual(resp.data["count"], count)

    def test_income_without_category_asks_to_choose(self):
        self._auth(self._issue_token())
        resp = self.client.post(
            self.QUICK_ADD_URL, {"amount": "6.50", "merchant": "Nuevo", "type": "income"},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("categories", str(resp.data))

    def test_requires_amount_and_merchant(self):
        self._auth(self._issue_token())
        for body in ({"merchant": "x"}, {"amount": "0", "merchant": "x"}, {"amount": "5"}):
            resp = self.client.post(self.QUICK_ADD_URL, body)
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, body)

    def test_notification_registers_a_known_merchant(self):
        MerchantRule.objects.create(
            workspace=self.workspace, merchant="Super Selectos", category=self.restaurants
        )
        self._auth(self._issue_token())
        resp = self.client.post(
            self.QUICK_ADD_URL,
            {"title": "Banco", "text": "Compra por USD 1,250.00 en SUPER SELECTOS con tu tarjeta *1234."},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        txn = Transaction.objects.get()
        self.assertEqual((txn.amount, txn.description), (Decimal("1250.00"), "SUPER SELECTOS"))

    def test_notification_seen_once_waits_for_review(self):
        Transaction.objects.create(
            wallet=self.wallet, category=self.restaurants, amount=Decimal("9.99"),
            description="Starbucks", date="2026-01-01", type=Transaction.TYPE_EXPENSE,
        )
        self._auth(self._issue_token())
        resp = self.client.post(self.QUICK_ADD_URL, {"title": "Starbucks", "text": "$4.75"})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED, resp.data)

    def test_notification_without_amount_is_ignored(self):
        self._auth(self._issue_token())
        resp = self.client.post(
            self.QUICK_ADD_URL, {"title": "Banco", "text": "Nuevo inicio de sesión a las 10:45"}
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertFalse(EmailImportLog.objects.exists())

    def test_unknown_category_id_falls_back_to_prompt(self):
        raw = self._issue_token()
        self._auth(raw)
        resp = self.client.post(
            self.QUICK_ADD_URL,
            {"amount": "6.50", "merchant": "x", "category": "00000000-0000-0000-0000-000000000000"},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_last_used_at_updates_on_use(self):
        raw = self._issue_token()
        token = PersonalAccessToken.objects.get()
        self.assertIsNone(token.last_used_at)
        self._auth(raw)
        self.client.post(
            self.QUICK_ADD_URL,
            {"amount": "1", "merchant": "x", "category": str(self.restaurants.id)},
        )
        token.refresh_from_db()
        self.assertIsNotNone(token.last_used_at)


class PersonalAccessTokenViewSetTests(QuickAddBaseTestCase):
    LIST_URL = "/api/v1/personal-tokens/"

    def _headers(self):
        return {"HTTP_X_WORKSPACE_ID": str(self.workspace.id)}

    def test_create_returns_raw_token_once(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            self.LIST_URL,
            {"name": "iPhone de Alice", "wallet": str(self.wallet.id)},
            **self._headers(),
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertTrue(resp.data["token"].startswith("bt_live_"))

        listing = self.client.get(self.LIST_URL, **self._headers())
        self.assertIsNone(listing.data["results"][0]["token"])

    def test_cannot_create_token_for_wallet_in_another_workspace(self):
        other_ws = Workspace.objects.create(name="Otro")
        other_wallet = Wallet.objects.create(
            workspace=other_ws, name="Ajena", purpose=Wallet.PURPOSE_SPENDING
        )
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            self.LIST_URL,
            {"name": "x", "wallet": str(other_wallet.id)},
            **self._headers(),
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_only_sees_own_tokens(self):
        bob = User.objects.create_user("bob", "b@example.com", "pw")
        Membership.objects.create(workspace=self.workspace, user=bob, role=Membership.ROLE_MEMBER)
        PersonalAccessToken.issue(user=bob, workspace=self.workspace, wallet=self.wallet, name="De Bob")

        self.client.force_authenticate(self.user)
        resp = self.client.get(self.LIST_URL, **self._headers())
        self.assertEqual(resp.data["count"], 0)

    def test_revoke_deletes_token(self):
        self.client.force_authenticate(self.user)
        created = self.client.post(
            self.LIST_URL, {"name": "x", "wallet": str(self.wallet.id)}, **self._headers()
        )
        token_id = created.data["id"]

        delete_resp = self.client.delete(f"{self.LIST_URL}{token_id}/", **self._headers())
        self.assertEqual(delete_resp.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(PersonalAccessToken.objects.filter(id=token_id).exists())


class ParsingTests(SimpleTestCase):
    def test_amounts(self):
        for text, expected in {
            "12.50": "12.50", "$12.50": "12.50", "US$1,234.50": "1234.50",
            "1.234,50 €": "1234.50", "12,5": "12.50", "$1,250": "1250.00", "": None, "abc": None,
        }.items():
            self.assertEqual(parse_amount(text), expected and Decimal(expected), text)

    def test_notifications(self):
        for title, text, amount, merchant in (
            ("Super Selectos", "$12.50", "12.50", "Super Selectos"),
            ("Banco", "Compra en PIZZA HUT por $8.75 el 23/12", "8.75", "PIZZA HUT"),
            ("Banco", "Tu tarjeta *4321 se usó por 45.10 USD en UBER *TRIP.", "45.10", "UBER *TRIP"),
            ("Bank", "You spent $7.00 at Blue Bottle", "7.00", "Blue Bottle"),
            ("Banco", "Compra de $5 en tu tarjeta", "5.00", "Banco"),
            ("Banco", "Compra de $5 en CAFE EL VOLCAN con tu tarjeta *1", "5.00", "CAFE EL VOLCAN"),
            ("Banco", "Compra en LA CURACAO el 3/12 por $80.00", "80.00", "LA CURACAO"),
            ("Banco", "Compra en POLLO CON PAPAS, $6.10", "6.10", "POLLO CON PAPAS"),
        ):
            self.assertEqual(parse_notification(title, text), (Decimal(amount), merchant), text)
