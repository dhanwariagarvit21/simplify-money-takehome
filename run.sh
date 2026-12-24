#!/usr/bin/env bash
# Verified run path (macOS/Linux). Creates .venv if missing,
# installs dependencies, starts the API on http://localhost:8000
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt
exec .venv/bin/uvicorn app.main:app --port 8000
