@echo off
setlocal
rem Installs LanShare for this Windows user: copies this folder to %LOCALAPPDATA%\Programs\LanShare,
rem adds LanShare to the Desktop and Start menu, and starts it. Run it again to update; your name is kept.
set "SRC=%~dp0"
set "DEST=%LOCALAPPDATA%\Programs\LanShare"
set "LINKS="
set "RUNARGS="
if defined LANSHARE_TEST (
  set "DEST=%LANSHARE_TEST%\app"
  set "LINKS=%LANSHARE_TEST%\links"
  set "RUNARGS=--port 41950 --no-browser"
)
if not exist "%SRC%python\pythonw.exe" (
  echo Please unzip LanShare first, then run Install LanShare.bat from the unzipped folder.
  pause
  exit /b 1
)
echo Installing LanShare to "%DEST%" ...
if defined LANSHARE_TEST goto copy
rem Close a LanShare that is already running (older versions too) so its files can be replaced.
powershell -NoProfile -Command "foreach($p in 41817,41819,41821){ try { Invoke-WebRequest -UseBasicParsing -Method Post -TimeoutSec 2 ('http://127.0.0.1:'+$p+'/api/quit') | Out-Null } catch {} }"
timeout /t 2 /nobreak >nul
:copy
robocopy "%SRC%." "%DEST%" /E /XF settings.json lanshare.port lanshare.log history.json partials.json "Install LanShare.bat" /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
  echo Copying failed. Close LanShare and try again.
  pause
  exit /b 1
)
if exist "%DEST%\settings.json" goto links
set "NAME=%COMPUTERNAME%"
if not defined LANSHARE_TEST set /p "NAME=Name other devices will see for this laptop [%COMPUTERNAME%]: "
"%DEST%\python\python.exe" -c "import json,sys; json.dump({'name': ' '.join(sys.argv[1].split())[:40] or 'Laptop'}, open(sys.argv[2], 'w', encoding='utf-8'))" "%NAME%" "%DEST%\settings.json"
:links
powershell -NoProfile -Command "$d=$env:DEST; $q=[char]34; $dirs=@([Environment]::GetFolderPath('Desktop'),[Environment]::GetFolderPath('Programs')); if($env:LINKS){ New-Item -ItemType Directory -Force $env:LINKS | Out-Null; $dirs=@($env:LINKS) }; $s=New-Object -ComObject WScript.Shell; foreach($f in $dirs){ $l=$s.CreateShortcut((Join-Path $f 'LanShare.lnk')); $l.TargetPath=(Join-Path $d 'python\pythonw.exe'); $l.Arguments=$q+(Join-Path $d 'lanshare.py')+$q; $l.WorkingDirectory=$d; $l.IconLocation=(Join-Path $d 'lanshare.ico'); $l.Description='Share files with your devices on this Wi-Fi'; $l.Save() }"
start "" "%DEST%\python\pythonw.exe" "%DEST%\lanshare.py" %RUNARGS%
echo.
echo LanShare is installed and running. Open it any time from the LanShare icon on the Desktop or Start menu.
echo If Windows asks about the firewall, click Allow (Private networks).
if not defined LANSHARE_TEST pause
