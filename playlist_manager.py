"""
playlist_manager.py — Quản lý Playlist cá nhân cho Discord Music Bot
Lưu trữ bằng JSON file với atomic write và per-user locking (an toàn cho 1000+ users đồng thời).
"""
import copy
import datetime
import json
import os
import random
import re
import threading
from pathlib import Path
from typing import Optional

PLAYLISTS_DIR = Path("playlists")
PLAYLISTS_DIR.mkdir(exist_ok=True)

MAX_PLAYLIST_NAME_LEN = 50
MAX_DESCRIPTION_LEN   = 200
SUPPORTED_SOURCES      = ("youtube", "soundcloud", "gdrive", "local", "url")

_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_locks_guard = threading.Lock()
_user_locks: dict[int, threading.RLock] = {}


def _get_user_lock(user_id: int) -> threading.RLock:
    with _locks_guard:
        lock = _user_locks.get(user_id)
        if lock is None:
            lock = threading.RLock()
            _user_locks[user_id] = lock
        return lock


# ──────────────────────────────────────────────
#  HELPERS
# ──────────────────────────────────────────────

def _user_dir(user_id: int) -> Path:
    d = PLAYLISTS_DIR / str(user_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sanitize_name(name: str) -> str:
    """Chuyển tên playlist thành filename-safe (giữ tiếng Việt, chống ký tự nguy hiểm & Windows reserved)."""
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name)).strip()
    safe = re.sub(r"\s+", "_", safe)
    safe = safe.strip("._")
    if not safe:
        safe = "playlist"
    if safe.upper() in _WINDOWS_RESERVED:
        safe = f"pl_{safe}"
    return safe[:MAX_PLAYLIST_NAME_LEN]


def _playlist_path(user_id: int, name: str) -> Path:
    safe = _sanitize_name(name)
    return _user_dir(user_id) / f"{safe}.json"


def _find_playlist_path(user_id: int, name: str) -> Optional[Path]:
    """Tìm file playlist theo tên chính xác hoặc không phân biệt hoa/thường."""
    exact = _playlist_path(user_id, name)
    if exact.exists():
        return exact
    user_dir = PLAYLISTS_DIR / str(user_id)
    if not user_dir.exists():
        return None
    target_lower = _sanitize_name(name).lower()
    raw_lower = str(name).strip().lower()
    for f in user_dir.glob("*.json"):
        if f.stem.lower() == target_lower:
            return f
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if str(d.get("name", "")).strip().lower() == raw_lower:
                return f
        except Exception:
            continue
    return None


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


# ──────────────────────────────────────────────
#  READ / WRITE (ATOMIC)
# ──────────────────────────────────────────────

def _load_playlist(user_id: int, name: str) -> Optional[dict]:
    path = _find_playlist_path(user_id, name)
    if path is None or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_playlist(data: dict) -> None:
    user_id = data["owner_id"]
    name    = data["name"]
    path    = _playlist_path(user_id, name)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        raise


# ──────────────────────────────────────────────
#  PUBLIC API
# ──────────────────────────────────────────────

class PlaylistError(Exception):
    """Exception có thể hiển thị trực tiếp cho user."""
    pass


def _validate_playlist_name(name: str) -> str:
    cleaned = str(name).strip()
    if not cleaned:
        raise PlaylistError("❌ Tên playlist không được để trống.")
    if len(cleaned) > MAX_PLAYLIST_NAME_LEN:
        raise PlaylistError(f"❌ Tên playlist tối đa {MAX_PLAYLIST_NAME_LEN} ký tự.")
    return cleaned


