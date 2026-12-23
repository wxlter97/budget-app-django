"""Correos con negrita: al pasar a texto plano llegan con asteriscos en medio de la
frase. Por eso fallaban todos los de SIMAN."""
from decimal import Decimal

from django.test import SimpleTestCase

from apps.email_import.bank_parsers import ParseError, get_parser


class BoldEmailTests(SimpleTestCase):
    def test_siman_with_bold_marks(self):
        text = (
            "Siman.\n\nEstimado(a) CLIENTE DE PRUEBA,\n\nSe le informa que su tarjeta "
            "*CREDISIMAN VISA GOLD 1234* ha realizado una\n* compra * por USD * 1,103.99 * en "
            "* ALMACENES SIMAN GALERIAS SAN\nSALVADOR SV.*\n\nEn caso de que usted no haya "
            "generado esta transacción"
        )
        parsed = get_parser("siman")("Notificación", text, "no-reply@simaninternet.net")
        self.assertEqual(parsed.amount, Decimal("1103.99"))
        self.assertEqual(parsed.merchant, "ALMACENES SIMAN GALERIAS SAN SALVADOR SV")
        self.assertEqual(parsed.card_last4, "1234")
        self.assertEqual(parsed.currency, "USD")

    def test_unrelated_siman_email_still_fails(self):
        with self.assertRaises(ParseError):
            get_parser("siman")("Promo", "*Ofertas* de temporada", "no-reply@simaninternet.net")
