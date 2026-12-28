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
