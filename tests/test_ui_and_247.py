import asyncio
import struct
import wave
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest

import audio_source
import bot as bot_mod
import drive_handler as dh
import player as pl_engine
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


@pytest.mark.asyncio
async def test_247_default_is_on_and_stays_when_room_empty_and_after_queue():
    bot_mod._states.clear()
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(301, "Guild247")
    vch = make_fake_voice_channel(401, "Chill VC")
    vc = FakeVoiceClient(vch)
    guild.voice_client = vc
    ch = make_fake_channel(501)

    state = bot_mod.gs(guild)
    state.voice = vc
    state._loop_provider = lambda: loop
    assert state.always_24_7 is True  # Mặc định 24/7 BẬT

    user = make_fake_member(10, "Listener", voice_channel=vch)
    vch.members = [guild.me, user]
    bot_member = make_fake_member(999999, "MusicBot", bot=True)

    # 1. Phát hết queue -> bot vẫn giữ voice và gửi thông báo 24/7 kèm Idle247View
    state.enqueue([
        pl_engine.Song({
            "title": "Last Song",
            "webpage_url": "https://youtube.com/watch?v=lastsong123",
            "duration": 100,
            "source": "youtube",
        }, requester=user)
    ])
    async def fake_resolve(*args, **kwargs):
        return {"url": "https://cdn.example/last.webm", "duration": 100, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await state.advance(ch)
        state.started_at -= 10.0
        vc.finish_natural()
        await asyncio.sleep(0.05)

    assert vc.is_connected() is True
    assert state.current is None
    assert len(ch.sent_messages) >= 2
    last_msg = ch.sent_messages[-1]
    assert "24/7" in last_msg.embeds[0].description
    assert isinstance(last_msg.view, bot_mod.Idle247View)

    # 2. Người cuối cùng rời phòng -> với 24/7 mặc định BẬT, bot KHÔNG tự rời
    vch.members = [guild.me]
    with patch.object(type(bot_mod.bot), "user", new_callable=PropertyMock, return_value=bot_member):
        await bot_mod.on_voice_state_update(user, MagicMock(channel=vch), MagicMock(channel=None))
        await asyncio.sleep(0.05)
        assert state.idle_leave_task is None
        assert vc.is_connected() is True

    # 3. Tắt 24/7 khi phòng trống -> tự rời sau EMPTY_ROOM_TIMEOUT
    orig_timeout = bot_mod.EMPTY_ROOM_TIMEOUT
    bot_mod.EMPTY_ROOM_TIMEOUT = 0.05
    try:
        assert state.toggle_247() is False
        bot_mod._schedule_idle_leave_if_needed(guild, state)
        await asyncio.sleep(0.12)
        assert vc.is_connected() is False
    finally:
        bot_mod.EMPTY_ROOM_TIMEOUT = orig_timeout
    bot_mod._states.clear()


@pytest.mark.asyncio
async def test_247_auto_rejoin_on_unexpected_disconnect_but_not_on_manual_leave():
    bot_mod._states.clear()
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(302, "RejoinGuild")
    vch = make_fake_voice_channel(402, "Music 24/7")
    rejoined_vc = FakeVoiceClient(vch)
    vch.connect = AsyncMock(return_value=rejoined_vc)

    state = bot_mod.gs(guild)
    state._loop_provider = lambda: loop
    state.last_voice_channel_id = vch.id
    state.manual_leave = False
    state.always_24_7 = True

    bot_member = make_fake_member(999999, "MusicBot", bot=True)
    bot_member.guild = guild

    with patch.object(type(bot_mod.bot), "user", new_callable=PropertyMock, return_value=bot_member):
        # Giả lập rớt voice bất ngờ (sau 3s grace chưa tự nối lại -> 24/7 auto-rejoin)
        guild.voice_client = None
        await bot_mod.on_voice_state_update(bot_member, MagicMock(channel=vch), MagicMock(channel=None))
        await asyncio.sleep(3.2)
        vch.connect.assert_awaited_once()
        assert state.voice is rejoined_vc

        # Nếu manual_leave = True (user dùng !leave) -> KHÔNG auto-rejoin
        vch.connect.reset_mock()
        state.manual_leave = True
        guild.voice_client = None
        await bot_mod.on_voice_state_update(bot_member, MagicMock(channel=vch), MagicMock(channel=None))
        await asyncio.sleep(3.2)
        vch.connect.assert_not_awaited()
        assert state.voice is None

    bot_mod._states.clear()


@pytest.mark.asyncio
async def test_stateless_player_view_3_rows_help_view_and_seek_filter():
    bot_mod._states.clear()
    loop = asyncio.get_running_loop()
    guild = make_fake_guild(303, "UIGuild")
    vch = make_fake_voice_channel(403, "UI VC")
    vc = FakeVoiceClient(vch)
    guild.voice_client = vc
    ch = make_fake_channel(503)

    state = bot_mod.gs(guild)
    state.voice = vc
    state._loop_provider = lambda: loop
    user = make_fake_member(22, "UIUser", voice_channel=vch)
    state.enqueue([
        pl_engine.Song({
            "title": "Long Track",
            "webpage_url": "https://youtube.com/watch?v=longtrack11",
            "duration": 240,
            "source": "youtube",
        }, requester=user)
    ])

    async def fake_resolve(*args, **kwargs):
        return {"url": "https://cdn.example/long.webm", "duration": 240, "http_headers": {}}

    with patch("audio_source.resolve_stream_info", side_effect=fake_resolve), \
         patch("audio_source.create_audio_source", side_effect=_dummy_pcm):
        await state.advance(ch)

        # Kiểm tra nút 24/7 mặc định màu xanh & nút Shuffle không bị disable
        v_on = bot_mod.PlayerView.from_state(state)
        assert v_on.btn_247.label == "🟢 24/7"
        assert v_on.btn_247.style == discord.ButtonStyle.success
        assert v_on.btn_filter.style == discord.ButtonStyle.secondary
        assert v_on.btn_shuffle.disabled is False

        # Kiểm tra seek_to(90) và set_filter("bassboost")
        await state.seek_to(90, ch)
        assert state.seek_offset == 90
        assert state.elapsed_seconds() >= 90
        assert state.play_count == 1  # Không tăng nhầm play_count khi tua

        await state.set_filter("bassboost", ch)
        assert state.audio_filter == "bassboost"
        v_fx = bot_mod.PlayerView.from_state(state)
        assert v_fx.btn_filter.style == discord.ButtonStyle.primary
        embed = state.build_now_playing_embed()
        assert "Bassboost" in embed.footer.text
        assert "24/7: BẬT" in embed.footer.text

    # Kiểm tra parse_time_to_seconds & HelpView
    assert bot_mod.parse_time_to_seconds("90") == 90
    assert bot_mod.parse_time_to_seconds("1:30") == 90
    assert bot_mod.parse_time_to_seconds("1:01:05") == 3665
    with pytest.raises(ValueError):
        bot_mod.parse_time_to_seconds("abc")

    hv = bot_mod.HelpView("247")
    he = hv.build_embed()
    assert "24/7" in he.title
    bot_mod._states.clear()


def test_real_ffmpeg_audio_source_with_seek_and_bassboost_filter():
    audio_dir = dh.TEMP_DIR / "test_ffmpeg_fx"
    audio_dir.mkdir(parents=True, exist_ok=True)
    wav_path = audio_dir / "fx_test.wav"
    try:
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(struct.pack("<hh", 0, 0) * 48000)

        src = audio_source.create_audio_source(
            stream_url=f"local://{wav_path.as_posix()}",
            source="local",
            volume=0.6,
            seek_seconds=0,
            audio_filter="bassboost",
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
