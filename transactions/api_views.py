from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import filters, serializers as drf_serializers
from rest_framework import status, viewsets
from rest_framework.authentication import TokenAuthentication
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication

from .models import BankPush, Budget, Category, DevicePing, DevicePingLog, Transaction, TrustedBank
from .permissions import IsOwner
from .push_parsing import try_convert_to_transaction
from .serializers import (
    BankPushSerializer,
    BudgetSerializer,
    CategorySerializer,
    StatisticsSerializer,
    TransactionSerializer,
    TrustedBankSerializer,
)

# ДЗ 47: JWT accepted everywhere Token auth already is — added to this
# shared list (TokenAuthentication stays first) rather than relying on
# DRF's DEFAULT_AUTHENTICATION_CLASSES, because every view below
# already sets authentication_classes explicitly; DRF only falls back
# to the global default when a view defines none at all, so changing
# only settings.py would silently do nothing here.
TOKEN_OR_JWT_AUTH = [TokenAuthentication, JWTAuthentication]


class LoginRateThrottle(AnonRateThrottle):
    scope = "login"


class _TokenResponseSerializer(drf_serializers.Serializer):
    """Documents the shape of ThrottledObtainAuthToken's response for
    Swagger — DRF's built-in ObtainAuthToken returns a plain dict, not
    a serializer, so drf-spectacular has nothing to introspect without
    this."""

    token = drf_serializers.CharField(
        help_text="Send as 'Authorization: Token <token>' on every other endpoint."
    )


@extend_schema_view(
    post=extend_schema(
        # request body left undeclared on purpose: ObtainAuthToken already
        # sets serializer_class = AuthTokenSerializer (username/password),
        # which drf-spectacular introspects on its own.
        responses=_TokenResponseSerializer,
        description="Obtain an auth token for the phone app. Rate-limited to 5/min per IP. "
                     "Legacy — kept because the Android app already depends on it in "
                     "production (Homework 45); new integrations should prefer "
                     "POST /api/token/ (JWT, Homework 47) instead.",
    )
)
class ThrottledObtainAuthToken(ObtainAuthToken):
    """Same as DRF's obtain_auth_token, but rate-limited per IP — the
    plain version has no throttling at all, so a password could otherwise
    be brute-forced without limit."""

    throttle_classes = [LoginRateThrottle]


class _PingResponseSerializer(drf_serializers.Serializer):
    last_ping_at = drf_serializers.DateTimeField()


class DevicePingAPIView(APIView):
    """The phone calls this periodically (e.g. every 5 min, see
    settings.PUSH_PING_INTERVAL_SECONDS) to prove it's still forwarding
    pushes."""

    authentication_classes = TOKEN_OR_JWT_AUTH
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        responses=_PingResponseSerializer,
        description="Record that the phone is still alive and forwarding pushes.",
    )
    def post(self, request):
        # NB: update_or_create(..., defaults={}) would be a no-op here — Django's
        # save() short-circuits when update_fields is an empty set, so an
        # *existing* DevicePing would never get its last_ping_at touched after
        # the first ping. get_or_create + an unconditional .save() avoids that:
        # .save() with no update_fields always re-evaluates auto_now fields.
        ping, created = DevicePing.objects.get_or_create(user=request.user)
        # Captured BEFORE .save() below bumps it — this is what decides
        # whether *this* call is a duplicate of the previous one.
        previous_last_ping_at = None if created else ping.last_ping_at
        if not created:
            ping.save()

        # Real client behavior (see settings.PUSH_PING_DEDUP_WINDOW_SECONDS):
        # the phone's NotificationListenerService can fire an extra ping on
        # an Android-triggered listener rebind, moments after the regularly
        # scheduled one — not a second genuine heartbeat. DevicePing above
        # still advances either way (closer timestamp only helps the
        # is_stale check); only the history row is suppressed, so the
        # "Pings" page doesn't show a confusing pair of near-identical rows.
        dedup_window = timedelta(seconds=settings.PUSH_PING_DEDUP_WINDOW_SECONDS)
        is_duplicate = previous_last_ping_at is not None and timezone.now() - previous_last_ping_at < dedup_window
        if not is_duplicate:
            DevicePingLog.objects.create(user=request.user)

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
    authentication_classes = TOKEN_OR_JWT_AUTH
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses=BankPushSerializer(many=True),
        description="List the authenticated user's bank pushes (most recent 200), newest first.",
    )
    def get(self, request):
        pushes = BankPush.objects.filter(user=request.user)[:200]
        return Response(BankPushSerializer(pushes, many=True).data)

    @extend_schema(
        request=BankPushSerializer,
        responses={
            201: BankPushSerializer,
            200: BankPushSerializer,  # same idempotency_key as an existing push -> that push, not a new one
        },
        description="Submit a bank push. Idempotent on (user, idempotency_key): a retry with the "
                     "same key returns the already-stored push (200) instead of creating a duplicate "
                     "(201 on first submission).",
    )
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

    authentication_classes = TOKEN_OR_JWT_AUTH
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses=TrustedBankSerializer(many=True),
        description="List every trusted bank (global catalog, not user-scoped) — "
                    "which Android app packages the phone should forward pushes from.",
    )
    def get(self, request):
        banks = TrustedBank.objects.all()
        return Response(TrustedBankSerializer(banks, many=True).data)


