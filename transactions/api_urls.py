from django.urls import path

from .api_views import DevicePingAPIView, ThrottledObtainAuthToken

urlpatterns = [
    path("auth/login/", ThrottledObtainAuthToken.as_view(), name="api-login"),
    path("ping/", DevicePingAPIView.as_view(), name="device-ping"),
]
