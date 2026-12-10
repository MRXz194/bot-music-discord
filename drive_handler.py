"""
drive_handler.py — Xử lý Google Drive links & local file uploads cho Discord Music Bot
Hỗ trợ: file đơn, folder, shared drive, Discord audio attachments
Yêu cầu: link ở chế độ public ("Anyone with the link")
"""
import asyncio
import html as html_lib
import os
import re
import time
import uuid
from pathlib import Path
from typing import Optional

import aiohttp

# Regex patterns
_FILE_PATTERN   = re.compile(r"drive\.google\.com/file/d/([a-zA-Z0-9_-]+)")
_FOLDER_PATTERN = re.compile(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([a-zA-Z0-9_-]+)")
_OPEN_PATTERN   = re.compile(r"drive\.google\.com/(?:open|uc)\?(?:[^#]*&)?id=([a-zA-Z0-9_-]+)")

AUDIO_EXTENSIONS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".wma", ".opus"}

TEMP_DIR = Path("temp_audio")
TEMP_DIR.mkdir(exist_ok=True)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


# ──────────────────────────────────────────────
#  DETECT
# ──────────────────────────────────────────────

def is_drive_link(url: str) -> bool:
    """Check xem URL có phải Google Drive link không."""
    return "drive.google.com" in (url or "").lower()


def extract_file_id(url: str) -> Optional[str]:
    """Lấy file ID từ GDrive link."""
    if not url:
        return None
    for pattern in (_FILE_PATTERN, _OPEN_PATTERN):
        m = pattern.search(url)
        if m:
            return m.group(1)
    return None


def extract_folder_id(url: str) -> Optional[str]:
    """Lấy folder ID từ GDrive link."""
    if not url:
        return None
    m = _FOLDER_PATTERN.search(url)
    return m.group(1) if m else None


def get_direct_download_url(file_id: str) -> str:
    """Convert GDrive file ID → direct download URL."""
    return f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"


def get_legacy_download_url(file_id: str) -> str:
    """Legacy GDrive download URL."""
    return f"https://drive.google.com/uc?export=download&id={file_id}&confirm=t"


def get_stream_url(file_id: str) -> str:
    """URL trang xem file GDrive."""
    return f"https://drive.google.com/file/d/{file_id}/view"


# ──────────────────────────────────────────────
#  GDRIVE STREAM RESOLUTION & EXTRACT
# ──────────────────────────────────────────────

