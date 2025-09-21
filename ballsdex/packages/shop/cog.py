import discord, asyncio, random
from discord import app_commands
from discord.ext import commands

from ballsdex.core.models import (
    Ball,
    BallInstance,
    Player,
    Special,
    PrivacyPolicy,
    balls,
)
from ballsdex.settings import settings
from ballsdex.core.utils.transformers import BallEnabledTransform
from tortoise.exceptions import DoesNotExist
from ballsdex.packages.balls.cog import inventory_privacy
from ballsdex.core.models import PrivacyPolicy

class Shop(commands.GroupCog, group_name="shop"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot  # Store the bot instance
        super().__init__()

    # Box configuration with tier inclusion/exclusion rules.
    # Tiers are computed dynamically every purchase by sorting enabled spawnable balls
    # by ascending rarity (lower rarity value = rarer = lower tier number).
    BOX_RULES: dict[int, dict] = {
        1: {"qty": 3, "exclude_tiers": range(1, 20)},  # Basic Box I excludes rarest 19 tiers
        2: {"qty": 5, "exclude_tiers": range(1, 20)},  # Basic Box II
        3: {"qty": 7, "exclude_tiers": range(1, 20)},  # Basic Box III
        4: {"qty": 5, "exclude_tiers": range(1, 13)},  # Deluxe Box excludes T1-T12
        5: {"qty": 7, "exclude_tiers": range(1, 13)},  # Premium Box
        6: {"qty":10, "exclude_tiers": range(1, 13)},  # Big Box
        8: {"qty": 1, "include_tiers": range(1, 14)},  # Master Box only T1-T13
        9: {"qty": 1, "include_tiers": range(1, 8)},   # Pro Box only T1-T7
    }

    @staticmethod
    def _compute_tiers() -> dict[int, int]:
        """Return mapping ball_id -> tier index (1-based) determined by rarity ordering.

        Balls with rarity <=0 (unspawnable) are ignored. Enabled filter handled upstream.
        """
        ordered = sorted(
            [b for b in balls.values() if b.enabled and b.rarity > 0],
            key=lambda b: b.rarity,
        )
        return {b.pk: idx + 1 for idx, b in enumerate(ordered)}

    @app_commands.command(description="Show your (or another user's) coin balance")
    async def balance(self, interaction: discord.Interaction, user: discord.User | None = None):
        target = user or interaction.user
        player, _ = await Player.get_or_create(discord_id=target.id)
        await interaction.response.send_message(
            f"{target.mention} has **{player.coins:,}** coins.", ephemeral=True
        )

    @app_commands.command()
    async def view(self, interaction: discord.Interaction):
        '''
        View the shop.
        '''
        # Price & logic configuration
        PRICE_MAP: dict[int, int] = {
            1: 500,   # Basic Box I
            2: 750,   # Basic Box II
            3: 1000,  # Basic Box III
            4: 750,   # Deluxe Box
            5: 1250,  # Premium Box
            6: 1500,  # Big Box
            7: 1000,  # Coin Pack
            8: 5000,  # Master Box
            9: 7500,  # Pro Box
        }

        class BuyModal(discord.ui.Modal, title="Buy Item"):
            item_id = discord.ui.TextInput(
                label="Enter the item ID you want to buy:",
                placeholder="e.g., 1",
                required=True,
            )

            def __init__(self, player):
                super().__init__()
                self.player = player

            async def on_submit(self, interaction: discord.Interaction):
                # Validate numeric
                try:
                    choice = int(str(self.item_id.value).strip())
                except ValueError:
                    await interaction.response.send_message("Invalid item ID.", ephemeral=True)
                    return
                if choice not in PRICE_MAP:
                    await interaction.response.send_message("Unknown item ID.", ephemeral=True)
                    return
                price = PRICE_MAP[choice]
                await self.player.refresh_from_db(fields=["coins"])
                if self.player.coins < price:
                    await interaction.response.send_message(
                        f"You need **{price:,}** coins but only have **{self.player.coins:,}**.",
                        ephemeral=True,
                    )
                    return

                # Deduct coins
                await self.player.adjust_coins(-price)

                # Provide reward stub
                reward_msg = ""
                if choice in {1,2,3,4,5,6,8,9}:
                    # Tier-aware pool selection
                    rules = Shop.BOX_RULES.get(choice, {})
                    qty = rules.get("qty", 1)
                    tiers = Shop._compute_tiers()
                    include_tiers: range | None = rules.get("include_tiers")
                    exclude_tiers: range | None = rules.get("exclude_tiers")
                    # Build eligible list first
                    eligible = []
                    for b_id, b in balls.items():
                        if not b.enabled or b.rarity <= 0:
                            continue
                        tier = tiers.get(b_id)
                        if tier is None:
                            continue
                        if include_tiers and tier not in include_tiers:
                            continue
                        if exclude_tiers and tier in exclude_tiers:
                            continue
                        eligible.append(b_id)
                    if not eligible:
                        reward_msg = "(No eligible countryballs for this box configuration.)"
                    else:
                        gained = []
                        for _ in range(qty):
                            ball_id = random.choice(eligible)
                            ball_model = balls[ball_id]
                            # Randomize bonuses within configured bounds; ensure not both zero
                            # Symmetric ranges like boss rewards
                            atk_bonus = random.randint(-settings.max_attack_bonus, settings.max_attack_bonus)
                            hp_bonus = random.randint(-settings.max_health_bonus, settings.max_health_bonus)
                            await BallInstance.create(
                                ball=ball_model,
                                player=self.player,
                                attack_bonus=atk_bonus,
                                health_bonus=hp_bonus,
                            )
                            gained.append(f"{ball_model.country} ({atk_bonus:+d}%/{hp_bonus:+d}%)")
                        reward_msg = f"You received: {', '.join(gained)}"
                elif choice == 7:
                    # Coin Pack: random coins 100-2000 (refund style)
                    gain = random.randint(100, 2000)
                    await self.player.adjust_coins(gain)
                    reward_msg = f"Your Coin Pack contained **{gain:,}** coins!"
                else:
                    reward_msg = "Purchase complete."

                await interaction.response.send_message(
                    f"Purchase successful! Remaining balance: **{self.player.coins:,}**. {reward_msg}",
                    ephemeral=True,
                )

        class BuyButton(discord.ui.View):
            def __init__(self, player):
                super().__init__()
                self.player = player

            @discord.ui.button(label="Buy", style=discord.ButtonStyle.green)
            async def buy_button(self, interaction: discord.Interaction, button: discord.ui.Button):
                await interaction.response.send_modal(BuyModal(self.player))

        player, _ = await Player.get_or_create(discord_id=interaction.user.id)

        embed = discord.Embed(
            title="Shop",
            description=(
                "Spend your coins on boxes or packs. Use /shop balance to check funds.\n"
                "Note: Drop pools are simplified placeholders."
            ),
            color=discord.Color.gold()
        )
        embed.add_field(name="[1] Basic Box I", value="3 random balls, all rarities excluding T1-T19 \nPrice: **500** Coins", inline=False)
        embed.add_field(name="[2] Basic Box II", value="5 random balls, all rarities excluding T1-T19 \nPrice: **750** Coins", inline=False)
        embed.add_field(name="[3] Basic Box III", value="7 random balls, all rarities excluding T1-T19 \nPrice: **1000** Coins", inline=False)
        embed.add_field(name="[4] Deluxe Box", value="5 random balls, all rarities excluding T1-T12\nPrice: **750** Coins", inline=False)
        embed.add_field(name="[5] Premium Box", value="7 random balls, all rarities excluding T1-T12\nPrice: **1250** Coins", inline=False)
        embed.add_field(name="[6] Big Box", value="10 random balls, all rarities excluding T1-T12\nPrice: **1500** Coins", inline=False)
        embed.add_field(name="[7] Coin Pack", value="Gives 100-2000 coins\nPrice: **1000** Coins", inline=False)
        embed.add_field(name="[8] Master Box", value="1 random ball from T1-T13\nPrice: **5000** Coins", inline=False)
        embed.add_field(name="[9] Pro Box", value="1 random ball from T1-T7\nPrice: **7500** Coins", inline=False)

        embed.add_field(name="[#] Item Name", value="Description\nPrice: **X** Coins", inline=False)
        await interaction.response.send_message(embed=embed, view=BuyButton(player), ephemeral=False)