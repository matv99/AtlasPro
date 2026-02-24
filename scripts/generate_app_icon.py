from __future__ import annotations

from pathlib import Path
import math

from PIL import Image, ImageChops, ImageDraw, ImageFilter


ROOT = Path(__file__).resolve().parents[1]
ICON_DIR = ROOT / "assets" / "icons"
PNG_OUT = ICON_DIR / "atlaspro_1024.png"
ICO_OUT = ICON_DIR / "atlaspro.ico"


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    s = str(hex_color).strip().lstrip("#")
    if len(s) != 6:
        raise ValueError(f"Invalid hex colour: {hex_color}")
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def _superellipse_mask(size: int, exponent: float = 5.0, inset: float = 0.058) -> Image.Image:
    # Render at 4x for smooth anti-aliased edges.
    scale = 4
    s = size * scale
    m = int(round(s * float(inset)))
    a = max(1.0, (s - (2 * m)) / 2.0)
    cx = cy = s / 2.0
    pts = []
    steps = 2048
    power = 2.0 / float(exponent)
    for i in range(steps):
        t = (2.0 * math.pi * i) / steps
        ct = math.cos(t)
        st = math.sin(t)
        x = cx + (a * math.copysign(abs(ct) ** power, ct))
        y = cy + (a * math.copysign(abs(st) ** power, st))
        pts.append((x, y))
    big = Image.new("L", (s, s), 0)
    draw = ImageDraw.Draw(big)
    draw.polygon(pts, fill=255)
    return big.resize((size, size), Image.Resampling.LANCZOS)


def _diagonal_gradient(size: int, c0: tuple[int, int, int], c1: tuple[int, int, int]) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = img.load()
    den = max(1.0, float((size - 1) * 2))
    for y in range(size):
        for x in range(size):
            t = (x + y) / den
            r = int(round((c0[0] * (1.0 - t)) + (c1[0] * t)))
            g = int(round((c0[1] * (1.0 - t)) + (c1[1] * t)))
            b = int(round((c0[2] * (1.0 - t)) + (c1[2] * t)))
            px[x, y] = (r, g, b, 255)
    return img


def _add_lighting(img: Image.Image) -> Image.Image:
    size = img.width
    # Soft top-left glow.
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    g_box = (
        int(size * -0.12),
        int(size * -0.10),
        int(size * 0.96),
        int(size * 0.98),
    )
    gd.ellipse(g_box, fill=(255, 255, 255, 115))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(1, int(size * 0.085))))
    img = Image.alpha_composite(img, glow)

    # Subtle lower-right depth shade.
    shade = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shade)
    s_box = (
        int(size * 0.28),
        int(size * 0.25),
        int(size * 1.22),
        int(size * 1.25),
    )
    sd.ellipse(s_box, fill=(7, 16, 58, 72))
    shade = shade.filter(ImageFilter.GaussianBlur(radius=max(1, int(size * 0.095))))
    return Image.alpha_composite(img, shade)


def _draw_mark(size: int) -> Image.Image:
    mark = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    stroke = max(2, int(round(size * 0.05625)))  # 5.4 on 96px source mark
    rings = (
        (0.75, 0.18, 0.0),
        (0.615, 0.18, 18.0),
        (0.495, 0.18, 36.0),
    )
    for side_factor, radius_factor, angle in rings:
        side = size * side_factor
        rect = (
            (size - side) / 2.0,
            (size - side) / 2.0,
            (size + side) / 2.0,
            (size + side) / 2.0,
        )
        layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        draw.rounded_rectangle(
            rect,
            radius=side * radius_factor,
            outline=(255, 255, 255, 255),
            width=stroke,
        )
        if abs(angle) > 1e-6:
            layer = layer.rotate(angle, resample=Image.Resampling.BICUBIC, center=(size / 2.0, size / 2.0))
        mark = Image.alpha_composite(mark, layer)
    return mark


def build_icon(size: int = 1024) -> Image.Image:
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    c0 = _hex_to_rgb("#5E99FF")
    c1 = _hex_to_rgb("#0F2EF2")
    bg = _diagonal_gradient(size, c0, c1)
    bg = _add_lighting(bg)
    mark = _draw_mark(size)
    composed = Image.alpha_composite(bg, mark)

    # Clip to squircle silhouette.
    mask = _superellipse_mask(size=size, exponent=5.0, inset=0.055)
    composed.putalpha(mask)

    # Tiny edge polish to improve small-icon legibility.
    edge = ImageChops.subtract(mask, mask.filter(ImageFilter.GaussianBlur(radius=max(1, int(size * 0.004)))))
    edge_glow = Image.new("RGBA", (size, size), (255, 255, 255, 0))
    edge_glow.putalpha(edge)
    return Image.alpha_composite(composed, edge_glow)


def main() -> None:
    icon = build_icon(1024)
    icon.save(PNG_OUT, format="PNG", optimize=True)
    icon.save(
        ICO_OUT,
        format="ICO",
        sizes=[
            (16, 16),
            (20, 20),
            (24, 24),
            (32, 32),
            (40, 40),
            (48, 48),
            (64, 64),
            (128, 128),
            (256, 256),
        ],
    )
    print(f"Wrote {PNG_OUT}")
    print(f"Wrote {ICO_OUT}")


if __name__ == "__main__":
    main()
