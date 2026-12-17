import csv
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from .forms import BudgetForm, CategoryForm, TransactionForm, TrustedBankForm
from .models import BankPush, Budget, Category, DevicePingLog, Transaction, TrustedBank

PROJECT_NAME = "AuraFi"

EXCHANGE_RATES = {
    "UAH": 1.0,
    "USD": 41.5,
    "EUR": 43.8,
}


@login_required
def home(request):
    today = date.today()
    stats = Transaction.get_monthly_stats(request.user, today.month, today.year)
    recent_transactions = Transaction.objects.filter(user=request.user).select_related("category")[:5]

    context = {
        "title": "Dashboard",
        "total_income": stats["income"],
        "total_expense": stats["expense"],
        "balance": stats["balance"],
        "recent_transactions": recent_transactions,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/home.html", context)


@login_required
def bank_pushes_list(request):
    pushes = BankPush.objects.filter(user=request.user).select_related("transaction")[:200]
    context = {
        "title": "Bank pushes",
        "project_name": PROJECT_NAME,
        "pushes": pushes,
    }
    return render(request, "transactions/bank_pushes_list.html", context)


@login_required
def bank_pushes_data(request):
    pushes = BankPush.objects.filter(user=request.user).select_related("transaction")[:200]
    data = [
        {
            "received_at": p.received_at.strftime("%Y-%m-%d %H:%M:%S"),
            "app_package": p.app_package,
            "title": p.title,
            "body": p.body,
            "is_stale": p.is_stale,
            "is_untrusted_source": p.is_untrusted_source,
            "transaction": {
                "transaction_type": p.transaction.get_transaction_type_display(),
                "amount": str(p.transaction.amount),
            } if p.transaction_id else None,
        }
        for p in pushes
    ]
    return JsonResponse({"pushes": data})


@login_required
def device_pings_list(request):
    """Full ping history for the current user — DevicePing (used by the
    is_stale check on pushes) only ever keeps the latest timestamp, so
    this reads from DevicePingLog instead to actually show it as a
    table, with any gap between consecutive pings flagged the same way
    an is_stale push is."""
    pings = list(DevicePingLog.objects.filter(user=request.user)[:200])
    timeout = timedelta(seconds=settings.PUSH_PING_TIMEOUT_SECONDS)

    rows = []
    for i, ping in enumerate(pings):
        # pings is newest-first, so the chronologically *previous* ping
        # (the one to measure the gap against) is the *next* item here.
        earlier = pings[i + 1] if i + 1 < len(pings) else None
        gap = (ping.received_at - earlier.received_at) if earlier else None
        rows.append({"ping": ping, "gap": gap, "is_overdue": gap is not None and gap > timeout})

    context = {
        "title": "Pings",
        "project_name": PROJECT_NAME,
        "rows": rows,
        "timeout_seconds": settings.PUSH_PING_TIMEOUT_SECONDS,
    }
    return render(request, "transactions/device_pings_list.html", context)


def _filtered_transactions(request):
    """Shared by the list page and the CSV export, so both apply the same
    type/search filters to the same transactions."""
    transactions = Transaction.objects.filter(user=request.user).select_related("category")

    type_filter = request.GET.get("type")
    if type_filter in ("income", "expense"):
        transactions = transactions.filter(transaction_type=type_filter)

    search = request.GET.get("search")
    if search:
        transactions = transactions.filter(description__icontains=search)

    return transactions, type_filter, search


@login_required
def transactions_list(request):
    transactions, type_filter, search = _filtered_transactions(request)

    context = {
        "title": "My Transactions",
        "transactions": transactions,
        "type_filter": type_filter,
        "search": search,
        "categories": Category.objects.all(),
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transactions_list.html", context)


@login_required
def export_transactions_csv(request):
    """CSV export of the currently filtered transaction list."""
    transactions, _, _ = _filtered_transactions(request)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="transactions.csv"'

    writer = csv.writer(response)
    writer.writerow(["Date", "Category", "Type", "Amount", "Description"])
    for t in transactions:
        writer.writerow([
            t.date,
            t.category.name if t.category else "Uncategorized",
            t.get_transaction_type_display(),
            t.amount,
            t.description,
        ])

    return response


@login_required
def transaction_bulk_recategorize(request):
    """Apply one category to many selected transactions at once — skips
    any transaction whose type doesn't match the chosen category, since a
    transaction's category must always match its income/expense type."""
    if request.method == "POST":
        category_id = request.POST.get("category", "")
        transaction_ids = [tid for tid in request.POST.getlist("transaction_ids") if tid.isdigit()]
        category = Category.objects.filter(id=category_id).first() if category_id.isdigit() else None

        if not category:
            messages.error(request, "Pick a valid category.")
        elif not transaction_ids:
            messages.warning(request, "No transactions were selected.")
        else:
            updated = Transaction.objects.filter(
                id__in=transaction_ids,
                user=request.user,
                transaction_type=category.category_type,
            ).update(category=category)
            skipped = len(transaction_ids) - updated

            if updated:
                messages.success(request, f"Recategorized {updated} transaction(s) to '{category.name}'.")
            if skipped:
                messages.warning(
                    request,
                    f"Skipped {skipped} transaction(s) that aren't "
                    f"{category.get_category_type_display().lower()} transactions.",
                )

    querystring = request.POST.get("querystring", "")
    redirect_url = "transactions:transactions_list"
    response = redirect(redirect_url)
    if querystring:
        response["Location"] += f"?{querystring}"
    return response


@login_required
def transaction_detail(request, transaction_id):
    transaction = get_object_or_404(Transaction, id=transaction_id, user=request.user)

    context = {
        "title": "Transaction details",
        "transaction": transaction,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transaction_detail.html", context)


def _categories_json():
    return list(Category.objects.values("id", "name", "category_type"))


@login_required
def transaction_create(request):
    form = TransactionForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        transaction = form.save(commit=False)
        transaction.user = request.user
        transaction.save()
        messages.success(request, "Transaction created.")
        return redirect("transactions:transaction_detail", transaction_id=transaction.id)

    context = {
        "title": "New transaction",
        "form": form,
        "categories_json": _categories_json(),
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transaction_form.html", context)


@login_required
def transaction_update(request, transaction_id):
    transaction = get_object_or_404(Transaction, id=transaction_id)
    if transaction.user != request.user:
        raise PermissionDenied("You can only edit your own transactions.")
    form = TransactionForm(request.POST or None, instance=transaction)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Transaction updated.")
        return redirect("transactions:transaction_detail", transaction_id=transaction.id)

    context = {
        "title": "Edit transaction",
        "form": form,
        "transaction": transaction,
        "categories_json": _categories_json(),
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transaction_form.html", context)


@login_required
def transaction_delete(request, transaction_id):
    transaction = get_object_or_404(Transaction, id=transaction_id)
    if transaction.user != request.user:
        raise PermissionDenied("You can only delete your own transactions.")

    if request.method == "POST":
        transaction.delete()
        messages.success(request, "Transaction deleted.")
        return redirect("transactions:transactions_list")

    context = {
        "title": "Delete transaction",
        "transaction": transaction,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transaction_confirm_delete.html", context)


@login_required
def category_list(request):
    income_categories = Category.objects.filter(category_type="income")
    expense_categories = Category.objects.filter(category_type="expense")

    context = {
        "title": "Categories",
        "income_categories": income_categories,
        "expense_categories": expense_categories,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/category_list.html", context)


@login_required
def category_create(request):
    form = CategoryForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Category created.")
        return redirect("transactions:category_list")

    context = {
        "title": "New category",
        "form": form,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/category_form.html", context)


@login_required
def category_update(request, category_id):
    category = get_object_or_404(Category, id=category_id)
    form = CategoryForm(request.POST or None, instance=category)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Category updated.")
        return redirect("transactions:category_list")

    context = {
        "title": "Edit category",
        "form": form,
        "category": category,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/category_form.html", context)


@login_required
def category_delete(request, category_id):
    category = get_object_or_404(Category, id=category_id)

    if request.method == "POST":
        budget_count = category.budget_set.count()
        category.delete()
        if budget_count:
            messages.success(request, f"Category deleted, along with {budget_count} budget(s) that used it.")
        else:
            messages.success(request, "Category deleted.")
        return redirect("transactions:category_list")

    context = {
        "title": "Delete category",
        "category": category,
        "affected_budgets": category.budget_set.count(),
        "affected_transactions": category.transactions.count(),
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/category_confirm_delete.html", context)


@login_required
def income_list(request):
    income_transactions = Transaction.objects.filter(user=request.user, transaction_type="income").select_related("category")
    total = income_transactions.aggregate(total=Sum("amount"))["total"] or 0

    context = {
        "title": "Income",
        "transactions": income_transactions,
        "total": total,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transactions_list.html", context)


@login_required
def expense_list(request):
    expense_transactions = Transaction.objects.filter(user=request.user, transaction_type="expense").select_related("category")
    total = expense_transactions.aggregate(total=Sum("amount"))["total"] or 0

    context = {
        "title": "Expenses",
        "transactions": expense_transactions,
        "total": total,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transactions_list.html", context)


@login_required
def budgets_list(request):
    budgets = Budget.objects.filter(user=request.user).select_related("category")

    period_labels = {
        "monthly": lambda b: f"{b.month}/{b.year}",
        "yearly": lambda b: str(b.year),
        "permanent": lambda b: "Permanent",
    }

    budgets_with_stats = []
    for budget in budgets:
        spent = budget.get_spent()
        limit = budget.limit
        percentage = round(min(spent / limit * 100, 100), 1) if limit else 0
        budgets_with_stats.append({
            "id": budget.id,
            "category": budget.category.name,
            "period_type": budget.period_type,
            "period_label": period_labels[budget.period_type](budget),
            "limit": limit,
            "spent": spent,
            "remaining": budget.get_remaining(),
            "percentage": percentage,
            "over_limit": budget.is_exceeded(),
            "deferred": budget.is_deferred(),
        })

    context = {
        "title": "Budgets",
        "budgets": budgets_with_stats,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/budgets_list.html", context)


@login_required
def budget_create(request):
    form = BudgetForm(request.POST or None, instance=Budget(user=request.user))

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Budget created.")
        return redirect("transactions:budgets_list")

    context = {
        "title": "New budget",
        "form": form,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/budget_form.html", context)


@login_required
def budget_update(request, budget_id):
    budget = get_object_or_404(Budget, id=budget_id)
    if budget.user != request.user:
        raise PermissionDenied("You can only edit your own budgets.")

    form = BudgetForm(request.POST or None, instance=budget)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Budget updated.")
        return redirect("transactions:budgets_list")

    context = {
        "title": "Edit budget",
        "form": form,
        "budget": budget,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/budget_form.html", context)


@login_required
def budget_delete(request, budget_id):
    budget = get_object_or_404(Budget, id=budget_id)
    if budget.user != request.user:
        raise PermissionDenied("You can only delete your own budgets.")

    if request.method == "POST":
        budget.delete()
        messages.success(request, "Budget deleted.")
        return redirect("transactions:budgets_list")

    context = {
        "title": "Delete budget",
        "budget": budget,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/budget_confirm_delete.html", context)


@login_required
def transactions_by_category(request, category):
    filtered = Transaction.objects.filter(
        user=request.user, category__name__iexact=category
    ).select_related("category")
    total = filtered.aggregate(total=Sum("amount"))["total"] or 0

    context = {
        "title": f"Category: {category}",
        "transactions": filtered,
        "total": total,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transactions_list.html", context)


@login_required
def monthly_report(request, month):
    if not 1 <= month <= 12:
        return render(request, "transactions/report.html", {"title": "Invalid month"}, status=404)

    try:
        year = int(request.GET.get("year", date.today().year))
    except ValueError:
        year = date.today().year
    stats = Transaction.get_monthly_stats(request.user, month, year)
    monthly = Transaction.objects.filter(
        user=request.user, date__month=month, date__year=year
    ).select_related("category")

    context = {
        "title": f"Monthly report — month {month}",
        "month": month,
        "year": year,
        "month_range": range(1, 13),
        "transactions": monthly,
        "income_total": stats["income"],
        "expense_total": stats["expense"],
        "balance": stats["balance"],
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/report.html", context)


@login_required
def reports_overview(request):
    category_totals = Transaction.get_by_category(request.user)
    category_rows = [(row["category__name"] or "Uncategorized", row["total"]) for row in category_totals]

    total_income = Transaction.objects.filter(
        user=request.user, transaction_type="income"
    ).aggregate(total=Sum("amount"))["total"] or 0
    total_expense = sum(amount for _, amount in category_rows)

    context = {
        "title": "Reports",
        "category_rows": category_rows,
        "total_income": total_income,
        "total_expense": total_expense,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/reports.html", context)


@login_required
def top_expenses(request):
    expenses = Transaction.objects.filter(
        user=request.user, transaction_type="expense"
    ).select_related("category").order_by("-amount")[:5]

    context = {
        "title": "Top 5 expenses",
        "transactions": expenses,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/transactions_list.html", context)


@login_required
def convert_currency(request):
    currencies = list(EXCHANGE_RATES.keys())
    amount_raw = request.GET.get("amount", "")
    from_currency = request.GET.get("from", "UAH")
    to_currency = request.GET.get("to", "USD")
    result = None
    error = None

    if amount_raw:
        try:
            amount_value = float(amount_raw)
            if from_currency not in EXCHANGE_RATES or to_currency not in EXCHANGE_RATES:
                raise ValueError("unknown currency")
            amount_in_uah = amount_value * EXCHANGE_RATES[from_currency]
            result = amount_in_uah / EXCHANGE_RATES[to_currency]
        except ValueError:
            error = "Enter a valid number"

    context = {
        "title": "Currency converter",
        "currencies": currencies,
        "rates": EXCHANGE_RATES,
        "amount": amount_raw,
        "from_currency": from_currency,
        "to_currency": to_currency,
        "result": result,
        "error": error,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/convert.html", context)


@login_required
def expenses_chart(request):
    category_totals = Transaction.get_by_category(request.user)
    ranked = [(row["category__name"] or "Uncategorized", row["total"]) for row in category_totals]
    max_amount = ranked[0][1] if ranked else 0
    bar_width = 30

    rows = []
    for category, amount in ranked:
        bar_len = round((amount / max_amount) * bar_width) if max_amount else 0
        rows.append({
            "category": category,
            "amount": amount,
            "bar": "█" * bar_len,
        })

    context = {
        "title": "Expenses by category",
        "rows": rows,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/expenses_chart.html", context)


@login_required
def trusted_bank_list(request):
    context = {
        "title": "Trusted banks",
        "banks": TrustedBank.objects.all(),
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/trusted_bank_list.html", context)


@login_required
def trusted_bank_create(request):
    form = TrustedBankForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Trusted bank added.")
        return redirect("transactions:trusted_bank_list")

    context = {
        "title": "Add trusted bank",
        "form": form,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/trusted_bank_form.html", context)


@login_required
def trusted_bank_update(request, bank_id):
    bank = get_object_or_404(TrustedBank, id=bank_id)
    form = TrustedBankForm(request.POST or None, instance=bank)

    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Trusted bank updated.")
        return redirect("transactions:trusted_bank_list")

    context = {
        "title": "Edit trusted bank",
        "form": form,
        "bank": bank,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/trusted_bank_form.html", context)


@login_required
def trusted_bank_delete(request, bank_id):
    bank = get_object_or_404(TrustedBank, id=bank_id)

    if request.method == "POST":
        bank.delete()
        messages.success(request, "Trusted bank deleted.")
        return redirect("transactions:trusted_bank_list")

    context = {
        "title": "Delete trusted bank",
        "bank": bank,
        "project_name": PROJECT_NAME,
    }
    return render(request, "transactions/trusted_bank_confirm_delete.html", context)
