@echo off
setlocal
cd /d "%~dp0"

python -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo PyInstaller is not installed.
    echo Install it once with:  python -m pip install pyinstaller
    pause
    exit /b 1
)

python -m PyInstaller --noconfirm --clean --onefile --windowed --name SpiritCityTrainer spirit_city_trainer.py
if errorlevel 1 (
    echo Build failed.
    pause
    exit /b 1
)

echo Done! Output: dist\SpiritCityTrainer.exe
pause
endlocal
