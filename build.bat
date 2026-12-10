@echo off
setlocal
cd /d "%~dp0"

echo === Installing build dependencies ===
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 goto fail

echo === Building standalone exe ===
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name "CoinPokerHandSaver" --hidden-import "pystray._win32" --hidden-import "pynput.keyboard._win32" --hidden-import "pynput.mouse._win32" --hidden-import "PIL.Image" --hidden-import "win32gui" --hidden-import "win32con" --hidden-import "websockets.sync.client" --hidden-import "tkinter" --hidden-import "tkinter.simpledialog" --hidden-import "tkinter.filedialog" --hidden-import "tkinter.ttk" --collect-submodules pystray main.py
if errorlevel 1 goto fail

echo.
echo Build complete: dist\CoinPokerHandSaver.exe
echo Copy that single file wherever you like on the Windows PC.
endlocal
exit /b 0

:fail
echo.
echo BUILD FAILED.
endlocal
exit /b 1
