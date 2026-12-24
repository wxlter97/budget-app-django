import uuid
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet
from apps.common.models import ModuleFlag
from apps.email_import.models import BankEmailSchema, EmailImportLog
from apps.notifications.models import Notification
from apps.quickadd.models import PersonalAccessToken
from apps.quickadd.parsing import parse_amount, parse_currency, parse_notification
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

    def test_a_rule_can_register_it_as_a_transfer(self):
        home = Wallet.objects.create(workspace=self.workspace, name="Apartamento")
        MerchantRule.objects.create(workspace=self.workspace, merchant="Anda", to_wallet=home)
        self._auth(self._issue_token())
        resp = self.client.post(self.QUICK_ADD_URL, {"amount": "2.39", "merchant": "ANDA PAGO"})
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual((resp.data["category"], resp.data["options"]), ("Apartamento", []))
        txn = Transaction.objects.get()
        self.assertEqual((txn.type, txn.to_wallet, txn.category_guessed), ("transfer", home, False))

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


class QuickAddNeverLosesTests(QuickAddBaseTestCase):
    """Todo pago termina registrado o pendiente, y reenviarlo no lo duplica."""

    IMPORTS_URL = "/api/v1/email-import-logs/"

    def setUp(self):
        super().setUp()
        MerchantRule.objects.create(
            workspace=self.workspace, merchant="Cafe", category=self.restaurants
        )
        self._auth(self._issue_token())

    def _add(self, **body):
        return self.client.post(self.QUICK_ADD_URL, {"amount": "$1.50", "merchant": "Cafe", **body})

    def test_the_email_registered_it_first(self):
        schema = BankEmailSchema.objects.create(bank_name="Banco X", sender_pattern="x")
        txn = Transaction.objects.create(
            type="expense", wallet=self.wallet, amount="1.50", date=timezone.localdate(),
            source=Transaction.SOURCE_EMAIL_IMPORT, category=self.restaurants,
        )
        EmailImportLog.objects.create(
            workspace=self.workspace, wallet=self.wallet, bank_schema=schema, status="confirmed",
            extracted_amount="1.50", auto_registered=True, resulting_transaction=txn,
        )
        resp = self._add()
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(Transaction.objects.count(), 1)
        # Otro café igual ya no es ése.
        self.assertEqual(self._add().data["reason"], "duplicate")

    def _as_user(self):
        self.client.credentials()
        self.client.force_authenticate(self.user)
        return {"HTTP_X_WORKSPACE_ID": str(self.workspace.id)}

    def test_a_repeated_purchase_is_left_pending_and_can_be_confirmed(self):
        self.assertEqual(self._add(client_id=str(uuid.uuid4())).status_code, 201)
        resp = self._add(client_id=str(uuid.uuid4()))
        self.assertEqual((resp.status_code, resp.data["reason"]), (202, "duplicate"))
        # Una tercera igual también cuenta: no se confunde con la que ya está pendiente.
        self._add(client_id=str(uuid.uuid4()))
        self.assertEqual(EmailImportLog.objects.count(), 2)

        headers = self._as_user()
        url = f"{self.IMPORTS_URL}{resp.data['import_id']}/"
        self.assertEqual(self.client.get(url, **headers).data["needs_review"], "duplicate")
        self.assertEqual(self.client.post(f"{url}confirm/", {}, **headers).status_code, 409)
        confirmed = self.client.post(f"{url}confirm/", {"allow_duplicate": True}, **headers)
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(
            Transaction.objects.filter(source=Transaction.SOURCE_QUICK_ADD).count(), 2
        )

    def test_resending_the_same_purchase_does_not_repeat_it(self):
        for merchant, model in (("Cafe", Transaction), ("Nuevo", EmailImportLog)):
            key = str(uuid.uuid4())
            first = self._add(merchant=merchant, amount="7", client_id=key)
            again = self._add(merchant=merchant, amount="7", client_id=key)
            self.assertLess(again.status_code, 300, again.data)
            field = "transaction_id" if model is Transaction else "import_id"
            self.assertEqual(str(first.data[field]), key)
            self.assertEqual(str(again.data[field]), key)
            self.assertEqual(model.objects.count(), 1)
            model.objects.get().soft_delete()
            self.assertLess(self._add(merchant=merchant, client_id=key).status_code, 300)
            self.assertFalse(model.objects.exists())

    def test_client_id_of_another_workspace_is_rejected(self):
        other = Wallet.objects.create(
            workspace=Workspace.objects.create(name="Otro"), name="Ajena",
            purpose=Wallet.PURPOSE_SPENDING,
        )
        txn = Transaction.objects.create(
            wallet=other, amount=1, date="2026-01-01", type=Transaction.TYPE_TRANSFER,
        )
        self.assertEqual(self._add(client_id=str(txn.id)).status_code, 400)

    def test_other_currency_needs_the_amount(self):
        resp = self._add(amount="€12.00")
        self.assertEqual((resp.status_code, resp.data["reason"]), (202, "currency"))
        headers = self._as_user()
        url = f"{self.IMPORTS_URL}{resp.data['import_id']}/"
        log = self.client.get(url, **headers).data
        self.assertEqual((log["needs_review"], log["extracted_currency"]), ("currency", "EUR"))
        many = self.client.post(
            f"{self.IMPORTS_URL}confirm-many/",
            {"items": [{"id": log["id"], "category": str(self.restaurants.id)}]},
            format="json", **headers,
        )
        self.assertEqual(many.data["confirmed"], [])
        self.assertEqual(self.client.post(f"{url}confirm/", {}, **headers).status_code, 400)
        resp = self.client.post(f"{url}confirm/", {"amount": "13.10"}, **headers)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(Transaction.objects.get().amount, Decimal("13.10"))

    def test_pending_can_be_confirmed_with_the_email_import_off(self):
        ModuleFlag.objects.update_or_create(key="email_import", defaults={"is_enabled": False})
        pending = self._add(merchant="Nuevo")
        headers = self._as_user()
        url = f"{self.IMPORTS_URL}{pending.data['import_id']}/confirm/"
        resp = self.client.post(url, {"category": str(self.restaurants.id)}, **headers)
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_marks_a_category_guessed_with_little_history(self):
        self.assertFalse(self._add().data["category_guessed"])
        Transaction.objects.create(
            wallet=self.wallet, category=self.restaurants, amount=9,
            description="Libreria", date="2026-01-01", type=Transaction.TYPE_EXPENSE,
        )
        resp = self._add(merchant="Libreria", amount="3")
        self.assertTrue(resp.data["category_guessed"])
        url = f"/api/v1/transactions/{resp.data['transaction_id']}/"
        headers = self._as_user()
        listed = self.client.get("/api/v1/transactions/?category_guessed=true", **headers)
        self.assertEqual(listed.data["count"], 1)
        self.client.patch(url, {"description": "Otra"}, **headers)
        self.assertTrue(self.client.get(url, **headers).data["category_guessed"])
        self.client.patch(url, {"category": str(self.restaurants.id)}, **headers)
        self.assertFalse(self.client.get(url, **headers).data["category_guessed"])


