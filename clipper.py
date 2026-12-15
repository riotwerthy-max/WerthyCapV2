"""
❄️ Winter Clip Bot — движок нарезки.

Скачивает видео (YouTube / Rutube / VK Video / Dzen и ещё 1000+ сайтов через yt-dlp),
находит самые интересные моменты и режет их на клипы для TikTok / YouTube Shorts / Reels.

Как выбираются моменты:
 1. YouTube «Самые популярные фрагменты» (Most replayed / heatmap) — места,
    которые люди пересматривают чаще всего.
 2. Если heatmap нет (новое видео, Rutube, VK и т.д.) — анализ звука:
    ищем самые громкие/«взрывные» куски (крики, смех, музыка, экшен).
"""
from __future__ import annotations

import asyncio
import glob
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import aiohttp

log = logging.getLogger("clipper")

FFMPEG = os.getenv("FFMPEG_BIN", "ffmpeg")

# Размеры выходного видео для разных режимов
FORMATS = {
    # 9:16, вся картинка 16:9 по центру + размытый фон сверху/снизу (ничего не обрезается)
    "blur": (720, 1280),
    # 9:16 на весь экран, центр кадра обрезается по бокам
    "crop": (720, 1280),
    # классический горизонтальный 16:9
    "wide": (1920, 1080),
}


@dataclass
class Moment:
    start: float
    end: float
    score: float      # 0..1
    source: str       # "heatmap" | "audio" | "even"

    @property
    def duration(self) -> float:
        return self.end - self.start


class DownloadError(Exception):
    """Понятная пользователю ошибка скачивания."""


# ----------------------------------------------------------------------------
# Скачивание
# ----------------------------------------------------------------------------

# Сначала используем актуальные клиенты yt-dlp по умолчанию.
# Дополнительные резервные клиенты — встроенный плеер и iOS Producer.
PLAYER_CLIENT_SETS = [None, ["mweb"], ["tv"], ["web_embedded"], ["ios_producer"]]

# Временный backoff для сетевых маршрутов, которые уже зависали на этом хосте.
_PROXY_COOLDOWNS: dict[str, float] = {}
_PROXY_BACKOFF_SECONDS = 240


def _proxy_route_key(proxy: Optional[str], url: str) -> Optional[str]:
    if not proxy:
        return None
    match = re.match(r"https?://([^/:]+)", url, re.IGNORECASE)
    host = match.group(1).lower() if match else "unknown"
    return f"{proxy}|{host}"


def _ffmpeg_location() -> Optional[str]:
    if os.path.sep in FFMPEG or (os.path.altsep and os.path.altsep in FFMPEG):
        return FFMPEG
    found = shutil.which(FFMPEG)
    return found


def _ytdlp_once(url: str, workdir: Path, proxy: Optional[str], clients, cookies: Optional[str],
                max_duration: int, progress: Callable[[float, str], None]) -> tuple[dict, Path]:
    import yt_dlp  # импорт здесь, чтобы модуль работал и без yt-dlp при тестах

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            if total:
                progress(min(done / total, 1.0), "download")
            else:
                fragment_index = d.get("fragment_index") or 0
                fragment_count = d.get("fragment_count") or 0
                if fragment_count:
                    progress(min(fragment_index / fragment_count, 0.99), "download")
                else:
                    progress(0.0, "download")
        elif d.get("status") == "finished":
            progress(1.0, "download")

    opts = {
        "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
        "format_sort": ["res:1080", "vcodec:h264", "acodec:aac"],
        "merge_output_format": "mp4",
        "outtmpl": str(workdir / "source.%(ext)s"),
        "noplaylist": True,
        "playlist_items": "1",
        "quiet": True,
        "no_warnings": True,
        # Не отключаем Deno: yt-dlp использует его для JS challenge solver.
        "cachedir": False,
        "noprogress": True,
        "retries": 0,
        "fragment_retries": 1,
        "extractor_retries": 0,
        "concurrent_fragment_downloads": 8,
        "socket_timeout": 7,
        "geo_bypass": True,
        "progress_hooks": [hook],
    }
    loc = _ffmpeg_location()
    if loc:
        opts["ffmpeg_location"] = loc
    if proxy:
        opts["proxy"] = proxy
    if cookies and os.path.exists(cookies):
        opts["cookiefile"] = cookies
    if clients:
        opts["extractor_args"] = {"youtube": {"player_client": clients}}

    with yt_dlp.YoutubeDL(opts) as ydl:
        progress(0.0, "prepare")
        extract_started = time.perf_counter()
        info = ydl.extract_info(url, download=False)
        log.info("Получение метаданных заняло %.1f сек.", time.perf_counter() - extract_started)
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                raise DownloadError("Это пустой плейлист — пришли ссылку на конкретное видео.")
            info = entries[0]
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise DownloadError("Это прямой эфир 🔴 — дождись, когда он закончится и станет обычным видео.")
        dur = info.get("duration") or 0
        if max_duration and dur and dur > max_duration:
            raise DownloadError(f"Видео слишком длинное ({fmt_time(dur)}). Лимит: {fmt_time(max_duration)}.")
        progress(0.0, "download")
        download_started = time.perf_counter()
        info = ydl.process_ie_result(info, download=True)

    files = [Path(p) for p in glob.glob(str(workdir / "source.*"))
             if not p.endswith((".part", ".ytdl", ".json"))]
    if not files:
        raise DownloadError("Файл не скачался 🥶")
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    log.info("Скачивание завершено за %.1f сек.; файл %.1f МБ.",
             time.perf_counter() - download_started, files[0].stat().st_size / 1024 / 1024)
    return info, files[0]


