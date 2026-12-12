# ============================================================
#  🎵 Discord Music Bot v4.0 — Multi-Guild & Playlist Edition
#  Stack : discord.py 2.x + yt-dlp + FFmpeg
#  Features: Multi-Guild Isolation, Personal Playlists, GDrive,
#            Local Uploads, Stateless Persistent UI, Auto-Retry
# ============================================================
import asyncio
import datetime
import logging
import os
import re
import time
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands
from dotenv import load_dotenv

import audio_source
import drive_handler as dh
import player as pl_engine
import playlist_manager as pm
from player import GuildPlayer, LOOP_OFF, LOOP_PLAYLIST, LOOP_SINGLE, Song

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("musicbot")

# ─────────────────────────────────────────────────────────────
#  CONFIG
# ─────────────────────────────────────────────────────────────
PREFIX = os.getenv("PREFIX", "!")
BOT_START_TIME = time.monotonic()


def get_prefix(bot_instance, msg):
    base = [""] if not PREFIX else [PREFIX]
    return commands.when_mentioned_or(*base)(bot_instance, msg)


intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.voice_states = True

bot = commands.Bot(command_prefix=get_prefix, intents=intents, help_command=None)

# ─────────────────────────────────────────────────────────────
#  GUILD PLAYER REGISTRY
# ─────────────────────────────────────────────────────────────
_states: dict[int, GuildPlayer] = {}


def gs(guild: discord.Guild) -> GuildPlayer:
    if guild.id not in _states:
        _states[guild.id] = GuildPlayer(
            guild=guild,
            loop_provider=lambda: bot.loop,
            view_factory=lambda st: PlayerView.from_state(st),
            idle_view_factory=lambda st: Idle247View(),
            reconnect_callback=reconnect_guild_voice,
        )
    return _states[guild.id]


async def reconnect_guild_voice(guild: discord.Guild, channel_id: Optional[int]) -> Optional[discord.VoiceClient]:
    """Dọn VoiceClient bị kẹt (zombie) và kết nối lại vào kênh voice cũ khi bị rớt giữa chừng."""
    state = gs(guild)
    if state.stopping or state.manual_leave or not channel_id:
        return None
    target = guild.get_channel(channel_id)
    if not isinstance(target, (discord.VoiceChannel, discord.StageChannel)):
        return None
    bot_member = getattr(guild, "me", None)
    if bot_member is not None:
        perms = target.permissions_for(bot_member)
        if not (perms.view_channel and perms.connect and perms.speak):
            return None

    try:
        async with state.voice_lock:
            if state.stopping or state.manual_leave:
                return None
            vc = guild.voice_client
            if vc is not None and vc.is_connected():
                state.voice = vc
                return vc
            if vc is not None:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
                await asyncio.sleep(0.5)
            reconnected = await target.connect(timeout=25.0, reconnect=True, self_deaf=True)
            state.voice = reconnected
            if isinstance(target, discord.StageChannel):
                try:
                    await guild.me.edit(suppress=False)
                except Exception:
                    pass
            log.info("[Voice] Auto-reconnected to %s (%s)", target.name, guild.id)
            return reconnected
    except Exception as exc:
        log.warning("[Voice] Auto-reconnect failed for guild %s: %s", guild.id, exc)
        return None


# ─────────────────────────────────────────────────────────────
#  VOICE & PERMISSION HELPERS
# ─────────────────────────────────────────────────────────────

def check_same_voice(guild: discord.Guild, member: discord.Member) -> Optional[str]:
    """
    Kiểm tra quyền điều khiển nhạc trong server.
    Cho phép nếu: bot chưa ở kênh voice, user ở cùng kênh với bot,
    bot đang ở một mình (không có member thật nào), hoặc user có quyền Manage Channels / Admin.
    """
    vc = guild.voice_client
    if not vc or not vc.is_connected() or not vc.channel:
        return None
    if member.voice and member.voice.channel == vc.channel:
        return None
    human_listeners = [m for m in vc.channel.members if not m.bot]
    if not human_listeners:
        return None
    perms = vc.channel.permissions_for(member)
    if perms.manage_channels or perms.administrator:
        return None
    return f"❌ Bạn cần vào cùng kênh voice **{vc.channel.name}** với bot để điều khiển nhạc!"


async def _require_same_voice_ctx(ctx) -> bool:
    err = check_same_voice(ctx.guild, ctx.author)
    if err:
        await ctx.send(embed=discord.Embed(description=err, color=0xFF6B6B))
        return False
    return True


async def _require_same_voice_inter(interaction: discord.Interaction) -> bool:
    err = check_same_voice(interaction.guild, interaction.user)
    if err:
        if interaction.response.is_done():
            await interaction.followup.send(embed=discord.Embed(description=err, color=0xFF6B6B), ephemeral=True)
        else:
            await interaction.response.send_message(embed=discord.Embed(description=err, color=0xFF6B6B), ephemeral=True)
        return False
    return True


async def ensure_voice(guild: discord.Guild, member: discord.Member) -> discord.VoiceClient:
    """Đảm bảo bot kết nối vào kênh voice của member (an toàn đa luồng với voice_lock)."""
    if not getattr(member, "voice", None) or not member.voice or not member.voice.channel:
        raise commands.CommandError("❌ Bạn chưa vào voice channel nào!")
    target = member.voice.channel

    bot_member = guild.me
    perms = target.permissions_for(bot_member)
    if not perms.view_channel:
        raise commands.CommandError(f"❌ Bot thiếu quyền **View Channel** trong kênh `{target.name}`!")
    if not perms.connect:
        raise commands.CommandError(
            f"❌ Bot thiếu quyền **Connect (Kết nối)** vào kênh `{target.name}`!\n"
            f"👉 Vui lòng cấp quyền **Kết nối** cho Bot trong cài đặt kênh Voice."
        )
    if not perms.speak:
        raise commands.CommandError(
            f"❌ Bot thiếu quyền **Speak (Nói)** trong kênh `{target.name}`!\n"
            f"👉 Vui lòng cấp quyền **Nói** cho Bot trong kênh voice này."
        )
    if target.user_limit and len(target.members) >= target.user_limit and not perms.move_members:
        vc_existing = guild.voice_client
        if not (vc_existing and vc_existing.channel == target):
            raise commands.CommandError(
                f"❌ Kênh `{target.name}` đã đầy người ({target.user_limit}/{target.user_limit})!"
            )

    state = gs(guild)
    async with state.voice_lock:
        state._cancel_disconnect_grace()
        state._cancel_idle_leave()
        state.manual_leave = False
        state.last_voice_channel_id = target.id
        vc = guild.voice_client
        if vc:
            if vc.is_connected():
                state.voice = vc
                if vc.channel != target:
                    await vc.move_to(target)
                if isinstance(target, discord.StageChannel):
                    try:
                        await guild.me.edit(suppress=False)
                    except Exception:
                        pass
                return state.voice
            else:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
                await asyncio.sleep(0.5)

        try:
            state.voice = await target.connect(timeout=25.0, reconnect=True, self_deaf=True)
            if isinstance(target, discord.StageChannel):
                try:
                    await guild.me.edit(suppress=False)
                except Exception:
                    pass
            return state.voice
        except asyncio.TimeoutError as exc:
            if guild.voice_client:
                try:
                    await guild.voice_client.disconnect(force=True)
                except Exception:
                    pass
            raise commands.CommandError(
                f"❌ **Không thể kết nối vào kênh voice `{target.name}` (Timeout)!**\n\n"
                f"**Nguyên nhân & Cách khắc phục:**\n"
                f"1. **Xung đột bot:** Có 2 nơi đang chạy chung 1 Bot Token.\n"
                f"2. **Quyền hạn:** Cấp quyền **Connect & Speak** cho Role của Bot.\n"
                f"3. **Voice Region:** Đổi Voice Region kênh sang **Singapore**."
            ) from exc


# ─────────────────────────────────────────────────────────────
#  STATELESS PERSISTENT PLAYER VIEW (Multi-Guild Safe)
# ─────────────────────────────────────────────────────────────

