import time
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token

from .api_views import TransactionViewSet
from .forms import BudgetForm, TrustedBankForm
from .models import (
    AccountBalanceSnapshot,
    BankPush,
    Budget,
    Category,
    DevicePing,
    DevicePingLog,
    MerchantCategoryRule,
    Transaction,
    TrustedBank,
)
from .permissions import IsOwner
from .push_parsing import (
    ParsedPush,
    guess_category,
    parse_monobank,
    parse_privatbank,
    try_convert_to_transaction,
    try_parse_push,
)

TODAY = date.today()
LAST_YEAR = date(TODAY.year - 1, TODAY.month, 1)


class TransactionOrderingTests(TestCase):
    """Default ordering must be fully chronological by date AND time,
    not just by day — "-date" alone ties on same-day rows (confirmed
    on prod: 8 transactions sharing one date), and even "-created_at"
    as a tiebreaker is only insertion order, not real event time.
    `occurred_at` carries the real timestamp (exact for push-derived
    transactions, midnight-of-`date` for manual ones with no
    time-of-day input) and is what ordering actually uses."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")

    def _txn(self, on_date, **overrides):
        defaults = {
            "user": self.user, "transaction_type": "expense",
            "amount": Decimal("1.00"), "date": on_date, "description": "",
        }
        defaults.update(overrides)
        return Transaction.objects.create(**defaults)

    def test_manual_entry_defaults_occurred_at_to_midnight_of_its_date(self):
        txn = self._txn(TODAY)
        self.assertEqual(timezone.localtime(txn.occurred_at).date(), TODAY)
        self.assertEqual(timezone.localtime(txn.occurred_at).time(), time_of_day.min)

    def test_same_day_manual_entries_with_no_time_info_order_newest_created_first(self):
        first = self._txn(TODAY, description="first")
        second = self._txn(TODAY, description="second")
        third = self._txn(TODAY, description="third")

        ordered = list(Transaction.objects.filter(user=self.user))

        self.assertEqual(ordered, [third, second, first])

    def test_different_dates_still_sort_by_date_before_created_at(self):
        """A manual entry backdated to an earlier date must sort under
        that date, never ahead of same-day transactions just because it
        was created later (real prod case: a manual 92000₴ entry dated
        2026-12-04, created after push-derived transactions dated
        2026-12-09)."""
        older = self._txn(TODAY - timedelta(days=5), description="older")
        newer = self._txn(TODAY, description="newer")

        ordered = list(Transaction.objects.filter(user=self.user))

        self.assertEqual(ordered, [newer, older])

    def test_same_day_push_derived_transactions_order_by_real_time_not_creation_order(self):
        """The actual bug report: two transactions dated the same day
        must sort by the real time they happened, not by whatever order
        rows happened to be created/backfilled in. Create the later-in-
        the-day push first and the earlier-in-the-day push second —
        correct output still puts the later time on top."""
        evening = timezone.make_aware(datetime.combine(TODAY, time_of_day(18, 0)))
        morning = timezone.make_aware(datetime.combine(TODAY, time_of_day(9, 0)))

        evening_txn = self._txn(TODAY, description="evening", occurred_at=evening)
        morning_txn = self._txn(TODAY, description="morning", occurred_at=morning)

        ordered = list(Transaction.objects.filter(user=self.user))

        self.assertEqual(ordered, [evening_txn, morning_txn])

    def test_editing_the_date_resets_occurred_at_to_midnight_of_the_new_date(self):
        """A transaction edited to a different date has no new
        time-of-day to offer either — occurred_at must follow the date
        change rather than keep stranding the old time on a new day."""
        morning = timezone.make_aware(datetime.combine(TODAY, time_of_day(9, 0)))
        txn = self._txn(TODAY, occurred_at=morning)

        txn.date = TODAY - timedelta(days=1)
        txn.save()

        self.assertEqual(timezone.localtime(txn.occurred_at).date(), TODAY - timedelta(days=1))
        self.assertEqual(timezone.localtime(txn.occurred_at).time(), time_of_day.min)


class BudgetModelTests(TestCase):
    """Budget.get_spent() / is_deferred() — the period-type logic
    (monthly/yearly/permanent) found 2 real bugs during manual testing,
    so it's worth pinning down with real tests rather than relying on
    one-off manual checks."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.food, _ = Category.objects.get_or_create(name="Food", category_type="expense")

    def _spend(self, user, amount, on_date, category=None):
        return Transaction.objects.create(
            user=user,
            category=category or self.food,
            transaction_type="expense",
            amount=amount,
            date=on_date,
        )

    def test_monthly_budget_scopes_to_its_own_month_and_year(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=1000,
        )
        self._spend(self.user, 100, TODAY)
        self._spend(self.user, 9999, LAST_YEAR)  # a different month/year — must not count

        self.assertEqual(budget.get_spent(), Decimal("100"))

    def test_yearly_budget_scopes_to_the_whole_year(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly",
            year=TODAY.year, limit=5000,
        )
        self._spend(self.user, 100, TODAY)
        self._spend(self.user, 200, date(TODAY.year, 1, 1))
        self._spend(self.user, 9999, LAST_YEAR)  # outside this year

        self.assertEqual(budget.get_spent(), Decimal("300"))

    def test_permanent_budget_scopes_to_current_month_when_not_deferred(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        self._spend(self.user, 150, TODAY)
        self._spend(self.user, 9999, LAST_YEAR)  # a past period — must not count

        self.assertFalse(budget.is_deferred())
        self.assertEqual(budget.get_spent(), Decimal("150"))

    def test_permanent_budget_defers_to_a_monthly_budget_for_the_current_month(self):
        permanent = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=500,
        )
        self._spend(self.user, 150, TODAY)

        self.assertTrue(permanent.is_deferred())
        self.assertEqual(permanent.get_spent(), 0)

    def test_permanent_budget_defers_to_a_yearly_budget_for_the_current_year(self):
        permanent = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly",
            year=TODAY.year, limit=5000,
        )

        self.assertTrue(permanent.is_deferred())
        self.assertEqual(permanent.get_spent(), 0)

    def test_permanent_budget_not_deferred_by_a_monthly_budget_for_a_different_month(self):
        permanent = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        other_month = TODAY.month - 1 or 12
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=other_month, year=TODAY.year, limit=500,
        )

        self.assertFalse(permanent.is_deferred())

    def test_permanent_budget_is_scoped_per_user(self):
        """Another user's monthly budget on the same category must not
        defer my permanent budget."""
        permanent = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        Budget.objects.create(
            user=self.other_user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=500,
        )

        self.assertFalse(permanent.is_deferred())

    def test_permanent_not_deferred_by_a_monthly_budget_for_the_right_month_wrong_year(self):
        """A monthly budget for e.g. July *2020* must not defer a
        permanent budget just because the month number happens to match
        this July — the year has to match too."""
        permanent = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year - 1, limit=500,
        )

        self.assertFalse(permanent.is_deferred())

    def test_permanent_not_deferred_by_a_yearly_budget_for_a_different_year(self):
        permanent = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly",
            year=TODAY.year - 1, limit=5000,
        )

        self.assertFalse(permanent.is_deferred())

    def test_is_deferred_is_always_false_for_non_permanent_budgets(self):
        monthly = Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=1000,
        )
        yearly = Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly", year=TODAY.year, limit=1000,
        )
        self.assertFalse(monthly.is_deferred())
        self.assertFalse(yearly.is_deferred())

    def test_get_spent_ignores_income_transactions(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        Transaction.objects.create(
            user=self.user, category=self.food, transaction_type="income", amount=5000, date=TODAY,
        )
        self.assertEqual(budget.get_spent(), 0)

    def test_get_spent_ignores_a_different_category(self):
        other_category = Category.objects.create(name="Gadgets", category_type="expense")
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        self._spend(self.user, 300, TODAY, category=other_category)

        self.assertEqual(budget.get_spent(), 0)

    def test_get_spent_is_zero_with_no_transactions(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        self.assertEqual(budget.get_spent(), 0)

    def test_is_exceeded_and_remaining_at_exact_limit(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=Decimal("200"),
        )
        self._spend(self.user, 200, TODAY)

        self.assertEqual(budget.get_spent(), Decimal("200"))
        self.assertEqual(budget.get_remaining(), Decimal("0"))
        self.assertFalse(budget.is_exceeded())  # spending *equal to* the limit isn't "over"

    def test_is_exceeded_one_unit_over_the_limit(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=Decimal("200"),
        )
        self._spend(self.user, Decimal("200.01"), TODAY)

        self.assertTrue(budget.is_exceeded())
        self.assertEqual(budget.get_remaining(), Decimal("-0.01"))

    def test_deferred_permanent_budget_is_not_exceeded_even_with_overspending_elsewhere(self):
        """A deferred permanent budget reports 0 spent, so it must never
        show as exceeded no matter how much was actually spent."""
        permanent = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=Decimal("10"),
        )
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=Decimal("10000"),
        )
        self._spend(self.user, 9999, TODAY)

        self.assertTrue(permanent.is_deferred())
        self.assertFalse(permanent.is_exceeded())
        self.assertEqual(permanent.get_remaining(), permanent.limit)

    def test_str_representation_per_period_type(self):
        monthly = Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=6, year=2026, limit=1000,
        )
        yearly = Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly", year=2026, limit=1000,
        )
        permanent = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        self.assertIn("6/2026", str(monthly))
        self.assertIn("2026", str(yearly))
        self.assertNotIn("/", str(yearly))  # no month in a yearly budget's label
        self.assertIn("permanent", str(permanent))

    def test_deleting_a_category_cascades_to_its_budgets(self):
        """Budget.category uses on_delete=CASCADE — deleting a shared
        category (anyone can do this, see category_delete) silently wipes
        out every budget built on it, including other users'."""
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        self.food.delete()
        self.assertFalse(Budget.objects.filter(id=budget.id).exists())


