"""Lee montos y comercios como los manda el iPhone: el disparador «Wallet» da el
monto con símbolo («$12.50») y el de «Notificación» sólo el texto que escribió el
banco («Compra por USD 1,250.00 en SUPER SELECTOS»)."""
import re
from decimal import Decimal, InvalidOperation

_NUMBER = r"\d[\d.,]*"
_CURRENCY = r"(?:US\$|USD|EUR|GTQ|HNL|CRC|MXN|[$€₡£])"
_MONEY = re.compile(
    rf"{_CURRENCY}\s*({_NUMBER})|({_NUMBER})\s*(?:USD|EUR|GTQ|HNL|CRC|MXN|€|d[oó]lares)", re.I
)
# «en COMERCIO» / «at COMERCIO», hasta un conector, un signo o el final. «el», «la» y
# «con» sólo cortan si sigue algo que no es un nombre: hay un «CAFE EL VOLCAN».
_NOT_A_NAME = r"(?:(?:el|la|tu|su|your|the)\s+)?(?:tarjeta|cuenta|app|card|account)\b"
_MERCHANT = re.compile(
    rf"\b(?:en|at|comercio:?)\s+(?!{_NOT_A_NAME}|l[ií]nea\b)([^\n,;]+?)"
    rf"(?=\s+(?:(?:por|for|monto(?:\s+de)?:?)\s+(?:{_CURRENCY}|\d)|(?:el|on)\s+(?:d[ií]a\s+)?\d|a\s+las\s+\d"
    rf"|(?:con|with|desde|from)\s+{_NOT_A_NAME})|\.\s|\.?$|[\n,;])",
    re.I | re.M,
)


# «$» no dice cuál: es la moneda de la cartera.
_SYMBOLS = {"€": "EUR", "£": "GBP", "₡": "CRC", "US$": "USD", "MX$": "MXN", "CA$": "CAD"}
# De una letra: sólo pegados al número («Q50.00»), para no confundirlos con texto.
_LETTERS = {"Q": "GTQ", "L": "HNL", "C$": "NIO", "R$": "BRL"}
_LETTER = re.compile(r"(?<![A-Z])(Q|L|C\$|R\$)\.?\s*\d")
_ISO = re.compile(r"(?<![A-Z])[A-Z]{3}(?![A-Z])")


def parse_currency(value):
    """La moneda que dice un monto («€12», «MX$100», «GTQ 50»), o ``""`` si no lo dice."""
    text = (value or "").upper()
    for symbol, code in _SYMBOLS.items():
        if symbol in text:
            return code
    letter = _LETTER.search(text)
    if letter:
        return _LETTERS[letter.group(1)]
    match = _ISO.search(text)
    return match.group() if match else ""


def _to_decimal(number):
    number = number.rstrip(".,")
    if "," in number and "." in number:
        # El último separador es el decimal: «1,250.00» o «1.250,00».
        thousands = "," if number.rfind(".") > number.rfind(",") else "."
        number = number.replace(thousands, "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(,\d{3})+", number):
        number = number.replace(",", "")
    else:
        number = number.replace(",", ".")
    try:
        return Decimal(number).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def parse_amount(value):
    """El monto de un campo que sólo trae un monto, o ``None``."""
    match = re.search(_NUMBER, value or "")
    return _to_decimal(match.group()) if match else None


def notification_currency(title, text):
    money = _MONEY.search(text) or _MONEY.search(title)
    return parse_currency(money.group()) if money else ""


def parse_notification(title, text):
    """``(monto, comercio)`` de una notificación; el monto es ``None`` si no menciona
    dinero. Sin un «en …» en el texto, el comercio es el título (así avisa Wallet)."""
    money = _MONEY.search(text) or _MONEY.search(title)
    amount = _to_decimal(money.group(1) or money.group(2)) if money else None
    merchant = _MERCHANT.search(text)
    return amount, (merchant.group(1) if merchant else title or text).strip()[:255]
