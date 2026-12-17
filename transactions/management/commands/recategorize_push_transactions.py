"""Re-run guess_category() against already-converted push-derived
transactions that are still "Uncategorized" — for when a new
MerchantCategoryRule is added after those transactions were created
(e.g. seeding "Фора"/"Сільпо"/"АТБ" -> Food once real purchases from
those chains already exist as transactions).

Deliberately scoped to source_pushes__isnull=False: only transactions
that came from a bank push are touched. A manually-entered transaction
(no source_pushes at all) is never guessed at or modified here.

Also re-derives `description` from the linked push's body before
guessing: some Monobank transactions predate the fix that made
parse_monobank() use the push's first body line (e.g. "Фора") instead
of a hardcoded "Monobank" placeholder, so their stored description has
nothing for guess_category() to match against. Re-deriving it here is
exactly the same "apply the current parser to old data" idea this
whole command exists for.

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
            source_push = txn.source_pushes.first()
            description = source_push.body.split("\n")[0] if source_push else txn.description

            category = guess_category(description)
            if category is not None:
                txn.category = category
                txn.description = description
                txn.save(update_fields=["category", "description"])
                updated += 1

        self.stdout.write(self.style.SUCCESS(f"Checked {total} uncategorized push transaction(s), updated {updated}."))
