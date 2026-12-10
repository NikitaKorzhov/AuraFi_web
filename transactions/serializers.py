from rest_framework import serializers

from .models import BankPush, Budget, Category, Transaction, TrustedBank


class LinkedTransactionSerializer(serializers.ModelSerializer):
    """Nested, read-only view of the Transaction a BankPush was
    converted into (ДЗ 45, Частина 3 — "вкладена серіалізація"):
    `BankPush.transaction` is a ForeignKey, and by default a
    ModelSerializer would render it as just the related row's id.
    Embedding this instead means a client reading `/api/pushes/`
    learns the resulting amount/type/category in the same response,
    without a second request to a Transaction endpoint (which doesn't
    exist — pushes are the only thing the phone app needs to read)."""

    category = serializers.CharField(source="category.name", default=None, read_only=True)

    class Meta:
        model = Transaction
        fields = ["id", "transaction_type", "amount", "date", "category", "description"]
        read_only_fields = fields


class BankPushSerializer(serializers.ModelSerializer):
    transaction = LinkedTransactionSerializer(read_only=True)

    class Meta:
        model = BankPush
        fields = [
            "id", "app_package", "title", "body", "idempotency_key",
            "is_stale", "is_untrusted_source", "transaction", "received_at",
        ]
        read_only_fields = ["id", "is_stale", "is_untrusted_source", "transaction", "received_at"]


class TrustedBankSerializer(serializers.ModelSerializer):
    class Meta:
        model = TrustedBank
        fields = ["id", "name", "app_package"]


class CategorySerializer(serializers.ModelSerializer):
    """ДЗ 46 — CategoryViewSet. Category is a shared, global catalog
    (not scoped to a user, see Category's own docstring), so unlike
    Transaction/Budget below there's no ownership to enforce here."""

    class Meta:
        model = Category
        fields = ["id", "name", "category_type", "description", "icon"]
        read_only_fields = ["id"]


class TransactionSerializer(serializers.ModelSerializer):
    """ДЗ 46 — TransactionViewSet. `user` is deliberately not a field:
    it's set in TransactionViewSet.perform_create() from the
    authenticated request, never taken from client input (same reason
    BankPushSerializer never exposes a client-settable `user`)."""

    class Meta:
        model = Transaction
        fields = ["id", "transaction_type", "category", "amount", "date", "description", "created_at"]
        read_only_fields = ["id", "created_at"]

    def validate_amount(self, value):
        # Mirrors TransactionForm.clean_amount() — Transaction.clean()
        # (called from Model.save()) would also catch this, but only
        # as an unhandled django.core.exceptions.ValidationError at
        # save() time, which DRF doesn't translate into a clean 400 on
        # its own (see validate() below for the same reasoning applied
        # to the expense cap).
        if value <= 0:
            raise serializers.ValidationError("Amount must be greater than zero")
        return value

    def validate(self, attrs):
        transaction_type = attrs.get("transaction_type", getattr(self.instance, "transaction_type", None))
        amount = attrs.get("amount", getattr(self.instance, "amount", None))
        category = attrs.get("category", getattr(self.instance, "category", None))

        if transaction_type == "expense" and amount is not None and amount > 100000:
            # Transaction.clean()'s own rule — duplicated here so a
            # client gets a 400 with a field error, not a 500 from an
            # uncaught ValidationError inside .save().
            raise serializers.ValidationError({"amount": "Suspiciously large expense: more than 100,000 ₴"})

        if transaction_type and category and category.category_type != transaction_type:
            # Mirrors TransactionForm.clean()'s cross-field check.
            raise serializers.ValidationError({
                "category": f"'{category.name}' is a {category.get_category_type_display().lower()} "
                            f"category, not a match for a '{transaction_type}' transaction.",
            })
        return attrs


class BudgetSerializer(serializers.ModelSerializer):
    """ДЗ 46 — BudgetViewSet. `user` excluded from fields for the same
    reason as TransactionSerializer above."""

    class Meta:
        model = Budget
        fields = ["id", "category", "period_type", "month", "year", "limit"]
        read_only_fields = ["id"]

    def validate_limit(self, value):
        if value <= 0:
            raise serializers.ValidationError("Limit must be greater than zero")
        return value

    def validate(self, attrs):
        period_type = attrs.get("period_type", getattr(self.instance, "period_type", None))
        month = attrs.get("month", getattr(self.instance, "month", None))
        year = attrs.get("year", getattr(self.instance, "year", None))

        if period_type == "monthly":
            if not month:
                raise serializers.ValidationError({"month": "Required for a monthly budget."})
            if not year:
                raise serializers.ValidationError({"year": "Required for a monthly budget."})
        elif period_type == "yearly":
            if not year:
                raise serializers.ValidationError({"year": "Required for a yearly budget."})
            attrs["month"] = None
        elif period_type == "permanent":
            attrs["month"] = None
            attrs["year"] = None

        # Mirrors BudgetForm's own documented gotcha: `user` isn't a
        # serializer field (set in perform_create()), so DRF's
        # auto-generated UniqueTogetherValidator for Budget's
        # unique_together = ["user", "category", "period_type", "month",
        # "year"] never fires — checked by hand instead, else a
        # duplicate hits the DB constraint directly as an unhandled
        # IntegrityError (500) instead of a clean 400.
        category = attrs.get("category", getattr(self.instance, "category", None))
        duplicates = Budget.objects.filter(
            user=self.context["request"].user, category=category,
            period_type=period_type, month=attrs.get("month"), year=attrs.get("year"),
        )
        if self.instance:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise serializers.ValidationError("A budget for this category and period already exists.")

        return attrs


class StatisticsSerializer(serializers.Serializer):
    """Shape of `GET /api/statistics/` (ДЗ 45, bonus task). A plain
    Serializer, not a ModelSerializer — the response aggregates counts
    across several models for the current user, not one row of one
    table."""

    transactions = serializers.IntegerField()
    income_transactions = serializers.IntegerField()
    expense_transactions = serializers.IntegerField()
    total_income = serializers.DecimalField(max_digits=12, decimal_places=2)
    total_expense = serializers.DecimalField(max_digits=12, decimal_places=2)
    categorized_transactions = serializers.IntegerField()
    uncategorized_transactions = serializers.IntegerField()
    bank_pushes = serializers.IntegerField()
    converted_pushes = serializers.IntegerField()
    trusted_banks = serializers.IntegerField()
