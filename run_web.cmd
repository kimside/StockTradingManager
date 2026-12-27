@echo off
rem Default is mock trading. --real trades with REAL MONEY. Usage: run_web.cmd [--real | --demo] [--port 8765] [--no-browser]
cd /d "%~dp0"
set PYTHONUTF8=1
set UV=uv
where uv >nul 2>nul || set UV="%USERPROFILE%\.local\bin\uv.exe"
%UV% run --no-project --python ">=3.11" --with-requirements web\requirements.txt python -m web.app %*
if errorlevel 1 pause
