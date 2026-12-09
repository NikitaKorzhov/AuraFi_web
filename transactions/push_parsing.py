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
from decimal import Decimal, InvalidOperation
import re

from django.db import transaction as db_transaction

from .models import AccountBalanceSnapshot


@dataclass
class ParsedPush:
    amount: Decimal
    transaction_type: str  # "income" | "expense"
    description: str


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

    return ParsedPush(
        amount=net_amount,
        transaction_type=transaction_type,
        description=push.body.split("\n")[0],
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

    card_match = re.match(r"^(\S+)", push.body)
    account_hint = card_match.group(1) if card_match else push.app_package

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
    return ParsedPush(amount=amount, transaction_type=transaction_type, description="Monobank")


PARSERS = {
    "ua.privatbank.ap24": parse_privatbank,
    "com.ftband.mono": parse_monobank,
}


def try_parse_push(push) -> ParsedPush | None:
    parser = PARSERS.get(push.app_package)
    if parser is None:
        return None
    return parser(push)
