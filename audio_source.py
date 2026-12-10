"""
audio_source.py — Trích xuất stream âm thanh đa luồng, cache TTL và cấu hình FFmpeg ổn định.
Cô lập hoàn toàn yt-dlp vào ThreadPoolExecutor riêng để không làm nghẽn Discord Gateway/Voice.
"""
from __future__ import annotations

import asyncio
import copy
import glob
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import parse_qs, urlparse

import discord
import yt_dlp

import drive_handler as dh
import playlist_manager as pm

log = logging.getLogger("musicbot.audio")

COOKIE_FILE: Optional[str] = (
    "/app/cookies.txt"
    if os.path.exists("/app/cookies.txt")
    else ("cookies.txt" if os.path.exists("cookies.txt") else None)
)
if COOKIE_FILE:
    log.info("Loaded YouTube cookies from %s", COOKIE_FILE)

YTDL_BASE_OPTS: dict = {
    "format": "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best",
    "noplaylist": False,
    "nocheckcertificate": True,
    "ignoreerrors": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "socket_timeout": 15,
    "retries": 3,
    "extract_flat": "in_playlist",
}
if COOKIE_FILE:
    YTDL_BASE_OPTS["cookiefile"] = COOKIE_FILE

# Executor riêng cho yt-dlp (tránh chiếm hết default executor khi nhiều server dùng cùng lúc)
_YTDL_EXECUTOR = ThreadPoolExecutor(max_workers=16, thread_name_prefix="ytdl")
_LOOP_SEMAPHORES: dict[int, asyncio.Semaphore] = {}
_SEM_GUARD = threading.Lock()


def _get_extract_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    with _SEM_GUARD:
        sem = _LOOP_SEMAPHORES.get(loop_id)
        if sem is None:
            sem = asyncio.Semaphore(8)
            _LOOP_SEMAPHORES[loop_id] = sem
        return sem