class BudgetFormTests(TestCase):
    """BudgetForm — category is excluded from `user`, so Django's own
    validate_unique() silently skips the `unique_together` check entirely;
    without the manual check in clean(), a duplicate budget raises an
    unhandled IntegrityError (500) instead of a normal form error."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.food, _ = Category.objects.get_or_create(name="Food", category_type="expense")
        self.income_category = Category.objects.create(name="Paycheck", category_type="income")

    def _form(self, user, **data):
        payload = {"category": self.food.id, "limit": "500"}
        payload.update(data)
        return BudgetForm(payload, instance=Budget(user=user))

    def test_duplicate_monthly_budget_is_rejected_as_a_form_error_not_a_crash(self):
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=6, year=2026, limit=1000,
        )
        form = self._form(self.user, period_type="monthly", month="6", year="2026")

        self.assertFalse(form.is_valid())
        self.assertIn("already exists", str(form.errors))

    def test_duplicate_yearly_budget_is_rejected(self):
        Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly", year=2026, limit=1000,
        )
        form = self._form(self.user, period_type="yearly", year="2026")

        self.assertFalse(form.is_valid())

    def test_duplicate_permanent_budget_is_rejected(self):
        Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        form = self._form(self.user, period_type="permanent")

        self.assertFalse(form.is_valid())

    def test_different_period_types_on_the_same_category_do_not_conflict(self):
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly", month=6, year=2026, limit=1000,
        )
        Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly", year=2026, limit=5000,
        )

        form = self._form(self.user, period_type="permanent")
        self.assertTrue(form.is_valid(), form.errors)

    def test_two_different_users_can_have_the_same_period_and_category(self):
        other_user = User.objects.create_user("bob", password="pass12345")
        Budget.objects.create(
            user=other_user, category=self.food, period_type="monthly", month=6, year=2026, limit=1000,
        )

        form = self._form(self.user, period_type="monthly", month="6", year="2026")
        self.assertTrue(form.is_valid(), form.errors)

    def test_editing_a_budget_without_changing_its_key_fields_is_not_a_false_duplicate(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly", month=6, year=2026, limit=1000,
        )
        form = BudgetForm(
            {"category": self.food.id, "period_type": "monthly", "month": "6", "year": "2026", "limit": "1500"},
            instance=budget,
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_monthly_requires_month_and_year(self):
        form = self._form(self.user, period_type="monthly")
        self.assertFalse(form.is_valid())
        self.assertIn("month", form.errors)
        self.assertIn("year", form.errors)

    def test_yearly_requires_year_but_not_month(self):
        form = self._form(self.user, period_type="yearly")
        self.assertFalse(form.is_valid())
        self.assertIn("year", form.errors)
        self.assertNotIn("month", form.errors)

    def test_yearly_submission_clears_a_stray_month_value(self):
        form = self._form(self.user, period_type="yearly", year="2026", month="6")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["month"])

    def test_permanent_submission_clears_stray_month_and_year(self):
        form = self._form(self.user, period_type="permanent", month="6", year="2026")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["month"])
        self.assertIsNone(form.cleaned_data["year"])

    def test_limit_must_be_positive(self):
        form = self._form(self.user, period_type="permanent", limit="0")
        self.assertFalse(form.is_valid())
        self.assertIn("limit", form.errors)

    def test_category_field_only_offers_expense_categories(self):
        form = BudgetForm(instance=Budget(user=self.user))
        self.assertIn(self.food, form.fields["category"].queryset)
        self.assertNotIn(self.income_category, form.fields["category"].queryset)

    def test_year_out_of_range_is_rejected(self):
        form = self._form(self.user, period_type="yearly", year="1")
        self.assertFalse(form.is_valid())
        self.assertIn("year", form.errors)

    def test_year_far_in_the_future_is_rejected(self):
        form = self._form(self.user, period_type="yearly", year="99999")
        self.assertFalse(form.is_valid())
        self.assertIn("year", form.errors)

    def test_month_out_of_range_is_rejected(self):
        """The <select> widget only ever renders 1-12, but the underlying
        form field is a plain IntegerField — nothing but clean_month()
        stops a crafted POST with month=13 (or 0) from getting through."""
        form = self._form(self.user, period_type="monthly", month="13", year="2026")
        self.assertFalse(form.is_valid())
        self.assertIn("month", form.errors)

        form = self._form(self.user, period_type="monthly", month="0", year="2026")
        self.assertFalse(form.is_valid())
        self.assertIn("month", form.errors)

    def test_submitting_an_income_category_id_is_rejected(self):
        """The <select> only ever offers expense categories, but nothing
        stops a crafted request from posting an income category's id
        directly — the restricted queryset must reject it too."""
        form = BudgetForm(
            {"category": self.income_category.id, "period_type": "permanent", "limit": "500"},
            instance=Budget(user=self.user),
        )
        self.assertFalse(form.is_valid())
        self.assertIn("category", form.errors)

    def test_invalid_period_type_is_rejected(self):
        form = self._form(self.user, period_type="weekly", year="2026")
        self.assertFalse(form.is_valid())
        self.assertIn("period_type", form.errors)

    def test_changing_period_type_on_edit_into_a_collision_is_rejected(self):
        """Editing an existing monthly budget into "yearly" must still
        catch a collision with an already-existing yearly budget for the
        same category/year — not just collisions within the same type."""
        Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly", year=2026, limit=1000,
        )
        monthly = Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly", month=6, year=2026, limit=500,
        )

        form = BudgetForm(
            {"category": self.food.id, "period_type": "yearly", "year": "2026", "limit": "750"},
            instance=monthly,
        )
        self.assertFalse(form.is_valid())

    def test_changing_period_type_on_edit_without_collision_succeeds(self):
        monthly = Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly", month=6, year=2026, limit=500,
        )

        form = BudgetForm(
            {"category": self.food.id, "period_type": "permanent", "limit": "750"},
            instance=monthly,
        )
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.period_type, "permanent")
        self.assertIsNone(saved.month)
        self.assertIsNone(saved.year)


class BudgetViewTests(TestCase):
    """End-to-end regression coverage for the bug this feature actually
    hit: creating a duplicate budget through the view must show a normal
    error, not a 500."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.food, _ = Category.objects.get_or_create(name="Food", category_type="expense")
        self.client.login(username="alice", password="pass12345")

    def test_create_budget_requires_login(self):
        anon_client = Client()
        response = anon_client.get(reverse("transactions:budget_create"))
        self.assertEqual(response.status_code, 302)

    def test_create_permanent_budget(self):
        response = self.client.post(reverse("transactions:budget_create"), {
            "category": self.food.id, "period_type": "permanent", "limit": "1000",
        })
        self.assertRedirects(response, reverse("transactions:budgets_list"))
        self.assertEqual(Budget.objects.filter(user=self.user).count(), 1)

    def test_duplicate_budget_submission_does_not_crash(self):
        Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly", year=2026, limit=1000,
        )
        response = self.client.post(reverse("transactions:budget_create"), {
            "category": self.food.id, "period_type": "yearly", "year": "2026", "limit": "2000",
        })
        self.assertEqual(response.status_code, 200)  # redisplays the form, no 500
        self.assertEqual(Budget.objects.filter(user=self.user).count(), 1)

    def test_editing_another_users_budget_is_forbidden(self):
        budget = Budget.objects.create(
            user=self.other_user, category=self.food, period_type="permanent", limit=1000,
        )
        response = self.client.get(reverse("transactions:budget_update", args=[budget.id]))
        self.assertEqual(response.status_code, 403)

    def test_deleting_another_users_budget_is_forbidden(self):
        budget = Budget.objects.create(
            user=self.other_user, category=self.food, period_type="permanent", limit=1000,
        )
        response = self.client.post(reverse("transactions:budget_delete", args=[budget.id]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Budget.objects.filter(id=budget.id).exists())

    def test_deleting_own_budget_works(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        response = self.client.post(reverse("transactions:budget_delete", args=[budget.id]))
        self.assertRedirects(response, reverse("transactions:budgets_list"))
        self.assertFalse(Budget.objects.filter(id=budget.id).exists())

    def test_editing_a_nonexistent_budget_returns_404(self):
        response = self.client.get(reverse("transactions:budget_update", args=[999999]))
        self.assertEqual(response.status_code, 404)

    def test_deleting_a_nonexistent_budget_returns_404(self):
        response = self.client.post(reverse("transactions:budget_delete", args=[999999]))
        self.assertEqual(response.status_code, 404)

    def test_get_on_delete_page_shows_confirmation_without_deleting(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        response = self.client.get(reverse("transactions:budget_delete", args=[budget.id]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Budget.objects.filter(id=budget.id).exists())

    def test_budgets_list_only_shows_the_current_users_budgets(self):
        Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=1000,
        )
        Budget.objects.create(
            user=self.other_user, category=self.food, period_type="permanent", limit=2000,
        )

        response = self.client.get(reverse("transactions:budgets_list"))
        self.assertEqual(len(response.context["budgets"]), 1)
        self.assertEqual(response.context["budgets"][0]["limit"], 1000)

    def test_create_budget_get_shows_an_empty_form(self):
        response = self.client.get(reverse("transactions:budget_create"))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["form"].instance.pk)

    def test_edit_budget_get_shows_a_prefilled_form(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="yearly", year=2026, limit=1234,
        )
        response = self.client.get(reverse("transactions:budget_update", args=[budget.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].instance.pk, budget.pk)
        self.assertEqual(response.context["form"].initial["limit"], 1234)

    def test_percentage_caps_at_100_when_spending_exceeds_the_limit(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=100,
        )
        Transaction.objects.create(
            user=self.user, category=self.food, transaction_type="expense", amount=350, date=TODAY,
        )

        response = self.client.get(reverse("transactions:budgets_list"))
        stats = response.context["budgets"][0]
        self.assertEqual(stats["spent"], 350)
        self.assertEqual(stats["percentage"], 100)  # not 350
        self.assertTrue(stats["over_limit"])

    def test_period_label_formatting_for_each_type(self):
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=100,
        )
        other_category = Category.objects.create(name="Gadgets2", category_type="expense")
        Budget.objects.create(
            user=self.user, category=other_category, period_type="yearly", year=2026, limit=100,
        )
        third_category = Category.objects.create(name="Gadgets3", category_type="expense")
        Budget.objects.create(
            user=self.user, category=third_category, period_type="permanent", limit=100,
        )

        response = self.client.get(reverse("transactions:budgets_list"))
        labels_by_type = {b["period_type"]: b["period_label"] for b in response.context["budgets"]}
        self.assertEqual(labels_by_type["monthly"], f"{TODAY.month}/{TODAY.year}")
        self.assertEqual(labels_by_type["yearly"], "2026")
        self.assertEqual(labels_by_type["permanent"], "Permanent")

    def test_deferred_flag_reaches_the_budgets_list_context(self):
        Budget.objects.create(
            user=self.user, category=self.food, period_type="permanent", limit=100,
        )
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=500,
        )

        response = self.client.get(reverse("transactions:budgets_list"))
        by_type = {b["period_type"]: b for b in response.context["budgets"]}
        self.assertTrue(by_type["permanent"]["deferred"])
        self.assertFalse(by_type["monthly"]["deferred"])


class BankPushDevicePingModelTests(TestCase):
    """Pins down the two DB-level guarantees the push-intake API (a later
    commit) will rely on: one DevicePing row per user, and no two BankPush
    rows for the same user with the same idempotency_key. Both are
    enforced by DB constraints, not application code, so a regression here
    would only otherwise surface as an unhandled IntegrityError deep in
    the API layer."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")

    def test_second_device_ping_for_the_same_user_is_rejected(self):
        DevicePing.objects.create(user=self.user)
        with self.assertRaises(IntegrityError), transaction.atomic():
            DevicePing.objects.create(user=self.user)

    def test_each_user_can_have_their_own_device_ping(self):
        DevicePing.objects.create(user=self.user)
        DevicePing.objects.create(user=self.other_user)
        self.assertEqual(DevicePing.objects.count(), 2)

    def test_duplicate_idempotency_key_for_the_same_user_is_rejected(self):
        BankPush.objects.create(user=self.user, body="first", idempotency_key="key-1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            BankPush.objects.create(user=self.user, body="retry", idempotency_key="key-1")

    def test_same_idempotency_key_is_fine_across_different_users(self):
        BankPush.objects.create(user=self.user, body="push", idempotency_key="key-1")
        BankPush.objects.create(user=self.other_user, body="push", idempotency_key="key-1")
        self.assertEqual(BankPush.objects.count(), 2)

    def test_different_idempotency_keys_for_the_same_user_both_save(self):
        BankPush.objects.create(user=self.user, body="first push", idempotency_key="key-1")
        BankPush.objects.create(user=self.user, body="second push", idempotency_key="key-2")
        self.assertEqual(BankPush.objects.filter(user=self.user).count(), 2)

    def test_bank_push_str_falls_back_to_body_when_title_is_blank(self):
        push = BankPush.objects.create(
            user=self.user, app_package="com.privatbank24", body="a" * 60, idempotency_key="key-1",
        )
        self.assertIn("com.privatbank24", str(push))
        self.assertIn("a" * 40, str(push))


class LoginAPITests(TestCase):
    """POST /api/auth/login/ (ThrottledObtainAuthToken) — the phone's
    entry point before it can call /api/ping/ or /api/pushes/.

    AnonRateThrottle's counter lives in the cache, keyed by client IP —
    LocMemCache isn't reset between tests automatically, and the Django
    test client always uses the same fake IP, so every test here clears
    the cache in setUp. Without that, an earlier test's login attempts
    would carry over and could trip a later test's throttle check (or
    vice versa), depending on test order.
    """

    def setUp(self):
        cache.clear()
        self.login_url = reverse("api-login")
        self.user = User.objects.create_user("alice", password="Str0ngPass!23")

    def test_valid_credentials_return_the_users_token(self):
        response = self.client.post(self.login_url, {"username": "alice", "password": "Str0ngPass!23"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["token"], Token.objects.get(user=self.user).key)

    def test_valid_credentials_as_json_also_work(self):
        response = self.client.post(
            self.login_url,
            data={"username": "alice", "password": "Str0ngPass!23"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

    def test_wrong_password_is_rejected_without_issuing_a_token(self):
        response = self.client.post(self.login_url, {"username": "alice", "password": "wrong"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Token.objects.filter(user=self.user).exists())

    def test_unknown_username_is_rejected(self):
        response = self.client.post(self.login_url, {"username": "nobody", "password": "whatever"})
        self.assertEqual(response.status_code, 400)

    def test_missing_password_is_rejected(self):
        response = self.client.post(self.login_url, {"username": "alice"})
        self.assertEqual(response.status_code, 400)

    def test_missing_username_is_rejected(self):
        response = self.client.post(self.login_url, {"password": "Str0ngPass!23"})
        self.assertEqual(response.status_code, 400)

    def test_empty_body_is_rejected(self):
        response = self.client.post(self.login_url, {})
        self.assertEqual(response.status_code, 400)

    def test_inactive_user_is_rejected(self):
        self.user.is_active = False
        self.user.save()
        response = self.client.post(self.login_url, {"username": "alice", "password": "Str0ngPass!23"})
        self.assertEqual(response.status_code, 400)

    def test_repeated_login_reuses_the_same_token_instead_of_issuing_a_new_one(self):
        first = self.client.post(self.login_url, {"username": "alice", "password": "Str0ngPass!23"})
        second = self.client.post(self.login_url, {"username": "alice", "password": "Str0ngPass!23"})
        self.assertEqual(first.json()["token"], second.json()["token"])
        self.assertEqual(Token.objects.filter(user=self.user).count(), 1)

    def test_get_is_not_allowed(self):
        response = self.client.get(self.login_url)
        self.assertEqual(response.status_code, 405)

    def test_sixth_request_within_a_minute_is_throttled(self):
        for _ in range(5):
            response = self.client.post(self.login_url, {"username": "alice", "password": "wrong"})
            self.assertEqual(response.status_code, 400)

        response = self.client.post(self.login_url, {"username": "alice", "password": "wrong"})
        self.assertEqual(response.status_code, 429)

    def test_throttle_counts_successful_and_failed_attempts_together(self):
        """The throttle check runs in APIView.dispatch() before post()'s
        body — it doesn't care whether credentials were right, so a
        correct login still occupies one of the 5 slots per minute."""
        self.client.post(self.login_url, {"username": "alice", "password": "Str0ngPass!23"})
        for _ in range(4):
            self.client.post(self.login_url, {"username": "alice", "password": "wrong"})

        response = self.client.post(self.login_url, {"username": "alice", "password": "wrong"})
        self.assertEqual(response.status_code, 429)


class JWTAuthTests(TestCase):
    """ДЗ 47: JWT, added ALONGSIDE the existing Token auth above — not
    a replacement. /api/token/ and /api/token/refresh/ are brand new
    routes (aurafi_web/urls.py); every API view that already accepted
    "Authorization: Token <token>" now also accepts "Authorization:
    Bearer <access>" (TOKEN_OR_JWT_AUTH in api_views.py), with
    TokenAuthentication still tried first."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="Str0ngPass!23")
        self.token_url = reverse("token-obtain-pair")
        self.refresh_url = reverse("token-refresh")
        self.pushes_url = reverse("bank-push-list-create")

    def _obtain_jwt(self):
        response = self.client.post(
            self.token_url, {"username": "alice", "password": "Str0ngPass!23"},
        )
        return response.json()

    def test_obtain_jwt_token(self):
        response = self.client.post(
            self.token_url, {"username": "alice", "password": "Str0ngPass!23"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.json())
        self.assertIn("refresh", response.json())

    def test_wrong_password_is_rejected(self):
        response = self.client.post(self.token_url, {"username": "alice", "password": "wrong"})
        self.assertEqual(response.status_code, 401)

    def test_refresh_token_issues_a_new_access_token(self):
        tokens = self._obtain_jwt()

        response = self.client.post(self.refresh_url, {"refresh": tokens["refresh"]})

        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.json())

    def test_invalid_refresh_token_is_rejected(self):
        response = self.client.post(self.refresh_url, {"refresh": "not-a-real-token"})
        self.assertEqual(response.status_code, 401)

    def test_jwt_access_token_works_on_an_existing_token_auth_endpoint(self):
        """Proves JWT is additive: BankPushListCreateAPIView was built
        for Token auth (ДЗ 45) and never touched for this change — a
        JWT access token must work on it exactly like a DRF Token does."""
        tokens = self._obtain_jwt()

        response = self.client.get(self.pushes_url, HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

        self.assertEqual(response.status_code, 200)

    def test_old_drf_token_still_works_unchanged(self):
        """Regression guard: adding JWTAuthentication second in
        TOKEN_OR_JWT_AUTH must not affect existing DRF Token clients
        (e.g. the Android app) — TokenAuthentication is tried first
        and still wins for "Authorization: Token <token>"."""
        drf_token = Token.objects.create(user=self.user)

        response = self.client.get(self.pushes_url, HTTP_AUTHORIZATION=f"Token {drf_token.key}")

        self.assertEqual(response.status_code, 200)

    def test_request_without_any_token_is_still_rejected(self):
        response = self.client.get(self.pushes_url)
        self.assertEqual(response.status_code, 401)

    def test_jwt_access_token_works_with_isowner_on_v2_endpoints(self):
        """Closes a real coverage gap: IsOwner (Homework 47, commit 2)
        compares obj.user to request.user, and the other JWT tests
        above only ever exercised JWT against endpoints that don't use
        IsOwner (BankPushListCreateAPIView). JWTAuthentication.get_user()
        returns a real User instance (verified against its source),
        so this must behave identically to a DRF Token here — own
        transaction visible, someone else's not."""
        other_user = User.objects.create_user("bob", password="pass12345")
        mine = Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY,
        )
        others = Transaction.objects.create(
            user=other_user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY,
        )
        tokens = self._obtain_jwt()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {tokens['access']}"}

        self.assertEqual(
            self.client.get(reverse("api-transaction-detail", args=[mine.pk]), **auth).status_code, 200,
        )
        self.assertEqual(
            self.client.get(reverse("api-transaction-detail", args=[others.pk]), **auth).status_code, 404,
        )


