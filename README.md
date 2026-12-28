# AuraFi Web

The web face of **[AuraFi](../AuraFi)** — a personal finance tracker that
started as a Python console app (SQLite → PostgreSQL → SQLAlchemy ORM) and is
now growing a Django front end, lesson by lesson, following the course's
Django block (lessons 37-49).

This is a **web project**: the goal is to reimplement the full AuraFi
functionality (users, categories, transactions, budgets, reports) as a
Django web application, not just a thin UI bolted on top of the console app.

This is a **separate project on purpose**, not a folder inside AuraFi itself:
Django owns its own models and migrations, and running two different ORMs
(SQLAlchemy and Django's) against the same live tables would mean two
systems both claiming ownership of the same schema. Once the course reaches
the Django-models lesson, this project will define its own Expense Tracker
schema (users/categories/transactions/budgets) — the same domain as AuraFi,
modeled fresh through Django ORM, with its own database.

## Current state — Homework 37 + Homework 38 (all levels) + Homework 39 + Homework 40 + Homework 41 + Homework 42 + Homework 43

Homework 37 added the `core` app (two static pages):

| Route | View | Template |
|---|---|---|
| `/` | `core.views.home` | `core/templates/core/home.html` |
| `/about/` | `core.views.about` | `core/templates/core/about.html` |

Homework 38 (lesson 38, "Routing and views") adds a second app,
`transactions`, following the homework's own **Project 2: Expense & Budget
Tracker** track (chosen because it's the closest match to AuraFi's own
domain) — **Level 1 only**, as hardcoded in-memory data, exactly as the
homework spec prescribes at this level:

| Route | View | Template |
|---|---|---|
| `/app/` | `transactions.views.home` | `transactions/templates/transactions/home.html` |
| `/app/transactions/` | `transactions.views.transactions_list` | `transactions/templates/transactions/transactions_list.html` |
| `/app/transactions/<int:transaction_id>/` | `transactions.views.transaction_detail` | `transactions/templates/transactions/transaction_detail.html` |
| `/app/income/` | `transactions.views.income_list` | `transactions/templates/transactions/transactions_list.html` |
| `/app/expenses/` | `transactions.views.expense_list` | `transactions/templates/transactions/transactions_list.html` |
| `/app/budgets/` | `transactions.views.budgets_list` | `transactions/templates/transactions/budgets_list.html` |

`transactions` is mounted under `/app/` (`aurafi_web/urls.py`) rather than at
`""`, since `core` already owns the site root from Homework 37 — the
homework's own routes (`""`, `transactions/`, `income/`, ...) are preserved
unchanged underneath that prefix. An unknown transaction id
(`/app/transactions/999/`) returns a real 404, same as the homework spec.

Both apps extend the same shared `templates/base.html`, whose nav now links
to all three areas (Home / About / Tracker).

Level 2 (advanced) adds 3 more routes, all with typed dynamic parameters
and real 404 handling:

| Route | View | Template | Notes |
|---|---|---|---|
| `/app/transactions/category/<str:category>/` | `transactions_by_category` | `transactions_list.html` | case-insensitive match; empty list if no match |
| `/app/reports/<int:month>/` | `monthly_report` | `report.html` | income/expense/balance totals for that month; 404 if `month` not in 1-12 |
| `/app/top-expenses/` | `top_expenses` | `transactions_list.html` | top 5 expenses by amount, descending |

The budgets page links each category straight into its filtered transaction
list, and the tracker home page links to the top-expenses and a November
monthly report.

Level 3 (bonus) adds:

| Route | View | Template | Notes |
|---|---|---|---|
| `/app/convert/` | `convert_currency` | `convert.html` | GET form, UAH ↔ USD ↔ EUR, hardcoded rates; sticky inputs, inline error on bad input |
| `/app/expenses-chart/` | `expenses_chart` | `expenses_chart.html` | ASCII-art bar chart (`█`) of expenses by category, sorted descending |

Plus a general UX/usability pass across the whole site (both apps, not just
`transactions`):
- **Light/dark theme toggle** — a button in the header, persisted in
  `localStorage`, defaulting to the OS's `prefers-color-scheme` on first
  visit; implemented with CSS custom properties in `templates/base.html` so
  every page (including `core`'s) picks it up automatically, no per-page
  work needed.
- A persistent **sub-navigation bar** (`transactions/_subnav.html`, included
  on every tracker page) to every tracker route, with the current page
  highlighted — no more "back to home to get anywhere else".
- Active-link highlighting in the main header nav too
  (`request.resolver_match`), so you always know which app/page you're on.
- Numbers formatted with thousands separators (`django.contrib.humanize`'s
  `intcomma`) instead of raw digit strings.
- A month-picker (1-12) on the report page instead of hand-editing the URL.
- Responsive layout (viewport meta tag, wrapping nav, horizontally
  scrollable tables on narrow screens) — usable on a phone, not just desktop.

No models, no database work, no auth yet — hardcoded data is deliberate at
this level; real models start at lesson 40.

Homework 39 (lesson 39, "Templates and static files") is done on top of the
same `transactions` app — still **Project 2: Expense & Budget Tracker**, now
with templates driven by actual CSS/JS static files instead of an inline
`<style>` block, plus the dashboard/budget features the homework calls for:

- **Static files**: `static/css/style.css` and `static/js/main.js`
  (project-level `STATICFILES_DIRS`), loaded via `{% load static %}` /
  `{% static %}` in `templates/base.html`. The one exception is the few
  lines that pick light/dark theme before first paint — that has to run
  inline in `<head>` before the stylesheet applies, or the page flashes the
  wrong theme; everything else (the CSS, the click handler) lives in the
  static files.
- **Dashboard** (`/app/`) — reworked into the homework's shape: income /
  expense / balance cards for the current month, plus a "recent
  transactions" table (last 5, newest first). The underlying totals and
  sorting reuse the same filtering AuraFi's console app already does by
  month, not a new calculation.
- **Transaction filtering** on `/app/transactions/?type=income|expense` —
  filter buttons on the same page, alongside the existing dedicated
  `/app/income/` and `/app/expenses/` routes.
- **Budgets** (`/app/budgets/`) — now computes real `spent` / `remaining` /
  `percentage` per category from the transaction list (the same spent/
  remaining/utilization logic AuraFi's console `Budget` class uses) and
  renders it as a progress bar, instead of just listing the limit.
- **Reports overview** (`/app/reports/`, new) — expenses grouped by
  category plus overall income/expense totals, complementing the existing
  per-month report and the ASCII chart.
- Money values use `{{ value|intcomma }}` for thousands separators, dates
  are shown as-is (`YYYY-MM-DD`) since the mock data has no time component.

Deliberately **not** implemented at this level: Add/Edit/Delete links for
transactions and budgets (the homework's own template examples link to
`add-transaction`, `edit-budget`, etc.) — those require real create/update/
delete views, which is lesson 41 (CRUD). Linking to pages that don't exist
yet would just be broken links, so they're left out until CRUD lands. Date-
range filtering, a balance-history line chart, and a budget "days left at
this rate" forecast (the homework's optional bonus items) are also skipped
for now.

Homework 40 (lesson 40, "Models, migrations, and the Django ORM") replaces
the hardcoded `TRANSACTIONS` / `BUDGETS` lists in `transactions/views.py`
with real Django models — still **Project 2: Expense & Budget Tracker**,
both the base and bonus levels done:

- **`Category`** — `name`, `description`, `icon`, `created_at`. A shared
  catalog, not scoped to any one user (mirrors AuraFi's console-app
  `categories` table).
- **`Transaction`** — `user` (FK → `User`, `CASCADE`), `category` (FK →
  `Category`, `SET_NULL` so a deleted category doesn't take its history
  with it), `amount` (`DecimalField`, never `FloatField`, for money),
  `transaction_type` (`income`/`expense` choices), `date`, `description`,
  `created_at`. Indexed on `(user, -date)` and `transaction_type` for the
  filtering the views already do. `clean()` rejects a non-positive amount
  or an expense over 100,000 ₴, enforced on every `save()`.
- **`Budget`** — `user`, `category` (FK → `Category`, `CASCADE`), `month`/
  `year` (plain integers, not a `DateField`, since a budget is always a
  whole calendar month), `limit`. `unique_together` on
  `(user, category, month, year)` — one budget per category per month.
  `get_spent()` / `get_remaining()` / `is_exceeded()` do the same
  spent/remaining/utilization math the console app's `Budget` class and
  Homework 39's view code already did, now living on the model instead of
  being recomputed in the view.
- **`Account`** (bonus level) — a wallet/bank account per user
  (`name`, `balance`, `currency`), not wired into any view yet.
- **Statistics classmethods** (bonus level) — `Transaction.get_monthly_stats(user, month, year)`,
  `Transaction.get_by_category(user)`, and `Transaction.get_expense_stats(user)`
  (average expense, top-spend category, income/expense counts), all built on
  `.aggregate()` / `.annotate()` rather than looping in Python.
- All four models registered in `transactions/admin.py` with
  `list_display`, `search_fields`, `list_filter`, and (for `Transaction`)
  `date_hierarchy` — `CategoryAdmin` shows a live `transaction_count()`,
  `BudgetAdmin` a live `spent()`, both computed via the model, not stored.
- Migrations: `transactions/migrations/0001_initial.py`.

The existing `transactions/views.py` is **not** touched in this homework —
it still reads from the in-memory `TRANSACTIONS`/`BUDGETS` lists, since
wiring the views to the ORM (`Model.objects.filter(...)` instead of list
comprehensions) is a CRUD change that belongs to lesson 41, not lesson 40's
"just the models" scope. The admin site (`/admin/`) is the only place the
new models are reachable right now; create a superuser
(`python manage.py createsuperuser`) to use it.

## Authentication — three mechanisms, each for a different client

This project ended up with three separate ways to authenticate, added
across different homeworks for different reasons. This isn't
accidental duplication — each exists for a distinct audience — but
it's worth being explicit about which to use where:

| Mechanism | Where | Who it's for |
|---|---|---|
| Django sessions (cookie) | `/app/...`, `/admin/` | A human in a browser — the standard, correct choice for a server-rendered site (and what Homework 48's CSRF/session-cookie security settings assume). |
| DRF Token (`POST /api/auth/login/`) | `/api/...` | Legacy — the Android app (Homework 45) already depends on it in production. Kept so that client keeps working unchanged. |
| JWT (`POST /api/token/`) | `/api/...` | Homework 47's explicit Base requirement for this project track ("Expense & Budget Tracker" → *"Встановити JWT (рекомендовано для фінансових даних)"*). Recommended for any new API integration. |

Every `/api/` endpoint accepts **either** Token or JWT — they're not
mutually exclusive on the same resource (`TOKEN_OR_JWT_AUTH` in
`transactions/api_views.py` tries Token first, then JWT). The two
login endpoints exist side by side rather than one replacing the
other specifically to avoid breaking the Android app while still
meeting Homework 47's requirement.

## Homework 45 — REST API (Django REST Framework)

Branch `real-time-transactions` adds a token-authenticated REST API
(Django REST Framework) for a phone app that forwards bank push
notifications, which the server turns into `Transaction` rows. Full
spec for the Android client: [`docs/android_app_api.md`](docs/android_app_api.md).
Commit-by-commit design history (including the bugs found and fixed
along the way): [`docs/push_to_transaction_parser_plan.md`](docs/push_to_transaction_parser_plan.md).

### Setup (ДЗ 45, Частина 1)

`rest_framework`, `rest_framework.authtoken` and `drf_spectacular` are
already in `INSTALLED_APPS` (`aurafi_web/settings.py`) and in
`requirements.txt` — `pip install -r requirements.txt` below is all
that's needed, no extra steps.

### Endpoints (ДЗ 45, Частина 2)

All under `/api/`, token-authenticated (`Authorization: Token <token>`)
unless noted:

| Method & path | Auth | Purpose |
|---|---|---|
| `POST /api/auth/login/` | — (throttled 5/min/IP) | Exchange username/password for a token |
| `POST /api/ping/` | token | Phone's liveness heartbeat (every ~5 min) |
| `GET /api/pushes/` | token | List the current user's bank pushes, newest first |
| `POST /api/pushes/` | token | Submit a push; idempotent on `(user, idempotency_key)` |
| `GET /api/banks/` | token | List trusted banks (global catalog, read-only here — edited at `/app/banks/`) |
| `GET /api/statistics/` | token | Bonus task — see below |

`serializers.py` / `api_views.py` / `api_urls.py` in the `transactions`
app — `BankPushListCreateAPIView` (`APIView`, `GET`+`POST`) is the main
one the homework's Part 2 targets.

### Nested serialization (ДЗ 45, Частина 3)

`BankPush.transaction` is a `ForeignKey` to `Transaction` (set once a
push is successfully parsed into a transaction). `BankPushSerializer`
nests the related transaction's own fields instead of just its id:

```json
{
    "id": 42,
    "app_package": "com.privatbank24",
    "...": "...",
    "transaction": {
        "id": 41,
        "transaction_type": "expense",
        "amount": "150.00",
        "date": "2026-12-08",
        "category": "Food",
        "description": "Картка *1234"
    }
}
```

`transaction` is `null` when the push hasn't (yet, or ever will be)
converted — see `LinkedTransactionSerializer` in `serializers.py`.

### Swagger / OpenAPI docs (ДЗ 45, Частина 4-5)

- `GET /api/schema/` — raw OpenAPI 3 schema.
- `GET /api/docs/` — interactive Swagger UI. Click **Authorize**, paste
  `Token <your token>` (get one from `POST /api/auth/login/`), then try
  any endpoint above directly from the browser.

```bash
python manage.py spectacular --validate --fail-on-warn   # exit 0, no warnings
```

### Bonus — `GET /api/statistics/`

Per-user counts and totals (not global — every model here is already
scoped to a user, so a global count would leak other users' finances):

```json
{
    "transactions": 12, "income_transactions": 5, "expense_transactions": 7,
    "total_income": "4597.00", "total_expense": "1832.40",
    "categorized_transactions": 9, "uncategorized_transactions": 3,
    "bank_pushes": 20, "converted_pushes": 12, "trusted_banks": 2
}
```

### Trying it out

```bash
python manage.py runserver
```

Then either open http://127.0.0.1:8000/api/docs/ (Swagger UI, see
above), or curl it directly:

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/auth/login/ \
  -d "username=devtester&password=devtester123" | python3 -c "import sys,json;print(json.load(sys.stdin)['token'])")

curl -s http://127.0.0.1:8000/api/pushes/ -H "Authorization: Token $TOKEN"
curl -s http://127.0.0.1:8000/api/statistics/ -H "Authorization: Token $TOKEN"
```

Automated tests: `python manage.py test transactions` (relevant classes
include `BankPushIntakeAPITests`, `BankPushNestedTransactionSerializationTests`,
`StatisticsAPITests`, `SwaggerDocumentationTests`).

## Homework 46 — CRUD API via ModelViewSet + DefaultRouter

Branch `crud-api-viewsets` (off `real-time-transactions`) adds a second,
`ModelViewSet`-based layer of REST API for the app's core domain models —
on top of Homework 45's hand-written `APIView`s (`/api/pushes/`,
`/api/banks/`, `/api/ping/`, `/api/statistics/`), which stay as-is.

### Models

- **`Transaction`** — `TransactionViewSet`, user-scoped.
- **`Category`** — `CategoryViewSet`, global catalog (not user-scoped,
  same as `TrustedBank`).
- **`Budget`** — `BudgetViewSet`, user-scoped.

Each has its own `ModelSerializer` (`TransactionSerializer`,
`CategorySerializer`, `BudgetSerializer` in `serializers.py`) — `user`
is deliberately not a serializer field on `Transaction`/`Budget`; it's
set in `perform_create()` from the authenticated request, never from
client input.

### Routes

Registered via `DefaultRouter` in `transactions/api_urls.py` (the
same module as Homework 45's routes — not a separate `api/urls.py`):

| Method & path | Notes |
|---|---|
| `GET/POST /api/v2/transactions/` | list (own only) / create |
| `GET/PUT/PATCH/DELETE /api/v2/transactions/{id}/` | 404 on someone else's (`get_queryset()`); `403` if ever reached with that filter bypassed (`IsOwner`, Homework 47) |
| `POST /api/v2/transactions/{id}/categorize/` | custom `@action` — see below |
| `GET /api/v2/transactions/monthly-report/` | custom `@action` — see below |
| `GET/POST /api/v2/categories/` | list (global) / create |
| `GET/PUT/PATCH/DELETE /api/v2/categories/{id}/` | |
| `GET/POST /api/v2/budgets/` | list (own only) / create |
| `GET/PUT/PATCH/DELETE /api/v2/budgets/{id}/` | 404 on someone else's; same `IsOwner` guard as Transaction |
| `GET /api/v2/budgets/{id}/status/` | custom `@action` — see below |

### Permissions

`Transaction`/`Budget` use two independent ownership checks, not one:
`get_queryset()` scopes the list/lookup itself to `request.user` (a
non-owner's object is never even visible — the normal-flow result is
`404`), and `IsOwner` (`transactions/permissions.py`, Homework 47's
"custom permission for the owner" requirement) checks
`obj.user == request.user` as a second, independent DRF-level gate on
top of that. `Category` has neither — it's a global catalog, like
`TrustedBank`.

### Example requests

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/auth/login/ \
  -d "username=devtester&password=devtester123" | python3 -c "import sys,json;print(json.load(sys.stdin)['token'])")

# GET — list my transactions
curl -s http://127.0.0.1:8000/api/v2/transactions/ -H "Authorization: Token $TOKEN"

# POST — create one
curl -s -X POST http://127.0.0.1:8000/api/v2/transactions/ -H "Authorization: Token $TOKEN" \
  -d "transaction_type=expense&amount=42.50&date=2026-12-10"

# PATCH — partial update
curl -s -X PATCH http://127.0.0.1:8000/api/v2/transactions/1/ -H "Authorization: Token $TOKEN" \
  -H "Content-Type: application/json" -d '{"amount": "99.99"}'

# DELETE
curl -s -o /dev/null -w "%{http_code}\n" -X DELETE http://127.0.0.1:8000/api/v2/transactions/1/ \
  -H "Authorization: Token $TOKEN"
```

### Custom `@action`

```bash
# Set (or clear, with category=) a transaction's category directly
curl -s -X POST http://127.0.0.1:8000/api/v2/transactions/1/categorize/ \
  -H "Authorization: Token $TOKEN" -d "category=3"

# Budget.get_spent()/get_remaining()/is_exceeded(), exposed over the API
curl -s http://127.0.0.1:8000/api/v2/budgets/1/status/ -H "Authorization: Token $TOKEN"
# -> {"spent": 42.5, "remaining": 57.5, "is_exceeded": false}

# Income/expense/balance for one month (Homework 47 Advanced) — year optional, defaults to current
curl -s "http://127.0.0.1:8000/api/v2/transactions/monthly-report/?month=12&year=2026" -H "Authorization: Token $TOKEN"
# -> {"income": 1000.0, "expense": 300.0, "balance": 700.0}
```

### Filtering

`TransactionViewSet` supports two query params, declared via
`DjangoFilterBackend`/`filterset_fields` (Homework 47) rather than
hand-rolled in `get_queryset()` — same behavior, but now also
documented as real, typed parameters in `/api/docs/` (Swagger),
including `transaction_type`'s `income`/`expense` enum:

```bash
curl -s "http://127.0.0.1:8000/api/v2/transactions/?transaction_type=expense" -H "Authorization: Token $TOKEN"
curl -s "http://127.0.0.1:8000/api/v2/transactions/?category=3" -H "Authorization: Token $TOKEN"
```

### Bonus ⭐ — ordering and search

`TransactionViewSet` also uses DRF's own `OrderingFilter`/`SearchFilter`:

```bash
curl -s "http://127.0.0.1:8000/api/v2/transactions/?ordering=-amount" -H "Authorization: Token $TOKEN"
curl -s "http://127.0.0.1:8000/api/v2/transactions/?ordering=date" -H "Authorization: Token $TOKEN"
curl -s "http://127.0.0.1:8000/api/v2/transactions/?search=coffee" -H "Authorization: Token $TOKEN"
```

All of the above is also in `/api/docs/` (Swagger) automatically —
`ModelViewSet` gives drf-spectacular everything it needs from
`queryset`/`serializer_class` alone, unlike Homework 45's `APIView`s,
which needed manual `@extend_schema` on every method.

Automated tests: `CategoryViewSetTests`, `TransactionViewSetTests`,
`BudgetViewSetTests` in `transactions/tests.py`.

## Homework 47 — JWT authentication (added alongside Token auth)

Branch `api-auth` (off `crud-api-viewsets`) adds JWT as a **second**,
independent way to authenticate against the same API — the existing
`/api/auth/login/` (DRF Token, Homework 45) is untouched, and the
Android app's `Authorization: Token <token>` contract keeps working
exactly as before. Every API view now accepts either header; DRF
tries `TokenAuthentication` first, then `JWTAuthentication`.

**Why JWT at all, given Token already worked:** Homework 47's Project
2 track ("Expense & Budget Tracker" — this project) explicitly lists
JWT as Base requirement #1, not an optional alternative: *"Встановити
JWT (рекомендовано для фінансових даних)"*. The homework's own
example sets `DEFAULT_AUTHENTICATION_CLASSES` to JWT alone, which
would mean dropping Token — but that would break the real Android
app in production for zero benefit. Keeping both (see "Authentication"
section above) satisfies the requirement without that cost.

```bash
# Obtain a token pair
curl -s -X POST http://127.0.0.1:8000/api/token/ -d "username=devtester&password=devtester123"
# -> {"access": "...", "refresh": "..."}

# Use the access token anywhere a DRF Token would work — old or new endpoints alike
curl -s http://127.0.0.1:8000/api/v2/transactions/ -H "Authorization: Bearer <access>"
curl -s http://127.0.0.1:8000/api/pushes/ -H "Authorization: Bearer <access>"

# Refresh when the access token expires (default lifetime: 5 minutes)
curl -s -X POST http://127.0.0.1:8000/api/token/refresh/ -d "refresh=<refresh>"
```

Automated tests: `JWTAuthTests` in `transactions/tests.py` — covers
obtaining a token pair, refreshing, rejecting bad credentials/invalid
refresh tokens, and two explicit regression guards proving the old
`Authorization: Token ...` flow is unaffected.

### Running tests with pytest

All of this project's tests are `django.test.TestCase` classes run
via `manage.py test` — `pytest-django` runs that same code directly,
no rewrite needed:

```bash
pip install -r requirements.txt   # pulls in pytest + pytest-django
pytest -v                          # the whole suite
pytest -v transactions/tests.py::JWTAuthTests   # just one class
```

`pytest.ini` is the only new file this needs — it points pytest at
`aurafi_web.settings`, the same settings module `manage.py` already
uses.

### Postman collection

`postman_collection_transactions.json` (repo root) — 14 requests
covering Homework 47's Postman checklist: obtaining a JWT pair,
listing/creating/retrieving/updating/deleting transactions, the
`categorize`/`monthly-report`/filter-by-type examples, the
404-on-someone-else's-object check, listing budgets, and refreshing
the JWT access token. Every request that returns a token or id saves
it into a collection variable in its own Tests script, so the whole
collection runs top-to-bottom (Postman's Runner, or `newman run
postman_collection_transactions.json`) without manually copying
values between requests — only set the `other_transaction_id`
collection variable by hand first (to a transaction that belongs to a
different user) to exercise the 404 check. Import it in Postman via
**File → Import**.

### CI — GitHub Actions

`.github/workflows/tests.yml` runs the full test suite on every push
and pull request, against a real Postgres 16 service container (not
SQLite — production runs on Postgres, and SQLite doesn't enforce
column length the way Postgres does, which has caught a real bug in
this project before). Verified locally before committing: the same
`pip install -r requirements.txt` + `python manage.py test` steps,
run inside a `python:3.11` container wired to a real `postgres:16`
container over a Docker network, all 262 tests passing; the workflow
file itself validated with `actionlint` (GitHub's own linter), 0
errors.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run

One command (creates the venv if needed, installs dependencies, migrates,
runs the dev server in the foreground):

```bash
./run.sh
```

Or manually:

```bash
python manage.py migrate
python manage.py seed_demo_data    # once — see "Admin accounts" below
python manage.py runserver
```

### Test accounts (Homework 41 + Homework 43 — login, register, profile)

Every `/app/...` page requires being logged in (personal finance data).
`seed_demo_data` creates two plain accounts with **no admin access** —
exactly the "two regular users" Homework 43 asks for, confirmed by logging
into `/admin/` and getting bounced back to the admin login screen:

| Username     | Password         |
|---------------|------------------|
| `devtester`   | `devtester123`   |
| `devtester2`  | `devtester2pass` |

Log in at http://127.0.0.1:8000/accounts/login/, or create your own account
at http://127.0.0.1:8000/register/ (redirects to the login page on success).
Once logged in: a "Hello, `<username>`!" greeting and a **Profile** link
(`/profile/` — username, email, join date) appear in the top-right nav,
replaced by **Register**/**Log in** when logged out. "Log out" is the
button next to the greeting.

Editing or deleting a transaction that isn't yours returns a real
**403 Forbidden** ("Access denied") — try it by opening another user's
transaction's edit URL directly.

### Admin accounts (Homework 42 — users, groups, permissions)

`python manage.py seed_demo_data` creates three staff/admin accounts, two
permission groups, and ~12 transactions + 6 budgets so the admin site has
real data and real permission differences to click through:

| Username | Password      | Role                                             |
|----------|---------------|---------------------------------------------------|
| `admin`  | `admin12345`  | Superuser — full access to everything              |
| `manager`| `manager12345`| **Managers** group — view/add/change/delete        |
| `editor` | `editor12345` | **Editors** group — view/add/change, **no delete**  |

Log in at http://127.0.0.1:8000/admin/ with any of the three. As `editor`,
the "Delete selected" action and per-object delete button are gone from
Categories, Transactions, Budgets and Accounts — try it side-by-side with
`manager` to see the difference. The command is idempotent (safe to re-run;
it won't duplicate users or records).

Then open (after logging in):
- http://127.0.0.1:8000/admin/ — admin site (superuser or staff-in-a-group; manage Categories, Transactions, Budgets, Accounts)
- http://127.0.0.1:8000/ — home page (public, no login needed)
- http://127.0.0.1:8000/about/ — about page (public)
- http://127.0.0.1:8000/app/ — expense tracker dashboard
- http://127.0.0.1:8000/app/transactions/ — all transactions (create/edit/delete)
- http://127.0.0.1:8000/app/categories/ — income/expense categories (create/edit/delete)
- http://127.0.0.1:8000/app/income/ — income only
- http://127.0.0.1:8000/app/expenses/ — expenses only
- http://127.0.0.1:8000/app/budgets/ — budgets
- http://127.0.0.1:8000/app/transactions/category/Food/ — filter by category
- http://127.0.0.1:8000/app/reports/11/ — monthly report (month 1-12)
- http://127.0.0.1:8000/app/top-expenses/ — top 5 expenses
- http://127.0.0.1:8000/app/convert/?amount=1000&from=UAH&to=USD — currency converter
- http://127.0.0.1:8000/app/expenses-chart/ — ASCII expenses chart
- http://127.0.0.1:8000/app/transactions/?type=income — transactions filtered by type
- http://127.0.0.1:8000/app/reports/ — expenses-by-category overview + totals

## Production deployment (Homework 49)

1. Copy `.env.example` to `.env` and fill in real values —
   `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=False`, `DJANGO_ALLOWED_HOSTS`
   (see `.env.example` for the full list; security-hardening flags
   like `SECURE_HSTS_SECONDS` are covered in `docs/security_report.md`,
   Homework 48).
2. Collect static files:
   ```bash
   python manage.py collectstatic --noinput
   ```
3. Check production readiness:
   ```bash
   python manage.py check --deploy
   ```
4. Run with Gunicorn (not `runserver` — see "Bonus: Nginx" below):
   ```bash
   pip install gunicorn
   gunicorn aurafi_web.wsgi:application
   ```

Real output from steps 3-4 above (`check --deploy` showing only the
deliberately-deferred HSTS warning — see `docs/security_report.md` —
and Gunicorn starting cleanly):

![check --deploy and gunicorn startup output](docs/screenshots/check_deploy_and_gunicorn.png)

### Bonus: Nginx

1. **Роль Nginx у Django-проєкті.** Приймає HTTP(S)-з'єднання першим,
   термінує TLS, роздає статику/медіа напряму з диска і проксує решту
   запитів (динамічні сторінки, API) на Gunicorn по localhost/unix-сокету.
2. **Reverse Proxy.** Сервер, що приймає запити від клієнтів від імені
   застосунку й передає їх далі внутрішньому серверу (тут — Gunicorn),
   повертаючи відповідь так, ніби сам її згенерував. Клієнт бачить лише
   Nginx, не бекенд напряму.
3. **Чому статику віддає Nginx, а не Django.** Nginx написаний для
   швидкої роздачі файлів з диска (sendfile, кешування, стиснення);
   Django (через WSGI/Gunicorn) для кожного запиту на статичний файл
   витрачав би процес Python-воркера, яких і так обмежена кількість —
   марнування ресурсів на роботу, яку Nginx робить на порядок швидше.
4. **Чому `runserver` не для Production.** Це однопотоковий
   dev-сервер Django без обробки конкурентних з'єднань, SSL,
   стиснення чи стійкості до збоїв — Django сам прямо попереджає
   про це у власній документації. Gunicorn (за Nginx) — кілька
   worker-процесів, graceful restart, саме для production-навантаження.

## Project layout

```text
AuraFi_web/
├── aurafi_web/          # Django project package (settings, root urls)
├── core/                # Homework 37 — home/about pages
│   ├── views.py
│   ├── urls.py
│   └── templates/core/
├── transactions/        # Homework 38 (all levels) + Homework 39 + Homework 40
│   ├── models.py        # Homework 40 — Category, Transaction, Budget, Account
│   ├── admin.py         # Homework 40 — all four models registered
│   ├── migrations/
│   ├── views.py
│   ├── urls.py
│   └── templates/transactions/
│       └── _subnav.html  # shared sub-nav included on every tracker page
├── templates/
│   └── base.html        # shared layout all page templates extend
├── static/              # Homework 39 — project-level static files
│   ├── css/style.css
│   └── js/main.js
├── manage.py
└── requirements.txt
```