class StatisticsAPIView(APIView):
    """ДЗ 45, додаткове завдання: `GET /api/statistics/` — counts and
    totals for the authenticated user, in the same spirit as the
    homework's own posts/users/comments example. Scoped per user (not
    global) since every model here already is: a shared global count
    would leak how much every other user of this app is spending."""

    authentication_classes = TOKEN_OR_JWT_AUTH
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses=StatisticsSerializer,
        description="Transaction/bank-push counts and income/expense totals for the current user.",
    )
    def get(self, request):
        transactions = Transaction.objects.filter(user=request.user)
        totals = transactions.aggregate(
            total_income=Sum("amount", filter=Q(transaction_type="income")),
            total_expense=Sum("amount", filter=Q(transaction_type="expense")),
        )
        pushes = BankPush.objects.filter(user=request.user)

        data = {
            "transactions": transactions.count(),
            "income_transactions": transactions.filter(transaction_type="income").count(),
            "expense_transactions": transactions.filter(transaction_type="expense").count(),
            "total_income": totals["total_income"] or 0,
            "total_expense": totals["total_expense"] or 0,
            "categorized_transactions": transactions.filter(category__isnull=False).count(),
            "uncategorized_transactions": transactions.filter(category__isnull=True).count(),
            "bank_pushes": pushes.count(),
            "converted_pushes": pushes.filter(transaction__isnull=False).count(),
            "trusted_banks": TrustedBank.objects.count(),
        }
        return Response(StatisticsSerializer(data).data)


class CategoryViewSet(viewsets.ModelViewSet):
    """ДЗ 46 — full CRUD via ModelViewSet + DefaultRouter (see
    api_urls.py), as opposed to the hand-written APIView classes
    above (ДЗ 45's style). Global catalog, like TrustedBank — no
    per-user scoping needed."""

    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    authentication_classes = TOKEN_OR_JWT_AUTH
    permission_classes = [IsAuthenticated]


