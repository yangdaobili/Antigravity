"""Pillow glass rendering and hit testing in a shared 96-DPI layout."""

import math
import os
import random
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont


DARK_TOKENS = {
    "glass": (26, 28, 35, 199), "gradient": (255, 255, 255, 15),
    "border": (255, 255, 255, 31), "highlight": (255, 255, 255, 56),
    "button": (255, 255, 255, 18), "hover": (138, 180, 248, 43),
    "pressed": (138, 180, 248, 64), "text": (242, 244, 248, 255),
    "muted": (242, 244, 248, 117), "star": (155, 184, 255, 255),
    "close_hover": (239, 68, 68, 51), "close_ink": (252, 165, 165, 255),
    "divider": (255, 255, 255, 26),
    "ambient": (0, 0, 0, 87), "contact": (0, 0, 0, 51),
}
LIGHT_TOKENS = {
    "glass": (250, 251, 254, 204), "gradient": (255, 255, 255, 217),
    "border": (15, 23, 42, 23), "highlight": (255, 255, 255, 230),
    "button": (15, 23, 42, 11), "hover": (59, 110, 246, 28),
    "pressed": (59, 110, 246, 43), "text": (24, 28, 38, 255),
    "muted": (24, 28, 38, 112), "star": (59, 110, 246, 255),
    "close_hover": (239, 68, 68, 31), "close_ink": (220, 38, 38, 255),
    "divider": (15, 23, 42, 26),
    "ambient": (15, 23, 42, 26), "contact": (15, 23, 42, 13),
}
SUPERSAMPLE = 3
SHADOW = 14
CAPSULE_WIDTH = 180
CAPSULE_HEIGHT = 40
UNDO_WIDTH = 66
TOAST_WIDTH = 360


def ease_out_cubic(t):
    return 1 - (1 - t) ** 3


def dpi_scale(dpi):
    return dpi / 96.0


@dataclass(frozen=True)
class Hitbox:
    left: float
    top: float
    right: float
    bottom: float
    radius: float = 0
    clip_right: float | None = None

    def contains(self, x, y):
        right = self.right if self.clip_right is None else min(self.right, self.clip_right)
        if not (self.left <= x < right and self.top <= y < self.bottom):
            return False
        cx = min(max(x, self.left + self.radius), self.right - self.radius)
        cy = min(max(y, self.top + self.radius), self.bottom - self.radius)
        return (x - cx) ** 2 + (y - cy) ** 2 <= self.radius ** 2

    def rect(self, scale):
        return tuple(round(value * scale) for value in (self.left, self.top, self.right, self.bottom))

    def shrink(self, amount):
        dx = (self.right - self.left) * amount / 2
        dy = (self.bottom - self.top) * amount / 2
        return Hitbox(self.left + dx, self.top + dy, self.right - dx, self.bottom - dy,
                      self.radius * (1 - amount))


@dataclass
class GlassFrame:
    image: Image.Image
    panel: Hitbox
    hitboxes: dict
    dpi: int

    def hit_test(self, x, y):
        scale = dpi_scale(self.dpi)
        x, y = x / scale, y / scale
        if self.panel.contains(x, y):
            return next((name for name, box in self.hitboxes.items() if box.contains(x, y)), "panel")
        return None


def _with_alpha(color, alpha):
    return (*color[:3], round(color[3] * alpha))


def _mix(first, second, progress):
    return tuple(round(a + (b - a) * progress) for a, b in zip(first, second))


def _rounded(draw, box, scale, color, *, outline=False):
    rect = box.rect(scale)
    rect = rect[0], rect[1], rect[2] - 1, rect[3] - 1
    if outline:
        draw.rounded_rectangle(rect, round(box.radius * scale), outline=color, width=round(scale))
    else:
        draw.rounded_rectangle(rect, round(box.radius * scale), fill=color)


def _mask(size, box, scale):
    mask = Image.new("L", size)
    _rounded(ImageDraw.Draw(mask), box, scale, 255)
    return mask


def _apply(image, color, mask):
    layer = Image.new("RGBA", image.size, color)
    layer.putalpha(mask.point(lambda value: value * color[3] / 255))
    image.alpha_composite(layer)