def find_ffmpeg() -> str:
    """Tìm đường dẫn thực thi ffmpeg trên Linux/Docker hoặc Windows."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    env_path = os.getenv("FFMPEG_PATH", "")
    if env_path and os.path.isfile(env_path):
        return env_path
    if os.name == "nt":
        try:
            res = subprocess.run(["where.exe", "ffmpeg"], capture_output=True, text=True, timeout=3)
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip().splitlines()[0]
        except Exception:
            pass
        common = [
            r"C:\Program Files\FFmpeg\bin\ffmpeg.exe",
            r"C:\ffmpeg\bin\ffmpeg.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
            *glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*\ffmpeg*\bin\ffmpeg.exe")),
        ]
        for p in common:
            if os.path.isfile(p):
                return p
    return "ffmpeg"


FFMPEG_EXE = find_ffmpeg()
log.info("FFmpeg executable: %s", FFMPEG_EXE)

# ─────────────────────────────────────────────────────────────
#  STREAM CACHE (TTL LRU)
# ─────────────────────────────────────────────────────────────

class StreamCache:
    """Thread-safe TTL LRU cache cho stream URL đã trích xuất."""

    def __init__(self, ttl_seconds: int = 1500, max_size: int = 500):
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self._lock = threading.Lock()
        self._data: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def get(self, key: str) -> Optional[dict]:
        if not key:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires_at, info = item
            if now >= expires_at:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return copy.deepcopy(info)

    def set(self, key: str, info: dict) -> None:
        if not key or not info:
            return
        expires_at = time.monotonic() + self.ttl_seconds
        with self._lock:
            self._data[key] = (expires_at, copy.deepcopy(info))
            self._data.move_to_end(key)
            while len(self._data) > self.max_size:
                self._data.popitem(last=False)

    def invalidate(self, key: str) -> None:
        if not key:
            return
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            now = time.monotonic()
            expired = [k for k, (exp, _) in self._data.items() if now >= exp]
            for k in expired:
                del self._data[k]
            return len(self._data)


stream_cache = StreamCache(ttl_seconds=1500, max_size=500)


# ─────────────────────────────────────────────────────────────
#  URL & ENTRY NORMALIZATION
# ─────────────────────────────────────────────────────────────

def is_youtube_mix_watch_url(query: str) -> bool:
    """Phát hiện YouTube Mix/Radio (watch?v=...&list=RD... hoặc list=LM...) để giới hạn số bài hợp lý thay vì chỉ lấy 1 bài."""
    if not query.startswith(("http://", "https://")):
        return False
    parsed = urlparse(query)
    if "youtube.com" not in parsed.netloc.lower() and "youtu.be" not in parsed.netloc.lower():
        return False
    qs = parse_qs(parsed.query)
    lists = qs.get("list", [])
    return any(lst.startswith(("RD", "LM")) for lst in lists)


def normalize_entry(entry: Optional[dict]) -> Optional[dict]:
    """Lọc video ẩn/bị xóa và chuẩn hóa mọi field (tránh None gây TypeError)."""
    if pm.is_unavailable_entry(entry):
        return None
    track = pm.build_track_from_ytdl(entry)
    # Bảo toàn direct url nếu có (trường hợp single video extract_flat=False)
    if entry.get("url") and str(entry.get("url")).startswith("http") and "googlevideo.com" in str(entry.get("url")):
        track["url"] = entry["url"]
    if entry.get("http_headers"):
        track["http_headers"] = dict(entry["http_headers"])
    return track


def _pick_audio_url(data: dict) -> Optional[str]:
    """Lấy audio stream URL tốt nhất từ kết quả yt-dlp."""
    if not data:
        return None
    if "entries" in data and data["entries"]:
        valid = [e for e in data["entries"] if e]
        if valid:
            data = valid[0]
    url = data.get("url")
    if url and str(url).startswith("http"):
        return str(url)
    formats = data.get("formats") or []
    audio_only = [
        f for f in formats
        if f.get("url") and f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    candidates = audio_only or [f for f in formats if f.get("url") and f.get("acodec") not in (None, "none")]
    if candidates:
        candidates.sort(key=lambda f: (f.get("abr") or 0, f.get("tbr") or 0), reverse=True)
        return str(candidates[0]["url"])
    return None


# ─────────────────────────────────────────────────────────────
#  FETCH & SEARCH
# ─────────────────────────────────────────────────────────────

async def fetch_entries(query: str, max_playlist_items: int = 200) -> tuple[list[dict], int]:
    """
    Tìm kiếm hoặc trích xuất URL/playlist.
    Trả về (danh_sách_bài_hợp_lệ, số_bài_lỗi_đã_bỏ_qua).
    """
    opts = copy.deepcopy(YTDL_BASE_OPTS)
    opts["ignoreerrors"] = True
    opts["noplaylist"] = False
    # Với YouTube Mix (list=RD.../LM...), vẫn load cả playlist nhưng giới hạn 50 bài cho nhanh & ổn định
    opts["playlistend"] = min(max_playlist_items, 50) if is_youtube_mix_watch_url(query) else max_playlist_items

    if not query.startswith(("http://", "https://")) and "soundcloud" in query.lower():
        opts["default_search"] = "scsearch"

    def _run():
        with yt_dlp.YoutubeDL(opts) as ytdl:
            return ytdl.extract_info(query, download=False)

    loop = asyncio.get_running_loop()
    sem = _get_extract_semaphore()
    try:
        async with sem:
            data = await asyncio.wait_for(
                loop.run_in_executor(_YTDL_EXECUTOR, _run),
                timeout=45.0,
            )
    except asyncio.TimeoutError as exc:
        raise TimeoutError("⏳ Tìm kiếm quá lâu! Thử dùng URL trực tiếp hoặc playlist nhỏ hơn.") from exc

    if not data:
        return [], 0

    raw_entries = data.get("entries", [data]) if "entries" in data else [data]
    valid: list[dict] = []
    skipped = 0
    for entry in raw_entries:
        norm = normalize_entry(entry)
        if norm is None:
            skipped += 1
        else:
            valid.append(norm)
    return valid, skipped


async def search_entries(query: str, limit: int = 5) -> list[dict]:
    """Tìm kiếm nhanh tối đa `limit` bài cho dropdown."""
    opts = copy.deepcopy(YTDL_BASE_OPTS)
    opts["extract_flat"] = True
    opts["ignoreerrors"] = True

    def _run():
        with yt_dlp.YoutubeDL(opts) as ytdl:
            return ytdl.extract_info(f"ytsearch{limit}:{query}", download=False)

    loop = asyncio.get_running_loop()
    sem = _get_extract_semaphore()
    async with sem:
        data = await asyncio.wait_for(
            loop.run_in_executor(_YTDL_EXECUTOR, _run),
            timeout=15.0,
        )
    if not data or not data.get("entries"):
        return []
    results = []
    for entry in data["entries"]:
        norm = normalize_entry(entry)
        if norm is not None:
            results.append(norm)
    return results[:limit]


# ─────────────────────────────────────────────────────────────
#  STREAM RESOLUTION (WITH FALLBACK & CACHE)
# ─────────────────────────────────────────────────────────────

async def _ytdlp_extract_single(target: str, extra_opts: Optional[dict] = None, use_cookies: bool = True) -> Optional[dict]:
    opts = copy.deepcopy(YTDL_BASE_OPTS)
    opts["extract_flat"] = False
    opts["noplaylist"] = True
    opts["ignoreerrors"] = False
    if not use_cookies:
        opts.pop("cookiefile", None)
    if extra_opts:
        opts.update(extra_opts)

    def _run():
        with yt_dlp.YoutubeDL(opts) as ytdl:
            return ytdl.extract_info(target, download=False)

    loop = asyncio.get_running_loop()
    sem = _get_extract_semaphore()
    async with sem:
        return await asyncio.wait_for(
            loop.run_in_executor(_YTDL_EXECUTOR, _run),
            timeout=20.0,
        )


async def resolve_stream_info(
    webpage_url: str,
    url: str = "",
    source: str = "url",
    force_refresh: bool = False,
) -> Optional[dict]:
    """
    Lấy stream URL thực sự để FFmpeg phát.
    Hỗ trợ local file, Google Drive (direct/confirm redirect), và yt-dlp với fallback.
    """
    if source == "local" or (url and url.startswith("local://")):
        resolved_path = dh.resolve_local_url(url)
        if not os.path.isfile(resolved_path):
            raise FileNotFoundError(f"Không tìm thấy file nhạc local: {os.path.basename(resolved_path)}")
        return {
            "url": resolved_path,
            "source": "local",
            "http_headers": {},
        }

    if source == "gdrive" or dh.is_drive_link(webpage_url or url):
        target_drive = webpage_url or url
        stream_url = await dh.resolve_gdrive_stream(target_drive)
        return {
            "url": stream_url,
            "source": "gdrive",
            "http_headers": {},
        }

    target = webpage_url or url
    if not target:
        return None

    if not force_refresh:
        cached = stream_cache.get(target)
        if cached:
            return cached

    attempts: list[tuple[Optional[dict], bool]] = [
        (None, True),
        ({"extractor_args": {"youtube": {"player_client": ["tv", "web"]}}}, True),
    ]
    if COOKIE_FILE:
        attempts.append(({"extractor_args": {"youtube": {"player_client": ["tv", "web"]}}}, False))

    last_err: Optional[Exception] = None
    for extra_opts, use_cookies in attempts:
        try:
            data = await _ytdlp_extract_single(target, extra_opts=extra_opts, use_cookies=use_cookies)
            if not data:
                continue
            if "entries" in data and data["entries"]:
                valid = [e for e in data["entries"] if e]
                data = valid[0] if valid else None
            if not data:
                continue
            stream_url = _pick_audio_url(data)
            if not stream_url:
                continue

            info = {
                "url":          stream_url,
                "webpage_url":  data.get("webpage_url") or target,
                "title":        str(data.get("title") or "Unknown"),
                "duration":     int(data.get("duration") or 0),
                "thumbnail":    str(data.get("thumbnail") or ""),
                "uploader":     str(data.get("uploader") or data.get("channel") or "Unknown"),
                "source":       pm._detect_source(data.get("webpage_url") or target),
                "http_headers": dict(data.get("http_headers") or {}),
            }
            stream_cache.set(target, info)
            return info
        except Exception as exc:
            last_err = exc
            log.warning("Stream extract attempt failed for %s: %s", target, exc)

    if last_err:
        log.error("All stream extract attempts failed for %s: %s", target, last_err)
    return None


# ─────────────────────────────────────────────────────────────
#  FFMPEG AUDIO SOURCE BUILDER & FILTERS
# ─────────────────────────────────────────────────────────────

AUDIO_FILTERS: dict[str, Optional[str]] = {
    "off":       None,
    "bassboost": "bass=g=8,dynaudnorm",
    "nightcore": "asetrate=48000*1.2,aresample=48000",
    "slowed":    "asetrate=48000*0.85,aresample=48000,aecho=0.8:0.88:60:0.4",
    "8d":        "apulsator=hz=0.125",
}

AUDIO_FILTER_LABELS: dict[str, str] = {
    "off":       "🎛️ Mặc định",
    "bassboost": "🔊 Bassboost",
    "nightcore": "⚡ Nightcore",
    "slowed":    "🌊 Slowed + Reverb",
    "8d":        "🎧 8D Surround",
}


def create_audio_source(
    stream_url: str,
    source: str,
    volume: float,
    http_headers: Optional[dict] = None,
    ffmpeg_exe: Optional[str] = None,
    seek_seconds: int = 0,
    audio_filter: str = "off",
) -> discord.PCMVolumeTransformer:
    """Tạo discord.PCMVolumeTransformer chuẩn cho từng nguồn (local / gdrive / network) kèm seek & filter."""
    exe = ffmpeg_exe or FFMPEG_EXE
    ffmpeg_kwargs: dict = {}
    if exe and exe != "ffmpeg":
        ffmpeg_kwargs["executable"] = exe

    seek_flag = f"-ss {max(0, int(seek_seconds))} " if seek_seconds and seek_seconds > 0 else ""
    af_expr = AUDIO_FILTERS.get(audio_filter)
    options_str = f'-vn -sn -dn -af "{af_expr}"' if af_expr else "-vn -sn -dn"

    if source == "local" or (stream_url and stream_url.startswith("local://")):
        local_path = dh.resolve_local_url(stream_url) if stream_url.startswith("local://") else stream_url
        if not os.path.isfile(local_path):
            raise FileNotFoundError(f"File local không tồn tại: {local_path}")
        ffmpeg_kwargs["before_options"] = f"{seek_flag}-nostdin -thread_queue_size 4096"
        ffmpeg_kwargs["options"] = options_str
        return discord.PCMVolumeTransformer(
            discord.FFmpegPCMAudio(local_path, **ffmpeg_kwargs),
            volume=volume,
        )

    if source == "gdrive" or dh.is_drive_link(stream_url):
        ua = dh._BROWSER_UA
        ffmpeg_kwargs["before_options"] = (
            f'{seek_flag}-headers "User-Agent: {ua}\r\n" '
            "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
            "-reconnect_on_network_error 1 -nostdin -probesize 10M -thread_queue_size 4096"
        )
        ffmpeg_kwargs["options"] = options_str
        return discord.PCMVolumeTransformer(
            discord.FFmpegPCMAudio(stream_url, **ffmpeg_kwargs),
            volume=volume,
        )

    before_parts = [
        "-reconnect 1",
        "-reconnect_streamed 1",
        "-reconnect_delay_max 5",
        "-reconnect_on_network_error 1",
        "-reconnect_on_http_error 4xx,5xx",
        "-nostdin",
        "-probesize 10M",
        "-thread_queue_size 4096",
    ]
    if seek_flag:
        before_parts.insert(0, seek_flag.strip())
    if http_headers and http_headers.get("User-Agent"):
        safe_ua = str(http_headers["User-Agent"]).replace('"', "").replace("\r", "").replace("\n", "")
        if safe_ua:
            before_parts.insert(0, f'-headers "User-Agent: {safe_ua}\r\n"')

    ffmpeg_kwargs["before_options"] = " ".join(before_parts)
    ffmpeg_kwargs["options"] = options_str
    return discord.PCMVolumeTransformer(
        discord.FFmpegPCMAudio(stream_url, **ffmpeg_kwargs),
        volume=volume,
    )
