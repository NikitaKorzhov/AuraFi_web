from rest_framework import serializers

from .models import BankPush, TrustedBank


class BankPushSerializer(serializers.ModelSerializer):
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