def explain_error(text: str) -> str:
    t = text.lower()
    if "sign in to confirm" in t or "not a bot" in t:
        return ("YouTube отклонил запрос с серверного подключения. Это ограничение YouTube, "
                "и прокси не гарантирует доступ. Попробуй общедоступное видео с другой платформой.")
    if "private video" in t:
        return "Это приватное видео 🔒 — его нельзя скачать."
    if re.search(r"\bage\b", t) and ("confirm" in t or "restricted" in t):
        return "YouTube требует подтверждения возраста. Бот не может пройти эту проверку за пользователя. Выбери общедоступное видео или ссылку с другой платформы."
    if "video unavailable" in t or "not available" in t:
        return "Видео недоступно (удалено или заблокировано в регионе). Попробуй с PROXY из другой страны."
    if "failed to extract any player response" in t:
        return ("YouTube не отдал данные плеера. Это может быть временное ограничение "
                "или сбой ответа YouTube. Попробуй позже либо общедоступное видео с другой платформы.")
    if "unsupported url" in t:
        return "Этот сайт не поддерживается 😔 Пришли ссылку на YouTube, Rutube, VK Video и т.п."
    if any(k in t for k in ("timed out", "timeout", "connection", "network is unreachable",
                             "getaddrinfo", "errno", "reset by peer", "403", "ssl")):
        return ("Не достучался до сайта 🌨 — похоже, YouTube заблокирован/замедлен. "
                "Включи PROXY в .env (WARP / свой VPN-клиент) или запусти бота на зарубежном сервере.")
    if "429" in t or "too many requests" in t or "rate limit" in t:
        return "Сайт временно ограничил скачивание (HTTP 429). Подожди немного или настрой PROXY в Render."
    if "javascript" in t and ("runtime" in t or "challenge" in t or "deno" in t):
        return "YouTube требует JavaScript-проверку. Проверь обновление yt-dlp и наличие Deno в Render."
    if "requested format is not available" in t:
        return "Сайт не отдал подходящий формат видео. Попробуй другую ссылку или качество исходника."
    detail = re.sub(r"https?://\S+", "[ссылка]", text).replace("\n", " ").strip()
    detail = detail[:350] or "Сайт не сообщил подробности."
    return "Не получилось скачать видео 🥶\nПодробности: " + detail


