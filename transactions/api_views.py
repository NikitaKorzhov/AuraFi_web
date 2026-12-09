from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from .models import BankPush, DevicePing, TrustedBank
from .push_parsing import try_convert_to_transaction
from .serializers import BankPushSerializer, TrustedBankSerializer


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


def _is_ping_stale(user):
    ping = DevicePing.objects.filter(user=user).first()
    if ping is None:
        return True
    timeout = timedelta(seconds=settings.PUSH_PING_TIMEOUT_SECONDS)
    return timezone.now() - ping.last_ping_at > timeout


def _is_untrusted_source(app_package):
    if not app_package:
        return True
    return not TrustedBank.objects.filter(app_package=app_package).exists()


class BankPushListCreateAPIView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        pushes = BankPush.objects.filter(user=request.user)[:200]
        return Response(BankPushSerializer(pushes, many=True).data)

    def post(self, request):
        serializer = BankPushSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        key = serializer.validated_data["idempotency_key"]

        # Check-then-insert: covers the common case (phone retries after a
        # timeout, no new request is in flight yet) with one extra query.
        existing = BankPush.objects.filter(user=request.user, idempotency_key=key).first()
        if existing is not None:
            return Response(BankPushSerializer(existing).data, status=status.HTTP_200_OK)

        try:
            # The inner atomic() block matters here, not just style: Model.save()
            # wraps its INSERT in transaction.mark_for_rollback_on_error(), which
            # marks the *enclosing* atomic block (if any — e.g. Django TestCase's
            # per-test wrapper, or ATOMIC_REQUESTS in production) as needing a
            # full rollback the instant the IntegrityError occurs, regardless of
            # whether we catch it right here. Without this nested atomic(), the
            # BankPush.objects.get(...) below would itself fail with
            # TransactionManagementError instead of returning the clean 200.
            with transaction.atomic():
                serializer.save(
                    user=request.user,
                    is_stale=_is_ping_stale(request.user),
                    is_untrusted_source=_is_untrusted_source(serializer.validated_data.get("app_package")),
                )
        except IntegrityError:
            # Safety net for the rare race (two near-simultaneous retries both
            # passed the check above) — the DB-level UniqueConstraint on
            # (user, idempotency_key) is what actually prevents the duplicate
            # row; this just turns that into a clean idempotent response
            # instead of a 500.
            existing = BankPush.objects.get(user=request.user, idempotency_key=key)
            return Response(BankPushSerializer(existing).data, status=status.HTTP_200_OK)

        # Пуш уже надійно збережений (atomic-блок вище завершився й
        # закомітив). Усе, що станеться далі в парсері, — опціональне
        # збагачення, яке не має права зачепити вже збережений пуш, що
        # б там не трапилось (try_convert_to_transaction ловить усе сама).
        try_convert_to_transaction(serializer.instance)

        # КРИТИЧНО: try_convert_to_transaction оновлює БД через
        # .filter(pk=...).update(...), а не через сам serializer.instance
        # — такий запит не торкається вже завантаженого в пам'ять
        # Python-об'єкта. Без explicit refresh серіалізована відповідь
        # показала б transaction=null, хоча в БД зв'язок уже є.
        serializer.instance.refresh_from_db(fields=["transaction"])

        return Response(serializer.data, status=status.HTTP_201_CREATED)


class TrustedBankListAPIView(APIView):
    """Read-only for the phone — the list itself is managed in the web UI
    (commit 7), not through this API."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        banks = TrustedBank.objects.all()
        return Response(TrustedBankSerializer(banks, many=True).data)
