@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "APP_URL=http://127.0.0.1:8765"
set "HAS_ARGS=0"
if not "%~1"=="" set "HAS_ARGS=1"

rem A plain double-click should reuse the existing local server.
if "%HAS_ARGS%"=="1" goto select_python
powershell.exe -NoProfile -NonInteractive -Command "try { $health = Invoke-RestMethod -Uri '%APP_URL%/health' -TimeoutSec 2; if ($health.status -eq 'ok') { exit 0 } } catch {}; try { $client = New-Object System.Net.Sockets.TcpClient; $client.Connect('127.0.0.1', 8765); $client.Dispose(); exit 2 } catch { exit 1 }" >nul 2>&1
set "HEALTH_STATUS=%ERRORLEVEL%"
if "%HEALTH_STATUS%"=="0" goto already_running
if "%HEALTH_STATUS%"=="2" goto port_in_use

:select_python
if exist "%~dp0.venv\Scripts\python.exe" (
  set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
  set "PYTHON_ARGS="
  goto check_python
)

where.exe py >nul 2>&1
if not errorlevel 1 (
  set "PYTHON_EXE=py"
  set "PYTHON_ARGS=-3"
  goto check_python
)

where.exe python >nul 2>&1
if not errorlevel 1 (
  set "PYTHON_EXE=python"
  set "PYTHON_ARGS="
  goto check_python
)

echo.
echo Python 3.10 or newer was not found.
echo Install Python, then run start.bat again.
pause
exit /b 1

:check_python
"%PYTHON_EXE%" %PYTHON_ARGS% -c "import sys; raise SystemExit(sys.version_info < (3, 10))" >nul 2>&1
if errorlevel 1 goto python_too_old

"%PYTHON_EXE%" %PYTHON_ARGS% -c "import flask, openpyxl" >nul 2>&1
if errorlevel 1 goto missing_dependencies

"%PYTHON_EXE%" %PYTHON_ARGS% app.py %*
set "APP_EXIT_CODE=%ERRORLEVEL%"
if "%APP_EXIT_CODE%"=="0" exit /b 0
if "%APP_EXIT_CODE%"=="10" goto instance_race

echo.
echo Application stopped with exit code %APP_EXIT_CODE%.
echo Review the error above for the actual cause.
pause
exit /b %APP_EXIT_CODE%

:already_running
echo WeChat Ledger is already running at %APP_URL%
start "" "%APP_URL%"
exit /b 0

:port_in_use
echo.
echo Port 8765 is being used by another program.
echo Close that program or run: start.bat --port 8766
pause
exit /b 2

:instance_race
if "%HAS_ARGS%"=="1" (
  echo WeChat Ledger is already running or starting in another window.
  exit /b 10
)
powershell.exe -NoProfile -NonInteractive -Command "$deadline = (Get-Date).AddSeconds(10); do { try { $health = Invoke-RestMethod -Uri '%APP_URL%/health' -TimeoutSec 1; if ($health.status -eq 'ok') { exit 0 } } catch {}; Start-Sleep -Milliseconds 200 } while ((Get-Date) -lt $deadline); exit 1" >nul 2>&1
if not errorlevel 1 goto already_running
echo.
echo Another instance is starting, but it did not become ready within 10 seconds.
pause
exit /b 10

:python_too_old
echo.
echo The selected Python is unavailable or older than Python 3.10:
echo "%PYTHON_EXE%" %PYTHON_ARGS%
pause
exit /b 1

:missing_dependencies
echo.
echo Required packages are missing for this Python interpreter:
echo "%PYTHON_EXE%" %PYTHON_ARGS%
echo Install them with:
echo "%PYTHON_EXE%" %PYTHON_ARGS% -m pip install -r requirements.txt
pause
exit /b 1
