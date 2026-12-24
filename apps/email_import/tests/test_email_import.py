import datetime as dt

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.email_import.models import BankEmailSchema, EmailImportLog
from apps.transactions.models import Category, Transaction
from apps.workspaces.models import Membership, Workspace

User = get_user_model()
HEADER = "HTTP_X_WORKSPACE_ID"


def make_workspace(owner, name):
    ws = Workspace.objects.create(name=name)
    Membership.objects.create(workspace=ws, user=owner, role=Membership.ROLE_OWNER)
    return ws


class EmailImportBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", "alice@example.com", "pw")
        cls.bob = User.objects.create_user("bob", "bob@example.com", "pw")
        cls.ws_a = make_workspace(cls.alice, "A")
        cls.ws_b = make_workspace(cls.bob, "B")

        cls.schema = BankEmailSchema.objects.create(
            bank_name="Banco X", sender_pattern="@bancox.com"
        )
        cls.account_a = Wallet.objects.create(
            workspace=cls.ws_a, name="Tarjeta", purpose=Wallet.PURPOSE_DEBT
        )
        cls.group_a = Category.objects.create(
            workspace=cls.ws_a, name="Casa", type=Category.TYPE_EXPENSE
        )
        # "Casa" es grupo (sin parent); las asignables son sus subcategorías,
        # igual que en el resto de la app (ver apps.quickadd.tests).
        cls.category_a = Category.objects.create(
            workspace=cls.ws_a, name="Super", type=Category.TYPE_EXPENSE, parent=cls.group_a
        )
        cls.account_b = Wallet.objects.create(
            workspace=cls.ws_b, name="Ajena", purpose=Wallet.PURPOSE_DEBT
        )

    def setUp(self):
        self.client.force_authenticate(self.alice)
        self.client.credentials(**{HEADER: str(self.ws_a.id)})

    def _pending(self, **kwargs):
        defaults = dict(
            workspace=self.ws_a,
            bank_schema=self.schema,
            wallet=self.account_a,
            status=EmailImportLog.STATUS_PENDING,
            raw_email_subject="Compra aprobada",
            extracted_amount="123.45",
            extracted_merchant="SUPERMERCADO",
            extracted_date=dt.date(2026, 1, 20),
        )
        defaults.update(kwargs)
        return EmailImportLog.objects.create(**defaults)


