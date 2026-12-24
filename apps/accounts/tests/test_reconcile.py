from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.email_import.models import EmailImportLog
from apps.transactions.models import Category, Transaction
from apps.workspaces.models import Membership, Workspace

User = get_user_model()


class ReconcileTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user("ana", "ana@example.com", "pw")
        self.ws = Workspace.objects.create(name="Casa")
        Membership.objects.create(workspace=self.ws, user=self.user, role=Membership.ROLE_OWNER)
        self.wallet = self._wallet("Banco", opening_balance=Decimal("100"))
        self.food = self._category("Comida", "expense")
        self.salary = self._category("Sueldo", "income")
        self.client.force_authenticate(self.user)

    def _wallet(self, name, **kw):
        return Wallet.objects.create(workspace=self.ws, name=name, **kw)

    def _category(self, name, type_):
        group = Category.objects.create(workspace=self.ws, name=f"G{name}", type=type_)
        return Category.objects.create(workspace=self.ws, name=name, type=type_, parent=group)

    def _txn(self, amount, category=None, wallet=None, days_ago=0):
        return Transaction.objects.create(
            wallet=wallet or self.wallet, category=category or self.food, amount=Decimal(amount),
            date=timezone.localdate() - timedelta(days=days_ago), description="x",
        )

    def _get(self, balance, wallet=None):
        return self.client.get(
            f"/api/v1/wallets/{(wallet or self.wallet).id}/reconcile/", {"balance": balance},
            HTTP_X_WORKSPACE_ID=str(self.ws.id),
        )

    def _candidates(self, balance):
        resp = self._get(balance)
        self.assertEqual(resp.status_code, 200, resp.data)
        return [(c["reason"], c["id"]) for c in resp.data["candidates"]]

    def test_matching_balance_has_nothing_to_explain(self):
        self._txn("20")
        resp = self._get("80")
        self.assertEqual((resp.data["recorded"], resp.data["difference"]), ("80.00", "0.00"))
        self.assertEqual(resp.data["candidates"], [])

    def test_future_transactions_do_not_count(self):
        self._txn("20", days_ago=-5)
        self.assertEqual(self._get("100").data["difference"], "0.00")

    def test_finds_a_repeated_expense(self):
        txn = self._txn("20")
        self.assertEqual(self._candidates("100"), [("extra", str(txn.id))])

    def test_finds_one_recorded_the_wrong_way_around(self):
        txn = self._txn("20", self.salary)  # 120; era un gasto: 80
        self.assertEqual(self._candidates("80"), [("reversed", str(txn.id))])

    def test_finds_an_expense_recorded_in_another_wallet(self):
        txn = self._txn("15", wallet=self._wallet("Efectivo"))
        self.assertEqual(self._candidates("85"), [("other_wallet", str(txn.id))])
        # Si el banco tiene de más, un gasto ajeno no lo explica.
        self.assertEqual(self._candidates("115"), [])

    def test_another_members_private_wallet_is_not_shown(self):
        bob = User.objects.create_user("bob", "b@example.com", "pw")
        private = self._wallet("Suya", visibility=Wallet.VISIBILITY_PRIVATE, owner=bob)
        self._txn("15", wallet=private)
        self.assertEqual(self._candidates("85"), [])
        self.assertEqual(self._get("0", private).status_code, 404)

    def test_pending_imports_come_first_with_the_exact_one_on_top(self):
        def log(amount, **kw):
            return EmailImportLog.objects.create(
                workspace=self.ws, wallet=self.wallet, status=EmailImportLog.STATUS_PENDING,
                extracted_amount=Decimal(amount), extracted_date=timezone.localdate(), **kw,
            )

        exact, other = log("15"), log("7")
        log("15", extracted_currency="EUR")
        self.assertEqual(
            self._candidates("85"),
            [("pending_import", str(exact.id)), ("pending_import", str(other.id))],
        )

    def test_rejects_a_group_and_a_bad_balance(self):
        self._wallet("Hija", parent=self.wallet)
        self.assertEqual(self._get("1").status_code, 400)
        self.assertEqual(self._get("abc", self._wallet("Sola")).status_code, 400)
        self.assertEqual(self._get("", self._wallet("Sola 2")).status_code, 400)
