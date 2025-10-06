import discord
import random
import string
import logging
import re
import asyncio
import json
import os
from pathlib import Path

from discord import app_commands
from discord.ext import commands
from typing import TYPE_CHECKING, List
from discord.ui import Button, View, Select

from ballsdex.settings import settings
from ballsdex.core.utils.transformers import BallTransform
from ballsdex.core.utils.logging import log_action
from ballsdex.settings import settings

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

log = logging.getLogger("ballsdex.packages.boss.cog")
FILENAME_RE = re.compile(r"^(.+)(\.\S+)$")

from ballsdex.core.models import (
    Ball,
    BallInstance,
    BlacklistedGuild,
    BlacklistedID,
    GuildConfig,
    Player,
    Trade,
    TradeObject,
    balls,
    specials,
)

class JoinButton(Button):
    def __init__(self, boss_cog):
        super().__init__(label="Join Boss Battle", style=discord.ButtonStyle.primary)
        self.boss_cog = boss_cog

    async def callback(self, interaction: discord.Interaction):
        if not self.boss_cog.boss_enabled:
            return await interaction.response.send_message("Boss is disabled", ephemeral=True)
        if [int(interaction.user.id), self.boss_cog.round] in self.boss_cog.usersinround:
            return await interaction.response.send_message("You have already joined the boss", ephemeral=True)
        if self.boss_cog.round != 0 and interaction.user.id not in self.boss_cog.users:
            return await interaction.response.send_message(
                "It is too late to join the boss, or you have died", ephemeral=True
            )
        if interaction.user.id in self.boss_cog.users:
            return await interaction.response.send_message(
                "You have already joined the boss", ephemeral=True
            )
        self.boss_cog.users.append(interaction.user.id)
        await interaction.response.send_message(
            "You have joined the Boss Battle! Check your DMs to optionally pre-select a ball for round 1.",
            ephemeral=True,
        )
        # Notify the channel that a new user has joined the boss battle
        ch = interaction.channel
        if isinstance(ch, (discord.TextChannel, discord.Thread)):
            await ch.send(f"{interaction.user.mention} has joined the Boss Battle!")
        # Offer pre-join selection via DM (optional)
        try:
            await self.boss_cog.send_prejoin_ball_selection(interaction.user.id)
        except Exception:
            log.warning("Failed to DM pre-join selection to %s (joined via button)", interaction.user.id, exc_info=True)

class InventoryPaginator(View):
    def __init__(self, boss_cog, user_id: int, balls: List[BallInstance], page_size: int = 5):
        super().__init__(timeout=180)
        self.boss_cog = boss_cog
        self.user_id = user_id
        self.balls = balls
        self.page_size = page_size
        self.current_page = 0
        self.update_buttons()

    def update_buttons(self):
        self.clear_items()
        start = self.current_page * self.page_size
        end = start + self.page_size
        current_balls = self.balls[start:end]

        # Add ball selection buttons
        for ball in current_balls:
            self.add_item(BallButton(self.boss_cog, ball))

        # Add navigation buttons
        if self.current_page > 0:
            self.add_item(PreviousPageButton(self))
        if end < len(self.balls):
            self.add_item(NextPageButton(self))

    async def send(self, interaction: discord.Interaction):
        start = self.current_page * self.page_size
        end = start + self.page_size
        current_balls = self.balls[start:end]
        description = "\n".join(
            f"{ball.description(short=True, include_emoji=True, bot=self.boss_cog.bot)}"
            for ball in current_balls
        )
        embed = discord.Embed(
            title="Your Inventory",
            description=description or "No balls available.",
            color=discord.Color.blue(),
        )
        await interaction.response.edit_message(embed=embed, view=self)


class PreviousPageButton(Button):
    def __init__(self, paginator: InventoryPaginator):
        super().__init__(label="Previous", style=discord.ButtonStyle.secondary)
        self.paginator = paginator

    async def callback(self, interaction: discord.Interaction):
        self.paginator.current_page -= 1
        self.paginator.update_buttons()
        await self.paginator.send(interaction)


class NextPageButton(Button):
    def __init__(self, paginator: InventoryPaginator):
        super().__init__(label="Next", style=discord.ButtonStyle.secondary)
        self.paginator = paginator

    async def callback(self, interaction: discord.Interaction):
        self.paginator.current_page += 1
        self.paginator.update_buttons()
        await self.paginator.send(interaction)


class BallButton(Button):
    def __init__(self, boss_cog, ball: BallInstance):
        super().__init__(label=f"{ball.ball.country}", style=discord.ButtonStyle.primary)
        self.boss_cog = boss_cog
        self.ball = ball
        self.clicked = False  # Add a state flag to track if the button has been clicked

    async def callback(self, interaction: discord.Interaction):
        if self.clicked:  # Prevent the callback from running multiple times
            return await interaction.response.send_message(
                "You have already selected a ball!", ephemeral=True
            )

        self.clicked = True  # Mark the button as clicked

        # Disable all buttons immediately to prevent further interaction
        if self.view:
            for item in list(self.view.children or []):
                if isinstance(item, Button):
                    item.disabled = True
        if interaction.message:
            await interaction.message.edit(view=self.view)

        # Call the boss cog's select_ball method
        await self.boss_cog.select_ball(interaction, self.ball)

class BossView(View):
    def __init__(self, boss_cog):
        super().__init__(timeout=None)
        self.add_item(JoinButton(boss_cog))

