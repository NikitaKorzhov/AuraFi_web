"""Per-bank parsers that turn a BankPush's raw text into a (amount,
direction) pair the caller can use to create a Transaction.

Each parser returns `None` when the push doesn't look like a
transaction at all (e.g. a reminder, not a movement of money) — that's
a normal, expected outcome, not an error. See
docs/push_to_transaction_parser_plan.md for the real production
examples this is built against, and why each design choice below is
the way it is.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import re

from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction

from .models import AccountBalanceSnapshot, BankPush, Category, MerchantCategoryRule, Transaction

DUPLICATE_CONTENT_WINDOW_SECONDS = 10


@dataclass
class ParsedPush:
    amount: Decimal
    transaction_type: str  # "income" | "expense"
    description: str
    category: Category | None = None  # see guess_category()


def guess_category(text: str) -> Category | None:
    """Case-insensitive substring match of `text` against
    MerchantCategoryRule.merchant_pattern — e.g. a push description of
    "Фора\\nБаланс ..." → "Food". Returns None (leaves the transaction
    "Uncategorized") when nothing matches, which is the common case for
    anything that isn't a recognized grocery chain yet."""
    if not text:
        return None
    lowered = text.lower()
    for rule in MerchantCategoryRule.objects.select_related("category"):
        if rule.merchant_pattern.lower() in lowered:
            return rule.category
    return None


