from datetime import datetime, time

from django.db import migrations
from django.utils import timezone


def backfill_occurred_at(apps, schema_editor):
    Transaction = apps.get_model("transactions", "Transaction")
    BankPush = apps.get_model("transactions", "BankPush")

    for txn in Transaction.objects.filter(occurred_at__isnull=True):
        source_push = BankPush.objects.filter(transaction_id=txn.pk).order_by("received_at").first()
        txn.occurred_at = source_push.received_at if source_push else timezone.make_aware(
            datetime.combine(txn.date, time.min)
        )
        txn.save(update_fields=["occurred_at"])


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("transactions", "0014_alter_transaction_options_transaction_occurred_at"),
    ]

    operations = [
        migrations.RunPython(backfill_occurred_at, noop_reverse),
    ]
