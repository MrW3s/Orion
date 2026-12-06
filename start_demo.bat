@echo off
REM Orion demo: double-click to run the Harbor & Pine Studio demo agency on this computer.
REM It uses its own data folder (demo-data), so your normal Orion database isn't touched.
cd /d "%~dp0scheduler"

set ORION_DATA_DIR=%~dp0demo-data
set ORION_PUBLIC_URL=http://localhost:8000

echo Installing what Orion needs (first run only takes a minute)...
py -m pip install -q -r requirements.txt || goto :error

py manage.py migrate --noinput -v 0 || goto :error
py manage.py collectstatic --noinput -v 0 || goto :error
REM Rebuild the demo every time so its dates line up with today.
py manage.py seed_demo_agency --reset || goto :error

echo.
echo Orion demo is running at http://localhost:8000   (password for everyone: orion-demo)
echo Walkthrough: docs\DEMO.md.  Close this window to stop it.
start "" http://localhost:8000
py -m daphne -b 0.0.0.0 -p 8000 config.asgi:application
goto :eof

:error
echo Something went wrong above. Is Python installed (the "py" command)?
pause
