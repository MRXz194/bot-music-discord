import asyncio
from unittest.mock import MagicMock, patch

import pytest

import audio_source
import player as pl_engine
from tests.conftest import FakeVoiceClient, make_fake_channel, make_fake_guild, make_fake_member, make_fake_voice_channel


def _dummy_pcm(stream_url, source, volume, http_headers=None, ffmpeg_exe=None):
    src = MagicMock()
    src.volume = volume
    return src


def _make_songs(count: int, prefix: str = "Track", duration: int = 180):
    user = make_fake_member(1, "Tester")
    return [
        pl_engine.Song(
            {
                "title": f"{prefix}-{i}",
                "webpage_url": f"https://youtube.com/watch?v={prefix[:4]}{i:07d}",
                "duration": duration,
                "uploader": "Uploader",
                "source": "youtube",
            },
            requester=user,
        )
        for i in range(1, count + 1)
    ]


@pytest.mark.asyncio
async def test_full_20_song_playlist_plays_without_stopping_early():
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(1)
    ch = make_fake_channel(10)
    vc = FakeVoiceClient(make_fake_voice_channel(20))
    guild.voice_client = vc

    gp = pl_engine.GuildPlayer(guild, loop_provider=lambda: loop)
    gp.voice = vc
    gp.enqueue(_make_songs(20, "Song"))

    async def fake_resolve(webpage_url, url="", source="url", force_refresh=False):
        return {"url": f"https://cdn.example/{webpage_url}", "duration": 180, "http_headers": {}}

    played_titles = []
    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await gp.advance(ch)
        for _ in range(20):
            assert gp.current is not None
            played_titles.append(gp.current.title)
            gp.started_at -= 10.0
            vc.finish_natural()
            await asyncio.sleep(0.02)

    assert played_titles == [f"Song-{i}" for i in range(1, 21)]
    assert gp.current is None
    assert len(gp.queue) == 0


@pytest.mark.asyncio
async def test_broken_tracks_skipped_without_infinite_deadlock():
    """
    Bug cũ: lỗi 3 lần liên tiếp insert(0, song) lặp vô hạn cùng 1 bài lỗi.
    Kiểm tra: 3 bài lỗi xen giữa 10 bài -> bỏ qua sạch sẽ, phát đủ 7 bài hợp lệ.
    """
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(2)
    ch = make_fake_channel(11)
    vc = FakeVoiceClient(make_fake_voice_channel(21))
    guild.voice_client = vc

    gp = pl_engine.GuildPlayer(guild, loop_provider=lambda: loop)
    gp.voice = vc
    songs = _make_songs(10, "Mix")
    broken_urls = {songs[2].webpage_url, songs[3].webpage_url, songs[4].webpage_url}
    gp.enqueue(songs)

    async def fake_resolve(webpage_url, url="", source="url", force_refresh=False):
        if webpage_url in broken_urls:
            return None
        return {"url": f"https://cdn.example/{webpage_url}", "duration": 120, "http_headers": {}}

    played = []
    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await gp.advance(ch)
        while gp.current is not None:
            played.append(gp.current.title)
            gp.started_at -= 10.0
            vc.finish_natural()
            for _ in range(100):
                await asyncio.sleep(0.02)
                if not gp.lock.locked() and (gp.current is not None or not gp.queue):
                    break

    assert played == ["Mix-1", "Mix-2", "Mix-6", "Mix-7", "Mix-8", "Mix-9", "Mix-10"]
    assert len(gp.queue) == 0


@pytest.mark.asyncio
async def test_5_consecutive_failures_circuit_breaker_preserves_remaining_queue():
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(3)
    ch = make_fake_channel(12)
    vc = FakeVoiceClient(make_fake_voice_channel(22))
    guild.voice_client = vc

    gp = pl_engine.GuildPlayer(guild, loop_provider=lambda: loop)
    gp.voice = vc
    songs = _make_songs(7, "Err")
    gp.enqueue(songs)

    async def always_fail(*args, **kwargs):
        return None

    with patch("audio_source.resolve_stream_info", side_effect=always_fail):
        await gp.advance(ch)

    assert gp.current is None
    # 5 bài đầu fail -> dừng circuit breaker, 2 bài cuối vẫn còn nguyên trong queue!
    assert len(gp.queue) == 2
    assert gp.queue[0].title == "Err-6"


