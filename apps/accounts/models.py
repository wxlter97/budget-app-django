"""
Modelo `Wallet` (cartera): unifica lo que antes eran `Account`, `SavingsGoal`,
`ReserveFund`, `Asset`, `Liability` y `Debt`.

La app sigue llamándose `accounts` por compatibilidad de `app_label` en las
migraciones; el modelo y la API son `Wallet` / `/api/v1/wallets/`.
"""
from django.conf import settings
from django.db import models

from apps.common.models import BaseModel
from apps.workspaces.models import Workspace


class Wallet(BaseModel):
    """
    Una cartera: banco, efectivo, tarjeta, ahorro con meta, activo, deuda...
    El `purpose` dice para qué es; el saldo (`current_balance`) lo mantienen los
    signals de Transaction para las carteras con movimientos, o se fija a mano
    vía `opening_balance` para las que no (activos, préstamos, buckets de ahorro).
    """

    PURPOSE_SPENDING = "spending"   # gasto (banco, efectivo)
    PURPOSE_SAVINGS = "savings"     # ahorro (con meta o aportación mensual)
    PURPOSE_DEBT = "debt"           # deuda: saldo negativo = lo que debes
    PURPOSE_ASSET = "asset"         # activo: propiedad, vehículo, inversión
    PURPOSE_CHOICES = [
        (PURPOSE_SPENDING, "Gasto"),
        (PURPOSE_SAVINGS, "Ahorro"),
        (PURPOSE_DEBT, "Deuda"),
        (PURPOSE_ASSET, "Activo"),
    ]

    # Subtipo dentro del `purpose` (sobre todo para iconografía y para saber si
    # aplica `credit_limit`). Estilo Buddy: Gastos / Crédito / Efectivo / Personalizada.
    KIND_BANK = "bank"
    KIND_CREDIT = "credit"
    KIND_CASH = "cash"
    KIND_CUSTOM = "custom"
    KIND_CHOICES = [
        (KIND_BANK, "Cuenta bancaria"),
        (KIND_CREDIT, "Crédito"),
        (KIND_CASH, "Efectivo"),
        (KIND_CUSTOM, "Personalizada"),
    ]

    VISIBILITY_SHARED = "shared"
    VISIBILITY_PRIVATE = "private"
    VISIBILITY_CHOICES = [
        (VISIBILITY_SHARED, "Compartida"),
        (VISIBILITY_PRIVATE, "Privada"),
    ]

    # Tasa de interés a ganar en carteras de ahorro (`purpose=savings`). Es un
    # campo separado de `interest_rate` (que es la tasa de una deuda/tarjeta y
    # se usa distinto en `services._months_to_payoff`) para no mezclar
    # semánticas: acá la tasa siempre se guarda tal cual la da el banco, y
    # `savings_interest_rate_period` dice si esa cifra ya es anual o mensual.
    INTEREST_PERIOD_MONTHLY = "monthly"
    INTEREST_PERIOD_ANNUAL = "annual"
    INTEREST_PERIOD_CHOICES = [
        (INTEREST_PERIOD_MONTHLY, "Mensual"),
        (INTEREST_PERIOD_ANNUAL, "Anual"),
    ]

    # Frecuencia de capitalización: cada cuánto el interés ganado se suma a la
    # base sobre la que se calcula el interés del día siguiente (interés
    # compuesto). No es necesariamente cuándo el banco "deposita" el interés,
    # solo afecta el cálculo de la proyección.
    COMPOUNDING_DAILY = "daily"
    COMPOUNDING_BIWEEKLY = "biweekly"
    COMPOUNDING_MONTHLY = "monthly"
    COMPOUNDING_ANNUAL = "annual"
    COMPOUNDING_CHOICES = [
        (COMPOUNDING_DAILY, "Diaria"),
        (COMPOUNDING_BIWEEKLY, "Quincenal"),
        (COMPOUNDING_MONTHLY, "Mensual"),
        (COMPOUNDING_ANNUAL, "Anual"),
    ]

    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="wallets"
    )
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="children",
        help_text="Cartera padre; el saldo mostrado del padre incluye el de sus hijos.",
    )
    name = models.CharField(max_length=100)
    purpose = models.CharField(
        max_length=10, choices=PURPOSE_CHOICES, default=PURPOSE_SPENDING
    )
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=KIND_BANK)
    currency = models.CharField(max_length=3, default="USD")
    # Color de acento en hex ("#RRGGBB"), estilo Buddy. Vacío = color por
    # defecto según el tipo/subtipo en el cliente.
    color = models.CharField(max_length=9, blank=True, default="")

    # Saldo/valor inicial (punto de partida fijo, editable).
    opening_balance = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # Saldo actual PROPIO (sin hijos) = opening_balance + Σ transacciones vivas.
    # Lo mantienen los signals; recalculable con `manage.py recompute_balances`.
    current_balance = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    # Si es False, la cartera no suma al patrimonio neto (sí aparece en los
    # totales por tipo).
    counts_toward_net_worth = models.BooleanField(default=True)

    # Aviso de "saldo bajo": si `current_balance` cae por debajo de esto (en
    # la MONEDA de esta cartera -- sin conversión, para no depender de que
    # haya tasa configurada), se manda el push (ver
    # `apps.notifications.services.notify_low_balance`). `None` = sin aviso
    # para esta cartera. Puede ser negativo (p. ej. avisar antes de que una
    # cuenta que ya arranca en negativo se ponga peor).
    low_balance_threshold = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )

    # --- Ahorro ---
    # Si es False, no cuenta como fondo de emergencia (el viaje, el carro).
    is_emergency_fund = models.BooleanField(default=True, db_default=True)
    goal_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    goal_date = models.DateField(null=True, blank=True)
    monthly_contribution = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    # Tasa de interés a ganar (editable). Ej: 3.500 = 3.5%, en el período que
    # indica `savings_interest_rate_period`. `None` = esta cartera no gana
    # interés / no se conoce la tasa.
    savings_interest_rate = models.DecimalField(
        max_digits=6, decimal_places=3, null=True, blank=True
    )
    savings_interest_rate_period = models.CharField(
        max_length=10, choices=INTEREST_PERIOD_CHOICES, default=INTEREST_PERIOD_ANNUAL
    )
    savings_interest_compounding = models.CharField(
        max_length=10, choices=COMPOUNDING_CHOICES, default=COMPOUNDING_MONTHLY
    )

    # Límite de crédito (solo tarjetas de crédito / líneas de crédito).
    credit_limit = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )

    # --- Tarjeta / deuda ---
    card_last4 = models.CharField(max_length=4, blank=True, null=True)
    billing_cycle_day = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="Día del mes de fecha de corte (tarjetas)"
    )
    payment_due_day = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="Día del mes de fecha límite de pago (tarjetas)"
    )
    interest_rate = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True
    )
    # Pago mínimo del estado de cuenta = max(piso, % del saldo al corte),
    # nunca más que el saldo (ver `services.minimum_payment`). Ambos nulos =
    # no se muestra mínimo: cada banco lo calcula distinto.
    min_payment_pct = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        help_text="% del saldo al corte (tarjetas)",
    )
    min_payment_floor = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text="Monto mínimo fijo (tarjetas)",
    )
    due_date = models.DateField(null=True, blank=True)
    # Banco emisor (opcional). Referencia por string a `email_import` para no
    # crear un import circular (esa app ya importa `Wallet`). Sirve para
    # auto-detectar a qué cartera aplica un correo bancario entrante cuando
    # el `card_last4` no alcanza (p. ej. el banco no lo incluye en el correo).
    bank_schema = models.ForeignKey(
        "email_import.BankEmailSchema",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="wallets",
    )
    # Producto de tarjeta (banco + producto) del catálogo de lealtad
    # (opcional; sólo aplica a tarjetas de crédito -- ver
    # `accounts.api.WalletSerializer`). De acá salen los programas de
    # puntos/cashback/descuento que aplican a esta cartera.
    card_product = models.ForeignKey(
        "loyalty.CardProduct",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="wallets",
        verbose_name="producto de tarjeta",
        help_text="Sólo tarjetas de crédito -- se define en el admin (Loyalty → Productos de tarjeta).",
    )
    counterparty = models.CharField(
        max_length=100, blank=True, help_text="Persona/entidad de la deuda"
    )

    visibility = models.CharField(
        max_length=10, choices=VISIBILITY_CHOICES, default=VISIBILITY_SHARED
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="owned_wallets",
        help_text="Solo aplica si visibility=private",
    )

    is_active = models.BooleanField(default=True)
    # Archivada: se oculta de la lista de carteras pero sigue contando para el
    # patrimonio neto (igual que en Buddy).
    is_archived = models.BooleanField(default=False)
    # Orden manual en la lista de carteras.
    sort_order = models.PositiveIntegerField(default=0)
    # Cartera preseleccionada al crear una transacción. Máx. una por workspace.
    is_default = models.BooleanField(default=False)

    class Meta:
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace"],
                condition=models.Q(is_default=True, is_deleted=False),
                name="one_default_wallet_per_workspace",
            ),
        ]

    def save(self, *args, **kwargs):
        # Al crear, el saldo actual arranca en el saldo de apertura.
        if self._state.adding and not self.current_balance:
            self.current_balance = self.opening_balance
        # Solo una cartera default por workspace.
        if self.is_default and self.workspace_id:
            Wallet.objects.filter(
                workspace_id=self.workspace_id, is_default=True
            ).exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)

    @property
    def aggregated_balance(self):
        """Saldo propio + el de todos los descendientes. Solo para mostrar.

        Recorre el árbol con una consulta por nodo. Si quien llama ya lo calculó
        para todo el workspace (`services.aggregated_balances`, que es lo que hace
        `WalletSerializer` en los listados) deja el resultado en
        `_aggregated_balance` y se usa ese, sin consultar."""
        precomputed = getattr(self, "_aggregated_balance", None)
        if precomputed is not None:
            return precomputed
        total = self.current_balance
        for child in self.children.all():
            total += child.aggregated_balance
        return total

    @property
    def progress_pct(self):
        """Avance hacia la meta (ahorro) o hacia saldar la deuda (0..1+),
        o None si no hay meta/monto total. En una deuda `current_balance` es
        lo PENDIENTE (con signo), no lo aportado -- el avance real es
        `1 - |pendiente| / total`."""
        if not self.goal_amount:
            return None
        if self.purpose == self.PURPOSE_DEBT:
            return 1 - abs(float(self.current_balance)) / float(self.goal_amount)
        return float(self.current_balance) / float(self.goal_amount)

    @property
    def available_credit(self):
        """Crédito disponible de una tarjeta: límite + saldo (el saldo es
        negativo cuando debes). ``None`` si no es tarjeta o no tiene límite."""
        if self.kind != self.KIND_CREDIT or self.credit_limit is None:
            return None
        return self.credit_limit + self.current_balance

    def __str__(self):
        return f"{self.name} ({self.workspace})"


