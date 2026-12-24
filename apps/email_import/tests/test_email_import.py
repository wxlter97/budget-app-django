import datetime as dt
from decimal import Decimal

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.email_import.models import BankEmailSchema, EmailImportLog
from apps.email_import.services import auto_register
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
        log.refresh_from_db()
        notify_pending_import(log)
        return log

    def _pushed(self, from_shortcut=False):
        """A quiénes les llega el push de una importación nueva."""
        from unittest.mock import patch

        from apps.email_import.services import notify_pending_import
        from apps.notifications.models import PushDevice

        for user in (self.owner, self.member):
            PushDevice.objects.get_or_create(user=user, token=f"t-{user.id}", platform="web")
        log = EmailImportLog.objects.create(
            workspace=self.ws, bank_schema=None if from_shortcut else self.schema, wallet=self.wallet,
            extracted_amount=Decimal("31.12"), extracted_merchant="ANDA",
            extracted_date=dt.date(2026, 1, 20),
        )
        with patch("apps.notifications.services.send_push") as send:
            with self.captureOnCommitCallbacks() as callbacks:
                notify_pending_import(log)
            send.assert_not_called()  # recién cuando se guardó
            for callback in callbacks:
                callback()
        for call in send.call_args_list:
            self.assertEqual(call.kwargs["body"], "ANDA: 31.12 USD — Casa")
            self.assertEqual(call.kwargs["data"]["log_id"], str(log.id))
        return {device.user_id for call in send.call_args_list for device in call.args[0]}

    def test_pushes_to_every_member(self):
        self.assertEqual(self._pushed(), {self.owner.id, self.member.id})

    def test_push_can_be_turned_off_but_the_notice_stays(self):
        from apps.notifications.models import Notification, NotificationPreference

        NotificationPreference.objects.create(user=self.member, push_imports=False)
        self.assertEqual(self._pushed(), {self.owner.id})
        self.assertTrue(Notification.objects.filter(user=self.member).exists())

    def test_no_push_for_the_shortcut(self):
        self.assertEqual(self._pushed(from_shortcut=True), set())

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

    def _apartment(self, **kw):
        return Wallet.objects.create(workspace=self.ws_a, name="Apartamento", **kw)

    def test_confirms_as_a_transfer_with_every_detail(self):
        apartment = self._apartment()
        log = self._pending(extracted_merchant="ANDA PAGO AUTOMATICO")
        body = {
            "type": "transfer", "to_wallet": str(apartment.id), "category": str(self.category_a.id),
            "tag_names": ["renta"], "counts_toward_budget": True, "rule_merchant": "Anda",
        }
        resp = self.client.post(f"{self.URL}{log.id}/confirm/", body, format="json")
        self.assertEqual(resp.status_code, 200, resp.data)
        log.refresh_from_db()
        txn = log.resulting_transaction
        self.assertEqual(
            (txn.type, txn.wallet, txn.to_wallet, txn.category, txn.source, txn.created_by),
            ("transfer", self.account_a, apartment, self.category_a, "email_import", self.alice),
        )
        self.assertEqual([t.name for t in txn.tags.all()], ["renta"])
        self.assertTrue(txn.counts_toward_budget)

        # La siguiente ya llega lista, y como transferencia.
        nxt = self._pending(extracted_merchant="ANDA PAGO AUTOMATICO", extracted_amount="31.12")
        data = self.client.get(f"{self.URL}{nxt.id}/").data
        self.assertIsNone(data["needs_review"])
        self.assertIsNone(data["suggested_category"])
        self.assertEqual(data["suggested_transfer"], {
            "to_wallet": str(apartment.id), "to_wallet_name": "Apartamento",
            "category": str(self.category_a.id), "category_name": "Super",
        })
        resp = self.client.post(f"{self.URL}{nxt.id}/confirm/", {})
        self.assertEqual(resp.status_code, 200, resp.data)
        nxt.refresh_from_db()
        self.assertEqual(nxt.resulting_transaction.to_wallet, apartment)

    def test_the_rule_can_be_only_for_that_amount_and_wallet(self):
        apartment = self._apartment()
        other_card = Wallet.objects.create(workspace=self.ws_a, name="Otra")

        def pending(amount, wallet=self.account_a):
            return self._pending(extracted_merchant="ANDA", extracted_amount=amount, wallet=wallet)

        def suggests(log):
            return self.client.get(f"{self.URL}{log.id}/").data["suggested_transfer"] is not None

        resp = self.client.post(
            f"{self.URL}{pending('31.12').id}/confirm/",
            {
                "type": "transfer", "to_wallet": str(apartment.id), "rule_merchant": "Anda",
                "rule_same_amount": True, "rule_same_wallet": True,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(suggests(pending("31.12")))
        self.assertFalse(suggests(pending("2.39")))
        self.assertFalse(suggests(pending("31.12", other_card)))

    def test_the_rule_can_be_for_one_card_and_any_merchant(self):
        apartment = self._apartment()

        def pending(merchant, last4):
            return self._pending(
                extracted_merchant=merchant, extracted_last4=last4, wallet=self.account_a
            )

        def confirm(log):
            return self.client.post(
                f"{self.URL}{log.id}/confirm/",
                {
                    "type": "transfer", "to_wallet": str(apartment.id), "rule_merchant": "",
                    "rule_same_card": True, "allow_duplicate": True,
                },
                format="json",
            )

        self.assertEqual(confirm(pending("PUMA", "")).status_code, 400)
        resp = confirm(pending("PUMA", "2222"))
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["extracted_last4"], "2222")

        def suggests(log):
            return self.client.get(f"{self.URL}{log.id}/").data["suggested_transfer"] is not None

        self.assertTrue(suggests(pending("TEXACO", "2222")))
        self.assertFalse(suggests(pending("TEXACO", "1111")))

    def test_the_rule_can_register_the_next_ones_and_be_undone(self):
        apartment = self._apartment()
        resp = self.client.post(
            f"{self.URL}{self._pending(extracted_merchant='ANDA').id}/confirm/",
            {
                "type": "transfer", "to_wallet": str(apartment.id), "rule_merchant": "Anda",
                "rule_auto_confirm": True,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        rule = self.client.get("/api/v1/merchant-rules/").data["results"][0]
        self.assertTrue(rule["auto_confirm"])

        log = self._pending(extracted_merchant="ANDA", extracted_amount=Decimal("7.00"))
        self.assertTrue(auto_register(log))
        url = f"{self.URL}{log.id}/"
        self.assertTrue(self.client.get(url).data["auto_registered"])
        self.assertEqual(self.client.post(f"{url}undo/").data["status"], "pending")
        self.assertEqual(self.client.post(f"{url}undo/").status_code, 400)

        rule_url = f"/api/v1/merchant-rules/{rule['id']}/"
        resp = self.client.patch(rule_url, {"merchant": "Anda pago"}, format="json")
        self.assertTrue(resp.data["auto_confirm"])
        resp = self.client.patch(rule_url, {"auto_confirm": False}, format="json")
        self.assertFalse(resp.data["auto_confirm"])

    def test_a_transfer_needs_another_wallet(self):
        for to_wallet in ({}, {"to_wallet": str(self.account_a.id)}, {"to_wallet": str(self.account_b.id)}):
            log = self._pending()
            resp = self.client.post(
                f"{self.URL}{log.id}/confirm/", {"type": "transfer", **to_wallet}, format="json"
            )
            self.assertEqual(resp.status_code, 400, resp.data)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_confirm_many_registers_transfers(self):
        apartment = self._apartment()
        private = self._apartment(visibility="private", owner=self.bob)

        def send(log, **item):
            return self.client.post(
                f"{self.URL}confirm-many/", {"items": [{"id": str(log.id), **item}]}, format="json"
            )

        log = self._pending()
        self.assertEqual(send(log).status_code, 400)
        self.assertEqual(send(log, to_wallet=str(private.id)).status_code, 400)
        self.assertEqual(send(log, to_wallet=str(self.account_a.id)).data["confirmed"], [])
        resp = send(log, to_wallet=str(apartment.id))
        self.assertEqual(len(resp.data["confirmed"]), 1, resp.data)
        txn = Transaction.objects.get()
        self.assertEqual((txn.type, txn.to_wallet, txn.category), ("transfer", apartment, None))

    def test_listing_does_not_reread_the_rules_for_each_email(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for n in range(4):
            self._pending(extracted_amount=n + 1)
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(self.URL)
        self.assertEqual(sum("transactions_merchantrule" in q["sql"] for q in ctx), 1)
