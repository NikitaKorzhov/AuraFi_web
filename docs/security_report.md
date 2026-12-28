# Звіт з безпеки — Homework 48 (Безпека Django-застосунків)

Проєкт: AuraFi (`finance.korzhov.tech`). Гілка `django-security`.
Перевірки нижче виконані безпосередньо на поточному коді проєкту
(локально, та на реалістичних production-подібних env-змінних —
`DEBUG=False`, встановлений `ALLOWED_HOSTS`, довгий випадковий
`SECRET_KEY`).

## 1. CSRF-захист форм

**Принцип роботи.** Django видає кожному клієнту CSRF-токен,
прив'язаний до сесії/кукі. Форма з `{% csrf_token %}` вкладає той
самий токен у приховане поле. При кожному `POST` `CsrfViewMiddleware`
звіряє токен із тіла запиту з токеном із кукі — якщо вони не
збігаються або токена немає взагалі, запит відхиляється з `403
Forbidden` ще до того, як дійде до view-функції. Це захищає від
Cross-Site Request Forgery: сторонній сайт може змусити браузер
користувача надіслати запит на наш сервер (кукі сесії підставляться
автоматично), але не може прочитати чи підставити правильний
CSRF-токен, бо той живе в тілі/заголовку, а не в кукі, яку браузер
шле сам.

**Перевірка.** Усі 12 шаблонів із POST-формами в проєкті
(`base.html`, `login.html`, `register.html`, усі `*_form.html` і
`*_confirm_delete.html` в `transactions/templates/`) містять
`{% csrf_token %}` — перевірено `grep` по всьому дереву шаблонів,
жодного винятку.

Живий тест на локальному сервері (`runserver`):

```
POST /accounts/login/ (без CSRF-токена)
-> 403 Forbidden
   "Forbidden (CSRF cookie not set.): /accounts/login/"
```

## 2. `.env` та приховування секретів

`SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS` та параметри підключення до
Postgres читаються з env через `python-dotenv` (`settings.py`,
`load_dotenv(BASE_DIR / ".env")`). Реальний `.env` у `.gitignore`,
у репозиторій не потрапляє. `.env.example` (цей коміт) документує всі
змінні, які реально читає `settings.py`, плейсхолдерами — без жодного
реального секрету.

## 3. Cookie та production-параметри

| Параметр | Значення | Призначення |
|---|---|---|
| `SESSION_COOKIE_SECURE` | `not DEBUG` | Кукі сесії передається лише по HTTPS — захист від перехоплення в незашифрованому трафіку (network sniffing). |
| `CSRF_COOKIE_SECURE` | `not DEBUG` | Те саме для CSRF-кукі. |
| `SESSION_COOKIE_HTTPONLY` | `True` (Django-дефолт, виставлено явно) | Кукі недоступна з JavaScript (`document.cookie`) — захист від крадіжки сесії через XSS. |
| `SECURE_SSL_REDIRECT` | `not DEBUG` | Примусовий редірект HTTP→HTTPS на рівні Django. У проді nginx вже робить 301 `:80`→`:443`, тож це другий, незалежний рубіж на випадок зміни nginx-конфігу. |
| `SECURE_HSTS_SECONDS` | `0` за замовчуванням | Свідомо вимкнено. Django-документація прямо попереджає не вмикати необережно: браузер кешує політику на весь заданий термін, і навіть відкат коду цього не скасує. Вмикається лише явним env-кроком безпосередньо на сервері, окремо від деплою коду, з коротким стартовим терміном. |
| `DEBUG` | `False` у проді | Вимикає детальні трейсбеки й debug-сторінки, які розкривають структуру коду/налаштувань стороннім. |
| `ALLOWED_HOSTS` | `finance.korzhov.tech` | Захист від Host header injection / HTTP Host header attacks. |

## 4. Middleware

| Middleware | Від яких атак захищає |
|---|---|
| `SecurityMiddleware` | Низка захисних HTTP-заголовків (`X-Content-Type-Options: nosniff` проти MIME-сніфінгу), SSL-редірект і HSTS, коли увімкнені. |
| `CsrfViewMiddleware` | CSRF (детальніше — пункт 1). |
| `XFrameOptionsMiddleware` | Забороняє вбудовування сторінок сайту в `<iframe>` на чужому домені — захист від clickjacking. |

Усі три присутні в `MIDDLEWARE` (`aurafi_web/settings.py`), перевірено.

## 5. SQL Injection

Аудит усього проєкту (`grep` на `.raw(` і `cursor.execute(` поза
міграціями) — **нуль збігів**. Увесь доступ до бази даних іде
виключно через Django ORM (`.filter()`, `.get()`, `.create()` тощо),
без жодної конкатенації SQL-рядків із введеними користувачем даними.

## 6. `python manage.py check --deploy` — до і після

**До** увімкнення secure-cookie налаштувань (коміт
`Enable secure cookies and SSL redirect in production`), на
production-подібному оточенні (`DEBUG=False`, `ALLOWED_HOSTS`
заповнено, коректний `SECRET_KEY`) — **4 попередження**:

