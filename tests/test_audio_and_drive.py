import struct
import time
import wave
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import audio_source
import bot as bot_mod
import drive_handler as dh
import player as pl_engine


def test_song_handles_none_fields_and_brackets_safely():
    s = pl_engine.Song(
        {
            "title": "Test [Remix] (2026)",
            "url": "dQw4w9WgXcQ",
            "webpage_url": "",
            "duration": None,
            "thumbnail": "invalid-thumb",
            "uploader": None,
            "source": "youtube",
        }
    )
    assert s.uploader == "Unknown"
    assert s.thumbnail == ""
    assert s.duration == 0
    assert "[" not in s.title and "]" not in s.title
    embed = s.embed(position=1, total=5, elapsed=0)
    assert isinstance(embed, discord.Embed)


@pytest.mark.asyncio
async def test_queue_view_embed_under_4096_chars_and_clamps_page():
    guild = MagicMock(spec=discord.Guild)
    guild.id = 900
    gp = pl_engine.GuildPlayer(guild)
    gp.enqueue(
        [
            pl_engine.Song(
                {
                    "title": "X" * 200 + f"_{i}",
                    "webpage_url": f"https://youtube.com/watch?v=abcdefgh{i:03d}",
                    "duration": 210,
                    "uploader": "U",
                    "source": "youtube",
                }
            )
            for i in range(100)
        ]
    )
    view = bot_mod.QueueView(gp, page=999)
    embed = view.build_embed()
    assert view.page == 10
    assert len(embed.description) <= 4096


def test_real_ffmpeg_audio_source_from_local_wav(tmp_path):
    """Test tạo discord.FFmpegPCMAudio thật từ file WAV qua audio_source.create_audio_source."""
    audio_dir = dh.TEMP_DIR / "test_ffmpeg"
    audio_dir.mkdir(parents=True, exist_ok=True)
    wav_path = audio_dir / "tone.wav"
    try:
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(struct.pack("<hh", 0, 0) * 4800)

        src = audio_source.create_audio_source(
            stream_url=f"local://{wav_path.as_posix()}",
            source="local",
            volume=0.5,
        )
        assert isinstance(src, discord.PCMVolumeTransformer)
        src.cleanup()
    finally:
        if wav_path.exists():
            wav_path.unlink()
        if audio_dir.exists():
            try:
                audio_dir.rmdir()
            except Exception:
                pass


def test_drive_folder_parser_preserves_hyphenated_ids():
    html = (
        'aria-label="2 Con Wave.mp3" data-x="1" ssk=\'5:auSv138:1i532ZAH-9pCNrHsCWThG7A-s3nZgWIVc-0-16\' '
        'aria-label="Track Two.flac" data-x="2" ssk=\'5:abc:1IyXj_7BxBKuCeA6i13LI01vfejhsNpI6-0\''
    )
    tracks = dh.parse_drive_folder_html(html)
    assert len(tracks) == 2
    assert tracks[0]["title"] == "2 Con Wave.mp3"
    assert "1i532ZAH-9pCNrHsCWThG7A-s3nZgWIVc" in tracks[0]["url"]
    assert "1IyXj_7BxBKuCeA6i13LI01vfejhsNpI6" in tracks[1]["url"]


def test_drive_confirm_param_extraction_and_path_traversal_guard():
    html = '<form action="https://drive.usercontent.google.com/download"><input name="confirm" value="t"><input name="uuid" value="abc-123"></form>'
    params = dh._extract_confirm_params(html)
    assert params["confirm"] == "t"
    assert params["uuid"] == "abc-123"

    with pytest.raises(ValueError):
        dh.resolve_local_url("local://../../etc/passwd")


