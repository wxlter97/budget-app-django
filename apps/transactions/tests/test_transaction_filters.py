"""Filtros de querystring de la lista de transacciones (django-filter)."""
import datetime as dt
import uuid

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APISimpleTestCase, APITestCase

from apps.accounts.models import Wallet
from apps.transactions.api import normalize_amount_text
from apps.transactions.models import Category, Person, Tag, Transaction, TransactionShare
from apps.workspaces.models import Membership, Workspace

User = get_user_model()
HEADER = "HTTP_X_WORKSPACE_ID"


class TransactionFilterTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("alice", "alice@example.com", "pw")
        cls.ws = Workspace.objects.create(name="A")
        Membership.objects.create(
            workspace=cls.ws, user=cls.user, role=Membership.ROLE_OWNER
        )
        cls.acc = Wallet.objects.create(
            workspace=cls.ws, name="C", purpose=Wallet.PURPOSE_SPENDING
        )
        cls.food = Category.objects.create(
            workspace=cls.ws, name="Comida", type=Category.TYPE_EXPENSE
        )
        cls.salary = Category.objects.create(
            workspace=cls.ws, name="Sueldo", type=Category.TYPE_INCOME
        )

        def txn(cat, day, amount, source=Transaction.SOURCE_MANUAL):
            return Transaction.objects.create(
                wallet=cls.acc,
                category=cat,
                amount=amount,
                date=dt.date(2026, 8, day),
                source=source,
            )

        cls.jul = Transaction.objects.create(
            wallet=cls.acc, category=cls.food, amount=10, date=dt.date(2026, 7, 20)
        )
        cls.aug_food = txn(cls.food, 5, 20)
        cls.aug_food.description = "Almuerzo en la oficina"
        cls.aug_food.save(update_fields=["description"])
        cls.aug_salary = txn(cls.salary, 1, 1000, source=Transaction.SOURCE_EMAIL_IMPORT)
        cls.sep = Transaction.objects.create(
            wallet=cls.acc, category=cls.food, amount=30, date=dt.date(2026, 9, 2)
        )

    def setUp(self):
        self.client.force_authenticate(self.user)

    def _list(self, **params):
        res = self.client.get(
            "/api/v1/transactions/", params, **{HEADER: str(self.ws.id)}
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return {r["id"] for r in res.data["results"]}

    def test_date_range_filters_to_the_month(self):
        ids = self._list(date_after="2026-08-01", date_before="2026-08-31")
        self.assertEqual(ids, {str(self.aug_food.id), str(self.aug_salary.id)})

    def test_type_filter_uses_category_type(self):
        ids = self._list(
            date_after="2026-08-01", date_before="2026-08-31", type="income"
        )
        self.assertEqual(ids, {str(self.aug_salary.id)})

    def test_source_filter(self):
        ids = self._list(source="email_import")
        self.assertEqual(ids, {str(self.aug_salary.id)})

    def test_no_filter_returns_all_visible(self):
        self.assertEqual(len(self._list()), 4)

    def test_search_matches_description(self):
        ids = self._list(search="almuerzo")
        self.assertEqual(ids, {str(self.aug_food.id)})

    def test_search_matches_category_name(self):
        ids = self._list(search="sueldo")
        self.assertEqual(ids, {str(self.aug_salary.id)})

    def test_search_no_match_returns_empty(self):
        self.assertEqual(self._list(search="inexistente"), set())

    def test_amount_min_filter(self):
        ids = self._list(amount_min="20")
        self.assertEqual(
            ids, {str(self.aug_food.id), str(self.aug_salary.id), str(self.sep.id)}
        )

    def test_amount_max_filter(self):
        ids = self._list(amount_max="10")
        self.assertEqual(ids, {str(self.jul.id)})

    def test_amount_range_combines_min_and_max(self):
        ids = self._list(amount_min="15", amount_max="30")
        self.assertEqual(ids, {str(self.aug_food.id), str(self.sep.id)})

    def test_wallet_filter(self):
        other_wallet = Wallet.objects.create(
            workspace=self.ws, name="Otra", purpose=Wallet.PURPOSE_SPENDING
        )
        other = Transaction.objects.create(
            wallet=other_wallet, category=self.food, amount=50, date=dt.date(2026, 9, 3)
        )
        ids = self._list(wallet=str(other_wallet.id))
        self.assertEqual(ids, {str(other.id)})

    def test_wallet_filter_also_matches_incoming_transfers(self):
        """El historial de una cartera tiene que traer también las
        transferencias donde es el destino -- si no, una cartera que solo
        recibe traspasos (nunca aparece como `wallet` en esas filas) se ve
        vacía pese a tener saldo."""
        other_wallet = Wallet.objects.create(
            workspace=self.ws, name="Otra", purpose=Wallet.PURPOSE_SPENDING
        )
        incoming = Transaction.objects.create(
            type=Transaction.TYPE_TRANSFER, wallet=self.acc, to_wallet=other_wallet,
            amount=50, date=dt.date(2026, 9, 3),
        )
        ids = self._list(wallet=str(other_wallet.id))
        self.assertEqual(ids, {str(incoming.id)})
        # Y desde el lado del origen, la sigue trayendo también (no se rompió
        # el caso normal).
        self.assertIn(str(incoming.id), self._list(wallet=str(self.acc.id)))

    # -- monto por texto ----------------------------------------------------

    def _txn(self, amount=5, **kw):
        kw = {"wallet": self.acc, "category": self.food, "date": dt.date(2026, 10, 1), **kw}
        return Transaction.objects.create(amount=amount, **kw)

    def test_amount_text_matches_part_of_the_amount(self):
        a, b = self._txn("45.99"), self._txn("145.95")
        self._txn("54.99")
        self.assertEqual(self._list(amount_text="45.9"), {str(a.id), str(b.id)})
        self.assertEqual(self._list(amount_text="$145.95"), {str(b.id)})

    def test_amount_text_that_is_not_a_number_matches_nothing(self):
        self.assertEqual(self._list(amount_text="abc"), set())

    def test_search_also_matches_the_amount(self):
        by_amount = self._txn("45.99")
        by_text = self._txn("7", description="Factura 45.99")
        self.assertEqual(self._list(search="45.99"), {str(by_amount.id), str(by_text.id)})

    # -- varios valores -----------------------------------------------------

    def test_several_wallets_and_categories(self):
        w2 = Wallet.objects.create(workspace=self.ws, name="2", purpose=Wallet.PURPOSE_SPENDING)
        w3 = Wallet.objects.create(workspace=self.ws, name="3", purpose=Wallet.PURPOSE_SPENDING)
        a, b = self._txn(wallet=w2), self._txn(wallet=w3)
        self.assertEqual(self._list(wallets=f"{w2.id},{w3.id}"), {str(a.id), str(b.id)})
        self.assertEqual(
            self._list(wallets=str(w2.id), categories=f"{self.food.id},{self.salary.id}"),
            {str(a.id)},
        )

    def test_several_tags_do_not_count_the_same_transaction_twice(self):
        t1 = Tag.objects.create(workspace=self.ws, name="viaje")
        t2 = Tag.objects.create(workspace=self.ws, name="trabajo")
        both = self._txn("30")
        both.tags.set([t1, t2])
        params = {"tags": f"{t1.id},{t2.id}"}
        self.assertEqual(self._list(**params), {str(both.id)})
        res = self.client.get(
            "/api/v1/transactions/totals/", params, **{HEADER: str(self.ws.id)}
        )
        self.assertEqual(float(res.data[0]["expenses"]), 30.0)

    # -- banderas -----------------------------------------------------------

    def test_refund_states(self):
        pending = self._txn(is_refundable=True)
        done = self._txn(is_refundable=True, is_refunded=True)
        refund = self._txn(category=self.salary, refund_of=done, source=Transaction.SOURCE_REFUND)
        self.assertEqual(self._list(refund="refundable"), {str(pending.id), str(done.id)})
        self.assertEqual(self._list(refund="pending"), {str(pending.id)})
        self.assertEqual(self._list(refund="refunded"), {str(done.id)})
        self.assertEqual(self._list(refund="refund"), {str(refund.id)})

    def test_each_flag_splits_the_list_in_two(self):
        shared = self._txn()
        person = Person.objects.create(workspace=self.ws, name="Ana")
        TransactionShare.objects.create(transaction=shared, person=person, amount=2)
        cases = {
            "has_receipt": self._txn(receipt="recibos/x.jpg"),
            "is_autopay": self._txn(is_autopay=True),
            "is_recurring": self._txn(is_recurring=True),
            "is_installment": self._txn(source=Transaction.SOURCE_INSTALLMENT),
            "is_split": self._txn(split_group=uuid.uuid4()),
            "is_shared": shared,
        }
        everything = self._list()
        for flag, txn in cases.items():
            with self.subTest(flag=flag):
                self.assertEqual(self._list(**{flag: "true"}), {str(txn.id)})
                self.assertEqual(self._list(**{flag: "false"}), everything - {str(txn.id)})

    def test_off_budget_only_talks_about_spending(self):
        off = self._txn(counts_toward_budget=False)
        self.assertEqual(self._list(off_budget="true"), {str(off.id)})
        self.assertEqual(
            self._list(off_budget="false"),
            {str(self.jul.id), str(self.aug_food.id), str(self.sep.id)},
        )


class NormalizeAmountTextTests(APISimpleTestCase):
    def test_what_people_type(self):
        cases = {
            "45": "45", "45.": "45.", ".99": ".99", "$1,234.5": "1234.5", "1,234": "1234",
            "12,50": "12.50", " 45.99 ": "45.99", "abc": None, "": None, "2026-10": None, "1.2.3": None,
        }
        for typed, expected in cases.items():
            with self.subTest(typed=typed):
                self.assertEqual(normalize_amount_text(typed), expected)
