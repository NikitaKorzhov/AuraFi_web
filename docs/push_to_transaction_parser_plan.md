# План: автоматичний парсинг пушів у транзакції

Це та фіча, яку весь попередній план (ДЗ 45, `plan_45_bank_push_api/`)
і `docs/android_app_api.md` явно відкладали як "пізніше, не в цьому
ДЗ". Тепер — план її реалізації.

## Мета

1. **Фоновий прохід по всіх уже наявних пушах**, які ще не
   перетворені на `Transaction`, і спроба розпарсити кожен.
2. **Кожен новий пуш**, що приходить через `POST /api/pushes/`,
   одразу проходить через той самий парсер.
3. Якщо пуш успішно розпарсений і `Transaction` створено — рядок у
   `/app/pushes/` стає **зеленим**, з позначкою (бейдж), аналогічно
   до вже наявних "Stale ping"/"Unverified source" (коміт 9).
4. Якщо пуш **не** підходить під жоден шаблон (не схожий на
   транзакцію) — нічого страшного, це нормальний результат, не
   помилка. Рядок лишається як є.

## Вихідні дані: що реально приходить з проду

Проаналізував 30 реальних пушів на `my-vps` (не тестові — зі
справжнього телефону). Два банки з довідника дають **зовсім різний**
формат:

**PrivatBank (`ua.privatbank.ap24`)** — сума й напрям **явно** в
тексті:
```
title: "Privat24"
body:  "+5₴ Зарахування переказу: від NIKITA KORZHOV\n5*00 11:35\nКомісія 0.03₴\nБал. 3 278.23₴"
```
Знак (`+`/`-`) на самому початку `body` — надійний і однозначний.

**Уточнення від користувача: при зарахуванні (`+`, "Зарахування") —
враховувати комісію.** У прикладі вище `+5₴` — це сума **переказу**,
а `Комісія 0.03₴` — окремо списана комісія за зарахування. Реально на
рахунок зайшло `5 − 0.03 = 4.97₴`, і саме цю суму має записати
транзакція (не `5₴` і не дві окремі транзакції — див. нижче чому).
Якщо рядка `Комісія` немає — комісія `0`, сума без змін.

**Чому не для списань (`-`):** користувач явно обмежив це
"зарахуванням". При списанні сума, яку бачить користувач у пуші,
зазвичай уже й так те, що списалось з рахунку (комісія, якщо є, уже
включена в саму суму списання) — додаткового коригування не робимо.

**Чому для Monobank цього коригування не потрібно:** напрям і сума
там визначаються діффом **фактичного** балансу до/після (нижче) — а
діфф балансу вже автоматично відображає чистий ефект на рахунок,
комісію включно, без потреби окремо її вираховувати.

Але **не кожен** пуш від Privat — транзакція:
```
title: "Privat24"
body:  "Незабаром буде списано автоплатежі"
```
Тут немає ні суми, ні знаку — це нагадування, не транзакція. Парсер
має це коректно **пропустити**, а не впасти чи вигадати суму.

**Monobank (`com.ftband.mono`)** — сума в `title`, **без** явного
знаку:
```
title: "👈💳 10.00₴"   body: "516874******5500\nБаланс 12 065.09₴ 🐇"
title: "👈💳 5.00₴"    body: "516874******5500\nБаланс 12 060.09₴ 🐇"
```

**Важливий факт, підтверджений саме цими реальними даними:** між цими
двома пушами баланс **впав** з `12 065.09` до `12 060.09` — рівно на
`5.00₴`, тобто другий пуш — це **видаток**. Але емодзі в `title`
(`👈💳`) **однакове** в обох пушах. Тобто **емодзі не є надійним
індикатором напряму руху коштів** для Monobank — перевірено фактом, а
не припущенням. Напрям треба визначати **діффом балансу** між
послідовними пушами з того самого рахунку, а не з емодзі/тексту
заголовка.

## Технічні деталі