class DevicePingAPITests(TestCase):
    """POST /api/ping/ (DevicePingAPIView) — the phone's heartbeat that
    the push-intake API (a later commit) checks to decide is_stale."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        self.ping_url = reverse("device-ping")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def test_ping_without_a_token_is_rejected(self):
        response = self.client.post(self.ping_url)
        self.assertEqual(response.status_code, 401)

    def test_ping_with_an_invalid_token_is_rejected(self):
        response = self.client.post(self.ping_url, HTTP_AUTHORIZATION="Token " + "0" * 40)
        self.assertEqual(response.status_code, 401)

    def test_ping_with_an_inactive_users_token_is_rejected(self):
        """DRF's TokenAuthentication checks token.user.is_active itself
        (AuthenticationFailed -> 401) — pinning this down because a leaked
        token for a deactivated account must stop working immediately,
        not just stop being issued."""
        self.user.is_active = False
        self.user.save()

        response = self.client.post(self.ping_url, **self._auth(self.token))

        self.assertEqual(response.status_code, 401)
        self.assertFalse(DevicePing.objects.filter(user=self.user).exists())

    def test_first_ping_creates_a_device_ping_row(self):
        self.assertFalse(DevicePing.objects.filter(user=self.user).exists())

        response = self.client.post(self.ping_url, **self._auth(self.token))

        self.assertEqual(response.status_code, 200)
        self.assertIn("last_ping_at", response.json())
        self.assertTrue(DevicePing.objects.filter(user=self.user).exists())

    def test_repeated_ping_updates_last_ping_at_without_duplicating_the_row(self):
        """Regression test for the update_or_create(defaults={}) no-op bug
        caught during planning: a second ping for the same user must
        actually move last_ping_at forward, not silently do nothing."""
        first = self.client.post(self.ping_url, **self._auth(self.token))
        first_ping_at = first.json()["last_ping_at"]

        time.sleep(0.01)

        second = self.client.post(self.ping_url, **self._auth(self.token))
        second_ping_at = second.json()["last_ping_at"]

        self.assertNotEqual(first_ping_at, second_ping_at)
        self.assertEqual(DevicePing.objects.filter(user=self.user).count(), 1)

    @override_settings(PUSH_PING_DEDUP_WINDOW_SECONDS=0)
    def test_each_distinct_ping_appends_to_the_history_log(self):
        """DevicePing only ever keeps the latest timestamp (needed for
        the is_stale check) — DevicePingLog is what the "Pings" page
        reads to show actual history, so every distinct ping must add
        a row there, not just update the single DevicePing row.
        Dedup window forced to 0 here — see the dedup-specific tests
        below for that behavior."""
        self.client.post(self.ping_url, **self._auth(self.token))
        self.client.post(self.ping_url, **self._auth(self.token))
        self.client.post(self.ping_url, **self._auth(self.token))

        self.assertEqual(DevicePing.objects.filter(user=self.user).count(), 1)
        self.assertEqual(DevicePingLog.objects.filter(user=self.user).count(), 3)

    def test_ping_within_the_dedup_window_does_not_duplicate_the_history_row(self):
        """Real prod case: the phone's NotificationListenerService fired
        an extra ping ~15s after a regularly-scheduled one (Android
        rebinding the notification listener), not a second genuine
        heartbeat. Must not show as two rows in the history."""
        first = self.client.post(self.ping_url, **self._auth(self.token))
        second = self.client.post(self.ping_url, **self._auth(self.token))

        self.assertEqual(DevicePingLog.objects.filter(user=self.user).count(), 1)
        # DevicePing itself still advances to the later timestamp — a
        # duplicate ping is still proof the phone was online just now.
        self.assertNotEqual(first.json()["last_ping_at"], second.json()["last_ping_at"])

    def test_ping_after_the_dedup_window_does_append_a_new_history_row(self):
        self.client.post(self.ping_url, **self._auth(self.token))
        overdue = timezone.now() - timedelta(seconds=settings.PUSH_PING_DEDUP_WINDOW_SECONDS + 1)
        DevicePing.objects.filter(user=self.user).update(last_ping_at=overdue)

        self.client.post(self.ping_url, **self._auth(self.token))

        self.assertEqual(DevicePingLog.objects.filter(user=self.user).count(), 2)

    def test_first_ever_ping_is_never_treated_as_a_duplicate(self):
        response = self.client.post(self.ping_url, **self._auth(self.token))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DevicePingLog.objects.filter(user=self.user).count(), 1)

    def test_each_user_pings_independently(self):
        other_token = Token.objects.create(user=self.other_user)

        self.client.post(self.ping_url, **self._auth(self.token))
        self.client.post(self.ping_url, **self._auth(other_token))

        self.assertEqual(DevicePing.objects.count(), 2)
        self.assertTrue(DevicePing.objects.filter(user=self.user).exists())
        self.assertTrue(DevicePing.objects.filter(user=self.other_user).exists())

    def test_get_is_not_allowed(self):
        response = self.client.get(self.ping_url, **self._auth(self.token))
        self.assertEqual(response.status_code, 405)


class BankPushIntakeAPITests(TestCase):
    """GET/POST /api/pushes/ (BankPushListCreateAPIView) — the core of
    homework 45 part 2: receiving a bank push and recording whether the
    phone's heartbeat was fresh when it arrived."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        self.pushes_url = reverse("bank-push-list-create")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def _push_payload(self, **overrides):
        payload = {"app_package": "com.privatbank24", "title": "PB", "body": "Card *1234, -150 UAH"}
        payload.update(overrides)
        return payload

    def test_post_without_a_token_is_rejected(self):
        response = self.client.post(self.pushes_url, self._push_payload(idempotency_key="k1"))
        self.assertEqual(response.status_code, 401)

    def test_get_without_a_token_is_rejected(self):
        response = self.client.get(self.pushes_url)
        self.assertEqual(response.status_code, 401)

    def test_missing_idempotency_key_is_rejected(self):
        response = self.client.post(self.pushes_url, self._push_payload(), **self._auth(self.token))
        self.assertEqual(response.status_code, 400)
        self.assertIn("idempotency_key", response.json())

    def test_missing_body_is_rejected(self):
        payload = self._push_payload(idempotency_key="k1")
        del payload["body"]
        response = self.client.post(self.pushes_url, payload, **self._auth(self.token))
        self.assertEqual(response.status_code, 400)
        self.assertIn("body", response.json())

    def test_push_with_no_ping_at_all_is_flagged_stale(self):
        response = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["is_stale"])
        self.assertTrue(BankPush.objects.get(idempotency_key="k1").is_stale)

    def test_push_right_after_a_fresh_ping_is_not_stale(self):
        DevicePing.objects.create(user=self.user)

        response = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.json()["is_stale"])

    def test_push_after_an_overdue_ping_is_flagged_stale(self):
        ping = DevicePing.objects.create(user=self.user)
        overdue = timezone.now() - timedelta(seconds=settings.PUSH_PING_TIMEOUT_SECONDS + 1)
        DevicePing.objects.filter(pk=ping.pk).update(last_ping_at=overdue)

        response = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        self.assertTrue(response.json()["is_stale"])

    def test_push_just_within_the_timeout_is_not_stale(self):
        ping = DevicePing.objects.create(user=self.user)
        recent = timezone.now() - timedelta(seconds=settings.PUSH_PING_TIMEOUT_SECONDS - 5)
        DevicePing.objects.filter(pk=ping.pk).update(last_ping_at=recent)

        response = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        self.assertFalse(response.json()["is_stale"])

    def test_push_from_an_unknown_app_package_is_flagged_untrusted(self):
        response = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        self.assertTrue(response.json()["is_untrusted_source"])

    def test_push_from_a_trusted_app_package_is_not_flagged_untrusted(self):
        TrustedBank.objects.create(name="PrivatBank", app_package="com.privatbank24")

        response = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        self.assertFalse(response.json()["is_untrusted_source"])

    def test_push_with_no_app_package_is_flagged_untrusted(self):
        """No app_package to check against TrustedBank at all -> fail
        closed (untrusted by default), not fail open."""
        payload = self._push_payload(idempotency_key="k1")
        del payload["app_package"]

        response = self.client.post(self.pushes_url, payload, **self._auth(self.token))

        self.assertTrue(response.json()["is_untrusted_source"])

    def test_push_can_be_both_stale_and_untrusted_at_once(self):
        response = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        self.assertTrue(response.json()["is_stale"])
        self.assertTrue(response.json()["is_untrusted_source"])

    def test_adding_a_trusted_bank_later_does_not_retroactively_clear_older_pushes(self):
        """Only pushes received *after* the bank is registered stop being
        flagged — matches the same semantics as is_stale (a point-in-time
        judgment at receipt, not re-evaluated later)."""
        first = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        self.assertTrue(first.json()["is_untrusted_source"])

        TrustedBank.objects.create(name="PrivatBank", app_package="com.privatbank24")

        self.assertTrue(BankPush.objects.get(idempotency_key="k1").is_untrusted_source)

        second = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k2"), **self._auth(self.token),
        )
        self.assertFalse(second.json()["is_untrusted_source"])

    def test_get_lists_only_the_current_users_pushes(self):
        BankPush.objects.create(user=self.user, body="mine", idempotency_key="k1")
        BankPush.objects.create(user=self.other_user, body="not mine", idempotency_key="k1")

        response = self.client.get(self.pushes_url, **self._auth(self.token))

        self.assertEqual(response.status_code, 200)
        bodies = [p["body"] for p in response.json()]
        self.assertEqual(bodies, ["mine"])

    def test_duplicate_idempotency_key_returns_the_existing_row_without_creating_a_second_one(self):
        first = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token),
        )
        second = self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1", body="a different body"),
            **self._auth(self.token),
        )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertEqual(second.json()["body"], "Card *1234, -150 UAH")  # the first body, unchanged
        self.assertEqual(BankPush.objects.filter(user=self.user, idempotency_key="k1").count(), 1)

    def test_same_idempotency_key_for_two_different_users_both_save(self):
        other_token = Token.objects.create(user=self.other_user)

        self.client.post(self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(self.token))
        self.client.post(
            self.pushes_url, self._push_payload(idempotency_key="k1"), **self._auth(other_token),
        )

        self.assertEqual(BankPush.objects.filter(idempotency_key="k1").count(), 2)

    def test_near_simultaneous_duplicate_retry_falls_back_to_the_existing_row(self):
        """Covers the IntegrityError safety net: if the pre-check
        (BankPush.objects.filter(...).first()) races with another request
        for the same idempotency_key and both pass it, the DB-level
        UniqueConstraint stops the duplicate INSERT — the view must turn
        that into a clean 200 with the existing row, not a 500."""
        existing = BankPush.objects.create(user=self.user, body="first", idempotency_key="race-key")

        with patch("transactions.api_views.BankPush.objects.filter") as mocked_filter:
            mocked_filter.return_value.first.return_value = None  # pretend the pre-check found nothing
            response = self.client.post(
                self.pushes_url, self._push_payload(idempotency_key="race-key", body="retry"),
                **self._auth(self.token),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], existing.id)
        self.assertEqual(BankPush.objects.filter(user=self.user, idempotency_key="race-key").count(), 1)

    def test_put_is_not_allowed(self):
        response = self.client.put(self.pushes_url, **self._auth(self.token))
        self.assertEqual(response.status_code, 405)


