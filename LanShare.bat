@echo off
title LanShare
set "SCRIPT=%~dp0LanShare\lanshare.py"
where py >NUL 2>&1
if %errorlevel%==0 (
  py "%SCRIPT%" %*
) else (
  python "%SCRIPT%" %*
)
if errorlevel 9009 (
  echo.
  echo Python is not installed. Get it from https://www.python.org/downloads/
  echo During install, tick "Add python.exe to PATH".
  pause
  exit /b
)
if errorlevel 1 (
  echo.
  echo LanShare stopped because of the error above.
  pause
)
