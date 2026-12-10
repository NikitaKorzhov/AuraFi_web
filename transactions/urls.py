from django.urls import path

from . import views

app_name = "transactions"

urlpatterns = [
    path("", views.home, name="home"),
    path("transactions/", views.transactions_list, name="transactions_list"),
    path("transactions/create/", views.transaction_create, name="transaction_create"),
    path("transactions/export/", views.export_transactions_csv, name="export_transactions_csv"),
    path("transactions/bulk-recategorize/", views.transaction_bulk_recategorize, name="transaction_bulk_recategorize"),
    path("transactions/<int:transaction_id>/", views.transaction_detail, name="transaction_detail"),
    path("transactions/<int:transaction_id>/edit/", views.transaction_update, name="transaction_update"),
    path("transactions/<int:transaction_id>/delete/", views.transaction_delete, name="transaction_delete"),
    path("categories/", views.category_list, name="category_list"),
    path("categories/create/", views.category_create, name="category_create"),
    path("categories/<int:category_id>/edit/", views.category_update, name="category_update"),
    path("categories/<int:category_id>/delete/", views.category_delete, name="category_delete"),
    path("income/", views.income_list, name="income_list"),
    path("expenses/", views.expense_list, name="expense_list"),
    path("budgets/", views.budgets_list, name="budgets_list"),
    path("budgets/create/", views.budget_create, name="budget_create"),
    path("budgets/<int:budget_id>/edit/", views.budget_update, name="budget_update"),
    path("budgets/<int:budget_id>/delete/", views.budget_delete, name="budget_delete"),
    path("transactions/category/<str:category>/", views.transactions_by_category, name="transactions_by_category"),
    path("reports/", views.reports_overview, name="reports"),
    path("reports/<int:month>/", views.monthly_report, name="monthly_report"),
    path("top-expenses/", views.top_expenses, name="top_expenses"),
    path("convert/", views.convert_currency, name="convert"),
    path("expenses-chart/", views.expenses_chart, name="expenses_chart"),
    path("pushes/", views.bank_pushes_list, name="bank_pushes_list"),
    path("pushes/data/", views.bank_pushes_data, name="bank_pushes_data"),
    path("pings/", views.device_pings_list, name="device_pings_list"),
    path("banks/", views.trusted_bank_list, name="trusted_bank_list"),
    path("banks/create/", views.trusted_bank_create, name="trusted_bank_create"),
    path("banks/<int:bank_id>/edit/", views.trusted_bank_update, name="trusted_bank_update"),
    path("banks/<int:bank_id>/delete/", views.trusted_bank_delete, name="trusted_bank_delete"),
]
