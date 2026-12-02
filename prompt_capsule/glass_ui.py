"""Pillow glass rendering and hit testing in a shared 96-DPI layout."""

import math
import os
import random
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from .backend import API_PRESETS, BUILTIN_MODELS, DEFAULT_CONFIG, PROMPT_SCENES, ClarifyQuestion
from .bookmarks import MAX_HISTORY, BookmarkItem, HistoryItem, search_bookmarks


DARK_TOKENS = {
    "glass": (26, 28, 35, 199), "gradient": (255, 255, 255, 15),
    "border": (255, 255, 255, 31), "highlight": (255, 255, 255, 56),
    "button": (255, 255, 255, 18), "hover": (138, 180, 248, 43),
    "pressed": (138, 180, 248, 64), "text": (242, 244, 248, 255),
    "muted": (242, 244, 248, 117), "star": (155, 184, 255, 255),
    "close_hover": (239, 68, 68, 51), "close_ink": (252, 165, 165, 255),
    "divider": (255, 255, 255, 26),
    "ambient": (0, 0, 0, 87), "contact": (0, 0, 0, 51),
    "active_pill": (155, 184, 255, 36), "active_border": (155, 184, 255, 78),
    "input_bg": (14, 16, 22, 118),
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
    "active_pill": (59, 110, 246, 24), "active_border": (59, 110, 246, 68),
    "input_bg": (255, 255, 255, 168),
}
SUPERSAMPLE = 3
SHADOW = 14
CAPSULE_WIDTH = 282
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
    ime_anchor: tuple[int, int] | None = None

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


def _undo_label(draw, left, scale, ink):
    # The bent arrow is a vector so its shape is independent of the CJK font's glyph coverage.
    for points in (((left + 14, 32), (left + 21, 32), (left + 23, 34),
                    (left + 23, 36), (left + 21, 38), (left + 18, 38)),
                   ((left + 17, 29), (left + 14, 32), (left + 17, 35))):
        _stroke(draw, points, scale, ink, width=1.2)
    _center_text(draw, "撤销", (left + 38, 34), scale, ink, size=12)


def _stroke(draw, points, scale, ink, width=1.4):
    draw.line([(round(x * scale), round(y * scale)) for x, y in points],
              fill=ink, width=max(1, round(width * scale)), joint="curve")


def _star(draw, center, scale, ink):
    cx, cy = center
    points = ((0, -6.5), (1.85, -1.85), (6.5, 0), (1.85, 1.85),
              (0, 6.5), (-1.85, 1.85), (-6.5, 0), (-1.85, -1.85))
    draw.polygon([(round((cx + x) * scale), round((cy + y) * scale)) for x, y in points], fill=ink)


def _gear(draw, center, scale, ink):
    cx, cy = center
    radius = 3.7
    bounds = (cx - radius, cy - radius, cx + radius, cy + radius)
    draw.ellipse(tuple(round(value * scale) for value in bounds),
                 outline=ink, width=max(1, round(1.5 * scale)))
    for index in range(6):
        angle = math.radians(index * 60 - 90)
        dx, dy = math.cos(angle), math.sin(angle)
        _stroke(draw, ((cx + 3.8 * dx, cy + 3.8 * dy),
                       (cx + 5.8 * dx, cy + 5.8 * dy)), scale, ink, width=1.7)


def _cross(draw, center, scale, ink, radius=4):
    x, y = center
    for offset in (-radius, radius):
        _stroke(draw, ((x - radius, y + offset), (x + radius, y - offset)), scale, ink)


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