def parse_privatbank(push) -> ParsedPush | None:
    match = re.match(r"^([+-])\s*([\d\s]+[.,]?\d*)₴", push.body)
    if not match:
        return None  # напр. "Незабаром буде списано автоплатежі" — не транзакція
    sign, raw_amount = match.groups()
    try:
        amount = Decimal(raw_amount.replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None

    transaction_type = "income" if sign == "+" else "expense"

    # Зарахування (income) — сума в body це сума переказу, а не те, що
    # реально зайшло на рахунок, якщо банк окремо показує комісію за
    # зарахування. Для списань (expense) користувач явно попросив це
    # НЕ робити — там сума вже й так те, що списалось.
    fee = Decimal("0")
    if transaction_type == "income":
        fee_match = re.search(r"Комісія\s+([\d\s]+[.,]?\d*)₴", push.body)
        if fee_match:
            try:
                fee = Decimal(fee_match.group(1).replace(" ", "").replace(",", "."))
            except InvalidOperation:
                fee = Decimal("0")

    net_amount = amount - fee
    if net_amount <= 0:
        # Комісія ≥ сума переказу — реально на рахунок нічого не
        # надійшло. КРИТИЧНО перевіряти тут, а не покладатись на
        # Transaction.clean() — той кидає ValidationError, яку інакше
        # довелось би ловити нижче по стеку (див. фікс у п.5 плану).
        return None

    description = push.body.split("\n")[0]
    return ParsedPush(
        amount=net_amount,
        transaction_type=transaction_type,
        description=description,
        category=guess_category(description),
    )


def parse_monobank(push) -> ParsedPush | None:
    amount_match = re.search(r"([\d\s]+[.,]?\d*)\s*₴", push.title)
    balance_match = re.search(r"Баланс\s+([\d\s]+[.,]?\d*)₴", push.body)
    if not amount_match or not balance_match:
        return None

    try:
        amount = Decimal(amount_match.group(1).replace(" ", "").replace(",", "."))
        new_balance = Decimal(balance_match.group(1).replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None

    if amount <= 0:
        return None

    # Виправлено реальними даними з проду: перше "слово" body — НЕ
    # завжди замаскована картка. Для переказів body починається з
    # "516874******5500\nБаланс...", але для покупок — з НАЗВИ МАГАЗИНУ
    # ("Фора\nБаланс..."). Спроба брати "перше слово" як ідентифікатор
    # картки перетворювала кожен новий магазин на окрему фейкову
    # "картку" без історії — транзакції для покупок ніколи не
    # створювались. Картка в body присутня лише інколи й ненадійно,
    # тож account_hint — просто app_package: один Monobank-інтеграція
    # = один баланс, що й відповідає реально спостереженим даним
    # (єдина картка користувача дає стабільний один ряд "Баланс").
    account_hint = push.app_package

    # select_for_update() навколо читання+запису снапшоту — КРИТИЧНО
    # для коректності під конкурентним навантаженням. gunicorn тримає
    # 3 воркери (aurafi-web.service), а дублікати пушів на проді вже
    # підтверджено прилітають з різницею 1-6мс — без блокування рядка
    # два паралельні запити прочитали б той самий старий баланс і
    # обидва "побачили" б одну й ту саму зміну як окрему транзакцію.
    with db_transaction.atomic():
        snapshot = (
            AccountBalanceSnapshot.objects.select_for_update()
            .filter(user=push.user, app_package=push.app_package, account_hint=account_hint)
            .first()
        )

        if snapshot is None:
            # Немає базової точки — не можемо визначити напрям. Зберігаємо
            # баланс як стартову точку й чекаємо наступний пуш з цієї картки.
            AccountBalanceSnapshot.objects.create(
                user=push.user, app_package=push.app_package,
                account_hint=account_hint, balance=new_balance,
            )
            return None  # нема з чим діффити — ще не транзакція

        old_balance = snapshot.balance

        if new_balance == old_balance:
            # КРИТИЧНО: баланс НЕ змінився — це не "видаток за
            # замовчуванням", а взагалі відсутність реальної події.
            # Підтверджено на реальних дублях id=9/10 і id=11/12 з
            # проду: без цього return, кожен дублікат створював би
            # фіктивну транзакцію.
            return None

        snapshot.balance = new_balance
        snapshot.save(update_fields=["balance"])

    transaction_type = "income" if new_balance > old_balance else "expense"
    # Перший рядок body — це або замаскована картка ("516874******5500"
    # для переказів), або назва магазину ("Фора" для покупок). В обох
    # випадках це найкращий доступний опис; для покупок він же дає
    # guess_category() за що зачепитись.
    description = push.body.split("\n")[0]
    return ParsedPush(
        amount=amount,
        transaction_type=transaction_type,
        description=description,
        category=guess_category(description),
    )


PARSERS = {
    "ua.privatbank.ap24": parse_privatbank,
    "com.ftband.mono": parse_monobank,
}


def try_parse_push(push) -> ParsedPush | None:
    parser = PARSERS.get(push.app_package)
    if parser is None:
        return None
    return parser(push)


_PARSE_NOTE_MAX_LENGTH = 255  # must match BankPush.parse_note's max_length


def try_convert_to_transaction(push: BankPush) -> None:
    """Attempt to turn `push` into a Transaction, linking the two in the
    DB on success. Called both in real time (right after a push is
    saved via POST /api/pushes/) and in bulk by the
    `parse_pending_pushes` management command — same function, same
    guarantees, naturally idempotent (a push that already has a
    `transaction` is never re-processed by either caller).

    Deliberately swallows every failure mode (duplicate content, a
    parser exception, a Transaction.clean() ValidationError) instead of
    raising: this function runs *after* the push itself is already
    durably saved, and nothing it does is allowed to take that push
    down with it. `push.parse_note` records why, when it's not a plain
    "doesn't look like a transaction" (which needs no explanation).
    """
    if push.is_untrusted_source:
        return

    window_start = push.received_at - timedelta(seconds=DUPLICATE_CONTENT_WINDOW_SECONDS)

    try:
        with db_transaction.atomic():
            # Шар 1 (загальний, для БУДЬ-ЯКОГО банку, не лише Monobank):
            # той самий вміст від того самого користувача й пакету за
            # останні кілька секунд — дублікат одного реального
            # повідомлення, а не друга реальна подія.
            #
            # select_for_update() КРИТИЧНО, і лок тримається до кінця
            # цього блоку (не лише на час перевірки): лочимо весь набір
            # "братів" з однаковим вмістом, включно з тими, що ще НЕ
            # мають транзакції. Обидва дублікати вже існують як
            # збережені рядки до виклику цієї функції (гарантія коміту
            # 3), тож їхні select_for_update()-запити перетинаються й
            # серіалізуються Postgres'ом: другий воркер блокується, доки
            # перший не закомітить свій `transaction_id`, і лише потім
            # бачить свіжий стан замість створення дубля. Без утримання
            # локу до кінця (а не лише на перевірку) гонка лишається:
            # обидва встигли б пройти перевірку "дубля нема" до того, як
            # хтось із них записав свою транзакцію.
            candidates = list(
                BankPush.objects.select_for_update()
                .filter(
                    user=push.user,
                    app_package=push.app_package,
                    title=push.title,
                    body=push.body,
                    received_at__gte=window_start,
                    received_at__lte=push.received_at,
                )
                .exclude(pk=push.pk)
                .order_by("received_at")
            )
            duplicate_of = next((c for c in candidates if c.transaction_id is not None), None)
            if duplicate_of is not None:
                BankPush.objects.filter(pk=push.pk).update(
                    transaction=duplicate_of.transaction_id,
                    parse_note=_truncate(
                        f"duplicate content of push #{duplicate_of.pk}; linked to its transaction"
                    ),
                )
                return

            # Шар 2 (специфічний для банку, напр. діфф балансу для
            # Monobank) — може кинути що завгодно. Виняток свідомо НЕ
            # перехоплюється тут, усередині locked atomic()-блоку: він
            # має спокійно розгорнути цей блок (відкотивши лок/часткові
            # записи до чистого стану) і впасти в except нижче, ПОЗА
            # atomic() — так само, як і з основним збереженням пушу в
            # коміті 4 (mark_for_rollback_on_error). Перехоплення
            # всередині того самого atomic(), що тримає лок, ризикувало
            # б тим самим "зіпсованим" станом транзакції.
            parsed = try_parse_push(push)
            if parsed is None:
                return

            txn = Transaction.objects.create(
                user=push.user,
                transaction_type=parsed.transaction_type,
                amount=parsed.amount,
                date=push.received_at.date(),
                occurred_at=push.received_at,  # real timestamp, not just midnight-of-date
                description=parsed.description,
                category=parsed.category,  # guess_category() — None лишає "Uncategorized"
            )
            BankPush.objects.filter(pk=push.pk).update(transaction=txn)
    except ValidationError as exc:
        # Останній рубіж — наявні парсери вже відсікають amount<=0, але
        # якщо колись з'явиться третій банк-парсер без цієї перевірки,
        # помилка тут лише залишає пуш нерозпарсеним, а НЕ ламає його.
        BankPush.objects.filter(pk=push.pk).update(parse_note=_truncate(f"validation failed: {exc}"))
    except Exception as exc:
        BankPush.objects.filter(pk=push.pk).update(parse_note=_truncate(f"parser error: {exc}"))


def _truncate(note: str) -> str:
    # parse_note = CharField(max_length=255). SQLite (dev/test) не
    # перевіряє довжину на рівні БД і мовчки пропустила б довший рядок,
    # але Postgres (прод) кидає StringDataRightTruncation при вставці
    # рядка, довшого за VARCHAR(255), — тобто сам "запобіжник", що мав
    # гарантувати "пуш ніколи не зламається", зламав би себе на проді,
    # якщо повідомлення винятку виявиться довгим (а `except Exception`
    # свідомо ловить що завгодно).
    return note[:_PARSE_NOTE_MAX_LENGTH]

    BankPush.objects.filter(pk=push.pk).update(transaction=txn)
