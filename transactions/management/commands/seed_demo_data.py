"""Homework 42 (Django Admin: users, groups, permissions) + Homework 43
(auth: a non-staff account pair with no admin access) demo data.

Idempotent: safe to run more than once (uses get_or_create throughout).

    python manage.py seed_demo_data
"""

from datetime import date, timedelta

from django.contrib.auth.models import Group, Permission, User
from django.core.management.base import BaseCommand

from transactions.models import Account, Budget, Category, Transaction

MANAGED_MODELS = [Category, Transaction, Budget, Account]


class Command(BaseCommand):
    help = (
        "Seed Homework 42 + 43 demo data: superuser, two staff users, two groups with "
        "permissions, two non-staff regular users, and sample records."
    )

    def handle(self, *args, **options):
        admin_user = self._create_user("admin", "admin12345", is_staff=True, is_superuser=True)
        manager_user = self._create_user("manager", "manager12345", is_staff=True)
        editor_user = self._create_user("editor", "editor12345", is_staff=True)

        # Homework 43, task 9: two *regular* users, confirmed to have no
        # admin access (is_staff=False) — distinct from manager/editor
        # above, which are deliberately staff for the Homework 42 permission
        # groups demo.
        self._create_user("devtester", "devtester123")
        self._create_user("devtester2", "devtester2pass")

        managers_group = self._create_group("Managers", actions=["add", "change", "delete", "view"])
        editors_group = self._create_group("Editors", actions=["add", "change", "view"])

        manager_user.groups.add(managers_group)
        editor_user.groups.add(editors_group)

        self._seed_transactions_and_budgets(manager_user, editor_user)

        self.stdout.write(self.style.SUCCESS(
            "Done. Admin/groups (Homework 42): admin/admin12345 (superuser), "
            "manager/manager12345 (Managers), editor/editor12345 (Editors, no delete) — all log in at /admin/. "
            "Regular users (Homework 43): devtester/devtester123, devtester2/devtester2pass — "
            "no admin access, log in at /accounts/login/."
        ))

    def _create_user(self, username, password, is_staff=False, is_superuser=False):
        user, created = User.objects.get_or_create(
            username=username,
            defaults={"is_staff": is_staff, "is_superuser": is_superuser},
        )
        if created:
            user.set_password(password)
            user.save()
            self.stdout.write(f"Created user '{username}'.")
        return user

    def _create_group(self, name, actions):
        group, _ = Group.objects.get_or_create(name=name)
        permissions = []
        for model in MANAGED_MODELS:
            codenames = [f"{action}_{model._meta.model_name}" for action in actions]
            permissions += list(Permission.objects.filter(
                content_type__app_label="transactions",
                codename__in=codenames,
            ))
        group.permissions.set(permissions)
        self.stdout.write(f"Group '{name}': {len(permissions)} permissions ({', '.join(actions)}).")
        return group

    def _seed_transactions_and_budgets(self, manager_user, editor_user):
        expense_categories = list(Category.objects.filter(category_type="expense"))
        income_categories = list(Category.objects.filter(category_type="income"))
        today = date.today()

        if Transaction.objects.filter(user__in=[manager_user, editor_user]).count() < 10:
            plan = [
                (manager_user, "expense", 0, 250, "Groceries"),
                (manager_user, "expense", 1, 120, "Bus pass"),
                (manager_user, "expense", 2, 400, "Cinema night"),
                (manager_user, "income", 0, 20000, "Monthly salary"),
                (manager_user, "income", 1, 3000, "Side project"),
                (manager_user, "expense", 0, 180, "Weekend shopping"),
                (editor_user, "expense", 1, 90, "Taxi"),
                (editor_user, "expense", 2, 300, "Concert ticket"),
                (editor_user, "income", 0, 18500, "Monthly salary"),
                (editor_user, "expense", 0, 220, "Dinner out"),
                (editor_user, "income", 1, 1500, "Freelance gig"),
                (manager_user, "expense", 2, 150, "Streaming subscription"),
            ]
            for i, (user, ttype, cat_idx, amount, desc) in enumerate(plan):
                categories = expense_categories if ttype == "expense" else income_categories
                category = categories[cat_idx % len(categories)] if categories else None
                Transaction.objects.get_or_create(
                    user=user,
                    description=desc,
                    date=today - timedelta(days=i * 3),
                    defaults={
                        "category": category,
                        "transaction_type": ttype,
                        "amount": amount,
                    },
                )
            self.stdout.write("Seeded demo transactions.")

        if Budget.objects.filter(user__in=[manager_user, editor_user]).count() < 5:
            budget_plan = [
                (manager_user, 0, 1000),
                (manager_user, 1, 500),
                (manager_user, 2, 500),
                (editor_user, 0, 1200),
                (editor_user, 1, 400),
                (editor_user, 2, 600),
            ]
            for user, cat_idx, limit in budget_plan:
                if not expense_categories:
                    break
                category = expense_categories[cat_idx % len(expense_categories)]
                Budget.objects.get_or_create(
                    user=user,
                    category=category,
                    month=today.month,
                    year=today.year,
                    defaults={"limit": limit},
                )
            self.stdout.write("Seeded demo budgets.")