class WalletCard(BaseModel):
    """Un número de tarjeta física ADICIONAL de ``wallet``, además del
    `card_last4` principal de la cartera.

    Una tarjeta titular + sus adicionales comparten UNA sola cuenta: un
    saldo, un límite, un estado de cuenta -- por eso NO se modelan como
    carteras separadas (ni como padre/hijo: eso es para carteras con saldo
    propio de verdad, ver `Wallet.aggregated_balance`). Acá simplemente se
    registran los últimos 4 dígitos de cada plástico extra, para que una
    notificación de compra por correo (`apps.email_import`) caiga en esta
    misma `wallet` sin importar con cuál de los plásticos se pagó."""

    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="extra_cards")
    last4 = models.CharField("últimos 4 dígitos", max_length=4)
    label = models.CharField(
        "etiqueta (opcional)", max_length=50, blank=True,
        help_text="Para identificar el plástico, p. ej. \"Adicional -- María\".",
    )

    class Meta:
        ordering = ["label", "last4"]
        verbose_name = "tarjeta adicional"
        verbose_name_plural = "tarjetas adicionales"
        constraints = [
            models.UniqueConstraint(fields=["wallet", "last4"], name="unique_extra_last4_per_wallet"),
        ]

    def __str__(self):
        return f"{self.label or 'Tarjeta'} ···{self.last4} ({self.wallet.name})"
