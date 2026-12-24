from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models.functions import Least

from apps.accounts.models import Wallet
from apps.common.models import BaseModel
from apps.workspaces.models import Workspace


def receipt_upload_path(instance: "Transaction", filename: str) -> str:
    """Namespaced por workspace y transacción, para no pisar archivos entre
    workspaces y para poder borrar/reemplazar sin ambigüedad."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
    return f"receipts/{instance.wallet.workspace_id}/{instance.id}.{ext}"


class Category(BaseModel):
    TYPE_INCOME = "income"
    TYPE_EXPENSE = "expense"
    TYPE_CHOICES = [(TYPE_INCOME, "Ingreso"), (TYPE_EXPENSE, "Gasto")]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="categories")
    name = models.CharField(max_length=100)
    icon = models.CharField(max_length=50, blank=True)
    color = models.CharField(max_length=20, blank=True)
    type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    # Jerarquía de 2 niveles estilo Buddy: una categoría sin `parent` es un
    # GRUPO (bucket de presupuesto, p. ej. "Vivienda"); con `parent` es una
    # categoría asignable a transacciones. El `parent` debe ser siempre un
    # grupo (nunca otra subcategoría) — lo valida el serializer.
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="subcategories"
    )
    # Orden manual dentro del grupo (o entre grupos si es grupo).
    sort_order = models.PositiveIntegerField(default=0)
    # Rubro estándar del catálogo de lealtad (opcional): mapea esta categoría
    # propia del workspace a un `CategoryType` global para heredar la tasa de
    # puntos/cashback/descuento que le corresponda (ver `apps.loyalty`).
    category_type = models.ForeignKey(
        "loyalty.CategoryType",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="categories",
        verbose_name="rubro para tarjetas con recompensas",
        help_text="Opcional -- se define en el admin (Loyalty → Rubros).",
    )

    # Si el sobrante de presupuesto de esta categoría rueda al período
    # siguiente (`CategoryProvision`). Apagarlo es "lo que sobra se pierde":
    # el cierre de período deja de acumular y el reporte/avisos ignoran lo ya
    # acumulado (no se borra, por si se vuelve a encender). Es por categoría
    # y no por grupo: el presupuesto vive en la subcategoría.
    rollover_surplus = models.BooleanField(
        default=True,
        verbose_name="acumular sobrante de presupuesto",
    )
    # Categoría de ahorro (sólo de tipo gasto): lo que se registra acá no se gastó,
    # sigue siendo del usuario. No suma en los gastos y su presupuesto es una meta:
    # pasarse es bueno. Las subcategorías de un grupo de ahorro también lo son (lo
    # sincroniza `CategorySerializer`), así ninguna consulta mira al padre.
    is_savings = models.BooleanField(default=False, verbose_name="es ahorro")

    class Meta:
        ordering = ["sort_order", "name"]

    @property
    def is_group(self) -> bool:
        return self.parent_id is None

    def __str__(self):
        return self.name


class Tag(BaseModel):
    """Etiqueta libre para agrupar transacciones que cruzan categorías (p.
    ej. "viaje-cancún": comida + transporte + hospedaje en un mismo total),
    a diferencia de Category que es de un solo nivel jerárquico fijo. El
    usuario las crea escribiendo el nombre directamente al elegirlas en una
    transacción (ver `TransactionSerializer.tag_names`) -- no hace falta un
    paso previo de "crear etiqueta"."""

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="tags")
    name = models.CharField(max_length=40)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "name"], name="unique_tag_name_per_workspace"
            ),
        ]

    def __str__(self):
        return self.name


class MerchantRule(BaseModel):
    """"Uber siempre va a Transporte": la categoría de un comercio, elegida a mano.
    Gana al historial al sugerir categoría (ver `services.suggest_category`).

    Con `to_wallet`, el pago es una transferencia a esa cartera ("Anda siempre pasa a
    Apartamento") y la categoría es opcional, como en cualquier transferencia.

    `wallet` y `amount` la limitan a los pagos con esa cartera y de ese monto exacto.
    `card_last4` pide además uno de los plásticos de `wallet` (p. ej. la adicional de otra
    persona); sólo entonces `merchant` puede ir vacío, que es cualquier comercio.

    `key` es `merchant` normalizado (`services.merchant_key`) y es lo que se compara."""

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="merchant_rules")
    merchant = models.CharField(max_length=100, blank=True)
    key = models.CharField(max_length=100, editable=False)
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, null=True, blank=True, related_name="merchant_rules"
    )
    to_wallet = models.ForeignKey(
        Wallet, on_delete=models.CASCADE, null=True, blank=True, related_name="merchant_rules"
    )
    wallet = models.ForeignKey(
        Wallet, on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    card_last4 = models.CharField(max_length=4, blank=True, default="")
    amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    # Quien pidió que los correos con esta regla se registren sin confirmar (ver
    # `email_import.services.auto_register`): se registran a su nombre. Vacío = se confirman.
    auto_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ["merchant"]
        constraints = [
            # Una sola regla por comercio y condiciones. Van separadas porque para la base
            # dos nulos son distintos: cada una cubre una combinación de vacíos.
            models.UniqueConstraint(
                fields=["workspace", "key"],
                condition=models.Q(is_deleted=False, wallet__isnull=True, amount__isnull=True),
                name="unique_merchant_rule_per_workspace",
            ),
            models.UniqueConstraint(
                fields=["workspace", "key", "wallet", "card_last4"],
                condition=models.Q(is_deleted=False, amount__isnull=True),
                name="unique_merchant_rule_per_wallet",
            ),
            models.UniqueConstraint(
                fields=["workspace", "key", "amount"],
                condition=models.Q(is_deleted=False, wallet__isnull=True),
                name="unique_merchant_rule_per_amount",
            ),
            models.UniqueConstraint(
                fields=["workspace", "key", "wallet", "card_last4", "amount"],
                condition=models.Q(is_deleted=False),
                name="unique_merchant_rule_per_wallet_amount",
            ),
            models.CheckConstraint(
                condition=models.Q(category__isnull=False) | models.Q(to_wallet__isnull=False),
                name="merchant_rule_has_destination",
            ),
            models.CheckConstraint(
                condition=models.Q(card_last4="") | models.Q(wallet__isnull=False),
                name="merchant_rule_card_needs_wallet",
            ),
            models.CheckConstraint(
                condition=~models.Q(key="") | ~models.Q(card_last4=""),
                name="merchant_rule_any_merchant_needs_card",
            ),
        ]

    def save(self, *args, **kwargs):
        from .services import merchant_key

        self.key = merchant_key(self.merchant)
        super().save(*args, **kwargs)

    @property
    def auto_confirm(self):
        return self.auto_by_id is not None

    def __str__(self):
        return f"{self.merchant or 'Cualquiera'} → {self.to_wallet or self.category}"


class Transaction(BaseModel):
    TYPE_INCOME = "income"
    TYPE_EXPENSE = "expense"
    TYPE_TRANSFER = "transfer"
    TYPE_CHOICES = [
        (TYPE_INCOME, "Ingreso"),
        (TYPE_EXPENSE, "Gasto"),
        (TYPE_TRANSFER, "Transferencia"),
    ]

    SOURCE_MANUAL = "manual"
    SOURCE_EMAIL_IMPORT = "email_import"
    SOURCE_RECURRING = "recurring"
    SOURCE_INSTALLMENT = "installment"
    SOURCE_QUICK_ADD = "quick_add"
    SOURCE_EXCEL_IMPORT = "excel_import"
    SOURCE_REFUND = "refund"
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, "Manual"),
        (SOURCE_EMAIL_IMPORT, "Importada por correo"),
        (SOURCE_RECURRING, "Gasto recurrente"),
        (SOURCE_INSTALLMENT, "Cuota de compra a plazo"),
        (SOURCE_QUICK_ADD, "Alta rápida (Atajo)"),
        (SOURCE_EXCEL_IMPORT, "Importada de Excel"),
        (SOURCE_REFUND, "Reembolso registrado"),
    ]

    type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    # Cartera origen. En transferencias, de aquí sale el dinero.
    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="transactions")
    # Solo transferencias: cartera destino (a la que entra el dinero).
    to_wallet = models.ForeignKey(
        Wallet,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="incoming_transfers",
    )
    # Requerida en income/expense; nula en transferencias.
    category = models.ForeignKey(
        Category, on_delete=models.PROTECT, null=True, blank=True, related_name="transactions"
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    # Denormalizado de `wallet.currency` en cada save() -- nunca se manda
    # desde el cliente (ver TransactionSerializer). Guardarlo acá (en vez de
    # sólo hacer join a Wallet) es lo que permite sumar/reportar sin
    # confundir monedas cuando el workspace tiene carteras en más de una.
    currency = models.CharField(max_length=3, default="USD")
    description = models.CharField(max_length=255, blank=True)
    date = models.DateField()
    # Foto o PDF del recibo/comprobante (opcional). `FileField`, no
    # `ImageField`: un PDF (el comprobante que manda el banco por correo,
    # p. ej.) no es una imagen y Pillow lo rechazaría en el `full_clean()`
    # de un ImageField -- el whitelist de verdad ya lo hace la vista
    # (`RECEIPT_CONTENT_TYPES`), no este campo. Se sube y se lee por
    # `/transactions/{id}/receipt/`, nunca por una URL directa del storage
    # (ver STORAGES en settings) — así el archivo queda protegido por la
    # misma membresía de workspace que el resto del API.
    receipt = models.FileField(upload_to=receipt_upload_path, null=True, blank=True)
    # Si es False, el gasto no cuenta contra el presupuesto de su categoría
    # (sigue afectando el saldo y el resumen de gastos del mes).
    counts_toward_budget = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="transactions"
    )
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_MANUAL)
    # Solo `source=installment`: la compra a plazo que generó esta
    # transacción -- cada InstallmentPurchase genera exactamente una (el
    # total, al crearla); editar o borrar la compra sincroniza o borra esta
    # misma transacción (ver InstallmentPurchaseSerializer/ViewSet). `null`
    # en transacciones de compras a plazo creadas antes de este campo.
    installment_purchase = models.ForeignKey(
        "InstallmentPurchase",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transactions",
    )
    # La categoría se adivinó sin estar seguros (alta rápida): la app la marca para
    # revisar. Se apaga al guardar la transacción con una categoría elegida.
    category_guessed = models.BooleanField(default=False)
    is_recurring = models.BooleanField(default=False)
    # Gasto que se espera recuperar (p. ej. un adelanto que reembolsa el
    # trabajo, un trámite que reembolsa el seguro). Es la única de las dos
    # que el cliente puede marcar a mano -- sirve para filtrar/llevar
    # control ("¿qué gastos estoy esperando que me devuelvan?").
    # Pago que la tarjeta cobra sola (Pagos Automáticos de servicios): algunos
    # programas de lealtad dan una tasa distinta sólo en ese caso (ver
    # `loyalty.LoyaltyCategoryRate.requires_autopay`). No se puede deducir de la
    # descripción, así que lo marca quien registra el gasto.
    is_autopay = models.BooleanField("cargo automático", default=False)
    # Comercio con beneficio de la tarjeta ("¿fue en Súper Selectos?"), elegido por quien
    # registra el gasto. Gana al que se reconoce en la descripción: no depende de cómo
    # se haya escrito el nombre (ver `loyalty.services.match_merchant`).
    merchant = models.ForeignKey(
        "loyalty.Merchant", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", verbose_name="comercio",
    )
    is_refundable = models.BooleanField(default=False)
    # De sólo lectura para el cliente (ver `TransactionSerializer`):
    # HALLAZGO real -- hasta acá era un boolean que cualquiera podía
    # prender/apagar sin que se moviera un centavo, así que "reembolsado"
    # no quería decir que el dinero hubiera vuelto. Ahora sólo lo pone
    # `services.register_refund`, junto con la Transaction de ingreso real
    # que sí devuelve la plata (ver `refund_of` más abajo), y sólo se
    # vuelve a apagar si esa transacción se borra (`TransactionViewSet.
    # perform_destroy`) -- nunca queda desincronizado del movimiento real.
    is_refunded = models.BooleanField(default=False)
    # Cuánto devolvieron de este gasto. Lo mantiene `save()` del reembolso; los
    # reportes cuentan `amount - refunded_amount`.
    refunded_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, editable=False
    )
    # Sólo en la transacción de INGRESO que devuelve la plata: a qué gasto
    # reembolsa. `related_name="refund_transactions"` es cómo el gasto
    # original encuentra "su" reembolso (a lo sumo una, hoy) para mostrarlo.
    refund_of = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="refund_transactions"
    )
    # Quién puso el dinero de esta transacción, cuando se divide entre varias
    # personas (ver Person/TransactionShare más abajo). `null` = no dividida
    # entre personas (el caso normal). No confundir con `split_group`, que
    # divide el MONTO entre categorías -- ambas divisiones son independientes
    # y pueden coexistir.
    paid_by = models.ForeignKey(
        "Person", on_delete=models.SET_NULL, null=True, blank=True, related_name="paid_transactions"
    )
    # Todas las partes de una misma transacción dividida comparten este UUID
    # (ver TransactionViewSet.split); null en una transacción normal. No es
    # una FK a otro modelo -- cada parte es una Transaction real e
    # independiente (misma cartera/fecha, categoría y monto propios), así
    # que el saldo y los reportes por categoría ya funcionan solos, sin
    # ningún caso especial.
    split_group = models.UUIDField(null=True, blank=True, db_index=True)
    # Etiquetas libres, transversales a la categoría (ver Tag). Opcional.
    tags = models.ManyToManyField(Tag, blank=True, related_name="transactions")

    class Meta:
        ordering = ["-date", "-created_at"]
        indexes = [
            # Historial de una cartera y rangos de fecha: las consultas más comunes.
            models.Index(fields=["wallet", "-date"], name="txn_wallet_date_idx"),
            models.Index(fields=["to_wallet", "-date"], name="txn_towallet_date_idx"),
            models.Index(fields=["category", "-date"], name="txn_category_date_idx"),
            models.Index(fields=["date"], name="txn_date_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(type__in=["income", "expense", "transfer"]),
                name="transaction_type_valid",
            ),
        ]

    @property
    def savings_flow(self) -> str | None:
        """"in" si aparta dinero, "out" si lo saca de un ahorro, None si no tiene
        que ver con ahorrar. Misma regla que `services.SAVINGS_IN_Q/SAVINGS_OUT_Q`."""
        in_savings_category = self.category_id is not None and self.category.is_savings
        if self.type == self.TYPE_EXPENSE:
            return "in" if in_savings_category else None
        if self.type != self.TYPE_TRANSFER or self.to_wallet_id is None:
            return None
        leaves = self.wallet.purpose == Wallet.PURPOSE_SAVINGS
        enters = self.to_wallet.purpose == Wallet.PURPOSE_SAVINGS
        if leaves:
            return None if enters else "out"
        return "in" if enters or in_savings_category else None

    def save(self, *args, **kwargs):
        # Siempre la de `wallet` (de donde sale la plata), nunca la que
        # mande el cliente -- así nunca queda desincronizada de la cartera
        # real, ni en transferencias entre carteras de distinta moneda
        # (conversión automática ahí: fuera de alcance por ahora).
        if self.wallet_id:
            self.currency = self.wallet.currency
        if self.type == self.TYPE_TRANSFER:
            # Una transferencia puede llevar categoría opcional (p. ej. mover
            # dinero a "Ahorro"): si la tiene y `counts_toward_budget`, cuenta
            # contra el presupuesto de esa categoría/grupo. Sin categoría no
            # cuenta nunca.
            if self.category_id is None:
                self.counts_toward_budget = False
        elif self.category_id:
            # income / expense: el tipo lo manda la categoría (así, editar la
            # categoría de una transacción cambia su efecto sobre el saldo).
            self.type = self.category.type
        if self.refunded_amount and self.refunded_amount > Decimal(self.amount):
            self.refunded_amount = self.amount
        super().save(*args, **kwargs)
        if self.refund_of_id:
            self._sync_refunded_amount()

    def _sync_refunded_amount(self):
        """Lo devuelto del gasto original: se recalcula al crear, editar o borrar
        (`soft_delete` también pasa por `save`) uno de sus reembolsos."""
        refunded = Transaction.objects.filter(refund_of_id=self.refund_of_id).aggregate(
            total=models.Sum("amount")
        )["total"] or 0
        Transaction.all_objects.filter(pk=self.refund_of_id).update(
            refunded_amount=Least(models.F("amount"), Decimal(refunded))
        )

    def __str__(self):
        return f"{self.description} {self.amount}"


class Person(BaseModel):
    """Alguien con quien se divide una transacción (ver TransactionShare).
    Puede ser un `member` real del workspace, o alguien externo identificado
    sólo por nombre (un amigo que no usa la app) -- por eso `member` es
    opcional y `name` siempre está, aunque para un member normalmente
    coincide con su nombre de usuario."""

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="people")
    name = models.CharField(max_length=100)
    member = models.ForeignKey(
        "workspaces.Membership", on_delete=models.SET_NULL, null=True, blank=True, related_name="person"
    )

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "member"],
                condition=models.Q(member__isnull=False),
                name="unique_person_per_membership",
            ),
        ]

    def __str__(self):
        return self.name


class TransactionShare(BaseModel):
    """La parte de `transaction` que le corresponde a `person`, cuando se
    divide entre varias personas (ver `TransactionViewSet.split_people`) --
    distinto de `split_group`, que divide el MONTO entre categorías. Mientras
    `is_settled` sea False, `person` le debe `amount` a `transaction.paid_by`
    (ver `services.person_balances`)."""

    transaction = models.ForeignKey(Transaction, on_delete=models.CASCADE, related_name="shares")
    person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="transaction_shares")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    is_settled = models.BooleanField(default=False)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["transaction", "person"], name="unique_share_per_person"),
        ]

    def __str__(self):
        return f"{self.person} debe {self.amount} de {self.transaction_id}"


class CategoryBudget(BaseModel):
    """El monto presupuestado para una categoria en un período especifico.

    `period_start` es el inicio del período (ver `apps.common.periods`),
    cuya duración la fija `workspace.budget_period` -- no hay una columna
    "tipo de período" acá porque un `CategoryBudget` ya guardado no cambia
    de forma aunque el workspace cambie de preferencia más adelante: sigue
    representando el período que representaba cuando se creó.
    """
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="category_budgets")
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="budgets")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    # La parte de `amount` que vino de otra categoría (negativa si se fue a otra) con
    # "Cubrir": vale sólo este período, no es el monto que se repite cada mes.
    moved_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    period_start = models.DateField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["category", "period_start"], name="unique_budget_per_category_period"
            )
        ]

    def __str__(self):
        return f"{self.category} {self.period_start.isoformat()}: {self.amount}"


class ProvisionMove(BaseModel):
    """Lo que `transaction` se llevó a ahorro de lo acumulado de `category`, para no
    volver a contarlo al recalcular (ver `apps.reports.provisions`)."""

    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="provision_moves")
    transaction = models.ForeignKey(
        Transaction, on_delete=models.CASCADE, related_name="provision_moves"
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    date = models.DateField()

    def __str__(self):
        return f"{self.category}: {self.amount}"


class CategoryProvision(BaseModel):
    """
    Acumulado de sobrante de una categoria que rueda mes a mes en vez de
    perderse. Cuando el gasto real del mes es menor al CategoryBudget,
    la diferencia se suma aqui (via tarea programada de cierre de mes).
    """
    category = models.OneToOneField(Category, on_delete=models.CASCADE, related_name="provision")
    accumulated_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    last_updated = models.DateField(auto_now=True)

    def __str__(self):
        return f"Provision {self.category}: {self.accumulated_amount}"


class RecurringExpense(BaseModel):
    FREQUENCY_WEEKLY = "weekly"
    FREQUENCY_BIWEEKLY = "biweekly"
    FREQUENCY_EVERY_3_WEEKS = "every_3_weeks"
    FREQUENCY_EVERY_4_WEEKS = "every_4_weeks"
    FREQUENCY_MONTHLY = "monthly"
    FREQUENCY_EVERY_2_MONTHS = "every_2_months"
    FREQUENCY_EVERY_3_MONTHS = "every_3_months"
    FREQUENCY_EVERY_4_MONTHS = "every_4_months"
    FREQUENCY_EVERY_6_MONTHS = "every_6_months"
    FREQUENCY_YEARLY = "yearly"
    FREQUENCY_CHOICES = [
        (FREQUENCY_WEEKLY, "Cada semana"),
        (FREQUENCY_BIWEEKLY, "Cada dos semanas"),
        (FREQUENCY_EVERY_3_WEEKS, "Cada tres semanas"),
        (FREQUENCY_EVERY_4_WEEKS, "Cada cuatro semanas"),
        (FREQUENCY_MONTHLY, "Cada mes"),
        (FREQUENCY_EVERY_2_MONTHS, "Cada dos meses"),
        (FREQUENCY_EVERY_3_MONTHS, "Cada tres meses"),
        (FREQUENCY_EVERY_4_MONTHS, "Cada cuatro meses"),
        (FREQUENCY_EVERY_6_MONTHS, "Cada seis meses"),
        (FREQUENCY_YEARLY, "Cada año"),
    ]
    # (frecuencia -> kwargs para dateutil.relativedelta)
    FREQUENCY_DELTAS = {
        FREQUENCY_WEEKLY: {"weeks": 1},
        FREQUENCY_BIWEEKLY: {"weeks": 2},
        FREQUENCY_EVERY_3_WEEKS: {"weeks": 3},
        FREQUENCY_EVERY_4_WEEKS: {"weeks": 4},
        FREQUENCY_MONTHLY: {"months": 1},
        FREQUENCY_EVERY_2_MONTHS: {"months": 2},
        FREQUENCY_EVERY_3_MONTHS: {"months": 3},
        FREQUENCY_EVERY_4_MONTHS: {"months": 4},
        FREQUENCY_EVERY_6_MONTHS: {"months": 6},
        FREQUENCY_YEARLY: {"years": 1},
    }

    TYPE_INCOME = "income"
    TYPE_EXPENSE = "expense"
    TYPE_TRANSFER = "transfer"
    TYPE_CHOICES = [
        (TYPE_INCOME, "Ingreso"),
        (TYPE_EXPENSE, "Gasto"),
        (TYPE_TRANSFER, "Transferencia"),
    ]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="recurring_expenses")
    # Income/expense/transfer, igual que Transaction.type -- de ahí sale qué
    # Transaction se genera cada vez que vence (ver `services.
    # generate_recurring_transactions`). El nombre del modelo/tabla quedó
    # como "RecurringExpense" por compatibilidad de migraciones; ya no es
    # sólo gastos (ver también CLAUDE.md de Workspace sobre nombres legacy).
    type = models.CharField(max_length=10, choices=TYPE_CHOICES, default=TYPE_EXPENSE)
    # Requerida en income/expense; null en transfer (igual que Transaction).
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, null=True, blank=True, related_name="recurring_expenses"
    )
    # Cartera origen siempre; en una transferencia, de acá sale la plata.
    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="recurring_expenses")
    # Solo transferencias: cartera destino (p. ej. aporte automático mensual
    # a una cartera de ahorro con meta).
    to_wallet = models.ForeignKey(
        Wallet,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="incoming_recurring_transfers",
    )
    # Nombre libre (opcional): "Netflix", "iCloud+"... si no se define, las
    # transacciones generadas y las listas usan el nombre de la categoría (o,
    # en una transferencia, "Transferencia a <cartera destino>").
    name = models.CharField(max_length=100, blank=True, default="")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    frequency = models.CharField(max_length=16, choices=FREQUENCY_CHOICES, default=FREQUENCY_MONTHLY)
    next_due_date = models.DateField()
    is_active = models.BooleanField(default=True)
    # Lo que se le sumó al presupuesto de su categoría, por período, para ir juntando este
    # pago (ver `services.set_reserve`). 0 = no se aparta.
    reserved_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, editable=False
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(type__in=["income", "expense", "transfer"]),
                name="recurring_expense_type_valid",
            ),
        ]

    def __str__(self):
        label = self.name or (self.category.name if self.category else None) or "Transferencia"
        return f"{label} recurrente {self.amount}/{self.frequency}"


class InstallmentPurchase(BaseModel):
    """Compra a plazo: solo sirve para el CÁLCULO del estado de cuenta de la
    tarjeta -- no genera una Transaction por cuota. Al crearla se registra
    una única Transaction (el `total_amount`, como gasto contra `wallet`, el
    día `start_date`) y ya: eso es lo único que afecta el saldo. Las
    "cuotas" son puramente aritmética sobre `total_amount`/`installments_total`
    anclada a los cortes de facturación de `wallet` -- ver
    `apps.accounts.services.installment_status`. Por eso solo se puede crear
    sobre una tarjeta con `billing_cycle_day` configurado (lo valida el
    serializer); no existe ya el modo "plan de tienda" sin tarjeta.
    """
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="installment_purchases")
    # Tarjeta donde se generó la compra (nunca se guarda "desde dónde se
    # paga" -- eso ya no aplica: la única Transaction que genera esta compra
    # es siempre un gasto contra esta misma cartera).
    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="installment_purchases")
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="installment_purchases")
    description = models.CharField(max_length=255)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2)
    installments_total = models.PositiveSmallIntegerField()
    start_date = models.DateField()

    def __str__(self):
        return f"{self.description} ({self.installments_total} cuotas)"


class RecurringSuggestionDismissal(BaseModel):
    """"No, gracias" a una sugerencia de "esto parece recurrente" (ver
    ``services.detect_recurring_candidates``) -- para no repetírsela.

    Se identifica por categoría + cartera + monto típico redondeado al
    entero más cercano, no por transacción puntual: así un centavo de
    diferencia de un mes a otro sigue reconociendo el mismo patrón.
    """

    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="recurring_dismissals"
    )
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="+")
    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="+")
    approx_amount = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "category", "wallet", "approx_amount"],
                name="unique_recurring_suggestion_dismissal",
            )
        ]
