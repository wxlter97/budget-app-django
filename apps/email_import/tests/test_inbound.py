import datetime as dt
from decimal import Decimal
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Wallet, WalletCard
from apps.accounts.services import wallet_card_spending
from apps.email_import.bank_parsers import ParsedEmail
from apps.email_import.bank_parsers.bac_credomatic import parse as bac_parse
from apps.email_import.bank_parsers.banco_agricola import parse as agricola_parse
from apps.email_import.bank_parsers.banco_cuscatlan import parse as cuscatlan_parse
from apps.email_import.bank_parsers.demo_bank import parse as demo_parse
from apps.email_import.bank_parsers.nu_style import parse as nu_parse
from apps.email_import.bank_parsers.siman import parse as siman_parse
from apps.email_import.models import BankEmailSchema, EmailImportLog
from apps.email_import.services import (
    WorkspaceNotResolved,
    claim_auto_registered,
    ingest_inbound_email,
    resolve_workspace,
    settle_email_with,
    undo_auto_register,
)
from apps.notifications.models import Notification
from apps.transactions.models import Category, Transaction
from apps.transactions.services import set_merchant_rule
from apps.transactions.models import Transaction
from apps.workspaces.models import Membership, Workspace

User = get_user_model()

DEMO_BODY = (
    "Estimado cliente, le informamos: Compra por USD 1,234.56 en STARBUCKS "
    "REFORMA con tarjeta terminada en 4321 el 20/01/2026. Gracias."
)
SECRET = "test-inbound-secret"