class TransactionClientIdTests(QuickAddBaseTestCase):
    URL = "/api/v1/transactions/"

    def test_resending_returns_the_existing_one(self):
        self.client.force_authenticate(self.user)
        headers = {"HTTP_X_WORKSPACE_ID": str(self.workspace.id)}
        body = {
            "client_id": str(uuid.uuid4()), "type": "expense", "wallet": str(self.wallet.id),
            "category": str(self.restaurants.id), "amount": "5", "date": "2026-12-01",
        }
        self.assertEqual(self.client.post(self.URL, body, **headers).status_code, 201)
        again = self.client.post(self.URL, body, **headers)
        self.assertEqual((again.status_code, again.data["id"]), (200, body["client_id"]))
        self.assertEqual(Transaction.objects.count(), 1)
        Transaction.objects.get().soft_delete()
        self.assertTrue(self.client.post(self.URL, body, **headers).data["is_deleted"])

        stranger = User.objects.create_user("eve", "e@example.com", "pw")
        other = Workspace.objects.create(name="Otro")
        Membership.objects.create(workspace=other, user=stranger, role=Membership.ROLE_OWNER)
        Transaction.all_objects.update(is_deleted=False)
        self.client.force_authenticate(stranger)
        resp = self.client.post(self.URL, body, HTTP_X_WORKSPACE_ID=str(other.id))
        self.assertEqual(resp.status_code, 400)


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

    def test_currencies(self):
        for text, expected in {
            "$12.50": "", "12.50": "", "€12": "EUR", "US$5": "USD", "MX$100.00": "MXN",
            "GTQ 50": "GTQ", "50.00 usd": "USD", "Q50.00": "GTQ", "L 50": "HNL",
            "C$50": "NIO", "CA$5": "CAD",
        }.items():
            self.assertEqual(parse_currency(text), expected, text)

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