async def download_video(url: str, workdir: Path, *, proxies: list[Optional[str]], cookies: Optional[str],
                         max_duration: int, cobalt_url: Optional[str], cobalt_key: Optional[str],
                         progress: Callable[[float, str], None]) -> tuple[dict, Path]:
    """Пробует yt-dlp; при YouTube anti-bot challenge переходит к Cobalt, если он настроен."""
    is_youtube = bool(re.search(r"(youtube\.com|youtu\.be)", url, re.IGNORECASE))
    client_sets = PLAYER_CLIENT_SETS if is_youtube else [None]
    last_err = ""
    anti_bot_block = False
    proxy_payment_failed = False

    loop = asyncio.get_running_loop()
    # Для Rutube/VK/Dzen сначала пробуем прямой маршрут; прокси остаются резервом.
    # Для YouTube сохраняем прокси-приоритет, так как прямой доступ часто блокируется.
    candidates = list(proxies)
    if not is_youtube and None not in candidates:
        candidates.append(None)
    if not is_youtube:
        candidates.sort(key=lambda candidate: candidate is not None)
    active_proxies = []
    for candidate in candidates:
        route_key = _proxy_route_key(candidate, url)
        if route_key and _PROXY_COOLDOWNS.get(route_key, 0.0) > loop.time():
            log.info("Пропускаю временно медленный прокси для этого сайта")
            continue
        active_proxies.append(candidate)

    for proxy_index, proxy in enumerate(active_proxies, 1):
        progress(0.0, "connect")
        log.info("Источник подключения %d/%d: %s", proxy_index, len(active_proxies),
                 "прокси" if proxy else "напрямую")
        for client_index, clients in enumerate(client_sets, 1):
            for pattern in glob.glob(str(workdir / "source.*")):
                try:
                    os.remove(pattern)
                except OSError:
                    pass
            try:
                log.info("yt-dlp попытка %d/%d: proxy=%s clients=%s",
                         client_index, len(client_sets), bool(proxy), clients)
                return await asyncio.to_thread(
                    _ytdlp_once, url, workdir, proxy, clients, cookies, max_duration, progress
                )
            except DownloadError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
                log.warning("yt-dlp попытка не удалась: %s", last_err[:300])
                low = last_err.lower()
                if proxy and ("402 payment required" in low or "tunnel connection failed: 402" in low):
                    route_key = _proxy_route_key(proxy, url)
                    if route_key:
                        _PROXY_COOLDOWNS[route_key] = loop.time() + 600
                    proxy_payment_failed = True
                    log.warning("Прокси отклонён провайдером: HTTP 402 Payment Required; пропускаю остальные профили этого прокси")
                    break
                if proxy and any(term in low for term in ("timed out", "timeout", "connection", "ssl", "unexpected eof", "reset by peer")):
                    route_key = _proxy_route_key(proxy, url)
                    if route_key:
                        _PROXY_COOLDOWNS[route_key] = loop.time() + _PROXY_BACKOFF_SECONDS
                if "sign in to confirm" in low or "not a bot" in low:
                    anti_bot_block = True
                    log.warning(
                        "YouTube отклонил подключение через текущий маршрут; "
                        "перехожу к следующему прокси, если он есть"
                    )
                    # Другие client-профили на том же IP обычно не помогают.
                    # Прерываем только цикл client-профилей, не список прокси.
                    break
                if any(k in low for k in (
                    "private video", "unsupported url", "has been removed",
                    "account associated with this video has been terminated",
                )):
                    raise DownloadError(explain_error(last_err))
            if anti_bot_block:
                break
        # Не прерываем список прокси после первой anti-bot блокировки:
        # следующий прокси может иметь другой выходной IP.

    if cobalt_url:
        try:
            log.info("Пробую резервный источник Cobalt после ошибки yt-dlp")
            path = await cobalt_download(url, workdir, cobalt_url, cobalt_key, progress)
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError("Cobalt вернул пустой файл")
            return {"title": "video", "webpage_url": url}, path
        except Exception as exc:  # noqa: BLE001
            log.warning("Резервный источник Cobalt не помог: %s", str(exc)[:300])
            last_err = f"{last_err}; Cobalt: {exc}" if last_err else str(exc)

    if proxy_payment_failed and "failed to extract any player response" in last_err.lower():
        raise DownloadError(
            "YouTube не вернул данные видео с прямого подключения, а провайдер прокси отклонил подключения "
            "с ошибкой 402 Payment Required. Проверь оплату/лимит прокси. Попробуй позже или пришли "
            "общедоступную ссылку с Rutube, VK Видео или Дзена."
        )
    if anti_bot_block and not cobalt_url:
        raise DownloadError(
            "YouTube заблокировал скачивание для этого серверного подключения. "
            "Резервный источник не подключён. Попробуй общедоступную ссылку с Rutube, VK Видео или Дзена."
        )
    raise DownloadError(explain_error(last_err))


async def get_video_info(url: str, *, proxies: list[Optional[str]], cookies: Optional[str],
                         max_duration: int,
                         progress: Callable[[float, str], None]) -> dict:
    """Получает метаданные и heatmap, не скачивая полный видеофайл."""
    import yt_dlp

    def run() -> dict:
        last_error: Optional[Exception] = None
        routes = list(proxies or [None])
        if None not in routes:
            routes.append(None)
        clients_to_try = PLAYER_CLIENT_SETS if re.search(r"(youtube\.com|youtu\.be)", url, re.I) else [None]
        for proxy in routes:
            for clients in clients_to_try:
                opts = {
                    "format": "bestaudio/best",
                    "noplaylist": True,
                    "quiet": True,
                    "no_warnings": True,
                    "cachedir": False,
                    "retries": 0,
                    "extractor_retries": 0,
                    "socket_timeout": 12,
                }
                if proxy:
                    opts["proxy"] = proxy
                if cookies and os.path.exists(cookies):
                    opts["cookiefile"] = cookies
                if clients:
                    opts["extractor_args"] = {"youtube": {"player_client": clients}}
                try:
                    progress(0.0, "prepare")
                    started = time.perf_counter()
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(url, download=False)
                    if info.get("_type") == "playlist":
                        entries = [item for item in (info.get("entries") or []) if item]
                        if not entries:
                            raise DownloadError("Это пустой плейлист — пришли ссылку на конкретное видео.")
                        info = entries[0]
                    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
                        raise DownloadError("Это прямой эфир 🔴 — дождись окончания трансляции.")
                    duration = float(info.get("duration") or 0)
                    if max_duration and duration and duration > max_duration:
                        raise DownloadError(
                            f"Видео слишком длинное ({fmt_time(duration)}). Лимит: {fmt_time(max_duration)}."
                        )
                    log.info("Получение метаданных заняло %.1f сек.", time.perf_counter() - started)
                    return info
                except DownloadError:
                    raise
                except Exception as exc:
                    last_error = exc
                    log.warning("Не удалось получить метаданные (proxy=%s, client=%s): %s",
                                bool(proxy), clients, str(exc)[:220])
        raise DownloadError(explain_error(str(last_error or "Не удалось получить данные видео.")))
    return await asyncio.to_thread(run)


