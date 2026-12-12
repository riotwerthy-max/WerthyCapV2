#!/usr/bin/env bash
# Запуск на Linux / VPS без Docker
set -e
cd "$(dirname "$0")"
command -v ffmpeg >/dev/null || { sudo apt update && sudo apt install -y ffmpeg python3-venv curl unzip; }
command -v deno >/dev/null || [ -x "$HOME/.deno/bin/deno" ] || curl -fsSL https://deno.land/install.sh | sh -s -- -y
export PATH="$HOME/.deno/bin:$PATH"
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -U pip
pip install -q -U -r requirements.txt
[ -f .env ] || { cp .env.example .env; echo "Впиши BOT_TOKEN в файл .env и запусти снова"; exit 1; }
exec python bot.py