def render_capsule(dpi=96, dark=False, *, undo_progress=0, hover=None, pressed=None,
                   optimizing_phase=None, style_mode="concise", bookmarks_open=False,
                   settings_open=False):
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
    main = Hitbox(40, 18, 150, 50, 16)
    mode = Hitbox(154, 20, 194, 48, 14)
    bookmarks = Hitbox(198, 20, 226, 48, 14)
    settings = Hitbox(230, 20, 258, 48, 14)
    divider = 261 + expansion
    close = Hitbox(262 + expansion, 20, 290 + expansion, 48, 14)
    buttons = {"drag": drag, "optimize": main, "mode": mode, "bookmarks": bookmarks,
               "settings": settings, "close": close}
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
    breath = 1 if optimizing_phase is None else 0.725 + 0.275 * math.cos(math.tau * optimizing_phase)
    _star(draw, (cx, cy), scale, _with_alpha(tokens["star"], breath))
    draw.text((round((left + 19) * scale), round(cy * scale)), label,
              font=font, fill=tokens["text"], anchor="lm")

    detailed = style_mode == "detailed"
    for name, box, active in (("mode", mode, detailed), ("bookmarks", bookmarks, bookmarks_open),
                              ("settings", settings, settings_open)):
        press = pressed.get(name, 0)
        hovered = hover.get(name, 0)
        pill = box.shrink(0.03 * press)
        base = tokens["active_pill" if active else "button"]
        _rounded(draw, pill, scale, _mix(_mix(base, tokens["hover"], hovered), tokens["pressed"], press))
        if active:
            _rounded(draw, pill, scale, tokens["active_border"], outline=True)
    _center_text(draw, "详细" if detailed else "简洁", (174, 34), scale, tokens["text"], size=11.5)
    bookmark_ink = tokens["star"] if bookmarks_open else _mix(
        tokens["muted"], tokens["text"], hover.get("bookmarks", 0))
    _stroke(draw, ((207, 40.5), (207, 29), (208.5, 27.5), (215.5, 27.5),
                   (217, 29), (217, 40.5), (212, 37), (207, 40.5)),
            scale, bookmark_ink)
    settings_ink = tokens["star"] if settings_open else _mix(
        tokens["muted"], tokens["text"], hover.get("settings", 0))
    _gear(draw, (244, 34), scale, settings_ink)

    if expansion > 4:
        undo = Hitbox(262, 18, 324, 50, 16)
        undo_layer = Image.new("RGBA", image.size)
        undo_draw = ImageDraw.Draw(undo_layer)
        press = pressed.get("undo", 0)
        _rounded(undo_draw, undo.shrink(0.03 * press), scale,
                 _with_alpha(_button_color(tokens, hover.get("undo", 0), press), undo_progress))
        _undo_label(undo_draw, undo.left, scale, _with_alpha(tokens["text"], undo_progress))
        clip_right = 258 + expansion
        end = round(clip_right * scale)
        controls.alpha_composite(undo_layer.crop((0, 0, end, image.height)))
        buttons["undo"] = Hitbox(undo.left, undo.top, undo.right, undo.bottom, undo.radius,
                                 clip_right=clip_right)

    draw.rectangle((round(divider * scale), round(27 * scale), round((divider + 1) * scale) - 1,
                    round(41 * scale) - 1), fill=tokens["divider"])
    close_hover = hover.get("close", 0)
    press = pressed.get("close", 0)
    _rounded(draw, close.shrink(0.03 * press), scale,
             _with_alpha(tokens["close_hover"], max(close_hover, press)))
    ink = _mix(tokens["muted"], tokens["close_ink"], close_hover)
    cx = (close.left + close.right) / 2
    _cross(draw, (cx, 34), scale, ink)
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
    can_bookmark: bool = False
    bookmarked: bool = False

    def render(self, dpi=96, dark=False, *, hover=None):
        tokens = DARK_TOKENS if dark else LIGHT_TOKENS
        scale = dpi_scale(dpi) * SUPERSAMPLE
        font = _font(round(13 * scale), chinese=True)
        lines = _wrap(self.text, font, (TOAST_WIDTH - 32) * scale)
        actions = self.copy_text is not None or self.can_bookmark
        height = 14 + 26 + 4 + len(lines) * 20 + 14 + (36 if actions else 0)
        image = _glass_base(dark, dpi, TOAST_WIDTH, height, 16).copy()
        panel = Hitbox(14, 14, 14 + TOAST_WIDTH, 14 + height, 16)
        buttons = {"close": Hitbox(304, 28, 358, 54, 8)}
        y = panel.bottom - 42
        if self.can_bookmark:
            buttons["bookmark"] = Hitbox(30, y, 138, y + 28, 8)
        if self.copy_text is not None:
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
            if name == "bookmark":
                self._draw_bookmark(draw, box, scale, tokens, hover == name)
                continue
            _rounded(draw, box, scale, tokens["hover"] if hover == name else tokens["button"])
            label = "[关闭]" if name == "close" else self.copy_label
            _center_text(draw, label, ((box.left + box.right) / 2, (box.top + box.bottom) / 2),
                         scale, tokens["text"], size=12)
        image.alpha_composite(controls)
        return GlassFrame(_finish(image), panel, buttons, dpi)

    def _draw_bookmark(self, draw, box, scale, tokens, hovered):
        base = tokens["active_pill" if self.bookmarked else "button"]
        _rounded(draw, box, scale, _mix(base, tokens["hover"], .65 if hovered else 0))
        if self.bookmarked:
            _rounded(draw, box, scale, tokens["active_border"], outline=True)
        star, label = ("★", " 已收入书签") if self.bookmarked else ("☆", " 收藏模板")
        font = _font(round(12 * scale), chinese=True, bold=True)
        x = round((box.left + box.right) * scale / 2 - font.getlength(star + label) / 2)
        y = round((box.top + box.bottom) * scale / 2)
        draw.text((x, y), star, font=font, fill=tokens["star" if self.bookmarked else "text"], anchor="lm")
        draw.text((x + font.getlength(star), y), label, font=font, fill=tokens["text"], anchor="lm")