class ParserUnitTests(TestCase):
    def test_demo_bank_parser(self):
        parsed = demo_parse("Alerta de compra", DEMO_BODY, "alertas@demobank.com")
        self.assertEqual(parsed.amount, Decimal("1234.56"))
        self.assertEqual(parsed.date, dt.date(2026, 1, 20))
        self.assertEqual(parsed.merchant, "STARBUCKS REFORMA")
        self.assertEqual(parsed.card_last4, "4321")
        self.assertEqual(parsed.currency, "USD")

    def test_demo_bank_parser_raises_on_garbage(self):
        from apps.email_import.bank_parsers import ParseError

        with self.assertRaises(ParseError):
            demo_parse("x", "nada que ver aquí", "x@y.com")

    def test_nu_style_parser(self):
        body = (
            "Realizaste una compra\nValor: $ 89.900,00\nComercio: RAPPI COLOMBIA\n"
            "Tarjeta: ****1234\nFecha: 3 feb 2026"
        )
        parsed = nu_parse("Compra", body, "no-reply@nu.com.co")
        self.assertEqual(parsed.amount, Decimal("89900.00"))
        self.assertEqual(parsed.date, dt.date(2026, 2, 3))
        self.assertEqual(parsed.merchant, "RAPPI COLOMBIA")
        self.assertEqual(parsed.card_last4, "1234")

    def test_banco_cuscatlan_parser_tarjeta_adicional(self):
        body = (
            "Estimado Cliente: WALTER\n \n"
            "Se ha realizado una compra con su tarjeta adicional de Banco CUSCATLAN "
            "XXXXXXXXXX9126 por USD 13.00 en UNO SAN FERNANDO AHUA el día "
            "2026-09-11 16:35. Consultas al 22122000."
        )
        parsed = cuscatlan_parse(
            "Compra con Tarjeta de Credito Adicional", body, "notificaciones@bancocuscatlan.com"
        )
        self.assertEqual(parsed.amount, Decimal("13.00"))
        self.assertEqual(parsed.date, dt.date(2026, 9, 11))
        self.assertEqual(parsed.merchant, "UNO SAN FERNANDO AHUA")
        self.assertEqual(parsed.card_last4, "2222")
        self.assertEqual(parsed.currency, "USD")

    def test_banco_cuscatlan_parser_tarjeta_titular_single_digit_hour(self):
        # La hora puede venir sin cero a la izquierda ("3:49" en vez de
        # "03:49") -- no debe hacer fallar el corte de la fecha.
        body = (
            "Estimado Cliente: WALTER ERNESTO\n \n"
            "Se ha realizado una compra con su tarjeta titular de Banco CUSCATLAN "
            "XXXXXXXXXX8303 por USD 2.39 en ANDA PAGO AUTOMATICO Z el día "
            "2026-09-09 3:49. Consultas al 22122000."
        )
        parsed = cuscatlan_parse(
            "Compra con Tarjeta de Credito Titular", body, "notificaciones@bancocuscatlan.com"
        )
        self.assertEqual(parsed.amount, Decimal("2.39"))
        self.assertEqual(parsed.date, dt.date(2026, 9, 9))
        self.assertEqual(parsed.merchant, "ANDA PAGO AUTOMATICO Z")
        self.assertEqual(parsed.card_last4, "8303")

    def test_banco_cuscatlan_parser_merchant_with_special_chars(self):
        # El comercio puede traer "*" (agregadores tipo PedidosYa) -- no debe
        # cortar el nombre a la mitad.
        body = (
            "Se ha realizado una compra con su tarjeta titular de Banco CUSCATLAN "
            "XXXXXXXXXX8303 por USD 15.07 en PedidosYa*Crepe Lovers el día "
            "2026-09-08 14:46. Consultas al 22122000."
        )
        parsed = cuscatlan_parse("Compra con Tarjeta de Credito Titular", body, "notificaciones@bancocuscatlan.com")
        self.assertEqual(parsed.merchant, "PedidosYa*Crepe Lovers")
        self.assertEqual(parsed.amount, Decimal("15.07"))

    def test_banco_cuscatlan_parser_raises_on_garbage(self):
        from apps.email_import.bank_parsers import ParseError

        with self.assertRaises(ParseError):
            cuscatlan_parse("x", "nada que ver aquí", "notificaciones@bancocuscatlan.com")

    def test_banco_agricola_parser(self):
        body = (
            "\t\n\n*Estimado(a) CLIENTE*\n\nPor este medio deseamos informarle que su tarjeta de\n"
            "crédito 1234 ha realizado una COMPRA por USD {} en {}.\n\n"
            "Fecha/Hora: 17/12/2026 14:06:09\n\nProtéjase contra fraudes electrónicos."
        )
        cases = [
            ("3.25", "3.25", "MC DONALDS SALVADOR DE SAN SALVADOR SV"),
            ("4", "4", "BOMBOM SUC. ESCALON SAN SALVADOR SV"),
            ("3.3", "3.30", "N1CO*WAZZUP DOG SAN SALVADOR SV"),
            ("2,000", "2000", "WOMPI TRADER SA DE C.V. SV"),
        ]
        for written, amount, merchant in cases:
            with self.subTest(written):
                parsed = agricola_parse("x", body.format(written, merchant), "x")
                self.assertEqual(parsed.amount, Decimal(amount))
                self.assertEqual(parsed.date, dt.date(2026, 12, 17))
                self.assertEqual(parsed.merchant, merchant)
                self.assertEqual(parsed.card_last4, "1234")
                self.assertEqual(parsed.currency, "USD")

    def test_banco_agricola_parser_ignores_other_notices(self):
        from apps.email_import.bank_parsers import ParseError

        with self.assertRaises(ParseError):
            agricola_parse("Inicio de sesión", "Hemos detectado un nuevo inicio de sesión", "x")

    def test_bac_credomatic_parser_amex(self):
        body = (
            "Estimado/a: WALTER ERNESTO RAMIREZ CASTILLO\n"
            "Se acaba de realizar una compra con tu tarjeta AMEX terminada en 9655\n"
            "Detalles del movimiento:\n\n"
            "Comercio\nMonto\nDENNYS RAMBLAS SANT\n5.99\n\n"
            "Fecha y hora\n2026/09/04-16:46:17\n\n"
            "Tipo de la compra\nEstado\nTarjeta Presente\nAprobada"
        )
        parsed = bac_parse("Alerta PRF BAC Credomatic", body, "info@baccredomatic.com")
        self.assertEqual(parsed.amount, Decimal("5.99"))
        self.assertEqual(parsed.date, dt.date(2026, 9, 4))
        self.assertEqual(parsed.merchant, "DENNYS RAMBLAS SANT")
        self.assertEqual(parsed.card_last4, "9655")
        self.assertEqual(parsed.currency, "")  # no viene en el correo

    def test_bac_credomatic_parser_visa(self):
        body = (
            "Estimado/a: WALTER ERNESTO RAMIREZ CASTILLO\n"
            "Se acaba de realizar una compra con tu tarjeta VISA terminada en 0585\n"
            "Detalles del movimiento:\n\n"
            "Comercio\nMonto\nSELECTOS SAN LUIS\n63.39\n\n"
            "Fecha y hora\n2026/09/01-18:50:53\n\n"
            "Tipo de la compra\nEstado\nTarjeta Presente\nAprobada"
        )
        parsed = bac_parse("Alerta PRF BAC Credomatic", body, "info@baccredomatic.com")
        self.assertEqual(parsed.amount, Decimal("63.39"))
        self.assertEqual(parsed.date, dt.date(2026, 9, 1))
        self.assertEqual(parsed.merchant, "SELECTOS SAN LUIS")
        self.assertEqual(parsed.card_last4, "0585")

    def test_bac_credomatic_declined_and_long_card_names(self):
        from apps.email_import.bank_parsers import ParseError

        body = (
            "Se acaba de realizar una compra con tu tarjeta VISA PLATINUM terminada en 0585\n"
            "Comercio\nMonto\nSELECTOS\n63.39\n\nFecha y hora\n2026/09/01-18:50:53\n\n"
            "Tipo de la compra\nEstado\nTarjeta Presente\n"
        )
        self.assertEqual(bac_parse("x", body + "Aprobada", "x").card_last4, "0585")
        with self.assertRaises(ParseError):
            bac_parse("x", body + "Rechazada", "x")

    def test_bac_credomatic_parser_html_converted_to_text(self):
        # Con el texto real: encabezados en negrita, y en una línea o en varias.
        body = (
            "Se acaba de realizar una compra con tu tarjeta *VISA* terminada en *0585*\n\n"
            "*Detalles del movimiento:*\n\n*Comercio*\n\n*Monto*\n\nN1CO*SELECTOS II\n\n8.10\n\n"
            "*Fecha y hora*\n\n2026/12/13-18:28:00\n\n*Tipo de la compra*\n\n*Estado*\n\n"
            "Tarjeta Presente\n\nAprobada"
        )
        for text in (body, body.replace("\n\n", " ")):
            parsed = bac_parse("Alerta PRF BAC Credomatic", text, "info@baccredomatic.com")
            self.assertEqual(parsed.amount, Decimal("8.10"))
            self.assertEqual(parsed.date, dt.date(2026, 12, 13))
            self.assertEqual(parsed.merchant, "N1CO*SELECTOS II")
            self.assertEqual(parsed.card_last4, "0585")

    def test_bac_credomatic_parser_sistema_de_alertas(self):
        from apps.email_import.bank_parsers import ParseError

        body = (
            "Sistema de Alertas BAC Credomatic\n\n9655 :\n\nDetalle de Criterios\n"
            "Le informa que se ha realizado la siguiente transacción con su tarjeta 9655\n\n"
            "Detalle de Transacciones\nFecha\tMoneda\tMonto\tComercio\tEstado\n"
            "20/12/26 00:00\tDólar\t0.50\tCOMPASS LAS RAMBLAS\tAprobado\n\n"
            "Para consultas y/o transacciones no reconocidas"
        )
        parsed = bac_parse("x", body, "PRF_Informa@baccredomatic.sv")
        self.assertEqual(parsed.amount, Decimal("0.50"))
        self.assertEqual(parsed.date, dt.date(2026, 12, 20))
        self.assertEqual(parsed.merchant, "COMPASS LAS RAMBLAS")
        self.assertEqual(parsed.card_last4, "9655")
        self.assertEqual(parsed.currency, "USD")
        for other in (body.replace("Aprobado", "Rechazado"), body.replace("Dólar", "Colón")):
            with self.assertRaises(ParseError):
                bac_parse("x", other, "x")

    def test_bac_credomatic_parser_raises_on_garbage(self):
        from apps.email_import.bank_parsers import ParseError

        with self.assertRaises(ParseError):
            bac_parse("x", "nada que ver aquí", "info@baccredomatic.com")

    def test_siman_parser(self):
        body = (
            "Estimado(a) WALTER ERNESTO RAMIREZ CASTILLO,\n"
            "Se le informa que su tarjeta CREDISIMAN VISA GOLD 5818 ha realizado una "
            "compra por USD 3.99 en Almacenes Siman 0000 SV.\n"
            "En caso de que usted no haya generado esta transacción, por favor "
            "comuníquese con nuestro centro de contacto al 2298-3777 o al correo "
            "contacto_credisiman@siman.com"
        )
        parsed = siman_parse(
            "Notificación de Transacción Credisiman VISA", body, "no-reply@simaninternet.net"
        )
        self.assertEqual(parsed.amount, Decimal("3.99"))
        # El correo no trae fecha -- se usa la de hoy (ver docstring del parser).
        self.assertEqual(parsed.date, timezone.localdate())
        self.assertEqual(parsed.merchant, "Almacenes Siman 0000 SV")
        self.assertEqual(parsed.card_last4, "5818")
        self.assertEqual(parsed.currency, "USD")

    def test_siman_parser_raises_on_garbage(self):
        from apps.email_import.bank_parsers import ParseError

        with self.assertRaises(ParseError):
            siman_parse("x", "nada que ver aquí", "no-reply@simaninternet.net")


class IngestServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.ws = Workspace.objects.create(name="A")
        cls.schema = BankEmailSchema.objects.create(
            bank_name="Demo Bank", sender_pattern=r"@demobank\.com"
        )
        cls.account = Wallet.objects.create(
            workspace=cls.ws, name="Tarjeta", purpose=Wallet.PURPOSE_DEBT, card_last4="4321"
        )

    def _to(self):
        return f"import+{self.ws.inbound_token}@inbound.budget.local"

    def test_hand_forwarded_email_uses_the_original_sender(self):
        BankEmailSchema.objects.create(
            bank_name="Banco Cuscatlán", sender_pattern=r"@bancocuscatlan\.com"
        )
        body = (
            "---------- Forwarded message ---------\n"
            "{} Notificaciones Banco Cuscatlán <notificaciones@bancocuscatlan.com>\n"
            "Date: Thu, Dec 24, 2026 at 3:14 AM\nSubject: Compra\nTo: <alguien@gmail.com>\n\n\n"
            "*Estimado Cliente: X*\n\nSe ha realizado una compra con su tarjeta titular de Banco\n"
            "CUSCATLAN XXXXXXXXXX4321 por USD 31.12 en ANDA PAGO\nAUTOMATICO Z el día\n"
            "2026-12-24 3:14. Consultas al 22122000."
        )
        for label in ("From:", "De:", "> *From:*"):
            with self.subTest(label):
                log = ingest_inbound_email(
                    to=self._to(), sender="Alguien <alguien@gmail.com>",
                    subject="Fwd: Compra", text=body.format(label),
                )
                self.assertEqual(log.status, EmailImportLog.STATUS_PENDING, log.error_message)
                self.assertEqual(log.extracted_amount, Decimal("31.12"))
                self.assertEqual(log.extracted_merchant, "ANDA PAGO AUTOMATICO Z")
                self.assertEqual(log.wallet, self.account)

    def test_hand_forwarded_email_from_an_unknown_sender_fails(self):
        log = ingest_inbound_email(
            to=self._to(), sender="alguien@gmail.com", subject="Fwd: x",
            text="From: Otro <otro@ejemplo.com>\n\nHola",
        )
        self.assertEqual(log.status, EmailImportLog.STATUS_FAILED)

    def test_resolve_workspace_by_token(self):
        self.assertEqual(resolve_workspace(self._to()), self.ws)
        self.assertEqual(
            resolve_workspace(["otro@x.com", self._to()]), self.ws
        )

    def test_resolve_workspace_unknown_token(self):
        with self.assertRaises(WorkspaceNotResolved):
            resolve_workspace("import+nope@inbound.budget.local")

    def test_resolve_workspace_ignores_token_case(self):
        # Mailgun (y la mayoría de MTAs) normalizan el destinatario a
        # minúsculas antes de mandarlo al webhook, aunque el token guardado
        # tenga mayúsculas (viene de `secrets.token_urlsafe`). Regresión del
        # bug real donde esto causaba un 404 en producción. Token fijo (en
        # vez del aleatorio de setUpTestData) para no depender de que el
        # random generado tenga alguna mayúscula.
        self.ws.inbound_token = "zkMMj7jMMn9F"
        self.ws.save(update_fields=["inbound_token"])
        lowered = f"import+{self.ws.inbound_token.lower()}@inbound.budget.local"
        self.assertEqual(resolve_workspace(lowered), self.ws)

    def test_successful_ingest_creates_pending_log_and_matches_wallet(self):
        log = ingest_inbound_email(
            to=self._to(), sender="alertas@demobank.com",
            subject="Alerta", text=DEMO_BODY,
        )
        self.assertEqual(log.status, EmailImportLog.STATUS_PENDING)
        self.assertEqual(log.raw_email_body, DEMO_BODY)
        self.assertEqual(log.extracted_amount, Decimal("1234.56"))
        self.assertEqual(log.extracted_merchant, "STARBUCKS REFORMA")
        self.assertEqual(log.extracted_date, dt.date(2026, 1, 20))
        self.assertEqual(log.wallet, self.account)
        self.assertEqual(log.bank_schema, self.schema)

    def _shortcut_expense(self, **extra):
        return Transaction.objects.create(
            wallet=self.account, amount=Decimal("1234.56"), date="2026-01-20",
            type=Transaction.TYPE_EXPENSE, source=Transaction.SOURCE_QUICK_ADD, **extra,
        )

    def _ingest(self):
        return ingest_inbound_email(
            to=self._to(), sender="alertas@demobank.com", subject="Alerta", text=DEMO_BODY,
        )

    def test_email_of_a_purchase_already_registered_by_the_shortcut(self):
        txn = self._shortcut_expense()
        first = self._ingest()
        self.assertEqual(first.status, EmailImportLog.STATUS_CONFIRMED)
        self.assertEqual(first.resulting_transaction, txn)
        # Otro correo igual es otra compra: el gasto del atajo ya saldó el primero.
        self.assertEqual(self._ingest().status, EmailImportLog.STATUS_PENDING)

    def test_email_that_arrives_before_the_shortcut(self):
        log = self._ingest()
        txn = self._shortcut_expense()
        settle_email_with(txn)
        log.refresh_from_db()
        self.assertEqual(log.resulting_transaction, txn)

    def _auto_rule(self, **extra):
        user = User.objects.create_user("ana", "ana@example.com", "pw")
        Membership.objects.create(workspace=self.ws, user=user, role=Membership.ROLE_OWNER)
        home = Wallet.objects.create(workspace=self.ws, name="Apartamento")
        rule = set_merchant_rule(
            self.ws, "Starbucks", None, to_wallet=home, auto_by=user,
            wallet=self.account, card_last4="4321", **extra,
        )
        return user, home, rule

    def test_a_rule_can_register_it_alone(self):
        user, home, rule = self._auto_rule()
        log = self._ingest()
        txn = log.resulting_transaction
        self.assertEqual(log.status, EmailImportLog.STATUS_CONFIRMED)
        self.assertTrue(log.auto_registered)
        self.assertEqual(
            (txn.type, txn.wallet, txn.to_wallet, txn.created_by, txn.amount),
            (Transaction.TYPE_TRANSFER, self.account, home, user, Decimal("1234.56")),
        )
        notice = Notification.objects.get(user=user)
        self.assertEqual(notice.kind, "import_registered")
        self.assertIn("Tarjeta → Apartamento", notice.body)
        # Una segunda igual puede ser la misma: la decide una persona.
        self.assertEqual(self._ingest().status, EmailImportLog.STATUS_PENDING)

    def test_it_is_not_registered_alone_with_any_doubt(self):
        user, home, rule = self._auto_rule()

        def stays_pending():
            log = self._ingest()
            self.assertEqual(log.status, EmailImportLog.STATUS_PENDING)
            self.assertFalse(log.auto_registered)

        Wallet.objects.filter(id=self.account.id).update(currency="EUR")
        stays_pending()
        Wallet.objects.filter(id=self.account.id).update(currency="USD")
        # Con la regla de alguien que ya no está en el presupuesto.
        Membership.objects.filter(user=user).delete()
        stays_pending()
        Membership.objects.create(workspace=self.ws, user=user, role=Membership.ROLE_OWNER)
        # Una más específica que sí pide confirmar.
        exact = set_merchant_rule(
            self.ws, "Starbucks", None, to_wallet=home, amount=Decimal("1234.56")
        )
        stays_pending()
        exact.soft_delete()
        with patch("apps.email_import.services.register_import", side_effect=ValueError):
            stays_pending()
        self.assertFalse(Transaction.objects.exists())

    def test_the_shortcut_takes_what_the_email_registered_first(self):
        self._auto_rule()
        txn = self._ingest().resulting_transaction
        amount = Decimal("1234.56")
        self.assertEqual(claim_auto_registered(wallet=self.account, amount=amount), txn)
        # Sólo una vez: otra compra igual es otra.
        self.assertIsNone(claim_auto_registered(wallet=self.account, amount=amount))

    def test_undo_leaves_it_pending(self):
        user, *_ = self._auto_rule()
        log = self._ingest()
        self.assertTrue(undo_auto_register(log))
        log.refresh_from_db()
        self.assertEqual(log.status, EmailImportLog.STATUS_PENDING)
        self.assertIsNone(log.resulting_transaction)
        self.assertFalse(Transaction.objects.exists())
        self.account.refresh_from_db()
        self.assertEqual(self.account.current_balance, 0)
        self.assertEqual(Notification.objects.get(user=user).status, Notification.STATUS_RESOLVED)
        self.assertFalse(undo_auto_register(log))

    def test_an_unreadable_email_warns_once_a_day_per_bank(self):
        user, *_ = self._auto_rule()
        for _ in range(2):
            ingest_inbound_email(
                to=self._to(), sender="alertas@demobank.com", subject="Compra", text="otro formato"
            )
        notice = Notification.objects.get(user=user, kind="import_failed")
        self.assertIn("Demo Bank: «Compra»", notice.body)
        ingest_inbound_email(to=self._to(), sender="x@otro.com", subject="y", text="z")
        self.assertEqual(Notification.objects.filter(user=user, kind="import_failed").count(), 2)

    def test_spending_by_card(self):
        self._auto_rule()
        WalletCard.objects.create(wallet=self.account, last4="2222", label="Adicional")
        self._ingest()
        Transaction.objects.create(
            wallet=self.account, amount=Decimal("5"), date="2026-01-21",
            type=Transaction.TYPE_EXPENSE,
        )
        Transaction.objects.create(
            wallet=self.account, amount=Decimal("9"), date="2026-01-21",
            type=Transaction.TYPE_INCOME,
        )
        spent = wallet_card_spending(self.account, dt.date(2026, 1, 1), dt.date(2026, 1, 31))
        self.assertEqual(
            [(c["last4"], c["label"], c["total"]) for c in spent["cards"]],
            [("4321", "", Decimal("1234.56")), ("2222", "Adicional", Decimal("0"))],
        )
        self.assertEqual(spent["unknown"], {"total": Decimal("5"), "count": 1})

    def test_email_in_another_currency_keeps_it(self):
        Wallet.objects.filter(id=self.account.id).update(currency="EUR")
        log = self._ingest()
        self.assertTrue(log.is_other_currency)
        self.assertEqual(log.extracted_currency, "USD")

    def test_unknown_sender_creates_failed_log(self):
        log = ingest_inbound_email(
            to=self._to(), sender="spam@random.com", subject="x", text="y"
        )
        self.assertEqual(log.status, EmailImportLog.STATUS_FAILED)
        self.assertIn("no reconocido", log.error_message)

    def test_no_parser_creates_failed_log(self):
        BankEmailSchema.objects.create(
            bank_name="Banco Sin Parser", sender_pattern=r"@sinparser\.com"
        )
        log = ingest_inbound_email(
            to=self._to(), sender="a@sinparser.com", subject="x", text="y"
        )
        self.assertEqual(log.status, EmailImportLog.STATUS_FAILED)
        self.assertIn("Sin parser", log.error_message)

    def test_parse_failure_creates_failed_log(self):
        log = ingest_inbound_email(
            to=self._to(), sender="alertas@demobank.com",
            subject="x", text="cuerpo que no matchea",
        )
        self.assertEqual(log.status, EmailImportLog.STATUS_FAILED)
        self.assertEqual(EmailImportLog.objects.filter(workspace=self.ws).count(), 1)


