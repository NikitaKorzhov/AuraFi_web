from django.db import migrations

INCOME_CATEGORIES = ["Salary", "Freelance"]
EXPENSE_CATEGORIES = ["Transport", "Entertainment"]


def seed_categories(apps, schema_editor):
    Category = apps.get_model("transactions", "Category")
    for name in INCOME_CATEGORIES:
        Category.objects.get_or_create(name=name, category_type="income")
    for name in EXPENSE_CATEGORIES:
        Category.objects.get_or_create(name=name, category_type="expense")


def unseed_categories(apps, schema_editor):
    Category = apps.get_model("transactions", "Category")
    Category.objects.filter(
        name__in=INCOME_CATEGORIES + EXPENSE_CATEGORIES,
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('transactions', '0002_category_type'),
    ]

    operations = [
        migrations.RunPython(seed_categories, unseed_categories),
    ]
