@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Winter Clip Bot

where python >nul 2>nul || (echo [!] Установи Python 3.11+ с python.org и поставь галочку "Add to PATH" & pause & exit /b)
where ffmpeg >nul 2>nul || (
  echo [*] Ставлю ffmpeg...
  winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
  echo [!] ffmpeg установлен. Закрой это окно и запусти start_windows.bat ещё раз.
  pause & exit /b
)
where deno >nul 2>nul || (
  echo [*] Ставлю Deno - он нужен yt-dlp для YouTube...
  winget install -e --id DenoLand.Deno --accept-source-agreements --accept-package-agreements
  echo [!] Deno установлен. Закрой это окно и запусти start_windows.bat ещё раз.
  pause & exit /b
)

if not exist .venv python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install -q -U pip
echo [*] Обновляю yt-dlp и зависимости (YouTube часто всё меняет, свежая версия = меньше ошибок)...
pip install -q -U -r requirements.txt

if not exist .env (
  copy .env.example .env >nul
  echo [!] Открываю .env - впиши BOT_TOKEN, сохрани файл и закрой блокнот.
  notepad .env
)
python bot.py
pause
