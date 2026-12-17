from datetime import date

from django import forms

from .models import Budget, Category, Transaction, TrustedBank

MONTH_CHOICES = [
    (1, "January"), (2, "February"), (3, "March"), (4, "April"),
    (5, "May"), (6, "June"), (7, "July"), (8, "August"),
    (9, "September"), (10, "October"), (11, "November"), (12, "December"),
]


class TransactionForm(forms.ModelForm):
    """Form for creating and editing a transaction.

    Income and expense each have their own category list (see
    `Category.category_type`). The `category` field lists every category,
    grouped into "Income"/"Expense" optgroups, and JS (static/js/main.js)
    hides the options that don't match the currently selected
    `transaction_type` — but since JS can be bypassed, `clean()` re-checks
    the pairing server-side too.
    """

    class Meta:
        model = Transaction
        fields = [
            "transaction_type",
            "category",
            "amount",
            "date",
            "description",
        ]
        widgets = {
            "transaction_type": forms.Select(attrs={"class": "field", "id": "id_transaction_type"}),
            "category": forms.Select(attrs={"class": "field", "id": "id_category"}),
            "amount": forms.NumberInput(attrs={
                "class": "field",
                "step": "0.01",
                "min": "0.01",
                "placeholder": "0.00",
                "autofocus": True,
            }),
            "date": forms.DateInput(attrs={"class": "field", "type": "date"}),
            "description": forms.Textarea(attrs={
                "class": "field",
                "rows": 3,
                "placeholder": "Optional note",
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = Category.objects.all()
        self.fields["category"].label_from_instance = lambda c: c.name

    def clean_amount(self):
        amount = self.cleaned_data.get("amount")
        if amount is not None and amount <= 0:
            raise forms.ValidationError("Amount must be greater than zero")
        return amount

    def clean_date(self):
        transaction_date = self.cleaned_data.get("date")
        if transaction_date and transaction_date > date.today():
            raise forms.ValidationError("Transaction date can't be in the future")
        return transaction_date

    def clean(self):
        cleaned_data = super().clean()
        transaction_type = cleaned_data.get("transaction_type")
        category = cleaned_data.get("category")
        if transaction_type and category and category.category_type != transaction_type:
            self.add_error(
                "category",
                f"'{category.name}' is a {category.get_category_type_display().lower()} category, "
                f"not a match for '{dict(Transaction.TYPE_CHOICES)[transaction_type]}'.",
            )
        return cleaned_data


class CategoryForm(forms.ModelForm):
    """Form for creating and editing a category (income or expense)."""

    class Meta:
        model = Category
        fields = ["name", "category_type", "description", "icon"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "field", "placeholder": "e.g. Groceries", "autofocus": True}),
            "category_type": forms.Select(attrs={"class": "field"}),
            "description": forms.Textarea(attrs={"class": "field", "rows": 2, "placeholder": "Optional"}),
            "icon": forms.TextInput(attrs={"class": "field", "placeholder": "e.g. 🍔 (optional)"}),
        }


class BudgetForm(forms.ModelForm):
    """Form for creating and editing a budget — monthly (one month+year),
    yearly (a whole year), or permanent (no end date, totals all-time).

    Only expense categories make sense for a spending limit, so the
    `category` field is restricted to those (mirrors the model's own
    docstring: income budgets aren't a concept here).

    `month`/`year` are required or cleared depending on `period_type` (see
    `clean()`) — the create/edit template also hides whichever of the two
    fields doesn't apply, via JS, as a UX nicety; the real enforcement is
    here, since JS can be bypassed.

    `user` isn't a form field, and Django's `validate_unique()` silently
    *skips* a `unique_together` constraint entirely as soon as any one of
    its fields (here, `user`) isn't on the form — so the
    `unique_together = ["user", "category", "period_type", "month", "year"]`
    on `Budget` would otherwise never be checked here, and a duplicate would
    only surface as an unhandled `IntegrityError` (500) at `.save()`.
    `clean()` below checks it by hand instead, using `self.instance.user` —
    which the view always sets before validating (`Budget(user=...)` for
    create, the fetched instance for update).
    """

    class Meta:
        model = Budget
        fields = ["category", "period_type", "month", "year", "limit"]
        widgets = {
            "category": forms.Select(attrs={"class": "field", "autofocus": True}),
            "period_type": forms.Select(attrs={"class": "field", "id": "id_period_type"}),
            "month": forms.Select(choices=[("", "—")] + MONTH_CHOICES, attrs={"class": "field", "id": "id_month"}),
            "year": forms.NumberInput(attrs={"class": "field", "min": "2020", "max": "2100", "id": "id_year"}),
            "limit": forms.NumberInput(attrs={"class": "field", "step": "0.01", "min": "0.01", "placeholder": "0.00"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = Category.objects.filter(category_type="expense")
        self.fields["category"].label_from_instance = lambda c: c.name
        self.fields["month"].required = False
        self.fields["year"].required = False

    def clean_limit(self):
        limit = self.cleaned_data.get("limit")
        if limit is not None and limit <= 0:
            raise forms.ValidationError("Limit must be greater than zero")
        return limit

    def clean_month(self):
        month = self.cleaned_data.get("month")
        if month is not None and not 1 <= month <= 12:
            raise forms.ValidationError("Month must be between 1 and 12")
        return month

    def clean_year(self):
        year = self.cleaned_data.get("year")
        if year is not None and not 2000 <= year <= 2100:
            raise forms.ValidationError("Year must be between 2000 and 2100")
        return year

    def clean(self):
        cleaned_data = super().clean()
        period_type = cleaned_data.get("period_type")
        category = cleaned_data.get("category")
        month = cleaned_data.get("month")
        year = cleaned_data.get("year")

        if period_type == "monthly":
            if not month:
                self.add_error("month", "Required for a monthly budget.")
            if not year:
                self.add_error("year", "Required for a monthly budget.")
        elif period_type == "yearly":
            if not year:
                self.add_error("year", "Required for a yearly budget.")
            cleaned_data["month"] = None
        elif period_type == "permanent":
            cleaned_data["month"] = None
            cleaned_data["year"] = None

        month = cleaned_data.get("month")
        year = cleaned_data.get("year")
        user = self.instance.user

        has_field_errors = any(field in self.errors for field in ("month", "year", "category", "period_type"))
        if category and period_type and user and not has_field_errors:
            duplicates = Budget.objects.filter(
                user=user, category=category, period_type=period_type, month=month, year=year
            )
            if self.instance.pk:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            if duplicates.exists():
                period_label = {"monthly": f"{month}/{year}", "yearly": str(year), "permanent": "permanent"}[period_type]
                raise forms.ValidationError(
                    f"A {period_type} budget for '{category.name}' ({period_label}) already exists."
                )
        return cleaned_data


class TrustedBankForm(forms.ModelForm):
    class Meta:
        model = TrustedBank
        fields = ["name", "app_package"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "field", "placeholder": "e.g. PrivatBank", "autofocus": True}),
            "app_package": forms.TextInput(attrs={"class": "field", "placeholder": "e.g. com.privatbank24"}),
        }
