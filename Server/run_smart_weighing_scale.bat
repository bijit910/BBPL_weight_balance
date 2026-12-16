@echo off
setlocal EnableExtensions
title Bengal Bev Smart Weighing Scale
rem =====================================================================
rem  Smart Weighing Scale - launcher for v8.py
rem
rem  Put this file in the same folder as v8.py and license_prompt.py
rem  (folder name should be: bengalbevsmartweighingscalebottle).
rem
rem  First run : creates a private Python environment (.venv), installs the
rem              packages v8.py needs, opens Windows Firewall for port 5000.
rem  Next runs : just starts the app.
rem  Re-run setup any time with:  run_smart_weighing_scale.bat /setup
rem =====================================================================

rem ---------------- Settings (edit if needed) ----------------
rem  1 = no console window (pythonw), 0 = keep console to see Flask/errors
set "HIDE_CONSOLE=0"
rem  Must match DB_PATH in v8.py and license_prompt.py
set "DB_DIR=D:\bengalbevsmartweighingscalebottle"
rem  v8.py starts the licence prompt with a path relative to the PARENT folder
set "APP_FOLDER=bengalbevsmartweighingscalebottle"
set "FW_RULE=Smart Weighing Scale TCP 5000"
rem ------------------------------------------------------------

set "APP_DIR=%~dp0"
set "VENV=%APP_DIR%.venv"
set "VPY=%VENV%\Scripts\python.exe"
set "MARKER=%VENV%\deps_installed.txt"

cd /d "%APP_DIR%"

if /i "%~1"=="/setup" if exist "%MARKER%" del "%MARKER%"

echo.
echo  Bengal Bev Smart Weighing Scale
echo  -------------------------------

rem ---------------- 1. App files ----------------
if not exist "%APP_DIR%v8.py" goto :err_v8
if not exist "%APP_DIR%license_prompt.py" echo  [warn] license_prompt.py not found next to v8.py - the licence window cannot open.

rem v8.py loads the logo from  assets\emc-logo.png  (next to v8.py)
if not exist "%APP_DIR%assets" mkdir "%APP_DIR%assets"
if not exist "%APP_DIR%assets\emc-logo.png" if exist "%APP_DIR%emc-logo.png" copy /y "%APP_DIR%emc-logo.png" "%APP_DIR%assets\emc-logo.png" >nul
if not exist "%APP_DIR%assets\emc-logo.png" echo  [warn] assets\emc-logo.png missing - app will run without the logo.

rem ---------------- 2. Database folder ----------------
if exist "%DB_DIR%\" goto :db_ok
mkdir "%DB_DIR%" >nul 2>&1
if not exist "%DB_DIR%\" goto :err_db
echo  Created database folder %DB_DIR%
:db_ok

rem Export to PDF needs reportlab; add it once to an environment set up before PDF export existed
if not exist "%MARKER%" goto :reportlab_ok
if not exist "%VPY%" goto :reportlab_ok
"%VPY%" -c "import reportlab" >nul 2>&1
if not errorlevel 1 goto :reportlab_ok
echo  Installing reportlab for PDF export...
"%VPY%" -m pip install --disable-pip-version-check reportlab
if errorlevel 1 echo  [warn] Could not install reportlab - Export to PDF will not work until it is installed.
:reportlab_ok

rem ---------------- 3. One-time setup ----------------
if exist "%MARKER%" if exist "%VPY%" goto :launch

echo.
echo  First-time setup - this needs internet and takes a minute or two...

if exist "%VPY%" goto :have_venv

set "PY="
py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys" >nul 2>&1 && set "PY=python"
if not defined PY goto :err_python

echo  Creating Python environment...
%PY% -m venv "%VENV%"
if errorlevel 1 goto :err_venv

:have_venv
"%VPY%" -c "import tkinter" >nul 2>&1
if errorlevel 1 goto :err_tk

echo  Installing packages: flask, pandas, openpyxl, pillow, ttkbootstrap, reportlab...
"%VPY%" -m pip install --disable-pip-version-check flask pandas openpyxl pillow ttkbootstrap reportlab
if errorlevel 1 goto :err_pip

rem ---- Firewall: the WT32 board posts weights to this PC on TCP 5000 ----
netsh advfirewall firewall show rule name="%FW_RULE%" >nul 2>&1
if not errorlevel 1 goto :fw_done
net session >nul 2>&1
if errorlevel 1 goto :fw_noadmin
netsh advfirewall firewall add rule name="%FW_RULE%" dir=in action=allow protocol=TCP localport=5000 remoteip=localsubnet profile=any >nul
echo  Firewall rule added for TCP 5000 (local network only).
goto :fw_done
:fw_noadmin
echo  [warn] Not running as Administrator, so the firewall rule for port 5000 was not added.
echo         If the weighing board cannot reach this PC, right-click this file and choose
echo         "Run as administrator" once with the /setup option.
:fw_done

echo installed %DATE% %TIME%> "%MARKER%"
echo  Setup complete.

rem ---------------- 4. Launch ----------------
:launch
for %%I in ("%APP_DIR:~0,-1%") do set "CUR_FOLDER=%%~nxI"
if /i not "%CUR_FOLDER%"=="%APP_FOLDER%" echo  [warn] This folder is named "%CUR_FOLDER%", not "%APP_FOLDER%" - the licence prompt (only needed when the licence expires) will not be found.

rem Start from the parent folder: v8.py runs  python bengalbevsmartweighingscalebottle/license_prompt.py
rem  relative to the working directory. Venv first on PATH so that "python" is the venv one.
pushd "%APP_DIR%.."
set "PATH=%VENV%\Scripts;%PATH%"

echo.
echo  Starting the app...  (Flask server listens on port 5000)
if "%HIDE_CONSOLE%"=="1" goto :launch_hidden

"%VPY%" "%APP_DIR%v8.py"
set "RC=%ERRORLEVEL%"
popd
if not "%RC%"=="0" goto :crashed
goto :eof

:launch_hidden
start "" "%VENV%\Scripts\pythonw.exe" "%APP_DIR%v8.py"
popd
goto :eof

rem ---------------- Errors ----------------
:crashed
echo.
echo  The app stopped with error code %RC%. See the messages above.
pause
exit /b %RC%

:err_v8
echo.
echo  [error] v8.py was not found in %APP_DIR%
echo          Put this .bat file in the same folder as v8.py.
pause
exit /b 1

:err_db
echo.
echo  [error] Cannot create the database folder %DB_DIR%
echo          v8.py stores scale.db there. Make sure drive D: exists, or change DB_PATH
echo          in v8.py and license_prompt.py plus DB_DIR at the top of this file.
pause
exit /b 1

:err_python
echo.
echo  [error] Python 3 was not found.
echo          Install it from https://www.python.org/downloads/windows/
echo          and tick "Add python.exe to PATH" (keep "tcl/tk and IDLE" selected), then run this again.
pause
exit /b 1

:err_venv
echo.
echo  [error] Could not create the Python environment in %VENV%
pause
exit /b 1

:err_tk
echo.
echo  [error] This Python has no Tkinter. Re-run the Python installer, choose Modify,
echo          and enable "tcl/tk and IDLE". Then delete the .venv folder and run this again.
pause
exit /b 1

:err_pip
echo.
echo  [error] Package installation failed. Check the internet connection and run:
echo          run_smart_weighing_scale.bat /setup
pause
exit /b 1
