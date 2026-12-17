from django.db import migrations

# Case covered automatically by case-insensitive matching (see
# push_parsing.guess_category) — only distinct spellings/transliterations
# need their own row.
FOOD_MERCHANT_PATTERNS = [
    "фора", "fora",
    "сільпо", "silpo",
    "атб", "atb",
]


def seed_food_merchant_rules(apps, schema_editor):
    Category = apps.get_model("transactions", "Category")
    MerchantCategoryRule = apps.get_model("transactions", "MerchantCategoryRule")

    food, _ = Category.objects.get_or_create(name="Food", category_type="expense")
    for pattern in FOOD_MERCHANT_PATTERNS:
        MerchantCategoryRule.objects.get_or_create(
            merchant_pattern=pattern, defaults={"category_id": food.id},
        )


def unseed_food_merchant_rules(apps, schema_editor):
    MerchantCategoryRule = apps.get_model("transactions", "MerchantCategoryRule")
    MerchantCategoryRule.objects.filter(merchant_pattern__in=FOOD_MERCHANT_PATTERNS).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("transactions", "0011_merchantcategoryrule"),
    ]

    operations = [
        migrations.RunPython(seed_food_merchant_rules, unseed_food_merchant_rules),
    ]
