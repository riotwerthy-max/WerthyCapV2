FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir --pre --upgrade "yt-dlp[default]" \
    && deno --version \
    && ffmpeg -version | head -n 1 \
    && python -c "import aiogram, aiohttp, aiosqlite, numpy, yt_dlp; print('yt-dlp version:', yt_dlp.version.__version__)"

COPY bot.py clipper.py database.py ./

CMD ["python", "bot.py"]
