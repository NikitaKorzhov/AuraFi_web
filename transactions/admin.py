from django.contrib import admin

from .models import (
    Account,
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


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ["name", "category_type", "icon", "transaction_count"]
    list_filter = ["category_type"]
    search_fields = ["name"]
    ordering = ["category_type", "name"]

    def transaction_count(self, obj):
        return obj.transactions.count()


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ["date", "user", "category", "amount", "transaction_type"]
    search_fields = ["user__username", "description", "category__name"]
    list_filter = ["transaction_type", "date", "category"]
    ordering = ["-date"]
    date_hierarchy = "date"
    readonly_fields = ["created_at"]
    autocomplete_fields = ["user", "category"]
    list_per_page = 25


@admin.register(Budget)
class BudgetAdmin(admin.ModelAdmin):
    list_display = ["user", "category", "period_type", "month", "year", "limit", "spent"]
    search_fields = ["user__username", "category__name"]
    list_filter = ["period_type", "year", "month"]
    ordering = ["-year", "-month"]

    def spent(self, obj):
        return f"{obj.get_spent()} ₴"


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ["user", "name", "balance", "currency"]
    search_fields = ["user__username", "name"]
    list_filter = ["currency"]
    ordering = ["name"]


@admin.register(BankPush)
class BankPushAdmin(admin.ModelAdmin):
    list_display = [
        "received_at", "user", "app_package", "title",
        "is_stale", "is_untrusted_source", "transaction", "parse_note",
    ]
    list_filter = ["is_stale", "is_untrusted_source", "app_package", "transaction"]
    search_fields = ["user__username", "title", "body", "app_package"]
    ordering = ["-received_at"]


@admin.register(AccountBalanceSnapshot)
class AccountBalanceSnapshotAdmin(admin.ModelAdmin):
    list_display = ["user", "app_package", "account_hint", "balance", "updated_at"]
    search_fields = ["user__username", "app_package", "account_hint"]
    list_filter = ["app_package"]


@admin.register(DevicePing)
class DevicePingAdmin(admin.ModelAdmin):
    list_display = ["user", "last_ping_at"]
    search_fields = ["user__username"]


@admin.register(DevicePingLog)
class DevicePingLogAdmin(admin.ModelAdmin):
    list_display = ["user", "received_at"]
    search_fields = ["user__username"]
    ordering = ["-received_at"]


@admin.register(TrustedBank)
class TrustedBankAdmin(admin.ModelAdmin):
    list_display = ["name", "app_package"]
    search_fields = ["name", "app_package"]
    ordering = ["name"]


@admin.register(MerchantCategoryRule)
class MerchantCategoryRuleAdmin(admin.ModelAdmin):
    list_display = ["merchant_pattern", "category"]
    search_fields = ["merchant_pattern"]
    ordering = ["merchant_pattern"]