def _top_gradient(size, top, end):
    column = Image.new("L", (1, size[1]))
    column.putdata([round(255 * min(1, max(0, (end - y) / (end - top)))) for y in range(size[1])])
    return column.resize(size)


def _pixel_size(width, height, dpi):
    scale = dpi_scale(dpi)
    return round((width + 2 * SHADOW) * scale), round((height + 2 * SHADOW) * scale)


def _shadow_fade(size, scale):
    def axis(length, vertical):
        edge = Image.new("L", (1, length) if vertical else (length, 1))
        feather = round(6 * scale)
        edge.putdata([round(255 * min(1, min(i, length - 1 - i) / feather)) for i in range(length)])
        return edge.resize(size, Image.Resampling.NEAREST)

    return ImageChops.multiply(axis(size[0], False), axis(size[1], True))


@lru_cache(maxsize=48)
def _glass_base(dark, dpi, width, height, radius):
    tokens = DARK_TOKENS if dark else LIGHT_TOKENS
    scale = dpi_scale(dpi) * SUPERSAMPLE
    size = tuple(dimension * SUPERSAMPLE for dimension in _pixel_size(width, height, dpi))
    image = Image.new("RGBA", size)
    box = Hitbox(SHADOW, SHADOW, SHADOW + width, SHADOW + height, radius)
    edge_fade = _shadow_fade(size, scale)
    for name, offset, blur in (("ambient", 5, 10), ("contact", 2, 3)):
        shadow = Hitbox(box.left, box.top + offset, box.right, box.bottom + offset, radius)
        blur_mask = _mask(size, shadow, scale).filter(ImageFilter.GaussianBlur(blur * scale))
        _apply(image, tokens[name], ImageChops.multiply(blur_mask, edge_fade))

    glass = Image.new("RGBA", size, tokens["glass"])
    top = round(box.top * scale)
    gradient = _top_gradient(size, top, round(box.bottom * scale))
    _apply(glass, tokens["gradient"], gradient)
    # A seeded monochrome tile keeps grain stationary while the undo section grows.
    noise = _grain(size)
    glass.alpha_composite(noise)
    glass.putalpha(ImageChops.multiply(glass.getchannel("A"), _mask(size, box, scale)))
    image.alpha_composite(glass)

    edges = Image.new("RGBA", size)
    _rounded(ImageDraw.Draw(edges), box, scale, tokens["border"], outline=True)
    image.alpha_composite(edges)
    inset = Hitbox(box.left + 1, box.top + 1, box.right - 1, box.bottom - 1, radius - 1)
    arc = Image.new("L", size)
    _rounded(ImageDraw.Draw(arc), inset, scale, 255, outline=True)
    fade = _top_gradient(size, top, round((box.top + radius) * scale))
    _apply(image, tokens["highlight"], ImageChops.multiply(arc, fade))
    return image


@lru_cache(maxsize=1)
def _grain_tile():
    samples = random.Random(42).randbytes(128 * 128)
    tile = Image.frombytes("L", (128, 128), samples).convert("RGBA")
    tile.putalpha(4)
    return tile


def _grain(size):
    image = Image.new("RGBA", size)
    tile = _grain_tile()
    for y in range(0, size[1], tile.height):
        for x in range(0, size[0], tile.width):
            image.paste(tile, (x, y))
    return image


@lru_cache(maxsize=48)
def _font(pixels, chinese=False, bold=False):
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    yahei = "msyhbd.ttc" if bold else "msyh.ttc"
    candidates = [(yahei, 1), (yahei, 0)]
    if not chinese:
        candidates.insert(0, ("SegUIVar.ttf", 0))
    candidates.append(("segoeuib.ttf" if bold else "segoeui.ttf", 0))
    for filename, index in candidates:
        try:
            return ImageFont.truetype(str(fonts / filename), pixels, index=index)
        except OSError:
            continue
    return ImageFont.load_default(size=pixels)


def _center_text(draw, text, center, scale, color, *, size=13):
    font = _font(round(size * scale), chinese=True, bold=True)
    draw.text(tuple(round(value * scale) for value in center), text, font=font, fill=color, anchor="mm")


