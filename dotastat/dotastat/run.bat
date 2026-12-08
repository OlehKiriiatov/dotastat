@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py) || (set PY=python)
echo Устанавливаю зависимости...
%PY% -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo Не получилось. Установи Python с python.org и поставь галочку "Add Python to PATH".
  pause
  exit /b
)
start "" cmd /c "timeout /t 3 >nul & start http://127.0.0.1:5000"
echo Сайт запущен: http://127.0.0.1:5000 ^(не закрывай это окно^)
%PY% app.py
pause
