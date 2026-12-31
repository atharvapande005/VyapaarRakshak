@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" goto deps
where py >nul 2>nul
if errorlevel 1 (python -m venv .venv) else (py -3 -m venv .venv)
if errorlevel 1 goto fail
:deps
if exist ".venv\ready" goto launch
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto fail
echo ok>.venv\ready
:launch
".venv\Scripts\python.exe" app.py
pause
exit /b
:fail
echo Check Python 3.11 or 3.12 installation and your internet connection.
pause