@pytest.mark.asyncio
async def test_short_playback_crash_auto_retries_once():
    """Nếu bài 180s chết ngay ở <3s (FFmpeg rớt stream 403), phải invalidate cache và retry 1 lần."""
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(4)
    ch = make_fake_channel(13)
    vc = FakeVoiceClient(make_fake_voice_channel(23))
    guild.voice_client = vc

    gp = pl_engine.GuildPlayer(guild, loop_provider=lambda: loop)
    gp.voice = vc
    songs = _make_songs(2, "Retry", duration=180)
    gp.enqueue(songs)

    resolve_calls = []

    async def fake_resolve(webpage_url, url="", source="url", force_refresh=False):
        resolve_calls.append((webpage_url, force_refresh))
        return {"url": f"https://cdn.example/{webpage_url}?r={len(resolve_calls)}", "duration": 180, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await gp.advance(ch)
        assert gp.current.title == "Retry-1"
        # Giả lập rớt stream ngay ở giây thứ 0
        vc.finish_natural()
        await asyncio.sleep(0.6)

        # Phải tự retry Retry-1 với force_refresh=True
        assert gp.current.title == "Retry-1"
        assert gp.current.retry_count == 1
        assert any(fr is True for _, fr in resolve_calls)


@pytest.mark.asyncio
async def test_loop_single_vs_explicit_skip_and_loop_playlist_shuffle():
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(5)
    ch = make_fake_channel(14)
    vc = FakeVoiceClient(make_fake_voice_channel(24))
    guild.voice_client = vc

    gp = pl_engine.GuildPlayer(guild, loop_provider=lambda: loop)
    gp.voice = vc
    gp.enqueue(_make_songs(3, "Loop"))

    async def fake_resolve(webpage_url, url="", source="url", force_refresh=False):
        return {"url": f"https://cdn.example/{webpage_url}", "duration": 100, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await gp.advance(ch)
        assert gp.current.title == "Loop-1"

        # Bật LOOP_SINGLE -> natural end phát lại Loop-1
        gp.loop = pl_engine.LOOP_SINGLE
        gp.started_at -= 10.0
        vc.finish_natural()
        await asyncio.sleep(0.02)
        assert gp.current.title == "Loop-1"

        # Nhấn skip khi đang LOOP_SINGLE -> PHẢI chuyển qua Loop-2
        gp.skip()
        await asyncio.sleep(0.02)
        assert gp.current.title == "Loop-2"

        # Chuyển sang LOOP_PLAYLIST -> phát hết vòng 1 rồi tự quay lại
        gp.loop = pl_engine.LOOP_PLAYLIST
        gp.started_at -= 10.0
        vc.finish_natural()
        await asyncio.sleep(0.02)
        assert gp.current.title == "Loop-3"
        assert len(gp.queue) == 1  # Loop-2 đã quay lại cuối queue

        gp.started_at -= 10.0
        vc.finish_natural()
        await asyncio.sleep(0.02)
        assert gp.current.title == "Loop-2"
        assert len(gp.queue) == 1  # Loop-3 vừa được đẩy xuống cuối queue


@pytest.mark.asyncio
async def test_back_replay_move_skipto_and_stop_suppresses_finished_msg():
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(6)
    ch = make_fake_channel(15)
    vc = FakeVoiceClient(make_fake_voice_channel(25))
    guild.voice_client = vc

    gp = pl_engine.GuildPlayer(guild, loop_provider=lambda: loop)
    gp.voice = vc
    gp.enqueue(_make_songs(5, "Nav"))

    async def fake_resolve(webpage_url, url="", source="url", force_refresh=False):
        return {"url": f"https://cdn.example/{webpage_url}", "duration": 100, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await gp.advance(ch)
        assert gp.current.title == "Nav-1"

        # Skip sang Nav-2
        gp.skip()
        await asyncio.sleep(0.02)
        assert gp.current.title == "Nav-2"

        # Back về Nav-1 (Nav-2 quay lại đầu queue)
        await gp.back(ch)
        assert gp.current.title == "Nav-1"
        assert gp.queue[0].title == "Nav-2"

        # Move bài #4 (Nav-5) lên #1
        gp.move_track(4, 1)
        assert gp.queue[0].title == "Nav-5"

        # Skipto bài #2 (Nav-2)
        gp.skipto(2)
        await asyncio.sleep(0.02)
        assert gp.current.title == "Nav-2"

        # Replay Nav-2
        await gp.replay(ch)
        assert gp.current.title == "Nav-2"

        # Stop không được gửi message "Đã phát hết danh sách"
        msg_count_before = len(ch.sent_messages)
        await gp.stop_and_reset()
        await asyncio.sleep(0.02)
        new_descs = [m.embeds[0].description for m in ch.sent_messages[msg_count_before:] if m.embeds]
        assert not any("hết danh sách" in d.lower() for d in new_descs)


@pytest.mark.asyncio
async def test_prefetch_populates_next_track_stream_url():
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(7)
    ch = make_fake_channel(16)
    vc = FakeVoiceClient(make_fake_voice_channel(26))
    guild.voice_client = vc

    gp = pl_engine.GuildPlayer(guild, loop_provider=lambda: loop)
    gp.voice = vc
    songs = _make_songs(2, "Pre")
    gp.enqueue(songs)

    async def fake_resolve(webpage_url, url="", source="url", force_refresh=False):
        return {"url": f"https://cdn.example/{webpage_url}", "duration": 100, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await gp.advance(ch)
        assert gp.prefetch_task is not None
        # Chờ task prefetch (2s) hoàn tất
        await asyncio.sleep(2.2)
        assert gp.queue[0].stream_url.startswith("https://cdn.example/")
        await gp.stop_and_reset()


@pytest.mark.asyncio
async def test_voice_reconnect_grace_preserves_queue_while_permanent_disconnect_resets():
    import bot as bot_mod

    bot_mod._states.clear()
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(88)
    vch = make_fake_voice_channel(99)
    vc = FakeVoiceClient(vch)
    guild.voice_client = vc

    gp = bot_mod.gs(guild)
    gp.voice = vc
    gp._loop_provider = lambda: loop
    gp.enqueue(_make_songs(3, "Grace"))

    # Simulate transient disconnect: after.channel=None, then Discord reconnects within 1s
    from unittest.mock import PropertyMock
    bot_member = make_fake_member(123456, "Bot", bot=True)
    bot_member.guild = guild
    with patch.object(type(bot_mod.bot), "user", new_callable=PropertyMock, return_value=bot_member):
        before = MagicMock(channel=vch)
        after = MagicMock(channel=None)
        guild.voice_client = None
        await bot_mod.on_voice_state_update(bot_member, before, after)
        await asyncio.sleep(0.5)
        # Reconnected!
        guild.voice_client = FakeVoiceClient(vch)
        await asyncio.sleep(3.0)
        assert len(gp.queue) == 3  # Queue preserved!

        # Permanent disconnect: remains None for >3s
        guild.voice_client = None
        await bot_mod.on_voice_state_update(bot_member, before, after)
        await asyncio.sleep(3.3)
        assert len(gp.queue) == 0
        assert gp.voice is None

    bot_mod._states.clear()