def _extract_confirm_params(html_text: str) -> dict[str, str]:
    """Parse hidden form inputs / confirm URL params from Google Drive interstitial HTML."""
    params: dict[str, str] = {}
    for name in ("id", "export", "confirm", "uuid", "at"):
        m = re.search(rf'name=["\']{name}["\']\s+value=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
        if not m:
            m = re.search(rf'value=["\']([^"\']+)["\']\s+name=["\']{name}["\']', html_text, re.IGNORECASE)
        if m:
            params[name] = html_lib.unescape(m.group(1))

    if "confirm" not in params:
        m = re.search(r'[?&]confirm=([a-zA-Z0-9_-]+)', html_text)
        if m:
            params["confirm"] = m.group(1)
    if "uuid" not in params:
        m = re.search(r'[?&]uuid=([a-zA-Z0-9_-]+)', html_text)
        if m:
            params["uuid"] = m.group(1)
    return params


async def resolve_gdrive_stream(url: str) -> str:
    """
    Resolve Google Drive file link thành URL có thể stream trực tiếp bằng FFmpeg.
    Xử lý redirect sang drive.usercontent.google.com và trang xác nhận virus scan.
    """
    file_id = extract_file_id(url)
    candidate_urls = (
        [get_direct_download_url(file_id), get_legacy_download_url(file_id)]
        if file_id else [url]
    )
    headers = {"User-Agent": _BROWSER_UA}
    timeout = aiohttp.ClientTimeout(total=15)

    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        for candidate in candidate_urls:
            async with session.get(candidate, allow_redirects=True) as resp:
                if resp.status >= 400:
                    continue
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" not in ctype:
                    return str(resp.url)

                html_text = await resp.text(errors="ignore")
                params = _extract_confirm_params(html_text)
                if file_id and ("confirm" in params or "uuid" in params):
                    params.setdefault("id", file_id)
                    params.setdefault("export", "download")
                    params.setdefault("confirm", "t")
                    action_m = re.search(r'<form[^>]+action=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
                    action_url = html_lib.unescape(action_m.group(1)) if action_m else "https://drive.usercontent.google.com/download"
                    async with session.get(action_url, params=params, allow_redirects=True) as resp2:
                        ctype2 = (resp2.headers.get("Content-Type") or "").lower()
                        if resp2.status < 400 and "text/html" not in ctype2:
                            return str(resp2.url)

    raise ValueError("File Google Drive không công khai hoặc không thể tải trực tiếp.")


async def extract_drive_file(url: str, ytdl_opts: dict, executor) -> Optional[dict]:
    """
    Extract thông tin 1 file từ Google Drive.
    Trả về track dict hoặc None nếu link không hợp lệ.
    """
    import yt_dlp

    file_id = extract_file_id(url)
    if not file_id:
        return None

    opts = dict(ytdl_opts)
    opts["extract_flat"] = False
    opts["noplaylist"]   = True

    ytdl = yt_dlp.YoutubeDL(opts)
    try:
        loop = asyncio.get_running_loop()
        data = await asyncio.wait_for(
            loop.run_in_executor(executor, lambda: ytdl.extract_info(url, download=False)),
            timeout=20.0
        )
        if not data:
            return None
        return {
            "title":       data.get("title") or f"GDrive_{file_id[:8]}",
            "url":         data.get("url") or get_direct_download_url(file_id),
            "webpage_url": get_stream_url(file_id),
            "duration":    int(data.get("duration") or 0),
            "thumbnail":   data.get("thumbnail") or "",
            "uploader":    data.get("uploader") or "Google Drive",
            "source":      "gdrive",
        }
    except Exception as e:
        print(f"[DriveHandler] yt-dlp fallback for {file_id}: {e}")
        return {
            "title":       f"GDrive File ({file_id[:8]}...)",
            "url":         get_direct_download_url(file_id),
            "webpage_url": get_stream_url(file_id),
            "duration":    0,
            "thumbnail":   "",
            "uploader":    "Google Drive",
            "source":      "gdrive",
        }


async def extract_drive_folder(folder_url: str, ytdl_opts: dict, executor) -> list[dict]:
    """
    List các audio files trong Google Drive folder public.
    Trả về list track dicts.
    """
    folder_id = extract_folder_id(folder_url)
    if not folder_id:
        return []
    return await _fetch_folder_listing(folder_id)


def parse_drive_folder_html(html_text: str) -> list[dict]:
    """Parse HTML trang Google Drive folder để lấy danh sách audio files."""
    tracks = []
    # Lưu ý: Google Drive file IDs hợp lệ có thể chứa dấu '-' bên trong (vd: 1i532ZAH-9pCNrHsCWThG7A-s3nZgWIVc).
    # Hậu tố của ssk có dạng '-0-16' hoặc '-0', chỉ cắt hậu tố -\d+ ở cuối nếu match.
    pattern = re.compile(
        r'aria-label="([^"]+?\.(?:mp3|wav|flac|m4a|ogg|aac|wma|opus))[^"]*".*?'
        r"ssk='5:[^:]*:([a-zA-Z0-9_-]{25,45})(?:-\d+(?:-\d+)*)?'",
        re.DOTALL | re.IGNORECASE,
    )
    matches = pattern.findall(html_text)

    seen_ids = set()
    for title, fid in matches:
        clean_fid = re.sub(r"(?:-\d+)+$", "", fid)
        if not clean_fid or clean_fid in seen_ids:
            continue
        seen_ids.add(clean_fid)

        clean_title = html_lib.unescape(title).strip()
        tracks.append({
            "title":       clean_title,
            "url":         get_direct_download_url(clean_fid),
            "webpage_url": get_stream_url(clean_fid),
            "duration":    0,
            "thumbnail":   "",
            "uploader":    "Google Drive",
            "source":      "gdrive",
        })
    return tracks


async def _fetch_folder_listing(folder_id: str) -> list[dict]:
    """Lấy danh sách file trong Google Drive folder thông qua HTTP request."""
    url = f"https://drive.google.com/drive/folders/{folder_id}"
    try:
        async with aiohttp.ClientSession() as session:
            headers = {"User-Agent": _BROWSER_UA}
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    return []
                html_text = await resp.text()
        return parse_drive_folder_html(html_text)
    except Exception as e:
        print(f"[DriveHandler folder list] {e}")
        return []


# ──────────────────────────────────────────────
#  FILE UPLOAD HANDLER
# ──────────────────────────────────────────────

async def handle_discord_attachment(attachment, user_id: int) -> dict:
    """
    Download Discord attachment (audio file) về server.
    Lưu đường dẫn tương đối portable (temp_audio/<user_id>/<file>) để hoạt động cả Windows & Docker.
    """
    filename = attachment.filename
    ext = Path(filename).suffix.lower()

    if ext not in AUDIO_EXTENSIONS:
        raise ValueError(
            f"❌ Định dạng không hỗ trợ `{ext}`. "
            f"Chỉ nhận: {', '.join(sorted(AUDIO_EXTENSIONS))}"
        )

    if attachment.size > 50 * 1024 * 1024:  # 50MB hard limit
        raise ValueError("❌ File quá lớn (tối đa 50MB).")

    user_audio_dir = TEMP_DIR / str(user_id)
    user_audio_dir.mkdir(parents=True, exist_ok=True)

    ts = int(time.time())
    nonce = uuid.uuid4().hex[:6]
    safe_filename = re.sub(r"[^\w\.-]", "_", filename)
    save_path = user_audio_dir / f"{ts}_{nonce}_{safe_filename}"

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(attachment.url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                if resp.status != 200:
                    raise ValueError(f"❌ Không tải được file (HTTP {resp.status}).")
                content = await resp.read()

        await asyncio.to_thread(save_path.write_bytes, content)
    except aiohttp.ClientError as e:
        raise ValueError(f"❌ Lỗi kết nối khi tải file: {e}")

    portable_rel = save_path.as_posix()
    return {
        "title":       Path(filename).stem,
        "url":         f"local://{portable_rel}",
        "webpage_url": "",
        "duration":    0,
        "thumbnail":   "",
        "uploader":    "Local Upload",
        "source":      "local",
        "file_path":   portable_rel,
    }


def resolve_local_url(url: str) -> str:
    """
    Convert 'local://<path>' → đường dẫn tuyệt đối an toàn nằm trong TEMP_DIR.
    Chặn path traversal ra ngoài TEMP_DIR.
    """
    raw = url[len("local://"):] if url.startswith("local://") else url
    if not raw:
        raise ValueError("Đường dẫn file local trống.")

    base_dir = TEMP_DIR.resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        resolved = (Path.cwd() / candidate).resolve()
    else:
        resolved = candidate.resolve()

    try:
        resolved.relative_to(base_dir)
    except ValueError as exc:
        raise ValueError(f"Đường dẫn local không hợp lệ (ngoài vùng temp_audio): {raw}") from exc

    return str(resolved)


def cleanup_local_file(file_path: str) -> bool:
    """Xóa file local an toàn nếu nó nằm bên trong TEMP_DIR."""
    if not file_path:
        return False
    try:
        resolved = Path(resolve_local_url(file_path))
        if resolved.is_file():
            resolved.unlink()
            return True
    except Exception:
        return False
    return False
