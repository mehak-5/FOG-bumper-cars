"""Brand watermark overlay renderer for social-media highlight reels."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

DEFAULT_BRAND_TEXT = "Presented by FOG Technologies"
DEFAULT_LOGO_PATH = Path(__file__).resolve().parent.parent.parent / "assets" / "fog_logo.png"
DEFAULT_MUSIC_PATH = Path(__file__).resolve().parent.parent.parent / "assets" / "reel_music.mp3"


def resolve_asset_path(
    asset_file: str | Path | None,
    default_path: Path | None = None,
) -> Path | None:
    """Resolve an explicit asset path or fall back to a bundled default asset."""
    if asset_file is not None:
        raw = str(asset_file).strip()
        if not raw:
            return None
        cand = Path(raw)
        if cand.is_file():
            return cand
        rel = Path(__file__).resolve().parent.parent.parent.parent / raw
        if rel.is_file():
            return rel
        from backend.app.config import resolve_app_root

        app_rel = resolve_app_root() / raw
        if app_rel.is_file():
            return app_rel
        return None
    return default_path if (default_path is not None and default_path.is_file()) else None


def resolve_logo_path(logo_file: str | Path | None) -> Path | None:
    """Resolve an explicit logo path or fall back to the bundled FOG logo."""
    return resolve_asset_path(logo_file, DEFAULT_LOGO_PATH)


def _load_bold_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = (
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "segoeuib.ttf",
        "arialbd.ttf",
        "DejaVuSans-Bold.ttf",
    )
    for name in candidates:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _rounded_logo(logo_path: Path, size: int) -> Image.Image:
    with Image.open(logo_path) as raw:
        img = raw.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    radius = max(6, size // 5)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def render_brand_overlay_png(
    out_path: Path,
    width: int,
    height: int,
    *,
    logo_path: Path | None = None,
    brand_text: str = DEFAULT_BRAND_TEXT,
) -> Path | None:
    """Render a full-frame transparent RGBA overlay with a full-width bottom brand bar."""
    text = (brand_text or "").strip()
    if logo_path is None and not text:
        return None

    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    min_dim = min(width, height)
    logo_size = max(40, int(min_dim * 0.068)) if logo_path is not None else 0
    font_size = max(20, int(min_dim * 0.034))
    font = _load_bold_font(font_size)

    pad_y = max(14, int(min_dim * 0.02))
    gap = max(16, int(min_dim * 0.022)) if (logo_path and text) else 0

    text_w = 0
    text_h = 0
    if text:
        bbox = draw.textbbox((0, 0), text, font=font)
        text_w = int(bbox[2] - bbox[0])
        text_h = int(bbox[3] - bbox[1])

    content_h = max(logo_size, text_h)
    bar_h = content_h + pad_y * 2
    y0 = height - bar_h
    y1 = height

    # Full-width dark translucent footer bar with a crisp FOG-orange top accent stripe
    draw.rectangle((0, y0, width, y1), fill=(12, 14, 20, 218))
    accent_h = max(3, int(min_dim * 0.005))
    draw.rectangle((0, y0, width, y0 + accent_h), fill=(232, 93, 4, 245))

    total_content_w = logo_size + gap + text_w
    cur_x = max(24, (width - total_content_w) // 2)
    center_y = y0 + accent_h + (bar_h - accent_h) // 2

    if logo_path is not None and logo_path.is_file():
        badge = _rounded_logo(logo_path, logo_size)
        ly = center_y - logo_size // 2
        canvas.paste(badge, (cur_x, ly), badge)
        cur_x += logo_size + gap

    if text:
        bbox = draw.textbbox((0, 0), text, font=font)
        ty = center_y - (bbox[3] - bbox[1]) // 2 - bbox[1]
        draw.text((cur_x, ty), text, font=font, fill=(255, 255, 255, 250))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="PNG")
    return out_path


def render_flashback_badge_png(
    out_path: Path,
    width: int,
    height: int,
    *,
    label: str = "FLASHBACK REPLAY",
) -> Path:
    """Render a full-frame transparent overlay with a top 'FLASHBACK REPLAY' badge."""
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    min_dim = min(width, height)
    font_size = max(18, int(min_dim * 0.028))
    font = _load_bold_font(font_size)

    bbox = draw.textbbox((0, 0), label, font=font)
    text_w = int(bbox[2] - bbox[0])
    text_h = int(bbox[3] - bbox[1])

    pad_x = max(18, int(min_dim * 0.028))
    pad_y = max(10, int(min_dim * 0.014))
    dot_r = max(5, int(min_dim * 0.009))
    dot_gap = max(10, int(min_dim * 0.014))

    pill_w = pad_x * 2 + dot_r * 2 + dot_gap + text_w
    pill_h = max(dot_r * 2, text_h) + pad_y * 2
    x0 = (width - pill_w) // 2
    y0 = max(36, int(height * 0.05))
    x1 = x0 + pill_w
    y1 = y0 + pill_h

    draw.rounded_rectangle(
        (x0, y0, x1, y1),
        radius=pill_h // 2,
        fill=(14, 16, 22, 205),
        outline=(232, 93, 4, 240),
        width=max(2, int(min_dim * 0.003)),
    )
    dot_cx = x0 + pad_x + dot_r
    dot_cy = y0 + pill_h // 2
    draw.ellipse(
        (dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r),
        fill=(232, 93, 4, 255),
    )
    tx = dot_cx + dot_r + dot_gap
    ty = y0 + (pill_h - (bbox[3] - bbox[1])) // 2 - bbox[1]
    draw.text((tx, ty), label, font=font, fill=(255, 255, 255, 250))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="PNG")
    return out_path