```
security.W004 — SECURE_HSTS_SECONDS не встановлено
security.W008 — SECURE_SSL_REDIRECT не True
security.W012 — SESSION_COOKIE_SECURE не True
security.W016 — CSRF_COOKIE_SECURE не True
```

**Після** — залишається лише **одне**:

```
System check identified some issues:

WARNINGS:
?: (security.W004) You have not set a value for the SECURE_HSTS_SECONDS
setting. If your entire site is served only over SSL, you may want to
consider setting a value and enabling HTTP Strict Transport Security.
Be sure to read the documentation first; enabling HSTS carelessly can
cause serious, irreversible problems.

System check identified 1 issue (0 silenced).
```

**W004 залишено свідомо, не через недогляд.** HSTS — єдиний
параметр, який Django власна документація прямо радить не вмикати
необережно: браузер кешує політику на весь заданий термін, і навіть
rollback коду цього не скасує, доки термін дії не спливе. Параметр
винесено в `SECURE_HSTS_SECONDS` (env, `0` = вимкнено за
замовчуванням) — вмикатиметься окремим, явним кроком безпосередньо
на сервері, з коротким стартовим терміном, після підтвердження, що
нічого не зламалось, а не разом із рештою налаштувань у цьому коміті.

`SECRET_KEY`/`DEBUG`/`ALLOWED_HOSTS` вже були налаштовані коректно
раніше (ДЗ44/45) і попереджень `W009`/`W018`/`W020` не викликають.

## 7. Content Security Policy (додаткове завдання ⭐)

Встановлено `django-csp==4.0` (`csp` у `INSTALLED_APPS`,
`csp.middleware.CSPMiddleware` у `MIDDLEWARE`). Версія визначає формат
налаштувань через єдиний словник `CONTENT_SECURITY_POLICY =
{"DIRECTIVES": {...}}` (старіші версії пакета використовували окремі
`CSP_DEFAULT_SRC`/`CSP_SCRIPT_SRC`) — перевірено безпосередньо в
встановленому пакеті, а не з пам'яті.

```python
CONTENT_SECURITY_POLICY = {
    "DIRECTIVES": {
        "default-src": [SELF],
        "script-src": [SELF, NONCE],
        "style-src": [SELF, UNSAFE_INLINE],
        "img-src": [SELF],
    },
}
```

**Від яких атак захищає CSP:**
- **XSS через інжекцію стороннього `<script>`.** Навіть якщо
  зловмисник зуміє вставити `<script src="https://evil.example/x.js">`
  або власний inline-код через незахищене поле вводу, браузер
  відмовиться його виконати — джерело не входить у `script-src`, і
  в інжектованого скрипта немає правильного nonce (той генерується
  заново на кожен запит сервером, вгадати чи вкрасти його зі
  сторонньої injection-точки неможливо).
- **Ексфільтрація даних і підвантаження чужого контенту.**
  `default-src 'self'` і `img-src 'self'` забороняють браузеру
  звертатись за межі власного домену за замовчуванням для всього, що
  явно не дозволено окремою директивою.

**Nonce замість `'unsafe-inline'` для скриптів.** У проєкті реально є
5 шаблонів з inline `<script>` (`templates/base.html` — theme-toggle,
що має виконатись до першого рендеру, аби уникнути "блимання" теми;
`bank_pushes_list.html`, `budget_form.html`, `transaction_form.html`,
`transactions_list.html`). Кожен отримав
`nonce="{{ request.csp_nonce }}"` — сервер генерує унікальний nonce на
кожен запит і підставляє його і в заголовок `Content-Security-Policy`,
і в атрибут тега; вони збігаються, тож браузер виконує саме ці
скрипти. Перевірено наживо (`curl`) на всіх 5 сторінках: nonce із
заголовка відповіді точно збігається з nonce у тілі сторінки.
Застосовано саме nonce, а не `'unsafe-inline'`, що знецінило б
script-src майже повністю — це прямий принцип з лекції про CSP.

**`style-src` залишає `'unsafe-inline'` — свідомий компроміс, не
недогляд.** У проєкті 9 шаблонів з inline `style="..."`. Переведення
всіх цих місць на CSS-класи чи nonce — окрема, суттєво більша задача
поза межами цього бонусного пункту. Inline-стилі істотно менш
ризиковані за inline-скрипти: вони не можуть виконати довільний
JavaScript-код і не дають прямого шляху до XSS, лише до
CSS-based-атак (витягування даних через `:visited` чи подібні
прийоми), які сильно обмежені сучасними браузерами.

**`img-src`.** Весь проєкт перевірено на `data:`-URI для зображень —
жодного не знайдено, тож директива обмежена лише `'self'` без
додаткового дозволу на `data:`.

**Перевірка.** `python manage.py check` — чисто. Повний набір тестів
(262) — без змін, усі зелені. Заголовок `Content-Security-Policy`
присутній і коректний на `/`, `/app/pushes/`,
`/app/transactions/create/`, `/app/budgets/create/`,
`/app/transactions/` — саме на тих сторінках, де є inline-скрипти.