class BankPushNestedTransactionSerializationTests(TestCase):
    """ДЗ 45, Частина 3 ("вкладена серіалізація"): `BankPush.transaction`
    is a ForeignKey, and a plain ModelSerializer would render it as just
    the related row's id. BankPushSerializer instead nests
    LinkedTransactionSerializer so the client gets the transaction's
    actual amount/type/category/description in the same response."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        TrustedBank.objects.create(name="PrivatBank", app_package="ua.privatbank.ap24")
        TrustedBank.objects.create(name="Monobank", app_package="com.ftband.mono")
        self.pushes_url = reverse("bank-push-list-create")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def test_push_without_a_transaction_has_transaction_null(self):
        response = self.client.post(
            self.pushes_url,
            {
                "app_package": "ua.privatbank.ap24", "title": "Privat24",
                "body": "Незабаром буде списано автоплатежі", "idempotency_key": "k1",
            },
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.json()["transaction"])

    def test_converted_push_nests_the_full_transaction_not_just_its_id(self):
        food = Category.objects.get(name="Food")
        response = self.client.post(
            self.pushes_url,
            {
                "app_package": "com.ftband.mono", "title": "🍞 1 707.39₴",
                "body": "Фора\nБаланс 10 352.70₴ 🐇", "idempotency_key": "k1",
            },
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.json()["transaction"])  # first push: baseline balance only

        response = self.client.post(
            self.pushes_url,
            {
                "app_package": "com.ftband.mono", "title": "🍞 50.00₴",
                "body": "Фора\nБаланс 10 302.70₴ 🐇", "idempotency_key": "k2",
            },
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        nested = response.json()["transaction"]

        txn = Transaction.objects.get(pk=nested["id"])
        self.assertEqual(nested["transaction_type"], "expense")
        self.assertEqual(nested["amount"], "50.00")
        self.assertEqual(nested["category"], food.name)
        self.assertEqual(nested["description"], "Фора")
        self.assertEqual(txn.category, food)

    def test_get_list_also_nests_the_transaction(self):
        self.client.post(
            self.pushes_url,
            {
                "app_package": "ua.privatbank.ap24", "title": "Privat24",
                "body": "+5₴ Зарахування\nБал. 100₴", "idempotency_key": "k1",
            },
            **self._auth(self.token),
        )

        response = self.client.get(self.pushes_url, **self._auth(self.token))

        self.assertEqual(response.status_code, 200)
        [push_data] = response.json()
        self.assertIsInstance(push_data["transaction"], dict)
        self.assertEqual(push_data["transaction"]["amount"], "5.00")


class StatisticsAPITests(TestCase):
    """ДЗ 45, додаткове завдання: `GET /api/statistics/`."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        self.food, _ = Category.objects.get_or_create(name="Food", category_type="expense")
        self.statistics_url = reverse("api-statistics")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def test_requires_authentication(self):
        response = self.client.get(self.statistics_url)
        self.assertEqual(response.status_code, 401)

    def test_counts_and_totals_for_the_current_user(self):
        Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("100.00"), date=TODAY,
        )
        Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("30.00"), date=TODAY, category=self.food,
        )
        Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("20.00"), date=TODAY,
        )
        txn = Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("10.00"), date=TODAY, category=self.food,
        )
        BankPush.objects.create(
            user=self.user, app_package="x", title="t", body="b",
            idempotency_key="k1", transaction=txn,
        )
        BankPush.objects.create(user=self.user, app_package="x", title="t", body="b2", idempotency_key="k2")
        TrustedBank.objects.create(name="PrivatBank", app_package="ua.privatbank.ap24")

        response = self.client.get(self.statistics_url, **self._auth(self.token))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "transactions": 4,
            "income_transactions": 1,
            "expense_transactions": 3,
            "total_income": "100.00",
            "total_expense": "60.00",
            "categorized_transactions": 2,
            "uncategorized_transactions": 2,
            "bank_pushes": 2,
            "converted_pushes": 1,
            "trusted_banks": 1,
        })

    def test_scoped_to_the_authenticated_user_only(self):
        Transaction.objects.create(
            user=self.other_user, transaction_type="income", amount=Decimal("999.00"), date=TODAY,
        )
        response = self.client.get(self.statistics_url, **self._auth(self.token))
        self.assertEqual(response.json()["transactions"], 0)

    def test_no_transactions_yet_returns_zeroes_not_an_error(self):
        response = self.client.get(self.statistics_url, **self._auth(self.token))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_income"], "0.00")
        self.assertEqual(response.json()["total_expense"], "0.00")


class SwaggerDocumentationTests(TestCase):
    """ДЗ 45, Частина 4-5: OpenAPI schema + Swagger UI must actually be
    reachable, and the schema must mention the project's own endpoints
    (not just load an empty/broken page)."""

    def test_schema_endpoint_is_reachable(self):
        response = self.client.get(reverse("schema"))
        self.assertEqual(response.status_code, 200)

    def test_swagger_ui_is_reachable(self):
        response = self.client.get(reverse("swagger-ui"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"swagger-ui", response.content.lower())

    def test_schema_describes_the_pushes_and_statistics_endpoints(self):
        # SpectacularAPIView defaults to a YAML content type; ask for JSON
        # explicitly so the test body can just use .json().
        schema = self.client.get(reverse("schema"), {"format": "json"}).json()
        self.assertIn("/api/pushes/", schema["paths"])
        self.assertIn("/api/statistics/", schema["paths"])


class DevicePingsPageTests(TestCase):
    """GET /app/pings/ — the human-facing ping history table."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.pings_url = reverse("transactions:device_pings_list")
        self.client.login(username="alice", password="pass12345")

    def _ping(self, user, received_at):
        ping = DevicePingLog.objects.create(user=user)
        DevicePingLog.objects.filter(pk=ping.pk).update(received_at=received_at)
        return DevicePingLog.objects.get(pk=ping.pk)

    @staticmethod
    def _row_html(content, needle):
        idx = content.index(needle)
        row_start = content.rfind("<tr", 0, idx)
        row_end = content.index("</tr>", idx)
        return content[row_start:row_end]

    def test_page_requires_login(self):
        anon_client = Client()
        response = anon_client.get(self.pings_url)
        self.assertEqual(response.status_code, 302)

    def test_empty_state_message_when_no_pings(self):
        response = self.client.get(self.pings_url)
        self.assertContains(response, "No pings received yet.")

    def test_page_shows_only_the_current_users_pings(self):
        self._ping(self.user, timezone.now())
        self._ping(self.other_user, timezone.now())

        response = self.client.get(self.pings_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(DevicePingLog.objects.count(), 2)
        self.assertEqual(len(response.context["rows"]), 1)

    def test_gap_within_timeout_is_not_flagged(self):
        base = timezone.now()
        self._ping(self.user, base)
        self._ping(self.user, base + timedelta(minutes=5))

        content = self.client.get(self.pings_url).content.decode()

        self.assertNotIn("push-stale", content)

    def test_gap_longer_than_timeout_is_flagged(self):
        base = timezone.now()
        self._ping(self.user, base)
        self._ping(self.user, base + timedelta(seconds=settings.PUSH_PING_TIMEOUT_SECONDS + 1))

        response = self.client.get(self.pings_url)
        self.assertEqual(response.context["rows"][0]["is_overdue"], True)
        self.assertIn("push-stale", response.content.decode())

    def test_first_ping_ever_has_no_gap_to_compare_against(self):
        self._ping(self.user, timezone.now())

        response = self.client.get(self.pings_url)

        self.assertEqual(len(response.context["rows"]), 1)
        self.assertIsNone(response.context["rows"][0]["gap"])
        self.assertFalse(response.context["rows"][0]["is_overdue"])


class BankPushesPageTests(TestCase):
    """GET /app/pushes/ — the human-facing table a logged-in user reads,
    as opposed to the phone-facing /api/pushes/ above."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.pushes_url = reverse("transactions:bank_pushes_list")
        self.client.login(username="alice", password="pass12345")

    @staticmethod
    def _row_html(content, needle):
        idx = content.index(needle)
        row_start = content.rfind("<tr", 0, idx)
        row_end = content.index("</tr>", idx)
        return content[row_start:row_end]

    def test_page_requires_login(self):
        anon_client = Client()
        response = anon_client.get(self.pushes_url)
        self.assertEqual(response.status_code, 302)

    def test_page_loads_for_a_logged_in_user(self):
        response = self.client.get(self.pushes_url)
        self.assertEqual(response.status_code, 200)

    def test_empty_state_message_when_no_pushes(self):
        response = self.client.get(self.pushes_url)
        self.assertContains(response, "No pushes received yet.")

    def test_page_shows_only_the_current_users_pushes(self):
        BankPush.objects.create(user=self.user, body="mine", idempotency_key="k1")
        BankPush.objects.create(user=self.other_user, body="not mine", idempotency_key="k1")

        content = self.client.get(self.pushes_url).content.decode()

        self.assertIn("mine", content)
        self.assertNotIn("not mine", content)

    def test_stale_push_row_gets_the_highlight_class_and_fresh_one_does_not(self):
        BankPush.objects.create(user=self.user, body="stale one", idempotency_key="k1", is_stale=True)
        BankPush.objects.create(user=self.user, body="fresh one", idempotency_key="k2", is_stale=False)

        content = self.client.get(self.pushes_url).content.decode()

        self.assertIn("push-stale", self._row_html(content, "stale one"))
        self.assertNotIn("push-stale", self._row_html(content, "fresh one"))

    def test_untrusted_source_row_gets_the_highlight_class_and_badge(self):
        BankPush.objects.create(
            user=self.user, body="untrusted one", idempotency_key="k1", is_untrusted_source=True,
        )
        BankPush.objects.create(
            user=self.user, body="trusted one", idempotency_key="k2", is_untrusted_source=False,
        )

        content = self.client.get(self.pushes_url).content.decode()
        untrusted_row = self._row_html(content, "untrusted one")
        trusted_row = self._row_html(content, "trusted one")

        self.assertIn("push-untrusted", untrusted_row)
        self.assertIn("Unverified source", untrusted_row)
        self.assertNotIn("push-untrusted", trusted_row)
        self.assertNotIn("Unverified source", trusted_row)

    def test_row_shows_both_badges_when_both_stale_and_untrusted(self):
        BankPush.objects.create(
            user=self.user, body="double flagged", idempotency_key="k1",
            is_stale=True, is_untrusted_source=True,
        )

        content = self.client.get(self.pushes_url).content.decode()
        row = self._row_html(content, "double flagged")

        # Row color priority: untrusted (red) wins over stale (amber)
        # when both apply — see rowClassName()/the template's elif chain.
        self.assertIn("push-untrusted", row)
        self.assertNotIn("push-stale\"", row)
        self.assertIn("Stale ping", row)
        self.assertIn("Unverified source", row)

    def test_converted_push_row_gets_the_green_badge_and_class(self):
        txn = Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("4.97"), date=date.today(),
        )
        BankPush.objects.create(
            user=self.user, body="converted one", idempotency_key="k1", transaction=txn,
        )

        content = self.client.get(self.pushes_url).content.decode()
        row = self._row_html(content, "converted one")

        self.assertIn("push-converted", row)
        self.assertIn("Transaction created", row)
        self.assertIn("4.97", row)

    def test_untrusted_wins_over_converted_for_row_color(self):
        """Shouldn't happen in practice (untrusted pushes are never
        auto-converted — see TryConvertToTransactionTests), but the
        template's own priority order is still worth pinning down."""
        txn = Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("1"), date=date.today(),
        )
        BankPush.objects.create(
            user=self.user, body="edge case", idempotency_key="k1",
            transaction=txn, is_untrusted_source=True,
        )

        content = self.client.get(self.pushes_url).content.decode()
        row = self._row_html(content, "edge case")

        self.assertIn("push-untrusted", row)
        self.assertNotIn("push-converted", row)

    def test_push_body_is_escaped_not_rendered_as_html(self):
        """The page relies on Django's template auto-escaping — a push's
        body/title is attacker-reachable text (anyone with a valid phone
        token can POST arbitrary content to /api/pushes/), so this isn't
        optional."""
        BankPush.objects.create(
            user=self.user, body="<script>alert(1)</script>", idempotency_key="k1",
        )

        content = self.client.get(self.pushes_url).content.decode()

        self.assertNotIn("<script>alert(1)</script>", content)
        self.assertIn("&lt;script&gt;", content)

    def test_page_script_renders_with_textcontent_not_innerhtml(self):
        """Regression guard for the XSS fix caught during planning: the
        polling script must build rows with textContent (always escapes),
        never innerHTML string concatenation (would re-introduce stored
        XSS via a push's title/body, which is attacker-reachable text)."""
        content = self.client.get(self.pushes_url).content.decode()

        self.assertIn("textContent", content)
        self.assertNotIn("innerHTML", content)
        self.assertIn("fetch(", content)
        self.assertIn("setInterval(", content)


class BankPushesDataAPITests(TestCase):
    """GET /app/pushes/data/ (bank_pushes_data) — the JSON the polling
    script on /app/pushes/ fetches every ~5s."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.data_url = reverse("transactions:bank_pushes_data")
        self.client.login(username="alice", password="pass12345")

    def test_endpoint_requires_login(self):
        anon_client = Client()
        response = anon_client.get(self.data_url)
        self.assertEqual(response.status_code, 302)

    def test_empty_list_when_no_pushes(self):
        response = self.client.get(self.data_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"pushes": []})

    def test_returns_only_the_current_users_pushes(self):
        BankPush.objects.create(user=self.user, body="mine", idempotency_key="k1")
        BankPush.objects.create(user=self.other_user, body="not mine", idempotency_key="k1")

        data = self.client.get(self.data_url).json()["pushes"]

        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["body"], "mine")

    def test_push_fields_and_is_stale_are_reflected_correctly(self):
        push = BankPush.objects.create(
            user=self.user, app_package="com.privatbank24", title="PB",
            body="Card *1234, -150 UAH", idempotency_key="k1",
            is_stale=True, is_untrusted_source=True,
        )

        data = self.client.get(self.data_url).json()["pushes"][0]

        self.assertEqual(data["app_package"], "com.privatbank24")
        self.assertEqual(data["title"], "PB")
        self.assertEqual(data["body"], "Card *1234, -150 UAH")
        self.assertTrue(data["is_stale"])
        self.assertTrue(data["is_untrusted_source"])
        self.assertIsNone(data["transaction"])
        self.assertEqual(data["received_at"], push.received_at.strftime("%Y-%m-%d %H:%M:%S"))

    def test_converted_push_includes_transaction_summary(self):
        txn = Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("4.97"), date=date.today(),
        )
        BankPush.objects.create(user=self.user, body="+5₴ ...", idempotency_key="k1", transaction=txn)

        data = self.client.get(self.data_url).json()["pushes"][0]

        self.assertEqual(data["transaction"], {"transaction_type": "Income", "amount": "4.97"})

    def test_raw_html_in_body_is_returned_unescaped_in_json(self):
        """JSON is not HTML — the raw string must survive untouched here.
        Safety against XSS is the client's job (textContent, see the
        script regression test above), not this endpoint's."""
        BankPush.objects.create(
            user=self.user, body="<script>alert(1)</script>", idempotency_key="k1",
        )

        data = self.client.get(self.data_url).json()["pushes"][0]

        self.assertEqual(data["body"], "<script>alert(1)</script>")


