"""Render the multi-resolution Windows icon without external image assets.

Run with a Python environment containing Pillow (already a base dependency).
The drawing follows aether/assets/aether.svg and is deterministic.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
OUTPUTS = (
    ROOT / "assets" / "icon.ico",
    Path(__file__).resolve().parent / "assets" / "aether.ico",
)
SCALE = 8
SIZE = 128 * SCALE


def point(x: float, y: float) -> tuple[int, int]:
    return round(x * SCALE), round(y * SCALE)


def horizontal_gradient(size: tuple[int, int], stops: list[tuple[float, tuple[int, int, int]]]) -> Image.Image:
    """Create an RGB vertical gradient from normalized color stops."""
    width, height = size
    image = Image.new("RGB", size)
    pixels = image.load()
    for y in range(height):
        position = y / max(1, height - 1)
        left = stops[0]
        right = stops[-1]
        for index in range(len(stops) - 1):
            if stops[index][0] <= position <= stops[index + 1][0]:
                left, right = stops[index], stops[index + 1]
                break
        span = max(1e-9, right[0] - left[0])
        amount = max(0.0, min(1.0, (position - left[0]) / span))
        color = tuple(round(a + (b - a) * amount) for a, b in zip(left[1], right[1], strict=True))
        for x in range(width):
            pixels[x, y] = color
    return image


def render() -> Image.Image:
    image = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))

    background_mask = Image.new("L", (SIZE, SIZE), 0)
    draw = ImageDraw.Draw(background_mask)
    draw.rounded_rectangle((*point(4, 4), *point(124, 124)), radius=32 * SCALE, fill=255)
    background = horizontal_gradient(
        (SIZE, SIZE),
        [(0.0, (39, 54, 95)), (0.52, (20, 28, 49)), (1.0, (11, 16, 28))],
    ).convert("RGBA")
    image.paste(background, (0, 0), background_mask)
    border = ImageDraw.Draw(image)
    border.rounded_rectangle(
        (*point(4, 4), *point(124, 124)),
        radius=32 * SCALE,
        outline=(82, 104, 165, 255),
        width=2 * SCALE,
    )

    mark_mask = Image.new("L", (SIZE, SIZE), 0)
    mark = ImageDraw.Draw(mark_mask)
    outer = [(63.8, 26), (91, 96), (78.2, 96), (71.9, 78.1), (48.2, 78.1), (42, 96), (29.5, 96), (56.1, 26)]
    mark.polygon([point(x, y) for x, y in outer], fill=255)
    mark.polygon([point(60.1, 45.2), point(52.6, 67), point(67.4, 67)], fill=0)
    mark.line([point(28, 103), point(96, 103)], fill=190, width=3 * SCALE)
    gradient = horizontal_gradient(
        (SIZE, SIZE),
        [(0.0, (197, 208, 255)), (0.48, (130, 152, 255)), (1.0, (157, 114, 232))],
    ).convert("RGBA")
    image.paste(gradient, (0, 0), mark_mask)

    glow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow)
    glow_draw.ellipse((*point(93, 26), *point(99, 32)), fill=(184, 198, 255, 220))
    glow = glow.filter(ImageFilter.GaussianBlur(3 * SCALE))
    image.alpha_composite(glow)
    final = ImageDraw.Draw(image)
    final.ellipse((*point(94.5, 27.5), *point(97.5, 30.5)), fill=(184, 198, 255, 255))
    final.ellipse((*point(100, 101), *point(104, 105)), fill=(141, 163, 255, 255))
    return image


def main() -> None:
    icon = render()
    for output in OUTPUTS:
        output.parent.mkdir(parents=True, exist_ok=True)
        icon.save(
            output,
            format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
        print(f"Wrote {output}")


if __name__ == "__main__":
    main()