### 1. Зв'язок `BankPush` → `Transaction`

```python
class BankPush(models.Model):
    ...
    transaction = models.ForeignKey(
        "Transaction",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="source_pushes",
    )
    parse_note = models.CharField(
        max_length=255,
        blank=True,
        help_text="Short diagnostic from the parser — why this push "
                   "wasn't converted, or a note about how it was.",
    )
```

`transaction IS NULL` — ще не обробляли **або** не підійшов під
шаблон (обидва стани виглядають однаково ззовні; `parse_note`
дає коротке пояснення для другого випадку). `transaction IS NOT NULL`
— успішно перетворено. Цього достатньо для зеленого бейджа, окремий
enum-статус не потрібен.

**Виправлено під час реалізації коміту 3: `ForeignKey`, НЕ
`OneToOneField`.** Перша версія цього плану (коміт 1) свідомо обрала
`OneToOneField` з аргументом "один пуш — одна транзакція, непотрібно
дозволяти кілька пушів на ту саму транзакцію". Це виявилось прямою
суперечністю із Шаром 1 захисту від дублів (п.5): коли другий
пуш-дублікат прив'язується до **тієї ж** транзакції, що й перший, —
`OneToOneField` кидає `IntegrityError` (`UNIQUE constraint failed`).
Знайдено не оглядом коду, а реальним тестом
(`test_duplicate_content_within_the_window_links_to_the_existing_transaction`),
який впав саме на цьому. Тобто перше рішення було прийняте **до**
того, як ми усвідомили, що кілька пушів цілком легітимно можуть
відповідати одній реальній транзакції (дублі). `related_name` також
змінено з однини `source_push` на множину `source_pushes` — тепер це
дійсно може бути кілька пушів.

**Підтверджую вимогу користувача: кожен пуш, з якого вдалось зробити
транзакцію (або визнано дублікатом уже конвертованого), має бути
прив'язаний до неї прямо в БД** (не лише у відповіді API чи в UI) —
саме це й робить `BankPush.transaction`: зв'язок зберігається в
таблиці `transactions_bankpush` (колонка `transaction_id`), а не
обчислюється на льоту. Це дає: (1) надійний критерій для зеленого
рядка (`transaction_id IS NOT NULL`) без додаткового стану; (2)
захист від повторної обробки того самого пушу (фільтр
`transaction__isnull=True` у п.4 природно пропускає вже прив'язані);
(3) можливість з боку `Transaction` дізнатись, з яких пушів вона
з'явилась (`transaction.source_pushes.all()` — тепер потенційно
кілька: оригінал і його дублі), якщо колись знадобиться для
дебагу/аудиту.

### 2. Модель для балансу (потрібна лише для Monobank-style банків)

```python
class AccountBalanceSnapshot(models.Model):
    """Last known balance per (user, app_package, account hint) — the
    only way to tell income from expense for banks (like Monobank)
    whose push doesn't state the sign explicitly. Updated after every
    successfully parsed push from that account."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    app_package = models.CharField(max_length=150)
    account_hint = models.CharField(
        max_length=50,
        help_text="Masked card/account number extracted from the push "
                   "body, e.g. 516874******5500 — falls back to "
                   "app_package alone if the body has no such pattern.",
    )
    balance = models.DecimalField(max_digits=12, decimal_places=2)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["user", "app_package", "account_hint"]
```

Чому саме по картці (`account_hint`), не просто по `app_package`:
користувач може мати кілька карток в одному банку — діффити баланс
між різними картками як один рахунок дало б абсурдні суми.

### 3. Реєстр парсерів — `transactions/push_parsing.py`

Один банк — один парсер-функція, явний реєстр за `app_package`
(легко додати новий банк пізніше, не чіпаючи вже написані):

