@echo off
rem Windows installer for the camera agent: Python environment, agent packages,
rem and the offline number-plate recognition models (install_ocr.bat).
rem Re-running is safe; finished steps are skipped.
setlocal
cd /d "%~dp0"

echo === Vashu Local Camera Agent - Windows installer ===

if exist ".venv\Scripts\python.exe" goto :venv_ok

rem Find a 64-bit Python 3.10-3.13: the "py" launcher first, then python on PATH.
rem PaddlePaddle has no wheels for newer or 32-bit Pythons.
set "PY="
for %%v in (3.12 3.13 3.11 3.10) do (
  if not defined PY py -%%v -c "import struct,sys; sys.exit(struct.calcsize('P')!=8)" >nul 2>nul && set "PY=py -%%v"
)
if not defined PY python -c "import struct,sys; sys.exit(not ((3,10)<=sys.version_info[:2]<=(3,13) and struct.calcsize('P')==8))" >nul 2>nul && set "PY=python"
if not defined PY (
  echo Python 3.10 to 3.13, 64-bit, is required.
  echo Install Python 3.12 from https://www.python.org/downloads/ - tick "Add python.exe to PATH" - then run this again.
  exit /b 1
)

echo Creating virtual environment with %PY% ...
%PY% -m venv .venv || goto :err
:venv_ok

echo Upgrading pip...
".venv\Scripts\python.exe" -m pip install --upgrade pip wheel || goto :err

echo Installing agent packages...
".venv\Scripts\python.exe" -m pip install -r requirements-base.txt || goto :err

if not exist ".env" (
  copy /Y ".env.example" ".env" >nul
  echo Created .env from .env.example - edit it before starting the agent.
)
if not exist "logs" mkdir logs

call "%~dp0install_ocr.bat" || goto :err

echo.
echo === Installation complete ===
echo Next steps:
echo   1. Edit .env: VASHU_AGENT_WS_URL, VASHU_AGENT_ID, VASHU_AGENT_SECRET, ENABLE_LOCAL_DETECTION=true
echo   2. Run start_agent.bat --test
echo   3. Portal: Cameras - add cameras, switch on "Use for records" for this agent
echo   4. Run install_service.bat as Administrator so the agent starts with Windows
exit /b 0

:err
echo Installation failed.
exit /b 1
