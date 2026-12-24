# Changelog

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/).
Versionado manual (no automático): cada release que cambia comportamiento de
cara al usuario o a la API se bumpea a mano y se documenta acá, en el mismo
commit/PR que trae el cambio. La versión vive en
`config/settings.py` (`SPECTACULAR_SETTINGS["VERSION"]`) y es independiente
de la del frontend (`moneyapp`, que tiene su propio changelog).

Para "qué falta"/planeamiento ver `ROADMAP.md`. Este archivo es sólo lo que
ya se envió.

## [1.23.0] - 2026-12-24

### Agregado
- `reports/daily-balance/`: saldo proyectado de los próximos 30 días en las cuentas de gasto.
- `reports/split-income/`: propuesta para repartir un ingreso (GET) y las transferencias que la
  aplican (POST).
- `reports/debt-plan/active/`: seguir un plan de deudas, con pago extra programado opcional.
- `POST reports/period-review/`: pasa a ahorro el sobrante de un período y lo descuenta de lo
  acumulado.
- `workspaces/{id}/recalculate-provisions/`: recalcula lo acumulado desde el historial (GET muestra
  los cambios, POST los aplica; sólo el dueño).
- Carteras: `is_emergency_fund`. Presupuestos: `reserved`.

### Cambiado
- El presupuesto de una categoría no puede quedar por debajo de lo que se aparta para sus pagos.

### Corregido
- Un período ya cerrado contaba dos veces su propio sobrante.
- Dos pedidos simultáneos podían cerrar el mismo período dos veces.

## [1.22.0] - 2026-12-24

### Agregado
- `reports/emergency-fund/`: gasto mensual típico (hasta tres meses cerrados) y los ahorros
  disponibles.
- `reports/year-review/?year=`: el año en números, comparado con el mismo tramo del anterior.

## [1.21.0] - 2026-12-24

### Agregado
- `reports/period-review/`: cierre de un período, con excesos, sobrantes y presupuesto sugerido
  según el promedio de los últimos tres.
- `reports/fixed-costs/`: recurrentes llevados a su costo mensual y anual, y cobros que subieron de
  precio.
- `recurring-expenses/{id}/reserve/`: aparta por período la parte de un pago que no es mensual
  (`reserved_amount`), sumándola al presupuesto de su categoría.
- `reports/debt-plan/?extra=`: meses, intereses y orden de pago (tasa más alta o deuda más chica
  primero), contra pagar sólo los mínimos.
- Avisos `price_increase` y `period_review` (el primer día de un período mensual o anual).

## [1.20.0] - 2026-12-24

### Agregado
- `category-budgets/cover/`: pasa presupuesto de una categoría a otra, sólo en ese período
  (`moved_amount`). `set-forward/` sigue propagando aunque el período tenga algo movido.
- `reports/budget/`: `provision` por grupo y en los totales, y `off_budget` (lo gastado fuera de
  presupuesto).
- `refunded_amount` en cada transacción. Los respaldos guardan a qué gasto corresponde un reembolso.

### Cambiado
- Un solo criterio de gasto en reportes, totales, etiquetas y logros: una transferencia con
  categoría es un gasto en todos lados, no sólo en el presupuesto.
- Un reembolso ya no es un ingreso: baja el gasto que devuelve, en la fecha de ese gasto.
- `remaining` incluye lo acumulado de períodos anteriores.

### Corregido
- Lo acumulado de una categoría sólo crecía: gastar de más no lo bajaba.
- El aviso de haberse pasado no llegaba si antes había salido el de "casi agotado".

## [1.19.0] - 2026-12-24

### Agregado
- Push al llegar un correo bancario por revisar, con el comercio y el monto. Hasta ahora sólo
  quedaba en el centro de notificaciones. Se apaga con `push_imports` en las preferencias.
- `email-import-logs/{id}/confirm/` acepta lo mismo que `POST /transactions/`: transferencias,
  etiquetas, reembolsable, descuento, etc.
