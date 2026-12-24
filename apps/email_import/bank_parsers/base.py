import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal


class ParseError(Exception):
    """El texto del correo no coincide con el formato esperado del banco."""


@dataclass
class ParsedEmail:
    """Resultado de parsear una notificación bancaria."""

    amount: Decimal
    date: date
    merchant: str = ""
    card_last4: str | None = None
    # Vacía = el correo no la dice: se asume la de la cartera.
    currency: str = ""


def plain_text(text: str) -> str:
    """Quita las marcas de negrita y junta los espacios. Al pasar un correo HTML a
    texto plano, la negrita queda como asteriscos (``compra * por USD * 3.99 *``) y
    corta frases que para quien lee son seguidas. No usar con bancos que mandan
    comercios con asterisco propio (``AMZN*...``), porque también lo quita."""
    return re.sub(r"\s+", " ", (text or "").replace("*", " ")).strip()
