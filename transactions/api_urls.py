from django.urls import path
from rest_framework.routers import DefaultRouter

from .api_views import (
    BankPushListCreateAPIView,
    BudgetViewSet,
    CategoryViewSet,
    DevicePingAPIView,
    StatisticsAPIView,
    ThrottledObtainAuthToken,
    TransactionViewSet,
    TrustedBankListAPIView,
)

urlpatterns = [
    path("auth/login/", ThrottledObtainAuthToken.as_view(), name="api-login"),
    path("ping/", DevicePingAPIView.as_view(), name="device-ping"),
    path("pushes/", BankPushListCreateAPIView.as_view(), name="bank-push-list-create"),
    path("banks/", TrustedBankListAPIView.as_view(), name="trusted-bank-list"),
    path("statistics/", StatisticsAPIView.as_view(), name="api-statistics"),
]

# ДЗ 46: full CRUD for the core domain models via ModelViewSet +
# DefaultRouter, registered here rather than in a separate api/urls.py
# — this module is already the project's one API urlconf (ДЗ 45).
# "v2/" just marks this as the newer, ViewSet-based layer, distinct in
# spirit from the hand-written APIViews above (ДЗ 45) — not a sign
# that /api/pushes/ etc. are versioned or deprecated.
router = DefaultRouter()
router.register("v2/transactions", TransactionViewSet, basename="api-transaction")
router.register("v2/categories", CategoryViewSet, basename="api-category")
router.register("v2/budgets", BudgetViewSet, basename="api-budget")

urlpatterns += router.urls
