"""Re-run guess_category() against already-converted push-derived
transactions that are still "Uncategorized" — for when a new
MerchantCategoryRule is added after those transactions were created
(e.g. seeding "Фора"/"Сільпо"/"АТБ" -> Food once real purchases from
those chains already exist as transactions).

Deliberately scoped to source_pushes__isnull=False: only transactions
that came from a bank push are touched. A manually-entered transaction
(no source_pushes at all) is never guessed at or modified here.

    python manage.py recategorize_push_transactions
"""

from django.core.management.base import BaseCommand

from transactions.models import Transaction
from transactions.push_parsing import guess_category


class Command(BaseCommand):
    help = "Re-categorize push-derived transactions using the current MerchantCategoryRule table."

    def handle(self, *args, **options):
        candidates = Transaction.objects.filter(
            category__isnull=True, source_pushes__isnull=False,
        ).distinct()
        total = candidates.count()
        updated = 0

        for txn in candidates:
            category = guess_category(txn.description)
            if category is not None:
                txn.category = category
                txn.save(update_fields=["category"])
                updated += 1

        self.stdout.write(self.style.SUCCESS(f"Checked {total} uncategorized push transaction(s), updated {updated}."))