```python
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

from django.db import transaction as db_transaction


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
        # довелось би ловити нижче по стеку (див. фікс у п.5).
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
            return None  # push.parse_note = "no baseline balance yet"

        old_balance = snapshot.balance

        if new_balance == old_balance:
            # КРИТИЧНО: баланс НЕ змінився — це не "видаток за
            # замовчуванням" (як було в першій версії плану), а взагалі
            # відсутність реальної події. Підтверджено на реальних
            # дублях id=9/10 і id=11/12 з проду: без цього return,
            # кожен дублікат створював би фіктивну транзакцію.
            return None  # push.parse_note = "balance unchanged — likely a duplicate push"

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
```

**Свідоме рішення:** перший пуш із нової картки Monobank **ніколи**
не перетворюється одразу — немає з чим діффити баланс. Краще
пропустити один пуш і зачекати на другий, ніж вгадати напрям
навмання і створити неправильну транзакцію (доходи й видатки
переплутані — гірше, ніж відсутня транзакція).

### 3.1. Чому саме так — три критичні виправлення в коді вище

Перша версія цього плану мала три реальні проблеми, знайдені прогоном
логіки проти **наших же даних з проду**, а не умоглядно:

1. **Дублікат-пуш з однаковим балансом помилково ставав "expense".**
   `new_balance > old_balance` — двозначне порівняння: "не income"
   автоматично трактувалось як "expense". Прогнавши це вручну проти
   реальних дублів id=9/10 та id=11/12 (однаковий `Баланс` у парі,
   різний `idempotency_key`) — кожен дублікат створював би фіктивну
   транзакцію. Виправлено явним `if new_balance == old_balance: return None`.
2. **Race condition на `AccountBalanceSnapshot`.** Читання й запис
   балансу не були атомарною парою — під конкурентним навантаженням
   (3 gunicorn-воркери, дублі з різницею в одиниці мілісекунд —
   підтверджено на проді) два паралельні запити могли прочитати той
   самий старий баланс і обидва "побачити" одну зміну. Виправлено
   `select_for_update()` всередині `db_transaction.atomic()`.
3. **Комісія, що перевищує суму переказу**, тепер явно відсікається
   (`net_amount <= 0 → None`) **у самому парсері**, а не залишена на
   відпрацювання `Transaction.clean()` далі по стеку — див. чому це
   критично в п.5.

### 4. Де саме парсер викликається

**КРИТИЧНО: `_try_convert_to_transaction` викликається ПОЗА**
`atomic()`-блоком збереження пушу, не всередині нього:

```python
try:
    with transaction.atomic():
        serializer.save(user=request.user, is_stale=..., is_untrusted_source=...)
except IntegrityError:
    existing = BankPush.objects.get(user=request.user, idempotency_key=key)
    return Response(BankPushSerializer(existing).data, status=status.HTTP_200_OK)

# Пуш уже надійно збережений (atomic-блок вище завершився й закомітив).
# Усе, що станеться далі в парсері, — опціональне збагачення, яке
# НЕ МАЄ ПРАВА зачепити вже збережений пуш, що б там не трапилось.
_try_convert_to_transaction(serializer.instance)

return Response(serializer.data, status=status.HTTP_201_CREATED)
```

**Чому це критично, а не стилістична дрібниця:** `Transaction.save()`
у вже наявній моделі викликає `self.clean()`, яка кидає
`ValidationError` при `amount <= 0` або `amount > 100000` (для
видатків). Якщо виклик парсера лишити **всередині** зовнішнього
`atomic()`-блоку (як було в першій версії цього плану) — будь-яка така
помилка (вперше знайдено на прикладі "комісія ≥ сума" — тепер
відсічено в п.3.1, але підтверджують і великі легітимні перекази)
вилітає з `atomic()` і за тим самим механізмом, що ми вже виправляли
в коміті 4 (`mark_for_rollback_on_error`), **відкочує і сам пуш**.
Побічна фіча тоді здатна знищити основну гарантію всієї системи —
"пуш завжди зберігається, навіть якщо з ним щось незрозуміле".
Винесення викликУ за межі `atomic()` + власний `try/except` у п.5
(нижче) усувають цей ризик повністю: що завгодно може статись у
парсері — пуш уже в БД і залишиться там.