- Las reglas por comercio pueden transferir a una cartera (`to_wallet`), con categoría opcional.
  Aplican a los correos y a los pagos del Atajo. En las importaciones se ven en
  `suggested_transfer`; `confirm-many/` recibe `to_wallet` en cada ítem.
- Las reglas pueden pedir un monto exacto (`amount`) y una cartera de origen (`wallet`). Gana la
  más específica: monto, después cartera, después el nombre más largo. Al confirmar se piden con
  `rule_same_amount` y `rule_same_wallet`.
- También un plástico de esa cartera (`card_last4`, p. ej. una adicional; va antes que la cartera).
  Con él, `merchant` puede ir vacío y la regla vale para cualquier comercio. Al confirmar,
  `rule_same_card`. Las importaciones guardan con cuál se pagó (`extracted_last4`).
- Reglas que registran solas (`auto_confirm`; al confirmar, `rule_auto_confirm`): el correo crea el
  movimiento y avisa (`import_registered`). Con cualquier duda queda por revisar. Se deshace con
  `email-import-logs/{id}/undo/`.
- Aviso cuando un correo del banco no se pudo leer (`import_failed`), uno por banco y día.
- `wallets/{id}/card-spending/`: cuánto se gastó con cada plástico de una cartera.

### Corregido
- Un doble toque al confirmar una importación ya no puede crear la transacción dos veces.

## [1.18.1] - 2026-12-24

### Agregado
- Importación por correo: se leen los avisos de compra con tarjeta de crédito de Banco Agrícola, y
  el segundo aviso de BAC («Sistema de Alertas»), el de los estacionamientos.
  Después del deploy hay que correr `seed_bank_schemas --actualizar` para activarlos.
- Un aviso del banco reenviado a mano se reconoce por su remitente original. Sirve para los que
  llegaron antes de crear la regla de reenvío.

### Corregido
- Los avisos de BAC se leen aunque la tabla llegue con negritas o en una sola línea.

## [1.18.0] - 2026-12-24

### Agregado
- `client_id` en `quick-add/` y `POST /transactions/`: reenviar el mismo gasto devuelve el que
  ya existe en vez de crear otro. Lo usan los gastos guardados sin conexión.
- `category_guessed` en las transacciones: la categoría se adivinó con poca certeza y conviene
  revisarla. Se puede filtrar, y se apaga al guardar con una categoría.
- `confirm/` acepta `allow_duplicate` para registrar una importación aunque haya otra igual.
- `quick-add/` responde con otras categorías posibles (`options`) y `quick-add/<id>/category/`
  cambia la del gasto, o registra el que quedó pendiente. Es lo que usan los botones del aviso
  del iPhone, con el mismo token y sin abrir la app.
- `wallets/<id>/reconcile/?balance=`: la diferencia entre lo registrado y el saldo del banco, con
  los movimientos que la pueden explicar.
- Aviso cuando dejan de entrar los pagos de una cartera que se registraba sola, por el atajo o
  por correo (`warn_imports_stopped` para apagarlo).

### Cambiado
- `quick-add/`: un gasto que parece repetido queda pendiente en Importaciones (202) en vez de
  rechazarse con 409. La respuesta trae el motivo en `reason`.

### Corregido
- `quick-add/` registraba los pagos en otra moneda con el mismo número en la moneda de la
  cartera (€12 como $12). Ahora quedan pendientes para poner el monto.
- Lo mismo con los correos bancarios: la moneda del correo se leía y se descartaba.
- Una compra que llega por el atajo y también por correo ya no queda dos veces: el correo se da
  por confirmado con el gasto que registró el atajo.
- Los avisos de BAC de compras rechazadas ya no aparecen como un gasto por confirmar.
- Los gastos del atajo pendientes no se podían confirmar con la importación por correo apagada
  o fuera del plan, y al confirmarlos quedaban como «correo».

## [1.17.0] - 2026-12-23

### Agregado
- `quick-add/` acepta una notificación completa (`title` y `text`) y lee de ahí el monto y el
  comercio, para el disparador «Notificación» de Atajos en iOS 27.

