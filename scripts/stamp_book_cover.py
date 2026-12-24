"""Stamp clean, commercial book-cover typography (Series, Title, Author) onto cover.jpg.

Always preserves the original clean artwork as `cover-raw.jpg` so re-runs never double-stamp.
"""
import shutil
import sys
import textwrap
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

SERIF_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"
SANS_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _load_font(path: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _draw_gradient(img: Image.Image, top_frac: float = 0.30, bot_frac: float = 0.28, max_alpha: int = 185) -> Image.Image:
    w, h = img.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    top_h = int(h * top_frac)
    for y in range(top_h):
        alpha = int(max_alpha * (1.0 - (y / max(1, top_h))) ** 1.35)
        draw.line([(0, y), (w, y)], fill=(8, 8, 12, alpha))
    bot_h = int(h * bot_frac)
    for i in range(bot_h):
        y = h - 1 - i
        alpha = int(max_alpha * (1.0 - (i / max(1, bot_h))) ** 1.35)
        draw.line([(0, y), (w, y)], fill=(8, 8, 12, alpha))
    return Image.alpha_composite(img.convert("RGBA"), overlay)


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    y: int,
    w: int,
    font: ImageFont.FreeTypeFont,
    fill=(255, 255, 255, 255),
    shadow=(0, 0, 0, 210),
    shadow_offset: int = 3,
) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = (w - tw) // 2
    draw.text((x + shadow_offset, y + shadow_offset), text, font=font, fill=shadow)
    draw.text((x, y), text, font=font, fill=fill)
    return th


def stamp_cover(cover_path: Path, title: str, author: str, series_line: str) -> None:
    raw_backup = cover_path.with_name("cover-raw" + cover_path.suffix)
    if not raw_backup.exists():
        shutil.copy2(cover_path, raw_backup)

    base = Image.open(raw_backup).convert("RGB")
    w, h = base.size
    canvas = _draw_gradient(base)
    draw = ImageDraw.Draw(canvas)

    # 1. Top Series Banner (tracked uppercase)
    series_font = _load_font(SANS_BOLD, max(18, int(w * 0.036)))
    series_txt = "  ".join(list(series_line.upper())) if len(series_line) <= 18 else series_line.upper()
    _draw_centered_text(
        draw,
        series_txt,
        y=int(h * 0.045),
        w=w,
        font=series_font,
        fill=(235, 215, 175, 245),
        shadow_offset=2,
    )

    # Subtle gold rule under series
    rule_y = int(h * 0.095)
    rule_w = int(w * 0.28)
    draw.line([((w - rule_w) // 2, rule_y), ((w + rule_w) // 2, rule_y)], fill=(235, 215, 175, 180), width=max(2, w // 350))

    # 2. Main Book Title (upper-middle, wrapped cleanly)
    title_size = max(36, int(w * 0.095))
    title_font = _load_font(SERIF_BOLD, title_size)
    max_chars = 14 if len(title) > 16 else 18
    lines = textwrap.wrap(title, width=max_chars)
    if len(lines) > 3:
        title_size = max(30, int(w * 0.078))
        title_font = _load_font(SERIF_BOLD, title_size)
        lines = textwrap.wrap(title, width=18)

    cur_y = int(h * 0.125)
    for ln in lines:
        th = _draw_centered_text(
            draw,
            ln,
            y=cur_y,
            w=w,
            font=title_font,
            fill=(255, 255, 255, 255),
            shadow_offset=max(3, w // 220),
        )
        cur_y += th + int(title_size * 0.24)

    # 3. Bottom Author Name
    author_font = _load_font(SANS_BOLD, max(24, int(w * 0.055)))
    author_txt = " ".join(list(author.upper())) if len(author) <= 16 else author.upper()
    _draw_centered_text(
        draw,
        author_txt,
        y=int(h * 0.895),
        w=w,
        font=author_font,
        fill=(248, 244, 236, 255),
        shadow_offset=max(2, w // 260),
    )

    canvas.convert("RGB").save(cover_path, format="JPEG", quality=94, optimize=True)
    print(f"Stamped cover: {cover_path} ({w}x{h}) -> '{series_line}' | '{title}' | '{author}'")


if __name__ == "__main__":
    if len(sys.argv) < 5:
        print("Usage: stamp_book_cover.py <cover_path> <title> <author> <series_line>")
        sys.exit(1)
    stamp_cover(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4])