class TransactionViewSet(viewsets.ModelViewSet):
    authentication_classes = TOKEN_OR_JWT_AUTH
    # ДЗ47: IsOwner is the explicit "custom owner permission" the
    # rubric asks for, on top of (not instead of) get_queryset()'s
    # scoping below — see IsOwner's own docstring for why both stay.
    permission_classes = [IsAuthenticated, IsOwner]
    serializer_class = TransactionSerializer
    # Only here for drf-spectacular's schema introspection (pk field
    # type) — get_queryset() below is what every real request actually
    # uses, and always scoped to request.user.
    queryset = Transaction.objects.all()

    # ДЗ 47: DjangoFilterBackend replaces the hand-written
    # get_queryset() filtering ДЗ 46 had (?transaction_type=,
    # ?category=) — same two query params, same behavior, but
    # declared instead of hand-rolled. Two wins that manual filtering
    # in get_queryset() couldn't give for free: (1) drf-spectacular
    # can only see filter params it can introspect from a backend's
    # declared fields, not from a bare request.query_params.get(...)
    # call, so these now actually show up as documented query params
    # in Swagger; (2) one less place to keep two filtering mechanisms
    # for the same fields in sync. OrderingFilter/SearchFilter (ДЗ 46
    # bonus) stay as they were — DjangoFilterBackend only replaces the
    # exact-match filtering, not sorting/search.
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, filters.SearchFilter]
    filterset_fields = ["transaction_type", "category"]
    ordering_fields = ["date", "amount"]
    search_fields = ["description"]

    def get_queryset(self):
        return Transaction.objects.filter(user=self.request.user).select_related("category")

    def perform_create(self, serializer):
        # ДЗ 46, завдання 6: user comes only from the authenticated
        # request, never from client input (TransactionSerializer
        # doesn't even expose a "user" field).
        serializer.save(user=self.request.user)

    @action(detail=True, methods=["post"])
    def categorize(self, request, pk=None):
        """ДЗ 46, завдання 4 (власний @action):
        POST /api/v2/transactions/{id}/categorize/ {"category": 3}
        (or {"category": null} to clear it back to Uncategorized)."""
        transaction_obj = self.get_object()
        category_id = request.data.get("category")
        category = get_object_or_404(Category, pk=category_id) if category_id else None

        if category and category.category_type != transaction_obj.transaction_type:
            return Response(
                {"category": f"'{category.name}' is a {category.get_category_type_display().lower()} "
                              f"category, not a match for a '{transaction_obj.transaction_type}' transaction."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        transaction_obj.category = category
        transaction_obj.save(update_fields=["category"])
        return Response(TransactionSerializer(transaction_obj).data)

    @action(detail=False, methods=["get"], url_path="monthly-report")
    def monthly_report(self, request):
        """ДЗ 47 (Проєкт 2, Advanced): income/expense/balance totals
        for one month, over the API. GET
        /api/v2/transactions/monthly-report/?month=12&year=2026
        (year optional, defaults to the current year). Not new
        business logic — Transaction.get_monthly_stats() already
        backs both the web report (/app/reports/<month>/, Homework
        38/39) and this; a third copy of the same query here would
        just be a third place to fix the same bug in."""
        month_param = request.query_params.get("month")
        if not month_param:
            return Response({"month": "Required."}, status=status.HTTP_400_BAD_REQUEST)

        year_param = request.query_params.get("year", timezone.now().year)
        try:
            month = int(month_param)
            year = int(year_param)
        except (TypeError, ValueError):
            return Response({"month": "Must be a number between 1 and 12."}, status=status.HTTP_400_BAD_REQUEST)

        if not 1 <= month <= 12:
            return Response({"month": "Must be between 1 and 12."}, status=status.HTTP_400_BAD_REQUEST)

        stats = Transaction.get_monthly_stats(request.user, month, year)
        return Response(stats)


class BudgetViewSet(viewsets.ModelViewSet):
    authentication_classes = TOKEN_OR_JWT_AUTH
    permission_classes = [IsAuthenticated, IsOwner]
    serializer_class = BudgetSerializer
    queryset = Budget.objects.all()  # schema introspection only, see TransactionViewSet

    def get_queryset(self):
        return Budget.objects.filter(user=self.request.user).select_related("category")

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=True, methods=["get"])
    def status(self, request, pk=None):
        """ДЗ 46, бонусний другий @action — не додає нової бізнес-логіки,
        лише виставляє назовні вже існуючі Budget.get_spent()/
        get_remaining()/is_exceeded()."""
        budget = self.get_object()
        return Response({
            "spent": budget.get_spent(),
            "remaining": budget.get_remaining(),
            "is_exceeded": budget.is_exceeded(),
        })
