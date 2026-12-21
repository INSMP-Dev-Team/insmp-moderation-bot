import asyncio
import sqlite3
from datetime import datetime, timezone
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

import config
from storage import moderation_db
from common import is_staff


REPOST_DEBOUNCE_SECONDS = 3.0


def sticky_db() -> sqlite3.Connection:
    return moderation_db()


def ensure_sticky_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stickies (
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER,
            content TEXT NOT NULL,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (channel_id)
        )
        """
    )
    conn.commit()


def init_sticky_db() -> None:
    conn = sticky_db()
    try:
        ensure_sticky_db(conn)
    finally:
        conn.close()


def get_sticky_for_channel(channel_id: int) -> Optional[sqlite3.Row]:
    conn = sticky_db()
    try:
        ensure_sticky_db(conn)
        return conn.execute(
            "SELECT * FROM stickies WHERE channel_id = ?", (channel_id,)
        ).fetchone()
    finally:
        conn.close()


def list_stickies_for_guild(guild_id: int) -> list[sqlite3.Row]:
    conn = sticky_db()
    try:
        ensure_sticky_db(conn)
        return conn.execute(
            "SELECT * FROM stickies WHERE guild_id = ? ORDER BY created_at ASC", (guild_id,)
        ).fetchall()
    finally:
        conn.close()


def create_sticky(*, guild_id: int, channel_id: int, content: str, created_by: int) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn = sticky_db()
    try:
        ensure_sticky_db(conn)
        conn.execute(
            """
            INSERT INTO stickies (guild_id, channel_id, message_id, content, created_by, created_at, updated_at)
            VALUES (?, ?, NULL, ?, ?, ?, ?)
            """,
            (guild_id, channel_id, content, created_by, now, now),
        )
        conn.commit()
    finally:
        conn.close()


def set_sticky_message_id(channel_id: int, message_id: Optional[int]) -> None:
    conn = sticky_db()
    try:
        ensure_sticky_db(conn)
        conn.execute(
            "UPDATE stickies SET message_id = ? WHERE channel_id = ?",
            (message_id, channel_id),
        )
        conn.commit()
    finally:
        conn.close()


def update_sticky_content(channel_id: int, content: str) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    conn = sticky_db()
    try:
        ensure_sticky_db(conn)
        cur = conn.execute(
            "UPDATE stickies SET content = ?, updated_at = ? WHERE channel_id = ?",
            (content, now, channel_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_sticky(channel_id: int) -> bool:
    conn = sticky_db()
    try:
        ensure_sticky_db(conn)
        cur = conn.execute("DELETE FROM stickies WHERE channel_id = ?", (channel_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def sticky_embed(content: str) -> discord.Embed:
    embed = discord.Embed(
        title="Stickied Message",
        description=content,
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="bwaa.")
    return embed


class Sticky(commands.Cog):
    sticky_group = app_commands.Group(
        name="sticky",
        description="manage the stick",
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        init_sticky_db()
        self._pending_reposts: dict[int, asyncio.Task] = {}

    def cog_unload(self):
        for task in self._pending_reposts.values():
            task.cancel()

    async def can_manage_stickies(self, interaction: discord.Interaction) -> bool:
        if interaction.user is None:
            return False

        if config.is_bot_owner_id(interaction.user.id):
            return True

        return isinstance(interaction.user, discord.Member) and is_staff(interaction.user)

    async def guard(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None or interaction.guild.id != config.HOME_GUILD_ID:
            await interaction.response.send_message(
                "This command can only be used in the configured home server.",
                ephemeral=True,
            )
            return False

        if not await self.can_manage_stickies(interaction):
            await interaction.response.send_message(
                "You do not have permission to use this command.",
                ephemeral=True,
            )
            return False

        return True

    async def repost_sticky(self, channel: discord.TextChannel, row: sqlite3.Row) -> None:
        old_message_id = row["message_id"]

        if old_message_id is not None:
            try:
                old_message = await channel.fetch_message(int(old_message_id))
                await old_message.delete()
            except discord.HTTPException:
                pass

        try:
            new_message = await channel.send(
                embed=sticky_embed(row["content"]),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            return

        set_sticky_message_id(channel.id, new_message.id)

    def schedule_repost(self, channel: discord.TextChannel) -> None:
        existing = self._pending_reposts.get(channel.id)
        if existing is not None and not existing.done():
            existing.cancel()

        self._pending_reposts[channel.id] = asyncio.create_task(
            self._repost_after_delay(channel)
        )

    async def _repost_after_delay(self, channel: discord.TextChannel) -> None:
        try:
            await asyncio.sleep(REPOST_DEBOUNCE_SECONDS)
        except asyncio.CancelledError:
            return

        row = get_sticky_for_channel(channel.id)
        if row is not None:
            await self.repost_sticky(channel, row)

        self._pending_reposts.pop(channel.id, None)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or self.bot.user is None:
            return

        if message.author.id == self.bot.user.id:
            return

        if not isinstance(message.channel, discord.TextChannel):
            return

        row = get_sticky_for_channel(message.channel.id)
        if row is None:
            return

        self.schedule_repost(message.channel)

    @sticky_group.command(name="new", description="make a stick")
    @app_commands.describe(channel="the channel to stick", message="message of the stick")
    async def sticky_new(self, interaction: discord.Interaction, channel: discord.TextChannel, message: str):
        if not await self.guard(interaction):
            return

        if get_sticky_for_channel(channel.id) is not None:
            await interaction.response.send_message(
                f"{channel.mention} has already been sticked, /stick edit to edit"
                "or `/sticky remove` :3",
                ephemeral=True,
            )
            return

        try:
            sent = await channel.send(
                embed=sticky_embed(message),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            await interaction.response.send_message(
                f"failed to make a stick in {channel.mention}: {exc}",
                ephemeral=True,
            )
            return

        create_sticky(
            guild_id=interaction.guild.id,
            channel_id=channel.id,
            content=message,
            created_by=interaction.user.id,
        )
        set_sticky_message_id(channel.id, sent.id)

        await interaction.response.send_message(
            f"{channel.mention} has been stuck.", ephemeral=True
        )

    @sticky_group.command(name="edit", description="edit a stick")
    @app_commands.describe(channel="channel to edit a stick in.", message="new stick message")
    async def sticky_edit(self, interaction: discord.Interaction, channel: discord.TextChannel, message: str):
        if not await self.guard(interaction):
            return

        row = get_sticky_for_channel(channel.id)
        if row is None:
            await interaction.response.send_message(
                f"{channel.mention} has no active stick",
                ephemeral=True,
            )
            return

        update_sticky_content(channel.id, message)

        row = get_sticky_for_channel(channel.id)
        await self.repost_sticky(channel, row)

        await interaction.response.send_message(
            f"Sticky message in {channel.mention} updated", ephemeral=True
        )

    @sticky_group.command(name="remove", description="remove a stick")
    @app_commands.describe(channel="channel to remove a stick from")
    async def sticky_remove(self, interaction: discord.Interaction, channel: discord.TextChannel):
        if not await self.guard(interaction):
            return

        row = get_sticky_for_channel(channel.id)
        if row is None:
            await interaction.response.send_message(
                f"{channel.mention} has no stick",
                ephemeral=True,
            )
            return

        pending = self._pending_reposts.pop(channel.id, None)
        if pending is not None and not pending.done():
            pending.cancel()

        old_message_id = row["message_id"]
        if old_message_id is not None:
            try:
                old_message = await channel.fetch_message(int(old_message_id))
                await old_message.delete()
            except discord.HTTPException:
                pass

        delete_sticky(channel.id)

        await interaction.response.send_message(
            f"stick removed from {channel.mention}.", ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Sticky(bot))