### Cambiado
- `quick-add/` acepta montos con símbolo o separadores («$1,234.50»).
- Si no se adivina la categoría, el gasto queda pendiente en Importaciones (202) en vez de
  responder 400 y perderse.

### Corregido
- Las importaciones pendientes de una cartera privada las veían los demás miembros.

## [1.16.1] - 2026-12-23

### Cambiado
- Los mensajes que ve el usuario (errores y notificaciones) tratan de vos, igual que la app.

## [1.16.0] - 2026-12-22

### Agregado
- Reglas por comercio (`/merchant-rules/`): «Uber siempre va a Transporte». Ganan al
  historial al sugerir categoría en correos, Atajos, recibos y estados de cuenta. No
  cambian transacciones ya registradas. Se incluyen en el respaldo.
- `POST /email-import-logs/confirm-many/`: confirma varias importaciones a la vez.
- Cada importación dice de dónde sale su categoría (`suggested_by`) y si hace falta
  revisarla (`needs_review`). `confirm/` acepta `rule_merchant` para crear la regla.

## [1.15.0] - 2026-12-22

### Agregado
- `GET /reports/forecast/`: con cuánto cierra el mes a este ritmo y cuánto se puede
  gastar por día, a partir del saldo, lo que se debe en tarjetas, los recurrentes, las
  cuotas, las metas de ahorro y el gasto diario de los últimos 30 días.
- `GET /reports/savings-plan/`: cuánto apartar este mes para cada cartera de ahorro con
  meta, según su fecha o su aportación mensual.

## [1.14.0] - 2026-12-22

### Agregado
- Categorías de ahorro (`Category.is_savings`). La migración marca las que ya se
  llaman «Ahorro…» o «Fondo de emergencia…», las de un grupo así, y las que sólo
  se usaron para mover dinero a carteras de ahorro.
- `savings_flow` en cada transacción (`in`, `out` o `null`) y `savings` en
  `totals/`, `breakdown/`, el flujo mensual, el resumen y el presupuesto.

### Cambiado
- El ahorro ya no cuenta como gasto: ni lo registrado en una categoría de ahorro
  ni lo transferido a una cartera de ahorro. Afecta a resumen, reportes,
  tendencias, rachas, avisos y resumen semanal.
- Presupuesto: las metas de ahorro no entran en el total, no acumulan sobrante y
  no disparan el aviso de «presupuesto superado».

## [1.13.0] - 2026-12-22

### Agregado
- Más filtros en `GET /transactions/` (y en `totals/` y `breakdown/`):
  `amount_text` (parte del monto, como se escribe), `wallets`, `categories` y
  `tags` (varios ids separados por coma), `refund` (`refundable`, `pending`,
  `refunded`, `refund`), `has_receipt`, `is_autopay`, `is_installment`,
  `is_split`, `is_shared` y `off_budget`.
- `search` también encuentra por monto cuando el texto parece uno.

## [1.12.2] - 2026-12-22

### Corregido
- Correos de compra de Siman: ya se pueden leer. Llegaban con partes en
  negrita y fallaban todos.

## [1.12.1] - 2026-12-22

### Seguridad
- «Continuar con Google»: sin `GOOGLE_CLIENT_IDS` se rechaza todo en
  producción. Antes se aceptaba un token de Google emitido para cualquier app.
- Se quita Pillow: ningún modelo lo usa y tenía vulnerabilidades conocidas.

### Cambiado
- Un backup sin bucket configurado hace fallar el job diario y avisa a
  Discord, en vez de terminar «con éxito» sin respaldar nada.

## [1.12.0] - 2026-10-16

### Agregado
- Guía de pago de tarjeta (`guidance`) en `GET /wallets/statements/` (por
  tarjeta) y en `GET /wallets/{id}/statement-cycles/`: en qué fase del ciclo
  está (`due`, `overdue`, `financed`, `paid`, `nothing_due`), cuánto falta del
  último estado, lo que falta para el mínimo, días a la fecha límite y lo que
  ya va al próximo estado. Es la misma respuesta a «¿cuánto pago hoy?» en
  todos lados.
