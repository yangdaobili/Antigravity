"""Render the Windows icon and README preview from the capsule's glass UI."""

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from prompt_capsule import backend, glass_ui


def make_icon(path: Path) -> None:
    icon = Image.new("RGBA", (256, 256))
    mask = Image.new("L", icon.size)
    ImageDraw.Draw(mask).rounded_rectangle((8, 8, 247, 247), radius=56, fill=255)
    panel = Image.new("RGBA", icon.size)
    draw = ImageDraw.Draw(panel)
    for y in range(256):
        draw.line((0, y, 255, y), fill=(37 - y // 10, 48 - y // 9, 76 - y // 7))
    icon.paste(panel, mask=mask)
    draw = ImageDraw.Draw(icon)
    draw.rounded_rectangle((8, 8, 247, 247), radius=56, outline="#66769A", width=3)
    draw.rounded_rectangle((14, 14, 241, 241), radius=50, outline="#303D5A", width=2)
    points = [(128, 49), (148, 108), (207, 128), (148, 148),
              (128, 207), (108, 148), (49, 128), (108, 108)]
    glow = Image.new("RGBA", icon.size)
    ImageDraw.Draw(glow).polygon(points, fill=(155, 184, 255, 120))
    icon.alpha_composite(glow.filter(ImageFilter.GaussianBlur(17)))
    ImageDraw.Draw(icon).polygon(points, fill="#9BB8FF")
    icon.save(path, sizes=[(size, size) for size in (16, 32, 48, 64, 128, 256)])


def make_preview(path: Path) -> None:
    dpi = 120
    scale = glass_ui.dpi_scale(dpi)
    canvas = Image.new("RGBA", (1920, 1080), "#101521")
    draw = ImageDraw.Draw(canvas)
    title = glass_ui._font(54, chinese=True, bold=True)
    heading = glass_ui._font(30, chinese=True, bold=True)
    label = glass_ui._font(22, chinese=True)
    draw.text((70, 46), "提示词胶囊", font=title, fill="#F0F4FF", anchor="lt")
    draw.text((74, 114), "PromptCapsule v0.2.0 · Windows", font=label, fill="#9BB8FF", anchor="lt")

    toast = glass_ui.ToastBubble(
        "明确了文案任务、读者与输出格式。\n增加了正文的篇幅要求。",
        copy_text="为首次购买的读者写一篇产品介绍，提供标题和 150 字以内的正文。",
        can_bookmark=True,
    )
    settings = glass_ui.SettingsPanel(backend.DEFAULT_CONFIG)
    themes = (
        (70, True, "深色主题", "#202B42", "#718FB5", "#F1F5FF", "#BFCDE7"),
        (980, False, "浅色主题", "#E6EDFB", "#90B1EA", "#18304F", "#3F577A"),
    )
    for left, dark, name, background, accent, ink, secondary in themes:
        card = Image.new("RGBA", (870, 856), background)
        color = tuple(bytes.fromhex(accent[1:]))
        spotlight = Image.new("RGBA", card.size)
        ImageDraw.Draw(spotlight).ellipse((240, 70, 1050, 830), fill=(*color, 175))
        card.alpha_composite(spotlight.filter(ImageFilter.GaussianBlur(126)))

        card_draw = ImageDraw.Draw(card)
        card_draw.text((48, 35), name, font=heading, fill=ink, anchor="lt")
        card_draw.text((48, 123), "初始状态", font=label, fill=secondary, anchor="lm")
        card_draw.text((48, 195), "改写后", font=label, fill=secondary, anchor="lm")

        frames = (
            (glass_ui.render_capsule(dpi, dark), 98),
            (glass_ui.render_capsule(dpi, dark, undo_progress=1), 170),
            (toast.render(dpi, dark), 245),
            (settings.render(dpi, dark), 440),
        )
        # Keep the capsule's right edge fixed so the undo state expands to the left.
        right = 698
        for frame, top in frames:
            _, panel_top, panel_right, _ = frame.panel.rect(scale)
            card.alpha_composite(frame.image, (right - panel_right, top - panel_top))

        mask = Image.new("L", card.size)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, card.width - 1, card.height - 1), radius=38, fill=255)
        canvas.paste(card, (left, 174), mask)

    canvas.convert("RGB").save(path, optimize=True, dpi=(dpi, dpi))


def main() -> None:
    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    make_icon(assets / "icon.ico")
    make_preview(assets / "preview.png")


if __name__ == "__main__":
    main()