class GmailForwardingAutoConfirmTests(TestCase):
    """
    Gmail exige click en un link de confirmación que llega a la MISMA
    dirección que se está agregando como reenvío (nuestro webhook) -- nadie
    "lee" esa casilla, así que sin este auto-clic ningún usuario de Gmail
    podría activar el reenvío automático nativo.
    """

    @classmethod
    def setUpTestData(cls):
        cls.ws = Workspace.objects.create(name="A")

    def _to(self):
        return f"import+{self.ws.inbound_token}@inbound.budget.local"

    GMAIL_BODY = (
        "Alguien solicitó reenviar el correo de tu-usuario@gmail.com a esta "
        "dirección. Si querés recibirlo, confirmá acá:\n"
        "https://mail-settings.google.com/mail/vf-abc123XYZ\n"
        "Si no reconocés esta solicitud, ignorá este mensaje."
    )

    @patch("apps.email_import.services.requests.get")
    def test_follows_the_confirmation_link_and_marks_auto_handled(self, mock_get):
        log = ingest_inbound_email(
            to=self._to(), sender="Gmail Team <forwarding-noreply@google.com>",
            subject="Gmail Forwarding Confirmation", text=self.GMAIL_BODY,
        )
        mock_get.assert_called_once_with(
            "https://mail-settings.google.com/mail/vf-abc123XYZ", timeout=10
        )
        self.assertEqual(log.status, EmailImportLog.STATUS_AUTO_HANDLED)

    @patch("apps.email_import.services.requests.get", side_effect=requests.RequestException("boom"))
    def test_request_failure_falls_back_to_failed_log(self, mock_get):
        log = ingest_inbound_email(
            to=self._to(), sender="forwarding-noreply@google.com",
            subject="Gmail Forwarding Confirmation", text=self.GMAIL_BODY,
        )
        self.assertEqual(log.status, EmailImportLog.STATUS_FAILED)

    @patch("apps.email_import.services.requests.get")
    def test_no_recognizable_link_falls_back_to_failed_log_without_any_request(self, mock_get):
        log = ingest_inbound_email(
            to=self._to(), sender="forwarding-noreply@google.com",
            subject="Gmail Forwarding Confirmation", text="sin ningún link acá",
        )
        mock_get.assert_not_called()
        self.assertEqual(log.status, EmailImportLog.STATUS_FAILED)

    @patch("apps.email_import.services.requests.get")
    def test_ignores_links_to_other_hosts(self, mock_get):
        # Un link que no sea de google.com (p. ej. inyectado en el cuerpo) no
        # se sigue -- no hay forma de que sea el link real de confirmación.
        log = ingest_inbound_email(
            to=self._to(), sender="forwarding-noreply@google.com",
            subject="x", text="confirmá acá: https://evil.example.com/steal",
        )
        mock_get.assert_not_called()
        self.assertEqual(log.status, EmailImportLog.STATUS_FAILED)


