#!/usr/bin/env bash
# Orion demo on Linux/macOS (e.g. the home lab without Docker). Uses ./demo-data.
set -euo pipefail
cd "$(dirname "$0")/scheduler"
export ORION_DATA_DIR="$(cd .. && pwd)/demo-data" ORION_PUBLIC_URL="${ORION_PUBLIC_URL:-http://localhost:8000}"
python3 -m pip install -q -r requirements.txt
python3 manage.py migrate --noinput -v 0
python3 manage.py collectstatic --noinput -v 0
python3 manage.py seed_demo_agency --reset
echo "Orion demo: $ORION_PUBLIC_URL  (password for everyone: orion-demo). Walkthrough: docs/DEMO.md"
exec python3 -m daphne -b 0.0.0.0 -p 8000 config.asgi:application
