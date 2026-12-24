from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)
from rest_framework_simplejwt.views import TokenVerifyView

from apps.ai.api import AIStatusView, ChatView, ParseTextView, ReceiptScanView, StatementScanView, VoiceParseView
from apps.common import docs_views
from apps.common.api import ModuleFlagsView
from apps.billing.api import (
    CancelSubscriptionView,
    CheckoutView,
    MyPlanView,
    RedeemPromoCodeView,
    StartTrialView,
    WompiWebhookView,
)
from apps.email_import.api import InboundEmailWebhookView
from apps.gamification.api import GamificationSummaryView
from apps.notifications.api import NotificationPreferenceView
from apps.quickadd.api import QuickAddCategoryView, QuickAddView
from apps.reports.api import (
    BudgetReportView,
    ActiveDebtPlanView,
    CanAffordView,
    DailyBalanceView,
    SplitIncomeView,
    CashflowView,
    CategoryTrendsView,
    DashboardSummaryView,
    MemberSpendingView,
    DebtPlanView,
    EmergencyFundView,
    FixedCostsView,
    MonthForecastView,
    PeriodReviewView,
    YearReviewView,
    SavingsPlanView,
    NetWorthView,
    ScheduledView,
)
from apps.reports.dashboard_api import DashboardBalanceView
from apps.users.api import (
    ChangePasswordView,
    DeleteAccountView,
    GoogleLinkView,
    GoogleLoginView,
    MeView,
    RegisterView,
    SetPasswordView,
    TokenObtainPairThrottledView,
    TokenRefreshThrottledView,
    TwoFactorDisableView,
    TwoFactorEnableView,
    TwoFactorRegenerateBackupCodesView,
    TwoFactorSetupView,
    TwoFactorStatusView,
    TwoFactorVerifyView,
)
from config.api_router import urlpatterns as api_v1_router

api_v1_patterns = [
    path("auth/register/", RegisterView.as_view(), name="register"),
    path("auth/google/", GoogleLoginView.as_view(), name="google_login"),
    path("auth/google/link/", GoogleLinkView.as_view(), name="google_link"),
    path("auth/me/", MeView.as_view(), name="me"),
    path("auth/me/delete/", DeleteAccountView.as_view(), name="me-delete"),
    path("auth/password/change/", ChangePasswordView.as_view(), name="password-change"),
    path("auth/password/set/", SetPasswordView.as_view(), name="password-set"),
    path("auth/token/", TokenObtainPairThrottledView.as_view(), name="token_obtain_pair"),
    path("auth/token/refresh/", TokenRefreshThrottledView.as_view(), name="token_refresh"),
    path("auth/token/verify/", TokenVerifyView.as_view(), name="token_verify"),
    path("auth/2fa/", TwoFactorStatusView.as_view(), name="2fa-status"),
    path("auth/2fa/setup/", TwoFactorSetupView.as_view(), name="2fa-setup"),
    path("auth/2fa/enable/", TwoFactorEnableView.as_view(), name="2fa-enable"),
    path("auth/2fa/disable/", TwoFactorDisableView.as_view(), name="2fa-disable"),
    path(
        "auth/2fa/backup-codes/",
        TwoFactorRegenerateBackupCodesView.as_view(),
        name="2fa-backup-codes",
    ),
    path("auth/2fa/verify/", TwoFactorVerifyView.as_view(), name="2fa-verify"),
    path("reports/budget/", BudgetReportView.as_view(), name="report-budget"),
    path("reports/net-worth/", NetWorthView.as_view(), name="report-net-worth"),
    path("reports/cashflow/", CashflowView.as_view(), name="report-cashflow"),
    path("reports/category-trends/", CategoryTrendsView.as_view(), name="report-category-trends"),
    path("reports/summary/", DashboardSummaryView.as_view(), name="report-summary"),
    path("reports/scheduled/", ScheduledView.as_view(), name="report-scheduled"),
    path("reports/members/", MemberSpendingView.as_view(), name="report-members"),
    path("reports/can-afford/", CanAffordView.as_view(), name="report-can-afford"),
    path("reports/forecast/", MonthForecastView.as_view(), name="report-forecast"),
    path("reports/period-review/", PeriodReviewView.as_view(), name="report-period-review"),
    path("reports/fixed-costs/", FixedCostsView.as_view(), name="report-fixed-costs"),
    path("reports/debt-plan/", DebtPlanView.as_view(), name="report-debt-plan"),
    path("reports/debt-plan/active/", ActiveDebtPlanView.as_view(), name="report-debt-plan-active"),
    path("reports/daily-balance/", DailyBalanceView.as_view(), name="report-daily-balance"),
    path("reports/split-income/", SplitIncomeView.as_view(), name="report-split-income"),
    path("reports/emergency-fund/", EmergencyFundView.as_view(), name="report-emergency-fund"),
    path("reports/year-review/", YearReviewView.as_view(), name="report-year-review"),
    path("reports/savings-plan/", SavingsPlanView.as_view(), name="report-savings-plan"),
    path("gamification/summary/", GamificationSummaryView.as_view(), name="gamification-summary"),
    path("dashboard/balance/", DashboardBalanceView.as_view(), name="dashboard-balance"),
    path(
        "email-import/inbound/",
        InboundEmailWebhookView.as_view(),
        name="email-import-inbound",
    ),
    path("quick-add/", QuickAddView.as_view(), name="quick-add"),
    path(
        "quick-add/<uuid:pk>/category/",
        QuickAddCategoryView.as_view(),
        name="quick-add-category",
    ),
    path("module-flags/", ModuleFlagsView.as_view(), name="module-flags"),
    path("ai/status/", AIStatusView.as_view(), name="ai-status"),
    path("ai/receipt/", ReceiptScanView.as_view(), name="ai-receipt"),
    path("ai/statement/", StatementScanView.as_view(), name="ai-statement"),
    path("ai/parse/", ParseTextView.as_view(), name="ai-parse"),
    path("ai/voice/", VoiceParseView.as_view(), name="ai-voice"),
    path("ai/chat/", ChatView.as_view(), name="ai-chat"),
    path(
        "notification-preferences/",
        NotificationPreferenceView.as_view(),
        name="notification-preferences",
    ),
    path("billing/me/", MyPlanView.as_view(), name="billing-me"),
    path("billing/checkout/", CheckoutView.as_view(), name="billing-checkout"),
    path("billing/cancel/", CancelSubscriptionView.as_view(), name="billing-cancel"),
    path("billing/redeem/", RedeemPromoCodeView.as_view(), name="billing-redeem"),
    path("billing/trial/", StartTrialView.as_view(), name="billing-trial"),
    path("billing/webhooks/wompi/", WompiWebhookView.as_view(), name="billing-webhook-wompi"),
    *api_v1_router,
]

urlpatterns = [
    path("healthz/", lambda _request: JsonResponse({"status": "ok"}), name="healthz"),
    path("admin/", admin.site.urls),
    # Docs técnicas privadas (staff-only, mismo login que /admin/) -- ver
    # apps/common/docs_views.py y docs/reference/*.md.
    path("docs/", docs_views.docs_index, name="docs-index"),
    path("docs/changelog/", docs_views.docs_changelog, name="docs-changelog"),
    path("docs/<slug:slug>/", docs_views.docs_page, name="docs-page"),
    path("api/v1/", include((api_v1_patterns, "v1"), namespace="v1")),
    # Esquema OpenAPI + Swagger UI
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path(
        "api/docs/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path("api/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
]
