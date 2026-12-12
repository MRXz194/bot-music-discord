"""
player.py — Engine phát nhạc cô lập theo từng server (GuildPlayer).
Xử lý queue, loop, shuffle, retry khi rớt stream, prefetch bài kế tiếp, và tránh race condition.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import random
import time
from typing import Callable, Optional

import discord

import audio_source
import playlist_manager as pm

log = logging.getLogger("musicbot.player")

LOOP_OFF      = 0
LOOP_PLAYLIST = 1
LOOP_SINGLE   = 2

MAX_QUEUE_SIZE         = 10000
MAX_HISTORY_SIZE       = 200
MAX_CONSECUTIVE_ERRORS = 5
STREAM_FRESH_TTL       = 1200.0  # 20 phút


# ─────────────────────────────────────────────────────────────
#  SONG MODEL
# ─────────────────────────────────────────────────────────────

class Song:
    def __init__(self, data: dict, requester=None):
        self.url: str = str(data.get("url") or "")
        raw_wp = str(data.get("webpage_url") or "")
        if not raw_wp and self.url.startswith(("http://", "https://")) and "googlevideo.com" not in self.url:
            raw_wp = self.url
        self.webpage_url: str = raw_wp

        raw_title = str(data.get("title") or "Unknown")
        self.title: str = (
            raw_title.replace("[", "(").replace("]", ")").replace("\n", " ").replace("\r", " ").strip()
            or "Unknown"
        )
        self.duration: int = int(data.get("duration") or 0)

        thumb = str(data.get("thumbnail") or "")
        self.thumbnail: str = thumb if thumb.startswith(("http://", "https://")) else ""

        self.uploader: str = str(data.get("uploader") or "Unknown")
        self.requester = requester
        self.source: str = str(data.get("source") or pm._detect_source(self.webpage_url or self.url))
        self.file_path: str = str(data.get("file_path") or "")

        # Runtime stream resolution cache
        self.stream_url: str = ""
        self.stream_headers: dict = dict(data.get("http_headers") or {})
        self.stream_fetched_at: float = 0.0
        self.retry_count: int = 0

    @property
    def duration_fmt(self) -> str:
        if not self.duration or self.duration <= 0:
            return "∞"
        return str(datetime.timedelta(seconds=int(self.duration)))

    @property
    def source_emoji(self) -> str:
        return pm.source_emoji(self.source)

    def clone_for_loop(self) -> "Song":
        cloned = Song(self.to_track_dict(), requester=self.requester)
        cloned.stream_url = self.stream_url
        cloned.stream_headers = dict(self.stream_headers)
        cloned.stream_fetched_at = self.stream_fetched_at
        cloned.retry_count = 0
        return cloned

    def to_track_dict(self) -> dict:
        return {
            "title":       self.title,
            "url":         self.url,
            "webpage_url": self.webpage_url,
            "duration":    self.duration,
            "thumbnail":   self.thumbnail,
            "uploader":    self.uploader,
            "source":      self.source,
            "file_path":   self.file_path,
        }

    def safe_title_link(self, max_len: int = 65) -> str:
        display = self.title[:max_len] + ("…" if len(self.title) > max_len else "")
        if self.webpage_url and self.webpage_url.startswith(("http://", "https://")):
            return f"[{display}]({self.webpage_url})"
        return f"**{display}**"

    def format_progress_bar(self, elapsed: int, width: int = 12) -> str:
        elapsed = max(0, int(elapsed))
        if not self.duration or self.duration <= 0:
            fmt_el = str(datetime.timedelta(seconds=elapsed))
            return f"🔴 `LIVE / {fmt_el}`"
        clamped = min(elapsed, self.duration)
        ratio = clamped / self.duration
        pos = min(width - 1, max(0, int(ratio * width)))
        bar = "▬" * pos + "🔘" + "▬" * (width - 1 - pos)
        fmt_el = str(datetime.timedelta(seconds=clamped))
        return f"`{bar}` `{fmt_el} / {self.duration_fmt}`"

    def embed(
        self,
        position: int = 0,
        total: int = 0,
        paused: bool = False,
        elapsed: int = 0,
        loop_label: str = "❌ OFF",
        volume: float = 0.5,
        queue_len: int = 0,
        next_song: Optional["Song"] = None,
        always_24_7: bool = True,
        audio_filter: str = "off",
    ) -> discord.Embed:
        status = "⏸ Đang tạm dừng" if paused else "🎵 Đang phát"
        color  = 0xFFA500 if paused else 0x1DB954
        desc_lines = [f"**{self.safe_title_link(75)}**"]
        desc_lines.append(self.format_progress_bar(elapsed))

        e = discord.Embed(
            title=status,
            description="\n".join(desc_lines),
            color=color,
        )
        e.set_author(name="Discord Music Bot • Chế độ 24/7" if always_24_7 else "Discord Music Bot")
        if self.thumbnail:
            e.set_thumbnail(url=self.thumbnail)

        req_val = self.requester.mention if hasattr(self.requester, "mention") else str(self.requester or "Unknown")
        e.add_field(name="👤 Uploader",     value=self.uploader[:50], inline=True)
        e.add_field(name="🙋 Yêu cầu bởi", value=req_val,            inline=True)
        e.add_field(name="📡 Nguồn",        value=f"{self.source_emoji} {self.source.capitalize()}", inline=True)

        pos_val = f"{position}/{total}" if total > 0 else "1/1"
        e.add_field(name="📋 Vị trí", value=pos_val,                  inline=True)
        e.add_field(name="🔁 Loop",   value=loop_label,               inline=True)
        e.add_field(name="🔊 Vol",    value=f"{int(volume * 100)}%", inline=True)

        if next_song is not None:
            e.add_field(
                name="⏭ Tiếp theo",
                value=f"{next_song.title[:55]} `[{next_song.duration_fmt}]`",
                inline=False,
            )

        footer_parts = ["🟢 24/7: BẬT" if always_24_7 else "⚪ 24/7: TẮT"]
        if audio_filter and audio_filter != "off":
            filter_label = audio_source.AUDIO_FILTER_LABELS.get(audio_filter, audio_filter)
            footer_parts.append(filter_label)
        footer_parts.append(f"Còn {queue_len} bài chờ" if queue_len > 0 else "Hàng chờ trống")
        e.set_footer(text="  |  ".join(footer_parts))
        return e


# ─────────────────────────────────────────────────────────────
#  GUILD PLAYER
# ─────────────────────────────────────────────────────────────

class GuildPlayer:
    """Quản lý toàn bộ trạng thái và engine phát nhạc riêng biệt cho 1 Discord Guild."""

    def __init__(
        self,
        guild: discord.Guild,
        loop_provider: Optional[Callable[[], asyncio.AbstractEventLoop]] = None,
        view_factory: Optional[Callable[["GuildPlayer"], discord.ui.View]] = None,
        idle_view_factory: Optional[Callable[["GuildPlayer"], discord.ui.View]] = None,
        reconnect_callback: Optional[Callable[[discord.Guild, Optional[int]], Awaitable[Optional[discord.VoiceClient]]]] = None,
    ):
        self.guild = guild
        self._loop_provider = loop_provider
        self.view_factory = view_factory
        self.idle_view_factory = idle_view_factory
        self.reconnect_callback = reconnect_callback

        self.queue: list[Song] = []
        self.played_history: list[Song] = []
        self.current: Optional[Song] = None

        self.loop: int = LOOP_OFF
        self.volume: float = 0.5
        self.always_24_7: bool = True  # Chế độ 24/7 mặc định BẬT
        self.audio_filter: str = "off"
        self.voice: Optional[discord.VoiceClient] = None
        self.last_voice_channel_id: Optional[int] = None
        self.manual_leave: bool = False
        self.text_channel: Optional[discord.abc.Messageable] = None
        self.now_playing_msg: Optional[discord.Message] = None

        self.play_count: int = 0
        self.error_streak: int = 0

        self.lock = asyncio.Lock()
        self.voice_lock = asyncio.Lock()

        self.playback_token: int = 0
        self.skip_requested: bool = False
        self.stopping: bool = False

        self.started_at: Optional[float] = None
        self.paused_at: Optional[float] = None
        self.paused_total: float = 0.0
        self.seek_offset: int = 0
        self.pending_seek: int = 0

        self.prefetch_task: Optional[asyncio.Task] = None
        self.disconnect_task: Optional[asyncio.Task] = None
        self.idle_leave_task: Optional[asyncio.Task] = None
        self.reconnect_resume_task: Optional[asyncio.Task] = None
        self.voice_wait_timeout: float = 5.0
        self.reconnect_resume_timeout: float = 60.0
        self._advance_pending: bool = False

    def _get_event_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        if self._loop_provider:
            try:
                return self._loop_provider()
            except Exception:
                pass
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def playing(self) -> bool:
        return self.voice is not None and self.voice.is_playing()

    def paused(self) -> bool:
        return self.voice is not None and self.voice.is_paused()

    def loop_label(self) -> str:
        if self.loop == LOOP_PLAYLIST:
            return "🔁 Playlist"
        if self.loop == LOOP_SINGLE:
            return "🔂 Single"
        return "❌ OFF"

    def elapsed_seconds(self) -> int:
        if self.started_at is None:
            return 0
        now = self.paused_at if self.paused_at is not None else time.monotonic()
        return max(0, self.seek_offset + int(now - self.started_at - self.paused_total))

    def mark_paused(self) -> None:
        if self.paused_at is None:
            self.paused_at = time.monotonic()

    def mark_resumed(self) -> None:
        if self.paused_at is not None:
            self.paused_total += time.monotonic() - self.paused_at
            self.paused_at = None

    def _cancel_prefetch(self) -> None:
        if self.prefetch_task and not self.prefetch_task.done():
            self.prefetch_task.cancel()
        self.prefetch_task = None

    def _cancel_disconnect_grace(self) -> None:
        if self.disconnect_task and not self.disconnect_task.done():
            self.disconnect_task.cancel()
        self.disconnect_task = None

    def _cancel_idle_leave(self) -> None:
        if self.idle_leave_task and not self.idle_leave_task.done():
            self.idle_leave_task.cancel()
        self.idle_leave_task = None

    def _cancel_reconnect_resume(self) -> None:
        if self.reconnect_resume_task and not self.reconnect_resume_task.done():
            self.reconnect_resume_task.cancel()
        self.reconnect_resume_task = None

    def _preserve_interrupted_current(self) -> bool:
        """
        Nếu bài đang phát bị ngắt ngang do rớt voice (chưa phát gần hết),
        đưa bài đó lại đầu queue kèm pending_seek để nối lại đúng đoạn vừa dừng.
        """
        if self.current is None or self.skip_requested:
            return False
        song = self.current
        elapsed = self.elapsed_seconds()
        self.current = None
        if song.duration > 0 and elapsed >= max(0, song.duration - 4):
            # Gần hết bài -> đưa vào lịch sử và để phát tiếp bài kế tiếp
            self.played_history.append(song)
            if len(self.played_history) > MAX_HISTORY_SIZE:
                self.played_history.pop(0)
            return False
        requeued = song.clone_for_loop()
        if requeued.webpage_url:
            audio_source.stream_cache.invalidate(requeued.webpage_url)
        if self.play_count > 0:
            self.play_count -= 1
        self.queue.insert(0, requeued)
        self.pending_seek = max(0, elapsed - 2) if elapsed >= 3 else 0
        return True

    def toggle_247(self) -> bool:
        self.always_24_7 = not self.always_24_7
        if self.always_24_7:
            self._cancel_idle_leave()
        return self.always_24_7

    # ── Queue Management ──────────────────────────────────────

    def enqueue(self, songs: list[Song], play_next: bool = False) -> tuple[int, int]:
        """Thêm bài vào queue (giới hạn MAX_QUEUE_SIZE). Trả về (added, dropped)."""
        available = max(0, MAX_QUEUE_SIZE - len(self.queue))
        to_add = songs[:available]
        dropped = len(songs) - len(to_add)
        if not to_add:
            return 0, dropped
        if play_next:
            for idx, s in enumerate(to_add):
                self.queue.insert(idx, s)
        else:
            self.queue.extend(to_add)
        return len(to_add), dropped

    def shuffle(self) -> bool:
        if not self.queue:
            return False
        random.shuffle(self.queue)
        return True

    def remove_track(self, index_1based: int) -> Song:
        if not (1 <= index_1based <= len(self.queue)):
            raise IndexError(f"Số thứ tự không hợp lệ (queue có {len(self.queue)} bài).")
        return self.queue.pop(index_1based - 1)

    def remove_range(self, start_1based: int, end_1based: int) -> list[Song]:
        if start_1based > end_1based:
            start_1based, end_1based = end_1based, start_1based
        n = len(self.queue)
        if not (1 <= start_1based <= n) or not (1 <= end_1based <= n):
            raise IndexError(f"Khoảng không hợp lệ (queue có {n} bài).")
        removed = self.queue[start_1based - 1:end_1based]
        del self.queue[start_1based - 1:end_1based]
        return removed

    def move_track(self, src_1based: int, dst_1based: int) -> Song:
        n = len(self.queue)
        if not (1 <= src_1based <= n) or not (1 <= dst_1based <= n):
            raise IndexError(f"Vị trí không hợp lệ (queue có {n} bài).")
        song = self.queue.pop(src_1based - 1)
        self.queue.insert(dst_1based - 1, song)
        return song

    def skipto(self, index_1based: int) -> Song:
        n = len(self.queue)
        if not (1 <= index_1based <= n):
            raise IndexError(f"Vị trí không hợp lệ (queue có {n} bài).")
        target = self.queue[index_1based - 1]
        if index_1based > 1:
            del self.queue[:index_1based - 1]
        self.skip_requested = True
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()
        return target

    def pick_track(self, index_1based: int) -> Song:
        """Chọn bài thứ N phát ngay lập tức mà KHÔNG xóa các bài đứng trước nó trong queue."""
        n = len(self.queue)
        if not (1 <= index_1based <= n):
            raise IndexError(f"Vị trí không hợp lệ (queue có {n} bài).")
        target = self.queue.pop(index_1based - 1)
        self.queue.insert(0, target)
        self.skip_requested = True
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()
        return target

    def search_queue(self, keyword: str, limit: int = 15) -> list[tuple[int, Song]]:
        """Tìm bài trong queue theo từ khóa (trả về list (vị_trí_1based, Song))."""
        kw = keyword.strip().lower()
        if not kw:
            return []
        matches: list[tuple[int, Song]] = []
        for idx, song in enumerate(self.queue, 1):
            if kw in song.title.lower() or kw in song.uploader.lower():
                matches.append((idx, song))
                if len(matches) >= limit:
                    break
        return matches

    def clear_queue(self) -> int:
        count = len(self.queue)
        self.queue.clear()
        return count

    # ── Playback Controls ─────────────────────────────────────

    def set_volume(self, vol_percent: int) -> int:
        clamped = max(0, min(100, int(vol_percent)))
        self.volume = clamped / 100.0
        if self.voice and getattr(self.voice, "source", None) is not None:
            try:
                self.voice.source.volume = self.volume
            except Exception:
                pass
        return clamped

    def pause(self) -> bool:
        if self.playing():
            self.voice.pause()
            self.mark_paused()
            return True
        return False

    def resume(self) -> bool:
        if self.paused():
            self.voice.resume()
            self.mark_resumed()
            return True
        return False

    def skip(self) -> bool:
        if self.playing() or self.paused():
            self.skip_requested = True
            self.voice.stop()
            return True
        return False

    def cycle_loop(self) -> int:
        if self.loop == LOOP_OFF:
            self.loop = LOOP_PLAYLIST
        elif self.loop == LOOP_PLAYLIST:
            self.loop = LOOP_SINGLE
        else:
            self.loop = LOOP_OFF
        return self.loop

    async def back(self, channel=None) -> Optional[Song]:
        """Quay lại bài vừa phát trước đó."""
        if not self.played_history:
            return None
        prev_song = self.played_history.pop()
        prev_song.retry_count = 0

        if self.current is not None:
            curr_copy = self.current.clone_for_loop()
            self.queue.insert(0, curr_copy)
        self.queue.insert(0, prev_song)
        self.current = None
        self.skip_requested = False

        self.playback_token += 1
        was_active = self.voice is not None and (self.voice.is_playing() or self.voice.is_paused())
        if was_active:
            self.voice.stop()

        await self.advance(channel or self.text_channel)
        return prev_song

    async def replay(self, channel=None) -> Optional[Song]:
        """Phát lại bài hiện tại từ đầu."""
        target = self.current or (self.played_history[-1] if self.played_history else None)
        if target is None:
            return None
        requeued = target.clone_for_loop()
        if self.current is not None and self.play_count > 0:
            self.play_count -= 1
        self.queue.insert(0, requeued)
        self.current = None
        self.skip_requested = False
        self.pending_seek = 0

        self.playback_token += 1
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()

        await self.advance(channel or self.text_channel)
        return requeued

    async def seek_to(self, seconds: int, channel=None) -> Optional[Song]:
        """Tua bài đang phát tới vị trí `seconds`."""
        if self.current is None:
            return None
        target_sec = max(0, int(seconds))
        if self.current.duration > 0:
            target_sec = min(target_sec, max(0, self.current.duration - 1))
        requeued = self.current.clone_for_loop()
        if self.play_count > 0:
            self.play_count -= 1
        self.queue.insert(0, requeued)
        self.current = None
        self.skip_requested = False
        self.pending_seek = target_sec

        self.playback_token += 1
        if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
            self.voice.stop()

        await self.advance(channel or self.text_channel)
        return requeued

    async def set_filter(self, filter_name: str, channel=None) -> str:
        """Đổi bộ lọc âm thanh (off / bassboost / nightcore / slowed / 8d) và áp dụng ngay."""
        key = filter_name.lower().strip()
        if key not in audio_source.AUDIO_FILTERS:
            raise ValueError(f"Filter không hợp lệ: {filter_name}")
        self.audio_filter = key
        if self.current is not None and (self.playing() or self.paused()):
            current_elapsed = self.elapsed_seconds()
            await self.seek_to(current_elapsed, channel=channel)
        return key

    def reset(self, clear_loop: bool = False) -> None:
        self.stopping = True
        self.playback_token += 1
        self._cancel_prefetch()
        self._cancel_reconnect_resume()
        self.queue.clear()
        self.played_history.clear()
        self.current = None
        self.skip_requested = False
        self.play_count = 0
        self.error_streak = 0
        self.started_at = None
        self.paused_at = None
        self.paused_total = 0.0
        self.seek_offset = 0
        self.pending_seek = 0
        if clear_loop:
            self.loop = LOOP_OFF

    async def stop_and_reset(self, clear_loop: bool = False) -> None:
        self.reset(clear_loop=clear_loop)
        try:
            if self.voice and (self.voice.is_playing() or self.voice.is_paused()):
                self.voice.stop()
            await self._disable_old_now_playing()
        finally:
            self.stopping = False

    # ── UI Helpers ────────────────────────────────────────────

    def build_now_playing_embed(self) -> Optional[discord.Embed]:
        if not self.current:
            return None
        total = self.play_count + len(self.queue)
        next_song = self.queue[0] if self.queue else None
        return self.current.embed(
            position=self.play_count,
            total=total,
            paused=self.paused(),
            elapsed=self.elapsed_seconds(),
            loop_label=self.loop_label(),
            volume=self.volume,
            queue_len=len(self.queue),
            next_song=next_song,
            always_24_7=self.always_24_7,
            audio_filter=self.audio_filter,
        )

    async def _disable_old_now_playing(self) -> None:
        msg = self.now_playing_msg
        self.now_playing_msg = None
        if msg is None:
            return
        try:
            await msg.edit(view=None)
        except Exception:
            pass

    async def sync_now_playing_msg(self) -> None:
        msg = self.now_playing_msg
        if msg is None or not self.current:
            return
        embed = self.build_now_playing_embed()
        view = self.view_factory(self) if self.view_factory else None
        try:
            await msg.edit(embed=embed, view=view)
        except Exception:
            pass

    async def _send_channel_embed(self, channel, embed: discord.Embed) -> None:
        if channel is None:
            return
        try:
            await channel.send(embed=embed)
        except Exception:
            pass

    # ── Core Playback Engine ──────────────────────────────────

    async def _prefetch_next(self, token: int) -> None:
        try:
            await asyncio.sleep(2.0)
            if token != self.playback_token or self.stopping or not self.queue:
                return
            next_song = self.queue[0]
            if next_song.stream_url and (time.monotonic() - next_song.stream_fetched_at) < STREAM_FRESH_TTL:
                return
            info = await audio_source.resolve_stream_info(
                webpage_url=next_song.webpage_url,
                url=next_song.url,
                source=next_song.source,
                force_refresh=False,
            )
            if info and info.get("url") and token == self.playback_token:
                next_song.stream_url = info["url"]
                next_song.stream_headers = dict(info.get("http_headers") or {})
                next_song.stream_fetched_at = time.monotonic()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.debug("[Guild %s] Prefetch error: %s", getattr(self.guild, "id", "?"), exc)

    async def advance(self, channel=None) -> None:
        if channel is not None:
            self.text_channel = channel
        ch = self.text_channel

        if self.lock.locked():
            self._advance_pending = True
            return

        while True:
            self._advance_pending = False
            await self._advance_locked(ch)
            if (
                not self._advance_pending
                or self.stopping
                or self.playing()
                or self.paused()
                or not self.queue
            ):
                return

    async def _advance_locked(self, ch) -> None:
        async with self.lock:
            if self.stopping:
                return

            # Nếu đang phát hoặc đang pause thì không chen ngang
            vc_live = getattr(self.guild, "voice_client", None) or self.voice
            if vc_live and (vc_live.is_playing() or vc_live.is_paused()):
                return

            # Chờ voice reconnect (mặc định tối đa 5 giây, đọc lại voice_client MỖI vòng lặp)
            vc = None
            step = 0.5 if self.voice_wait_timeout >= 0.5 else max(0.05, float(self.voice_wait_timeout))
            wait_steps = max(1, int(round(float(self.voice_wait_timeout) / step)))
            for _ in range(wait_steps):
                if self.stopping or self.manual_leave:
                    return
                candidate = getattr(self.guild, "voice_client", None) or self.voice
                if candidate and candidate.is_connected():
                    vc = candidate
                    break
                await asyncio.sleep(step)

            if not vc or not vc.is_connected():
                if self.stopping or self.manual_leave:
                    self.current = None
                    return
                self._preserve_interrupted_current()
                # Thử tự dọn zombie VoiceClient & reconnect thẳng vào kênh voice cũ nếu queue vẫn còn bài
                if (self.queue or self.current) and self.reconnect_callback is not None:
                    vc_ref = getattr(self.guild, "voice_client", None) or self.voice
                    channel_id = self.last_voice_channel_id or getattr(getattr(vc_ref, "channel", None), "id", None)
                    if channel_id:
                        try:
                            reconnected = await self.reconnect_callback(self.guild, channel_id)
                            if reconnected and reconnected.is_connected():
                                vc = reconnected
                        except Exception as exc:
                            log.warning("[Guild %s] Auto-reconnect callback failed: %s", getattr(self.guild, "id", "?"), exc)

            if not vc or not vc.is_connected():
                # Không xóa queue — đặt watcher chờ voice nối lại rồi tự phát tiếp
                self.current = None
                if (
                    self.queue
                    and not self.stopping
                    and not self.manual_leave
                    and (self.always_24_7 or self.disconnect_task is not None)
                ):
                    self._schedule_reconnect_resume(ch)
                return

            self._cancel_reconnect_resume()
            self.voice = vc
            self._cancel_prefetch()

            while True:
                if self.stopping:
                    return

                # 1. Chọn bài tiếp theo
                if self.loop == LOOP_SINGLE and self.current and not self.skip_requested:
                    song = self.current.clone_for_loop()
                else:
                    if self.current is not None:
                        self.played_history.append(self.current)
                        if len(self.played_history) > MAX_HISTORY_SIZE:
                            self.played_history.pop(0)
                        if self.loop == LOOP_PLAYLIST and len(self.queue) < MAX_QUEUE_SIZE:
                            self.queue.append(self.current.clone_for_loop())

                    if self.queue:
                        song = self.queue.pop(0)
                    else:
                        self.current = None
                        self.skip_requested = False
                        self.started_at = None
                        self.paused_at = None
                        self.paused_total = 0.0
                        self.seek_offset = 0
                        self.pending_seek = 0
                        await self._disable_old_now_playing()
                        if not self.stopping and ch is not None:
                            if self.always_24_7:
                                idle_desc = (
                                    "🌙 **Đã phát hết danh sách!**\n"
                                    "Bot vẫn đang giữ kết nối **24/7** trong kênh voice.\n"
                                    "Bấm nút bên dưới hoặc gõ `play` / `pl load` để nghe tiếp."
                                )
                            else:
                                idle_desc = "✅ **Đã phát hết danh sách.** Thêm bài bằng `play` hoặc `pl load`!"
                            idle_view = self.idle_view_factory(self) if self.idle_view_factory else None
                            try:
                                await ch.send(
                                    embed=discord.Embed(description=idle_desc, color=0x1DB954),
                                    view=idle_view,
                                )
                            except Exception:
                                pass
                        return

                self.skip_requested = False

                # 2. Resolve stream URL (tận dụng prefetch nếu còn mới)
                info = None
                extract_err: Optional[str] = None
                use_prefetched = (
                    song.stream_url
                    and song.retry_count == 0
                    and (time.monotonic() - song.stream_fetched_at) < STREAM_FRESH_TTL
                )
                if use_prefetched:
                    info = {
                        "url": song.stream_url,
                        "http_headers": song.stream_headers,
                    }
                else:
                    try:
                        info = await audio_source.resolve_stream_info(
                            webpage_url=song.webpage_url,
                            url=song.url,
                            source=song.source,
                            force_refresh=(song.retry_count > 0),
                        )
                    except Exception as exc:
                        extract_err = str(exc)

                if self.stopping:
                    return

                # Kiểm tra nếu kết nối voice bị ngắt trong lúc đang await extract
                vc = getattr(self.guild, "voice_client", None) or self.voice
                if not vc or not vc.is_connected():
                    self.queue.insert(0, song)
                    self.current = None
                    return
                self.voice = vc

                if not info or not info.get("url"):
                    self.error_streak += 1
                    self.current = None
                    reason = f" ({extract_err})" if extract_err else ""
                    if self.error_streak >= MAX_CONSECUTIVE_ERRORS:
                        self.error_streak = 0
                        await self._send_channel_embed(
                            ch,
                            discord.Embed(
                                description=(
                                    f"❌ Lỗi **{MAX_CONSECUTIVE_ERRORS} bài liên tiếp** — đã tạm dừng để tránh treo bot.\n"
                                    f"Queue còn **{len(self.queue)} bài** vẫn được giữ nguyên. Gõ `play` hoặc `skip` để thử tiếp."
                                ),
                                color=0xFF6B6B,
                            ),
                        )
                        return
                    await self._send_channel_embed(
                        ch,
                        discord.Embed(
                            description=f"❌ Không phát được **{song.title[:50]}**{reason}, đang chuyển bài tiếp…",
                            color=0xFF6B6B,
                        ),
                    )
                    await asyncio.sleep(0.1)
                    continue

                # Cập nhật metadata mới nhất nếu có
                if info.get("title"):
                    song.title = str(info["title"]).replace("[", "(").replace("]", ")").strip() or song.title
                if info.get("duration"):
                    song.duration = int(info["duration"])
                if info.get("thumbnail") and str(info["thumbnail"]).startswith(("http://", "https://")):
                    song.thumbnail = str(info["thumbnail"])
                if info.get("uploader"):
                    song.uploader = str(info["uploader"])

                song.stream_url = str(info["url"])
                song.stream_headers = dict(info.get("http_headers") or {})
                song.stream_fetched_at = time.monotonic()

                # 3. Tạo FFmpeg source
                seek_pos = self.pending_seek
                self.pending_seek = 0
                try:
                    extra_src_kwargs = {}
                    if seek_pos > 0:
                        extra_src_kwargs["seek_seconds"] = seek_pos
                    if self.audio_filter and self.audio_filter != "off":
                        extra_src_kwargs["audio_filter"] = self.audio_filter
                    src = audio_source.create_audio_source(
                        stream_url=song.stream_url,
                        source=song.source,
                        volume=self.volume,
                        http_headers=song.stream_headers,
                        **extra_src_kwargs,
                    )
                except Exception as exc:
                    self.error_streak += 1
                    self.current = None
                    log.error("[Guild %s] create_audio_source failed for %s: %s", getattr(self.guild, "id", "?"), song.title, exc)
                    if self.error_streak >= MAX_CONSECUTIVE_ERRORS:
                        self.error_streak = 0
                        await self._send_channel_embed(
                            ch,
                            discord.Embed(
                                description=(
                                    f"❌ Lỗi FFmpeg **{MAX_CONSECUTIVE_ERRORS} bài liên tiếp** — tạm dừng.\n"
                                    f"Queue còn **{len(self.queue)} bài** vẫn được giữ nguyên."
                                ),
                                color=0xFF6B6B,
                            ),
                        )
                        return
                    await self._send_channel_embed(
                        ch,
                        discord.Embed(
                            description=f"❌ Lỗi âm thanh **{song.title[:50]}** ({exc}), bỏ qua…",
                            color=0xFF6B6B,
                        ),
                    )
                    await asyncio.sleep(0.1)
                    continue

                # 4. Bắt đầu phát
                self._cancel_idle_leave()
                self.error_streak = 0
                self.current = song
                self.play_count += 1
                self.seek_offset = seek_pos
                self.started_at = time.monotonic()
                self.paused_at = None
                self.paused_total = 0.0

                self.playback_token += 1
                my_token = self.playback_token
                loop = self._get_event_loop()

                def after(err, _token=my_token, _loop=loop):
                    if _loop and not _loop.is_closed():
                        asyncio.run_coroutine_threadsafe(self._on_track_end(_token, err), _loop)

                try:
                    vc.play(src, after=after)
                    log.info(
                        "[Guild %s] Playing: %s (source=%s, queue=%d)",
                        getattr(self.guild, "id", "?"),
                        song.title[:60],
                        song.source,
                        len(self.queue),
                    )
                except Exception as exc:
                    self.error_streak += 1
                    self.current = None
                    log.error("[Guild %s] vc.play failed: %s", getattr(self.guild, "id", "?"), exc)
                    await asyncio.sleep(0.1)
                    continue

                await self._disable_old_now_playing()
                embed = self.build_now_playing_embed()
                view = self.view_factory(self) if self.view_factory else None
                if ch is not None and embed is not None:
                    try:
                        self.now_playing_msg = await ch.send(embed=embed, view=view)
                    except Exception:
                        self.now_playing_msg = None

                if self.queue and loop is not None:
                    self.prefetch_task = loop.create_task(self._prefetch_next(my_token))
                return

    def _schedule_reconnect_resume(self, ch) -> None:
        self._cancel_reconnect_resume()
        loop = self._get_event_loop()
        if loop is None or loop.is_closed():
            return

        async def _worker():
            try:
                deadline = time.monotonic() + max(2.0, float(self.reconnect_resume_timeout))
                interval = min(2.0, max(0.1, float(self.reconnect_resume_timeout) / 5.0))
                while time.monotonic() < deadline:
                    await asyncio.sleep(interval)
                    if self.stopping or self.manual_leave or not self.queue:
                        return
                    if self.playing() or self.paused():
                        return

                    candidate = getattr(self.guild, "voice_client", None) or self.voice
                    if candidate and candidate.is_connected():
                        self.voice = candidate
                        log.info(
                            "[Guild %s] Voice reconnected — auto-resuming queue (%d tracks).",
                            getattr(self.guild, "id", "?"),
                            len(self.queue),
                        )
                        await self.advance(ch or self.text_channel)
                        return

                    if self.reconnect_callback is not None and self.last_voice_channel_id and self.disconnect_task is None:
                        try:
                            reconnected = await self.reconnect_callback(self.guild, self.last_voice_channel_id)
                            if reconnected and reconnected.is_connected():
                                self.voice = reconnected
                                log.info(
                                    "[Guild %s] Force-reconnected voice — auto-resuming queue (%d tracks).",
                                    getattr(self.guild, "id", "?"),
                                    len(self.queue),
                                )
                                await self.advance(ch or self.text_channel)
                                return
                        except Exception as exc:
                            log.debug("[Guild %s] Reconnect watcher retry failed: %s", getattr(self.guild, "id", "?"), exc)
            except asyncio.CancelledError:
                pass
            finally:
                self.reconnect_resume_task = None

        self.reconnect_resume_task = loop.create_task(_worker())

    async def _on_track_end(self, my_token: int, err) -> None:
        if my_token != self.playback_token or self.stopping:
            return

        if err:
            log.warning("[Guild %s] Player after callback error: %s", getattr(self.guild, "id", "?"), err)

        vc_live = getattr(self.guild, "voice_client", None) or self.voice
        voice_lost = not vc_live or not vc_live.is_connected()

        if voice_lost and not self.skip_requested and self.current is not None:
            interrupted_title = self.current.title
            preserved = self._preserve_interrupted_current()
            log.warning(
                "[Guild %s] Voice disconnected mid-track '%s' (preserved=%s, pending_seek=%ds) — waiting for reconnect.",
                getattr(self.guild, "id", "?"),
                interrupted_title[:50],
                preserved,
                self.pending_seek,
            )
            await self.advance(self.text_channel)
            return

        # Phát hiện stream chết sớm (<3s cho bài dài >=15s) để tự refresh URL & thử lại 1 lần
        if (
            not self.skip_requested
            and self.current is not None
            and self.current.retry_count < 1
            and (err is not None or (self.current.duration >= 15 and self.elapsed_seconds() < 3))
        ):
            failed_song = self.current
            log.warning(
                "[Guild %s] Stream ended prematurely (%ss/%ss, err=%s) — retrying '%s'",
                getattr(self.guild, "id", "?"),
                self.elapsed_seconds(),
                failed_song.duration,
                err,
                failed_song.title,
            )
            if failed_song.webpage_url:
                audio_source.stream_cache.invalidate(failed_song.webpage_url)
            failed_song.stream_url = ""
            failed_song.stream_fetched_at = 0.0
            failed_song.retry_count += 1
            self.queue.insert(0, failed_song)
            self.current = None
            await asyncio.sleep(0.1)

        await self.advance(self.text_channel)