**Свідоме рішення:** парсинг **не** запускається для пушів з
`is_untrusted_source=True`. Автоматично створювати фінансову
транзакцію з джерела, яке сервер не може підтвердити як відомий
банк — забагато довіри для автоматики. Такий пуш лишається без
транзакції, користувач може розібратися вручну.

`is_stale`, навпаки, **не** блокує парсинг — протухлий пінг говорить
про стан зв'язку з телефоном, не про достовірність самого банку.
Рядок тоді може бути одночасно і "Stale ping" (жовтий бейдж), і
"Transaction created" (зелений бейдж) — коректна комбінація.

**Пакетна обробка (backfill + періодичний прогін)** — management
command `manage.py parse_pending_pushes`, та сама функція
`try_parse_push`, той самий фільтр:

```python
BankPush.objects.filter(
    transaction__isnull=True, is_untrusted_source=False,
).order_by("received_at")
```

**Виправлено під час реалізації: явний `.order_by("received_at")`
обов'язковий.** `BankPush.Meta.ordering = ["-received_at"]` (новіші
першими — правильно для списку в UI), але Monobank-парсер залежить
від порядку обробки (діффить баланс проти **попереднього** відомого).
Без явного ascending-сортування команда обробляла б пуші в
зворотному порядку і неправильно класифікувала напрям руху коштів.
Знайдено тестом
(`test_real_production_sequence_via_the_command`), що відтворює
реальну послідовність з проду: без фіксу результат був `income`
замість `expense`.

Природно ідемпотентно — повторний прогін нічого не зламає, бо вже
прив'язані пуші (`transaction__isnull=False`) просто не потрапляють у
вибірку. Запускати можна і вручну, і за розкладом (`systemd timer`
на сервері, поруч із `aurafi-web.service`).

### 5. Створення самої `Transaction`

**Два шари захисту від дублів-транзакцій:** п.3.1 закрив це для
Monobank (через діфф балансу), але **та ж проблема існує і для
PrivatBank** — якщо клієнт колись надішле справжній дублікат
PrivatBank-пушу (ідентичний текст, інший `idempotency_key` — точно
той сценарій, що вже стався з Mono на проді), парсер коректно
розпарсить його **двічі** й створить дублікат транзакції з правильною
сумою. Тому перед будь-яким парсингом — загальна, незалежна від банку
перевірка "чи вже є пуш з таким самим вмістом і транзакцією поруч":

**Виправлено під час консолідованого ревʼю всіх 4 комітів разом:
Шар 1 сам потребував `select_for_update()`, і не лише на час
перевірки.** `select_for_update()` із п.3.1 рятує конкурентність лише
для Monobank (снапшот балансу). Сам Шар 1 — звичайний `SELECT` без
жодного блокування; для PrivatBank (чистий текстовий парсер, без
спільного стану) два паралельні запити з однаковим дублі-контентом
(точно той сценарій, що вже стався з Mono на проді) могли одночасно
не побачити транзакцію одне одного й обидва створити власну. Крім
того, `except Exception`/`except ValidationError`, перехоплені
**всередині** `atomic()`-блоку, що тримає лок, ризикують тим самим
`mark_for_rollback_on_error`, який уже виправляли для основного
збереження пушу (коміт 4) — тому виняток свідомо **не** перехоплюється
всередині locked-блоку, а проходить крізь нього назовні.

