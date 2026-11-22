@echo off
setlocal
cd /d "%~dp0"

if not exist "dist\CoinPokerHandSaver.exe" (
  echo Run build.bat first.
  exit /b 1
)

echo Installing auto-start at login...
"dist\CoinPokerHandSaver.exe" install-autostart

echo Starting hand saver (hidden in tray)...
start "" "dist\CoinPokerHandSaver.exe" run --hidden

echo.
echo Done. Look for the green "H" icon in the system tray.
echo Hands will be saved to %USERPROFILE%\coinpoker-handsaver\
endlocal