class TrustedBankFormTests(TestCase):
    """TrustedBank.app_package is unique=True and fully on the form (no
    user field to exclude it, unlike BudgetForm's unique_together) — so
    Django's own ModelForm.validate_unique() should catch a duplicate
    without any custom clean() code. Pinning that down rather than
    trusting it by inspection."""

    def setUp(self):
        TrustedBank.objects.create(name="PrivatBank", app_package="com.privatbank24")

    def test_duplicate_app_package_is_rejected_as_a_form_error(self):
        form = TrustedBankForm({"name": "Mono", "app_package": "com.privatbank24"})
        self.assertFalse(form.is_valid())
        self.assertIn("app_package", form.errors)

    def test_different_app_package_is_accepted(self):
        form = TrustedBankForm({"name": "Mono", "app_package": "com.monobank"})
        self.assertTrue(form.is_valid(), form.errors)

    def test_editing_a_bank_without_changing_its_package_is_not_a_false_duplicate(self):
        bank = TrustedBank.objects.get(app_package="com.privatbank24")
        form = TrustedBankForm({"name": "PrivatBank24", "app_package": "com.privatbank24"}, instance=bank)
        self.assertTrue(form.is_valid(), form.errors)


class TrustedBankViewTests(TestCase):
    """/app/banks/ CRUD — a global catalog (no user field), so any
    logged-in user sees and can edit the same list, same as Category."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.bank = TrustedBank.objects.create(name="PrivatBank", app_package="com.privatbank24")
        self.client.login(username="alice", password="pass12345")

    def test_list_requires_login(self):
        anon_client = Client()
        response = anon_client.get(reverse("transactions:trusted_bank_list"))
        self.assertEqual(response.status_code, 302)

    def test_list_shows_banks_regardless_of_who_is_logged_in(self):
        """Global catalog: bob sees the same list alice does."""
        self.client.logout()
        self.client.login(username="bob", password="pass12345")

        response = self.client.get(reverse("transactions:trusted_bank_list"))

        self.assertContains(response, "PrivatBank")

    def test_create_bank(self):
        response = self.client.post(reverse("transactions:trusted_bank_create"), {
            "name": "Monobank", "app_package": "com.monobank",
        })
        self.assertRedirects(response, reverse("transactions:trusted_bank_list"))
        self.assertTrue(TrustedBank.objects.filter(app_package="com.monobank").exists())

    def test_create_requires_login(self):
        anon_client = Client()
        response = anon_client.get(reverse("transactions:trusted_bank_create"))
        self.assertEqual(response.status_code, 302)

    def test_create_get_shows_an_empty_form(self):
        response = self.client.get(reverse("transactions:trusted_bank_create"))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["form"].instance.pk)

    def test_duplicate_app_package_submission_does_not_crash(self):
        response = self.client.post(reverse("transactions:trusted_bank_create"), {
            "name": "Fake Privat", "app_package": "com.privatbank24",
        })
        self.assertEqual(response.status_code, 200)  # redisplays the form, no 500
        self.assertEqual(TrustedBank.objects.filter(app_package="com.privatbank24").count(), 1)

    def test_update_bank(self):
        response = self.client.post(
            reverse("transactions:trusted_bank_update", args=[self.bank.id]),
            {"name": "PrivatBank (updated)", "app_package": "com.privatbank24"},
        )
        self.assertRedirects(response, reverse("transactions:trusted_bank_list"))
        self.bank.refresh_from_db()
        self.assertEqual(self.bank.name, "PrivatBank (updated)")

    def test_edit_shows_a_prefilled_form(self):
        response = self.client.get(reverse("transactions:trusted_bank_update", args=[self.bank.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].instance.pk, self.bank.pk)

    def test_updating_into_another_banks_package_is_rejected(self):
        TrustedBank.objects.create(name="Monobank", app_package="com.monobank")

        response = self.client.post(
            reverse("transactions:trusted_bank_update", args=[self.bank.id]),
            {"name": "PrivatBank", "app_package": "com.monobank"},
        )

        self.assertEqual(response.status_code, 200)  # form error, not a crash
        self.bank.refresh_from_db()
        self.assertEqual(self.bank.app_package, "com.privatbank24")  # unchanged

    def test_updating_a_nonexistent_bank_returns_404(self):
        response = self.client.get(reverse("transactions:trusted_bank_update", args=[999999]))
        self.assertEqual(response.status_code, 404)

    def test_delete_bank(self):
        response = self.client.post(reverse("transactions:trusted_bank_delete", args=[self.bank.id]))
        self.assertRedirects(response, reverse("transactions:trusted_bank_list"))
        self.assertFalse(TrustedBank.objects.filter(id=self.bank.id).exists())

    def test_get_on_delete_page_shows_confirmation_without_deleting(self):
        response = self.client.get(reverse("transactions:trusted_bank_delete", args=[self.bank.id]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(TrustedBank.objects.filter(id=self.bank.id).exists())

    def test_deleting_a_nonexistent_bank_returns_404(self):
        response = self.client.post(reverse("transactions:trusted_bank_delete", args=[999999]))
        self.assertEqual(response.status_code, 404)


class TrustedBankAPITests(TestCase):
    """GET /api/banks/ (TrustedBankListAPIView) — what the phone fetches
    after login to know which installed apps to monitor. Read-only and
    global: unlike /api/pushes/, this is NOT scoped to request.user."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        self.banks_url = reverse("trusted-bank-list")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def test_get_without_a_token_is_rejected(self):
        response = self.client.get(self.banks_url)
        self.assertEqual(response.status_code, 401)

    def test_empty_list_when_no_banks(self):
        response = self.client.get(self.banks_url, **self._auth(self.token))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_lists_banks_with_expected_fields(self):
        TrustedBank.objects.create(name="PrivatBank", app_package="com.privatbank24")

        data = self.client.get(self.banks_url, **self._auth(self.token)).json()

        self.assertEqual(len(data), 1)
        self.assertEqual(set(data[0].keys()), {"id", "name", "app_package"})
        self.assertEqual(data[0]["name"], "PrivatBank")
        self.assertEqual(data[0]["app_package"], "com.privatbank24")

    def test_list_is_the_same_for_every_authenticated_user(self):
        """Global catalog, not scoped to request.user — unlike BankPush."""
        TrustedBank.objects.create(name="PrivatBank", app_package="com.privatbank24")
        other_token = Token.objects.create(user=self.other_user)

        alice_data = self.client.get(self.banks_url, **self._auth(self.token)).json()
        bob_data = self.client.get(self.banks_url, **self._auth(other_token)).json()

        self.assertEqual(alice_data, bob_data)

    def test_list_reflects_changes_made_through_the_web_crud(self):
        bank = TrustedBank.objects.create(name="PrivatBank", app_package="com.privatbank24")

        before = self.client.get(self.banks_url, **self._auth(self.token)).json()
        self.assertEqual(len(before), 1)

        bank.delete()

        after = self.client.get(self.banks_url, **self._auth(self.token)).json()
        self.assertEqual(after, [])

    def test_post_is_not_allowed(self):
        response = self.client.post(self.banks_url, **self._auth(self.token))
        self.assertEqual(response.status_code, 405)


class AccountBalanceSnapshotModelTests(TestCase):
    """The per-card balance baseline the Monobank parser (a later commit)
    diffs against to tell income from expense."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")

    def test_create_snapshot(self):
        snapshot = AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="516874******5500", balance=Decimal("12065.09"),
        )
        self.assertEqual(AccountBalanceSnapshot.objects.get(pk=snapshot.pk).balance, Decimal("12065.09"))

    def test_duplicate_user_package_account_hint_is_rejected(self):
        AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="516874******5500", balance=Decimal("100"),
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            AccountBalanceSnapshot.objects.create(
                user=self.user, app_package="com.ftband.mono",
                account_hint="516874******5500", balance=Decimal("200"),
            )

    def test_two_different_cards_for_the_same_bank_are_independent(self):
        """A user can have more than one Monobank card — diffing them
        as a single account would produce nonsense amounts."""
        AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="516874******5500", balance=Decimal("100"),
        )
        AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="444455******9999", balance=Decimal("500"),
        )
        self.assertEqual(AccountBalanceSnapshot.objects.count(), 2)

    def test_str_representation(self):
        snapshot = AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="516874******5500", balance=Decimal("12065.09"),
        )
        text = str(snapshot)
        self.assertIn("alice", text)
        self.assertIn("com.ftband.mono", text)
        self.assertIn("12065.09", text)


class BankPushTransactionLinkTests(TestCase):
    """BankPush.transaction / parse_note — the link that drives the green
    "Transaction created" row in /app/pushes/ (a later commit). Pinning
    down that the link survives in the DB itself, not just on the Python
    object held in memory."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")

    def test_push_has_no_transaction_by_default(self):
        push = BankPush.objects.create(user=self.user, body="raw text", idempotency_key="k1")
        self.assertIsNone(push.transaction)
        self.assertEqual(push.parse_note, "")

    def test_linking_a_push_to_a_transaction_persists_in_the_database(self):
        push = BankPush.objects.create(user=self.user, body="+5₴ ...", idempotency_key="k1")
        txn = Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("4.97"), date=date.today(),
        )

        push.transaction = txn
        push.save(update_fields=["transaction"])

        # Re-fetch from a fresh query, not the in-memory object, to prove
        # the link is really in the DB column, not just on this instance.
        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertEqual(reloaded.transaction_id, txn.id)

    def test_transaction_exposes_its_source_pushes(self):
        push = BankPush.objects.create(user=self.user, body="+5₴ ...", idempotency_key="k1")
        txn = Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("4.97"), date=date.today(),
        )
        push.transaction = txn
        push.save(update_fields=["transaction"])

        self.assertEqual(list(Transaction.objects.get(pk=txn.pk).source_pushes.all()), [push])

    def test_deleting_the_linked_transaction_nulls_out_the_push_link(self):
        """on_delete=SET_NULL — deleting the Transaction must not delete
        the push itself (it's still a record of a real notification)."""
        push = BankPush.objects.create(user=self.user, body="+5₴ ...", idempotency_key="k1")
        txn = Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("4.97"), date=date.today(),
        )
        push.transaction = txn
        push.save(update_fields=["transaction"])

        txn.delete()

        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertIsNone(reloaded.transaction)
        self.assertTrue(BankPush.objects.filter(pk=push.pk).exists())

    def test_two_pushes_can_share_the_same_transaction(self):
        """Plain ForeignKey, not OneToOneField — deliberately NOT unique.
        A confirmed-duplicate push (commit 3's content-based dedup) must
        be able to link to the SAME transaction as the push it
        duplicates, without an IntegrityError."""
        push_a = BankPush.objects.create(user=self.user, body="a", idempotency_key="k1")
        push_b = BankPush.objects.create(user=self.user, body="b", idempotency_key="k2")
        txn = Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("4.97"), date=date.today(),
        )
        push_a.transaction = txn
        push_a.save(update_fields=["transaction"])

        push_b.transaction = txn
        push_b.save(update_fields=["transaction"])  # must NOT raise

        self.assertEqual(
            set(Transaction.objects.get(pk=txn.pk).source_pushes.values_list("pk", flat=True)),
            {push_a.pk, push_b.pk},
        )

    def test_parse_note_stores_a_short_diagnostic(self):
        push = BankPush.objects.create(user=self.user, body="raw text", idempotency_key="k1")
        push.parse_note = "balance unchanged — likely a duplicate push"
        push.save(update_fields=["parse_note"])

        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertEqual(reloaded.parse_note, "balance unchanged — likely a duplicate push")


