import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot as bot_mod
import player as pl_engine
from tests.conftest import (
    FakeVoiceClient,
    make_fake_channel,
    make_fake_guild,
    make_fake_member,
    make_fake_voice_channel,
)


def _dummy_pcm(stream_url, source, volume, http_headers=None, ffmpeg_exe=None):
    src = MagicMock()
    src.volume = volume
    return src


@pytest.mark.asyncio
async def test_20_concurrent_guilds_isolated_playback():
    """
    Mô phỏng 20 server cùng lúc: Guild 1 chạy trước, Guilds 2..20 chạy sau xen kẽ.
    Kiểm tra: không xung đột state, không block lẫn nhau, button PlayerView độc lập hoàn toàn.
    """
    bot_mod._states.clear()
    loop = asyncio.get_running_loop()

    guilds = []
    channels = []
    vcs = []
    players = []

    for gid in range(1, 21):
        g = make_fake_guild(gid, f"Server-{gid}")
        ch = make_fake_channel(1000 + gid)
        vc = FakeVoiceClient(make_fake_voice_channel(2000 + gid))
        g.voice_client = vc
        p = bot_mod.gs(g)
        p.voice = vc
        p._loop_provider = lambda _l=loop: _l

        user = make_fake_member(500 + gid, f"DJ-{gid}")
        songs = [
            pl_engine.Song(
                {
                    "title": f"G{gid}-Song-{i}",
                    "webpage_url": f"https://youtube.com/watch?v=g{gid}s{i:02d}abcd",
                    "duration": 180,
                    "uploader": f"Artist-{gid}",
                    "source": "youtube",
                },
                requester=user,
            )
            for i in range(1, 6)
        ]
        p.enqueue(songs)
        guilds.append(g)
        channels.append(ch)
        vcs.append(vc)
        players.append(p)

    async def fake_resolve(webpage_url, url="", source="url", force_refresh=False):
        await asyncio.sleep(0.01)
        return {"url": f"https://cdn.example/{webpage_url}", "title": None, "duration": 180, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):

        # Guild 1 chạy trước
        await players[0].advance(channels[0])
        assert players[0].playing()
        assert players[0].current.title == "G1-Song-1"

        # Guilds 2..20 khởi chạy đồng thời khi Guild 1 đang phát
        await asyncio.gather(*(players[i].advance(channels[i]) for i in range(1, 20)))

        # Tất cả 20 guild đều đang phát đúng bài của riêng mình
        for i in range(20):
            assert players[i].playing(), f"Guild {i+1} not playing"
            assert players[i].current.title == f"G{i+1}-Song-1"
            assert len(players[i].queue) == 4

        # Thay đổi trạng thái khác nhau trên từng guild (pause, loop, volume, shuffle)
        assert players[0].pause() is True
        players[0].set_volume(20)
        players[1].cycle_loop()  # LOOP_PLAYLIST
        players[2].cycle_loop()
        players[2].cycle_loop()  # LOOP_SINGLE
        players[3].shuffle()

        # Kiểm tra PlayerView.from_state tạo nút ĐỘC LẬP cho từng guild (không đè lẫn nhau)
        v0 = bot_mod.PlayerView.from_state(players[0])
        v1 = bot_mod.PlayerView.from_state(players[1])
        v2 = bot_mod.PlayerView.from_state(players[2])
        v3 = bot_mod.PlayerView.from_state(players[3])

        assert v0.btn_pause.label == "▶"
        assert v1.btn_pause.label == "⏸"
        assert v1.btn_loop.style == discord.ButtonStyle.success
        assert v2.btn_loop.label == "🔂"
        assert v3.btn_loop.style == discord.ButtonStyle.secondary

        # Dừng Guild 2 không ảnh hưởng Guild 1 hay Guild 3..20
        await players[1].stop_and_reset()
        assert players[1].current is None
        assert len(players[1].queue) == 0
        assert players[0].paused()
        assert players[2].playing()
        assert players[19].playing()

        # Kiểm tra Guild 3 đang LOOP_SINGLE lặp lại đúng G3-Song-1 rồi chuyển lại LOOP_OFF
        players[2].started_at -= 10.0
        prev_count = players[2].play_count
        vcs[2].finish_natural()
        for _ in range(100):
            if players[2].play_count > prev_count and not players[2].lock.locked():
                break
            await asyncio.sleep(0.01)
        assert players[2].play_count == prev_count + 1
        assert players[2].current.title == "G3-Song-1"
        players[2].cycle_loop()  # LOOP_OFF

        # Cho Guild 3..20 phát hết toàn bộ queue còn lại
        for idx in range(2, 20):
            expected_total = 6 if idx == 2 else 5
            for step in range(5):
                for _ in range(100):
                    if players[idx].current is not None and vcs[idx].is_playing():
                        break
                    await asyncio.sleep(0.01)
                assert players[idx].current is not None
                players[idx].started_at -= 10.0
                prev_cnt = players[idx].play_count
                vcs[idx].finish_natural()
                if step < 4:
                    for _ in range(100):
                        if players[idx].play_count > prev_cnt and not players[idx].lock.locked():
                            break
                        await asyncio.sleep(0.01)
                else:
                    for _ in range(100):
                        if players[idx].current is None and not players[idx].lock.locked():
                            break
                        await asyncio.sleep(0.01)
            assert players[idx].current is None
            assert players[idx].play_count == expected_total

    bot_mod._states.clear()


@pytest.mark.asyncio
async def test_ensure_voice_lock_prevents_concurrent_connect_race():
    """Hai user trong cùng 1 guild gõ !play cùng miligiây không gọi target.connect() 2 lần."""
    bot_mod._states.clear()
    guild = make_fake_guild(777, "RaceGuild")
    vch = make_fake_voice_channel(888, "Room 1")
    u1 = make_fake_member(1, "Alice", voice_channel=vch)
    u2 = make_fake_member(2, "Bob", voice_channel=vch)

    connect_calls = 0

    async def slow_connect(**kwargs):
        nonlocal connect_calls
        connect_calls += 1
        await asyncio.sleep(0.05)
        vc = FakeVoiceClient(vch)
        guild.voice_client = vc
        return vc

    vch.connect = AsyncMock(side_effect=slow_connect)

    vc1, vc2 = await asyncio.gather(
        bot_mod.ensure_voice(guild, u1),
        bot_mod.ensure_voice(guild, u2),
    )
    assert connect_calls == 1
    assert vc1 is vc2
    bot_mod._states.clear()


def test_check_same_voice_guards_against_griefing():
    guild = make_fake_guild(555, "GuardGuild")
    u_in = make_fake_member(10, "InVC")
    u_out = make_fake_member(11, "Outside", admin=False)
    u_admin = make_fake_member(12, "AdminOutside", admin=True)

    vch1 = make_fake_voice_channel(101, "VC1", members=[guild.me, u_in])
    vch2 = make_fake_voice_channel(102, "VC2", members=[u_out])
    u_in.voice = MagicMock(channel=vch1)
    u_out.voice = MagicMock(channel=vch2)
    guild.voice_client = FakeVoiceClient(vch1)

    assert bot_mod.check_same_voice(guild, u_in) is None
    assert bot_mod.check_same_voice(guild, u_out) is not None
    assert bot_mod.check_same_voice(guild, u_admin) is None

    # Nếu bot ở 1 mình trong VC (không có human listener), ai cũng điều khiển được
    vch1.members = [guild.me]
    assert bot_mod.check_same_voice(guild, u_out) is None
