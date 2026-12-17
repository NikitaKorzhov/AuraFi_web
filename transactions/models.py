from datetime import date, datetime, time

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class Category(models.Model):
    """Categories: food, transport, entertainment, etc. — a shared catalog,
    not scoped to any one user (mirrors AuraFi's console-app `categories`
    table, which is also a shared catalog read by every user).

    Each category belongs to exactly one transaction type — income
    categories (salary, freelance, ...) and expense categories (food,
    transport, ...) are kept as two separate, independently editable
    lists so a transaction only ever offers categories that make sense
    for the type the user picked."""

    TYPE_CHOICES = [
        ("income", "Income"),
        ("expense", "Expense"),
    ]

    name = models.CharField(max_length=50)
    category_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default="expense")
    description = models.TextField(blank=True)
    icon = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Category"
        verbose_name_plural = "Categories"
        ordering = ["category_type", "name"]
        unique_together = ["name", "category_type"]

    def __str__(self):
        return self.name


class Transaction(models.Model):
    TYPE_CHOICES = [
        ("income", "Income"),
        ("expense", "Expense"),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="transactions",
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        related_name="transactions",
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Amount in hryvnias",
    )
    transaction_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    date = models.DateField()
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    occurred_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        help_text="Exact moment this transaction happened, when known (bank "
                   "push conversion sets this to the push's real received_at "
                   "timestamp). Falls back to midnight of `date` for manual "
                   "entries, which have no time-of-day input. Exists so the "
                   "list can be ordered by date AND time, not just by day — "
                   "`created_at` alone is insertion order, not event time, "
                   "and can disagree with it for backfilled/edited rows.",
    )

    class Meta:
        verbose_name = "Transaction"
        verbose_name_plural = "Transactions"
        # "-date" alone ties on same-day transactions (common: several
        # bank pushes in one day), and Postgres gives no guarantee on the
        # order of tied rows without an explicit tiebreaker. "-occurred_at"
        # carries both date and time of the real event (see save()), so it
        # alone is enough for same-day ordering; "-created_at" is only a
        # last-resort tiebreak for the rare case of two rows with the exact
        # same occurred_at (e.g. several manual entries on one day with no
        # time info at all).
        ordering = ["-occurred_at", "-created_at"]
        indexes = [
            models.Index(fields=["user", "-date"]),
            models.Index(fields=["transaction_type"]),
        ]

    def __str__(self):
        return f"{self.user.username} - {self.amount} ₴ ({self.get_transaction_type_display()})"

    def clean(self):
        if self.amount is not None and self.amount <= 0:
            raise ValidationError("Amount must be greater than zero")
        if self.transaction_type == "expense" and self.amount is not None and self.amount > 100000:
            raise ValidationError("Suspiciously large expense: more than 100,000 ₴")

    def save(self, *args, **kwargs):
        self.clean()
        # Keep occurred_at in sync with `date`: unset on first save, or
        # stale after `date` was edited (e.g. via the transaction edit
        # form) without a matching, more precise occurred_at — in both
        # cases midnight of `date` is the best available time. A value
        # that already agrees with `date` (set explicitly to a push's
        # real received_at by try_convert_to_transaction) is left alone.
        if self.date is not None:
            local_date = timezone.localtime(self.occurred_at).date() if self.occurred_at else None
            if local_date != self.date:
                self.occurred_at = timezone.make_aware(datetime.combine(self.date, time.min))
        super().save(*args, **kwargs)

    @classmethod
    def get_monthly_stats(cls, user, month, year):
        """Income/expense/balance totals for `user` in a given month+year —
        same shape as AuraFi's console-app monthly report."""
        transactions = cls.objects.filter(user=user, date__month=month, date__year=year)
        income = transactions.filter(transaction_type="income").aggregate(
            total=models.Sum("amount")
        )["total"] or 0
        expense = transactions.filter(transaction_type="expense").aggregate(
            total=models.Sum("amount")
        )["total"] or 0
        return {"income": income, "expense": expense, "balance": income - expense}

    @classmethod
    def get_by_category(cls, user):
        """Total expenses per category for `user`, highest spend first."""
        return (
            cls.objects.filter(user=user, transaction_type="expense")
            .values("category__name")
            .annotate(total=models.Sum("amount"))
            .order_by("-total")
        )

    @classmethod
    def get_expense_stats(cls, user):
        """Average expense, the single highest-spend category, and how many
        income vs. expense transactions `user` has — one `.aggregate()` /
        `.annotate()` call each, no looping in Python."""
        avg_expense = cls.objects.filter(user=user, transaction_type="expense").aggregate(
            avg=models.Avg("amount")
        )["avg"]
        top_category = cls.get_by_category(user).first()
        counts = cls.objects.filter(user=user).aggregate(
            income_count=models.Count("id", filter=models.Q(transaction_type="income")),
            expense_count=models.Count("id", filter=models.Q(transaction_type="expense")),
        )
        return {
            "avg_expense": avg_expense,
            "top_category": top_category["category__name"] if top_category else None,
            "income_count": counts["income_count"],
            "expense_count": counts["expense_count"],
        }