```python
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction

DUPLICATE_CONTENT_WINDOW_SECONDS = 10
_PARSE_NOTE_MAX_LENGTH = 255  # має збігатися з BankPush.parse_note.max_length


def try_convert_to_transaction(push):
    if push.is_untrusted_source:
        return

    window_start = push.received_at - timedelta(seconds=DUPLICATE_CONTENT_WINDOW_SECONDS)

    try:
        with db_transaction.atomic():
            # Шар 1 (загальний, для БУДЬ-ЯКОГО банку): лочимо весь
            # набір "братів" з однаковим вмістом — включно з тими, що
            # ще НЕ мають транзакції (обидва дублікати вже є
            # збереженими рядками до цього виклику — гарантія коміту
            # 3). Лок тримається до кінця блоку, не лише на час
            # перевірки: другий конкурентний виклик блокується, доки
            # перший не закомітить свій transaction_id, і бачить уже
            # актуальний стан замість створення дубля.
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

            # Шар 2 (специфічний для банку) — виняток свідомо НЕ
            # перехоплюється тут: нехай чисто розгорне цей locked
            # atomic()-блок і впаде в except нижче, поза ним.
            parsed = try_parse_push(push)
            if parsed is None:
                return

            txn = Transaction.objects.create(
                user=push.user,
                transaction_type=parsed.transaction_type,
                amount=parsed.amount,
                date=push.received_at.date(),
                description=parsed.description,
                category=None,  # "Uncategorized" — користувач докатегоризує сам
            )
            BankPush.objects.filter(pk=push.pk).update(transaction=txn)
    except ValidationError as exc:
        BankPush.objects.filter(pk=push.pk).update(parse_note=_truncate(f"validation failed: {exc}"))
    except Exception as exc:
        BankPush.objects.filter(pk=push.pk).update(parse_note=_truncate(f"parser error: {exc}"))


def _truncate(note):
    # SQLite (dev/test) не перевіряє довжину CharField на рівні БД,
    # але Postgres (прод) кидає StringDataRightTruncation на рядку,
    # довшому за VARCHAR(255) — сам "запобіжник" зламав би себе на
    # проді, якщо повідомлення винятку виявиться довгим.
    return note[:_PARSE_NOTE_MAX_LENGTH]
```

`category=None` — цілком валідно (`Transaction.category` вже
`null=True` в існуючій моделі), шаблони проєкту вже показують
"Uncategorized" для такого випадку. Автовизначення категорії —
за бажанням, не обов'язково для MVP.

`parse_note` тепер **заповнюється в кожній гілці**, де пуш не
отримує транзакцію з конкретної причини (дублікат / помилка парсера /
не пройшла валідація) — у першій версії плану поле було описане в
моделі, але жодна гілка коду його не записувала.

### 6. UI — зелений рядок і бейдж

**Виправлено під час реалізації: три окремі CSS-класи рядка, не один
`push-flagged`.** Коміт 9 мав лише один комбінований клас (`push-flagged`)
для і "stale", і "untrusted" — обидва червоні, без різниці. Тепер з
третім станом (converted, зелений) знадобилась реальна пріоритетність
кольору, тож клас рядка став обчислюваним (`push-untrusted` /
`push-stale` / `push-converted` / нічого), а не статичним булевим "or":

```css
tr.push-untrusted td { background: var(--expense-soft); color: var(--expense); }
tr.push-stale td { background: rgba(217, 119, 6, 0.12); color: #d97706; }
tr.push-converted td { background: var(--income-soft); color: var(--income); }
.badge-converted { background: var(--income-soft); color: var(--income); }
```

Пріоритет кольору рядка, якщо застосовується кілька станів
одночасно: **недовірений (червоний) > протух пінг (жовтий) >
створена транзакція (зелений) > нічого (звичний)**. Бейджі в колонці
"Status" показують **усі** застосовні стани одночасно, незалежно від
того, який з них визначає колір рядка — саме тому `/app/pushes/` з
реальним прикладом (`+5₴ ... Комісія 0.03₴`, без пінгу) показує
**жовтий** рядок ("Stale ping" переважає як більш пріоритетний стан),
але бейдж "Transaction created: Income 4.97 ₴" **однаково видимий**
поруч — підтверджено реальним запуском сервера.