def _undo_label(draw, scale, ink):
    # The bent arrow is a vector so its shape is independent of the CJK font's glyph coverage.
    for points in (((170, 32), (177, 32), (179, 34), (179, 36), (177, 38), (174, 38)),
                   ((173, 29), (170, 32), (173, 35))):
        draw.line([(round(x * scale), round(y * scale)) for x, y in points],
                  fill=ink, width=round(1.2 * scale), joint="curve")
    _center_text(draw, "撤销", (194, 34), scale, ink, size=12)


def _button_color(tokens, hover, pressed):
    return _mix(_mix(tokens["button"], tokens["hover"], hover), tokens["pressed"], pressed)


def _shimmer(image, box, scale, phase):
    layer = Image.new("L", image.size)
    draw = ImageDraw.Draw(layer)
    travel = box.right - box.left + 64
    center = (box.left - 32 + phase * travel) * scale
    top, bottom = box.top * scale, box.bottom * scale
    skew = 18 * scale
    band = round(18 * scale)
    for delta in range(-band, band + 1):
        alpha = round(31 * (1 - abs(delta) / band) ** 2)
        x = center + delta
        draw.line((x + skew, top, x - skew, bottom), fill=alpha)
    _apply(image, (191, 215, 255, 255), ImageChops.multiply(layer, _mask(image.size, box, scale)))


