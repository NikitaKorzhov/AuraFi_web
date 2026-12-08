from rest_framework.authentication import TokenAuthentication
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from .models import DevicePing


class LoginRateThrottle(AnonRateThrottle):
    scope = "login"


class ThrottledObtainAuthToken(ObtainAuthToken):
    """Same as DRF's obtain_auth_token, but rate-limited per IP — the
    plain version has no throttling at all, so a password could otherwise
    be brute-forced without limit."""

    throttle_classes = [LoginRateThrottle]


class DevicePingAPIView(APIView):
    """The phone calls this periodically (e.g. every 5 min, see
    settings.PUSH_PING_INTERVAL_SECONDS) to prove it's still forwarding
    pushes."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # NB: update_or_create(..., defaults={}) would be a no-op here — Django's
        # save() short-circuits when update_fields is an empty set, so an
        # *existing* DevicePing would never get its last_ping_at touched after
        # the first ping. get_or_create + an unconditional .save() avoids that:
        # .save() with no update_fields always re-evaluates auto_now fields.
        ping, created = DevicePing.objects.get_or_create(user=request.user)
        if not created:
            ping.save()
        return Response({"last_ping_at": ping.last_ping_at})