- `payoff_today` («pagar todo»): deja la tarjeta al día por completo -- el
  estado + lo comprado después del corte -- sin adelantar cuotas a plazo que
  aún no vencen. En `statement/`, `statements/` y en la guía. `total_due`
  queda por compatibilidad (mismo monto, con signo).
- `paid_on_time` en cada estado de `statement-cycles/`.
- `next_installment_amount` / `next_installment_cutoff` en cada compra a
  plazo pendiente de `statement/`: la cuota que entra en el próximo corte.

### Corregido
- Un pago hecho después de la fecha límite (y antes del corte siguiente) ya
  baja lo que falta del estado. Antes no contaba y el estado seguía «vencido»
  con el monto completo hasta el próximo corte. Si cubre todo, el estado queda
  `paid_late`.
- Pagos programados: el pago de tarjeta muestra lo que falta del último
  estado, no el saldo de hoy (que incluía compras que van al estado
  siguiente). Sin nada pendiente, no aparece.

### Cambiado
- Avisos de estado de cuenta con la misma frase que la app: «paga X antes del
  DD/MM para no pagar intereses» / «vencido, paga X hoy». Textos en tuteo.

## [1.11.2] - 2026-10-11

### Agregado
- Los secretos pueden venir de un archivo `.env` montado (`SECRETS_ENV_FILE`,
  por defecto `/secrets/budget.env`), p. ej. un único secreto de Secret Manager
  montado como archivo en Cloud Run, en vez de uno por variable. Las variables
  de entorno normales siguen teniendo prioridad sobre el archivo.

## [1.11.1] - 2026-10-11

### Corregido
- `POST /auth/token/refresh/`: el refresh token ya no se rota en cada refresh
  sino sólo cuando le queda menos de la mitad de su vida (~cada 30 días,
  manteniendo la ventana deslizante de 60). Antes, si la respuesta se perdía
  (mala señal, o iOS suspendía la app a mitad de la llamada) el cliente
  conservaba el token ya invalidado y la siguiente renovación daba 401: la
  sesión se cerraba sola. Mientras no rota, la respuesta trae sólo `access`.

## [1.11.0] - 2026-10-10

### Agregado
- `GET /reports/members/`: gasto del mes por miembro (quién pagó, si la
  transacción se dividió entre personas; si no, quién la cargó).
- `GET /reports/can-afford/?amount=&category=`: "¿me alcanza?", cómo quedan
  la categoría y el presupuesto del período descontando lo programado
  (recurrentes y cuotas). Sin presupuesto, usa el flujo del mes.
- `GET /wallets/{id}/contributions/`: aportes y retiros por miembro en una
  cartera de ahorro (metas compartidas).
- Aviso de corte de tarjeta dos días antes (`warn_statement_cutoff`) y
  resumen semanal los lunes (`warn_weekly_summary`), con sus preferencias.
- `display_name` en las membresías.
- `POST /memberships/leave/`: cualquier miembro puede salir de un presupuesto.
  El último dueño no puede (primero nombra a otro, o borra el presupuesto si
  está solo), y nadie puede dejar su único presupuesto.
- `/workspace-invitations/`: invitaciones pendientes del presupuesto activo.
  Cualquier miembro las ve; el dueño las cancela (`DELETE`, el enlace deja de
  funcionar) o reenvía el correo (`POST …/resend/`, como mucho uno por minuto).
- El job diario avisa por Discord (`OPS_WEBHOOK_URL`, por defecto el webhook
  de soporte) qué pasos fallaron.

### Cambiado
- La detección de recurrentes agrupa también por comercio o descripción:
  dos suscripciones en la misma categoría y tarjeta (Netflix y Spotify) ya
  no se anulan entre sí. Las sugerencias traen `name`, y un recurrente ya
  creado sólo oculta la sugerencia con un monto parecido.