def _finish(image):
    return image.resize(tuple(length // SUPERSAMPLE for length in image.size), Image.Resampling.LANCZOS)


def _capsule_base(dark, dpi, width):
    expanded = _glass_base(dark, dpi, CAPSULE_WIDTH + UNDO_WIDTH, CAPSULE_HEIGHT, 20)
    full_width, height = expanded.size
    pixel_width = _pixel_size(width, CAPSULE_HEIGHT, dpi)[0] * SUPERSAMPLE
    if pixel_width == full_width:
        return expanded.copy()
    # Cut a strip from the straight middle, keeping both blurred ends intact at every width.
    seam = pixel_width // 2
    image = expanded.crop((0, 0, pixel_width, height))
    image.paste(expanded.crop((full_width - pixel_width + seam, 0, full_width, height)), (seam, 0))
    return image


def render_capsule(dpi=96, dark=False, *, undo_progress=0, hover=None, pressed=None, optimizing_phase=None):
    """Render a supersampled frame and return its DPI-aware pointer geometry."""
    hover = hover or {}
    pressed = pressed or {}
    tokens = DARK_TOKENS if dark else LIGHT_TOKENS
    scale = dpi_scale(dpi) * SUPERSAMPLE
    expansion = round(UNDO_WIDTH * undo_progress)
    width = CAPSULE_WIDTH + expansion
    image = _capsule_base(dark, dpi, width)
    panel = Hitbox(14, 14, 14 + width, 54, 20)
    drag = Hitbox(18, 18, 40, 50, 11)
    main = Hitbox(40, 18, 152, 50, 16)
    divider = 157 + expansion
    close = Hitbox(162 + expansion, 20, 190 + expansion, 48, 14)
    buttons = {"drag": drag, "optimize": main, "close": close}
    controls = Image.new("RGBA", image.size)
    draw = ImageDraw.Draw(controls)

    drag_hover = hover.get("drag", 0)
    _rounded(draw, drag, scale, _with_alpha(tokens["hover"], drag_hover))
    ink = _mix(tokens["muted"], tokens["text"], drag_hover * .65)
    for y in (30, 34, 38):
        for x in (27, 31):
            draw.ellipse(tuple(round(value * scale) for value in (x - 1.1, y - 1.1, x + 1.1, y + 1.1)), fill=ink)

    press = pressed.get("optimize", 0)
    button = main.shrink(0.03 * press)
    _rounded(draw, button, scale, _button_color(tokens, hover.get("optimize", 0), press))
    if optimizing_phase is not None:
        _shimmer(controls, button, scale, optimizing_phase)
    label = "优化提示词" if optimizing_phase is None else "优化中…"
    font = _font(round(13 * scale), chinese=True, bold=True)
    label_width = font.getlength(label) / scale
    left = (main.left + main.right - (13 + 6 + label_width)) / 2
    cx, cy = left + 6.5, 34
    points = ((0, -6.5), (1.85, -1.85), (6.5, 0), (1.85, 1.85),
              (0, 6.5), (-1.85, 1.85), (-6.5, 0), (-1.85, -1.85))
    breath = 1 if optimizing_phase is None else 0.725 + 0.275 * math.cos(math.tau * optimizing_phase)
    draw.polygon([(round((cx + x) * scale), round((cy + y) * scale)) for x, y in points],
                 fill=_with_alpha(tokens["star"], breath))
    draw.text((round((left + 19) * scale), round(cy * scale)), label,
              font=font, fill=tokens["text"], anchor="lm")

    if expansion > 4:
        undo = Hitbox(156, 18, 218, 50, 16)
        undo_layer = Image.new("RGBA", image.size)
        undo_draw = ImageDraw.Draw(undo_layer)
        press = pressed.get("undo", 0)
        _rounded(undo_draw, undo.shrink(0.03 * press), scale,
                 _with_alpha(_button_color(tokens, hover.get("undo", 0), press), undo_progress))
        _undo_label(undo_draw, scale, _with_alpha(tokens["text"], undo_progress))
        end = round((152 + expansion) * scale)
        controls.alpha_composite(undo_layer.crop((0, 0, end, image.height)))
        buttons["undo"] = Hitbox(undo.left, undo.top, undo.right, undo.bottom, undo.radius,
                                 clip_right=152 + expansion)

    draw.rectangle((round(divider * scale), round(27 * scale), round((divider + 1) * scale) - 1,
                    round(41 * scale) - 1), fill=tokens["divider"])
    close_hover = hover.get("close", 0)
    press = pressed.get("close", 0)
    _rounded(draw, close.shrink(0.03 * press), scale,
             _with_alpha(tokens["close_hover"], max(close_hover, press)))
    ink = _mix(tokens["muted"], tokens["close_ink"], close_hover)
    cx = (close.left + close.right) / 2
    for offset in (-4, 4):
        draw.line(tuple(round(value * scale) for value in (cx - 4, 34 + offset, cx + 4, 34 - offset)),
                  fill=ink, width=round(1.5 * scale))
    image.alpha_composite(controls)
    return GlassFrame(_finish(image), panel, buttons, dpi)


def _wrap(text, font, width):
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for char in paragraph:
            if line and font.getlength(line + char) > width:
                lines.append(line)
                line = ""
            line += char
        lines.append(line)
    return lines


@dataclass
class ToastBubble:
    text: str
    title: str = "改动说明"
    copy_text: str | None = None
    copy_label: str = "[复制改写结果]"

    def render(self, dpi=96, dark=False, *, hover=None):
        tokens = DARK_TOKENS if dark else LIGHT_TOKENS
        scale = dpi_scale(dpi) * SUPERSAMPLE
        font = _font(round(13 * scale), chinese=True)
        lines = _wrap(self.text, font, (TOAST_WIDTH - 32) * scale)
        height = 14 + 26 + 4 + len(lines) * 20 + 14 + (36 if self.copy_text is not None else 0)
        image = _glass_base(dark, dpi, TOAST_WIDTH, height, 16).copy()
        panel = Hitbox(14, 14, 14 + TOAST_WIDTH, 14 + height, 16)
        buttons = {"close": Hitbox(304, 28, 358, 54, 8)}
        if self.copy_text is not None:
            y = panel.bottom - 42
            buttons["copy"] = Hitbox(214, y, 358, y + 28, 8)
        controls = Image.new("RGBA", image.size)
        draw = ImageDraw.Draw(controls)
        font_bold = _font(round(14 * scale), chinese=True, bold=True)
        draw.text((round(30 * scale), round(41 * scale)), self.title, font=font_bold,
                  fill=tokens["text"], anchor="lm")
        for index, line in enumerate(lines):
            draw.text((round(30 * scale), round((58 + 20 * index) * scale)), line, font=font,
                      fill=tokens["text"], anchor="lt")
        for name, box in buttons.items():
            _rounded(draw, box, scale, tokens["hover"] if hover == name else tokens["button"])
            label = "[关闭]" if name == "close" else self.copy_label
            _center_text(draw, label, ((box.left + box.right) / 2, (box.top + box.bottom) / 2),
                         scale, tokens["text"], size=12)
        image.alpha_composite(controls)
        return GlassFrame(_finish(image), panel, buttons, dpi)
