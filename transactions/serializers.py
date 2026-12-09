from rest_framework import serializers

from .models import BankPush, Transaction, TrustedBank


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
