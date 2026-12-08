from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.throttling import AnonRateThrottle


class LoginRateThrottle(AnonRateThrottle):
    scope = "login"


class ThrottledObtainAuthToken(ObtainAuthToken):
    """Same as DRF's obtain_auth_token, but rate-limited per IP — the
    plain version has no throttling at all, so a password could otherwise
    be brute-forced without limit."""

    throttle_classes = [LoginRateThrottle]
