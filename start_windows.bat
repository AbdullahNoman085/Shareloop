@echo off
setlocal
set "SHARELOOP_START_EXIT="
rem Use the folder containing this file, including paths with spaces.
pushd "%~dp0"
if errorlevel 1 goto folder_error
if not exist "run_shareloop.py" goto missing_files

rem Try the existing environment, default Python and other installed versions.
if exist ".venv\Scripts\python.exe" call :try_python ".venv\Scripts\python.exe"
if defined SHARELOOP_START_EXIT goto finished
call :try_python py -3
if defined SHARELOOP_START_EXIT goto finished
call :try_python python
if defined SHARELOOP_START_EXIT goto finished
call :try_python py -3.12
if defined SHARELOOP_START_EXIT goto finished
call :try_python py -3.13
if defined SHARELOOP_START_EXIT goto finished
call :try_python py -3.11
if defined SHARELOOP_START_EXIT goto finished
call :try_python py -3.14
if defined SHARELOOP_START_EXIT goto finished
call :try_python py -3.15
if defined SHARELOOP_START_EXIT goto finished

echo Python 3.11 or later could not be found.
echo Install it from https://www.python.org/downloads/windows/ and try again.
set "SHARELOOP_START_EXIT=1"
goto finished

:try_python
%* -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if errorlevel 1 exit /b 0
%* run_shareloop.py
set "SHARELOOP_START_EXIT=%ERRORLEVEL%"
exit /b 0

:missing_files
echo Right-click the ZIP and choose Extract All first.
echo Run start_windows.bat inside the complete extracted project folder.
set "SHARELOOP_START_EXIT=1"
goto finished

:folder_error
echo The project folder could not be opened. Extract the ZIP and try again.
pause
exit /b 1

:finished
if "%SHARELOOP_START_EXIT%"=="0" goto done
echo.
echo If setup failed, send startup.log from this project folder.
pause

:done
popd
exit /b %SHARELOOP_START_EXIT%
