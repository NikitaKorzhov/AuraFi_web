"""Backfill/periodic sweep: attempt to convert every not-yet-processed
bank push into a Transaction, using the exact same logic the real-time
path (POST /api/pushes/) uses.

Naturally idempotent — a push that already has a `transaction` is
excluded from the query below, so running this repeatedly (manually,
or on a schedule such as a systemd timer) never re-processes a push
that's already been handled.

    python manage.py parse_pending_pushes
"""

from django.core.management.base import BaseCommand

from transactions.models import BankPush
from transactions.push_parsing import try_convert_to_transaction


class Command(BaseCommand):
    help = "Attempt to convert pending bank pushes into transactions."

    def handle(self, *args, **options):
        # Explicit ascending order is NOT optional here: BankPush.Meta.ordering
        # is ["-received_at"] (newest first, right for the UI list), but the
        # Monobank balance-diff parser is inherently order-dependent — each
        # push compares against the *previous* known balance. Processing
        # newest-first would read tomorrow's balance as yesterday's baseline
        # and misclassify income vs. expense. Caught by
        # ParsePendingPushesCommandTests.test_real_production_sequence_via_the_command.
        pending = BankPush.objects.filter(
            transaction__isnull=True, is_untrusted_source=False,
        ).order_by("received_at")
        total = pending.count()
        converted = 0

        for push in pending:
            try_convert_to_transaction(push)
            push.refresh_from_db(fields=["transaction"])
            if push.transaction_id is not None:
                converted += 1

        self.stdout.write(self.style.SUCCESS(f"Processed {total} pending push(es), converted {converted}."))