class PrivatBankParserTests(TestCase):
    """parse_privatbank() — direct unit tests against the module
    function (not through the API). Real production examples replayed
    verbatim, see docs/push_to_transaction_parser_plan.md. The parser
    functions only read attributes off `push` and never save it, so an
    unsaved in-memory BankPush is enough here — no idempotency_key
    needed for these tests."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")

    def _push(self, body, title=""):
        return BankPush(user=self.user, app_package="ua.privatbank.ap24", title=title, body=body)

    def test_credit_with_fee_nets_out_the_fee(self):
        """Real prod example (push id=13): +5₴ transfer, 0.03₴ fee —
        the actual amount credited is 4.97, not 5."""
        push = self._push(
            "+5₴ Зарахування переказу: від NIKITA KORZHOV\n5*00 11:35\nКомісія 0.03₴\nБал. 3 278.23₴"
        )
        parsed = parse_privatbank(push)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.amount, Decimal("4.97"))
        self.assertEqual(parsed.transaction_type, "income")

    def test_credit_without_a_fee_line_keeps_the_full_amount(self):
        push = self._push("+5₴ Зарахування переказу: від NIKITA KORZHOV\nБал. 100₴")
        parsed = parse_privatbank(push)
        self.assertEqual(parsed.amount, Decimal("5"))
        self.assertEqual(parsed.transaction_type, "income")

    def test_fee_greater_than_the_amount_is_not_a_transaction(self):
        push = self._push("+0.01₴ Зарахування\nКомісія 0.05₴\nБал. 100₴")
        self.assertIsNone(parse_privatbank(push))

    def test_fee_equal_to_the_amount_is_not_a_transaction(self):
        push = self._push("+5₴ Зарахування\nКомісія 5₴\nБал. 100₴")
        self.assertIsNone(parse_privatbank(push))

    def test_debit_with_a_fee_line_ignores_the_fee(self):
        """User explicitly scoped the fee adjustment to credits only —
        a debit's displayed amount is left untouched even if a fee line
        happens to be present."""
        push = self._push("-10₴ Оплата\nКомісія 1₴\nБал. 90₴")
        parsed = parse_privatbank(push)
        self.assertEqual(parsed.amount, Decimal("10"))
        self.assertEqual(parsed.transaction_type, "expense")

    def test_reminder_without_an_amount_is_not_a_transaction(self):
        """Real prod example (push id=15) — no sign, no amount."""
        push = self._push("Незабаром буде списано автоплатежі")
        self.assertIsNone(parse_privatbank(push))

    def test_description_is_the_first_line_of_the_body(self):
        push = self._push("+5₴ Зарахування переказу: від NIKITA KORZHOV\nКомісія 0.03₴\nБал. 100₴")
        parsed = parse_privatbank(push)
        self.assertEqual(parsed.description, "+5₴ Зарахування переказу: від NIKITA KORZHOV")


class MonobankParserTests(TestCase):
    """parse_monobank() — direct unit tests. Uses the exact production
    sequence (id=9,10,11,12) that originally exposed the "duplicate
    becomes a fake expense" bug — see docs/push_to_transaction_parser_plan.md.

    Note on concurrency: the plan's select_for_update() fix targets a
    real race condition under Postgres (production). SQLite — what
    these tests run against — reports has_select_for_update=False and
    serializes all writes at the whole-database level regardless, so a
    thread-based test here could pass for the wrong reason (SQLite's
    own global lock, not the row lock) and give a false sense of
    coverage. The sequential regression test below (replaying the
    exact production data) is what actually matters and is backend
    independent; the row-lock itself is verified by code review and
    will only truly bite in production, on Postgres.
    """

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")

    def _push(self, title, body):
        return BankPush(user=self.user, app_package="com.ftband.mono", title=title, body=body)

    def test_first_push_from_a_new_card_has_no_baseline(self):
        push = self._push("👈💳 10.00₴", "516874******5500\nБаланс 12 065.09₴ 🐇")
        self.assertIsNone(parse_monobank(push))
        snapshot = AccountBalanceSnapshot.objects.get(user=self.user, app_package="com.ftband.mono")
        self.assertEqual(snapshot.balance, Decimal("12065.09"))

    def test_push_with_decreased_balance_is_an_expense(self):
        AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="com.ftband.mono", balance=Decimal("12065.09"),
        )
        push = self._push("👈💳 5.00₴", "516874******5500\nБаланс 12 060.09₴ 🐇")
        parsed = parse_monobank(push)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.transaction_type, "expense")
        self.assertEqual(parsed.amount, Decimal("5.00"))

    def test_push_with_increased_balance_is_income(self):
        AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="com.ftband.mono", balance=Decimal("100"),
        )
        push = self._push("👈💳 20.00₴", "516874******5500\nБаланс 120.00₴ 🐇")
        parsed = parse_monobank(push)
        self.assertEqual(parsed.transaction_type, "income")
        self.assertEqual(parsed.amount, Decimal("20.00"))

    def test_duplicate_push_with_unchanged_balance_is_not_a_transaction(self):
        """The core regression test for the critical bug from review:
        the title emoji (👈💳) is identical regardless of direction, so
        it can't disambiguate anything — but this duplicate reports the
        SAME balance as the baseline, so it must be skipped entirely,
        never misread as an "expense" by default."""
        AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="com.ftband.mono", balance=Decimal("12065.09"),
        )
        push = self._push("👈💳 10.00₴", "516874******5500\nБаланс 12 065.09₴ 🐇")
        self.assertIsNone(parse_monobank(push))
        snapshot = AccountBalanceSnapshot.objects.get(user=self.user, app_package="com.ftband.mono")
        self.assertEqual(snapshot.balance, Decimal("12065.09"))  # не "оновилось в нікуди"

    def test_real_production_sequence_id_9_10_11_12(self):
        """Replays the exact 4 real Monobank pushes found on the prod
        database, in order, through the full parser — exactly one real
        expense (5.00₴) must come out, not three fictitious ones."""
        results = [
            parse_monobank(self._push("👈💳 10.00₴", "516874******5500\nБаланс 12 065.09₴ 🐇")),  # id 9
            parse_monobank(self._push("👈💳 10.00₴", "516874******5500\nБаланс 12 065.09₴ 🐇")),  # id 10 (dup of 9)
            parse_monobank(self._push("👈💳 5.00₴", "516874******5500\nБаланс 12 060.09₴ 🐇")),   # id 11
            parse_monobank(self._push("👈💳 5.00₴", "516874******5500\nБаланс 12 060.09₴ 🐇")),   # id 12 (dup of 11)
        ]
        self.assertIsNone(results[0])  # no baseline yet
        self.assertIsNone(results[1])  # duplicate — balance unchanged
        self.assertIsNotNone(results[2])
        self.assertEqual(results[2].transaction_type, "expense")
        self.assertEqual(results[2].amount, Decimal("5.00"))
        self.assertIsNone(results[3])  # duplicate — balance unchanged

    def test_account_hint_is_the_app_package_regardless_of_body_format(self):
        """Regression test: real production data showed the body's first
        "word" is NOT reliably a masked card — transfer pushes start
        with one ("516874******5500\n..."), but purchase pushes start
        with the merchant name instead ("Фора\n..." — a real grocery
        chain). Treating that first word as a card identifier silently
        splintered the real card into one fake "account" per merchant,
        and purchases never got a second push to diff against, so they
        were never converted at all. account_hint is now just
        app_package — one Monobank integration, one tracked balance."""
        transfer_push = self._push("👈💳 10.00₴", "516874******5500\nБаланс 100₴ 🐇")
        purchase_push = self._push("🍞 50.00₴", "Фора\nБаланс 50₴ 🐇")

        self.assertIsNone(parse_monobank(transfer_push))  # baseline
        parsed = parse_monobank(purchase_push)  # same account_hint as above -> real diff

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.transaction_type, "expense")
        self.assertEqual(parsed.amount, Decimal("50.00"))
        self.assertEqual(
            AccountBalanceSnapshot.objects.filter(user=self.user, app_package="com.ftband.mono").count(), 1,
        )

    def test_purchase_at_a_known_grocery_chain_gets_auto_categorized(self):
        """Real prod example (push id=38): "Фора" purchase, 1707.39₴
        drop in balance — must come out as Food, not Uncategorized."""
        AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="com.ftband.mono", balance=Decimal("12060.09"),
        )
        push = self._push("🍞 1 707.39₴", "Фора\nБаланс 10 352.70₴ 🐇")

        parsed = parse_monobank(push)

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.category, Category.objects.get(name="Food"))
        self.assertEqual(parsed.description, "Фора")

    def test_transfer_push_has_no_category_guess(self):
        """A masked card number isn't a merchant name — must not match
        any rule by accident."""
        baseline = self._push("👈💳 10.00₴", "516874******5500\nБаланс 100₴ 🐇")
        self.assertIsNone(parse_monobank(baseline))  # first push: just a baseline

        push = self._push("👈💳 5.00₴", "516874******5500\nБаланс 95₴ 🐇")
        parsed = parse_monobank(push)

        self.assertIsNotNone(parsed)
        self.assertIsNone(parsed.category)

    def test_missing_amount_in_title_is_not_a_transaction(self):
        push = self._push("Monobank news", "516874******5500\nБаланс 100₴")
        self.assertIsNone(parse_monobank(push))

    def test_missing_balance_in_body_is_not_a_transaction(self):
        push = self._push("👈💳 10.00₴", "no balance info here")
        self.assertIsNone(parse_monobank(push))


class PushParserRegistryTests(TestCase):
    """try_parse_push() — routes to the right bank parser by app_package."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")

    def test_routes_to_privatbank_parser(self):
        push = BankPush(
            user=self.user, app_package="ua.privatbank.ap24", title="Privat24",
            body="+5₴ Зарахування\nБал. 100₴",
        )
        parsed = try_parse_push(push)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.transaction_type, "income")

    def test_routes_to_monobank_parser(self):
        push = BankPush(
            user=self.user, app_package="com.ftband.mono", title="👈💳 10.00₴",
            body="516874******5500\nБаланс 100₴",
        )
        # First push for this card is always None (no baseline) — this
        # still proves routing worked, by checking the Monobank-specific
        # side effect (the balance snapshot) got created.
        self.assertIsNone(try_parse_push(push))
        self.assertTrue(
            AccountBalanceSnapshot.objects.filter(user=self.user, app_package="com.ftband.mono").exists()
        )

    def test_unknown_app_package_returns_none(self):
        push = BankPush(user=self.user, app_package="com.whatsapp", title="x", body="y")
        self.assertIsNone(try_parse_push(push))


class GuessCategoryTests(TestCase):
    """guess_category() — maps a push's merchant/description text to a
    Category via MerchantCategoryRule (seeded by migration 0012:
    Фора/Сільпо/АТБ and their Latin transliterations -> Food)."""

    def test_cyrillic_pattern_matches_case_insensitively(self):
        food = Category.objects.get(name="Food")
        self.assertEqual(guess_category("Фора"), food)
        self.assertEqual(guess_category("фора"), food)
        self.assertEqual(guess_category("ФОРА"), food)

    def test_latin_transliteration_also_matches(self):
        food = Category.objects.get(name="Food")
        self.assertEqual(guess_category("FORA"), food)
        self.assertEqual(guess_category("Silpo"), food)
        self.assertEqual(guess_category("ATB market #42"), food)

    def test_silpo_and_atb_cyrillic_match(self):
        food = Category.objects.get(name="Food")
        self.assertEqual(guess_category("Сільпо"), food)
        self.assertEqual(guess_category("АТБ"), food)

    def test_substring_match_within_a_longer_description(self):
        """Real push descriptions can have more than just the bare
        merchant name — matching must work as a substring, not require
        an exact equality."""
        food = Category.objects.get(name="Food")
        self.assertEqual(guess_category("ТОВ Фора-13, вул. Хрещатик"), food)

    def test_unknown_merchant_returns_none(self):
        self.assertIsNone(guess_category("Starbucks"))
        self.assertIsNone(guess_category("516874******5500"))  # масквана картка, не магазин

    def test_empty_text_returns_none(self):
        self.assertIsNone(guess_category(""))
        self.assertIsNone(guess_category(None))

    def test_new_rule_is_picked_up_without_code_changes(self):
        """The whole point of storing this as seed data, not a hardcoded
        dict: adding a row should be enough."""
        other = Category.objects.create(name="Pharmacy", category_type="expense")
        MerchantCategoryRule.objects.create(merchant_pattern="аптека", category=other)

        self.assertEqual(guess_category("Аптека Низьких Цін"), other)


