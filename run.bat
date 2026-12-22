@echo off
REM Windows start, later for the desktop
if not exist .venv (
    python -m venv .venv
    call .venv\Scripts\activate.bat
    pip install -r requirements.txt
) else (
    call .venv\Scripts\activate.bat
)
REM Without arguments the interface starts, with "probe" the diagnostic run.
if /i not "%~1"=="probe" (
    python -m lumixremote.app
    exit /b
)
REM shift does not change %*, so what follows "probe" is collected by hand.
set "ARGS="
:next
shift
if "%~1"=="" goto run
set ARGS=%ARGS% %1
goto next
:run
python -m lumixremote.probe%ARGS%