```html
{% if p.is_untrusted_source %}<span class="badge badge-untrusted">Unverified source</span>{% endif %}
{% if p.is_stale %}<span class="badge badge-stale">Stale ping</span>{% endif %}
{% if p.transaction %}
    <span class="badge badge-converted">
        Transaction created: {{ p.transaction.get_transaction_type_display }} {{ p.transaction.amount }} ₴
    </span>
{% endif %}
```

Те саме поле — у JSON (`bank_pushes_data`, коміт 6, через
`select_related("transaction")`, щоб не плодити N+1) і в серіалізаторі
API (`BankPushSerializer` — просто id транзакції, read-only).

**Ще одна знахідка під час реалізації:** `try_convert_to_transaction`
оновлює БД через `BankPush.objects.filter(pk=...).update(...)` — цей
запит **не** оновлює вже завантажений у пам'ять Python-об'єкт
(`serializer.instance`). Без явного `serializer.instance.refresh_from_db(
fields=["transaction"])` одразу після виклику парсера, відповідь
`POST /api/pushes/` показувала б `"transaction": null`, хоча в БД
зв'язок уже встановлено. Знайдено тестом, що порівнював
`response.json()["transaction"]` з реальним значенням із БД.

### 7. Admin

```python
list_display = [..., "is_untrusted_source", "transaction", "parse_note"]
list_filter = [..., "transaction"]  # фільтр "є транзакція / нема"
```

`parse_note` у `list_display` — щоб одразу бачити в адмінці **чому**
конкретний пуш не перетворився (дублікат / помилка / ще немає бази
балансу), без лазіння в логи.

### 8. Автовизначення категорії за назвою магазину (`MerchantCategoryRule`)

Реалізовано пізніше, у відповідь на реальні прод-дані: транзакція від
Monobank-пушу "Фора" (push id=38, 1707.39₴) після фіксу п.3.1-#4
(`account_hint`) коректно створювалась, але лишалась
"Uncategorized" — хоча назва магазину в описі й так точно свідчить про
категорію.

**Модель** `MerchantCategoryRule` (`merchant_pattern` — унікальний,
case-insensitive підрядок; `category` — `ForeignKey`). Matching —
проста підстрокова перевірка (`guess_category()` у
`push_parsing.py`), а не окремий ML/NLP — досить для фіксованого
набору відомих мереж, і легко розширюється новим рядком без зміни
коду.

**Сід-дані** — окрема `RunPython`-міграція (`0012_seed_food_merchant_rules.py`,
`get_or_create` — ідемпотентна, як і `0003_seed_categories.py`), а не
`admin`-вручну: мапінг "Фора/Fora/Сільпо/Silpo/АТБ/ATB → Food" має
існувати однаково в dev, test і на проді без ручних кроків.

**Інтеграція в парсер** — `parse_privatbank` і `parse_monobank` тепер
викликають `guess_category(description)` і кладуть результат у нове
поле `ParsedPush.category` (`None` за замовчуванням — лишає
"Uncategorized", як і раніше, для всього незнайомого).
`try_convert_to_transaction` передає `category=parsed.category` замість
хардкодженого `None`.

**Перевизначення вже існуючих транзакцій** — нове правило з'являється
*після* того, як частина пушів уже перетворилась на транзакції без
категорії (саме це сталось з push id=38 на проді). Для цього —
окрема, безпечна для повторного запуску management-команда:

```
python manage.py recategorize_push_transactions
```

Критично — вибірка `Transaction.objects.filter(category__isnull=True,
source_pushes__isnull=False)`: умова `source_pushes__isnull=False`
**обов'язкова**, бо інакше команда зачепила б і вручну введені
транзакції користувача (напр. реальна транзакція `id=1`, 92000₴
доходу, без жодного `source_pushes` — її категорію ніхто не мав права
мовчки змінювати). Покрито тестом
`test_manual_transaction_without_a_source_push_is_never_touched`.

Уже категоризовані push-транзакції (`category` не `None`) — також не
чіпаються, навіть якщо нове правило теоретично підходить краще:
команда лише **заповнює прогалини**, не перезаписує чиєсь (можливо,
ручне) виправлення категорії.