class Budget(models.Model):
    """A spending limit on one category, per user — mirrors AuraFi's
    console-app `budgets` table (which has no concept of an income budget;
    the same restriction isn't enforced here at the model level, same as the
    homework spec, since the admin/UI layer is responsible for only ever
    offering expense categories when creating a budget).

    Three periods are supported:
    - "monthly": applies to one `month` + `year`.
    - "yearly": applies to a whole `year` (`month` is unused/null).
    - "permanent": a standing default for this category, re-evaluated
      against the *current* month every time (it resets each month, same
      as a monthly budget would) — but only when no monthly budget for the
      current month, or yearly budget for the current year, already
      covers this category. If one does, the permanent budget steps aside
      (`get_spent()` returns 0) rather than double-tracking the same
      spending under two limits at once.
    """

    PERIOD_CHOICES = [
        ("monthly", "Monthly"),
        ("yearly", "Yearly"),
        ("permanent", "Permanent"),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="budgets")
    category = models.ForeignKey(Category, on_delete=models.CASCADE)
    period_type = models.CharField(max_length=10, choices=PERIOD_CHOICES, default="monthly")
    month = models.IntegerField(null=True, blank=True)
    year = models.IntegerField(null=True, blank=True)
    limit = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Maximum spending limit for the period",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Budget"
        verbose_name_plural = "Budgets"
        unique_together = ["user", "category", "period_type", "month", "year"]
        ordering = ["-year", "-month"]

    def __str__(self):
        if self.period_type == "monthly":
            period = f"{self.month}/{self.year}"
        elif self.period_type == "yearly":
            period = str(self.year)
        else:
            period = "permanent"
        return f"{self.user.username} - {self.category} ({period}): {self.limit} ₴"

    def is_deferred(self):
        """True for a "permanent" budget when a monthly budget for the
        current month, or a yearly budget for the current year, already
        covers this category — in which case this budget steps aside."""
        if self.period_type != "permanent":
            return False
        today = date.today()
        return Budget.objects.filter(user=self.user, category=self.category).filter(
            models.Q(period_type="monthly", month=today.month, year=today.year)
            | models.Q(period_type="yearly", year=today.year)
        ).exists()

    def get_spent(self):
        """How much has already been spent in this category over the budget's period."""
        qs = Transaction.objects.filter(
            user=self.user,
            category=self.category,
            transaction_type="expense",
        )
        if self.period_type == "monthly":
            qs = qs.filter(date__month=self.month, date__year=self.year)
        elif self.period_type == "yearly":
            qs = qs.filter(date__year=self.year)
        else:
            if self.is_deferred():
                return 0
            today = date.today()
            qs = qs.filter(date__month=today.month, date__year=today.year)
        spent = qs.aggregate(total=models.Sum("amount"))["total"] or 0
        return spent

    def get_remaining(self):
        """How much is left to spend before hitting the limit."""
        return self.limit - self.get_spent()

    def is_exceeded(self):
        return self.get_spent() > self.limit


class Account(models.Model):
    """A bank account or wallet, e.g. 'Card' or 'Cash'."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="accounts")
    name = models.CharField(max_length=100)
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default="UAH")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Account"
        verbose_name_plural = "Accounts"
        ordering = ["name"]

    def __str__(self):
        return f"{self.user.username} - {self.name} ({self.balance} {self.currency})"


class DevicePing(models.Model):
    """Last known heartbeat from the user's phone app. One row per user —
    only the latest ping matters for the is_stale check (see
    api_views._is_ping_stale); full history lives in DevicePingLog."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="device_ping")
    last_ping_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user.username} - last ping {self.last_ping_at}"