def create_playlist(user_id: int, owner_name: str, name: str, description: str = "") -> dict:
    """Tạo playlist mới. Raise PlaylistError nếu đã tồn tại."""
    name = _validate_playlist_name(name)
    with _get_user_lock(user_id):
        if _find_playlist_path(user_id, name) is not None:
            raise PlaylistError(f"❌ Playlist **{name}** đã tồn tại. Dùng tên khác hoặc xóa playlist cũ.")

        data = {
            "name":        name,
            "owner_id":    user_id,
            "owner_name":  owner_name,
            "created_at":  _now(),
            "updated_at":  _now(),
            "description": (description or "")[:MAX_DESCRIPTION_LEN],
            "tracks":      [],
        }
        _save_playlist(data)
        return data


def delete_playlist(user_id: int, name: str) -> dict:
    """Xóa playlist. Raise PlaylistError nếu không tồn tại."""
    with _get_user_lock(user_id):
        path = _find_playlist_path(user_id, name)
        if path is None:
            raise PlaylistError(f"❌ Không tìm thấy playlist **{name}**.")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {"name": name, "tracks": []}
        path.unlink()
        return data


def rename_playlist(user_id: int, old_name: str, new_name: str) -> dict:
    """Đổi tên playlist (an toàn tuyệt đối, ghi mới trước khi xóa cũ)."""
    new_name = _validate_playlist_name(new_name)
    with _get_user_lock(user_id):
        old_path = _find_playlist_path(user_id, old_name)
        if old_path is None:
            raise PlaylistError(f"❌ Không tìm thấy playlist **{old_name}**.")
        try:
            data = json.loads(old_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise PlaylistError(f"❌ File playlist **{old_name}** bị lỗi định dạng.") from exc

        new_path = _playlist_path(user_id, new_name)
        existing_target = _find_playlist_path(user_id, new_name)
        is_same_file = old_path.resolve() == new_path.resolve()
        if existing_target is not None and existing_target.resolve() != old_path.resolve():
            raise PlaylistError(f"❌ Playlist **{new_name}** đã tồn tại.")

        data["name"]       = new_name
        data["updated_at"] = _now()
        _save_playlist(data)
        if not is_same_file and old_path.exists():
            old_path.unlink()
        return data


def list_playlists(user_id: int) -> list[dict]:
    """Trả về list metadata (không kèm tracks) của user."""
    with _get_user_lock(user_id):
        user_dir = PLAYLISTS_DIR / str(user_id)
        if not user_dir.exists():
            return []
        result = []
        for f in sorted(user_dir.glob("*.json")):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                result.append({
                    "name":        d.get("name", f.stem),
                    "description": d.get("description", ""),
                    "track_count": len(d.get("tracks", [])),
                    "created_at":  d.get("created_at", ""),
                    "updated_at":  d.get("updated_at", ""),
                })
            except Exception:
                pass
        return result


def get_playlist(user_id: int, name: str) -> dict:
    """Lấy đầy đủ dữ liệu playlist. Raise PlaylistError nếu không tìm thấy."""
    with _get_user_lock(user_id):
        data = _load_playlist(user_id, name)
        if data is None:
            raise PlaylistError(f"❌ Không tìm thấy playlist **{name}**.")
        return data


def add_track(user_id: int, name: str, track: dict) -> dict:
    """Thêm 1 track vào playlist. Trả về playlist đã cập nhật."""
    with _get_user_lock(user_id):
        data = get_playlist(user_id, name)
        data["tracks"].append(track)
        data["updated_at"] = _now()
        _save_playlist(data)
        return data


def add_tracks(user_id: int, name: str, tracks: list[dict], deduplicate: bool = False) -> dict:
    """Thêm nhiều tracks cùng lúc (tùy chọn chống trùng lặp theo webpage_url/url)."""
    with _get_user_lock(user_id):
        data = get_playlist(user_id, name)
        if deduplicate:
            existing_keys = {
                (t.get("webpage_url") or t.get("url") or "").strip()
                for t in data["tracks"]
                if (t.get("webpage_url") or t.get("url"))
            }
            for t in tracks:
                key = (t.get("webpage_url") or t.get("url") or "").strip()
                if key and key in existing_keys:
                    continue
                if key:
                    existing_keys.add(key)
                data["tracks"].append(t)
        else:
            data["tracks"].extend(tracks)
        data["updated_at"] = _now()
        _save_playlist(data)
        return data


def remove_track(user_id: int, name: str, index: int) -> tuple[dict, dict]:
    """
    Xóa track theo 1-based index.
    Trả về (playlist_data, removed_track).
    """
    with _get_user_lock(user_id):
        data = get_playlist(user_id, name)
        tracks = data["tracks"]
        if not (1 <= index <= len(tracks)):
            raise PlaylistError(f"❌ Số thứ tự không hợp lệ (playlist có {len(tracks)} bài).")
        removed = tracks.pop(index - 1)
        data["updated_at"] = _now()
        _save_playlist(data)
        return data, removed


def remove_track_range(user_id: int, name: str, start: int, end: int) -> tuple[dict, list]:
    """
    Xóa khoảng track theo 1-based index (inclusive).
    Trả về (playlist_data, list_removed).
    """
    with _get_user_lock(user_id):
        data = get_playlist(user_id, name)
        tracks = data["tracks"]
        n = len(tracks)
        if start > end:
            start, end = end, start
        if not (1 <= start <= n) or not (1 <= end <= n):
            raise PlaylistError(f"❌ Khoảng không hợp lệ (playlist có {n} bài).")
        removed = tracks[start - 1:end]
        del tracks[start - 1:end]
        data["updated_at"] = _now()
        _save_playlist(data)
        return data, removed


def shuffle_playlist(user_id: int, name: str) -> dict:
    """Xáo trộn thứ tự track trong playlist."""
    with _get_user_lock(user_id):
        data = get_playlist(user_id, name)
        random.shuffle(data["tracks"])
        data["updated_at"] = _now()
        _save_playlist(data)
        return data


def clone_playlist(from_user_id: int, from_name: str,
                   to_user_id: int, to_owner_name: str,
                   new_name: Optional[str] = None) -> dict:
    """
    Clone playlist từ user khác về user hiện tại (deadlock-free lock ordering).
    """
    first_id, second_id = sorted((from_user_id, to_user_id))
    with _get_user_lock(first_id):
        with _get_user_lock(second_id):
            source = get_playlist(from_user_id, from_name)
            target_name = _validate_playlist_name(new_name or source["name"])

            if _find_playlist_path(to_user_id, target_name) is not None:
                raise PlaylistError(f"❌ Bạn đã có playlist **{target_name}**. Dùng tên khác.")

            new_data = {
                "name":        target_name,
                "owner_id":    to_user_id,
                "owner_name":  to_owner_name,
                "created_at":  _now(),
                "updated_at":  _now(),
                "description": (f"(Clone từ {source['owner_name']}) " + source.get("description", ""))[:MAX_DESCRIPTION_LEN],
                "tracks":      copy.deepcopy(source["tracks"]),
            }
            _save_playlist(new_data)
            return new_data


def save_queue_as(user_id: int, owner_name: str, name: str, songs: list) -> dict:
    """
    Lưu list Song objects thành playlist mới (bảo toàn source & file_path).
    """
    name = _validate_playlist_name(name)
    with _get_user_lock(user_id):
        if _find_playlist_path(user_id, name) is not None:
            raise PlaylistError(f"❌ Playlist **{name}** đã tồn tại. Chọn tên khác hoặc xóa playlist cũ trước.")

        tracks = []
        for s in songs:
            if hasattr(s, "to_track_dict"):
                tracks.append(s.to_track_dict())
            else:
                tracks.append({
                    "title":       s.title,
                    "url":         s.url,
                    "webpage_url": s.webpage_url,
                    "duration":    s.duration,
                    "thumbnail":   s.thumbnail,
                    "uploader":    s.uploader,
                    "source":      getattr(s, "source", None) or _detect_source(s.webpage_url or s.url),
                    "file_path":   getattr(s, "file_path", ""),
                })

        data = {
            "name":        name,
            "owner_id":    user_id,
            "owner_name":  owner_name,
            "created_at":  _now(),
            "updated_at":  _now(),
            "description": f"Lưu từ queue lúc {_now()}",
            "tracks":      tracks,
        }
        _save_playlist(data)
        return data


def _detect_source(url: str) -> str:
    if not url:
        return "url"
    url_lower = url.lower()
    if "youtube.com" in url_lower or "youtu.be" in url_lower:
        return "youtube"
    if "soundcloud.com" in url_lower:
        return "soundcloud"
    if "drive.google.com" in url_lower or "drive.usercontent.google.com" in url_lower:
        return "gdrive"
    if url.startswith("local://") or url.startswith("/") or (len(url) > 1 and url[1] == ":"):
        return "local"
    return "url"


def is_unavailable_entry(data: Optional[dict]) -> bool:
    """Kiểm tra xem entry từ yt-dlp có phải video bị xóa / riêng tư / lỗi không."""
    if not data or not isinstance(data, dict):
        return True
    title = str(data.get("title") or "").strip().lower()
    if title in {"[private video]", "[deleted video]", "[unavailable video]", "private video", "deleted video"}:
        return True
    if not (data.get("url") or data.get("webpage_url") or data.get("id")):
        return True
    return False


def build_track_from_ytdl(data: dict, source_override: Optional[str] = None) -> dict:
    """Convert yt-dlp info dict → track dict chuẩn cho playlist."""
    raw_url = str(data.get("url") or "")
    webpage_url = str(data.get("webpage_url") or "")
    vid_id = str(data.get("id") or "")
    ie_key = str(data.get("ie_key") or data.get("extractor_key") or "").lower()

    # Chuẩn hóa bare YouTube ID từ flat playlist extraction
    if not webpage_url.startswith("http"):
        if raw_url.startswith("http"):
            webpage_url = raw_url
        elif vid_id and ("youtube" in ie_key or re.fullmatch(r"[A-Za-z0-9_-]{11}", vid_id)):
            webpage_url = f"https://www.youtube.com/watch?v={vid_id}"
        elif raw_url and re.fullmatch(r"[A-Za-z0-9_-]{11}", raw_url):
            webpage_url = f"https://www.youtube.com/watch?v={raw_url}"
            raw_url = webpage_url

    if not raw_url:
        raw_url = webpage_url

    source = source_override or _detect_source(webpage_url or raw_url)
    return {
        "title":       str(data.get("title") or "Unknown"),
        "url":         raw_url,
        "webpage_url": webpage_url,
        "duration":    int(data.get("duration") or 0),
        "thumbnail":   str(data.get("thumbnail") or ""),
        "uploader":    str(data.get("uploader") or data.get("channel") or "Unknown"),
        "source":      source,
    }


def build_local_track(file_path: str, title: str = "") -> dict:
    """Build track dict cho file local."""
    name = title or os.path.basename(file_path)
    return {
        "title":       name,
        "url":         f"local://{file_path}",
        "webpage_url": "",
        "duration":    0,
        "thumbnail":   "",
        "uploader":    "Local File",
        "source":      "local",
        "file_path":   file_path,
    }


def source_emoji(source: str) -> str:
    """Trả về emoji tương ứng với nguồn nhạc."""
    return {
        "youtube":    "🎵",
        "soundcloud": "🔊",
        "gdrive":     "☁️",
        "local":      "📁",
        "url":        "🌐",
    }.get(source, "🎵")


def total_duration(tracks: list[dict]) -> int:
    """Tổng thời lượng (giây)."""
    return sum(int(t.get("duration") or 0) for t in tracks)


def format_duration(seconds: int) -> str:
    if not seconds or seconds <= 0:
        return "∞"
    import datetime as dt
    return str(dt.timedelta(seconds=int(seconds)))
