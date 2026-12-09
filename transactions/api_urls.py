from django.urls import path

from .api_views import (
    BankPushListCreateAPIView,
    DevicePingAPIView,
    StatisticsAPIView,
    ThrottledObtainAuthToken,
    TrustedBankListAPIView,
)

urlpatterns = [
    path("auth/login/", ThrottledObtainAuthToken.as_view(), name="api-login"),
    path("ping/", DevicePingAPIView.as_view(), name="device-ping"),
    path("pushes/", BankPushListCreateAPIView.as_view(), name="bank-push-list-create"),
    path("banks/", TrustedBankListAPIView.as_view(), name="trusted-bank-list"),
    path("statistics/", StatisticsAPIView.as_view(), name="api-statistics"),
]