# Removed guild scoping so /boss is available globally; admin-only actions are still protected
class Boss(commands.GroupCog):
    """
    Boss commands.
    """

    def __init__(self, bot: "BallsDexBot"):
        self.bot = bot
        self.boss_enabled = False
        self.balls = []
        self.users = []
        self.usersdamage = []
        self.usersinround = []
        self.currentvalue = ("")
        self.bossHP = 40000
        self.picking = False
        self.round = 0
        self.attack = False
        self.bossattack = 0
        self.bossball = None
        self.bosswild = None
        self.user_balls = {}
        # Pre-selected balls during join phase (before first round starts)
        self.preselected: dict[int, BallInstance] = {}
        # Track created round threads to clean up on conclude/cancel
        self.round_threads: list[int] = []
        self.boss_channel_id = None
        self.ball_health = {}
        self.picked = False
        self.final_blow_player_id = None
        log.info("Boss cog initialized")
        # Attempt to load any persisted state
        try:
            self.load_state()
        except Exception:
            log.warning("Failed to load boss state (starting fresh)", exc_info=True)

    # -------------------- Persistence Helpers --------------------
    STATE_FILE = "boss_state.json"

    def serialize_for_json(self, obj):
        if isinstance(obj, set):
            return list(obj)
        return str(obj)

    def save_state(self):
        """Persist current boss encounter state so it can survive a bot restart."""
        if not self.boss_enabled:
            # If not active, remove lingering state file
            if os.path.exists(self.STATE_FILE):
                try:
                    os.remove(self.STATE_FILE)
                except OSError:
                    pass
            return
        data = {
            "boss_enabled": self.boss_enabled,
            "users": self.users,
            "usersdamage": self.usersdamage,
            "usersinround": self.usersinround,
            "currentvalue": self.currentvalue,
            "bossHP": self.bossHP,
            "picking": self.picking,
            "round": self.round,
            "attack": self.attack,
            "bossattack": self.bossattack,
            "boss_channel_id": self.boss_channel_id,
            "picked": self.picked,
            "final_blow_player_id": self.final_blow_player_id,
            # We cannot serialize Ball / BallInstance directly; we store identifiers
            "bossball_id": getattr(self.bossball, "id", None),
            "ball_health": self.ball_health,
            "user_ball_ids": {uid: getattr(bi, "id", None) for uid, bi in self.user_balls.items() if hasattr(bi, "id")},
        }
        try:
            with open(self.STATE_FILE, "w", encoding="utf-8") as fp:
                json.dump(data, fp)
            log.debug("Boss state saved (round=%s hp=%s users=%s)", self.round, self.bossHP, len(self.users))
        except Exception:
            log.error("Failed to save boss state", exc_info=True)

    def load_state(self):
        """Load persisted state if a boss battle was active previously.

        Note: Ball / BallInstance objects are re-resolved lazily/as-needed; we only restore primitive fields here.
        """
        if not os.path.exists(self.STATE_FILE):
            return
        with open(self.STATE_FILE, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if not data.get("boss_enabled"):
            return
        self.boss_enabled = True
        self.users = data.get("users", [])
        self.usersdamage = data.get("usersdamage", [])
        self.usersinround = data.get("usersinround", [])
        self.currentvalue = data.get("currentvalue", "")
        self.bossHP = data.get("bossHP", 40000)
        self.picking = data.get("picking", False)
        self.round = data.get("round", 0)
        self.attack = data.get("attack", False)
        self.bossattack = data.get("bossattack", 0)
        self.boss_channel_id = data.get("boss_channel_id")
        self.picked = data.get("picked", False)
        self.final_blow_player_id = data.get("final_blow_player_id")
        self.ball_health = data.get("ball_health", {})
        # bossball and user_balls require DB lookups; schedule after loop if bot is ready
        bossball_id = data.get("bossball_id")
        user_ball_ids = data.get("user_ball_ids", {})

        async def resolve_instances():
            from ballsdex.core.models import BallInstance, Ball
            try:
                if bossball_id is not None:
                    self.bossball = await Ball.get_or_none(id=bossball_id)
                for uid, iid in user_ball_ids.items():
                    if iid is None:
                        continue
                    bi = await BallInstance.get_or_none(id=iid).prefetch_related("ball")
                    if bi:
                        self.user_balls[int(uid)] = bi
            except Exception:
                log.warning("Failed to fully restore boss instance references", exc_info=True)

        # If bot loop running, create a task to resolve objects
        try:
            self.bot.loop.create_task(resolve_instances())
        except Exception:
            pass
        log.info("Restored boss state: round=%s hp=%s users=%s", self.round, self.bossHP, len(self.users))

    bossadmin = app_commands.Group(name="admin", description="admin commands for boss")

    @bossadmin.command(name="start")
    @app_commands.checks.has_any_role(*settings.root_role_ids, *settings.admin_role_ids)
    async def start(self, interaction: discord.Interaction, ball: BallTransform, hp_amount: int | None = None):
        """
        Start the boss
        """
        if self.boss_enabled:
            return await interaction.response.send_message(f"There is already an ongoing boss battle", ephemeral=True)
        log.debug("Boss start invoked by %s (%s) with ball=%s hp_amount=%s", interaction.user, interaction.user.id, getattr(ball, 'country', None), hp_amount)
        self.bossHP = hp_amount if hp_amount is not None else 40000
        self.boss_channel_id = interaction.channel_id  # Store the channel ID

        def generate_random_name():
            source = string.ascii_uppercase + string.ascii_lowercase + string.ascii_letters
            return "".join(random.choices(source, k=15))

        # Resolve artwork under admin_panel/media; fallback to message without file if missing
        media_base = Path("./admin_panel/media")
        collection_path = media_base / ball.collection_card.lstrip("/")
        extension = (ball.collection_card.split(".")[-1] if "." in ball.collection_card else "png")
        file_name = f"nt_{generate_random_name()}.{extension}"
        if collection_path.exists():
            await interaction.response.send_message(
                f"# The boss battle has begun!\n-# HP: {self.bossHP}\nPlayers have 10 minutes to join!",
                file=discord.File(str(collection_path), filename=file_name),
                view=BossView(self)
            )
        else:
            await interaction.response.send_message(
                f"# The boss battle has begun!\n-# HP: {self.bossHP}\nPlayers have 10 minutes to join!",
                view=BossView(self)
            )
        if ball:
            self.boss_enabled = True
            self.bossball = ball

            extension = (ball.wild_card.split(".")[-1] if "." in ball.wild_card else "png")
            wild_path = media_base / ball.wild_card.lstrip("/")
            file_name = f"nt_{generate_random_name()}.{extension}"
            if wild_path.exists():
                self.bosswild = discord.File(str(wild_path), filename=file_name)
            else:
                self.bosswild = None

        # Start the join timer
        await self.start_join_timer(interaction)
        self.save_state()

    @app_commands.command(name="join", description="Join the current boss battle")
    async def join(self, interaction: discord.Interaction):
        """Join the ongoing boss battle (if one is active)."""
        if not self.boss_enabled:
            return await interaction.response.send_message("There is no active boss battle.", ephemeral=True)
        # already in round and not previously joined
        if [int(interaction.user.id), self.round] in self.usersinround:
            return await interaction.response.send_message("You have already joined the boss this round.", ephemeral=True)
        if self.round != 0 and interaction.user.id not in self.users:
            return await interaction.response.send_message("It is too late to join the boss, or you have died.", ephemeral=True)
        if interaction.user.id in self.users:
            return await interaction.response.send_message("You have already joined the boss battle.", ephemeral=True)
        self.users.append(interaction.user.id)
        await interaction.response.send_message(
            "You have joined the Boss Battle! Check your DMs to optionally pre-select a ball for round 1.",
            ephemeral=True,
        )
        ch = interaction.channel
        if isinstance(ch, (discord.TextChannel, discord.Thread)):
            await ch.send(f"{interaction.user.mention} has joined the Boss Battle!")
        # Offer pre-join selection via DM (no timeout, optional)
        try:
            await self.send_prejoin_ball_selection(interaction.user.id)
        except Exception:
            log.warning("Failed to DM pre-join selection to %s", interaction.user.id, exc_info=True)
        self.save_state()

    @app_commands.command(name="status", description="Show the current boss battle status")
    async def status(self, interaction: discord.Interaction):
        """Display current boss HP, round, player count, and phase."""
        if not self.boss_enabled:
            return await interaction.response.send_message("No active boss battle right now.", ephemeral=True)
        phase = "Picking" if self.picking else ("Idle" if self.round == 0 else ("Resolving"))
        mode = "Attack" if self.attack else "Defend"
        hp = max(self.bossHP, 0)
        await interaction.response.send_message(
            f"Boss Battle Status:\nHP: {hp}\nRound: {self.round}\nPlayers Joined: {len(self.users)}\nMode: {mode}\nPhase: {phase}",
            ephemeral=True,
        )

    @app_commands.command(name="leave", description="Leave the current boss battle")
    async def leave(self, interaction: discord.Interaction):
        """Allow a player to leave the ongoing boss battle."""
        if not self.boss_enabled:
            return await interaction.response.send_message("There is no active boss battle.", ephemeral=True)

        uid = int(interaction.user.id)
        if uid not in self.users:
            return await interaction.response.send_message("You are not in the boss battle.", ephemeral=True)

        # Remove the user from participants and clear any selections/preselections
        try:
            self.users.remove(uid)
        except ValueError:
            pass
        self.preselected.pop(uid, None)
        self.user_balls.pop(uid, None)
        self.ball_health.pop(uid, None)
        # Remove any selection record for the current round
        self.usersinround = [p for p in self.usersinround if not (p[0] == uid and p[1] == self.round)]

        await interaction.response.send_message("You have left the Boss Battle.", ephemeral=True)

        # Announce in the boss channel
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        if not isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
            ch = interaction.channel
            boss_channel = ch if isinstance(ch, (discord.TextChannel, discord.Thread)) else None
        if boss_channel:
            try:
                await boss_channel.send(f"{interaction.user.mention} has left the Boss Battle.")
            except Exception:
                pass

        # If we're in a picking phase, check if the round should auto-resolve now
        if self.picking and (len(self.users) == 0 or len(self.usersinround) == len(self.users)):
            await self._end_round(interaction)

        self.save_state()

    async def start_join_timer(self, interaction: discord.Interaction):
        ch = interaction.channel
        if not isinstance(ch, (discord.TextChannel, discord.Thread)):
            return
        message = await ch.send("Players have 10 minutes to join the boss battle!")
        for i in range(600, 0, -1):
            minutes, seconds = divmod(i, 60)
            await message.edit(content=f"`{minutes:02}:{seconds:02}` remaining to join the boss battle!")
            await asyncio.sleep(1)  # 1 second
        if self.boss_enabled and not self.picking:
            await self.start_round(interaction)

    async def start_round(self, interaction: discord.Interaction | None):
        """
        Start a new round of the boss battle.
        """
        if not self.boss_enabled:
            return
    
        if not self.boss_channel_id and interaction is not None:
            self.boss_channel_id = interaction.channel_id
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        if not isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
            return
        self.picking = True
        self.attack = random.randint(1, 10)  # Randomly pick attack or defend round
    
        if self.round == 0:
            # Send a message indicating the first round is starting
            await boss_channel.send("First round is starting...")
    
        if self.attack <= 3:  # 30% chance to attack
            await boss_channel.send("Starting `Attack` round...")
            if interaction is not None:
                await self._attack_round(interaction)
        else:
            await boss_channel.send("Starting `Defend` round...")
            if interaction is not None:
                await self._defend_round(interaction)

        # Start the round timer
        await self.start_round_timer(interaction)
        self.save_state()

    async def start_round_timer(self, interaction: discord.Interaction | None):
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        if not isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
            return
        message = await boss_channel.send("01:00 remaining in this round!")
        for i in range(60, 0, -1):
            minutes, seconds = divmod(i, 60)
            await message.edit(content=f"`{minutes:02}:{seconds:02}` remaining in this round!")
            await asyncio.sleep(1)  # 1 second
        if self.picking:
            await self._end_round(interaction)

    async def send_ball_selection(self, user_id: int):
        """
        Send the paginator for ball selection to the user.
        If the user does not select a ball within the timeout, a random ball is chosen and used.
        """
        if user_id in self.user_balls:
            return  # Ball selection menu already sent
    
        player = await Player.get(discord_id=user_id)
        self.user_balls[user_id] = await BallInstance.filter(player=player).prefetch_related("ball")
    
        if not self.user_balls[user_id]:
            user = await self.bot.fetch_user(user_id)
            return await user.send("You have no balls to select.")
    
        user = await self.bot.fetch_user(user_id)
        balls = list(self.user_balls[user_id])  # Convert QuerySet to a list of BallInstance objects
        paginator = InventoryPaginator(self, user_id, balls)  # Pass the list of balls
        start = paginator.current_page * paginator.page_size
        end = start + paginator.page_size
        current_balls = balls[start:end]
        description = "\n".join(
            f"{ball.description(short=True, include_emoji=True, bot=self.bot)}"
            for ball in current_balls
        )
        embed = discord.Embed(
            title="Your Inventory",
            description=description or "No balls available.",
            color=discord.Color.blue(),
        )
    
        try:
            # Send the ball selection menu to the user
            await user.send("Select a ball to use in the boss battle:", embed=embed, view=paginator)
    
            # Wait for the user to select a ball within the timeout period
            await asyncio.sleep(60)  # Timeout period (60 seconds)
    
            # If the user has not selected a ball, choose one randomly and use it
            if user_id not in self.user_balls or not isinstance(self.user_balls[user_id], BallInstance):
                random_ball = random.choice(balls)
                self.user_balls[user_id] = random_ball
                self.ball_health[user_id] = random_ball.health  # Store the health of the ball
                await user.send(
                    f"You did not select a ball in time. A random ball has been chosen for you: "
                    f"{random_ball.description(short=True, include_emoji=True, bot=self.bot)}"
                )
                # Use the randomly selected ball
                await self.select_ball_from_random(user_id, random_ball)
        except Exception as e:
            log.warning(f"Failed to send ball selection to user {user_id}: {e}")
            # Randomly select a ball for the user if an error occurs
            if balls:
                random_ball = random.choice(balls)
                self.user_balls[user_id] = random_ball
                self.ball_health[user_id] = random_ball.health  # Store the health of the ball
                log.info(f"Randomly selected ball {random_ball.ball.country} for user {user_id}")
                # Use the randomly selected ball
                await self.select_ball_from_random(user_id, random_ball)
            else:
                log.warning(f"User {user_id} has no balls to select.")

    async def send_prejoin_ball_selection(self, user_id: int):
        """Send ball selection during the join phase (pre-round).

        This does not enforce a timeout or random fallback; it simply lets users store a
        preselection that will be auto-applied when round 1 starts.
        """
        if user_id not in self.users:
            return
        try:
            player = await Player.get(discord_id=user_id)
            balls_qs = await BallInstance.filter(player=player).prefetch_related("ball")
            balls_list = list(balls_qs)
            if not balls_list:
                user = await self.bot.fetch_user(user_id)
                await user.send("You have no balls to select.")
                return
            user = await self.bot.fetch_user(user_id)
            paginator = InventoryPaginator(self, user_id, balls_list)
            start = paginator.current_page * paginator.page_size
            end = start + paginator.page_size
            current_balls = balls_list[start:end]
            description = "\n".join(
                f"{ball.description(short=True, include_emoji=True, bot=self.bot)}"
                for ball in current_balls
            )
            embed = discord.Embed(
                title="Pre-select a ball for round 1",
                description=(description or "No balls available."),
                color=discord.Color.blurple(),
            )
            await user.send(
                "You can pre-select a ball now. You'll be able to change it once the round starts if needed.",
                embed=embed,
                view=paginator,
            )
        except Exception:
            log.warning("Failed pre-join selection DM for user %s", user_id, exc_info=True)
    
    async def select_ball_from_random(self, user_id: int, ball: BallInstance):
        """
        Handle the logic for using a randomly selected ball.
        """
        if user_id not in self.users:
            return  # User is not part of the boss battle
    
        # Check if the ball is already in use or invalid
        if ball in self.balls:
            log.warning(f"Randomly selected ball {ball.ball.country} is already in use.")
            return
    
        # Add the ball to the round
        self.balls.append(ball)
        self.usersinround.append([user_id, self.round])
        self.user_balls[user_id] = ball
        self.ball_health[user_id] = ball.health  # Store the health of the ball
    
        # Adjust stats if necessary
        ballattack = min(max(ball.attack, 0), 14000)  # Clamp attack between 0 and 14000
        ballhealth = min(max(ball.health, 0), 14000)  # Clamp health between 0 and 14000
    
        # Apply bonuses for special balls
        if "✨" in ball.description(short=True, include_emoji=True, bot=self.bot):
            ballattack += 1000
            ballhealth += 1000
    
        # Notify the boss channel
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        if isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
            await boss_channel.send(
                f"<@{user_id}> did not select a ball in time. A random ball has been chosen: "
                f"{ball.description(short=True, include_emoji=True, bot=self.bot)} "
                f"{ballattack} ATK {ballhealth} HP."
            )
        
        # Check if all players have picked a ball
        if len(self.usersinround) == len(self.users):
            await self._end_round(None)  # Pass None since interaction is not required

    async def select_ball(self, interaction: discord.Interaction, ball: BallInstance):
        """
        Handle ball selection from the dropdown menu.
        """
        if [int(interaction.user.id), self.round] in self.usersinround:
            return await interaction.response.send_message(
                f"You have already selected an {settings.collectible_name} for this round", ephemeral=True
            )
        if not self.boss_enabled:
            return await interaction.response.send_message("Boss is disabled", ephemeral=True)
        # Allow pre-selection during join phase (round 0, not picking yet)
        if not self.picking and self.round == 0:
            # Store the selection without adding to the current round yet
            if interaction.user.id not in self.users:
                return await interaction.response.send_message(
                    "You haven’t joined the boss battle yet.", ephemeral=True
                )
            self.preselected[int(interaction.user.id)] = ball
            await interaction.response.send_message(
                f"Pre-selected {ball.description(short=True, include_emoji=True, bot=self.bot)} for round 1.",
                ephemeral=True,
            )
            return
        if not self.picking:
            return await interaction.response.send_message(
                f"It is not yet time to select an {settings.collectible_name}", ephemeral=True
            )
        if interaction.user.id not in self.users:
            return await interaction.response.send_message(
                "You have not Joined the Boss Battle, or you have died!", ephemeral=True
            )
        if not ball.is_tradeable:
            await interaction.response.send_message(
                f"You cannot use this {settings.collectible_name}.", ephemeral=True
            )
            return
        if ball in self.balls:
            return await interaction.response.send_message(
                f"You cannot select the same {settings.collectible_name} twice", ephemeral=True
            )
        if ball == None:
            return
        # already covered by `if ball in self.balls` above and usersinround guard
        if False:
            return await interaction.response.send_message(
                f"You have already selected this {settings.collectible_name} in a previous round", ephemeral=True
            )
        self.balls.append(ball)
        self.usersinround.append([int(interaction.user.id), self.round])
        self.user_balls[interaction.user.id] = ball
        self.ball_health[interaction.user.id] = ball.health  # Store the health of the ball
        if ball.attack > 14000:  # maximum and minimum atk and hp stats
            ballattack = 14000
        elif ball.attack < 0:
            ballattack = 0
        else:
            ballattack = ball.attack
        if ball.health > 14000:
            ballhealth = 14000
        elif ball.health < 0:
            ballhealth = 0
        else:
            ballhealth = ball.health
        messageforuser = f"{ball.description(short=True, include_emoji=True, bot=self.bot)} has been selected for this round, with {ballattack} ATK and {ballhealth} HP"
        if "✨" in messageforuser:
            messageforuser = f"{ball.description(short=True, include_emoji=True, bot=self.bot)} has been selected for this round, with {ballattack}+1000 ATK and {ballhealth}+1000 HP"
            ballhealth += 1000
            ballattack += 1000
        else:
            pass
    
        await interaction.response.send_message(
            messageforuser, ephemeral=True
        )
    
        # Check if all players have picked a ball
        if len(self.usersinround) == len(self.users):
            await self._end_round(interaction)

    async def _attack_round(self, interaction: discord.Interaction, attack_amount: int | None = None):
        """
        Start a round where the Boss Attacks
        """
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        if not isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
            return await interaction.response.send_message("Boss is disabled", ephemeral=True)
        self.bossattack = random.randint(50, 1000)
        ch = interaction.channel
        if not self.boss_enabled:
            if isinstance(ch, (discord.TextChannel, discord.Thread)):
                return await ch.send("Boss is disabled")
            return
        if len(self.users) == 0:
            if isinstance(ch, (discord.TextChannel, discord.Thread)):
                return await ch.send("There are not enough users to start the round")
            return
        if self.bossHP <= 0:
            if isinstance(ch, (discord.TextChannel, discord.Thread)):
                return await ch.send("The Boss is dead")
            return
        self.round += 1

        def generate_random_name():
            source = string.ascii_uppercase + string.ascii_lowercase + string.ascii_letters
            return "".join(random.choices(source, k=15))
        
        if self.bossball and getattr(self.bossball, "wild_card", None):
            media_base = Path("./admin_panel/media")
            wild_path = media_base / self.bossball.wild_card.lstrip("/")
            extension = (self.bossball.wild_card.split(".")[-1] if "." in self.bossball.wild_card else "png")
            file_name = f"nt_{generate_random_name()}.{extension}"
            if wild_path.exists():
                await boss_channel.send(
                    (f"Round {self.round}\n# {self.bossball.country} is preparing to attack!"), file=discord.File(str(wild_path), filename=file_name)
                )
            else:
                await boss_channel.send(f"Round {self.round}\n# {self.bossball.country} is preparing to attack!")
        else:
            await boss_channel.send(f"Round {self.round}\nThe boss is preparing to attack!")
        self.picking = True
        self.attack = True
        self.bossattack = random.randint(50, 1000)  # Set a random attack value between 1000 and 2000

        # Auto-apply preselected choices, and send selection to remaining users
        applied = 0
        for user_id in list(self.users):
            if user_id in self.preselected:
                sel = self.preselected.pop(user_id)
                if sel not in self.balls:
                    self.balls.append(sel)
                if [user_id, self.round] not in self.usersinround:
                    self.usersinround.append([user_id, self.round])
                self.user_balls[user_id] = sel
                self.ball_health[user_id] = sel.health
                applied += 1
            else:
                await self.send_ball_selection(user_id)

    async def _defend_round(self, interaction: discord.Interaction):
        """
        Start a round where the Boss Defends
        """
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        ch = interaction.channel
        if not self.boss_enabled:
            if isinstance(ch, (discord.TextChannel, discord.Thread)):
                return await ch.send("Boss is disabled")
            return
        if len(self.users) == 0:
            if isinstance(ch, (discord.TextChannel, discord.Thread)):
                return await ch.send("There are not enough users to start the round")
            return
        if self.bossHP <= 0:
            if isinstance(ch, (discord.TextChannel, discord.Thread)):
                return await ch.send("The Boss is dead")
            return
        self.round += 1

        def generate_random_name():
            source = string.ascii_uppercase + string.ascii_lowercase + string.ascii_letters
            return "".join(random.choices(source, k=15))
        if self.bossball and getattr(self.bossball, "wild_card", None):
            media_base = Path("./admin_panel/media")
            wild_path = media_base / self.bossball.wild_card.lstrip("/")
            extension = (self.bossball.wild_card.split(".")[-1] if "." in self.bossball.wild_card else "png")
            file_name = f"nt_{generate_random_name()}.{extension}"
            if isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
                if wild_path.exists():
                    await boss_channel.send(
                        (f"Round {self.round}\n# {self.bossball.country} is preparing to defend!"), file=discord.File(str(wild_path), filename=file_name)
                    )
                else:
                    await boss_channel.send(f"Round {self.round}\n# {self.bossball.country} is preparing to defend!")
        else:
            if isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
                await boss_channel.send(f"Round {self.round}\nThe boss is preparing to defend!")
        if not self.picked:
            if isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
                await interaction.channel.send(f"Use the dropdown menu to select your attacking {settings.collectible_name}.\nYour selected {settings.collectible_name}'s ATK will be used to attack.")
            self.picked = True
        self.picking = True
        self.attack = False

        # Auto-apply preselected choices, and send selection to remaining users
        applied = 0
        for user_id in list(self.users):
            if user_id in self.preselected:
                sel = self.preselected.pop(user_id)
                if sel not in self.balls:
                    self.balls.append(sel)
                if [user_id, self.round] not in self.usersinround:
                    self.usersinround.append([user_id, self.round])
                self.user_balls[user_id] = sel
                self.ball_health[user_id] = sel.health
                applied += 1
            else:
                await self.send_ball_selection(user_id)

    async def _end_round(self, interaction: discord.Interaction | None):
        """
        End the current round
        """
        if not self.boss_enabled:
            if interaction and isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
                return await interaction.channel.send("Boss is disabled")
            return

        if not self.picking:
            if interaction and isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
                return await interaction.channel.send(
                    f"There are no ongoing rounds, use `/boss attack` or `/boss defend` to start one"
                )
            return

        self.picking = False
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        if not isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
            return
        self.currentvalue = ""  # Reset currentvalue at the start of the method
        self.final_blow_player_id = None
    
        if not self.attack:
            total_damage = 0  # Added to calculate total damage
            for user in self.users:
                ball = self.user_balls.get(user)
                if ball:
                    damage = random.randint(10, ball.attack)
                    total_damage += damage
                    self.bossHP -= damage
                    self.currentvalue += (f"<@{user}>'s {ball.description(short=True, include_emoji=True, bot=self.bot)} dealt {damage} damage!\n")
                    if self.bossHP <= 0:
                        self.final_blow_player_id = user  # Store the ID of the player who landed the final blow
                        break
            if int(self.bossHP) <= 0:
                await boss_channel.send(
                    f"{self.currentvalue}There is 0 HP remaining on the boss, the boss has been defeated!"
                )
                await self._conclude(interaction)
            else:
                end_message = await boss_channel.send(f"{self.currentvalue}There is {self.bossHP} HP remaining on the boss")
                thread = await end_message.create_thread(
                    name=f"Round {self.round}",
                    auto_archive_duration=60,
                )
                await thread.send(f"Round {self.round}")
                try:
                    self.round_threads.append(thread.id)
                except Exception:
                    pass
        else:
            snapshotusers = self.users.copy()
            for user in snapshotusers:
                ball = self.user_balls.get(user)
                if ball:
                    if self.bossattack >= self.ball_health[user]:  # Use the stored health of the ball
                        self.users.remove(user)
                        self.currentvalue += (f"<@{user}>'s {ball.description(short=True, include_emoji=True, bot=self.bot)} had {self.ball_health[user]} HP and ***died!***\n")
                    else:
                        self.ball_health[user] -= self.bossattack  # Update the stored health of the ball
                        self.currentvalue += (f"<@{user}>'s {ball.description(short=True, include_emoji=True, bot=self.bot)} had {self.ball_health[user]} HP and ***survived!***\n")
                else:
                    self.currentvalue += (f"<@{user}> has not picked on time and ***died!***\n")
                    self.users.remove(user)
            if len(self.users) == 0:
                end_message = await boss_channel.send(f"The boss has dealt {self.bossattack} damage!\n{self.currentvalue}The boss has won!")
                thread = await end_message.create_thread(
                    name=f"Round {self.round}",
                    auto_archive_duration=60,
                )
                await thread.send(f"Round {self.round}")
                await self._conclude(interaction)
                try:
                    self.round_threads.append(thread.id)
                except Exception:
                    pass
            else:
                end_message = await boss_channel.send(f"The boss has dealt {self.bossattack} damage!\n{self.currentvalue}")
                thread = await end_message.create_thread(
                    name=f"Round {self.round}",
                    auto_archive_duration=60,
                )
                await thread.send(f"Round {self.round}")
                try:
                    self.round_threads.append(thread.id)
                except Exception:
                    pass
        self.currentvalue = ""  # Reset currentvalue after sending the message
        if self.boss_enabled:
            # Start next round using stored channel context
            await self.start_round(interaction)

    @bossadmin.command(name="start_attack")
    @app_commands.checks.has_any_role(*settings.root_role_ids, *settings.admin_role_ids)
    async def start_attack(self, interaction: discord.Interaction):
        """
        Manually start an attack round
        """
        if not self.boss_enabled:
            return await interaction.response.send_message("Boss is disabled", ephemeral=True)
        if self.picking:
            return await interaction.response.send_message("There is already an ongoing round", ephemeral=True)
        await self._attack_round(interaction)

    @bossadmin.command(name="start_defend")
    @app_commands.checks.has_any_role(*settings.root_role_ids, *settings.admin_role_ids)
    async def start_defend(self, interaction: discord.Interaction):
        """
        Manually start a defend round
        """
        if not self.boss_enabled:
            return await interaction.response.send_message("Boss is disabled", ephemeral=True)
        if self.picking:
            return await interaction.response.send_message("There is already an ongoing round", ephemeral=True)
        await self._defend_round(interaction)

    @bossadmin.command(name="end_round")
    @app_commands.checks.has_any_role(*settings.root_role_ids, *settings.admin_role_ids)
    async def end_round_command(self, interaction: discord.Interaction):
        """
        End the current round
        """
        await self._end_round(interaction)

    @bossadmin.command(name="stats")
    @app_commands.checks.has_any_role(*settings.root_role_ids, *settings.admin_role_ids)
    async def stats(self, interaction: discord.Interaction):
        """
        See current stats of the boss
        """
        with open("stats.txt", "w") as file:
            file.write(f"Boss:{self.bossball}\nCurrentValue:{self.currentvalue}\nUsers:{self.users}\n\nUsersDamage:{self.usersdamage}\n\nBalls:{self.balls}\n\nUsersInRound:{self.usersinround}")
        with open("stats.txt", "rb") as file:
            return await interaction.response.send_message(file=discord.File(file, "stats.txt"), ephemeral=True)
        
    async def _conclude(self, interaction: discord.Interaction | None, do_not_reward: bool | None = False):
        """
        Finish the boss, conclude the Winner
        """
        self.picking = False
        self.boss_enabled = False
        # Resolve boss channel from stored channel id, fall back to interaction channel if possible
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        if not isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
            ch = interaction.channel if interaction else None
            boss_channel = ch if isinstance(ch, (discord.TextChannel, discord.Thread)) else None
        # Check if the boss has been defeated
        if self.bossHP > 0:
            # Clean up any created round threads before exiting
            await self._cleanup_round_threads()
            self.reset_boss_state()
            if boss_channel:
                return await boss_channel.send("The boss has not been defeated. No rewards will be given.")
            return

        test = self.usersdamage
        test2 = []
        total = ("")
        totalnum = []
        bosswinner = self.final_blow_player_id if self.final_blow_player_id else 0
        highest = 0
        if bosswinner == 0:
            # Clean up any created round threads before exiting
            await self._cleanup_round_threads()
            self.reset_boss_state()
            if boss_channel:
                return await boss_channel.send(f"BOSS HAS CONCLUDED\nThe boss has won the Boss Battle!")
            return
        if not do_not_reward:
            player, created = await Player.get_or_create(discord_id=bosswinner)
            log.debug("Specials dictionary contents: %s", specials)
            special = next((x for x in specials.values() if x.name == "Boss"), None)
            if special is None:
                self.reset_boss_state()
                if boss_channel:
                    return await boss_channel.send("Error: 'Boss' special not found.")
                return
            atk_bonus = random.randint(-settings.max_attack_bonus, settings.max_attack_bonus)
            hp_bonus = random.randint(-settings.max_health_bonus, settings.max_health_bonus)
            instance = await BallInstance.create(
                ball=self.bossball,
                player=player,
                special=special,
                attack_bonus=atk_bonus,
                health_bonus=hp_bonus,
            )
            if boss_channel:
                bb_country = getattr(self.bossball, "country", "Unknown")
                await boss_channel.send(
                    f"BOSS HAS CONCLUDED.\n{total}\n<@{bosswinner}> has won the Boss Battle!\n\n"
                    f"`{bb_country}` {settings.collectible_name} was successfully given to *<@{bosswinner}>*.\n"
                    f"ATK:`{instance.attack_bonus:+d}%` • Special: `Boss`\n"
                    f"HP:`{instance.health_bonus:+d}%` • Shiny: `None`"
                )
            await log_action(
                f"`BOSS REWARDS` gave {settings.collectible_name} {getattr(self.bossball, 'country', 'Unknown')} to *<@{bosswinner}>*"
                f"Special=Boss ATK={instance.attack_bonus:+d}% "
                f"HP={instance.health_bonus:+d}% shiny=None",
                self.bot,
            )
        else:
            if boss_channel:
                await boss_channel.send(f"BOSS HAS CONCLUDED.\n{total}\n<@{bosswinner}> has won the Boss Battle!\n\n")
        # Clean up any created round threads now that the boss has concluded
        await self._cleanup_round_threads()
        self.reset_boss_state()

    @bossadmin.command(name="conclude")
    @app_commands.checks.has_any_role(*settings.root_role_ids, *settings.admin_role_ids)
    async def conclude(self, interaction: discord.Interaction, do_not_reward: bool | None = False):
        """
        Finish the boss, conclude the Winner
        """
        self.picking = False
        self.boss_enabled = False
        boss_channel = self.bot.get_channel(self.boss_channel_id) if self.boss_channel_id else None
        if not isinstance(boss_channel, (discord.TextChannel, discord.Thread)):
            ch = interaction.channel
            boss_channel = ch if isinstance(ch, (discord.TextChannel, discord.Thread)) else None
        # Check if the boss has been defeated
        if self.bossHP > 0:
            # Clean up any created round threads before exiting
            await self._cleanup_round_threads()
            self.reset_boss_state()
            if boss_channel:
                return await boss_channel.send("The boss has not been defeated. No rewards will be given.")
            return

        
        test = self.usersdamage
        test2 = []
        total = ("")
        totalnum = []
        for i in range(len(test)):
            if test[i][0] not in test2 and test[i][0] in self.users:
                temp = 0
                tempvalue = test[i][0]
                test2.append(tempvalue)
                for j in range(len(test)):
                    if test[j][0] == tempvalue:
                        temp += test[j][1]
                total += ("<@" + str(tempvalue) + "> has dealt a total of " + str(temp) + " damage!\n")
                totalnum.append([tempvalue, temp])
        bosswinner = 0
        highest = 0
        for k in range(len(totalnum)):
            if totalnum[k][1] > highest:
                highest = totalnum[k][1]
                bosswinner = totalnum[k][0]
        if bosswinner == 0:
            # Clean up any created round threads before exiting
            await self._cleanup_round_threads()
            self.reset_boss_state()
            if boss_channel:
                return await boss_channel.send(f"BOSS HAS CONCLUDED\nThe boss has won the Boss Battle!")
            return
        if not do_not_reward:
            await interaction.response.defer(thinking=True)
            player, created = await Player.get_or_create(discord_id=bosswinner)
            log.debug("Specials dictionary contents: %s", specials)
            special = next((x for x in specials.values() if x.name == "Boss"), None)
            if special is None:
                self.reset_boss_state()
                if boss_channel:
                    return await boss_channel.send("Error: 'Boss' special not found.")
                return
            atk_bonus = random.randint(-settings.max_attack_bonus, settings.max_attack_bonus)
            hp_bonus = random.randint(-settings.max_health_bonus, settings.max_health_bonus)
            instance = await BallInstance.create(
                ball=self.bossball,
                player=player,
                special=special,
                attack_bonus=atk_bonus,
                health_bonus=hp_bonus,
            )
            if boss_channel:
                bb_country = getattr(self.bossball, "country", "Unknown")
                await boss_channel.send(
                    f"BOSS HAS CONCLUDED.\n{total}\n<@{bosswinner}> has won the Boss Battle!\n\n"
                    f"`{bb_country}` {settings.collectible_name} was successfully given to *<@{bosswinner}>*.\n"
                    f"ATK:`{instance.attack_bonus:+d}%` • Special: `Boss`\n"
                    f"HP:`{instance.health_bonus:+d}%` • Shiny: `None`"
                )
            await log_action(
                f"`BOSS REWARDS` gave {settings.collectible_name} {getattr(self.bossball, 'country', 'Unknown')} to *<@{bosswinner}>*"
                f"Special=Boss ATK={instance.attack_bonus:+d}% "
                f"HP={instance.health_bonus:+d}% shiny=None",
                self.bot,
            )
        else:
            if boss_channel:
                await boss_channel.send(f"BOSS HAS CONCLUDED.\n{total}\n<@{bosswinner}> has won the Boss Battle!\n\n")
        # Clean up any created round threads now that the boss has concluded
        await self._cleanup_round_threads()
        self.reset_boss_state()

    def reset_boss_state(self):
        """
        Reset the state of the boss battle.
        """
        self.boss_enabled = False
        self.balls = []
        self.users = []
        self.usersdamage = []
        self.usersinround = []
        self.currentvalue = ("")
        self.bossHP = 40000
        self.picking = False
        self.round = 0
        self.attack = False
        self.bossattack = 0
        self.bossball = None
        self.bosswild = None
        self.user_balls = {}
        self.boss_channel_id = None
        self.ball_health = {}
        self.picked = False
        self.round_threads = []
        # Remove persisted file since encounter is over
        try:
            if os.path.exists(self.STATE_FILE):
                os.remove(self.STATE_FILE)
                log.debug("Boss state file removed on reset")
        except Exception:
            log.warning("Failed to remove boss state file on reset", exc_info=True)

    @bossadmin.command(name="cancel")
    @app_commands.checks.has_any_role(*settings.root_role_ids, *settings.admin_role_ids)
    async def cancel(self, interaction: discord.Interaction):
        """Cancel the current boss battle without issuing rewards."""
        if not self.boss_enabled:
            return await interaction.response.send_message("No active boss battle to cancel.", ephemeral=True)
        log.info("Boss battle cancelled by %s (%s) at round %s", interaction.user, interaction.user.id, self.round)
        # Clean up any created round threads, then reset state
        await self._cleanup_round_threads()
        self.reset_boss_state()
        await interaction.response.send_message("Boss battle cancelled.", ephemeral=True)
        ch = interaction.channel
        if isinstance(ch, (discord.TextChannel, discord.Thread)):
            await ch.send("The boss battle has been cancelled by an administrator.")

    async def _cleanup_round_threads(self):
        """Delete any round threads that were created during the boss battle."""
        if not getattr(self, "round_threads", None):
            return
        to_clear = list(self.round_threads)
        for thread_id in to_clear:
            thread = None
            try:
                ch = self.bot.get_channel(thread_id)
                thread = ch if isinstance(ch, discord.Thread) else None
                if thread is None:
                    fetched = await self.bot.fetch_channel(thread_id)
                    thread = fetched if isinstance(fetched, discord.Thread) else None
            except Exception:
                thread = None
            if thread is None:
                continue
            try:
                await thread.delete(reason="Boss round thread cleanup: battle concluded/cancelled")
            except Exception:
                # Best-effort; ignore failures (permissions, already deleted, etc.)
                pass
        # Clear tracked IDs after attempting deletion
        self.round_threads.clear()