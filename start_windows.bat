@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .env (
  echo Не найден файл .env! Скопируй .env.example в .env и заполни ключи.
  pause
  exit /b 1
)
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 bot.py
) else (
  python bot.py
)
if errorlevel 1 pause
