@echo off
rem Starts PolarDraw on Windows. Creates a Python environment on the first run,
rem and reinstalls the dependencies whenever requirements.txt changes.
setlocal
set "VENV=%LOCALAPPDATA%\PolarDraw\venv"
set "REQ=%~dp0requirements.txt"

if exist "%VENV%\Scripts\pythonw.exe" goto deps

python -c "import sys; sys.exit(not (3, 11) <= sys.version_info[:2] <= (3, 15))" 2>nul
if errorlevel 1 (
  echo Python 3.11 to 3.15 is needed. Install it with:
  echo     winget install Python.Python.3.13
  echo then open a new terminal and run this again.
  pause
  exit /b 1
)
echo First run: setting up in %VENV% ...
python -m venv "%VENV%" || goto fail

:deps
fc /b "%REQ%" "%VENV%\requirements.txt" >nul 2>nul
if not errorlevel 1 goto run
echo Installing dependencies...
"%VENV%\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r "%REQ%" || goto fail
copy /y "%REQ%" "%VENV%\requirements.txt" >nul

:run
start "" "%VENV%\Scripts\pythonw.exe" "%~dp0app.py" %*
exit /b 0

:fail
echo Setup failed. Delete %VENV% and try again.
pause
exit /b 1