class TryConvertToTransactionTests(TestCase):
    """try_convert_to_transaction() — the orchestration function called
    both by POST /api/pushes/ in real time and by the
    `parse_pending_pushes` management command. Pushes are saved to the
    DB here (unlike the parser-only tests above) because this function
    reads/writes push.pk directly."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        TrustedBank.objects.create(name="PrivatBank", app_package="ua.privatbank.ap24")
        TrustedBank.objects.create(name="Monobank", app_package="com.ftband.mono")

    def _push(self, **overrides):
        defaults = {
            "user": self.user, "app_package": "ua.privatbank.ap24",
            "title": "Privat24", "body": "+5₴ Зарахування\nБал. 100₴",
            "idempotency_key": "k1", "is_untrusted_source": False,
        }
        defaults.update(overrides)
        return BankPush.objects.create(**defaults)

    def test_untrusted_source_push_is_never_converted(self):
        push = self._push(is_untrusted_source=True)
        try_convert_to_transaction(push)
        self.assertIsNone(BankPush.objects.get(pk=push.pk).transaction)

    def test_recognized_push_creates_and_links_a_transaction(self):
        push = self._push(body="+5₴ Зарахування переказу\nКомісія 0.03₴\nБал. 100₴")
        try_convert_to_transaction(push)

        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertIsNotNone(reloaded.transaction)
        self.assertEqual(reloaded.transaction.amount, Decimal("4.97"))
        self.assertEqual(reloaded.transaction.transaction_type, "income")
        self.assertEqual(reloaded.transaction.user, self.user)
        self.assertEqual(reloaded.transaction.category, None)

    def test_created_transaction_occurred_at_matches_the_push_received_at(self):
        """occurred_at must carry the push's real timestamp, not just
        midnight of its date — that's what lets same-day transactions
        be ordered correctly (see TransactionOrderingTests)."""
        push = self._push(body="+5₴ Зарахування переказу\nКомісія 0.03₴\nБал. 100₴")
        try_convert_to_transaction(push)

        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertEqual(reloaded.transaction.occurred_at, push.received_at)

    def test_recognized_grocery_purchase_is_auto_categorized_as_food(self):
        """End-to-end version of the parser-level guess_category() tests:
        a Monobank purchase at a seeded merchant must come out of
        try_convert_to_transaction() with transaction.category == Food,
        not left Uncategorized. Mirrors real prod push id=38."""
        AccountBalanceSnapshot.objects.create(
            user=self.user, app_package="com.ftband.mono",
            account_hint="com.ftband.mono", balance=Decimal("12060.09"),
        )
        baseline = self._push(
            app_package="com.ftband.mono", title="👈💳 1.00₴",
            body="516874******5500\nБаланс 12060.09₴ 🐇", idempotency_key="k-baseline",
        )
        try_convert_to_transaction(baseline)
        self.assertIsNone(BankPush.objects.get(pk=baseline.pk).transaction)

        push = self._push(
            app_package="com.ftband.mono", title="🍞 1 707.39₴",
            body="Фора\nБаланс 10 352.70₴ 🐇", idempotency_key="k-fora",
        )
        try_convert_to_transaction(push)

        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertIsNotNone(reloaded.transaction)
        self.assertEqual(reloaded.transaction.category, Category.objects.get(name="Food"))

    def test_push_that_matches_no_pattern_is_left_unconverted_without_a_crash(self):
        """Real prod example (push id=15) — a reminder, not a transaction."""
        push = self._push(body="Незабаром буде списано автоплатежі")
        try_convert_to_transaction(push)
        self.assertIsNone(BankPush.objects.get(pk=push.pk).transaction)

    def test_duplicate_content_within_the_window_links_to_the_existing_transaction(self):
        first = self._push(idempotency_key="k1")
        try_convert_to_transaction(first)
        first_txn_id = BankPush.objects.get(pk=first.pk).transaction_id
        self.assertIsNotNone(first_txn_id)

        second = self._push(idempotency_key="k2")  # same user/app_package/title/body
        try_convert_to_transaction(second)

        reloaded_second = BankPush.objects.get(pk=second.pk)
        self.assertEqual(reloaded_second.transaction_id, first_txn_id)
        self.assertIn(f"push #{first.pk}", reloaded_second.parse_note)
        # Only one real Transaction must exist — not two for one real event.
        self.assertEqual(Transaction.objects.count(), 1)

    def test_duplicate_content_outside_the_window_is_treated_as_a_new_transaction(self):
        first = self._push(idempotency_key="k1")
        try_convert_to_transaction(first)

        second = self._push(idempotency_key="k2")
        # Backdate the "first" push well outside the 10s window — auto_now_add
        # ignores a value passed to .create(), so push it back after the fact.
        old_received_at = second.received_at - timedelta(seconds=30)
        BankPush.objects.filter(pk=first.pk).update(received_at=old_received_at)

        try_convert_to_transaction(second)

        self.assertEqual(Transaction.objects.count(), 2)

    def test_parser_exception_does_not_lose_the_push(self):
        """Regression test for critical fix #1: whatever goes wrong
        inside the parser, the push itself must survive untouched."""
        push = self._push()

        with patch("transactions.push_parsing.try_parse_push", side_effect=RuntimeError("boom")):
            try_convert_to_transaction(push)

        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertIsNone(reloaded.transaction)
        self.assertIn("parser error", reloaded.parse_note)
        self.assertIn("boom", reloaded.parse_note)

    def test_very_long_exception_message_is_truncated_to_fit_the_column(self):
        """Regression test for critical fix #2: parse_note is
        CharField(max_length=255). SQLite (this test's DB) doesn't
        enforce that at the DB level, but Postgres (production) raises
        StringDataRightTruncation on an overlong value — the very
        safety net meant to survive "whatever goes wrong" would itself
        crash on prod if a caught exception's message happens to be
        long. Confirmed to be exactly 255 chars here, not "roughly"."""
        push = self._push()
        long_message = "x" * 500

        with patch("transactions.push_parsing.try_parse_push", side_effect=RuntimeError(long_message)):
            try_convert_to_transaction(push)

        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertIsNone(reloaded.transaction)
        self.assertEqual(len(reloaded.parse_note), 255)
        self.assertTrue(reloaded.parse_note.startswith("parser error: "))

    def test_transaction_validation_error_does_not_lose_the_push(self):
        """Regression test for critical fix #1, the other half: even if
        a parser returns an amount Transaction.clean() rejects (e.g. an
        expense over the 100,000 cap), the push survives, unconverted."""
        push = self._push()
        bogus_parsed = ParsedPush(amount=Decimal("200000"), transaction_type="expense", description="x")

        with patch("transactions.push_parsing.try_parse_push", return_value=bogus_parsed):
            try_convert_to_transaction(push)

        reloaded = BankPush.objects.get(pk=push.pk)
        self.assertIsNone(reloaded.transaction)
        self.assertIn("validation failed", reloaded.parse_note)
        self.assertEqual(Transaction.objects.count(), 0)


class ParsePendingPushesCommandTests(TestCase):
    """`manage.py parse_pending_pushes` — the backfill/periodic sweep,
    same underlying function as the real-time path."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        TrustedBank.objects.create(name="PrivatBank", app_package="ua.privatbank.ap24")
        TrustedBank.objects.create(name="Monobank", app_package="com.ftband.mono")

    def test_converts_eligible_pushes(self):
        BankPush.objects.create(
            user=self.user, app_package="ua.privatbank.ap24", title="Privat24",
            body="+5₴ Зарахування\nКомісія 0.03₴\nБал. 100₴", idempotency_key="k1",
        )
        call_command("parse_pending_pushes")

        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(Transaction.objects.first().amount, Decimal("4.97"))

    def test_skips_untrusted_source_pushes(self):
        BankPush.objects.create(
            user=self.user, app_package="com.unknown.bank", title="x",
            body="+5₴ Зарахування\nБал. 100₴", idempotency_key="k1", is_untrusted_source=True,
        )
        call_command("parse_pending_pushes")
        self.assertEqual(Transaction.objects.count(), 0)

    def test_rerunning_the_command_does_not_create_duplicate_transactions(self):
        BankPush.objects.create(
            user=self.user, app_package="ua.privatbank.ap24", title="Privat24",
            body="+5₴ Зарахування\nБал. 100₴", idempotency_key="k1",
        )
        call_command("parse_pending_pushes")
        call_command("parse_pending_pushes")

        self.assertEqual(Transaction.objects.count(), 1)

    def test_real_production_sequence_via_the_command(self):
        """Replays the exact 4 real Monobank pushes from prod through
        the management command end-to-end — exactly one real expense
        must result, not three."""
        pushes = []
        for title, body in [
            ("👈💳 10.00₴", "516874******5500\nБаланс 12 065.09₴ 🐇"),  # id 9
            ("👈💳 10.00₴", "516874******5500\nБаланс 12 065.09₴ 🐇"),  # id 10, dup of 9
            ("👈💳 5.00₴", "516874******5500\nБаланс 12 060.09₴ 🐇"),   # id 11
            ("👈💳 5.00₴", "516874******5500\nБаланс 12 060.09₴ 🐇"),   # id 12, dup of 11
        ]:
            pushes.append(BankPush.objects.create(
                user=self.user, app_package="com.ftband.mono", title=title, body=body,
                idempotency_key=f"mono-{len(pushes)}",
            ))
            # Give each push a distinct, increasing received_at so the
            # 10s duplicate-content window doesn't mask the balance-diff
            # behaviour under test here (that's covered separately above).
            BankPush.objects.filter(pk=pushes[-1].pk).update(
                received_at=timezone.now() - timedelta(minutes=10 * (4 - len(pushes)))
            )

        call_command("parse_pending_pushes")

        self.assertEqual(Transaction.objects.count(), 1)
        txn = Transaction.objects.first()
        self.assertEqual(txn.transaction_type, "expense")
        self.assertEqual(txn.amount, Decimal("5.00"))


class RecategorizePushTransactionsCommandTests(TestCase):
    """`manage.py recategorize_push_transactions` — backfills a
    category onto push-derived transactions that were created before a
    matching MerchantCategoryRule existed (real case: push id=38,
    "Фора", converted before the Food rules were seeded)."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.food = Category.objects.get(name="Food")

    def _txn_from_push(self, description, idempotency_key="k1"):
        txn = Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("10.00"),
            date=timezone.now().date(), description=description,
        )
        push = BankPush.objects.create(
            user=self.user, app_package="com.ftband.mono", title="x", body=description,
            idempotency_key=idempotency_key, transaction=txn,
        )
        return txn, push

    def test_uncategorized_push_transaction_matching_a_rule_gets_categorized(self):
        txn, _ = self._txn_from_push("Фора")
        call_command("recategorize_push_transactions")
        txn.refresh_from_db()
        self.assertEqual(txn.category, self.food)

    def test_push_transaction_matching_no_rule_is_left_uncategorized(self):
        txn, _ = self._txn_from_push("Якийсь невідомий магазин")
        call_command("recategorize_push_transactions")
        txn.refresh_from_db()
        self.assertIsNone(txn.category)

    def test_already_categorized_transaction_is_not_overwritten(self):
        other = Category.objects.create(name="Other expense", category_type="expense")
        txn, _ = self._txn_from_push("Фора")
        txn.category = other
        txn.save(update_fields=["category"])

        call_command("recategorize_push_transactions")

        txn.refresh_from_db()
        self.assertEqual(txn.category, other)

    def test_stale_hardcoded_monobank_description_is_refreshed_from_the_push_body(self):
        """Real prod case: transactions #9/#10/#11 were created back
        when parse_monobank() hardcoded description="Monobank" instead
        of reading the push's first body line — so there's nothing in
        the stored description for guess_category() to match. The
        command must re-derive it from the linked push, not just trust
        the stale stored value."""
        txn = Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("1707.39"),
            date=timezone.now().date(), description="Monobank",
        )
        BankPush.objects.create(
            user=self.user, app_package="com.ftband.mono", title="🍞 1 707.39₴",
            body="Фора\nБаланс 10 352.70₴ 🐇", idempotency_key="k-mono", transaction=txn,
        )

        call_command("recategorize_push_transactions")

        txn.refresh_from_db()
        self.assertEqual(txn.category, self.food)
        self.assertEqual(txn.description, "Фора")

    def test_manual_transaction_without_a_source_push_is_never_touched(self):
        """Explicit safety net for the user's real pre-existing manual
        transaction (92000₴ income, no source_pushes) — must never be
        picked up by this command even if its description happens to
        contain a merchant pattern."""
        manual = Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("92000.00"),
            date=timezone.now().date(), description="Фора",
        )
        call_command("recategorize_push_transactions")
        manual.refresh_from_db()
        self.assertIsNone(manual.category)


class BankPushAPITriggersConversionTests(TestCase):
    """POST /api/pushes/ — confirms the real-time path actually wires up
    try_convert_to_transaction, on top of the pure-function tests above."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        TrustedBank.objects.create(name="PrivatBank", app_package="ua.privatbank.ap24")
        self.pushes_url = reverse("bank-push-list-create")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def test_post_creates_a_linked_transaction_for_a_recognized_push(self):
        response = self.client.post(
            self.pushes_url,
            {
                "app_package": "ua.privatbank.ap24", "title": "Privat24",
                "body": "+5₴ Зарахування\nКомісія 0.03₴\nБал. 100₴", "idempotency_key": "k1",
            },
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        push = BankPush.objects.get(idempotency_key="k1")
        self.assertIsNotNone(push.transaction)
        self.assertEqual(push.transaction.amount, Decimal("4.97"))

        # Regression test: try_convert_to_transaction links the push via
        # a .update() query, which does NOT refresh the in-memory
        # serializer.instance on its own — without an explicit
        # refresh_from_db() in the view, this would show null here even
        # though the DB row (checked above) is correct.
        #
        # Nested serialization (ДЗ 45, Частина 3): `transaction` is the
        # embedded LinkedTransactionSerializer, not just the row's id.
        self.assertEqual(response.json()["transaction"]["id"], push.transaction_id)
        self.assertEqual(response.json()["transaction"]["amount"], "4.97")
        self.assertEqual(response.json()["transaction"]["transaction_type"], "income")

    def test_post_for_an_unrecognized_pattern_still_succeeds_without_a_transaction(self):
        response = self.client.post(
            self.pushes_url,
            {
                "app_package": "ua.privatbank.ap24", "title": "Privat24",
                "body": "Незабаром буде списано автоплатежі", "idempotency_key": "k1",
            },
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        push = BankPush.objects.get(idempotency_key="k1")
        self.assertIsNone(push.transaction)

    def test_post_for_an_untrusted_source_never_attempts_conversion(self):
        response = self.client.post(
            self.pushes_url,
            {
                "app_package": "com.totally.unknown", "title": "x",
                "body": "+5₴ Зарахування\nБал. 100₴", "idempotency_key": "k1",
            },
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        push = BankPush.objects.get(idempotency_key="k1")
        self.assertTrue(push.is_untrusted_source)
        self.assertIsNone(push.transaction)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_retrying_the_same_idempotency_key_does_not_duplicate_the_transaction(self):
        payload = {
            "app_package": "ua.privatbank.ap24", "title": "Privat24",
            "body": "+5₴ Зарахування\nБал. 100₴", "idempotency_key": "k1",
        }
        first = self.client.post(self.pushes_url, payload, **self._auth(self.token))
        second = self.client.post(self.pushes_url, payload, **self._auth(self.token))

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(Transaction.objects.count(), 1)


class CategoryViewSetTests(TestCase):
    """ДЗ 46 — GET/POST/PUT/PATCH/DELETE /api/v2/categories/ via
    CategoryViewSet (ModelViewSet + DefaultRouter). Global catalog —
    same as GET /api/banks/, no per-user scoping."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        self.list_url = reverse("api-category-list")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def _detail_url(self, category_id):
        return reverse("api-category-detail", args=[category_id])

    def test_list_without_a_token_is_rejected(self):
        self.assertEqual(self.client.get(self.list_url).status_code, 401)

    def test_create_list_retrieve_update_partial_update_delete(self):
        create = self.client.post(
            self.list_url, {"name": "Groceries", "category_type": "expense"}, **self._auth(self.token),
        )
        self.assertEqual(create.status_code, 201)
        category_id = create.json()["id"]

        # Global catalog — the seed migration already ships a few
        # default categories, so assert "ours is in there" rather than
        # an exact count.
        listed = self.client.get(self.list_url, **self._auth(self.token))
        self.assertEqual(listed.status_code, 200)
        self.assertIn("Groceries", [c["name"] for c in listed.json()])

        retrieved = self.client.get(self._detail_url(category_id), **self._auth(self.token))
        self.assertEqual(retrieved.status_code, 200)
        self.assertEqual(retrieved.json()["name"], "Groceries")

        put = self.client.put(
            self._detail_url(category_id),
            {"name": "Supermarket", "category_type": "expense"},
            content_type="application/json",
            **self._auth(self.token),
        )
        self.assertEqual(put.status_code, 200)
        self.assertEqual(put.json()["name"], "Supermarket")

        patch = self.client.patch(
            self._detail_url(category_id),
            {"icon": "🍎"},
            content_type="application/json",
            **self._auth(self.token),
        )
        self.assertEqual(patch.status_code, 200)
        self.assertEqual(patch.json()["icon"], "🍎")

        delete = self.client.delete(self._detail_url(category_id), **self._auth(self.token))
        self.assertEqual(delete.status_code, 204)
        self.assertEqual(Category.objects.filter(pk=category_id).count(), 0)


class TransactionViewSetTests(TestCase):
    """ДЗ 46 — GET/POST/PUT/PATCH/DELETE /api/v2/transactions/, plus
    the "categorize" @action and the transaction_type/category query
    filters."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        self.food, _ = Category.objects.get_or_create(name="Food", category_type="expense")
        self.salary, _ = Category.objects.get_or_create(name="Salary", category_type="income")
        self.list_url = reverse("api-transaction-list")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def _detail_url(self, transaction_id):
        return reverse("api-transaction-detail", args=[transaction_id])

    def _categorize_url(self, transaction_id):
        return reverse("api-transaction-categorize", args=[transaction_id])

    def test_list_without_a_token_is_rejected(self):
        self.assertEqual(self.client.get(self.list_url).status_code, 401)

    def test_list_only_shows_the_current_users_transactions(self):
        Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("10.00"), date=TODAY,
        )
        Transaction.objects.create(
            user=self.other_user, transaction_type="expense", amount=Decimal("20.00"), date=TODAY,
        )

        response = self.client.get(self.list_url, **self._auth(self.token))

        self.assertEqual(len(response.json()), 1)

    def test_create_sets_user_from_the_token_not_the_request_body(self):
        """perform_create() — a client can't impersonate another user
        even by explicitly sending a "user" field, because the
        serializer doesn't expose one at all."""
        response = self.client.post(
            self.list_url,
            {"transaction_type": "expense", "amount": "15.50", "date": str(TODAY), "user": self.other_user.pk},
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        txn = Transaction.objects.get(pk=response.json()["id"])
        self.assertEqual(txn.user, self.user)

    def test_create_rejects_a_zero_or_negative_amount(self):
        response = self.client.post(
            self.list_url,
            {"transaction_type": "expense", "amount": "0.00", "date": str(TODAY)},
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("amount", response.json())

    def test_create_rejects_a_suspiciously_large_expense(self):
        """Mirrors Transaction.clean()'s own rule - duplicated in
        TransactionSerializer.validate() so this is a clean 400, not
        an unhandled django.core.exceptions.ValidationError (500)
        from inside .save()."""
        response = self.client.post(
            self.list_url,
            {"transaction_type": "expense", "amount": "200000.00", "date": str(TODAY)},
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("amount", response.json())

    def test_create_rejects_a_category_whose_type_does_not_match(self):
        response = self.client.post(
            self.list_url,
            {"transaction_type": "income", "amount": "5.00", "date": str(TODAY), "category": self.food.pk},
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("category", response.json())

    def test_retrieve_update_partial_update_delete_are_scoped_to_the_owner(self):
        mine = Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("10.00"), date=TODAY,
        )
        others = Transaction.objects.create(
            user=self.other_user, transaction_type="expense", amount=Decimal("20.00"), date=TODAY,
        )

        self.assertEqual(self.client.get(self._detail_url(mine.pk), **self._auth(self.token)).status_code, 200)
        self.assertEqual(self.client.get(self._detail_url(others.pk), **self._auth(self.token)).status_code, 404)

        patch = self.client.patch(
            self._detail_url(mine.pk), {"amount": "12.34"}, content_type="application/json", **self._auth(self.token),
        )
        self.assertEqual(patch.status_code, 200)
        self.assertEqual(patch.json()["amount"], "12.34")

        self.assertEqual(
            self.client.patch(
                self._detail_url(others.pk), {"amount": "1.00"}, content_type="application/json", **self._auth(self.token),
            ).status_code,
            404,
        )

        delete = self.client.delete(self._detail_url(mine.pk), **self._auth(self.token))
        self.assertEqual(delete.status_code, 204)
        self.assertEqual(Transaction.objects.filter(pk=mine.pk).count(), 0)

    def test_filter_by_transaction_type(self):
        Transaction.objects.create(user=self.user, transaction_type="income", amount=Decimal("5.00"), date=TODAY)
        Transaction.objects.create(user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY)

        response = self.client.get(self.list_url, {"transaction_type": "income"}, **self._auth(self.token))

        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]["transaction_type"], "income")

    def test_filter_by_category(self):
        Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY, category=self.food,
        )
        Transaction.objects.create(user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY)

        response = self.client.get(self.list_url, {"category": self.food.pk}, **self._auth(self.token))

        self.assertEqual(len(response.json()), 1)

    def test_ordering_by_amount(self):
        small = Transaction.objects.create(user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY)
        large = Transaction.objects.create(user=self.user, transaction_type="expense", amount=Decimal("50.00"), date=TODAY)

        ascending = self.client.get(self.list_url, {"ordering": "amount"}, **self._auth(self.token)).json()
        self.assertEqual([t["id"] for t in ascending], [small.pk, large.pk])

        descending = self.client.get(self.list_url, {"ordering": "-amount"}, **self._auth(self.token)).json()
        self.assertEqual([t["id"] for t in descending], [large.pk, small.pk])

    def test_search_by_description(self):
        Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY, description="Coffee shop",
        )
        Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY, description="Taxi ride",
        )

        response = self.client.get(self.list_url, {"search": "coffee"}, **self._auth(self.token))

        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]["description"], "Coffee shop")

    def test_categorize_action_sets_the_category(self):
        txn = Transaction.objects.create(user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY)

        response = self.client.post(
            self._categorize_url(txn.pk), {"category": self.food.pk}, **self._auth(self.token),
        )

        self.assertEqual(response.status_code, 200)
        txn.refresh_from_db()
        self.assertEqual(txn.category, self.food)

    def test_categorize_action_rejects_a_mismatched_category_type(self):
        txn = Transaction.objects.create(user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY)

        response = self.client.post(
            self._categorize_url(txn.pk), {"category": self.salary.pk}, **self._auth(self.token),
        )

        self.assertEqual(response.status_code, 400)
        txn.refresh_from_db()
        self.assertIsNone(txn.category)

    def test_categorize_action_cannot_be_used_on_someone_elses_transaction(self):
        others = Transaction.objects.create(
            user=self.other_user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY,
        )
        response = self.client.post(
            self._categorize_url(others.pk), {"category": self.food.pk}, **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 404)

    def test_monthly_report_matches_get_monthly_stats_directly(self):
        """Not new business logic — this action just exposes
        Transaction.get_monthly_stats() (already used by the web
        report and by StatisticsAPIView) over the API."""
        Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("1000.00"), date=TODAY, category=self.salary,
        )
        Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("300.00"), date=TODAY, category=self.food,
        )

        response = self.client.get(
            reverse("api-transaction-monthly-report"),
            {"month": TODAY.month, "year": TODAY.year},
            **self._auth(self.token),
        )

        self.assertEqual(response.status_code, 200)
        expected = Transaction.get_monthly_stats(self.user, TODAY.month, TODAY.year)
        self.assertEqual(Decimal(response.json()["income"]), expected["income"])
        self.assertEqual(Decimal(response.json()["expense"]), expected["expense"])
        self.assertEqual(Decimal(response.json()["balance"]), expected["balance"])

    def test_monthly_report_defaults_year_to_the_current_one(self):
        Transaction.objects.create(
            user=self.user, transaction_type="income", amount=Decimal("50.00"), date=TODAY,
        )
        response = self.client.get(
            reverse("api-transaction-monthly-report"), {"month": TODAY.month}, **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Decimal(response.json()["income"]), Decimal("50.00"))

    def test_monthly_report_without_a_month_is_rejected(self):
        response = self.client.get(reverse("api-transaction-monthly-report"), **self._auth(self.token))
        self.assertEqual(response.status_code, 400)
        self.assertIn("month", response.json())

    def test_monthly_report_rejects_a_month_out_of_range(self):
        response = self.client.get(
            reverse("api-transaction-monthly-report"), {"month": 13}, **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 400)

    def test_monthly_report_rejects_a_non_numeric_month(self):
        response = self.client.get(
            reverse("api-transaction-monthly-report"), {"month": "abc"}, **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 400)

    def test_monthly_report_is_scoped_to_the_current_user(self):
        Transaction.objects.create(
            user=self.other_user, transaction_type="income", amount=Decimal("99999.00"), date=TODAY,
        )
        response = self.client.get(
            reverse("api-transaction-monthly-report"), {"month": TODAY.month, "year": TODAY.year},
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Decimal(response.json()["income"]), Decimal("0"))

    def test_monthly_report_without_a_token_is_rejected(self):
        response = self.client.get(reverse("api-transaction-monthly-report"), {"month": TODAY.month})
        self.assertEqual(response.status_code, 401)


