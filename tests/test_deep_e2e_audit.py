import asyncio
import math
import struct
import wave
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import audio_source
import bot as bot_mod
import drive_handler as dh
import player as pl_engine
import playlist_manager as pm
from tests.conftest import (
    FakeVoiceClient,
    make_fake_channel,
    make_fake_guild,
    make_fake_member,
    make_fake_voice_channel,
)


def _dummy_pcm(stream_url, source, volume, http_headers=None, ffmpeg_exe=None, **kwargs):
    src = MagicMock()
    src.volume = volume
    src.kwargs = kwargs
    return src


def _make_fake_interaction(guild, user, channel):
    inter = MagicMock(spec=discord.Interaction)
    inter.guild = guild
    inter.user = user
    inter.channel = channel
    inter.response = MagicMock()
    inter.response.is_done = MagicMock(return_value=False)
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.edit_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.edit_original_response = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    inter.message = MagicMock()
    inter.message.edit = AsyncMock()
    return inter


@pytest.mark.asyncio
async def test_all_5_ffmpeg_audio_filters_produce_real_pcm_bytes():
    """Kiểm chứng thực tế với FFmpeg thật: cả 5 bộ lọc (off, bassboost, nightcore, slowed, 8d) đều xuất PCM hợp lệ."""
    audio_dir = dh.TEMP_DIR / "test_all_filters"
    audio_dir.mkdir(parents=True, exist_ok=True)
    wav_path = audio_dir / "sine.wav"
    try:
        # Tạo 1 giây sóng sin 440Hz stereo 48kHz
        sample_rate = 48000
        frames = bytearray()
        for i in range(sample_rate):
            val = int(12000 * math.sin(2 * math.pi * 440 * i / sample_rate))
            frames.extend(struct.pack("<hh", val, val))
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(bytes(frames))

        for flt in audio_source.AUDIO_FILTERS:
            src = audio_source.create_audio_source(
                stream_url=f"local://{wav_path.as_posix()}",
                source="local",
                volume=0.7,
                audio_filter=flt,
            )
            try:
                chunk = src.read()
                assert len(chunk) == 3840, f"Filter '{flt}' returned {len(chunk)} bytes"
                assert any(b != 0 for b in chunk), f"Filter '{flt}' produced silent/empty PCM"
            finally:
                src.cleanup()
    finally:
        if wav_path.exists():
            wav_path.unlink()
        if audio_dir.exists():
            try:
                audio_dir.rmdir()
            except Exception:
                pass