class DevicePingLog(models.Model):
    """One row per POST /api/ping/ call — unlike DevicePing (which only
    ever holds the single latest timestamp), this keeps the full
    history so the "Pings" page can show it as a table, with gaps
    between consecutive pings visible instead of only inferable from
    whatever push happened to arrive while the phone was offline."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="ping_logs")
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Device ping log"
        verbose_name_plural = "Device ping logs"
        ordering = ["-received_at"]

    def __str__(self):
        return f"{self.user.username} - ping at {self.received_at}"


class BankPush(models.Model):
    """A raw bank push notification forwarded here from the user's phone.
    Parsing the amount out of `body` into a `Transaction` is a later step."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="bank_pushes")
    app_package = models.CharField(
        max_length=150,
        blank=True,
        help_text="Package of the app that posted the notification, e.g. com.privatbank24",
    )
    title = models.CharField(max_length=255, blank=True)
    body = models.TextField()
    is_stale = models.BooleanField(
        default=False,
        help_text="True if the phone's ping was overdue when this push arrived",
    )
    is_untrusted_source = models.BooleanField(
        default=False,
        help_text="True if app_package wasn't found in TrustedBank when this push arrived",
    )
    idempotency_key = models.CharField(
        max_length=128,
        help_text="Client-generated id for this notification event, unchanged on retry "
                   "(e.g. a UUID the phone app generates once per notification and resends "
                   "unchanged if the request times out) — lets the server detect a retried "
                   "push after a network failure and avoid storing it twice.",
    )
    # Plain ForeignKey, not OneToOneField: a *real* duplicate push (same
    # content, different idempotency_key — confirmed to happen, see
    # docs/push_to_transaction_parser_plan.md) must link to the SAME
    # Transaction as the push it duplicates, not fail to save or spawn
    # a second transaction for one real event.
    transaction = models.ForeignKey(
        Transaction,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="source_pushes",
        help_text="Set once this push has been successfully parsed into a Transaction "
                   "(or recognized as a duplicate of an already-converted push).",
    )
    parse_note = models.CharField(
        max_length=255,
        blank=True,
        help_text="Short diagnostic from the parser — why this push "
                   "wasn't converted, or a note about how it was.",
    )
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Bank push"
        verbose_name_plural = "Bank pushes"
        ordering = ["-received_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "idempotency_key"],
                name="unique_push_per_user_idempotency_key",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "-received_at"]),
        ]

    def __str__(self):
        return f"{self.user.username} - {self.app_package or 'unknown'}: {self.title or self.body[:40]}"


class AccountBalanceSnapshot(models.Model):
    """Last known balance per (user, app_package, account hint) — the
    only way to tell income from expense for banks (like Monobank)
    whose push doesn't state the sign explicitly. Updated after every
    successfully parsed push from that account."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    app_package = models.CharField(max_length=150)
    account_hint = models.CharField(
        max_length=50,
        help_text="Masked card/account number extracted from the push "
                   "body, e.g. 516874******5500 — falls back to "
                   "app_package alone if the body has no such pattern.",
    )
    balance = models.DecimalField(max_digits=12, decimal_places=2)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Account balance snapshot"
        verbose_name_plural = "Account balance snapshots"
        unique_together = ["user", "app_package", "account_hint"]

    def __str__(self):
        return f"{self.user.username} - {self.app_package} ({self.account_hint}): {self.balance}"


class TrustedBank(models.Model):
    """A bank whose push notifications the phone app should capture and
    forward. A shared catalog, like Category — not scoped to one user."""

    name = models.CharField(max_length=100)
    app_package = models.CharField(
        max_length=150,
        unique=True,
        help_text="Android package the notification comes from, e.g. com.privatbank24",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Trusted bank"
        verbose_name_plural = "Trusted banks"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.app_package})"


class MerchantCategoryRule(models.Model):
    """Maps a merchant-name pattern (as it appears in a bank push's
    description — e.g. "Фора") to a Category, so the push parser can
    auto-categorize common purchases instead of leaving every
    auto-created Transaction "Uncategorized". Matching is a
    case-insensitive substring check (see push_parsing.guess_category),
    so case/register variants of the same spelling need only one row —
    but a different transliteration or form of the same merchant name
    (e.g. "сільпо" vs "silpo") needs its own row."""

    merchant_pattern = models.CharField(
        max_length=100,
        unique=True,
        help_text="Case-insensitive substring matched against a push's "
                   "description, e.g. 'фора', 'fora', 'сільпо'.",
    )
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name="merchant_rules")

    class Meta:
        verbose_name = "Merchant category rule"
        verbose_name_plural = "Merchant category rules"
        ordering = ["merchant_pattern"]

    def __str__(self):
        return f"{self.merchant_pattern} → {self.category.name}"