class BankAutoDetectFallbackTests(TestCase):
    """Capa 4: si el card_last4 del correo no matchea ninguna cartera (o el
    banco no lo manda), se cae a la cartera marcada con ese `bank_schema` --
    solo si hay exactamente una candidata, para no adivinar mal."""

    @classmethod
    def setUpTestData(cls):
        cls.ws = Workspace.objects.create(name="A")
        cls.schema = BankEmailSchema.objects.create(
            bank_name="Demo Bank", sender_pattern=r"@demobank\.com"
        )

    def _to(self):
        return f"import+{self.ws.inbound_token}@inbound.budget.local"

    def test_falls_back_to_the_only_wallet_with_that_bank(self):
        wallet = Wallet.objects.create(
            workspace=self.ws, name="Tarjeta Demo", purpose=Wallet.PURPOSE_DEBT,
            bank_schema=self.schema,  # sin card_last4 -- no matchea por dígitos
        )
        log = ingest_inbound_email(
            to=self._to(), sender="alertas@demobank.com",
            subject="Alerta", text=DEMO_BODY,
        )
        self.assertEqual(log.wallet, wallet)

    def test_no_fallback_when_more_than_one_wallet_shares_the_bank(self):
        Wallet.objects.create(
            workspace=self.ws, name="Tarjeta 1", purpose=Wallet.PURPOSE_DEBT,
            bank_schema=self.schema,
        )
        Wallet.objects.create(
            workspace=self.ws, name="Tarjeta 2", purpose=Wallet.PURPOSE_DEBT,
            bank_schema=self.schema,
        )
        log = ingest_inbound_email(
            to=self._to(), sender="alertas@demobank.com",
            subject="Alerta", text=DEMO_BODY,
        )
        self.assertIsNone(log.wallet)

    def test_card_last4_match_wins_over_bank_fallback(self):
        exact = Wallet.objects.create(
            workspace=self.ws, name="La correcta", purpose=Wallet.PURPOSE_DEBT,
            card_last4="4321", bank_schema=self.schema,
        )
        Wallet.objects.create(
            workspace=self.ws, name="Otra del mismo banco", purpose=Wallet.PURPOSE_DEBT,
            bank_schema=self.schema,
        )
        log = ingest_inbound_email(
            to=self._to(), sender="alertas@demobank.com",
            subject="Alerta", text=DEMO_BODY,
        )
        self.assertEqual(log.wallet, exact)

    def test_matches_wallet_by_extra_card_not_just_card_last4(self):
        # Titular + adicional de la MISMA cuenta: el correo de la adicional
        # (4321) debe caer en la wallet cuyo card_last4 principal es OTRO
        # número, porque 4321 está registrado como tarjeta adicional.
        from apps.accounts.models import WalletCard

        wallet = Wallet.objects.create(
            workspace=self.ws, name="Tarjeta (titular 9999)", purpose=Wallet.PURPOSE_DEBT,
            card_last4="9999",
        )
        WalletCard.objects.create(wallet=wallet, last4="4321", label="Adicional")
        Wallet.objects.create(
            workspace=self.ws, name="Otra sin relación", purpose=Wallet.PURPOSE_DEBT,
            card_last4="0000",
        )

        log = ingest_inbound_email(
            to=self._to(), sender="alertas@demobank.com",
            subject="Alerta", text=DEMO_BODY,
        )
        self.assertEqual(log.wallet, wallet)


