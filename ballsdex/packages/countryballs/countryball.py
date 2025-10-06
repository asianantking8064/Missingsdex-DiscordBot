import logging
import random
import string
from datetime import datetime
from pathlib import Path

import discord

from ballsdex.core.models import Ball, Special, balls
from ballsdex.packages.countryballs.components import CatchView
from ballsdex.settings import settings

log = logging.getLogger("ballsdex.packages.countryballs")


class CountryBall:
    def __init__(self, model: Ball):
        self.name = model.country
        self.model = model
        self.algo: str | None = None
        self.message: discord.Message = discord.utils.MISSING
        self.caught = False
        self.time = datetime.now()
        self.special: Special | None = None
        self.atk_bonus: int | None = None
        self.hp_bonus: int | None = None

    @classmethod
    async def get_random(cls):
        countryballs = list(filter(lambda m: m.enabled, balls.values()))
        if not countryballs:
            raise RuntimeError("No ball to spawn")
        rarities = [x.rarity for x in countryballs]
        cb = random.choices(population=countryballs, weights=rarities, k=1)[0]
        return cls(cb)

    async def spawn(self, channel: discord.TextChannel) -> bool:
        """
        Spawn a countryball in a channel.

        Parameters
        ----------
        channel: discord.TextChannel
            The channel where to spawn the countryball. Must have permission to send messages
            and upload files as a bot (not through interactions).

        Returns
        -------
        bool
            `True` if the operation succeeded, otherwise `False`. An error will be displayed
            in the logs if that's the case.
        """

        def generate_random_name():
            source = string.ascii_uppercase + string.ascii_lowercase + string.ascii_letters
            return "".join(random.choices(source, k=15))

        wild = getattr(self.model, "wild_card", None)
        collection = getattr(self.model, "collection_card", None)
        media_base = Path("./admin_panel/media")
        wild_path = media_base / (wild.lstrip("/") if isinstance(wild, str) else "")
        coll_path = media_base / (collection.lstrip("/") if isinstance(collection, str) else "")

        try:
            permissions = channel.permissions_for(channel.guild.me)
            can_attach = permissions.attach_files and permissions.send_messages
            # Build the base message
            base_kwargs = {
                "content": f"A wild {settings.collectible_name} appeared!",
                "view": CatchView(self),
            }

            if can_attach and wild and wild_path.exists():
                extension = wild.split(".")[-1] if "." in wild else "png"
                file_name = f"nt_{generate_random_name()}.{extension}"
                self.message = await channel.send(
                    **base_kwargs,
                    file=discord.File(str(wild_path), filename=file_name),
                )
                return True
            elif can_attach and collection and coll_path.exists():
                # Fallback to collection card image if spawn image is missing
                extension = collection.split(".")[-1] if "." in collection else "png"
                file_name = f"nt_{generate_random_name()}.{extension}"
                self.message = await channel.send(
                    **base_kwargs,
                    file=discord.File(str(coll_path), filename=file_name),
                )
                log.warning(
                    "Spawn image missing for %s: %s; used collection_card instead: %s",
                    self.model.country,
                    wild_path,
                    coll_path,
                )
                return True
            else:
                # Fallback: send without file (either perms missing or media file absent)
                if can_attach:
                    if wild and not wild_path.exists():
                        log.warning("Spawn image missing for %s: %s", self.model.country, wild_path)
                    if collection and not coll_path.exists():
                        log.warning(
                            "Collection image missing for %s: %s",
                            self.model.country,
                            coll_path,
                        )
                if not permissions.send_messages:
                    log.error("Missing permission to send messages in channel %s.", channel)
                    return False
                self.message = await channel.send(**base_kwargs)
                return True
        except discord.Forbidden:
            log.error("Missing permission to spawn ball in channel %s.", channel)
        except discord.HTTPException:
            log.error("Failed to spawn ball", exc_info=True)
        return False
