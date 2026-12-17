from datetime import date

from django import forms

from .models import Category, Transaction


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