async def download_audio_for_analysis(url: str, workdir: Path, *, proxies: list[Optional[str]],
                                      cookies: Optional[str],
                                      progress: Callable[[float, str], None]) -> Path:
    """Скачивает только аудиодорожку для поиска моментов — обычно намного меньше полного видео."""
    import yt_dlp

    def run() -> Path:
        last_error: Optional[Exception] = None
        routes = list(proxies or [None])
        if None not in routes:
            routes.append(None)
        clients_to_try = PLAYER_CLIENT_SETS if re.search(r"(youtube\.com|youtu\.be)", url, re.I) else [None]
        for proxy in routes:
            for clients in clients_to_try:
                for old in workdir.glob("analysis_audio.*"):
                    if old.is_file():
                        old.unlink(missing_ok=True)
                def hook(data):
                    if data.get("status") == "downloading":
                        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                        done = data.get("downloaded_bytes") or 0
                        if total:
                            progress(min(done / total, 0.99), "download")
                        elif data.get("fragment_count"):
                            progress(min(data.get("fragment_index", 0) / data["fragment_count"], 0.99), "download")
                opts = {
                    "format": "bestaudio/best",
                    "outtmpl": str(workdir / "analysis_audio.%(ext)s"),
                    "noplaylist": True,
                    "quiet": True,
                    "no_warnings": True,
                    "cachedir": False,
                    "retries": 1,
                    "fragment_retries": 1,
                    "concurrent_fragment_downloads": 8,
                    "socket_timeout": 15,
                    "progress_hooks": [hook],
                }
                if proxy:
                    opts["proxy"] = proxy
                if cookies and os.path.exists(cookies):
                    opts["cookiefile"] = cookies
                if clients:
                    opts["extractor_args"] = {"youtube": {"player_client": clients}}
                try:
                    started = time.perf_counter()
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        ydl.download([url])
                    files = [p for p in workdir.glob("analysis_audio.*")
                             if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
                    if not files:
                        raise RuntimeError("yt-dlp не создал аудиофайл")
                    result = max(files, key=lambda p: p.stat().st_size)
                    log.info("Аудио для анализа скачано за %.1f сек. (%.1f МБ).",
                             time.perf_counter() - started, result.stat().st_size / 1024 / 1024)
                    progress(1.0, "download")
                    return result
                except Exception as exc:
                    last_error = exc
                    log.warning("Не удалось скачать аудио (proxy=%s, client=%s): %s",
                                bool(proxy), clients, str(exc)[:220])
        raise DownloadError(explain_error(str(last_error or "Не удалось скачать аудио.")))
    return await asyncio.to_thread(run)


async def download_video_section(url: str, workdir: Path, start: float, end: float, index: int,
                                 *, proxies: list[Optional[str]], cookies: Optional[str],
                                 progress: Callable[[float, str], None]) -> Path:
    """Пробует получить только один нужный диапазон; yt-dlp/FFmpeg могут использовать HTTP range."""
    import yt_dlp
    from yt_dlp.utils import download_range_func

    def run() -> Path:
        last_error: Optional[Exception] = None
        routes = list(proxies or [None])
        if None not in routes:
            routes.append(None)
        clients_to_try = PLAYER_CLIENT_SETS if re.search(r"(youtube\.com|youtu\.be)", url, re.I) else [None]
        for proxy in routes:
            for clients in clients_to_try:
                for old in workdir.glob(f"section_{index:02d}.*"):
                    if old.is_file():
                        old.unlink(missing_ok=True)
                def hook(data):
                    if data.get("status") == "downloading":
                        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                        done = data.get("downloaded_bytes") or 0
                        if total:
                            progress(min(done / total, 0.99), "download")
                        elif data.get("fragment_count"):
                            progress(min(data.get("fragment_index", 0) / data["fragment_count"], 0.99), "download")
                # Один готовый видеопоток вместо отдельной загрузки видео+аудио:
                # на Render Free (512 MiB) объединение потоков часто убивает процесс по OOM.
                # Берём максимум 720p и не запускаем принудительное перекодирование на границах.
                progress(0.0, "download")
                log.info("Начинаю загрузку фрагмента %d (%.1f–%.1f сек.).", index, start, end)
                opts = {
                    "format": "best[height<=720][ext=mp4]/best[height<=720]/best",
                    "format_sort": ["res:720", "vcodec:h264", "acodec:aac"],
                    "download_ranges": download_range_func(None, [(max(0.0, start), max(start + 0.25, end))]),
                    "outtmpl": str(workdir / f"section_{index:02d}.%(ext)s"),
                    "noplaylist": True,
                    "quiet": True,
                    "no_warnings": True,
                    "cachedir": False,
                    "retries": 0,
                    "fragment_retries": 0,
                    "extractor_retries": 1,
                    "concurrent_fragment_downloads": 1,
                    "socket_timeout": 15,
                    "buffersize": 64 * 1024,
                    "progress_hooks": [hook],
                }
                ffmpeg_loc = _ffmpeg_location()
                if ffmpeg_loc:
                    opts["ffmpeg_location"] = ffmpeg_loc
                if proxy:
                    opts["proxy"] = proxy
                if cookies and os.path.exists(cookies):
                    opts["cookiefile"] = cookies
                if clients:
                    opts["extractor_args"] = {"youtube": {"player_client": clients}}
                try:
                    started = time.perf_counter()
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        ydl.download([url])
                    files = [p for p in workdir.glob(f"section_{index:02d}.*")
                             if p.is_file() and not p.name.endswith((".part", ".ytdl", ".json"))]
                    if not files:
                        raise RuntimeError("yt-dlp не создал файл выбранного фрагмента")
                    result = max(files, key=lambda p: p.stat().st_size)
                    log.info("Фрагмент %d скачан за %.1f сек. (%.1f МБ).",
                             index, time.perf_counter() - started, result.stat().st_size / 1024 / 1024)
                    return result
                except Exception as exc:
                    last_error = exc
                    log.warning("Не удалось скачать фрагмент %d (proxy=%s, client=%s): %s",
                                index, bool(proxy), clients, str(exc)[:220])
        raise RuntimeError(str(last_error or "Не удалось скачать выбранный фрагмент."))
    return await asyncio.to_thread(run)


async def cobalt_download(url: str, workdir: Path, api: str, key: Optional[str],
                          progress: Callable[[float, str], None]) -> Path:
    """Запасной путь: свой инстанс cobalt (github.com/imputnet/cobalt)."""
    import aiohttp

    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Api-Key {key}"
    payload = {"url": url, "videoQuality": "1080", "downloadMode": "auto", "youtubeVideoCodec": "h264"}
    timeout = aiohttp.ClientTimeout(total=None, sock_read=120)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(api.rstrip("/") + "/", json=payload, headers=headers) as r:
            data = await r.json(content_type=None)
        if data.get("status") not in ("tunnel", "redirect"):
            raise RuntimeError(f"cobalt: {data}")
        out = workdir / "source.mp4"
        async with s.get(data["url"]) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            with open(out, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 20):
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        progress(done / total, "download")
    return out


# ----------------------------------------------------------------------------
# Поиск моментов
# ----------------------------------------------------------------------------

def _overlaps(s: float, e: float, chosen: list[Moment], gap: float = 2.0) -> bool:
    return any(s < c.end + gap and e > c.start - gap for c in chosen)


def _place(center: float, length: float, duration: float, lead: float = 0.35) -> tuple[float, float]:
    """Клип начинается чуть раньше пика, чтобы момент «разгонялся»."""
    start = max(0.0, center - length * lead)
    end = min(duration, start + length)
    start = max(0.0, end - length)
    return start, end


def moments_from_heatmap(heatmap: list[dict], duration: float, length: float, count: int,
                         chosen: list[Moment]) -> list[Moment]:
    if not heatmap or duration <= 0:
        return []
    starts = np.array([float(h.get("start_time", 0)) for h in heatmap])
    ends = np.array([float(h.get("end_time", 0)) for h in heatmap])
    vals = np.array([float(h.get("value", 0)) for h in heatmap])
    if len(vals) < 3 or vals.max() <= 0:
        return []
    # лёгкое сглаживание, чтобы ловить «горки», а не одиночные шумные точки
    kernel = np.array([0.25, 0.5, 0.25])
    smooth = np.convolve(vals, kernel, mode="same")
    # первые секунды часто «популярны» просто потому что видео начинают смотреть — штрафуем
    centers = (starts + ends) / 2
    smooth = np.where(centers < min(20.0, duration * 0.03), smooth * 0.6, smooth)
    smooth = smooth / (smooth.max() or 1)

    out: list[Moment] = []
    for idx in np.argsort(-smooth):
        if len(chosen) + len(out) >= count or smooth[idx] < 0.35:
            break  # слабые места heatmap не берём — их добьёт анализ звука
        s, e = _place(centers[idx], length, duration)
        if _overlaps(s, e, chosen + out):
            continue
        out.append(Moment(s, e, float(smooth[idx]), "heatmap"))
    return out


async def audio_energy(path: Path, rate: int = 1000, *, progress: Optional[Callable[[float, str], None]] = None, duration: float = 0.0) -> np.ndarray:
    """Громкость по секундам потоково, без загрузки всей аудиодорожки в RAM."""
    analysis_started = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-nostdin", "-v", "error", "-threads", "1", "-i", str(path), "-vn", "-ac", "1",
        "-ar", str(rate), "-f", "s16le", "pipe:1",
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_task = asyncio.create_task(proc.stderr.read())
    bytes_per_second = rate * 2
    expected_bytes = int(bytes_per_second * duration) if duration > 0 else 0
    processed_bytes = 0
    last_report = 0.0
    buffer = bytearray()
    levels: list[float] = []
    async def consume_audio():
        nonlocal processed_bytes, last_report
        while True:
            chunk = await proc.stdout.read(256 * 1024)
            if not chunk:
                break
            buffer.extend(chunk)
            processed_bytes += len(chunk)
            whole = (len(buffer) // bytes_per_second) * bytes_per_second
            if whole:
                pcm = np.frombuffer(memoryview(buffer)[:whole], dtype=np.int16).reshape(-1, rate)
                rms = np.sqrt(np.mean(pcm.astype(np.float32) ** 2, axis=1) / (32768.0 ** 2) + 1e-10)
                levels.extend((20 * np.log10(rms + 1e-6)).tolist())
                del pcm
                del buffer[:whole]
            now = asyncio.get_running_loop().time()
            if progress and now - last_report >= 1.5:
                ratio = min(processed_bytes / expected_bytes, 0.99) if expected_bytes else 0.0
                progress(ratio, "analyze")
                last_report = now

    try:
        await asyncio.wait_for(consume_audio(), timeout=600)
        await proc.wait()
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        await stderr_task
        raise RuntimeError("Анализ аудио занял больше 10 минут. Попробуй видео короче.")
    if progress:
        progress(1.0, "analyze")
    err = await stderr_task
    if proc.returncode != 0:
        log.warning("ffmpeg audio analysis returned %s: %s", proc.returncode, err.decode("utf-8", "ignore")[-300:])
    log.info("Анализ аудио завершён за %.1f сек. (%.0f секунд исходника).",
             time.perf_counter() - analysis_started, duration)
    return np.asarray(levels, dtype=np.float32)


def moments_from_audio(db: np.ndarray, duration: float, length: float, count: int,
                       chosen: list[Moment]) -> list[Moment]:
    if db.size < 3:
        return []
    L = int(max(3, min(round(length), db.size)))
    z = (db - np.median(db)) / (np.std(db) + 1e-6)
    # «взрывность»: насколько громкость выросла относительно предыдущих секунд
    prev = np.convolve(db, np.ones(5) / 5, mode="same")
    burst = np.clip(db - np.roll(prev, 3), 0, None)
    burst = burst / (burst.max() or 1)
    per_sec = z + 1.5 * burst
    win = np.lib.stride_tricks.sliding_window_view(per_sec, L)
    score = win.mean(axis=1) + 0.4 * win.max(axis=1)
    # не берём самое начало/конец (интро и концовки «подписывайтесь»)
    edge = int(min(30, duration * 0.04))
    if score.size > 2 * edge + count:
        score[:edge] -= 10
        score[-edge:] -= 10
    norm = (score - score.min()) / ((score.max() - score.min()) or 1)

    out: list[Moment] = []
    for idx in np.argsort(-score):
        if len(chosen) + len(out) >= count:
            break
        s = float(idx)
        e = min(duration, s + length)
        s = max(0.0, e - length)
        if _overlaps(s, e, chosen + out):
            continue
        out.append(Moment(s, e, float(norm[idx]), "audio"))
    return out


def moments_even(duration: float, length: float, count: int, chosen: list[Moment]) -> list[Moment]:
    out: list[Moment] = []
    for k in range(count * 3):
        if len(chosen) + len(out) >= count:
            break
        center = duration * (k % count + 0.5) / count + (k // count) * length
        s, e = _place(center % max(duration, 1), length, duration, lead=0.5)
        if not _overlaps(s, e, chosen + out, gap=0):
            out.append(Moment(s, e, 0.3, "even"))
    return out


async def find_moments(info: dict, path: Path, duration: float, length: float, count: int,
                       progress: Optional[Callable[[float, str], None]] = None) -> list[Moment]:
    length = float(min(length, max(5.0, duration / max(count, 1))))
    chosen: list[Moment] = []
    chosen += moments_from_heatmap(info.get("heatmap") or [], duration, length, count, chosen)
    if len(chosen) < count:
        if progress:
            progress(0.0, "analyze")
        db = await audio_energy(path, progress=progress, duration=duration)
        chosen += moments_from_audio(db, duration, length, count, chosen)
    if len(chosen) < count:
        chosen += moments_even(duration, length, count, chosen)
    chosen.sort(key=lambda m: -m.score)
    if progress:
        progress(1.0, "analyze")
    return chosen[:count]


async def probe_duration(path: Path) -> float:
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-nostdin", "-hide_banner", "-i", str(path), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err.decode("utf-8", "ignore"))
    if not m:
        return 0.0
    h, mi, s = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(s)


# ----------------------------------------------------------------------------
# Рендер клипа
# ----------------------------------------------------------------------------

def _filter(mode: str) -> str:
    w, h = FORMATS[mode]
    if mode == "blur":
        return (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=120:214:force_original_aspect_ratio=increase,crop=120:214,"
            f"boxblur=4:1,eq=brightness=-0.06,scale={w}:{h}[bgb];"
            f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[fgs];"
            "[bgb][fgs]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[v]"
        )
    if mode == "crop":
        return (f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                "setsar=1,format=yuv420p[v]")
    return (f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[v]")


async def _run_ffmpeg(args: list[str]) -> None:
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-nostdin", "-threads", "2", "-filter_threads", "2", "-filter_complex_threads", "2", *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg: " + err.decode("utf-8", "ignore")[-800:])


async def _has_audio(path: Path) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    return bool(out.strip())


def _ass_time(seconds: float) -> str:
    value = max(0, int(round(seconds * 100)))
    hours, value = divmod(value, 360000)
    minutes, value = divmod(value, 6000)
    secs, centis = divmod(value, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def _ass_escape(value: str) -> str:
    return (value.replace("\\", "\\\\").replace("{", "\\{")
            .replace("}", "\\}").replace("\r", "").replace("\n", "\\N"))


async def _transcribe_clip(src: Path, moment: Moment, work_dir: Path,
                           insert_at: Optional[float] = None) -> Optional[Path]:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        log.warning("Subtitles disabled: GROQ_API_KEY is not configured")
        return None

    audio_path = work_dir / f"speech_{os.getpid()}_{int(moment.start * 1000)}.mp3"
    await _run_ffmpeg([
        "-y", "-hide_banner", "-ss", f"{moment.start:.3f}", "-t",
        f"{moment.duration:.3f}", "-i", str(src), "-vn", "-ac", "1",
        "-ar", "16000", "-b:a", "64k", str(audio_path),
    ])
    try:
        form = aiohttp.FormData()
        form.add_field("file", audio_path.read_bytes(),
                       filename="clip.mp3", content_type="audio/mpeg")
        form.add_field("model", os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo"))
        form.add_field("response_format", "verbose_json")
        form.add_field("timestamp_granularities[]", "segment")
        timeout = aiohttp.ClientTimeout(total=180, connect=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                data=form,
            ) as response:
                if response.status >= 400:
                    detail = (await response.text())[:400]
                    raise RuntimeError(f"Groq transcription HTTP {response.status}: {detail}")
                payload = await response.json()

        segments = payload.get("segments") or []
        if not segments and payload.get("text"):
            segments = [{"start": 0.0, "end": moment.duration, "text": payload["text"]}]
        if not segments:
            return None

        ass_path = work_dir / f"subtitles_{os.getpid()}_{int(moment.start * 1000)}.ass"
        lines = [
            "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920",
            "WrapStyle: 2", "ScaledBorderAndShadow: yes", "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
            "Style: Soft,DejaVu Sans,68,&H00FFFFFF,&H0000FFFF,&H00101010,&H90000000,-1,0,0,0,100,100,0,0,1,5,2,2,70,70,220,1",
            "", "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
        for segment in segments:
            begin = max(0.0, float(segment.get("start", 0)))
            finish = max(begin + 0.15, float(segment.get("end", begin + 1)))
            if insert_at is not None and begin >= insert_at:
                begin += 5.0
                finish += 5.0
            elif insert_at is not None and finish > insert_at:
                finish += 5.0
            text = _ass_escape(str(segment.get("text", "")).strip())
            if text:
                lines.append(
                    f"Dialogue: 0,{_ass_time(begin)},{_ass_time(finish)},Soft,,0,0,0,,{{\\fad(100,120)}}{text}"
                )
        if len(lines) <= 11:
            return None
        ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return ass_path
    finally:
        audio_path.unlink(missing_ok=True)


async def render_clip(
    src: Path, out: Path, m: Moment, mode: str, max_mb: float,
    overlay_path: Optional[Path] = None, ad_path: Optional[Path] = None,
) -> Path:
    """Рендерит вертикальный клип; optional overlay loops silently across the lower half."""
    render_started = time.perf_counter()
    dur = max(0.1, m.duration)
    mode = mode if mode in FORMATS else "blur"
    w, h = FORMATS[mode]
    has_audio = await _has_audio(src)

    inputs = ["-y", "-hide_banner", "-ss", f"{m.start:.3f}", "-t", f"{dur:.3f}",
              "-threads", "2", "-i", str(src)]
    graph = _filter(mode)
    if overlay_path and overlay_path.is_file():
        # Второй видеопоток зациклен; его аудио намеренно не маппится в итоговый файл.
        inputs += ["-stream_loop", "-1", "-i", str(overlay_path)]
        overlay_w, overlay_h = w, h // 2
        graph = (
            graph.replace("[v]", "[mainv]") +
            f";[1:v]scale={overlay_w}:{overlay_h}:force_original_aspect_ratio=increase,"
            f"crop={overlay_w}:{overlay_h},setsar=1[loopv];"
            "[mainv][loopv]overlay=x=0:y=H-h:shortest=0:eof_action=repeat:repeatlast=1,"
            "format=yuv420p[v]"
        )

    ad_insert_at = dur / 2 if ad_path and ad_path.is_file() else None
    if ad_insert_at is not None:
        log.info(
            "Рекламная вставка: file=%s position=%.3fs/%.3fs (ровно середина), duration=5.000s",
            ad_path.name, ad_insert_at, dur,
        )

    # Субтитры включаются только при наличии GROQ_API_KEY; без ключа монтаж работает как обычно.
    subtitle_file: Optional[Path] = None
    if os.getenv("GROQ_API_KEY", "").strip():
        try:
            subtitle_file = await _transcribe_clip(src, m, out.parent, insert_at=ad_insert_at)
            if subtitle_file and subtitle_file.is_file():
                escaped = str(subtitle_file.resolve()).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
                graph = graph.replace("[v]", "[vbase]") + f";[vbase]subtitles='{escaped}'[v]"
                log.info("Субтитры подготовлены для %s.", out.name)
        except Exception as exc:
            log.warning("Субтитры не созданы; продолжаю без них: %s", str(exc)[:250])
            subtitle_file = None

    audio_map = "0:a:0?"
    render_duration = dur
    if ad_insert_at is not None:
        ad_has_audio = await _has_audio(ad_path)
        ad_input_index = 2 if overlay_path and overlay_path.is_file() else 1
        inputs += ["-i", str(ad_path)]
        graph = graph.replace("[v]", "[mainv]")
        mid = ad_insert_at
        graph += (
            f";[mainv]split=2[mainpre][mainpost];"
            f"[mainpre]trim=duration={mid:.3f},setpts=PTS-STARTPTS[pre];"
            f"[mainpost]trim=start={mid:.3f},setpts=PTS-STARTPTS[post];"
            f"[{ad_input_index}:v]tpad=stop_mode=clone:stop_duration=5,trim=duration=5,setpts=PTS-STARTPTS,"
            f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1[advert];"
            "[pre][advert][post]concat=n=3:v=1:a=0[v]"
        )
        if has_audio:
            audio_parts = (
                f";[0:a:0]asplit=2[apre0][apost0];"
                f"[apre0]atrim=duration={mid:.3f},asetpts=PTS-STARTPTS[apre];"
                f"[apost0]atrim=start={mid:.3f},asetpts=PTS-STARTPTS[apost]"
            )
        else:
            audio_parts = (
                f";anullsrc=channel_layout=stereo:sample_rate=44100,atrim=duration={mid:.3f}[apre];"
                f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=duration={max(0.1, dur-mid):.3f}[apost]"
            )
        if ad_has_audio:
            audio_parts += f";[{ad_input_index}:a:0]apad=pad_dur=5,atrim=duration=5,asetpts=PTS-STARTPTS[aadvert]"
        else:
            audio_parts += ";anullsrc=channel_layout=stereo:sample_rate=44100,atrim=duration=5[aadvert]"
        graph += audio_parts + ";[apre][aadvert][apost]concat=n=3:v=0:a=1[a]"
        audio_map = "[a]"
        render_duration += 5.0

    budget_kbps = int(min(9000, max(650, (max_mb * 0.90 * 8 * 1024) / render_duration - 160)))
    base = inputs + [
        "-filter_complex", graph, "-map", "[v]", "-map", audio_map,
        # Максимально быстрый CPU-рендер для Render Free (1 CPU / 512 MiB).
        # 25 fps и CRF 23 сохраняют нормальное качество Shorts при меньшем времени кодирования.
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-threads", "2",
        "-r", "25", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "44100",
        "-maxrate", f"{budget_kbps}k", "-bufsize", f"{budget_kbps * 2}k",
        "-crf", "23", "-movflags", "+faststart",
    ]
    if ad_insert_at is not None:
        base += ["-t", f"{render_duration:.3f}"]
    try:
        await _run_ffmpeg(base + [str(out)])
        size_mb = out.stat().st_size / 1024 / 1024
        if size_mb > max_mb:
            # Второй проход с ограниченным битрейтом, только если файл превышает лимит Telegram.
            kbps = max(450, int(budget_kbps * max_mb / size_mb * 0.88))
            retry_args = [arg for arg in base if arg not in ("-crf", "21")]
            retry_args += ["-b:v", f"{kbps}k", "-maxrate", f"{kbps}k",
                           "-bufsize", f"{kbps * 2}k", str(out)]
            await _run_ffmpeg(retry_args)
        log.info("Рендер %s завершён за %.1f сек.; %.1f МБ; %dx%d@30fps.",
                 out.name, time.perf_counter() - render_started,
                 out.stat().st_size / 1024 / 1024, w, h)
        return out
    finally:
        if subtitle_file:
            subtitle_file.unlink(missing_ok=True)

# ----------------------------------------------------------------------------
def fmt_time(sec: float) -> str:
    sec = int(round(sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def safe_name(title: str, limit: int = 40) -> str:
    t = re.sub(r"[^\w\- ]+", "", title or "clip", flags=re.UNICODE).strip()
    t = re.sub(r"\s+", "_", t)[:limit].strip("_")
    return t or "clip"
