@echo off
rem Verified run path (Windows, incl. Windows 10 Home - no Docker needed).
rem Creates .venv if missing, installs dependencies, starts the
rem API on http://localhost:8000  (Ctrl+C to stop)
cd /d %~dp0
if not exist .venv (
    py -m venv .venv || python -m venv .venv
)
.venv\Scripts\pip install -q -r requirements.txt
.venv\Scripts\uvicorn app.main:app --port 8000