class EmailImportConfirmTests(EmailImportBase):
    def test_confirm_creates_transaction_and_links_it(self):
        log = self._pending()
        resp = self.client.post(
            f"/api/v1/email-import-logs/{log.id}/confirm/",
            {"category": str(self.category_a.id)},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        log.refresh_from_db()
        self.assertEqual(log.status, EmailImportLog.STATUS_CONFIRMED)
        txn = log.resulting_transaction
        self.assertIsNotNone(txn)
        self.assertEqual(txn.source, Transaction.SOURCE_EMAIL_IMPORT)
        self.assertEqual(str(txn.amount), "123.45")
        self.assertEqual(txn.wallet_id, self.account_a.id)
        self.assertEqual(txn.date, dt.date(2026, 1, 20))

    def test_confirm_requires_category(self):
        log = self._pending()
        resp = self.client.post(f"/api/v1/email-import-logs/{log.id}/confirm/", {})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("category", resp.data)
        self.assertIn("categories", resp.data)  # opciones para que el cliente arme un picker

    def test_confirm_without_category_guesses_by_merchant_history(self):
        Transaction.objects.create(
            type=Transaction.TYPE_EXPENSE, wallet=self.account_a, category=self.category_a,
            amount="10.00", date=dt.date(2026, 1, 1), description="SUPERMERCADO La Colonia",
        )
        log = self._pending()
        resp = self.client.post(f"/api/v1/email-import-logs/{log.id}/confirm/", {})
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        log.refresh_from_db()
        self.assertEqual(log.resulting_transaction.category_id, self.category_a.id)

    def test_explicit_category_overrides_the_guess(self):
        other = Category.objects.create(
            workspace=self.ws_a, name="Otra", type=Category.TYPE_EXPENSE
        )
        Transaction.objects.create(
            type=Transaction.TYPE_EXPENSE, wallet=self.account_a, category=self.category_a,
            amount="10.00", date=dt.date(2026, 1, 1), description="SUPERMERCADO La Colonia",
        )
        log = self._pending()
        resp = self.client.post(
            f"/api/v1/email-import-logs/{log.id}/confirm/", {"category": str(other.id)}
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        log.refresh_from_db()
        self.assertEqual(log.resulting_transaction.category_id, other.id)

    def test_pending_log_exposes_suggested_category(self):
        Transaction.objects.create(
            type=Transaction.TYPE_EXPENSE, wallet=self.account_a, category=self.category_a,
            amount="10.00", date=dt.date(2026, 1, 1), description="SUPERMERCADO La Colonia",
        )
        log = self._pending()
        resp = self.client.get(f"/api/v1/email-import-logs/{log.id}/")
        self.assertEqual(resp.data["suggested_category"], str(self.category_a.id))
        self.assertEqual(resp.data["suggested_category_name"], "Super")

    def test_pending_log_suggests_nothing_without_history(self):
        log = self._pending()
        resp = self.client.get(f"/api/v1/email-import-logs/{log.id}/")
        self.assertIsNone(resp.data["suggested_category"])
        self.assertIsNone(resp.data["suggested_category_name"])

    def test_confirm_missing_extracted_amount_needs_override(self):
        log = self._pending(extracted_amount=None)
        resp = self.client.post(
            f"/api/v1/email-import-logs/{log.id}/confirm/",
            {"category": str(self.category_a.id)},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("amount", resp.data)

        ok = self.client.post(
            f"/api/v1/email-import-logs/{log.id}/confirm/",
            {"category": str(self.category_a.id), "amount": "50.00"},
        )
        self.assertEqual(ok.status_code, status.HTTP_200_OK, ok.data)

    def test_cannot_confirm_twice(self):
        log = self._pending()
        self.client.post(
            f"/api/v1/email-import-logs/{log.id}/confirm/",
            {"category": str(self.category_a.id)},
        )
        resp = self.client.post(
            f"/api/v1/email-import-logs/{log.id}/confirm/",
            {"category": str(self.category_a.id)},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Transaction.objects.count(), 1)

    def test_reject_sets_status(self):
        log = self._pending()
        resp = self.client.post(f"/api/v1/email-import-logs/{log.id}/reject/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        log.refresh_from_db()
        self.assertEqual(log.status, EmailImportLog.STATUS_REJECTED)

    def test_clear_failed_soft_deletes_only_failed_ones(self):
        failed = self._pending(status=EmailImportLog.STATUS_FAILED, error_message="banco sin schema")
        pending = self._pending()
        confirmed = self._pending(status=EmailImportLog.STATUS_CONFIRMED)

        resp = self.client.post("/api/v1/email-import-logs/clear-failed/")

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["cleared"], 1)
        self.assertFalse(EmailImportLog.objects.filter(id=failed.id).exists())
        self.assertTrue(EmailImportLog.objects.filter(id=pending.id).exists())
        self.assertTrue(EmailImportLog.objects.filter(id=confirmed.id).exists())

    def test_clear_failed_scoped_to_workspace(self):
        # Falla en otro workspace -- "limpiar" desde A no debe tocarla.
        self._pending(workspace=self.ws_b, status=EmailImportLog.STATUS_FAILED, wallet=self.account_b)

        resp = self.client.post("/api/v1/email-import-logs/clear-failed/")

        self.assertEqual(resp.data["cleared"], 0)
        self.assertEqual(
            EmailImportLog.objects.filter(workspace=self.ws_b, status=EmailImportLog.STATUS_FAILED).count(),
            1,
        )

    def test_clear_failed_with_nothing_to_clear(self):
        resp = self.client.post("/api/v1/email-import-logs/clear-failed/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["cleared"], 0)

    def test_confirm_rejects_foreign_category(self):
        foreign_cat = Category.objects.create(
            workspace=self.ws_b, name="Ajena", type=Category.TYPE_EXPENSE
        )
        log = self._pending()
        resp = self.client.post(
            f"/api/v1/email-import-logs/{log.id}/confirm/",
            {"category": str(foreign_cat.id)},
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_status_filter(self):
        self._pending()
        self._pending(status=EmailImportLog.STATUS_FAILED, wallet=None)
        resp = self.client.get("/api/v1/email-import-logs/?status=pending")
        self.assertEqual(len(resp.data["results"]), 1)

    # --- aislamiento ---
    def test_foreign_workspace_log_not_visible(self):
        foreign_log = EmailImportLog.objects.create(
            workspace=self.ws_b, status=EmailImportLog.STATUS_PENDING
        )
        self.assertEqual(
            self.client.get(f"/api/v1/email-import-logs/{foreign_log.id}/").status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/email-import-logs/{foreign_log.id}/confirm/",
                {"category": str(self.category_a.id)},
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )


class BankEmailSchemaTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@example.com", "pw")
        self.staff = User.objects.create_user("s", "s@example.com", "pw", is_staff=True)
        BankEmailSchema.objects.create(bank_name="Activo", sender_pattern="a", is_active=True)
        BankEmailSchema.objects.create(bank_name="Inactivo", sender_pattern="i", is_active=False)

    def test_regular_user_sees_only_active(self):
        self.client.force_authenticate(self.user)
        resp = self.client.get("/api/v1/bank-email-schemas/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        names = {row["bank_name"] for row in resp.data["results"]}
        self.assertEqual(names, {"Activo"})

    def test_regular_user_cannot_create(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            "/api/v1/bank-email-schemas/", {"bank_name": "Nuevo", "sender_pattern": "n"}
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_can_create(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.post(
            "/api/v1/bank-email-schemas/", {"bank_name": "Nuevo", "sender_pattern": "n"}
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)


# ---------------------------------------------------------------------------
# Centro de notificaciones: confirmar/rechazar resuelve el "correo por
# revisar" que le llegó a cada miembro del workspace (ver
# `apps.email_import.services.notify_pending_import` y
# `apps.email_import.api._resolve_pending_notification`).
# ---------------------------------------------------------------------------
class EmailImportNotificationTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("alice", "alice@example.com", "pw")
        cls.member = User.objects.create_user("bob", "bob@example.com", "pw")
        cls.ws = make_workspace(cls.owner, "Casa")
        Membership.objects.create(workspace=cls.ws, user=cls.member, role=Membership.ROLE_MEMBER)
        cls.schema = BankEmailSchema.objects.create(
            bank_name="Banco X", sender_pattern="@bancox.com"
        )
        cls.wallet = Wallet.objects.create(
            workspace=cls.ws, name="Tarjeta", purpose=Wallet.PURPOSE_DEBT
        )
        cls.group = Category.objects.create(workspace=cls.ws, name="Casa", type=Category.TYPE_EXPENSE)
        cls.category = Category.objects.create(
            workspace=cls.ws, name="Super", type=Category.TYPE_EXPENSE, parent=cls.group
        )

    def setUp(self):
        self.client.force_authenticate(self.owner)
        self.client.credentials(**{HEADER: str(self.ws.id)})

    def _pending_with_notifications(self):
        from apps.email_import.services import notify_pending_import

        log = EmailImportLog.objects.create(
            workspace=self.ws, bank_schema=self.schema, wallet=self.wallet,
            status=EmailImportLog.STATUS_PENDING, raw_email_subject="Compra aprobada",
            extracted_amount="123.45", extracted_merchant="SUPERMERCADO",
            extracted_date=dt.date(2026, 1, 20),
        )
        notify_pending_import(log)
        return log

    def test_notifies_every_active_member_not_just_the_owner(self):
        from apps.notifications.models import Notification

        log = self._pending_with_notifications()
        kinds = Notification.objects.filter(
            related_object_id=str(log.id), kind=Notification.KIND_EMAIL_IMPORT_PENDING
        )
        self.assertEqual(set(kinds.values_list("user", flat=True)), {self.owner.id, self.member.id})
        self.assertTrue(all(n.status == Notification.STATUS_UNREAD for n in kinds))

    def test_confirm_resolves_it_for_every_member(self):
        from apps.notifications.models import Notification

        log = self._pending_with_notifications()
        resp = self.client.post(
            f"/api/v1/email-import-logs/{log.id}/confirm/", {"category": str(self.category.id)}
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

        kinds = Notification.objects.filter(
            related_object_id=str(log.id), kind=Notification.KIND_EMAIL_IMPORT_PENDING
        )
        self.assertTrue(all(n.status == Notification.STATUS_RESOLVED for n in kinds))

    def test_reject_resolves_it_too(self):
        from apps.notifications.models import Notification

        log = self._pending_with_notifications()
        resp = self.client.post(f"/api/v1/email-import-logs/{log.id}/reject/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

        self.assertTrue(
            Notification.objects.filter(
                related_object_id=str(log.id), kind=Notification.KIND_EMAIL_IMPORT_PENDING
            ).values_list("status", flat=True).distinct().get()
            == Notification.STATUS_RESOLVED
        )


class ConfirmManyTests(EmailImportBase):
    URL = "/api/v1/email-import-logs/"

    def setUp(self):
        super().setUp()
        from apps.transactions.services import set_merchant_rule

        set_merchant_rule(self.ws_a, "Supermercado", self.category_a)

    def review(self, log):
        return self.client.get(f"{self.URL}{log.id}/").data["needs_review"]

    def confirm_many(self, *logs):
        return self.client.post(
            f"{self.URL}confirm-many/",
            {"items": [{"id": str(x.id), "category": str(self.category_a.id)} for x in logs]},
            format="json",
        )

    def test_needs_review_says_why(self):
        self.assertIsNone(self.review(self._pending()))
        self.assertEqual(self.review(self._pending(extracted_amount=None)), "data")
        self.assertEqual(self.review(self._pending(wallet=None)), "wallet")
        self.assertEqual(self.review(self._pending(extracted_merchant="NUEVO")), "category")
        private = Wallet.objects.create(
            workspace=self.ws_a, name="De Bob", visibility="private", owner=self.bob
        )
        hidden = self._pending(wallet=private)
        self.assertEqual(self.client.get(f"{self.URL}{hidden.id}/").status_code, 404)
        Transaction.objects.create(
            wallet=self.account_a, category=self.category_a, amount="123.45", date="2026-01-21"
        )
        self.assertEqual(self.review(self._pending()), "duplicate")

    def test_confirms_the_good_ones_and_skips_the_rest(self):
        good = self._pending()
        twin = self._pending()
        other = self._pending(extracted_amount="10")
        no_wallet = self._pending(extracted_amount="20", wallet=None)
        foreign = self._pending(workspace=self.ws_b, wallet=self.account_b)
        resp = self.confirm_many(good, twin, other, no_wallet, foreign)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual([str(i) for i in resp.data["confirmed"]], [str(good.id), str(other.id)])
        self.assertEqual(len(resp.data["skipped"]), 3)
        self.assertEqual(Transaction.objects.count(), 2)
        good.refresh_from_db()
        self.assertEqual(good.status, EmailImportLog.STATUS_CONFIRMED)
        self.assertEqual(good.resulting_transaction.created_by, self.alice)
        # Repetir el envío no crea nada.
        self.assertEqual(self.confirm_many(good, other).data["confirmed"], [])
        self.assertEqual(Transaction.objects.count(), 2)

    def test_rejects_a_category_from_another_workspace(self):
        foreign = Category.objects.create(workspace=self.ws_b, name="X", type="expense")
        resp = self.client.post(
            f"{self.URL}confirm-many/",
            {"items": [{"id": str(self._pending().id), "category": str(foreign.id)}]},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_confirming_can_create_or_change_the_rule(self):
        cafe = Category.objects.create(
            workspace=self.ws_a, name="Café", type="expense", parent=self.group_a
        )
        log = self._pending(extracted_merchant="SUPERMERCADO 12")
        resp = self.client.post(
            f"{self.URL}{log.id}/confirm/",
            {"category": str(cafe.id), "rule_merchant": "Supermercado"},
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((resp.data["suggested_category_name"], resp.data["suggested_by"]), ("Café", "rule"))

    def test_listing_does_not_reread_the_rules_for_each_email(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for n in range(4):
            self._pending(extracted_amount=n + 1)
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(self.URL)
        self.assertEqual(sum("transactions_merchantrule" in q["sql"] for q in ctx), 1)