class IsOwnerPermissionTests(TestCase):
    """ДЗ47: direct tests for the IsOwner permission class itself —
    on top of the *_scoped_to_the_owner tests already in
    TransactionViewSetTests/BudgetViewSetTests, which only prove the
    user-facing 404 that get_queryset()'s filtering already produces.
    These tests exercise has_object_permission() directly, proving
    the second, explicit rubric-required gate actually exists and
    actually works — not just that get_queryset() alone happens to
    produce the right status code."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")

    def test_owner_matches_own_transaction(self):
        txn = Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY,
        )
        self.assertTrue(IsOwner().has_object_permission(RequestStub(self.user), None, txn))

    def test_non_owner_does_not_match_someone_elses_transaction(self):
        txn = Transaction.objects.create(
            user=self.other_user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY,
        )
        self.assertFalse(IsOwner().has_object_permission(RequestStub(self.user), None, txn))

    def test_non_owner_matches_nothing_for_a_budget_either(self):
        """Same permission class is reused on BudgetViewSet — confirm
        it works on a different model too, since it only ever reads
        obj.user, not anything Transaction-specific."""
        food, _ = Category.objects.get_or_create(name="Food", category_type="expense")
        budget = Budget.objects.create(
            user=self.other_user, category=food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=Decimal("100.00"),
        )
        self.assertFalse(IsOwner().has_object_permission(RequestStub(self.user), None, budget))

    def test_non_owner_gets_403_on_a_transaction_that_IS_in_their_queryset(self):
        """End-to-end proof that has_object_permission() is a REAL,
        separate gate, not just decoration: temporarily widen
        get_queryset() so a non-owner's lookup succeeds past that
        filter, and confirm IsOwner alone still blocks it with 403 —
        rather than only ever observing the 404 that get_queryset()
        already produces on its own in the normal, unmodified flow."""
        token = Token.objects.create(user=self.user)
        others_txn = Transaction.objects.create(
            user=self.other_user, transaction_type="expense", amount=Decimal("5.00"), date=TODAY,
        )
        url = reverse("api-transaction-detail", args=[others_txn.pk])

        with patch.object(TransactionViewSet, "get_queryset", lambda self: Transaction.objects.all()):
            response = self.client.get(url, HTTP_AUTHORIZATION=f"Token {token.key}")

        self.assertEqual(response.status_code, 403)


class RequestStub:
    """Minimal stand-in for a DRF Request — IsOwner.has_object_permission()
    only ever reads request.user, so a real request/view isn't needed
    to unit-test the permission class directly."""

    def __init__(self, user):
        self.user = user


class BudgetViewSetTests(TestCase):
    """ДЗ 46 — GET/POST/PUT/PATCH/DELETE /api/v2/budgets/, plus the
    "status" @action and the by-hand unique-together check."""

    def setUp(self):
        self.user = User.objects.create_user("alice", password="pass12345")
        self.other_user = User.objects.create_user("bob", password="pass12345")
        self.token = Token.objects.create(user=self.user)
        self.food, _ = Category.objects.get_or_create(name="Food", category_type="expense")
        self.list_url = reverse("api-budget-list")

    @staticmethod
    def _auth(token):
        return {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def _detail_url(self, budget_id):
        return reverse("api-budget-detail", args=[budget_id])

    def _status_url(self, budget_id):
        return reverse("api-budget-status", args=[budget_id])

    def test_list_without_a_token_is_rejected(self):
        self.assertEqual(self.client.get(self.list_url).status_code, 401)

    def test_list_only_shows_the_current_users_budgets(self):
        Budget.objects.create(user=self.user, category=self.food, period_type="monthly", month=1, year=2026, limit=Decimal("100"))
        Budget.objects.create(user=self.other_user, category=self.food, period_type="monthly", month=1, year=2026, limit=Decimal("100"))

        response = self.client.get(self.list_url, **self._auth(self.token))

        self.assertEqual(len(response.json()), 1)

    def test_create_sets_user_from_the_token(self):
        response = self.client.post(
            self.list_url,
            {"category": self.food.pk, "period_type": "monthly", "month": 1, "year": 2026, "limit": "500.00"},
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 201)
        budget = Budget.objects.get(pk=response.json()["id"])
        self.assertEqual(budget.user, self.user)

    def test_monthly_budget_without_month_or_year_is_rejected(self):
        response = self.client.post(
            self.list_url,
            {"category": self.food.pk, "period_type": "monthly", "limit": "500.00"},
            **self._auth(self.token),
        )
        self.assertEqual(response.status_code, 400)

    def test_duplicate_budget_for_the_same_category_and_period_is_rejected(self):
        """Mirrors BudgetForm's own documented gotcha: `user` isn't a
        serializer field, so DRF's auto UniqueTogetherValidator never
        fires on its own here - validate() must check by hand, or this
        would otherwise 500 on the DB's unique_together constraint."""
        Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly", month=1, year=2026, limit=Decimal("100"),
        )

        response = self.client.post(
            self.list_url,
            {"category": self.food.pk, "period_type": "monthly", "month": 1, "year": 2026, "limit": "500.00"},
            **self._auth(self.token),
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Budget.objects.filter(user=self.user).count(), 1)

    def test_updating_a_budget_does_not_collide_with_itself(self):
        """The duplicate check above must exclude self.instance when
        updating, or every PATCH to an unchanged budget would 400
        against its own existing row."""
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly", month=1, year=2026, limit=Decimal("100"),
        )

        response = self.client.patch(
            self._detail_url(budget.pk), {"limit": "150.00"}, content_type="application/json", **self._auth(self.token),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["limit"], "150.00")

    def test_retrieve_and_delete_are_scoped_to_the_owner(self):
        others = Budget.objects.create(
            user=self.other_user, category=self.food, period_type="monthly", month=1, year=2026, limit=Decimal("100"),
        )

        self.assertEqual(self.client.get(self._detail_url(others.pk), **self._auth(self.token)).status_code, 404)
        self.assertEqual(self.client.delete(self._detail_url(others.pk), **self._auth(self.token)).status_code, 404)

    def test_status_action_matches_the_model_methods(self):
        budget = Budget.objects.create(
            user=self.user, category=self.food, period_type="monthly",
            month=TODAY.month, year=TODAY.year, limit=Decimal("100.00"),
        )
        Transaction.objects.create(
            user=self.user, transaction_type="expense", amount=Decimal("30.00"), date=TODAY, category=self.food,
        )

        response = self.client.get(self._status_url(budget.pk), **self._auth(self.token))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Decimal(response.json()["spent"]), budget.get_spent())
        self.assertEqual(Decimal(response.json()["remaining"]), budget.get_remaining())
        self.assertEqual(response.json()["is_exceeded"], budget.is_exceeded())
