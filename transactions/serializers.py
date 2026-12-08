from rest_framework import serializers

from .models import BankPush


class BankPushSerializer(serializers.ModelSerializer):
    class Meta:
        model = BankPush
        fields = ["id", "app_package", "title", "body", "idempotency_key", "is_stale", "received_at"]
        read_only_fields = ["id", "is_stale", "received_at"]
