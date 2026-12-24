"""
BAC Credomatic (Banco de América Central) -- alerta de compra. El cuerpo es
una tabla HTML; lo de abajo es el texto plano tal como queda extraído
(encabezados de columna en su propia línea, después los valores en el mismo
orden):

    Estimado/a: WALTER ERNESTO RAMIREZ CASTILLO
    Se acaba de realizar una compra con tu tarjeta AMEX terminada en 9655
    Detalles del movimiento:

    Comercio
    Monto
    DENNYS RAMBLAS SANT
    5.99

    Fecha y hora
    2026/09/04-16:46:17

    Tipo de la compra
    Estado
    Tarjeta Presente
    Aprobada

No trae moneda explícita (el pie dice "válido únicamente para... El
Salvador") -- se asume la de la cartera.

El proveedor de correo pasa la tabla HTML a texto a su manera: los
encabezados en negrita pueden quedar entre asteriscos y todo en una línea o
en varias. Por eso se compara sobre el texto con los espacios juntados.

Hay un segundo aviso, "Sistema de Alertas", desde PRF_Informa@baccredomatic.sv,
para cargos chicos que se cobran al día siguiente (estacionamientos). No se
repiten en el otro:

    Le informa que se ha realizado la siguiente transacción con su tarjeta 9655
    Fecha  Moneda  Monto  Comercio  Estado
    20/12/26 00:00  Dólar  0.50  COMPASS LAS RAMBLAS  Aprobado
"""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .base import ParsedEmail, ParseError
from .registry import register

_LAST4 = re.compile(r"tarjeta\s+.{1,40}?\s+terminada en\s+(?P<last4>\d{4})", re.IGNORECASE)
_PURCHASE = re.compile(
    r"Comercio\s+Monto\s+(?P<merchant>.+?)\s+(?P<amount>[\d,]+\.\d{2})\s+"
    r"Fecha y hora\s+(?P<date>\d{4}/\d{2}/\d{2})-\d{2}:\d{2}:\d{2}",
    re.IGNORECASE,
)
_ALERT = re.compile(
    r"con su tarjeta\s+(?P<last4>\d{4})\b.*?"
    r"(?P<date>\d{2}/\d{2}/\d{2})\s+\d{2}:\d{2}\s+(?P<currency>\S+)\s+"
    r"(?P<amount>[\d,]+\.\d{2})\s+(?P<merchant>.+?)\s+Aprobad[oa]\b",
    re.IGNORECASE,
)
_DECLINED = re.compile(r"\bEstado\b.*?\b(?:Rechazad|Denegad|Declinad)[oa]\b", re.IGNORECASE)


def _flatten(text):
    """Junta los espacios y quita las marcas de negrita, pero no el asterisco que es
    parte del comercio (``N1CO*WAZZUP``)."""
    text = re.sub(r"(?<!\S)\*+|\*+(?!\S)", " ", text or "")
    return re.sub(r"\s+", " ", text)


def _amount(raw):
    try:
        return Decimal(raw.replace(",", ""))
    except InvalidOperation as exc:
        raise ParseError(f"monto ilegible: {raw!r}") from exc


def _date(raw, fmt):
    try:
        return datetime.strptime(raw, fmt).date()
    except ValueError as exc:
        raise ParseError(f"fecha ilegible: {raw!r}") from exc


@register("banco-de-america-central")  # slugify("Banco de América Central")
def parse(subject: str, text: str, sender: str) -> ParsedEmail:
    text = _flatten(text)
    if _DECLINED.search(text):
        raise ParseError("la compra no fue aprobada")

    if match := _PURCHASE.search(text):
        last4 = _LAST4.search(text)
        return ParsedEmail(
            amount=_amount(match["amount"]),
            date=_date(match["date"], "%Y/%m/%d"),
            merchant=match["merchant"].strip(),
            card_last4=last4["last4"] if last4 else None,
        )

    if match := _ALERT.search(text):
        # Sólo se vieron en dólares; otra moneda se revisa a mano antes que adivinarla.
        if match["currency"].lower() not in ("dólar", "dolar", "dólares", "dolares"):
            raise ParseError(f"moneda no reconocida: {match['currency']!r}")
        return ParsedEmail(
            amount=_amount(match["amount"]),
            date=_date(match["date"], "%d/%m/%y"),
            merchant=match["merchant"].strip(),
            card_last4=match["last4"],
            currency="USD",
        )

    raise ParseError("el cuerpo no coincide con el formato de alerta de BAC Credomatic")