class QuickAddCategoryTests(QuickAddBaseTestCase):
    """Elegir la categoría desde el aviso del iPhone."""

    def setUp(self):
        super().setUp()
        self.transport = Category.objects.create(
            workspace=self.workspace, name="Transporte", type=Category.TYPE_EXPENSE,
            parent=self.groceries,
        )
        for category, times in ((self.restaurants, 3), (self.transport, 2)):
            for n in range(times):
                Transaction.objects.create(
                    wallet=self.wallet, category=category, amount=Decimal(100 + n),
                    date=timezone.localdate(), description="viejo",
                )
        self._auth(self._issue_token())

    def _choose(self, pk, category):
        return self.client.post(f"{self.QUICK_ADD_URL}{pk}/category/", {"category": str(category.id)})

    def _add(self, **extra):
        return self.client.post(self.QUICK_ADD_URL, {"amount": "8.40", "merchant": "Uber", **extra})

    def test_offers_the_other_most_used_categories(self):
        resp = self._add(category=str(self.restaurants.id))
        self.assertEqual([o["name"] for o in resp.data["options"]], ["Transporte"])

    def test_changes_the_category(self):
        txn_id = self._add(category=str(self.restaurants.id)).data["transaction_id"]
        Transaction.objects.filter(id=txn_id).update(category_guessed=True)
        resp = self._choose(txn_id, self.transport)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["category"], "Transporte")
        txn = Transaction.objects.get(id=txn_id)
        self.assertEqual(txn.category, self.transport)
        self.assertFalse(txn.category_guessed)

    def test_choosing_registers_a_pending_one_only_once(self):
        resp = self._add()
        self.assertEqual(resp.status_code, 202, resp.data)
        self.assertEqual([o["name"] for o in resp.data["options"]], ["Restaurantes", "Transporte"])
        for category in (self.transport, self.restaurants):  # se arrepiente
            self.assertEqual(self._choose(resp.data["import_id"], category).status_code, 200)
        txn = Transaction.objects.get(description="Uber")
        self.assertEqual((txn.category, txn.source), (self.restaurants, Transaction.SOURCE_QUICK_ADD))
        self.assertFalse(Notification.objects.exclude(status=Notification.STATUS_RESOLVED).exists())

    def test_a_repeated_one_stays_pending(self):
        import_id = self._add().data["import_id"]
        Transaction.objects.create(
            wallet=self.wallet, category=self.transport, amount=Decimal("8.40"),
            date=timezone.localdate(), description="Uber",
        )
        resp = self._choose(import_id, self.transport)
        self.assertEqual((resp.status_code, resp.data["reason"]), (202, "duplicate"))
        self.assertEqual(resp.data["options"], [])

    def test_only_reaches_what_the_shortcut_added_to_its_wallet(self):
        manual = Transaction.objects.filter(source=Transaction.SOURCE_MANUAL).first()
        self.assertEqual(self._choose(manual.id, self.transport).status_code, 404)

        other = Wallet.objects.create(workspace=self.workspace, name="Otra")
        txn = Transaction.objects.create(
            wallet=other, category=self.restaurants, amount=Decimal("1"),
            date=timezone.localdate(), source=Transaction.SOURCE_QUICK_ADD,
        )
        self.assertEqual(self._choose(txn.id, self.transport).status_code, 404)

    def test_rejects_a_category_from_another_budget_or_type(self):
        txn_id = self._add(category=str(self.restaurants.id)).data["transaction_id"]
        elsewhere = Workspace.objects.create(name="Otro")
        group = Category.objects.create(workspace=elsewhere, name="G", type="expense")
        foreign = Category.objects.create(workspace=elsewhere, name="X", type="expense", parent=group)
        income_group = Category.objects.create(workspace=self.workspace, name="I", type="income")
        income = Category.objects.create(
            workspace=self.workspace, name="Sueldo", type="income", parent=income_group
        )
        for category in (foreign, income, self.groceries):
            self.assertEqual(self._choose(txn_id, category).status_code, 400)
