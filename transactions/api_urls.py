from django.urls import path

from .api_views import ThrottledObtainAuthToken

urlpatterns = [
    path("auth/login/", ThrottledObtainAuthToken.as_view(), name="api-login"),
]
