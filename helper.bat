@echo off
cd /d "%~dp0"
if exist .venv\Scripts\python.exe (set PY=.venv\Scripts\python.exe) else (set PY=python)
%PY% -m pip show playwright >nul 2>&1 || %PY% -m pip install playwright
%PY% -m scripts.rr_helper %*
pause
