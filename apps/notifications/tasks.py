from celery import shared_task

from . import services


@shared_task
def send_daily_reminders():
    """Recurrentes/cuotas que vencen mañana + presupuestos por agotarse +
    saldo bajo + estado de cuenta por vencer + patrones de comportamiento de
    gasto. Idempotente: `NotificationLog` evita reavisar lo mismo si corre
    dos veces (los insights, en particular, dedupean por semana o por mes,
    no por día -- ver `services.notify_insights`)."""
    services.notify_due_items()
    services.notify_budget_thresholds()
    services.notify_price_increases()
    services.notify_period_review()
    services.notify_low_balance()
    services.notify_statement_due()
    services.notify_statement_cutoff()
    services.notify_insights()
    services.notify_monthly_summary()
    services.notify_weekly_summary()
    services.notify_imports_stopped()
