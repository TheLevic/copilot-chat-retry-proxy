@echo off
rem Installs or manages the proxy for the current user. No admin rights needed.
rem Finds Python 3.9+ or downloads a private copy, then runs install.py.
setlocal EnableExtensions DisableDelayedExpansion
set "PY="
set "PRIVATE=%LOCALAPPDATA%\copilot-retry-proxy\python"
rem Keep the py launcher from installing a Python by itself.
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
rem Set USE_PRIVATE_PYTHON=1 to ignore the Pythons on this PC.
if defined USE_PRIVATE_PYTHON goto private

for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do call :try "%%P"
if not defined PY for /f "delims=" %%P in ('where python.exe 2^>nul') do call :try "%%P"
if not defined PY for %%K in (HKCU\Software\Python HKLM\Software\Python) do (
    for /f "tokens=2,*" %%A in ('reg query %%K /s /v ExecutablePath 2^>nul ^| findstr /i "REG_SZ"') do call :try "%%B"
)
:private
if not defined PY call :try "%PRIVATE%\python.exe"
if not defined PY call :download
if not defined PY goto nopython

rem Started without a command, probably by a double-click: keep the window open at the end.
set "PAUSE="
if "%~1"=="" if not defined CI set "PAUSE=--pause"
rem The goto fails on purpose, which ends this script before Python runs. That way Python's exit
rem code is passed on, and an uninstall can delete this file. npm's launchers do the same.
endlocal & goto #_undefined_# 2>nul || title %COMSPEC% & "%PY%" "%~dp0install.py" %* %PAUSE%

:nopython
echo.
echo Python 3.9 or later is needed and couldn't be set up automatically.
echo Install it from https://www.python.org/downloads/ (no admin needed) and run this again.
if "%~1"=="" if not defined CI pause
exit /b 1

:try
if defined PY exit /b 0
if not exist "%~1" exit /b 0
rem Skips the Microsoft Store's Python, which redirects files written to AppData.
"%~1" -c "import ssl, http.server, sys; sys.exit(sys.version_info < (3, 9) or 'windowsapps' in sys.base_prefix.lower())" >nul 2>nul
if not errorlevel 1 set "PY=%~1"
exit /b 0

:download
set "VER=3.14.11"
set "ARCH=amd64"
set "HASH=52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"
if /i "%PROCESSOR_ARCHITECTURE%"=="ARM64" (
    set "ARCH=arm64"
    set "HASH=e3468b4af2bec7dd6390a271f347213b1a18658b0bf33a9d2b73554a2fba536e"
)
set "ZIP=%TEMP%\copilot-retry-proxy-python.zip"
echo Python wasn't found. Downloading a private copy of Python %VER% from python.org...
"%SystemRoot%\System32\curl.exe" -fsSL -o "%ZIP%" "https://www.python.org/ftp/python/%VER%/python-%VER%-embed-%ARCH%.zip"
if errorlevel 1 exit /b 1
"%SystemRoot%\System32\certutil.exe" -hashfile "%ZIP%" SHA256 | findstr /i /x "%HASH%" >nul
if errorlevel 1 (
    echo The download doesn't match its expected hash, so it won't be used.
    del "%ZIP%"
    exit /b 1
)
if not exist "%PRIVATE%" mkdir "%PRIVATE%"
"%SystemRoot%\System32\tar.exe" -xf "%ZIP%" -C "%PRIVATE%"
del "%ZIP%"
call :try "%PRIVATE%\python.exe"
exit /b 0