## Відкриті питання (потребують рішення перед реалізацією)

1. **Категорія за замовчуванням.** MVP — `None`/"Uncategorized".
   Хочеш одразу просте ключове автовизначення категорії (напр. за
   словами в описі), чи залишити повністю ручну категоризацію?
2. **Чи парсити `is_stale`-пуші одразу, чи чекати підтвердження
   зв'язку?** План вище каже "парсити одразу" (стале — про зв'язок,
   не про довіру до банку) — підтверди цю логіку.
3. **Чи додавати ще банки в `PARSERS` зараз**, чи обмежитись
   Monobank+PrivatBank (єдині два в довіднику наразі)?
4. ~~Де жити `AccountBalanceSnapshot`~~ — **вирішено**: окрема модель
   зі снапшотом, з `select_for_update()` (п.3.1/3). Без неї довелось
   би вгадувати напрям — підтверджено реальними даними, що й доходи,
   і видатки трапляються, вгадування неприпустиме.

## Коміти (орієнтовно, якщо узгодимо пункти 1-3 вище)

1. `BankPush.transaction` (**`ForeignKey`, не `OneToOneField`** — виправлено під час реалізації коміту 3, див. п.1) + `BankPush.parse_note` + `AccountBalanceSnapshot` — моделі, міграція, admin, тести на обидві моделі (включно з тестом, що пуш **у БД** реально отримує `transaction_id` після обробки, не лише в Python-об'єкті в пам'яті, і тестом, що два пуші можуть ділити одну транзакцію).
2. `transactions/push_parsing.py` — парсери для Privat/Mono, тести на **точних реальних прикладах** із цього документа, зокрема:
   - `+5₴ ... Комісія 0.03₴ ... Бал. 3 278.23₴"` → транзакція `income`, сума **`4.97`** (не `5`).
   - `+N₴` без рядка `Комісія` → сума без змін (fee=0).
   - комісія ≥ сума переказу → `None`, не транзакція (fix критичного #1 з ревʼю).
   - `-N₴` з рядком `Комісія` (якщо такий трапиться) → комісія **ігнорується**, сума як у `body` (свідоме рішення вище).
   - `"Незабаром буде списано автоплатежі"` → `None`, не транзакція.
   - перший пуш з нової картки Monobank (нема базової точки) → `None`, баланс збережено як стартовий.
   - **два пуші з однаковим балансом** (точна відповідність id=9/10 і id=11/12 з проду) → другий → `None`, **не** "expense" (fix критичного #2).
   - **конкурентний тест:** два паралельні виклики `parse_monobank` для того самого `account_hint` з різними новими балансами — рівно одна транзакція створюється, а не дві (fix критичного #3, `select_for_update()`).
3. Виклик парсера в `POST /api/pushes/` (реальний час) + `manage.py parse_pending_pushes` (backfill, **явний `.order_by("received_at")` — виправлено, див. п.4**), **загальний захист від дублів-контенту** (п.5) + повна обробка винятків:
   - `Transaction.objects.create()` кидає `ValidationError` (напр. сума > 100000) → пуш **не** видаляється і **не** відкочується, лишається без транзакції, `parse_note` заповнений (fix критичного #1).
   - два пуші з ідентичним `(user, app_package, title, body)` у межах 10с, з різним `idempotency_key` — другий **не** створює нову транзакцію, прив'язується до транзакції першого (саме тут і впав `OneToOneField` — див. фікс у п.1).
   - тест ідемпотентності повторного прогону `parse_pending_pushes`.
   - тест, що відтворює реальну послідовність id=9-12 через сам **management command** (не лише через функцію напряму) — саме він зловив баг з порядком сортування.
4. UI — зелений рядок/бейдж у статичній і динамічній версії `/app/pushes/`, оновлення серіалізатора/JSON, показ `parse_note` в admin для дебагу нерозпарсених пушів.