class PlayerView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @classmethod
    def from_state(cls, state: GuildPlayer) -> "PlayerView":
        view = cls()
        # Cập nhật trạng thái nút dựa theo state của riêng guild này (không mutate instance dùng chung)
        view.btn_prev.disabled = (len(state.played_history) == 0)
        view.btn_shuffle.disabled = False

        if state.paused():
            view.btn_pause.label = "▶"
            view.btn_pause.style = discord.ButtonStyle.success
        else:
            view.btn_pause.label = "⏸"
            view.btn_pause.style = discord.ButtonStyle.secondary

        if state.loop == LOOP_PLAYLIST:
            view.btn_loop.label = "🔁"
            view.btn_loop.style = discord.ButtonStyle.success
        elif state.loop == LOOP_SINGLE:
            view.btn_loop.label = "🔂"
            view.btn_loop.style = discord.ButtonStyle.primary
        else:
            view.btn_loop.label = "🔁"
            view.btn_loop.style = discord.ButtonStyle.secondary

        if state.always_24_7:
            view.btn_247.label = "🟢 24/7"
            view.btn_247.style = discord.ButtonStyle.success
        else:
            view.btn_247.label = "⚪ 24/7"
            view.btn_247.style = discord.ButtonStyle.secondary

        if state.audio_filter and state.audio_filter != "off":
            view.btn_filter.style = discord.ButtonStyle.primary
        else:
            view.btn_filter.style = discord.ButtonStyle.secondary
        return view

    async def _refresh_interaction_message(self, interaction: discord.Interaction, state: GuildPlayer) -> None:
        fresh_view = PlayerView.from_state(state)
        embed = state.build_now_playing_embed()
        if embed is not None:
            await interaction.response.edit_message(embed=embed, view=fresh_view)
        else:
            await interaction.response.edit_message(view=None)

    @discord.ui.button(label="⏮", style=discord.ButtonStyle.secondary, custom_id="v4_prev", row=0)
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        if not state.played_history:
            return await interaction.response.send_message(
                embed=discord.Embed(description="⚠️ Chưa có bài nào trước đó.", color=0xFFA500),
                ephemeral=True,
            )
        await interaction.response.defer()
        await state.back(interaction.channel)

    @discord.ui.button(label="⏸", style=discord.ButtonStyle.secondary, custom_id="v4_pause", row=0)
    async def btn_pause(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        if state.playing():
            state.pause()
            await self._refresh_interaction_message(interaction, state)
        elif state.paused():
            state.resume()
            await self._refresh_interaction_message(interaction, state)
        else:
            await interaction.response.defer()

    @discord.ui.button(label="⏭", style=discord.ButtonStyle.primary, custom_id="v4_skip", row=0)
    async def btn_skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        if state.skip():
            await interaction.response.send_message(
                embed=discord.Embed(description="⏭️ Đã skip.", color=0x1DB954),
                delete_after=4,
            )
        else:
            await interaction.response.defer()

    @discord.ui.button(label="⏹", style=discord.ButtonStyle.danger, custom_id="v4_stop", row=0)
    async def btn_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        await interaction.response.edit_message(view=None)
        await state.stop_and_reset()
        note = " (Bot vẫn giữ kênh 24/7)" if state.always_24_7 else ""
        await interaction.followup.send(
            embed=discord.Embed(description=f"⏹️ Đã dừng và xóa queue.{note}", color=0xFF6B6B),
            delete_after=6,
        )

    @discord.ui.button(label="🔀", style=discord.ButtonStyle.secondary, custom_id="v4_shuffle", row=0)
    async def btn_shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        if state.shuffle():
            await self._refresh_interaction_message(interaction, state)
            await interaction.followup.send(
                embed=discord.Embed(description="🔀 Queue đã được xáo trộn!", color=0x1DB954),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                embed=discord.Embed(description="📭 Queue đang trống.", color=0xAAAAAA),
                ephemeral=True,
            )

    @discord.ui.button(label="🔁", style=discord.ButtonStyle.secondary, custom_id="v4_loop", row=1)
    async def btn_loop(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        new_mode = state.cycle_loop()
        if new_mode == LOOP_PLAYLIST:
            desc = "🔁 Loop **Playlist** bật."
        elif new_mode == LOOP_SINGLE:
            desc = "🔂 Loop **Single** bật."
        else:
            desc = "➡️ Loop **tắt**."
        await self._refresh_interaction_message(interaction, state)
        await interaction.followup.send(
            embed=discord.Embed(description=desc, color=0x1DB954),
            ephemeral=True,
        )

    @discord.ui.button(label="🔉 -10%", style=discord.ButtonStyle.secondary, custom_id="v4_voldown", row=1)
    async def btn_voldown(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        state.set_volume(int(round(state.volume * 100)) - 10)
        await self._refresh_interaction_message(interaction, state)

    @discord.ui.button(label="🔊 +10%", style=discord.ButtonStyle.secondary, custom_id="v4_volup", row=1)
    async def btn_volup(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        state.set_volume(int(round(state.volume * 100)) + 10)
        await self._refresh_interaction_message(interaction, state)

    @discord.ui.button(label="📋 Queue", style=discord.ButtonStyle.secondary, custom_id="v4_queue", row=1)
    async def btn_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = gs(interaction.guild)
        if not state.current and not state.queue:
            return await interaction.response.send_message(
                embed=discord.Embed(description="📭 Queue trống.", color=0xAAAAAA),
                ephemeral=True,
            )
        view = QueueView(state, page=1)
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)

    @discord.ui.button(label="❤️ Lưu", style=discord.ButtonStyle.secondary, custom_id="v4_fav", row=1)
    async def btn_fav(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = gs(interaction.guild)
        if not state.current:
            return await interaction.response.send_message(
                embed=discord.Embed(description="❌ Không có bài nào đang phát.", color=0xFF6B6B),
                ephemeral=True,
            )
        song = state.current
        track = song.to_track_dict()
        user_id = interaction.user.id
        user_name = str(interaction.user)

        def _save_fav():
            try:
                pm.get_playlist(user_id, "favorites")
            except pm.PlaylistError:
                pm.create_playlist(user_id, user_name, "favorites", "Danh sách bài hát yêu thích")
            return pm.add_tracks(user_id, "favorites", [track], deduplicate=True)

        await asyncio.to_thread(_save_fav)
        await interaction.response.send_message(
            embed=discord.Embed(
                description=f"❤️ Đã lưu **{song.title[:60]}** vào playlist `favorites`!",
                color=0x1DB954,
            ),
            ephemeral=True,
        )

    @discord.ui.button(label="🔄 Phát lại", style=discord.ButtonStyle.secondary, custom_id="v4_replay", row=2)
    async def btn_replay(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        if not state.current and not state.played_history:
            return await interaction.response.send_message(
                embed=discord.Embed(description="❌ Không có bài nào để phát lại.", color=0xFF6B6B),
                ephemeral=True,
            )
        await interaction.response.defer()
        await state.replay(interaction.channel)

    @discord.ui.button(label="🟢 24/7", style=discord.ButtonStyle.success, custom_id="v4_247", row=2)
    async def btn_247(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        enabled = state.toggle_247()
        await self._refresh_interaction_message(interaction, state)
        desc = (
            "🟢 Chế độ **24/7: BẬT** — Bot sẽ luôn túc trực trong kênh voice ngay cả khi hết nhạc hoặc trống người."
            if enabled
            else "⚪ Chế độ **24/7: TẮT** — Bot sẽ tự rời kênh sau 60s nếu phòng không còn ai."
        )
        await interaction.followup.send(
            embed=discord.Embed(description=desc, color=0x1DB954 if enabled else 0xFFA500),
            ephemeral=True,
        )

    @discord.ui.button(label="🎧 Filter", style=discord.ButtonStyle.secondary, custom_id="v4_filter", row=2)
    async def btn_filter(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        view = FilterSelectView(state)
        await interaction.response.send_message(
            embed=discord.Embed(
                title="🎧 Bộ lọc âm thanh (Audio Filter)",
                description=f"Đang chọn: **{audio_source.AUDIO_FILTER_LABELS.get(state.audio_filter, 'Mặc định')}**",
                color=0x5865F2,
            ),
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(label="🔄 Tiến độ", style=discord.ButtonStyle.secondary, custom_id="v4_refresh", row=2)
    async def btn_refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = gs(interaction.guild)
        await self._refresh_interaction_message(interaction, state)

    @discord.ui.button(label="❓ Lệnh", style=discord.ButtonStyle.secondary, custom_id="v4_help", row=2)
    async def btn_help(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = HelpView()
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)


# ─────────────────────────────────────────────────────────────
#  EXTRA INTERACTIVE UI VIEWS (Filters, 24/7 Idle, Modal, Help)
# ─────────────────────────────────────────────────────────────

class FilterDropdown(discord.ui.Select):
    def __init__(self, state: GuildPlayer):
        self.state = state
        options = [
            discord.SelectOption(
                label=label,
                value=key,
                default=(state.audio_filter == key),
            )
            for key, label in audio_source.AUDIO_FILTER_LABELS.items()
        ]
        super().__init__(placeholder="Chọn hiệu ứng âm thanh…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        if not await _require_same_voice_inter(interaction):
            return
        chosen = self.values[0]
        await interaction.response.defer(ephemeral=True)
        await self.state.set_filter(chosen, interaction.channel)
        await self.state.sync_now_playing_msg()
        label = audio_source.AUDIO_FILTER_LABELS.get(chosen, chosen)
        await interaction.followup.send(
            embed=discord.Embed(description=f"🎧 Đã chuyển bộ lọc sang: **{label}**", color=0x1DB954),
            ephemeral=True,
        )


class FilterSelectView(discord.ui.View):
    def __init__(self, state: GuildPlayer):
        super().__init__(timeout=60)
        self.add_item(FilterDropdown(state))


class Idle247View(discord.ui.View):
    """Bảng thao tác nhanh khi hết nhạc (chế độ 24/7 mặc định)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="📂 Playlist của tôi", style=discord.ButtonStyle.primary, custom_id="v4_idle_pl")
    async def btn_my_pl(self, interaction: discord.Interaction, button: discord.ui.Button):
        playlists = await asyncio.to_thread(pm.list_playlists, interaction.user.id)
        if not playlists:
            return await interaction.response.send_message(
                embed=discord.Embed(
                    description=f"📭 Bạn chưa có playlist nào. Dùng `{PREFIX}pl create <tên>` hoặc bấm nút **Tạo Playlist**!",
                    color=0xAAAAAA,
                ),
                view=PlaylistEmptyCreateView(),
                ephemeral=True,
            )
        e = discord.Embed(title=f"📂 Playlist của {interaction.user.display_name}", color=0x5865F2)
        for pl in playlists[:10]:
            e.add_field(name=f"📂 {pl['name']}", value=f"🎵 {pl['track_count']} bài", inline=True)
        await interaction.response.send_message(
            embed=e,
            view=PlaylistListView(playlists, interaction.user.id, interaction.user),
            ephemeral=True,
        )

    @discord.ui.button(label="❤️ Phát Favorites", style=discord.ButtonStyle.success, custom_id="v4_idle_fav")
    async def btn_play_fav(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            pl_data = await asyncio.to_thread(pm.get_playlist, interaction.user.id, "favorites")
        except pm.PlaylistError:
            return await interaction.response.send_message(
                embed=discord.Embed(
                    description="❤️ Bạn chưa có bài nào trong `favorites`. Hãy bấm nút **❤️ Lưu** khi đang nghe nhạc!",
                    color=0xFFA500,
                ),
                ephemeral=True,
            )
        await interaction.response.defer()
        await _load_playlist_to_queue(interaction, pl_data, shuffle=True)

    @discord.ui.button(label="👋 Rời kênh", style=discord.ButtonStyle.danger, custom_id="v4_idle_leave")
    async def btn_leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        state = gs(interaction.guild)
        vc = interaction.guild.voice_client or state.voice
        if vc and vc.is_connected():
            state.manual_leave = True
            state._cancel_idle_leave()
            await state.stop_and_reset()
            await vc.disconnect(force=True)
            state.voice = None
            await interaction.response.edit_message(
                embed=discord.Embed(description="👋 Bot đã rời kênh voice.", color=0xFF6B6B),
                view=None,
            )
        else:
            await interaction.response.defer()


class CreatePlaylistModal(discord.ui.Modal, title="📂 Tạo Playlist Mới"):
    pl_name = discord.ui.TextInput(
        label="Tên playlist (tối đa 50 ký tự)",
        placeholder="VD: chill_lofi, nhac_tre, gaming...",
        max_length=pm.MAX_PLAYLIST_NAME_LEN,
        required=True,
    )
    pl_desc = discord.ui.TextInput(
        label="Mô tả (không bắt buộc)",
        placeholder="Mô tả ngắn về playlist của bạn...",
        style=discord.TextStyle.short,
        max_length=pm.MAX_DESCRIPTION_LEN,
        required=False,
    )

    async def on_submit(self, interaction: discord.Interaction):
        name = str(self.pl_name.value).strip()
        desc = str(self.pl_desc.value or "").strip()
        try:
            data = await asyncio.to_thread(pm.create_playlist, interaction.user.id, str(interaction.user), name, desc)
            e = discord.Embed(
                title="✅ Tạo playlist thành công!",
                description=f"📂 **{data['name']}**\nThêm bài bằng `{PREFIX}pl add {data['name']} <tên/URL>`",
                color=0x1DB954,
            )
            await interaction.response.send_message(embed=e, ephemeral=True)
        except pm.PlaylistError as err:
            await interaction.response.send_message(
                embed=discord.Embed(description=str(err), color=0xFF6B6B),
                ephemeral=True,
            )


class PlaylistEmptyCreateView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)

    @discord.ui.button(label="➕ Tạo Playlist mới", style=discord.ButtonStyle.success)
    async def btn_create(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreatePlaylistModal())


class HelpView(discord.ui.View):
    """Bảng hướng dẫn tương tác chia theo danh mục."""

    def __init__(self, category: str = "play"):
        super().__init__(timeout=180)
        self.category = category
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.tab_play.style     = discord.ButtonStyle.primary if self.category == "play" else discord.ButtonStyle.secondary
        self.tab_queue.style    = discord.ButtonStyle.primary if self.category == "queue" else discord.ButtonStyle.secondary
        self.tab_playlist.style = discord.ButtonStyle.primary if self.category == "playlist" else discord.ButtonStyle.secondary
        self.tab_247.style      = discord.ButtonStyle.success if self.category == "247" else discord.ButtonStyle.secondary

    def build_embed(self) -> discord.Embed:
        p = PREFIX if PREFIX else ""
        if self.category == "queue":
            e = discord.Embed(title="📋 Hướng dẫn — Queue & Âm thanh", color=0x1DB954)
            e.description = (
                f"`{p}queue [trang]` / `{p}q` — Xem danh sách, nhảy trang & chọn bài trực tiếp\n"
                f"`{p}pick <số>` / `{p}chon <số>` — Chọn phát ngay bài #N (không xóa bài khác)\n"
                f"`{p}qfind <từ khóa>` — Tìm bài trong queue & chọn phát ngay\n"
                f"`{p}shuffle` / `{p}sh` — Xáo trộn toàn bộ queue\n"
                f"`{p}loop` / `{p}l` — Đổi chế độ lặp: OFF → Playlist → Single\n"
                f"`{p}move <từ> <tới>` — Di chuyển vị trí bài\n"
                f"`{p}remove <số>` / `{p}rm 3-10` — Xóa bài khỏi queue\n"
                f"`{p}clear` — Xóa sạch hàng chờ\n"
                f"`{p}seek <mm:ss>` / `{p}tua 90` — Tua tới vị trí bất kỳ\n"
                f"`{p}filter [off|bassboost|nightcore|slowed|8d]` — Hiệu ứng âm thanh\n"
                f"`{p}volume <0-100>` — Chỉnh âm lượng"
            )
        elif self.category == "playlist":
            e = discord.Embed(title="📂 Hướng dẫn — Playlist Cá Nhân", color=0x5865F2)
            e.description = (
                f"`{p}pl create <tên> [mô tả]` — Tạo playlist mới\n"
                f"`{p}pl add <tên> <URL/tên bài/GDrive>` — Thêm nhạc (hỗ trợ đính kèm nhiều file)\n"
                f"`{p}pl addcurrent <tên>` — Lưu bài đang phát (hoặc bấm nút ❤️ Lưu)\n"
                f"`{p}pl load <tên> [@user]` — Phát playlist\n"
                f"`{p}pl shuffle <tên> [@user]` — Xáo trộn rồi phát\n"
                f"`{p}pl list [@user]` / `{p}pl view <tên>` — Xem danh sách & chi tiết\n"
                f"`{p}pl clone <@user> <tên>` — Sao chép playlist người khác\n"
                f"`{p}savequeue <tên>` — Lưu toàn bộ queue hiện tại thành playlist"
            )
        elif self.category == "247":
            e = discord.Embed(title="🟢 Hướng dẫn — Chế độ 24/7 & Hệ thống", color=0x1DB954)
            e.description = (
                "**Bot mặc định bật chế độ 24/7 ở mọi server:**\n"
                "• Không tự thoát kênh voice khi hết nhạc hay khi phòng tạm vắng.\n"
                "• Tự động thử vào lại kênh nếu Discord rớt kết nối tạm thời.\n\n"
                f"`{p}247` — Bật / Tắt chế độ 24/7 cho server hiện tại\n"
                f"`{p}join` — Kéo bot vào kênh voice của bạn\n"
                f"`{p}leave` / `{p}dc` — Cho bot rời kênh chủ động\n"
                f"`{p}status` / `{p}ping` — Xem ping, uptime & số server đang chạy"
            )
        else:
            e = discord.Embed(title="▶️ Hướng dẫn — Phát Nhạc", color=0x1DB954)
            e.description = (
                f"`{p}play <tên/URL/GDrive>` (hoặc đính kèm file) — Phát nhạc\n"
                f"`{p}search <tên>` — Tìm 5 kết quả & chọn bằng menu\n"
                f"`{p}playnext <tên/URL>` — Chèn vào đầu hàng chờ\n"
                f"`{p}skip` / `{p}s` — Qua bài | `{p}back` — Quay lại bài trước\n"
                f"`{p}replay` — Phát lại từ đầu | `{p}skipto <số>` — Nhảy tới bài\n"
                f"`{p}pause` / `{p}resume` — Tạm dừng / Tiếp tục\n"
                f"`{p}stop` — Dừng nhạc & xóa queue | `{p}np` — Xem thẻ đang phát"
            )
        e.set_footer(text="Music Bot v4.0 • 🟢 24/7 Mặc định | Multi-Server Ready")
        return e

    @discord.ui.button(label="▶️ Phát nhạc", style=discord.ButtonStyle.primary)
    async def tab_play(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.category = "play"
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="📋 Queue & Âm thanh", style=discord.ButtonStyle.secondary)
    async def tab_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.category = "queue"
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="📂 Playlist", style=discord.ButtonStyle.secondary)
    async def tab_playlist(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.category = "playlist"
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="🟢 24/7", style=discord.ButtonStyle.secondary)
    async def tab_247(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.category = "247"
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)


# ─────────────────────────────────────────────────────────────
#  JUMP PAGE MODAL & SONG PICKER DROPDOWNS
# ─────────────────────────────────────────────────────────────

class JumpPageModal(discord.ui.Modal, title="🔢 Nhảy tới trang"):
    page_input = discord.ui.TextInput(
        label="Nhập số trang muốn xem",
        placeholder="VD: 1, 5, 12...",
        max_length=6,
        required=True,
    )

    def __init__(self, parent_view):
        super().__init__()
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.page_input.value).strip()
        if not raw.isdigit():
            return await interaction.response.send_message(
                embed=discord.Embed(description="❌ Vui lòng nhập số trang hợp lệ.", color=0xFF6B6B),
                ephemeral=True,
            )
        self.parent_view.page = int(raw)
        self.parent_view._update_buttons()
        await interaction.response.edit_message(
            embed=self.parent_view.build_embed(),
            view=self.parent_view,
        )


class QueuePickDropdown(discord.ui.Select):
    """Chọn trực tiếp 1 bài trong Queue để phát ngay (không xóa các bài khác)."""

    def __init__(self, parent_view: "QueueView"):
        self.parent_view = parent_view
        state = parent_view.state
        start = (parent_view.page - 1) * parent_view.PER_PAGE
        end   = start + parent_view.PER_PAGE
        options = []
        for idx, s in enumerate(state.queue[start:end], start + 1):
            label = f"#{idx}. {s.title}"[:100]
            desc  = f"⏱ {s.duration_fmt} | {s.uploader[:50]}"[:100]
            options.append(discord.SelectOption(label=label, value=str(idx), description=desc))
        super().__init__(
            placeholder=f"🎯 Chọn bài phát ngay (Trang {parent_view.page})…",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction):
        if not await _require_same_voice_inter(interaction):
            return
        idx = int(self.values[0])
        state = self.parent_view.state
        await interaction.response.defer()
        try:
            picked = state.pick_track(idx)
        except IndexError as exc:
            return await interaction.followup.send(
                embed=discord.Embed(description=f"❌ {exc}", color=0xFF6B6B),
                ephemeral=True,
            )
        if not state.playing() and not state.paused():
            await state.advance(interaction.channel)
        self.parent_view._update_buttons()
        await interaction.edit_original_response(
            embed=self.parent_view.build_embed(),
            view=self.parent_view,
        )
        await interaction.followup.send(
            embed=discord.Embed(
                description=f"🎯 Đang chuyển sang: **{picked.title[:60]}** *(giữ nguyên các bài còn lại trong queue)*",
                color=0x1DB954,
            ),
            ephemeral=True,
        )


class PlaylistTrackPickDropdown(discord.ui.Select):
    """Chọn 1 bài lẻ ngay bên trong Playlist cá nhân để thêm vào queue / phát."""

    def __init__(self, parent_view: "PlaylistDetailView"):
        self.parent_view = parent_view
        tracks = parent_view.pl_data["tracks"]
        start = (parent_view.page - 1) * parent_view.PER_PAGE
        end   = start + parent_view.PER_PAGE
        options = []
        for idx, t in enumerate(tracks[start:end], start + 1):
            title = str(t.get("title") or "Unknown")
            dur   = pm.format_duration(t.get("duration") or 0)
            src   = str(t.get("source") or "url").capitalize()
            options.append(discord.SelectOption(
                label=f"#{idx}. {title}"[:100],
                value=str(idx - 1),
                description=f"⏱ {dur} | 📡 {src}"[:100],
            ))
        super().__init__(
            placeholder=f"🎵 Chọn 1 bài để phát / xếp vào queue (Trang {parent_view.page})…",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            await ensure_voice(interaction.guild, interaction.user)
        except commands.CommandError as err:
            return await interaction.followup.send(
                embed=discord.Embed(description=str(err), color=0xFF6B6B),
                ephemeral=True,
            )
        t_idx = int(self.values[0])
        tracks = self.parent_view.pl_data["tracks"]
        if not (0 <= t_idx < len(tracks)):
            return await interaction.followup.send(
                embed=discord.Embed(description="❌ Bài hát không còn tồn tại trong playlist.", color=0xFF6B6B),
                ephemeral=True,
            )
        song = Song(tracks[t_idx], interaction.user)
        state = gs(interaction.guild)
        added, _ = state.enqueue([song])
        if added == 0:
            return await interaction.followup.send(
                embed=discord.Embed(description="❌ Queue đã đầy!", color=0xFF6B6B),
                ephemeral=True,
            )
        if not state.playing() and not state.paused():
            await state.advance(interaction.channel)
            msg_txt = f"▶️ Đang phát: **{song.title[:60]}**"
        else:
            await state.sync_now_playing_msg()
            msg_txt = f"✅ Đã xếp **{song.title[:60]}** vào cuối queue (vị trí `#{len(state.queue)}`)."
        await interaction.followup.send(
            embed=discord.Embed(description=msg_txt, color=0x1DB954),
            ephemeral=True,
        )


class QueueSearchPickView(discord.ui.View):
    """Dropdown chọn bài từ kết quả tìm kiếm trong queue (!qfind)."""

    def __init__(self, state: GuildPlayer, matches: list[tuple[int, Song]]):
        super().__init__(timeout=90)
        self.state = state
        options = [
            discord.SelectOption(
                label=f"#{idx}. {s.title}"[:100],
                value=str(idx),
                description=f"⏱ {s.duration_fmt} | {s.uploader[:50]}"[:100],
            )
            for idx, s in matches[:25]
        ]
        sel = discord.ui.Select(
            placeholder="🎯 Chọn bài muốn phát ngay (không mất bài khác)…",
            min_values=1,
            max_values=1,
            options=options,
        )

        async def _on_pick(interaction: discord.Interaction):
            if not await _require_same_voice_inter(interaction):
                return
            pos = int(sel.values[0])
            await interaction.response.defer()
            try:
                picked = self.state.pick_track(pos)
            except IndexError as exc:
                return await interaction.followup.send(
                    embed=discord.Embed(description=f"❌ {exc}", color=0xFF6B6B),
                    ephemeral=True,
                )
            if not self.state.playing() and not self.state.paused():
                await self.state.advance(interaction.channel)
            await interaction.edit_original_response(
                embed=discord.Embed(
                    description=f"🎯 Đang phát ngay: **{picked.title[:65]}** *(giữ nguyên queue còn lại)*",
                    color=0x1DB954,
                ),
                view=None,
            )

        sel.callback = _on_pick
        self.add_item(sel)


# ─────────────────────────────────────────────────────────────
#  QUEUE VIEW (Phân trang + Chọn bài + Nhảy trang + Làm mới + Shuffle)
# ─────────────────────────────────────────────────────────────

class QueueView(discord.ui.View):
    PER_PAGE = 10

    def __init__(self, state: GuildPlayer, page: int = 1):
        super().__init__(timeout=120)
        self.state = state
        self.page  = max(1, page)
        self._pick_select: Optional[discord.ui.Select] = None
        self._update_buttons()

    def _total_pages(self) -> int:
        return max(1, (len(self.state.queue) + self.PER_PAGE - 1) // self.PER_PAGE)

    def _clamp_page(self) -> None:
        total = self._total_pages()
        self.page = max(1, min(self.page, total))

    def _update_buttons(self) -> None:
        self._clamp_page()
        total = self._total_pages()
        self.btn_prev.disabled = (self.page <= 1)
        self.btn_next.disabled = (self.page >= total)
        self.btn_page.label    = f"📄 {self.page}/{total}"
        self.btn_page.disabled = (total <= 1)

        if self._pick_select is not None:
            self.remove_item(self._pick_select)
            self._pick_select = None
        if self.state.queue:
            self._pick_select = QueuePickDropdown(self)
            self.add_item(self._pick_select)

    def build_embed(self) -> discord.Embed:
        self._clamp_page()
        state = self.state
        lines: list[str] = []
        if state.current:
            icon = "⏸" if state.paused() else "🎵"
            lines.append(
                f"{icon} **Đang phát:** {state.current.safe_title_link(55)} "
                f"`[{state.current.duration_fmt}]` {state.current.source_emoji}"
            )

        start = (self.page - 1) * self.PER_PAGE
        end   = start + self.PER_PAGE
        char_count = sum(len(x) + 1 for x in lines)
        for i, s in enumerate(state.queue[start:end], start + 1):
            line = f"`{i:>3}.` {s.safe_title_link(48)} `[{s.duration_fmt}]` {s.source_emoji}"
            if char_count + len(line) + 1 > 3900:
                lines.append("_…(thu gọn do quá dài)_")
                break
            lines.append(line)
            char_count += len(line) + 1

        if not state.queue:
            lines.append("_Queue trống — thêm bài bằng lệnh play_")

        total = pm.total_duration([{"duration": s.duration} for s in state.queue])
        e = discord.Embed(
            title=f"📋 Queue — {len(state.queue)} bài đang chờ",
            description="\n".join(lines),
            color=0x1DB954,
        )
        e.set_footer(
            text=f"Trang {self.page}/{self._total_pages()} (bấm số trang để nhảy nhanh)  |  "
                 f"Loop: {state.loop_label()}  |  "
                 f"🔊 {int(state.volume * 100)}%  |  "
                 f"{'🟢 24/7' if state.always_24_7 else '⚪ 24/7 OFF'}  |  "
                 f"⏱ Tổng: {pm.format_duration(total)}"
        )
        return e

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary, row=0)
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page > 1:
            self.page -= 1
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="📄 1/1", style=discord.ButtonStyle.secondary, row=0)
    async def btn_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(JumpPageModal(self))

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary, row=0)
    async def btn_next(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page < self._total_pages():
            self.page += 1
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def btn_refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="🔀", style=discord.ButtonStyle.primary, row=0)
    async def btn_shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        self.state.shuffle()
        self._update_buttons()
        await self.state.sync_now_playing_msg()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="🧹 Xóa Queue", style=discord.ButtonStyle.danger, row=2)
    async def btn_clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_same_voice_inter(interaction):
            return
        if not self.state.queue:
            return await interaction.response.send_message(
                embed=discord.Embed(description="📭 Queue đã trống rồi.", color=0xAAAAAA),
                ephemeral=True,
            )
        count = self.state.clear_queue()
        self._update_buttons()
        await self.state.sync_now_playing_msg()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
        await interaction.followup.send(
            embed=discord.Embed(description=f"🗑️ Đã xóa **{count} bài** khỏi queue.", color=0xFF6B6B),
            ephemeral=True,
        )


# ─────────────────────────────────────────────────────────────
#  PLAYLIST DETAIL VIEW (phân trang + chọn 1 bài + Load/Shuffle/Delete)
# ─────────────────────────────────────────────────────────────

class PlaylistDetailView(discord.ui.View):
    PER_PAGE = 10

    def __init__(self, pl_data: dict, author: discord.Member):
        super().__init__(timeout=180)
        self.pl_data = pl_data
        self.author  = author
        self.page    = 1
        self._pick_select: Optional[discord.ui.Select] = None
        self._update_buttons()

    def _total_pages(self) -> int:
        return max(1, (len(self.pl_data["tracks"]) + self.PER_PAGE - 1) // self.PER_PAGE)

    def _update_buttons(self) -> None:
        total = self._total_pages()
        self.page = max(1, min(self.page, total))
        self.btn_prev.disabled   = (self.page <= 1)
        self.btn_next.disabled   = (self.page >= total)
        self.btn_page.label      = f"📄 {self.page}/{total}"
        self.btn_page.disabled   = (total <= 1)
        self.btn_delete.disabled = (self.pl_data["owner_id"] != self.author.id)

        if self._pick_select is not None:
            self.remove_item(self._pick_select)
            self._pick_select = None
        if self.pl_data["tracks"]:
            self._pick_select = PlaylistTrackPickDropdown(self)
            self.add_item(self._pick_select)

    def build_embed(self) -> discord.Embed:
        pl     = self.pl_data
        tracks = pl["tracks"]
        lines: list[str] = []
        start = (self.page - 1) * self.PER_PAGE
        end   = start + self.PER_PAGE

        char_count = 0
        for i, t in enumerate(tracks[start:end], start + 1):
            dur   = pm.format_duration(t.get("duration") or 0)
            src   = pm.source_emoji(t.get("source", "url"))
            link  = t.get("webpage_url") or t.get("url") or ""
            title = str(t.get("title") or "Unknown").replace("[", "(").replace("]", ")")[:48]
            if link.startswith(("http://", "https://")):
                line = f"`{i:>3}.` [{title}]({link}) `[{dur}]` {src}"
            else:
                line = f"`{i:>3}.` **{title}** `[{dur}]` {src}"
            if char_count + len(line) + 1 > 3900:
                lines.append("_…(thu gọn do quá dài)_")
                break
            lines.append(line)
            char_count += len(line) + 1

        if not tracks:
            lines.append("_Playlist trống — thêm bài bằng `pl add <tên> <url/file>`_")

        total_dur = pm.total_duration(tracks)
        e = discord.Embed(
            title=f"📂 Playlist: **{pl['name']}**",
            description="\n".join(lines) if lines else "_Trống_",
            color=0x5865F2,
        )
        if pl.get("description"):
            e.add_field(name="📝 Mô tả", value=pl["description"][:200], inline=False)
        e.add_field(name="🎵 Số bài",     value=str(len(tracks)),               inline=True)
        e.add_field(name="⏱ Tổng TG",    value=pm.format_duration(total_dur),  inline=True)
        e.add_field(name="👤 Chủ sở hữu", value=pl["owner_name"],               inline=True)
        e.set_footer(text=f"Trang {self.page}/{self._total_pages()} | Cập nhật: {pl.get('updated_at', '')[:10]}")
        return e

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary, row=0)
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page > 1:
            self.page -= 1
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="📄 1/1", style=discord.ButtonStyle.secondary, row=0)
    async def btn_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(JumpPageModal(self))

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary, row=0)
    async def btn_next(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page < self._total_pages():
            self.page += 1
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="▶️ Load", style=discord.ButtonStyle.success, row=0)
    async def btn_load(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user != self.author:
            return await interaction.response.send_message(
                "❌ Chỉ người dùng lệnh mới có thể load.", ephemeral=True
            )
        await interaction.response.defer()
        await _load_playlist_to_queue(interaction, self.pl_data, shuffle=False)

    @discord.ui.button(label="🔀 Shuffle Load", style=discord.ButtonStyle.primary, row=0)
    async def btn_shuffle_load(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user != self.author:
            return await interaction.response.send_message(
                "❌ Chỉ người dùng lệnh mới có thể load.", ephemeral=True
            )
        await interaction.response.defer()
        await _load_playlist_to_queue(interaction, self.pl_data, shuffle=True)

    @discord.ui.button(label="🗑️ Xóa", style=discord.ButtonStyle.danger, row=2)
    async def btn_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.pl_data["owner_id"]:
            return await interaction.response.send_message(
                "❌ Chỉ chủ playlist mới có thể xóa.", ephemeral=True
            )
        view = ConfirmView(interaction.user)
        await interaction.response.send_message(
            embed=discord.Embed(
                description=f"⚠️ Xóa playlist **{self.pl_data['name']}**? ({len(self.pl_data['tracks'])} bài)",
                color=0xFF6B6B,
            ),
            view=view,
            ephemeral=True,
        )
        await view.wait()
        if view.confirmed:
            try:
                await asyncio.to_thread(pm.delete_playlist, self.pl_data["owner_id"], self.pl_data["name"])
                await interaction.edit_original_response(
                    embed=discord.Embed(description="🗑️ Đã xóa playlist!", color=0xFF6B6B),
                    view=None,
                )
            except pm.PlaylistError as e:
                await interaction.edit_original_response(
                    embed=discord.Embed(description=str(e), color=0xFF6B6B),
                    view=None,
                )


# ─────────────────────────────────────────────────────────────
#  PLAYLIST LIST VIEW
# ─────────────────────────────────────────────────────────────

class PlaylistListDropdown(discord.ui.Select):
    def __init__(self, playlists: list[dict], target_user_id: int, author: discord.Member):
        self.all_playlists  = playlists
        self.target_user_id = target_user_id
        self.author         = author

        options = []
        for pl in playlists[:25]:
            label = (pl["name"] or "playlist")[:80]
            desc  = f"🎵 {pl['track_count']} bài"
            if pl.get("description"):
                desc += f" | {pl['description'][:50]}"
            options.append(discord.SelectOption(label=label, value=pl["name"], description=desc[:100]))

        super().__init__(
            placeholder="Chọn playlist để xem chi tiết…",
            min_values=1, max_values=1, options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user != self.author:
            return await interaction.response.send_message(
                "❌ Bạn không phải người dùng lệnh này.", ephemeral=True
            )
        name = self.values[0]
        try:
            pl_data = await asyncio.to_thread(pm.get_playlist, self.target_user_id, name)
        except pm.PlaylistError as e:
            return await interaction.response.send_message(str(e), ephemeral=True)

        view = PlaylistDetailView(pl_data, interaction.user)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


class PlaylistListView(discord.ui.View):
    def __init__(self, playlists: list[dict], target_user_id: int, author: discord.Member):
        super().__init__(timeout=180)
        self.author = author
        self.add_item(PlaylistListDropdown(playlists, target_user_id, author))

    @discord.ui.button(label="➕ Tạo Playlist mới", style=discord.ButtonStyle.success, row=1)
    async def btn_create_pl(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreatePlaylistModal())


# ─────────────────────────────────────────────────────────────
#  SEARCH DROPDOWN
# ─────────────────────────────────────────────────────────────

class SearchDropdown(discord.ui.Select):
    def __init__(self, entries: list[dict], author: discord.Member):
        self.entries = entries
        self.author  = author
        options = []
        for i, e in enumerate(entries[:5]):
            title    = (e.get("title") or "Unknown")[:90]
            duration = pm.format_duration(e.get("duration") or 0)
            uploader = (e.get("uploader") or "Unknown")[:40]
            options.append(discord.SelectOption(
                label=f"{i + 1}. {title}"[:100],
                description=f"⏱ {duration} | 👤 {uploader}"[:100],
                value=str(i),
            ))
        super().__init__(placeholder="Chọn bài hát…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user != self.author:
            return await interaction.response.send_message(
                "❌ Bạn không phải người tìm kiếm!", ephemeral=True
            )
        await interaction.response.defer()
        try:
            await ensure_voice(interaction.guild, interaction.user)
        except commands.CommandError as err:
            return await interaction.followup.send(
                embed=discord.Embed(description=str(err), color=0xFF6B6B),
                ephemeral=True,
            )

        idx   = int(self.values[0])
        entry = self.entries[idx]
        song  = Song(entry, self.author)
        state = gs(interaction.guild)
        added, dropped = state.enqueue([song])

        if added == 0:
            return await interaction.followup.send(
                embed=discord.Embed(
                    description=f"❌ Queue đã đạt giới hạn tối đa ({pl_engine.MAX_QUEUE_SIZE} bài).",
                    color=0xFF6B6B,
                ),
                ephemeral=True,
            )

        e = discord.Embed(
            description=f"✅ Đã thêm: **{song.safe_title_link(70)}**",
            color=0x1DB954,
        )
        e.add_field(name="⏱", value=song.duration_fmt)
        e.add_field(name="📋 Queue", value=f"{len(state.queue)} bài")
        await interaction.message.edit(content=None, embed=e, view=None)
        if not state.playing() and not state.paused():
            await state.advance(interaction.channel)
        else:
            await state.sync_now_playing_msg()


class SearchViewUI(discord.ui.View):
    def __init__(self, entries: list[dict], author: discord.Member):
        super().__init__(timeout=60)
        self.entries = entries
        self.author = author
        self.add_item(SearchDropdown(entries, author))

    @discord.ui.button(label="➕ Thêm tất cả (5 bài)", style=discord.ButtonStyle.success, row=1)
    async def btn_add_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user != self.author:
            return await interaction.response.send_message(
                "❌ Bạn không phải người tìm kiếm!", ephemeral=True
            )
        await interaction.response.defer()
        try:
            await ensure_voice(interaction.guild, interaction.user)
        except commands.CommandError as err:
            return await interaction.followup.send(
                embed=discord.Embed(description=str(err), color=0xFF6B6B), ephemeral=True
            )
        state = gs(interaction.guild)
        songs = [Song(e, self.author) for e in self.entries[:5]]
        added, _ = state.enqueue(songs)
        e = discord.Embed(description=f"✅ Đã thêm **{added} bài** vào queue!", color=0x1DB954)
        e.add_field(name="📋 Queue", value=f"{len(state.queue)} bài")
        await interaction.message.edit(content=None, embed=e, view=None)
        if not state.playing() and not state.paused():
            await state.advance(interaction.channel)
        else:
            await state.sync_now_playing_msg()

    @discord.ui.button(label="✖ Đóng", style=discord.ButtonStyle.secondary, row=1)
    async def btn_close(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user != self.author:
            return await interaction.response.send_message("❌ Không phải bạn.", ephemeral=True)
        await interaction.response.edit_message(
            embed=discord.Embed(description="✅ Đã đóng tìm kiếm.", color=0xAAAAAA),
            view=None,
        )


# ─────────────────────────────────────────────────────────────
#  CONFIRM VIEW
# ─────────────────────────────────────────────────────────────

class ConfirmView(discord.ui.View):
    def __init__(self, author: discord.Member):
        super().__init__(timeout=30)
        self.author    = author
        self.confirmed = False

    @discord.ui.button(label="✅ Xác nhận", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user != self.author:
            return await interaction.response.send_message("❌ Không phải bạn.", ephemeral=True)
        self.confirmed = True
        self.stop()
        await interaction.response.defer()

    @discord.ui.button(label="❌ Hủy", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user != self.author:
            return await interaction.response.send_message("❌ Không phải bạn.", ephemeral=True)
        self.confirmed = False
        self.stop()
        await interaction.response.send_message(
            embed=discord.Embed(description="✅ Đã hủy.", color=0xAAAAAA), ephemeral=True
        )


# ─────────────────────────────────────────────────────────────
#  HELPERS: Load Playlist & Extract Input Tracks
# ─────────────────────────────────────────────────────────────

async def _load_playlist_to_queue(ctx_or_interaction, pl_data: dict, shuffle: bool = False):
    """Thêm toàn bộ playlist vào queue (có ensure_voice) và bắt đầu phát."""
    import random

    tracks = list(pl_data["tracks"])
    is_inter = isinstance(ctx_or_interaction, discord.Interaction)

    async def _reply(embed: discord.Embed):
        if is_inter:
            await ctx_or_interaction.followup.send(embed=embed)
        else:
            await ctx_or_interaction.send(embed=embed)

    if not tracks:
        return await _reply(discord.Embed(description="❌ Playlist trống, không có bài nào.", color=0xFF6B6B))

    requester = ctx_or_interaction.user if is_inter else ctx_or_interaction.author
    guild     = ctx_or_interaction.guild
    channel   = ctx_or_interaction.channel

    try:
        await ensure_voice(guild, requester)
    except commands.CommandError as err:
        return await _reply(discord.Embed(description=str(err), color=0xFF6B6B))

    if shuffle:
        random.shuffle(tracks)

    state = gs(guild)
    songs = [Song(t, requester) for t in tracks]
    added, dropped = state.enqueue(songs)

    if added == 0:
        return await _reply(discord.Embed(
            description=f"❌ Queue đã đầy ({pl_engine.MAX_QUEUE_SIZE} bài), không thể thêm.",
            color=0xFF6B6B,
        ))

    desc = (
        f"✅ Đã load **{added} bài** từ playlist **{pl_data['name']}**"
        f"{' (🔀 đã shuffle)' if shuffle else ''} vào queue."
    )
    if dropped > 0:
        desc += f"\n⚠️ Đã bỏ qua {dropped} bài do queue đạt giới hạn {pl_engine.MAX_QUEUE_SIZE} bài."

    e = discord.Embed(description=desc, color=0x1DB954)
    e.add_field(name="📋 Queue", value=f"{len(state.queue)} bài tổng cộng")
    e.add_field(name="👤 Chủ playlist", value=pl_data["owner_name"])
    await _reply(e)

    if not state.playing() and not state.paused():
        await state.advance(channel)
    else:
        await state.sync_now_playing_msg()


async def _resolve_input_tracks(
    ctx,
    query: str,
    max_playlist_items: Optional[int] = None,
    noplaylist: bool = False,
) -> tuple[list[dict], int, list[str]]:
    """
    Giải quyết đầu vào từ attachments, Google Drive link, hoặc YouTube/SoundCloud URL/tên bài.
    Trả về (tracks, skipped_unavailable, warnings).
    """
    tracks: list[dict] = []
    skipped = 0
    warnings: list[str] = []

    # 1. Attachments (hỗ trợ nhiều file cùng lúc)
    if ctx.message.attachments:
        for att in ctx.message.attachments:
            try:
                t = await dh.handle_discord_attachment(att, ctx.author.id)
                tracks.append(t)
            except ValueError as exc:
                warnings.append(f"`{att.filename}`: {exc}")

    if not query:
        return tracks, skipped, warnings

    # 2. Google Drive link
    if dh.is_drive_link(query):
        folder_id = dh.extract_folder_id(query)
        if folder_id:
            drive_tracks = await dh.extract_drive_folder(query, audio_source.YTDL_BASE_OPTS, audio_source._YTDL_EXECUTOR)
            if not drive_tracks:
                raise commands.CommandError("❌ Không tìm thấy file nhạc trong Google Drive folder (đảm bảo folder Public).")
            tracks.extend(drive_tracks)
            return tracks, skipped, warnings
        else:
            drive_track = await dh.extract_drive_file(query, audio_source.YTDL_BASE_OPTS, audio_source._YTDL_EXECUTOR)
            if not drive_track:
                raise commands.CommandError("❌ Không lấy được thông tin Google Drive file (đảm bảo link Public).")
            tracks.append(drive_track)
            return tracks, skipped, warnings

    # 3. YouTube / SoundCloud / URL / search query
    try:
        entries, skipped = await audio_source.fetch_entries(
            query,
            max_playlist_items=max_playlist_items,
            noplaylist=noplaylist,
        )
    except TimeoutError as exc:
        raise commands.CommandError(str(exc)) from exc
    tracks.extend(entries)
    return tracks, skipped, warnings


class MixLimitPickerView(discord.ui.View):
    """Bảng chọn nhanh số lượng bài khi người dùng dán link YouTube Mix (list=RD... / LM)."""

    def __init__(self, author, on_pick):
        super().__init__(timeout=45.0)
        self.author = author
        self.on_pick = on_pick
        self.chosen = False
        self.message: Optional[discord.Message] = None

    async def _handle_pick(
        self,
        interaction: discord.Interaction,
        max_playlist_items: Optional[int],
        noplaylist: bool,
        label: str,
    ):
        if interaction.user.id != self.author.id:
            return await interaction.response.send_message(
                "❌ Chỉ người gửi lệnh mới có thể chọn số lượng bài.", ephemeral=True
            )
        if self.chosen:
            return await interaction.response.send_message(
                "⏳ Đang xử lý lựa chọn trước đó…", ephemeral=True
            )

        self.chosen = True
        self.stop()
        await interaction.response.defer()

        target_msg = self.message or interaction.message
        if target_msg:
            try:
                await target_msg.edit(
                    embed=discord.Embed(
                        description=f"⏳ Đang tải **{label}** từ YouTube Mix…",
                        color=0x1DB954,
                    ),
                    view=None,
                )
            except discord.HTTPException:
                pass

        await self.on_pick(max_playlist_items, noplaylist, label)

    async def on_timeout(self):
        if self.chosen or not self.message:
            return
        try:
            await self.message.edit(
                embed=discord.Embed(
                    description="⏰ Hết thời gian chọn số lượng bài cho YouTube Mix. Hãy gửi lại lệnh nếu cần.",
                    color=0x95A5A6,
                ),
                view=None,
            )
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Chỉ bài này (1)", emoji="🎵", style=discord.ButtonStyle.primary, row=0)
    async def btn_single(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._handle_pick(interaction, None, True, "chỉ bài hiện tại (1 bài)")

    @discord.ui.button(label="25 bài", style=discord.ButtonStyle.secondary, row=0)
    async def btn_25(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._handle_pick(interaction, 25, False, "25 bài đầu")

    @discord.ui.button(label="50 bài", style=discord.ButtonStyle.success, row=0)
    async def btn_50(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._handle_pick(interaction, 50, False, "50 bài đầu")

    @discord.ui.button(label="100 bài", style=discord.ButtonStyle.secondary, row=0)
    async def btn_100(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._handle_pick(interaction, 100, False, "100 bài đầu")

    @discord.ui.button(label="∞ Lấy tất cả", style=discord.ButtonStyle.danger, row=0)
    async def btn_all(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self._handle_pick(interaction, None, False, "toàn bộ Mix")


def _build_mix_picker_embed() -> discord.Embed:
    e = discord.Embed(
        title="📻 Phát hiện YouTube Mix (tự động sinh bài)",
        description=(
            "Link này là **YouTube Mix** tự động sinh hàng trăm bài — bạn muốn lấy bao nhiêu bài?\n\n"
            "• **🎵 Chỉ bài này (1)**: chỉ phát đúng bài hiện tại\n"
            "• **25 / 50 / 100 bài**: quét nhanh đúng số lượng bạn chọn\n"
            "• **∞ Lấy tất cả**: quét toàn bộ Mix (có thể mất 15–45 giây)"
        ),
        color=0xF59E0B,
    )
    e.set_footer(text="Chọn trong vòng 45 giây • Playlist thật (list=PL...) luôn tự động tải 100%.")
    return e


# ─────────────────────────────────────────────────────────────
#  MUSIC COMMANDS
# ─────────────────────────────────────────────────────────────

@bot.command(name="search", aliases=["find"])
@commands.guild_only()
@commands.cooldown(1, 4, commands.BucketType.user)
async def cmd_search(ctx, *, query: str):
    """Tìm nhạc và chọn bằng dropdown."""
    await ensure_voice(ctx.guild, ctx.author)
    msg = await ctx.send(embed=discord.Embed(
        description=f"🔍 Đang tìm 5 kết quả cho: `{query}`…", color=0x1DB954
    ))
    try:
        entries = await audio_source.search_entries(query, limit=5)
    except Exception as e:
        return await msg.edit(embed=discord.Embed(description=f"❌ Lỗi tìm kiếm: {e}", color=0xFF6B6B))

    if not entries:
        return await msg.edit(embed=discord.Embed(description="❌ Không tìm thấy kết quả.", color=0xFF6B6B))
    view = SearchViewUI(entries, ctx.author)
    await msg.edit(embed=discord.Embed(
        description=f"🎵 **Kết quả cho:** `{query}`\nChọn bài ở menu bên dưới:",
        color=0x1DB954,
    ), view=view)


async def _finish_play(
    ctx,
    msg: discord.Message,
    query: str,
    play_next: bool = False,
    max_playlist_items: Optional[int] = None,
    noplaylist: bool = False,
):
    try:
        tracks, skipped, warnings = await _resolve_input_tracks(
            ctx,
            query,
            max_playlist_items=max_playlist_items,
            noplaylist=noplaylist,
        )
    except commands.CommandError as e:
        return await msg.edit(embed=discord.Embed(description=str(e), color=0xFF6B6B), view=None)

    if not tracks:
        err_detail = "\n".join(warnings) if warnings else "❌ Không tìm thấy kết quả hợp lệ."
        return await msg.edit(embed=discord.Embed(description=err_detail, color=0xFF6B6B), view=None)

    state = gs(ctx.guild)
    songs = [Song(t, ctx.author) for t in tracks]
    added, dropped = state.enqueue(songs, play_next=play_next)

    if added == 0:
        return await msg.edit(
            embed=discord.Embed(
                description=f"❌ Queue đã đầy ({pl_engine.MAX_QUEUE_SIZE} bài)!", color=0xFF6B6B
            ),
            view=None,
        )

    prefix_txt = "⏫ Đã thêm vào **đầu queue**" if play_next else "✅ Đã thêm"
    if added == 1:
        s = songs[0]
        e = discord.Embed(
            description=f"{prefix_txt}: **{s.safe_title_link(70)}**",
            color=0x1DB954,
        )
        e.add_field(name="⏱", value=s.duration_fmt)
        e.add_field(name="📋 Queue", value=f"{len(state.queue)} bài")
    else:
        e = discord.Embed(
            description=f"{prefix_txt} **{added} bài** vào queue.",
            color=0x1DB954,
        )
        e.add_field(name="📋 Queue", value=f"{len(state.queue)} bài tổng cộng")

    notes = []
    if skipped > 0:
        notes.append(f"⚠️ Đã bỏ qua {skipped} video riêng tư/bị xóa.")
    if dropped > 0:
        notes.append(f"⚠️ Bỏ qua {dropped} bài do giới hạn queue {pl_engine.MAX_QUEUE_SIZE} bài.")
    notes.extend(warnings)
    if notes:
        e.set_footer(text=" | ".join(notes)[:2048])

    await msg.edit(embed=e, view=None)
    if not state.playing() and not state.paused():
        await state.advance(ctx.channel)
    else:
        await state.sync_now_playing_msg()


async def _handle_play(ctx, query: str, play_next: bool = False):
    if not query and not ctx.message.attachments:
        raise commands.CommandError("❌ Hãy nhập tên bài, URL, Google Drive link hoặc đính kèm file nhạc!")

    await ensure_voice(ctx.guild, ctx.author)

    # Link YouTube Mix tự sinh (list=RD... / list=LM) -> hiện bảng chọn 1 bấm
    if query and not ctx.message.attachments and audio_source.is_youtube_mix_watch_url(query):
        msg_holder: dict[str, Optional[discord.Message]] = {"msg": None}

        async def _on_mix_pick(max_items: Optional[int], noplaylist: bool, _label: str):
            await _finish_play(
                ctx,
                msg_holder["msg"],
                query,
                play_next=play_next,
                max_playlist_items=max_items,
                noplaylist=noplaylist,
            )

        view = MixLimitPickerView(ctx.author, _on_mix_pick)
        msg = await ctx.send(embed=_build_mix_picker_embed(), view=view)
        msg_holder["msg"] = msg
        view.message = msg
        return

    label = query or f"{len(ctx.message.attachments)} file đính kèm"
    msg = await ctx.send(embed=discord.Embed(description=f"🔍 Đang xử lý: `{label}`…", color=0x1DB954))
    await _finish_play(ctx, msg, query, play_next=play_next)


@bot.command(name="play", aliases=["p"])
@commands.guild_only()
@commands.cooldown(1, 3, commands.BucketType.user)
async def cmd_play(ctx, *, query: str = ""):
    """Phát nhạc từ YouTube/SoundCloud/Google Drive hoặc file đính kèm."""
    await _handle_play(ctx, query, play_next=False)


@bot.command(name="playnext", aliases=["pn"])
@commands.guild_only()
@commands.cooldown(1, 3, commands.BucketType.user)
async def cmd_playnext(ctx, *, query: str = ""):
    """Thêm bài vào đầu queue (phát ngay sau bài hiện tại)."""
    await _handle_play(ctx, query, play_next=True)


@bot.command(name="skip", aliases=["s", "next"])
@commands.guild_only()
async def cmd_skip(ctx):
    """Bỏ qua bài đang phát."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    if not state.skip():
        return await ctx.send(embed=discord.Embed(description="❌ Không có bài nào đang phát.", color=0xFF6B6B))
    await ctx.send(embed=discord.Embed(description="⏭️ Đã skip.", color=0x1DB954), delete_after=8)


@bot.command(name="back", aliases=["prev", "previous"])
@commands.guild_only()
async def cmd_back(ctx):
    """Quay lại bài vừa phát trước đó."""
    if not await _require_same_voice_ctx(ctx):
        return
    await ensure_voice(ctx.guild, ctx.author)
    state = gs(ctx.guild)
    if not state.played_history:
        return await ctx.send(embed=discord.Embed(description="❌ Chưa có bài trước đó trong lịch sử.", color=0xFF6B6B))
    song = await state.back(ctx.channel)
    if song:
        await ctx.send(embed=discord.Embed(description=f"⏮️ Quay lại: **{song.title[:60]}**", color=0x1DB954), delete_after=8)


@bot.command(name="replay", aliases=["restart"])
@commands.guild_only()
async def cmd_replay(ctx):
    """Phát lại bài đang phát từ đầu."""
    if not await _require_same_voice_ctx(ctx):
        return
    await ensure_voice(ctx.guild, ctx.author)
    state = gs(ctx.guild)
    song = await state.replay(ctx.channel)
    if not song:
        return await ctx.send(embed=discord.Embed(description="❌ Không có bài nào để phát lại.", color=0xFF6B6B))
    await ctx.send(embed=discord.Embed(description=f"🔁 Đang phát lại: **{song.title[:60]}**", color=0x1DB954), delete_after=8)


@bot.command(name="skipto", aliases=["jump"])
@commands.guild_only()
async def cmd_skipto(ctx, index: int):
    """Nhảy thẳng tới bài thứ N trong queue (bỏ qua các bài trước nó)."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    try:
        target = state.skipto(index)
    except IndexError as exc:
        return await ctx.send(embed=discord.Embed(description=f"❌ {exc}", color=0xFF6B6B))
    await ctx.send(embed=discord.Embed(description=f"⏭️ Nhảy tới bài **#{index}**: **{target.title[:60]}**", color=0x1DB954), delete_after=8)
    if not state.playing() and not state.paused():
        await state.advance(ctx.channel)


@bot.command(name="pick", aliases=["chon", "playat"])
@commands.guild_only()
async def cmd_pick(ctx, index: int):
    """Chọn phát ngay bài thứ N trong queue (GIỮ NGUYÊN tất cả các bài khác)."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    try:
        target = state.pick_track(index)
    except IndexError as exc:
        return await ctx.send(embed=discord.Embed(description=f"❌ {exc}", color=0xFF6B6B))
    await ctx.send(embed=discord.Embed(
        description=f"🎯 Đã chọn phát ngay **#{index}**: **{target.title[:60]}** *(không xóa bài khác)*",
        color=0x1DB954,
    ), delete_after=8)
    if not state.playing() and not state.paused():
        await state.advance(ctx.channel)


@bot.command(name="qfind", aliases=["findq", "searchq"])
@commands.guild_only()
async def cmd_qfind(ctx, *, keyword: str):
    """Tìm bài theo tên bên trong queue hiện tại và chọn phát ngay."""
    state = gs(ctx.guild)
    if not state.queue:
        return await ctx.send(embed=discord.Embed(description="📭 Queue đang trống.", color=0xAAAAAA))
    matches = state.search_queue(keyword, limit=15)
    if not matches:
        return await ctx.send(embed=discord.Embed(
            description=f"❌ Không tìm thấy bài nào khớp với `{keyword}` trong {len(state.queue)} bài đang chờ.",
            color=0xFF6B6B,
        ))
    lines = [f"`#{idx:>3}.` {s.safe_title_link(52)} `[{s.duration_fmt}]`" for idx, s in matches]
    e = discord.Embed(
        title=f"🔍 Tìm thấy {len(matches)} bài khớp `{keyword}` trong Queue",
        description="\n".join(lines),
        color=0x1DB954,
    )
    e.set_footer(text=f"Chọn ở menu bên dưới hoặc gõ {PREFIX}pick <số> để phát ngay")
    await ctx.send(embed=e, view=QueueSearchPickView(state, matches))


@bot.command(name="move", aliases=["mv"])
@commands.guild_only()
async def cmd_move(ctx, from_pos: int, to_pos: int):
    """Di chuyển bài từ vị trí A sang vị trí B trong queue."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    try:
        moved = state.move_track(from_pos, to_pos)
    except IndexError as exc:
        return await ctx.send(embed=discord.Embed(description=f"❌ {exc}", color=0xFF6B6B))
    await state.sync_now_playing_msg()
    await ctx.send(embed=discord.Embed(
        description=f"↕️ Đã chuyển **{moved.title[:55]}** từ `#{from_pos}` → `#{to_pos}`.",
        color=0x1DB954,
    ), delete_after=8)


@bot.command(name="stop")
@commands.guild_only()
async def cmd_stop(ctx):
    """Dừng nhạc và xóa toàn bộ queue."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    if not state.current and not state.queue:
        return await ctx.send(embed=discord.Embed(description="❌ Không có gì đang chạy.", color=0xFF6B6B))
    view = ConfirmView(ctx.author)
    msg  = await ctx.send(embed=discord.Embed(
        description=f"⚠️ Dừng nhạc và xóa **{len(state.queue)} bài** trong queue?", color=0xFFA500
    ), view=view)
    await view.wait()
    if view.confirmed:
        await state.stop_and_reset()
        await msg.edit(
            embed=discord.Embed(description="⏹️ Đã dừng và xóa queue.", color=0xFF6B6B), view=None
        )
    else:
        await msg.edit(
            embed=discord.Embed(description="✅ Đã hủy.", color=0xAAAAAA), view=None
        )


@bot.command(name="pause")
@commands.guild_only()
async def cmd_pause(ctx):
    """Tạm dừng nhạc."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    if state.pause():
        await state.sync_now_playing_msg()
        await ctx.send(embed=discord.Embed(description="⏸️ Đã tạm dừng.", color=0xFFA500), delete_after=8)
    elif state.paused():
        await ctx.send(embed=discord.Embed(description="⚠️ Nhạc đã đang bị tạm dừng.", color=0xFFA500), delete_after=6)
    else:
        await ctx.send(embed=discord.Embed(description="❌ Không có bài nào đang phát.", color=0xFF6B6B))


@bot.command(name="resume", aliases=["r", "unpause"])
@commands.guild_only()
async def cmd_resume(ctx):
    """Tiếp tục phát nhạc."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    if state.resume():
        await state.sync_now_playing_msg()
        await ctx.send(embed=discord.Embed(description="▶️ Đã tiếp tục phát.", color=0x1DB954), delete_after=8)
    elif state.playing():
        await ctx.send(embed=discord.Embed(description="⚠️ Nhạc đang phát bình thường rồi.", color=0xFFA500), delete_after=6)
    else:
        await ctx.send(embed=discord.Embed(description="❌ Không có bài nào đang phát.", color=0xFF6B6B))


def parse_time_to_seconds(raw: str) -> int:
    """Parse '90', '1:30', hoặc '1:02:30' thành tổng số giây."""
    s = raw.strip()
    if s.isdigit():
        return int(s)
    parts = s.split(":")
    if 2 <= len(parts) <= 3 and all(p.isdigit() for p in parts):
        nums = [int(p) for p in parts]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    raise ValueError("Định dạng thời gian không hợp lệ. VD: `90` hoặc `1:30`.")


@bot.command(name="seek", aliases=["tua"])
@commands.guild_only()
async def cmd_seek(ctx, *, timestamp: str):
    """Tua bài đang phát tới vị trí cụ thể. VD: seek 1:30 hoặc seek 90"""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    if not state.current:
        return await ctx.send(embed=discord.Embed(description="❌ Không có bài nào đang phát.", color=0xFF6B6B))
    try:
        secs = parse_time_to_seconds(timestamp)
    except ValueError as exc:
        return await ctx.send(embed=discord.Embed(description=f"❌ {exc}", color=0xFF6B6B))
    await state.seek_to(secs, ctx.channel)
    fmt = str(datetime.timedelta(seconds=secs))
    await ctx.send(embed=discord.Embed(description=f"⏩ Đã tua tới **{fmt}**.", color=0x1DB954), delete_after=8)


@bot.command(name="filter", aliases=["fx", "eq"])
@commands.guild_only()
async def cmd_filter(ctx, preset: str = ""):
    """Chọn hiệu ứng âm thanh: off, bassboost, nightcore, slowed, 8d."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    if not preset:
        view = FilterSelectView(state)
        return await ctx.send(
            embed=discord.Embed(
                title="🎧 Bộ lọc âm thanh (Audio Filter)",
                description=(
                    f"Đang dùng: **{audio_source.AUDIO_FILTER_LABELS.get(state.audio_filter, 'Mặc định')}**\n"
                    f"Chọn hiệu ứng bên dưới hoặc gõ `{PREFIX}filter <off|bassboost|nightcore|slowed|8d>`"
                ),
                color=0x5865F2,
            ),
            view=view,
        )
    try:
        chosen = await state.set_filter(preset, ctx.channel)
    except ValueError:
        opts = ", ".join(f"`{k}`" for k in audio_source.AUDIO_FILTERS)
        return await ctx.send(embed=discord.Embed(
            description=f"❌ Filter không hợp lệ. Các lựa chọn: {opts}", color=0xFF6B6B
        ))
    await state.sync_now_playing_msg()
    label = audio_source.AUDIO_FILTER_LABELS.get(chosen, chosen)
    await ctx.send(embed=discord.Embed(description=f"🎧 Đã bật bộ lọc: **{label}**", color=0x1DB954), delete_after=8)


@bot.command(name="nowplaying", aliases=["np", "current"])
@commands.guild_only()
async def cmd_np(ctx):
    """Xem bài đang phát."""
    state = gs(ctx.guild)
    embed = state.build_now_playing_embed()
    if embed is None:
        return await ctx.send(embed=discord.Embed(description="❌ Không có bài nào đang phát.", color=0xFF6B6B))
    await state._disable_old_now_playing()
    view = PlayerView.from_state(state)
    msg = await ctx.send(embed=embed, view=view)
    state.now_playing_msg = msg


@bot.command(name="queue", aliases=["q", "list"])
@commands.guild_only()
async def cmd_queue(ctx, page: int = 1):
    """Xem danh sách phát (có nút ◀▶)."""
    state = gs(ctx.guild)
    if not state.current and not state.queue:
        return await ctx.send(embed=discord.Embed(description="📭 Queue trống.", color=0xAAAAAA))
    view = QueueView(state, page)
    await ctx.send(embed=view.build_embed(), view=view)


@bot.command(name="loop", aliases=["l", "repeat"])
@commands.guild_only()
async def cmd_loop(ctx):
    """Chuyển loop: OFF → Playlist → Single → OFF."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    mode = state.cycle_loop()
    if mode == LOOP_PLAYLIST:
        desc = "🔁 Loop **Playlist** – Tự phát lại khi hết nhạc."
    elif mode == LOOP_SINGLE:
        desc = "🔂 Loop **Single** – Lặp lại bài đang phát."
    else:
        desc = "➡️ Loop **TẮT**."
    await state.sync_now_playing_msg()
    await ctx.send(embed=discord.Embed(description=desc, color=0x1DB954), delete_after=8)


@bot.command(name="shuffle", aliases=["sh"])
@commands.guild_only()
async def cmd_shuffle(ctx):
    """Xáo trộn queue."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    if not state.shuffle():
        return await ctx.send(embed=discord.Embed(description="❌ Queue trống.", color=0xFF6B6B))
    await state.sync_now_playing_msg()
    await ctx.send(embed=discord.Embed(description="🔀 Đã xáo trộn queue!", color=0x1DB954), delete_after=8)


@bot.command(name="volume", aliases=["vol", "v"])
@commands.guild_only()
async def cmd_volume(ctx, vol: int):
    """Chỉnh âm lượng 0–100."""
    if not await _require_same_voice_ctx(ctx):
        return
    if not 0 <= vol <= 100:
        return await ctx.send(embed=discord.Embed(description="❌ Âm lượng phải từ 0 đến 100.", color=0xFF6B6B))
    state = gs(ctx.guild)
    state.set_volume(vol)
    await state.sync_now_playing_msg()
    bar = "█" * (vol // 10) + "░" * (10 - vol // 10)
    await ctx.send(embed=discord.Embed(description=f"🔊 **{vol}%** `{bar}`", color=0x1DB954), delete_after=8)


@bot.command(name="remove", aliases=["rm", "del"])
@commands.guild_only()
async def cmd_remove(ctx, *, arg: str):
    """Xóa bài khỏi queue. VD: remove 3 hoặc remove 3-10"""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    m = re.match(r"^\s*(\d+)\s*-\s*(\d+)\s*$", arg)
    if m:
        s, e_ = int(m.group(1)), int(m.group(2))
        try:
            removed = state.remove_range(s, e_)
        except IndexError as exc:
            return await ctx.send(embed=discord.Embed(description=f"❌ {exc}", color=0xFF6B6B))
        await state.sync_now_playing_msg()
        await ctx.send(embed=discord.Embed(
            description=f"🗑️ Đã xóa **{len(removed)} bài** (#{min(s, e_)}–#{max(s, e_)}).",
            color=0xFF6B6B,
        ))
    else:
        try:
            index = int(arg.strip())
        except ValueError:
            return await ctx.send(embed=discord.Embed(
                description="❌ Sai cú pháp. VD: `remove 3` hoặc `remove 3-10`", color=0xFF6B6B
            ))
        try:
            removed = state.remove_track(index)
        except IndexError as exc:
            return await ctx.send(embed=discord.Embed(description=f"❌ {exc}", color=0xFF6B6B))
        await state.sync_now_playing_msg()
        await ctx.send(embed=discord.Embed(description=f"🗑️ Đã xóa: **{removed.title}**", color=0xFF6B6B))


@bot.command(name="clear", aliases=["c", "clearqueue"])
@commands.guild_only()
async def cmd_clear(ctx):
    """Xóa toàn bộ hàng chờ (giữ bài đang phát)."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    if not state.queue:
        return await ctx.send(embed=discord.Embed(description="📭 Queue trống rồi.", color=0xAAAAAA))
    view = ConfirmView(ctx.author)
    msg  = await ctx.send(embed=discord.Embed(
        description=f"⚠️ Xóa **{len(state.queue)} bài** khỏi queue?", color=0xFFA500
    ), view=view)
    await view.wait()
    if view.confirmed:
        count = state.clear_queue()
        await state.sync_now_playing_msg()
        await msg.edit(embed=discord.Embed(
            description=f"🗑️ Đã xóa {count} bài khỏi hàng chờ.", color=0xFF6B6B
        ), view=None)
    else:
        await msg.edit(embed=discord.Embed(description="✅ Đã hủy.", color=0xAAAAAA), view=None)


EMPTY_ROOM_TIMEOUT = 60.0


def _schedule_idle_leave_if_needed(guild: discord.Guild, state: GuildPlayer) -> None:
    """Khi 24/7 TẮT và phòng voice không còn người thật, hẹn giờ tự rời kênh."""
    if state.always_24_7:
        state._cancel_idle_leave()
        return
    vc = guild.voice_client or state.voice
    if not vc or not vc.is_connected() or not vc.channel:
        return
    humans = [m for m in vc.channel.members if not m.bot]
    if humans:
        state._cancel_idle_leave()
        return
    if state.idle_leave_task and not state.idle_leave_task.done():
        return

    async def _auto_leave_empty():
        try:
            await asyncio.sleep(EMPTY_ROOM_TIMEOUT)
            if state.always_24_7:
                return
            vc_now = guild.voice_client or state.voice
            if not vc_now or not vc_now.is_connected() or not vc_now.channel:
                return
            if any(not m.bot for m in vc_now.channel.members):
                return
            state.manual_leave = True
            await state.stop_and_reset()
            await vc_now.disconnect(force=True)
            state.voice = None
            if state.text_channel:
                try:
                    await state.text_channel.send(embed=discord.Embed(
                        description="💤 Phòng voice trống người (chế độ 24/7 đang tắt) — Bot đã tự rời kênh.",
                        color=0xAAAAAA,
                    ))
                except Exception:
                    pass
        except asyncio.CancelledError:
            pass

    state.idle_leave_task = asyncio.create_task(_auto_leave_empty())


@bot.command(name="247", aliases=["alwayson", "stay"])
@commands.guild_only()
async def cmd_247(ctx):
    """Bật/Tắt chế độ 24/7 (mặc định luôn BẬT)."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    enabled = state.toggle_247()
    await state.sync_now_playing_msg()
    if enabled:
        desc = "🟢 **Chế độ 24/7: ĐÃ BẬT** — Bot sẽ giữ kết nối voice 24/7 ngay cả khi hết nhạc hoặc trống người."
        color = 0x1DB954
    else:
        desc = "⚪ **Chế độ 24/7: ĐÃ TẮT** — Bot sẽ tự rời kênh sau 60 giây nếu phòng voice không còn người."
        color = 0xFFA500
        _schedule_idle_leave_if_needed(ctx.guild, state)
    await ctx.send(embed=discord.Embed(description=desc, color=color), delete_after=10)


@bot.command(name="join", aliases=["j"])
@commands.guild_only()
async def cmd_join(ctx):
    """Kéo bot vào kênh của bạn."""
    vc = await ensure_voice(ctx.guild, ctx.author)
    state = gs(ctx.guild)
    badge = "🟢 24/7 đang BẬT" if state.always_24_7 else "⚪ 24/7 đang TẮT"
    await ctx.send(embed=discord.Embed(
        description=f"✅ Đã vào **{vc.channel.name}** ({badge})", color=0x1DB954
    ))


@bot.command(name="leave", aliases=["dc", "bye"])
@commands.guild_only()
async def cmd_leave(ctx):
    """Bot rời kênh voice."""
    if not await _require_same_voice_ctx(ctx):
        return
    state = gs(ctx.guild)
    vc = ctx.guild.voice_client or state.voice
    if vc and vc.is_connected():
        state.manual_leave = True
        state._cancel_idle_leave()
        state._cancel_disconnect_grace()
        state._cancel_reconnect_resume()
        await state.stop_and_reset()
        await vc.disconnect(force=True)
        state.voice = None
        await ctx.send(embed=discord.Embed(description="👋 Đã rời kênh. Tạm biệt!", color=0xFF6B6B))
    else:
        await ctx.send(embed=discord.Embed(description="❌ Bot chưa ở trong kênh nào.", color=0xFF6B6B))


@bot.command(name="status", aliases=["stats", "ping"])
async def cmd_status(ctx):
    """Xem trạng thái hoạt động, ping và số server đang phát nhạc."""
    uptime = str(datetime.timedelta(seconds=int(time.monotonic() - BOT_START_TIME)))
    active_vcs = len(bot.voice_clients)
    playing_now = sum(1 for st in _states.values() if st.playing())
    mode_247 = "🟢 BẬT (Mặc định)"
    if ctx.guild:
        st = gs(ctx.guild)
        mode_247 = "🟢 BẬT" if st.always_24_7 else "⚪ TẮT"
    e = discord.Embed(title="📊 Trạng thái Music Bot v4.0", color=0x1DB954)
    e.add_field(name="📶 Ping", value=f"{round(bot.latency * 1000)} ms", inline=True)
    e.add_field(name="🏠 Tổng Server", value=str(len(bot.guilds)), inline=True)
    e.add_field(name="🔊 Voice Đang Kết Nối", value=f"{active_vcs} ({playing_now} đang phát)", inline=True)
    e.add_field(name="🌙 Chế độ 24/7", value=mode_247, inline=True)
    e.add_field(name="⚡ Stream Cache", value=f"{len(audio_source.stream_cache)} bài", inline=True)
    e.add_field(name="⏱ Uptime", value=uptime, inline=True)
    await ctx.send(embed=e)


class PlaylistHubView(discord.ui.View):
    """Nút thao tác nhanh ngay dưới lệnh !pl."""

    def __init__(self, author: discord.Member):
        super().__init__(timeout=180)
        self.author = author

    @discord.ui.button(label="📂 Playlist của tôi", style=discord.ButtonStyle.primary)
    async def btn_list(self, interaction: discord.Interaction, button: discord.ui.Button):
        playlists = await asyncio.to_thread(pm.list_playlists, interaction.user.id)
        if not playlists:
            return await interaction.response.send_message(
                embed=discord.Embed(description="📭 Bạn chưa có playlist nào. Bấm **Tạo Playlist mới**!", color=0xAAAAAA),
                view=PlaylistEmptyCreateView(),
                ephemeral=True,
            )
        e = discord.Embed(title=f"📂 Playlist của {interaction.user.display_name}", color=0x5865F2)
        for pl in playlists[:10]:
            e.add_field(name=f"📂 {pl['name']}", value=f"🎵 {pl['track_count']} bài", inline=True)
        await interaction.response.send_message(
            embed=e,
            view=PlaylistListView(playlists, interaction.user.id, interaction.user),
            ephemeral=True,
        )

    @discord.ui.button(label="➕ Tạo Playlist mới", style=discord.ButtonStyle.success)
    async def btn_create(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreatePlaylistModal())

    @discord.ui.button(label="❤️ Phát Favorites", style=discord.ButtonStyle.secondary)
    async def btn_fav(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            pl_data = await asyncio.to_thread(pm.get_playlist, interaction.user.id, "favorites")
        except pm.PlaylistError:
            return await interaction.response.send_message(
                embed=discord.Embed(description="❤️ Bạn chưa có playlist `favorites`.", color=0xFFA500),
                ephemeral=True,
            )
        await interaction.response.defer()
        await _load_playlist_to_queue(interaction, pl_data, shuffle=False)


# ─────────────────────────────────────────────────────────────
#  PLAYLIST COMMANDS
# ─────────────────────────────────────────────────────────────

@bot.group(name="playlist", aliases=["pl"], invoke_without_command=True)
async def cmd_playlist(ctx):
    """Quản lý playlist cá nhân."""
    p = PREFIX or ""
    e = discord.Embed(title="📂 Playlist Commands", color=0x5865F2)
    e.add_field(name="📋 Quản lý", inline=False, value=(
        f"`{p}pl create <tên> [mô tả]` — Tạo playlist mới\n"
        f"`{p}pl delete <tên>` — Xóa playlist\n"
        f"`{p}pl rename <tên_cũ> <tên_mới>` — Đổi tên\n"
        f"`{p}pl list [@user]` — Xem danh sách playlist\n"
        f"`{p}pl view <tên> [@user]` — Xem chi tiết playlist\n"
        f"`{p}pl clone <@user> <tên> [tên_mới]` — Clone playlist\n"
    ))
    e.add_field(name="➕ Thêm bài", inline=False, value=(
        f"`{p}pl add <tên> <URL/tên bài>` — Thêm từ YouTube/SoundCloud\n"
        f"`{p}pl add <tên>` + đính kèm file — Upload 1 hoặc nhiều file nhạc\n"
        f"`{p}pl add <tên> <drive_link>` — Thêm từ Google Drive\n"
        f"`{p}pl addcurrent <tên>` — Thêm bài đang phát\n"
        f"`{p}pl remove <tên> <số hoặc khoảng>` — Xóa bài\n"
    ))
    e.add_field(name="▶️ Phát", inline=False, value=(
        f"`{p}pl load <tên> [@user]` — Load playlist vào queue\n"
        f"`{p}pl shuffle <tên> [@user]` — Shuffle rồi load\n"
        f"`{p}pl shufflesave <tên>` — Xáo trộn & lưu vĩnh viễn\n"
        f"`{p}savequeue <tên>` / `{p}saveq` — Lưu queue hiện tại\n"
    ))
    e.set_footer(text="Playlist được lưu vĩnh viễn, an toàn đa người dùng!")
    await ctx.send(embed=e, view=PlaylistHubView(ctx.author))


@cmd_playlist.command(name="create", aliases=["new", "c"])
async def pl_create(ctx, name: str, *, description: str = ""):
    """Tạo playlist mới."""
    try:
        await asyncio.to_thread(pm.create_playlist, ctx.author.id, str(ctx.author), name, description)
        e = discord.Embed(
            title="✅ Tạo playlist thành công!",
            description=f"📂 **{name}**",
            color=0x1DB954,
        )
        if description:
            e.add_field(name="📝 Mô tả", value=description)
        e.set_footer(text=f"Thêm bài bằng: {PREFIX}pl add {name} <URL>")
        await ctx.send(embed=e)
    except pm.PlaylistError as err:
        await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))


@cmd_playlist.command(name="delete", aliases=["del", "d"])
async def pl_delete(ctx, *, name: str):
    """Xóa playlist."""
    try:
        data = await asyncio.to_thread(pm.get_playlist, ctx.author.id, name)
    except pm.PlaylistError as err:
        return await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))

    view = ConfirmView(ctx.author)
    msg  = await ctx.send(embed=discord.Embed(
        description=f"⚠️ Xóa playlist **{data['name']}** ({len(data['tracks'])} bài)?",
        color=0xFFA500,
    ), view=view)
    await view.wait()
    if view.confirmed:
        try:
            await asyncio.to_thread(pm.delete_playlist, ctx.author.id, data["name"])
            await msg.edit(embed=discord.Embed(
                description=f"🗑️ Đã xóa playlist **{data['name']}**.", color=0xFF6B6B
            ), view=None)
        except pm.PlaylistError as err:
            await msg.edit(embed=discord.Embed(description=str(err), color=0xFF6B6B), view=None)
    else:
        await msg.edit(embed=discord.Embed(description="✅ Đã hủy.", color=0xAAAAAA), view=None)


@cmd_playlist.command(name="rename", aliases=["rn"])
async def pl_rename(ctx, old_name: str, new_name: str):
    """Đổi tên playlist."""
    try:
        await asyncio.to_thread(pm.rename_playlist, ctx.author.id, old_name, new_name)
        await ctx.send(embed=discord.Embed(
            description=f"✅ Đã đổi tên **{old_name}** → **{new_name}**.", color=0x1DB954
        ))
    except pm.PlaylistError as err:
        await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))


@cmd_playlist.command(name="list", aliases=["ls"])
async def pl_list(ctx, target: discord.Member = None):
    """Xem danh sách playlist (của mình hoặc người khác)."""
    user = target or ctx.author
    playlists = await asyncio.to_thread(pm.list_playlists, user.id)

    if not playlists:
        msg = f"📭 **{user.display_name}** chưa có playlist nào."
        if user == ctx.author:
            msg += f"\nTạo ngay bằng `{PREFIX}pl create <tên>`!"
        return await ctx.send(embed=discord.Embed(description=msg, color=0xAAAAAA))

    e = discord.Embed(
        title=f"📂 Playlist của {user.display_name} ({len(playlists)} playlist)",
        color=0x5865F2,
    )
    for pl in playlists[:10]:
        val = f"🎵 **{pl['track_count']}** bài"
        if pl.get("description"):
            val += f" | _{pl['description'][:60]}_"
        e.add_field(name=f"📂 {pl['name']}", value=val, inline=False)

    if len(playlists) > 10:
        e.set_footer(text=f"Hiển thị 10/{len(playlists)} — Chọn qua dropdown để xem chi tiết")

    view = PlaylistListView(playlists, user.id, ctx.author)
    await ctx.send(embed=e, view=view)


@cmd_playlist.command(name="view", aliases=["show", "info"])
async def pl_view(ctx, name: str, target: discord.Member = None):
    """Xem chi tiết playlist."""
    user = target or ctx.author
    try:
        pl_data = await asyncio.to_thread(pm.get_playlist, user.id, name)
    except pm.PlaylistError as err:
        return await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))

    view = PlaylistDetailView(pl_data, ctx.author)
    await ctx.send(embed=view.build_embed(), view=view)


async def _finish_pl_add(
    ctx,
    msg: discord.Message,
    name: str,
    query: str,
    max_playlist_items: Optional[int] = None,
    noplaylist: bool = False,
):
    try:
        tracks, skipped, warnings = await _resolve_input_tracks(
            ctx,
            query,
            max_playlist_items=max_playlist_items,
            noplaylist=noplaylist,
        )
    except commands.CommandError as err:
        return await msg.edit(embed=discord.Embed(description=str(err), color=0xFF6B6B), view=None)

    if not tracks:
        err_txt = "\n".join(warnings) if warnings else "❌ Không tìm thấy bài hát hợp lệ."
        return await msg.edit(embed=discord.Embed(description=err_txt, color=0xFF6B6B), view=None)

    updated = await asyncio.to_thread(pm.add_tracks, ctx.author.id, name, tracks)
    if len(tracks) == 1:
        t = tracks[0]
        e = discord.Embed(title="✅ Đã thêm vào playlist!", color=0x1DB954)
        e.add_field(name="🎵 Bài", value=t["title"][:60])
        e.add_field(name="⏱ Thời lượng", value=pm.format_duration(t.get("duration") or 0))
        e.add_field(name="📂 Playlist", value=updated["name"])
        e.add_field(
            name="📡 Nguồn",
            value=f"{pm.source_emoji(t.get('source', 'url'))} {t.get('source', 'url').capitalize()}",
        )
    else:
        e = discord.Embed(title="✅ Đã thêm nhiều bài vào playlist!", color=0x1DB954)
        e.add_field(name="➕ Số bài thêm", value=str(len(tracks)))
        e.add_field(name="📂 Playlist", value=updated["name"])
        e.add_field(name="🎵 Tổng bài", value=str(len(updated["tracks"])))

    notes = []
    if skipped > 0:
        notes.append(f"⚠️ Bỏ qua {skipped} video riêng tư/bị xóa.")
    notes.extend(warnings)
    if notes:
        e.set_footer(text=" | ".join(notes)[:2048])

    await msg.edit(embed=e, view=None)


@cmd_playlist.command(name="add", aliases=["a"])
@commands.cooldown(1, 3, commands.BucketType.user)
async def pl_add(ctx, name: str, *, query: str = ""):
    """Thêm bài vào playlist (YouTube/SoundCloud/Google Drive/1 hoặc nhiều file upload)."""
    try:
        await asyncio.to_thread(pm.get_playlist, ctx.author.id, name)
    except pm.PlaylistError as err:
        return await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))

    if not query and not ctx.message.attachments:
        return await ctx.send(embed=discord.Embed(
            description="❌ Hãy cung cấp URL, tên bài hoặc đính kèm file nhạc.", color=0xFF6B6B
        ))

    if query and not ctx.message.attachments and audio_source.is_youtube_mix_watch_url(query):
        msg_holder: dict[str, Optional[discord.Message]] = {"msg": None}

        async def _on_mix_pick(max_items: Optional[int], noplaylist: bool, _label: str):
            await _finish_pl_add(
                ctx,
                msg_holder["msg"],
                name,
                query,
                max_playlist_items=max_items,
                noplaylist=noplaylist,
            )

        view = MixLimitPickerView(ctx.author, _on_mix_pick)
        msg = await ctx.send(embed=_build_mix_picker_embed(), view=view)
        msg_holder["msg"] = msg
        view.message = msg
        return

    msg = await ctx.send(embed=discord.Embed(description="⏳ Đang xử lý…", color=0x5865F2))
    await _finish_pl_add(ctx, msg, name, query)


@cmd_playlist.command(name="remove", aliases=["rm"])
async def pl_remove(ctx, name: str, *, arg: str):
    """Xóa bài khỏi playlist. VD: pl remove rock 3 hoặc pl remove rock 3-10"""
    m = re.match(r"^\s*(\d+)\s*-\s*(\d+)\s*$", arg)
    try:
        if m:
            s, e_ = int(m.group(1)), int(m.group(2))
            _, removed = await asyncio.to_thread(pm.remove_track_range, ctx.author.id, name, s, e_)
            await ctx.send(embed=discord.Embed(
                description=f"🗑️ Đã xóa **{len(removed)} bài** (#{min(s, e_)}–#{max(s, e_)}) khỏi **{name}**.",
                color=0xFF6B6B,
            ))
        else:
            index = int(arg.strip())
            _, removed = await asyncio.to_thread(pm.remove_track, ctx.author.id, name, index)
            await ctx.send(embed=discord.Embed(
                description=f"🗑️ Đã xóa **{removed['title'][:60]}** khỏi **{name}**.",
                color=0xFF6B6B,
            ))
    except pm.PlaylistError as err:
        await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))
    except ValueError:
        await ctx.send(embed=discord.Embed(
            description="❌ Sai cú pháp. VD: `pl remove rock 3` hoặc `pl remove rock 3-10`",
            color=0xFF6B6B,
        ))


@cmd_playlist.command(name="addcurrent", aliases=["ac", "addnp"])
@commands.guild_only()
async def pl_addcurrent(ctx, *, name: str):
    """Thêm bài đang phát vào playlist."""
    state = gs(ctx.guild)
    if not state.current:
        return await ctx.send(embed=discord.Embed(description="❌ Không có bài nào đang phát.", color=0xFF6B6B))
    try:
        track = state.current.to_track_dict()
        await asyncio.to_thread(pm.add_track, ctx.author.id, name, track)
        e = discord.Embed(title="✅ Đã lưu bài đang phát vào playlist!", color=0x1DB954)
        e.add_field(name="🎵 Bài", value=state.current.title[:60])
        e.add_field(name="📂 Playlist", value=name)
        await ctx.send(embed=e)
    except pm.PlaylistError as err:
        await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))


@cmd_playlist.command(name="load", aliases=["play", "start"])
@commands.guild_only()
async def pl_load(ctx, name: str, target: discord.Member = None):
    """Load playlist vào queue và bắt đầu phát."""
    user = target or ctx.author
    try:
        pl_data = await asyncio.to_thread(pm.get_playlist, user.id, name)
    except pm.PlaylistError as err:
        return await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))
    await _load_playlist_to_queue(ctx, pl_data, shuffle=False)


@cmd_playlist.command(name="shuffle", aliases=["sh", "random"])
@commands.guild_only()
async def pl_shuffle_load(ctx, name: str, target: discord.Member = None):
    """Shuffle playlist rồi load vào queue."""
    user = target or ctx.author
    try:
        pl_data = await asyncio.to_thread(pm.get_playlist, user.id, name)
    except pm.PlaylistError as err:
        return await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))
    await _load_playlist_to_queue(ctx, pl_data, shuffle=True)


@cmd_playlist.command(name="clone", aliases=["copy"])
async def pl_clone(ctx, target: discord.Member, name: str, new_name: str = None):
    """Clone playlist của người khác về mình."""
    try:
        data = await asyncio.to_thread(
            pm.clone_playlist,
            target.id,
            name,
            ctx.author.id,
            str(ctx.author),
            new_name,
        )
        e = discord.Embed(title="✅ Clone playlist thành công!", color=0x1DB954)
        e.add_field(name="📂 Playlist", value=data["name"])
        e.add_field(name="🎵 Số bài", value=str(len(data["tracks"])))
        e.add_field(name="👤 Clone từ", value=target.mention)
        await ctx.send(embed=e)
    except pm.PlaylistError as err:
        await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))


@cmd_playlist.command(name="shufflesave", aliases=["mix"])
async def pl_shuffle_inplace(ctx, *, name: str):
    """Xáo trộn thứ tự bài trong playlist (lưu vĩnh viễn)."""
    try:
        data = await asyncio.to_thread(pm.shuffle_playlist, ctx.author.id, name)
        e = discord.Embed(title="🔀 Đã xáo trộn playlist!", color=0x1DB954)
        e.add_field(name="📂 Playlist", value=data["name"])
        e.add_field(name="🎵 Số bài", value=str(len(data["tracks"])))
        await ctx.send(embed=e)
    except pm.PlaylistError as err:
        await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))


@bot.command(name="savequeue", aliases=["saveq", "saveas"])
@commands.guild_only()
async def cmd_savequeue(ctx, *, name: str):
    """Lưu queue hiện tại thành playlist."""
    state = gs(ctx.guild)
    songs = ([state.current] if state.current else []) + list(state.queue)
    if not songs:
        return await ctx.send(embed=discord.Embed(
            description="❌ Queue trống, không có gì để lưu.", color=0xFF6B6B
        ))
    try:
        data = await asyncio.to_thread(pm.save_queue_as, ctx.author.id, str(ctx.author), name, songs)
        e = discord.Embed(title="💾 Đã lưu queue thành playlist!", color=0x1DB954)
        e.add_field(name="📂 Playlist", value=data["name"])
        e.add_field(name="🎵 Số bài", value=str(len(data["tracks"])))
        e.set_footer(text=f"Dùng '{PREFIX}pl load {name}' để phát lại!")
        await ctx.send(embed=e)
    except pm.PlaylistError as err:
        await ctx.send(embed=discord.Embed(description=str(err), color=0xFF6B6B))


# ─────────────────────────────────────────────────────────────
#  HELP
# ─────────────────────────────────────────────────────────────

@bot.command(name="help", aliases=["h"])
async def cmd_help(ctx):
    """Xem toàn bộ lệnh (có các tab chuyển mục)."""
    view = HelpView("play")
    await ctx.send(embed=view.build_embed(), view=view)


# ─────────────────────────────────────────────────────────────
#  EVENTS
# ─────────────────────────────────────────────────────────────

@bot.event
async def setup_hook():
    bot.add_view(PlayerView())
    bot.add_view(Idle247View())


@bot.event
async def on_ready():
    log.info("%s online! Prefix: '%s' | Guilds: %d | 24/7 Default: ON", bot.user, PREFIX, len(bot.guilds))
    p = PREFIX or ""
    Path("playlists").mkdir(exist_ok=True)
    Path("temp_audio").mkdir(exist_ok=True)
    await bot.change_presence(activity=discord.Activity(
        type=discord.ActivityType.listening, name=f"{p}play | {p}pl | 24/7 Music"
    ))


@bot.event
async def on_guild_remove(guild: discord.Guild):
    state = _states.pop(guild.id, None)
    if state is not None:
        state._cancel_disconnect_grace()
        state._cancel_idle_leave()
        state._cancel_reconnect_resume()
        await state.stop_and_reset()


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if not bot.user:
        return
    state = gs(member.guild)

    # 1. Theo dõi người nghe khi chế độ 24/7 bị TẮT (khi 24/7 BẬT mặc định, không bao giờ tự rời)
    if member.id != bot.user.id:
        vc = member.guild.voice_client or state.voice
        if vc and vc.is_connected() and vc.channel:
            if after.channel == vc.channel and not member.bot:
                state._cancel_idle_leave()
            elif before.channel == vc.channel and after.channel != vc.channel:
                _schedule_idle_leave_if_needed(member.guild, state)
        return

    # 2. Sự kiện Voice của chính Bot
    if before.channel is not None and after.channel is None:
        # Chờ 3 giây để phân biệt Discord transient reconnect với disconnect thật sự
        state._cancel_disconnect_grace()

        async def _graceful_disconnect_cleanup():
            try:
                await asyncio.sleep(3.0)
                vc = member.guild.voice_client
                if vc is not None and vc.is_connected():
                    state.voice = vc
                    return

                # Ở chế độ 24/7 mặc định: nếu không phải chủ động !leave, thử tự nối lại kênh cũ 1 lần (có voice_lock)
                if (
                    state.always_24_7
                    and not state.manual_leave
                    and state.last_voice_channel_id == before.channel.id
                ):
                    try:
                        async with state.voice_lock:
                            vc_check = member.guild.voice_client
                            if vc_check is not None and vc_check.is_connected():
                                state.voice = vc_check
                                return
                            rejoined = await before.channel.connect(timeout=10.0, reconnect=True, self_deaf=True)
                            state.voice = rejoined
                            if isinstance(before.channel, discord.StageChannel):
                                try:
                                    await member.guild.me.edit(suppress=False)
                                except Exception:
                                    pass
                        log.info("[24/7] Auto-rejoined %s (%s)", before.channel.name, member.guild.id)
                        if (state.queue or state.current) and not state.playing() and not state.paused():
                            if state.current is not None:
                                state.queue.insert(0, state.current.clone_for_loop())
                                state.current = None
                            await state.advance(state.text_channel)
                        return
                    except Exception as exc:
                        log.warning("[24/7] Auto-rejoin failed for guild %s: %s", member.guild.id, exc)

                await state.stop_and_reset()
                state.voice = None
                state.manual_leave = False
                log.info("[Voice] Bot disconnected from %s (%s) — state reset.", before.channel.name, member.guild.id)
            except asyncio.CancelledError:
                pass

        state.disconnect_task = asyncio.create_task(_graceful_disconnect_cleanup())

    elif before.channel is None and after.channel is not None:
        state._cancel_disconnect_grace()
        state.manual_leave = False
        state.last_voice_channel_id = after.channel.id
        if member.guild.voice_client:
            state.voice = member.guild.voice_client

    elif before.channel is not None and after.channel is not None and before.channel != after.channel:
        state._cancel_disconnect_grace()
        state.last_voice_channel_id = after.channel.id
        state.voice = member.guild.voice_client or state.voice
        if state.voice and state.playing():
            state.voice.pause()
            await asyncio.sleep(0.3)
            if state.voice and state.voice.is_paused():
                state.voice.resume()


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.NoPrivateMessage):
        return await ctx.send(embed=discord.Embed(
            description="❌ Lệnh này chỉ dùng được trong Server (không dùng trong DM).",
            color=0xFF6B6B,
        ))
    if isinstance(error, commands.CommandOnCooldown):
        return await ctx.send(embed=discord.Embed(
            description=f"⏳ Chờ **{error.retry_after:.1f}s** trước khi dùng lại lệnh này.",
            color=0xFFA500,
        ), delete_after=5)
    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.send(embed=discord.Embed(
            description=f"❌ Thiếu tham số! Gõ `{PREFIX}help` để xem hướng dẫn.",
            color=0xFF6B6B,
        ))
    if isinstance(error, commands.BadArgument):
        return await ctx.send(embed=discord.Embed(
            description="❌ Tham số không hợp lệ.",
            color=0xFF6B6B,
        ))
    if isinstance(error, commands.CommandInvokeError):
        orig = error.original
        if isinstance(orig, asyncio.TimeoutError):
            return await ctx.send(embed=discord.Embed(
                title="⚠️ Lỗi kết nối Voice (Timeout)",
                description=(
                    "Không thể bắt tay kết nối tới máy chủ Voice Discord.\n\n"
                    "👉 **Kiểm tra ngay:**\n"
                    "1. **Chạy trùng Token:** Tắt bớt tiến trình chạy trùng token.\n"
                    "2. **Quyền hạn:** Kiểm tra Bot có quyền **Connect & Speak**.\n"
                    "3. **Voice Region:** Đổi Voice Region sang **Singapore**."
                ),
                color=0xFF6B6B,
            ))
        log.exception("CommandInvokeError in %s", ctx.command, exc_info=orig)
        return await ctx.send(embed=discord.Embed(description=f"❌ Lỗi thực thi: {orig}", color=0xFF6B6B))
    if isinstance(error, commands.CommandError):
        return await ctx.send(embed=discord.Embed(description=str(error), color=0xFF6B6B))
    log.error("Unhandled command error in %s: %s", ctx.command, error)


# ─────────────────────────────────────────────────────────────
#  RUN
# ─────────────────────────────────────────────────────────────

def main():
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise ValueError("Thiếu DISCORD_TOKEN trong .env!")
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