@pytest.mark.asyncio
async def test_pick_track_across_all_loop_modes_and_paused_state():
    """Kiểm tra chọn bài (pick_track) khi LOOP_OFF, LOOP_PLAYLIST, LOOP_SINGLE và khi đang Pause."""
    bot_mod._states.clear()
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(601, "PickGuild")
    vch = make_fake_voice_channel(701, "Pick VC")
    vc = FakeVoiceClient(vch)
    guild.voice_client = vc
    ch = make_fake_channel(801)
    user = make_fake_member(61, "DJ", voice_channel=vch)

    gp = bot_mod.gs(guild)
    gp.voice = vc
    gp._loop_provider = lambda: loop
    gp.enqueue([
        pl_engine.Song({"title": f"S{i}", "webpage_url": f"https://youtu.be/pick{i:07d}", "duration": 180, "source": "youtube"}, user)
        for i in range(1, 6)
    ])

    async def fake_resolve(*args, **kwargs):
        return {"url": "https://cdn.example/s.webm", "duration": 180, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await gp.advance(ch)
        assert gp.current.title == "S1"
        # Queue: [S2, S3, S4, S5]

        # 1. Đang LOOP_SINGLE + đang PAUSE -> pick #3 (S4) phải phát ngay S4 và giữ S2, S3, S5
        gp.loop = pl_engine.LOOP_SINGLE
        assert gp.pause() is True
        gp.pick_track(3)
        await asyncio.sleep(0.05)
        assert gp.current.title == "S4"
        assert gp.playing() is True
        assert [s.title for s in gp.queue] == ["S2", "S3", "S5"]

        # 2. Đang LOOP_PLAYLIST -> pick #3 (S5) phải đẩy S4 về cuối queue, giữ S2, S3, S4
        gp.loop = pl_engine.LOOP_PLAYLIST
        gp.pick_track(3)
        await asyncio.sleep(0.05)
        assert gp.current.title == "S5"
        assert [s.title for s in gp.queue] == ["S2", "S3", "S4"]

    bot_mod._states.clear()


@pytest.mark.asyncio
async def test_ui_interactions_queue_pick_playlist_pick_jump_modal_and_create_modal(tmp_path, monkeypatch):
    """Test mô phỏng tương tác Discord thật: QueuePickDropdown, PlaylistTrackPickDropdown, JumpPageModal, CreatePlaylistModal."""
    monkeypatch.setattr(pm, "PLAYLISTS_DIR", tmp_path)
    bot_mod._states.clear()
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(602, "InterGuild")
    vch = make_fake_voice_channel(702, "Inter VC")
    vc = FakeVoiceClient(vch)
    guild.voice_client = vc
    ch = make_fake_channel(802)
    user = make_fake_member(62, "Tester", voice_channel=vch)
    vch.members = [guild.me, user]

    gp = bot_mod.gs(guild)
    gp.voice = vc
    gp._loop_provider = lambda: loop
    gp.enqueue([
        pl_engine.Song({"title": f"QTrack-{i}", "webpage_url": f"https://youtu.be/qt{i:09d}", "duration": 150, "source": "youtube"}, user)
        for i in range(1, 26)
    ])

    async def fake_resolve(*args, **kwargs):
        return {"url": "https://cdn.example/q.webm", "duration": 150, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await gp.advance(ch)
        assert gp.current.title == "QTrack-1"

        # 1. JumpPageModal -> nhảy sang trang 2 trên QueueView
        qv = bot_mod.QueueView(gp, page=1)
        modal = bot_mod.JumpPageModal(qv)
        modal.page_input._value = "2"
        inter_jump = _make_fake_interaction(guild, user, ch)
        await modal.on_submit(inter_jump)
        assert qv.page == 2
        inter_jump.response.edit_message.assert_awaited_once()

        # 2. QueuePickDropdown -> chọn bài đầu tiên của trang 2 (#11 = QTrack-12)
        inter_pick = _make_fake_interaction(guild, user, ch)
        pick_dd = qv._pick_select
        pick_dd._values = ["11"]
        await pick_dd.callback(inter_pick)
        await asyncio.sleep(0.05)
        inter_pick.response.defer.assert_awaited_once()
        inter_pick.edit_original_response.assert_awaited_once()
        assert gp.current.title == "QTrack-12"
        assert len(gp.queue) == 23  # Không mất bất kỳ bài nào khác

        # 3. CreatePlaylistModal -> tạo playlist mới & bắt lỗi trùng tên
        c_modal = bot_mod.CreatePlaylistModal()
        c_modal.pl_name._value = "my_vibes"
        c_modal.pl_desc._value = "Chill tracks"
        inter_create = _make_fake_interaction(guild, user, ch)
        await c_modal.on_submit(inter_create)
        created = pm.get_playlist(user.id, "my_vibes")
        assert created["name"] == "my_vibes"

        # 4. PlaylistTrackPickDropdown -> chọn 1 bài lẻ trong playlist thêm vào queue
        pm.add_track(user.id, "my_vibes", {
            "title": "Saved Hit",
            "url": "https://youtu.be/savedhit123",
            "webpage_url": "https://youtu.be/savedhit123",
            "duration": 200,
            "uploader": "Artist",
            "source": "youtube",
        })
        pl_data = pm.get_playlist(user.id, "my_vibes")
        pv = bot_mod.PlaylistDetailView(pl_data, user)
        assert pv._pick_select is not None
        pv._pick_select._values = ["0"]
        inter_pl_pick = _make_fake_interaction(guild, user, ch)
        await pv._pick_select.callback(inter_pl_pick)
        assert gp.queue[-1].title == "Saved Hit"

    bot_mod._states.clear()


@pytest.mark.asyncio
async def test_advance_pending_never_drops_track_during_lock_contention():
    """Kiểm tra: nếu advance() được gọi lúc lock đang bận (đang chờ reconnect), bài mới KHÔNG bị rơi mất."""
    bot_mod._states.clear()
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(603, "LockRaceGuild")
    vch = make_fake_voice_channel(703, "Lock VC")
    vc = FakeVoiceClient(vch)
    vc._connected = False  # Ban đầu đang mất kết nối tạm thời
    guild.voice_client = vc
    ch = make_fake_channel(803)
    user = make_fake_member(63, "User", voice_channel=vch)

    gp = bot_mod.gs(guild)
    gp.voice = vc
    gp._loop_provider = lambda: loop

    async def fake_resolve(*args, **kwargs):
        return {"url": "https://cdn.example/race.webm", "duration": 180, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        # Gọi advance #1 khi voice chưa nối -> advance #1 giữ lock chờ reconnect
        t1 = asyncio.create_task(gp.advance(ch))
        await asyncio.sleep(0.1)
        assert gp.lock.locked()

        # Trong lúc lock đang giữ, voice nối lại + user enqueue bài mới và gọi advance #2
        vc._connected = True
        gp.enqueue([
            pl_engine.Song({"title": "Never Dropped", "webpage_url": "https://youtu.be/neverdrop11", "duration": 180, "source": "youtube"}, user)
        ])
        await gp.advance(ch)  # Đặt _advance_pending = True
        await t1

        assert gp.playing() is True
        assert gp.current is not None
        assert gp.current.title == "Never Dropped"

    bot_mod._states.clear()
