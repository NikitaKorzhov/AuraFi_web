"""
URL configuration for aurafi_web project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

admin.site.site_header = "AuraFi Administration"
admin.site.site_title = "AuraFi Admin"
admin.site.index_title = "Manage categories, transactions, budgets and accounts"

urlpatterns = [
    path('admin/', admin.site.urls),
    # Minimal stopgap so @login_required has somewhere real to send regular
    # (non-staff) users — lesson 43 will likely replace this with a full
    # auth flow (registration, password reset, etc.).
    path(
        'accounts/login/',
        auth_views.LoginView.as_view(
            template_name='registration/login.html',
            redirect_authenticated_user=True,
            extra_context={'title': 'Log in', 'project_name': 'AuraFi'},
        ),
        name='login',
    ),
    path('accounts/logout/', auth_views.LogoutView.as_view(next_page='login'), name='logout'),
    path('', include('core.urls')),
    path('app/', include('transactions.urls')),
    path('api/', include('transactions.api_urls')),
    # ДЗ 45, Частина 4: OpenAPI schema + Swagger UI (drf-spectacular).
    # Routes/names follow the lesson's own convention exactly.
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    # ДЗ 47: JWT, ADDED alongside the existing Token auth (/api/auth/login/,
    # transactions/api_urls.py) — not a replacement. Every view that accepts
    # a token still lists TokenAuthentication first in its
    # authentication_classes (api_views.py); this just gives JWT-issued
    # Bearer tokens a second, independent way in, so the Android app's
    # existing "Authorization: Token <token>" contract is untouched.
    # Lives here (not transactions/api_urls.py) because it's project-wide
    # auth infrastructure, same reasoning as /accounts/login/ above, not a
    # domain resource.
    path('api/token/', TokenObtainPairView.as_view(), name='token-obtain-pair'),
    path('api/token/refresh/', TokenRefreshView.as_view(), name='token-refresh'),
]