def _fit_line(text, font, width, *, tail=False):
    if font.getlength(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        candidate = "…" + text[-mid:] if tail else text[:mid] + "…"
        if font.getlength(candidate) <= width:
            low = mid
        else:
            high = mid - 1
    return ("…" + (text[-low:] if low else "")) if tail else text[:low] + "…"


def _draw_input_box(draw, box, scale, tokens, value, placeholder, *, focused=False, password=False,
                    left=None, right=None):
    _rounded(draw, box, scale, tokens["input_bg"])
    _rounded(draw, box, scale, tokens["active_border" if focused else "border"], outline=True)
    left = box.left + 10 if left is None else left
    right = box.right - 10 if right is None else right
    font = _font(round(13 * scale), chinese=True)
    text = "•" * len(value) if password else value
    label = _fit_line(text or " ".join(placeholder.split()), font, (right - left) * scale, tail=bool(value))
    middle = (box.top + box.bottom) / 2
    draw.text((left * scale, middle * scale), label, font=font,
              fill=tokens["text" if value else "muted"], anchor="lm")
    if focused:
        x = left + (font.getlength(label) / scale if value else 0)
        _stroke(draw, ((x, middle - 8), (x, middle + 8)), scale, tokens["star"], width=1)
    return round(left * scale / SUPERSAMPLE), round(box.bottom * scale / SUPERSAMPLE)


def _panel_button(draw, buttons, name, label, box, scale, tokens, hover, *,
                  active=False, enabled=True, dot=False, star=False):
    if enabled:
        buttons[name] = box
    color = tokens["active_pill" if active else "button"]
    color = _mix(color, tokens["hover"], .65 if enabled and hover == name else 0)
    _rounded(draw, box, scale, color)
    if active:
        _rounded(draw, box, scale, tokens["active_border"], outline=True)
    x, y = (box.left + box.right) / 2, (box.top + box.bottom) / 2
    if dot and active:
        draw.ellipse(Hitbox(box.left + 8, y - 2, box.left + 12, y + 2).rect(scale), fill=tokens["star"])
        x += 5
    if star:
        font = _font(round(12 * scale), chinese=True, bold=True)
        label_width = font.getlength(label) / scale
        _star(draw, (x - (label_width + 6) / 2, y), scale, tokens["star"])
        x += 9.5
    _center_text(draw, label, (x, y), scale, tokens["text" if enabled else "muted"], size=12)


def _panel_title(draw, buttons, title, right, scale, tokens, hover, *, dot=False, x=30):
    if dot:
        draw.ellipse(Hitbox(30, 36, 36, 42).rect(scale), fill=tokens["star"])
        x = 44
    draw.text((x * scale, 39 * scale), title, font=_font(round(14 * scale), chinese=True, bold=True),
              fill=tokens["text"], anchor="lm")
    _panel_button(draw, buttons, "close", "关闭", Hitbox(right - 52, 26, right, 52, 8),
                  scale, tokens, hover)


def _field_label(draw, label, y, right, scale, tokens):
    font = _font(round(12.5 * scale), chinese=True, bold=True)
    label = _fit_line(" ".join(label.split()), font, (right - 30) * scale)
    draw.text((30 * scale, y * scale), label, font=font, fill=tokens["text"], anchor="lm")


class ClarifyPanel:
    WIDTH = 396

    def __init__(self, questions: tuple[ClarifyQuestion, ...], explanation: str):
        self.questions = questions
        self.explanation = explanation
        self.fields = tuple(question.id for question in questions)
        self.values = dict.fromkeys(self.fields, "")
        self.active_field = next(iter(self.fields), None)

    def render(self, dpi=96, dark=False, *, hover=None, focused=True):
        tokens = DARK_TOKENS if dark else LIGHT_TOKENS
        scale = dpi_scale(dpi) * SUPERSAMPLE
        font = _font(round(12 * scale), chinese=True)
        right = 394
        lines = _wrap(self.explanation, font, (right - 30) * scale)
        if len(lines) > 3:
            lines = lines[:2] + [_fit_line(lines[2] + "…", font, (right - 30) * scale)]
        y = 62 + len(lines) * 17 + 10
        actions = y + 58 * len(self.questions) + 4
        height = actions + 32 + 14 - SHADOW
        image = _glass_base(dark, dpi, self.WIDTH, height, 16).copy()
        panel = Hitbox(SHADOW, SHADOW, SHADOW + self.WIDTH, SHADOW + height, 16)
        controls = Image.new("RGBA", image.size)
        draw = ImageDraw.Draw(controls)
        buttons = {}
        _panel_title(draw, buttons, "补充关键信息", right, scale, tokens, hover, dot=True)
        for index, line in enumerate(lines):
            draw.text((30 * scale, (62 + 17 * index) * scale), line, font=font,
                      fill=tokens["muted"], anchor="lt")
        anchor = None
        for index, question in enumerate(self.questions, 1):
            _field_label(draw, f"{index}. {question.label}", y, right, scale, tokens)
            box = buttons[f"field:{question.id}"] = Hitbox(30, y + 11, right, y + 43, 10)
            active = self.active_field == question.id
            position = _draw_input_box(draw, box, scale, tokens, self.values[question.id],
                                       question.placeholder or "可选填，留空则按默认处理…",
                                       focused=focused and active)
            if active:
                anchor = position
            y += 58
        _panel_button(draw, buttons, "skip", "跳过，填初稿", Hitbox(30, actions, 156, actions + 32, 8),
                      scale, tokens, hover)
        _panel_button(draw, buttons, "submit", "合成并填入", Hitbox(248, actions, right, actions + 32, 8),
                      scale, tokens, hover, active=True, star=True)
        image.alpha_composite(controls)
        return GlassFrame(_finish(image), panel, buttons, dpi, anchor)


class SettingsPanel:
    WIDTH = 404
    API_FIELDS = ("api_base_url", "model", "api_key")

    def __init__(self, config: dict, *, saved_key=False, autostart_enabled=False):
        self.page = "main"
        scene = config.get("prompt_scene")
        self.prompt_scene = scene if scene in ("general", "coding", "writing") else "general"
        self.provider = config.get("provider") or "antigravity"
        model = config.get("model")
        self.builtin_model = DEFAULT_CONFIG["model"]
        if self.provider == "antigravity" and model is not None:
            self.builtin_model = model
        self.values = {"api_base_url": config.get("api_base_url") or "",
                       "model": (model or "") if self.provider == "openai_compatible" else "", "api_key": ""}
        self.saved_key = saved_key
        self.autostart_enabled = bool(autostart_enabled)
        self.only_in_antigravity = config.get("only_in_antigravity") is True
        self.dock_to_input = config.get("dock_to_input", True) is True
        self.clear_key = False
        self.status = ""
        self.status_failed = False
        self.testing = False
        self.active_field = next(iter(self.fields), None)

    @property
    def fields(self):
        return self.API_FIELDS if self.page == "models" and self.provider == "openai_compatible" else ()

    @property
    def preset(self):
        base, model = self.values["api_base_url"], self.values["model"]
        return next((key for key, _, url, name in API_PRESETS if base.rstrip("/") == url and model == name),
                    "custom")

    def settings(self):
        return {"provider": self.provider,
                "model": self.values["model"].strip() if self.provider == "openai_compatible" else self.builtin_model,
                "api_base_url": self.values["api_base_url"].strip()}

    def render(self, dpi=96, dark=False, *, hover=None, focused=True):
        tokens = DARK_TOKENS if dark else LIGHT_TOKENS
        scale = dpi_scale(dpi) * SUPERSAMPLE
        right = 402
        height = (351 if self.fields else 261) if self.page == "models" else 312
        image = _glass_base(dark, dpi, self.WIDTH, height, 16).copy()
        panel = Hitbox(SHADOW, SHADOW, SHADOW + self.WIDTH, SHADOW + height, 16)
        controls = Image.new("RGBA", image.size)
        draw = ImageDraw.Draw(controls)
        buttons = {}
        anchor = None
        if self.page == "main":
            self._draw_main(draw, buttons, scale, tokens, hover, right)
        else:
            anchor = self._draw_models(draw, buttons, scale, tokens, hover, focused, right)
        image.alpha_composite(controls)
        return GlassFrame(_finish(image), panel, buttons, dpi, anchor)

    def _draw_main(self, draw, buttons, scale, tokens, hover, right):
        _panel_title(draw, buttons, "设置", right, scale, tokens, hover)
        name = "nav:models"
        box = buttons[name] = Hitbox(30, 58, right, 106, 10)
        _rounded(draw, box, scale, tokens["hover" if hover == name else "button"])
        if self.provider == "openai_compatible":
            summary = f"当前：直连 · {self.values['model'].strip() or '未填写'}"
        else:
            label = dict(BUILTIN_MODELS).get(self.builtin_model, self.builtin_model)
            summary = f"当前：内置 · {label}"
        draw.text((44 * scale, 73 * scale), "模型与加速设置", fill=tokens["text"],
                  font=_font(round(12.5 * scale), chinese=True, bold=True), anchor="lm")
        font = _font(round(11 * scale), chinese=True)
        draw.text((44 * scale, 92 * scale), _fit_line(summary, font, (right - 78) * scale),
                  fill=tokens["muted"], font=font, anchor="lm")
        _stroke(draw, ((378, 77), (383, 82), (378, 87)), scale, tokens["muted"])
        draw.line((30 * scale, 114 * scale, right * scale, 114 * scale),
                  fill=tokens["divider"], width=round(scale))
        for index, (scene, label) in enumerate(PROMPT_SCENES):
            x = 30 + 126 * index
            _panel_button(draw, buttons, f"scene:{scene}", label, Hitbox(x, 123, x + 120, 155, 10),
                          scale, tokens, hover, active=self.prompt_scene == scene, dot=True)
        _panel_button(draw, buttons, "dock:input", "吸附输入框", Hitbox(30, 163, 213, 195, 8),
                      scale, tokens, hover, active=self.dock_to_input, dot=True)
        _panel_button(draw, buttons, "dock:free", "自由移动", Hitbox(219, 163, right, 195, 8),
                      scale, tokens, hover, active=not self.dock_to_input, dot=True)
        _panel_button(draw, buttons, "autostart", "开机自动启动", Hitbox(30, 203, 176, 235, 8),
                      scale, tokens, hover, active=self.autostart_enabled, dot=True)
        _panel_button(draw, buttons, "only_in_antigravity", "仅在 Antigravity 窗口显示",
                      Hitbox(182, 203, right, 235, 8), scale, tokens, hover,
                      active=self.only_in_antigravity, dot=True)
        _panel_button(draw, buttons, "open_rules", "打开提示词规则文件 (prompt_rules.md)",
                      Hitbox(30, 243, right, 275, 8), scale, tokens, hover)
        self._draw_status(draw, scale, tokens, right, 292, self.status, self.status_failed)

    def _draw_models(self, draw, buttons, scale, tokens, hover, focused, right):
        _panel_title(draw, buttons, "模型与加速设置", right, scale, tokens, hover, x=98)
        _panel_button(draw, buttons, "nav:main", "< 返回", Hitbox(30, 26, 86, 52, 8), scale, tokens, hover)
        for left, provider, label in ((30, "antigravity", "Antigravity 内置模型 (免Key)"),
                                      (219, "openai_compatible", "直连外部 API (秒回)")):
            _panel_button(draw, buttons, f"provider:{provider}", label, Hitbox(left, 60, left + 183, 92, 10),
                          scale, tokens, hover, active=self.provider == provider)
        anchor = None
        if self.fields:
            anchor = self._draw_api_fields(draw, buttons, scale, tokens, hover, focused, right)
        else:
            for index, (slug, label) in enumerate(BUILTIN_MODELS):
                x, y = 30 + index % 2 * 189, 106 + index // 2 * 43
                _panel_button(draw, buttons, f"builtin:{slug}", label, Hitbox(x, y, x + 183, y + 36, 8),
                              scale, tokens, hover, active=self.builtin_model == slug, dot=True)
        actions = 316 if self.fields else 218
        status = "正在测试连接…" if self.testing else self.status
        self._draw_status(draw, scale, tokens, right, actions - 15, status, self.status_failed and not self.testing)
        _panel_button(draw, buttons, "test", "测试中…" if self.testing else "测试连接",
                      Hitbox(30, actions, 156, actions + 32, 8), scale, tokens, hover, enabled=not self.testing)
        _panel_button(draw, buttons, "save_settings", "保存设置", Hitbox(262, actions, right, actions + 32, 8),
                      scale, tokens, hover, active=True)
        return anchor

    @staticmethod
    def _draw_status(draw, scale, tokens, right, y, status, failed):
        if status:
            font = _font(round(12 * scale), chinese=True)
            ink = tokens["close_ink" if failed else "star"]
            draw.ellipse(Hitbox(30, y - 3, 36, y + 3).rect(scale), fill=ink)
            draw.text((43 * scale, y * scale), _fit_line(status, font, (right - 43) * scale),
                      font=font, fill=tokens["text"], anchor="lm")

    def _draw_api_fields(self, draw, buttons, scale, tokens, hover, focused, right):
        selected = self.preset
        for index, (key, label, _, _) in enumerate(API_PRESETS):
            left = 30 + index * 75
            _panel_button(draw, buttons, f"preset:{key}", label, Hitbox(left, 102, left + 72, 128, 8),
                          scale, tokens, hover, active=selected == key)
        anchor = None
        saved = self.saved_key and not self.clear_key
        labels = ("接口地址 (Base URL)", "模型名称 (Model)", "API 密钥 (系统加密)")
        hints = ("https://", "输入服务商的模型名称", "已加密保存" if saved else "输入 API 密钥")
        for index, (field, label, placeholder) in enumerate(zip(self.API_FIELDS, labels, hints)):
            y = 143 + 52 * index
            _field_label(draw, label, y, right, scale, tokens)
            password = field == "api_key"
            edge = right - 54 if password else right
            box = buttons[f"field:{field}"] = Hitbox(30, y + 10, edge, y + 42, 10)
            active = self.active_field == field
            position = _draw_input_box(draw, box, scale, tokens, self.values[field], placeholder,
                                       focused=focused and active, password=password)
            if active:
                anchor = position
            if password:
                _panel_button(draw, buttons, "clear_key", "清除", Hitbox(edge + 6, y + 10, right, y + 42, 8),
                              scale, tokens, hover, enabled=saved or bool(self.values[field]))
        return anchor


class BookmarkPanel:
    SEARCH = Hitbox(30, 58, 358, 90, 10)
    VISIBLE_ROWS = 4
    ROW_PITCH = 56
    LIST_TOP = 98

    def __init__(self, items: list[BookmarkItem], history: list[HistoryItem] | None = None):
        self.tab = "bookmarks"
        self.history = list(history or ())
        self.query = ""
        self.scroll_offset = 0
        self.status = ""
        self.set_items(items)

    def set_items(self, items):
        self.items = items
        self.matches = search_bookmarks(self.query, items)
        self.scroll(0)

    def set_query(self, query):
        self.query = query
        self.scroll_offset = 0
        self.matches = search_bookmarks(query, self.items)

    def scroll(self, rows):
        maximum = max(0, len(self.matches) - self.VISIBLE_ROWS)
        self.scroll_offset = min(max(0, self.scroll_offset + rows), maximum)

    def render(self, dpi=96, dark=False, *, hover=None, focused=True):
        tokens = DARK_TOKENS if dark else LIGHT_TOKENS
        scale = dpi_scale(dpi) * SUPERSAMPLE
        bottom = self.LIST_TOP + self.ROW_PITCH * self.VISIBLE_ROWS - 6
        image = _glass_base(dark, dpi, TOAST_WIDTH, bottom, 16).copy()
        panel = Hitbox(14, 14, 14 + TOAST_WIDTH, 14 + bottom, 16)
        buttons = {"save": Hitbox(208, 26, 300, 52, 8), "close": Hitbox(306, 26, 358, 52, 8)}
        controls = Image.new("RGBA", image.size)
        draw = ImageDraw.Draw(controls)
        for key, label, box in (("bookmarks", "收藏模板", Hitbox(28, 26, 108, 52, 8)),
                                ("history", "最近改写", Hitbox(114, 26, 200, 52, 8))):
            _panel_button(draw, buttons, f"tab:{key}", label, box, scale, tokens, hover, active=self.tab == key)
        for name, label in (("save", "+ 存当前草稿"), ("close", "关闭")):
            box = buttons[name]
            _rounded(draw, box, scale, tokens["hover" if hover == name else "button"])
            _center_text(draw, label, ((box.left + box.right) / 2, 39), scale, tokens["text"], size=12)
        anchor = None
        if self.tab == "bookmarks":
            anchor = self._draw_search(draw, buttons, scale, tokens, hover, focused)
            self._draw_rows(draw, buttons, scale, tokens, hover, bottom)
        else:
            self._draw_history(draw, buttons, scale, tokens, hover, bottom)
        if self.status:
            font = _font(round(10 * scale), chinese=True)
            status = _fit_line(self.status, font, 328 * scale)
            draw.text((30 * scale, (bottom + 7) * scale), status, font=font,
                      fill=tokens["text"], anchor="lm")
        image.alpha_composite(controls)
        return GlassFrame(_finish(image), panel, buttons, dpi, anchor)

    def _draw_history(self, draw, buttons, scale, tokens, hover, bottom):
        font = _font(round(11 * scale), chinese=True)
        draw.text((30 * scale, 74 * scale), "点击条目立即填入，支持收藏或复制", font=font,
                  fill=tokens["muted"], anchor="lm")
        if not self.history:
            _center_text(draw, "最近还没有改写记录", (194, (self.LIST_TOP + bottom) / 2),
                         scale, tokens["muted"], size=13)
            return
        title_font = _font(round(12.5 * scale), chinese=True, bold=True)
        for index, item in enumerate(self.history[:MAX_HISTORY]):
            y = self.LIST_TOP + 43 * index
            name = f"hist:{item.id}"
            row = Hitbox(30, y, 358, y + 39, 10)
            _rounded(draw, row, scale, tokens["hover" if hover == name else "button"])
            for text, offset, text_font, ink in ((item.optimized, 11, title_font, tokens["text"]),
                                                (item.original, 28, font, tokens["muted"])):
                preview = _fit_line(" ".join(text.split()), text_font, 194 * scale)
                draw.text((41 * scale, (y + offset) * scale), preview, font=text_font, fill=ink, anchor="lm")
            names = [f"{action}:{item.id}" for action in ("hsave", "hcopy", "hdel")]
            for action, left, right in zip(names, (241, 269, 320), (265, 316, 348)):
                box = buttons[action] = Hitbox(left, y + 7, right, y + 32, 7)
                if hover == action:
                    _rounded(draw, box, scale, tokens["close_hover" if action == names[2] else "hover"])
            _center_text(draw, "☆", (253, y + 19.5), scale, tokens["star"], size=14)
            _center_text(draw, "复制", (292.5, y + 19.5), scale, tokens["text"], size=11)
            _cross(draw, (334, y + 19.5), scale, tokens["close_ink" if hover == names[2] else "muted"])
            buttons[name] = row

    def _draw_search(self, draw, buttons, scale, tokens, hover, focused):
        anchor = _draw_input_box(draw, self.SEARCH, scale, tokens, self.query, "输入关键词筛选模板…",
                                 focused=focused, left=62, right=326)
        ink = tokens["muted"]
        draw.ellipse(tuple(round(v * scale) for v in (41, 68, 50, 77)), outline=ink, width=round(1.3 * scale))
        _stroke(draw, ((49, 76), (53, 80)), scale, ink)
        if self.query:
            clear = buttons["clear_search"] = Hitbox(330, 62, 354, 86, 8)
            if hover == "clear_search":
                _rounded(draw, clear, scale, tokens["hover"])
            _cross(draw, (342, 74), scale, tokens["text"] if hover == "clear_search" else ink)
        buttons["search"] = self.SEARCH
        return anchor

    def _draw_rows(self, draw, buttons, scale, tokens, hover, bottom):
        if not self.matches:
            _center_text(draw, "暂无匹配的收藏模板", (194, (self.LIST_TOP + bottom) / 2),
                         scale, tokens["muted"], size=13)
            return
        title_font = _font(round(13 * scale), chinese=True, bold=True)
        content_font = _font(round(11.5 * scale), chinese=True)
        for index, item in enumerate(self.matches[self.scroll_offset:self.scroll_offset + self.VISIBLE_ROWS]):
            y = self.LIST_TOP + self.ROW_PITCH * index
            row_name, delete_name = f"item:{item.id}", f"del:{item.id}"
            row = Hitbox(30, y, 350, y + 50, 10)
            delete = buttons[delete_name] = Hitbox(320, y + 13, 344, y + 37, 8)
            buttons[row_name] = row
            _rounded(draw, row, scale, tokens["hover" if hover in (row_name, delete_name) else "button"])
            title = _fit_line(" ".join(item.title.split()), title_font, 270 * scale)
            preview = _fit_line(" ".join(item.content.split()), content_font, 270 * scale)
            draw.text((42 * scale, (y + 16) * scale), title, font=title_font,
                      fill=tokens["text"], anchor="lm")
            draw.text((42 * scale, (y + 34) * scale), preview, font=content_font,
                      fill=tokens["muted"], anchor="lm")
            if hover == delete_name:
                _rounded(draw, delete, scale, tokens["close_hover"])
            _cross(draw, (332, y + 25), scale, tokens["close_ink" if hover == delete_name else "muted"])
        if len(self.matches) > self.VISIBLE_ROWS:
            span = bottom - self.LIST_TOP
            length = max(18, span * self.VISIBLE_ROWS / len(self.matches))
            offset = (span - length) * self.scroll_offset / (len(self.matches) - self.VISIBLE_ROWS)
            top = self.LIST_TOP + offset
            _rounded(draw, Hitbox(355, top, 358, top + length, 1.5), scale,
                     _with_alpha(tokens["muted"], .65))
