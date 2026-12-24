from django.contrib import admin

from apps.common.admin import BaseModelAdmin

from .models import (
    Category,
    CategoryBudget,
    CategoryProvision,
    InstallmentPurchase,
    MerchantRule,
    RecurringExpense,
    RecurringSuggestionDismissal,
    Tag,
    Transaction,
)


@admin.register(Category)
class CategoryAdmin(BaseModelAdmin):
    list_display = ("name", "workspace", "type", "parent", "category_type")
    list_filter = ("type", "category_type")
    search_fields = ("name", "workspace__name")
    raw_id_fields = ("workspace", "parent", "category_type")


@admin.register(MerchantRule)
class MerchantRuleAdmin(BaseModelAdmin):
    list_display = ("merchant", "category", "to_wallet", "wallet", "card_last4", "amount", "workspace")
    search_fields = ("merchant", "workspace__name")
    raw_id_fields = ("workspace", "category", "to_wallet", "wallet")


@admin.register(Tag)
class TagAdmin(BaseModelAdmin):
    list_display = ("name", "workspace")
    search_fields = ("name", "workspace__name")
    raw_id_fields = ("workspace",)


@admin.register(Transaction)
class TransactionAdmin(BaseModelAdmin):
    list_display = ("description", "amount", "currency", "date", "wallet", "category", "source")
    list_filter = ("source", "is_recurring", "currency", "date")
    search_fields = ("description", "wallet__name", "category__name")
    raw_id_fields = ("wallet", "category", "created_by")
    date_hierarchy = "date"


@admin.register(CategoryBudget)
class CategoryBudgetAdmin(BaseModelAdmin):
    list_display = ("category", "workspace", "period_start", "amount")
    list_filter = ("period_start",)
    search_fields = ("category__name", "workspace__name")
    raw_id_fields = ("workspace", "category")


@admin.register(CategoryProvision)
class CategoryProvisionAdmin(BaseModelAdmin):
    list_display = ("category", "accumulated_amount", "last_updated")
    search_fields = ("category__name",)
    raw_id_fields = ("category",)


@admin.register(RecurringExpense)
class RecurringExpenseAdmin(BaseModelAdmin):
    list_display = ("__str__", "type", "workspace", "amount", "frequency", "next_due_date", "is_active")
    list_filter = ("type", "frequency", "is_active")
    search_fields = ("name", "category__name", "workspace__name")
    raw_id_fields = ("workspace", "category", "wallet", "to_wallet")
    date_hierarchy = "next_due_date"


@admin.register(RecurringSuggestionDismissal)
class RecurringSuggestionDismissalAdmin(BaseModelAdmin):
    list_display = ("workspace", "category", "wallet", "approx_amount")
    search_fields = ("category__name", "wallet__name", "workspace__name")
    raw_id_fields = ("workspace", "category", "wallet")


@admin.register(InstallmentPurchase)
class InstallmentPurchaseAdmin(BaseModelAdmin):
    list_display = (
        "description",
        "workspace",
        "wallet",
        "total_amount",
        "installments_total",
        "start_date",
    )
    search_fields = ("description", "workspace__name")
    raw_id_fields = ("workspace", "wallet", "category")
    date_hierarchy = "start_date"
