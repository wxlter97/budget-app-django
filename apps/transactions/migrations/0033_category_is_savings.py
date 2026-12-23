from django.db import migrations, models
from django.db.models import Exists, OuterRef, Q


def mark_existing(apps, schema_editor):
    """Marca como ahorro lo que claramente ya lo era. Cada una se puede apagar
    después desde la categoría."""
    Category = apps.get_model("transactions", "Category")
    Transaction = apps.get_model("transactions", "Transaction")
    expense = Category.objects.filter(type="expense")

    by_name = Q(name__istartswith="ahorro") | Q(name__istartswith="fondo de emergencia")
    expense.filter(by_name).update(is_savings=True)

    # Las que sólo se usaron para mover dinero a una cartera de ahorro.
    used = Transaction.objects.filter(category=OuterRef("pk"), is_deleted=False)
    to_savings = Q(type="transfer", to_wallet__purpose="savings") & ~Q(wallet__purpose="savings")
    ids = list(
        expense.filter(Exists(used.filter(to_savings)))
        .exclude(Exists(used.exclude(to_savings)))
        .values_list("id", flat=True)
    )
    Category.objects.filter(id__in=ids).update(is_savings=True)

    groups = list(
        expense.filter(is_savings=True, parent__isnull=True).values_list("id", flat=True)
    )
    expense.filter(parent_id__in=groups).update(is_savings=True)


class Migration(migrations.Migration):

    dependencies = [
        ("transactions", "0032_category_rollover_surplus"),
    ]

    operations = [
        migrations.AddField(
            model_name="category",
            name="is_savings",
            field=models.BooleanField(default=False, verbose_name="es ahorro"),
        ),
        migrations.RunPython(mark_existing, migrations.RunPython.noop, elidable=True),
    ]
