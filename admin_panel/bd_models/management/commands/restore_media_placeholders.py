from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Tuple

from django.core.management.base import BaseCommand

from bd_models.models import Ball, Economy, Regime, Special

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # pragma: no cover - PIL should exist, but fallback just in case
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    ImageFont = None  # type: ignore


MEDIA_ROOT = Path("./media")


def ensure_placeholder(path: Path, size: Tuple[int, int] = (512, 512), text: str = "Missing") -> bool:
    """Create a simple placeholder image at path if it doesn't exist.

    Returns True if a file was created, False if it already existed or on error.
    """
    try:
        if path.exists():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        if Image is None:
            # As a last resort, create an empty file to satisfy the path
            path.touch(exist_ok=True)
            return True
        img = Image.new("RGBA", size, (32, 32, 32, 255))
        draw = ImageDraw.Draw(img)
        # Try to write a tiny label
        try:
            font = ImageFont.load_default()
        except Exception:
            font = None
        w, h = draw.textsize(text, font=font) if hasattr(draw, "textsize") else (0, 0)
        draw.text(((size[0] - w) / 2, (size[1] - h) / 2), text, fill=(220, 220, 220, 255), font=font)
        # Infer format from extension
        suffix = path.suffix.lower().lstrip(".") or "png"
        fmt = {
            "jpg": "JPEG",
            "jpeg": "JPEG",
            "png": "PNG",
            "webp": "WEBP",
        }.get(suffix, "PNG")
        img.save(path, fmt)
        img.close()
        return True
    except Exception:
        return False


class Command(BaseCommand):
    help = "Recreate missing media files as placeholders based on DB references (wild/collection/special/regime/economy)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only report missing files without creating placeholders.",
        )

    def handle(self, *args, **options):
        dry = bool(options.get("dry_run"))
        created = 0
        missing: list[str] = []

        def check_paths(paths: Iterable[str | None], label: str, size: Tuple[int, int]):
            nonlocal created
            for p in paths:
                if not p:
                    continue
                rel = p.lstrip("/")
                target = MEDIA_ROOT / rel
                if not target.exists():
                    missing.append(f"{label}: {rel}")
                    if not dry:
                        if ensure_placeholder(target, size=size, text=label):
                            created += 1

        # Balls: wild_card (spawn image) and collection_card
        check_paths(Ball.objects.values_list("wild_card", flat=True), "wild_card", (800, 450))
        check_paths(Ball.objects.values_list("collection_card", flat=True), "collection", (1428, 2000))

        # Specials background (optional), Regime background, Economy icon
        check_paths(Special.objects.values_list("background", flat=True), "special", (1428, 2000))
        check_paths(Regime.objects.values_list("background", flat=True), "regime", (1428, 2000))
        check_paths(Economy.objects.values_list("icon", flat=True), "economy", (512, 512))

        if missing:
            self.stdout.write(self.style.WARNING(f"Missing files: {len(missing)}"))
            for m in missing[:50]:
                self.stdout.write(" - " + m)
            if len(missing) > 50:
                self.stdout.write(f" ... and {len(missing) - 50} more")
        else:
            self.stdout.write(self.style.SUCCESS("No missing media files detected."))

        if not dry:
            self.stdout.write(self.style.SUCCESS(f"Placeholders created: {created}"))
        else:
            self.stdout.write("Dry-run mode: no files created.")