def test_youtube_mix_detection_and_unavailable_filtering_and_cache():
    assert audio_source.is_youtube_mix_watch_url("https://www.youtube.com/watch?v=abc12345678&list=RDabc12345678")
    assert audio_source.is_youtube_mix_watch_url("https://www.youtube.com/watch?v=abc12345678&list=RDMMabc123")
    assert audio_source.is_youtube_mix_watch_url("https://www.youtube.com/watch?v=abc12345678&list=LM")
    assert not audio_source.is_youtube_mix_watch_url("https://www.youtube.com/playlist?list=PL123456")
    assert not audio_source.is_youtube_mix_watch_url("https://www.youtube.com/watch?v=abc12345678&list=RDCLAK5uy_kset8DisdE7LSD4TNjEVvrKRTmG7a56sY")
    # Regression guard: do NOT force IPv4 source_address (causes 403 on IPv6 hosts)
    assert "source_address" not in audio_source.YTDL_BASE_OPTS

    assert audio_source.normalize_entry({"title": "[Private video]", "id": "abc12345678"}) is None
    assert audio_source.normalize_entry({"title": "[Deleted video]", "id": "abc12345678"}) is None

    norm = audio_source.normalize_entry({"title": "Nice Song", "id": "dQw4w9WgXcQ", "uploader": None})
    assert norm["webpage_url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert norm["uploader"] == "Unknown"
    assert norm["source"] == "youtube"

    cache = audio_source.StreamCache(ttl_seconds=1, max_size=2)
    cache.set("k1", {"url": "u1"})
    cache.set("k2", {"url": "u2"})
    assert cache.get("k1")["url"] == "u1"
    cache.set("k3", {"url": "u3"})  # evicts k2 (LRU)
    assert cache.get("k2") is None
    cache.invalidate("k1")
    assert cache.get("k1") is None


@pytest.mark.asyncio
async def test_mix_limit_picker_view_buttons_and_author_guard():
    author = MagicMock()
    author.id = 1001
    stranger = MagicMock()
    stranger.id = 9999

    picked = []

    async def on_pick(max_items, noplaylist, label):
        picked.append((max_items, noplaylist, label))

    view = bot_mod.MixLimitPickerView(author, on_pick)
    assert len(view.children) == 5

    # Stranger cannot click
    inter_bad = MagicMock()
    inter_bad.user = stranger
    inter_bad.response = MagicMock()
    inter_bad.response.send_message = AsyncMock()
    await view.btn_25.callback(inter_bad)
    inter_bad.response.send_message.assert_awaited_once()
    assert picked == []

    # Author clicks "25 bài"
    inter_ok = MagicMock()
    inter_ok.user = author
    inter_ok.response = MagicMock()
    inter_ok.response.defer = AsyncMock()
    inter_ok.message = MagicMock()
    inter_ok.message.edit = AsyncMock()
    await view.btn_25.callback(inter_ok)
    assert picked == [(25, False, "25 bài đầu")]

    # Author clicks "Chỉ bài này (1)" on a fresh view
    picked.clear()
    view_single = bot_mod.MixLimitPickerView(author, on_pick)
    await view_single.btn_single.callback(inter_ok)
    assert picked == [(None, True, "chỉ bài hiện tại (1 bài)")]

    # Author clicks "∞ Lấy tất cả" on a fresh view
    picked.clear()
    view_all = bot_mod.MixLimitPickerView(author, on_pick)
    await view_all.btn_all.callback(inter_ok)
    assert picked == [(None, False, "toàn bộ Mix")]


@pytest.mark.asyncio
async def test_resolve_gdrive_stream_handles_interstitial_confirm_form(monkeypatch):
    class FakeResp:
        def __init__(self, status, ctype, url, body=""):
            self.status = status
            self.headers = {"Content-Type": ctype}
            self.url = url
            self._body = body

        async def text(self, errors="ignore"):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.calls = 0

        def get(self, url, params=None, allow_redirects=True):
            self.calls += 1
            if self.calls == 1:
                html = '<form action="https://drive.usercontent.google.com/download"><input name="confirm" value="t"><input name="uuid" value="u123"></form>'
                return FakeResp(200, "text/html; charset=utf-8", url, html)
            return FakeResp(200, "audio/mpeg", "https://drive.usercontent.google.com/download?id=1i532ZAH-9pCNrHsCWThG7A-s3nZgWIVc&confirm=t&uuid=u123")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(dh.aiohttp, "ClientSession", FakeSession)
    resolved = await dh.resolve_gdrive_stream("https://drive.google.com/file/d/1i532ZAH-9pCNrHsCWThG7A-s3nZgWIVc/view")
    assert "confirm=t" in resolved
    assert "uuid=u123" in resolved