@override_settings(INBOUND_WEBHOOK_SECRET=SECRET)
class InboundWebhookTests(APITestCase):
    URL = "/api/v1/email-import/inbound/"

    @classmethod
    def setUpTestData(cls):
        cls.ws = Workspace.objects.create(name="A")
        BankEmailSchema.objects.create(
            bank_name="Demo Bank", sender_pattern=r"@demobank\.com"
        )

    def _to(self):
        return f"import+{self.ws.inbound_token}@inbound.budget.local"

    def test_rejects_without_secret(self):
        resp = self.client.post(self.URL, {"to": self._to(), "from": "a@demobank.com"})
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_rejects_wrong_secret(self):
        resp = self.client.post(
            self.URL, {"to": self._to(), "from": "a@demobank.com"},
            HTTP_X_INBOUND_SECRET="nope",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_unknown_workspace_token_is_404(self):
        resp = self.client.post(
            self.URL,
            {"to": "import+bogus@inbound.budget.local", "from": "a@demobank.com"},
            HTTP_X_INBOUND_SECRET=SECRET,
        )
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_valid_webhook_creates_pending_log(self):
        resp = self.client.post(
            self.URL,
            {
                "to": self._to(),
                "from": "alertas@demobank.com",
                "subject": "Alerta de compra",
                "text": DEMO_BODY,
            },
            HTTP_X_INBOUND_SECRET=SECRET,
        )
        self.assertEqual(resp.status_code, 202, resp.data)
        self.assertEqual(resp.data["status"], "pending")
        log = EmailImportLog.objects.get(id=resp.data["log_id"])
        self.assertEqual(log.workspace, self.ws)
        self.assertEqual(log.extracted_amount, Decimal("1234.56"))

    def test_mailgun_field_names_are_accepted(self):
        resp = self.client.post(
            self.URL,
            {
                "recipient": self._to(),
                "sender": "alertas@demobank.com",
                "subject": "x",
                "body-plain": DEMO_BODY,
            },
            HTTP_X_INBOUND_SECRET=SECRET,
        )
        self.assertEqual(resp.status_code, 202, resp.data)
        self.assertEqual(resp.data["status"], "pending")

    def test_end_to_end_ingest_then_confirm(self):
        # 1. entra el correo
        resp = self.client.post(
            self.URL,
            {"to": self._to(), "from": "alertas@demobank.com", "text": DEMO_BODY},
            HTTP_X_INBOUND_SECRET=SECRET,
        )
        log_id = resp.data["log_id"]

        # 2. un miembro confirma el log -> se crea la Transaction
        user = User.objects.create_user("alice", "a@example.com", "pw")
        Membership.objects.create(workspace=self.ws, user=user, role=Membership.ROLE_OWNER)
        account = Wallet.objects.create(
            workspace=self.ws, name="Tarjeta", purpose=Wallet.PURPOSE_DEBT
        )
        category = Category.objects.create(
            workspace=self.ws, name="Café", type=Category.TYPE_EXPENSE
        )
        self.client.force_authenticate(user)
        self.client.credentials(HTTP_X_WORKSPACE_ID=str(self.ws.id))
        confirm = self.client.post(
            f"/api/v1/email-import-logs/{log_id}/confirm/",
            {"wallet": str(account.id), "category": str(category.id)},
        )
        self.assertEqual(confirm.status_code, status.HTTP_200_OK, confirm.data)
        txn = EmailImportLog.objects.get(id=log_id).resulting_transaction
        self.assertEqual(txn.source, Transaction.SOURCE_EMAIL_IMPORT)
        self.assertEqual(txn.amount, Decimal("1234.56"))


class WorkspaceInboundTokenTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "a@example.com", "pw")
        self.member = User.objects.create_user("bob", "b@example.com", "pw")

    def test_workspace_create_exposes_inbound_address(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post("/api/v1/workspaces/", {"name": "Casa"})
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(resp.data["inbound_token"])
        self.assertIn(resp.data["inbound_token"], resp.data["inbound_email"])

    def test_rotate_token_owner_only(self):
        self.client.force_authenticate(self.user)
        ws_id = self.client.post("/api/v1/workspaces/", {"name": "Casa"}).data["id"]
        original = Workspace.objects.get(id=ws_id).inbound_token

        Membership.objects.create(
            workspace_id=ws_id, user=self.member, role=Membership.ROLE_MEMBER
        )

        # el member no puede
        self.client.force_authenticate(self.member)
        forbidden = self.client.post(f"/api/v1/workspaces/{ws_id}/rotate-inbound-token/")
        self.assertEqual(forbidden.status_code, status.HTTP_403_FORBIDDEN)

        # el owner sí
        self.client.force_authenticate(self.user)
        ok = self.client.post(f"/api/v1/workspaces/{ws_id}/rotate-inbound-token/")
        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        self.assertNotEqual(ok.data["inbound_token"], original)