- `run_daily_tasks` ya no se corta en el primer error: los demás pasos corren
  igual (los cierres se saltan si fallaron los recurrentes), y al final sale
  con error para que Cloud Run marque la ejecución como fallida.

### Corregido
- Volver a sumar a alguien que se había ido o al que habían quitado (directo
  o aceptando una invitación) daba un 500: la membresía vieja, borrada con
  soft delete, seguía ocupando la restricción única. Ahora se revive.

## [1.10.0] - 2026-10-08

### Agregado
- `POST /ai/statement/`: lee un estado de cuenta (PDF o foto, hasta 12 MB) y
  devuelve una **candidata** editable -- datos de la cartera (banco, últimos 4,
  límite, día de corte y de pago, tasa, saldo al corte) y los movimientos del
  período, con categoría sugerida por historial y duplicados marcados contra la
  cartera indicada. No crea nada; mismo contrato de confianza por campo que los
  recibos. Comparte la cuota mensual `ai_receipts_per_month` con los recibos
  (nueva operación `statement` en `AIUsage`, migración `ai.0002`).

## [1.9.0] - 2026-10-06

### Agregado
- `Workspace.week_start_day` (0 = lunes … 6 = domingo, default 0): día en que
  arranca la semana del presupuesto semanal. Editable por el dueño; mover la
  grilla reinicia el cierre de provisión, igual que cambiar `budget_period`.
  `periods.period_start`/`previous_period_start` reciben `week_start`.
  Migración `workspaces.0007`.

## [1.8.0] - 2026-10-02

### Agregado
- Provisión acumulada apagable: `Category.rollover_surplus` (por categoría) y
  `Workspace.rollover_surplus` (interruptor global, solo owner; manda sobre el
  de la categoría). Apagado, el cierre de período no acumula y el reporte de
  presupuesto y los avisos de umbral ignoran lo ya acumulado, que se conserva.
  Ambos van por defecto encendidos y entran en el respaldo del workspace.
- `POST /categories/{id}/reset-provision/` y
  `POST /workspaces/{id}/reset-provisions/` (owner): ponen en cero lo
  acumulado, de una categoría o de todo el workspace.
- El aviso de resumen mensual trae `data.month` (`YYYY-MM`, el mes del que
  habla) para que el cliente abra ese mes.

### Cambiado
- Resumen mensual: una línea por idea (con "• ") en vez de un párrafo corrido,
  tanto el texto de Gemini como el de respaldo sin IA.

## [1.7.0] - 2026-09-22

Antes de este archivo no hubo changelog formal -- el historial vive en
`ROADMAP.md` (con fechas) y en los mensajes de commit. Esta primera entrada
consolida lo más reciente como punto de partida.

### Agregado
- Resumen mensual por IA (`apps.ai.summary`), notificación opcional
  (`warn_monthly_summary`).
- Dictado de transacciones por voz (`POST /ai/voice/`), mismo contrato y
  cuota que el texto libre.
- Chat de finanzas (`POST /ai/chat/`): responde preguntas sobre reportes ya
  calculados, nunca inventa datos ni toca la base directo.
- Documentación técnica interna en `/docs/` (staff-only) y este changelog.

### Corregido
- Registrar a mano (desde "Programado") una ocurrencia de un gasto
  recurrente un día antes de que corriera el job automático la duplicaba al
  día siguiente -- el alta manual no avanzaba `next_due_date` de la regla.

### Documentación
- Corregidas referencias desactualizadas en `ROADMAP.md`/`ECONOMIA-POR-PLAN.md`
  que describían `WompiProvider` como un esqueleto sin implementar (ya
  estaba completo) y `GS_BUCKET_NAME` como pendiente (ya estaba verificado).
- Cerrada la decisión de precios con la tarifa real de Wompi (3.5% comisión +
  2% IVA anticipo, sin cargo fijo).

## [1.6.0] y anteriores

Sin changelog formal. Ver `ROADMAP.md` y el historial de git.
