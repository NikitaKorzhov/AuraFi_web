#!/usr/bin/env bash
# One-command dev startup: creates the venv if missing, installs
# dependencies, applies migrations, and runs the dev server in the
# foreground (so Ctrl+C stops it cleanly).
#
# createsuperuser is NOT run here on purpose — it's an interactive,
# one-time step (see README), not something every start of the server
# should re-run.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate

pip install -q -r requirements.txt
python manage.py migrate

exec python manage.py runserver
