"""
Banco Agrícola -- notificación de compra con tarjeta de crédito:

    Estimado(a) CLIENTE

    Por este medio deseamos informarle que su tarjeta de crédito 1234 ha
    realizado una COMPRA por USD 3.25 en MC DONALDS SALVADOR DE SAN SALVADOR SV.

    Fecha/Hora: 17/12/2026 14:06:09

OJO: el monto no trae decimales fijos ("USD 4", "USD 3.3", "USD 2,000"), y el
comercio puede llevar puntos o asteriscos ("N1CO*WAZZUP DOG"): por eso termina
en "Fecha/Hora" y no en el primer punto.

Del mismo remitente llegan inicios de sesión y transferencias de Banca Móvil;
no se leen, quedan como `failed` si alguien los reenvía.
"""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .base import ParsedEmail, ParseError
from .registry import register

_LINE = re.compile(
    r"tarjeta de crédito\s+(?P<last4>\d{4})\s+ha realizado una COMPRA por\s+"
    r"(?P<currency>[A-Z]{3})\s+(?P<amount>\d[\d,]*(?:\.\d{1,2})?)\s+"
    r"en\s+(?P<merchant>.+?)\.?\s+Fecha/Hora:\s*(?P<date>\d{1,2}/\d{1,2}/\d{4})",
    re.IGNORECASE,
)


@register("banco-agricola")  # slugify("Banco Agrícola")
def parse(subject: str, text: str, sender: str) -> ParsedEmail:
    # Se juntan los espacios porque el correo puede llegar cortado en renglones.
    match = _LINE.search(re.sub(r"\s+", " ", text or ""))
    if not match:
        raise ParseError("el cuerpo no coincide con el formato de compra de Banco Agrícola")

    try:
        amount = Decimal(match["amount"].replace(",", ""))
    except InvalidOperation as exc:
        raise ParseError(f"monto ilegible: {match['amount']!r}") from exc

    try:
        when = datetime.strptime(match["date"], "%d/%m/%Y").date()
    except ValueError as exc:
        raise ParseError(f"fecha ilegible: {match['date']!r}") from exc

    return ParsedEmail(
        amount=amount,
        date=when,
        merchant=match["merchant"].strip(),
        card_last4=match["last4"],
        currency=match["currency"].upper(),
    )
