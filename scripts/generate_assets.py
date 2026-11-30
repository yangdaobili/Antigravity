"""Render the Windows icon and README preview from the capsule's glass UI."""

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from prompt_capsule import glass_ui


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
    canvas = Image.new("RGBA", (1920, 980), "#101521")
    draw = ImageDraw.Draw(canvas)
    title = glass_ui._font(54, chinese=True, bold=True)
    heading = glass_ui._font(30, chinese=True, bold=True)
    label = glass_ui._font(22, chinese=True)
    draw.text((70, 55), "提示词胶囊", font=title, fill="#F0F4FF")
    draw.text((74, 131), "PromptCapsule / Windows", font=label, fill="#9BB8FF")

    # Render the live controls at 200% DPI, including their transparent glass layers.
    toast = glass_ui.ToastBubble(
        "补全了写作任务与输出格式。\n请确认主题和目标读者。",
        copy_text="请根据主题和目标读者拟写文案。",
    )
    themes = (
        (70, True, "深色主题", "#202B42", "#718FB5", "#F1F5FF", "#BFCDE7"),
        (980, False, "浅色主题", "#E6EDFB", "#90B1EA", "#18304F", "#3F577A"),
    )
    for left, dark, name, background, accent, ink, secondary in themes:
        card = Image.new("RGBA", (870, 733), background)
        color = tuple(bytes.fromhex(accent[1:]))
        spotlight = Image.new("RGBA", card.size)
        ImageDraw.Draw(spotlight).ellipse((325, 110, 1070, 805), fill=(*color, 200))
        card.alpha_composite(spotlight.filter(ImageFilter.GaussianBlur(126)))
        mask = Image.new("L", card.size)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, 869, 732), radius=38, fill=255)
        canvas.paste(card, (left, 185), mask)
        draw.text((left + 48, 218), name, font=heading, fill=ink)
        draw.text((left + 48, 282), "初始状态", font=label, fill=secondary)
        draw.text((left + 48, 465), "改写后 · 撤销与改动说明", font=label, fill=secondary)
        capsule = glass_ui.render_capsule(192, dark).image
        expanded = glass_ui.render_capsule(192, dark, undo_progress=1).image
        bubble = toast.render(192, dark).image
        for frame, top in ((capsule, 315), (expanded, 497), (bubble, 606)):
            canvas.alpha_composite(frame, (left + 48 - 28, top))

    canvas.convert("RGB").save(path, optimize=True)


def main() -> None:
    assets = ROOT / "assets"
    assets.mkdir(exist_ok=True)
    make_icon(assets / "icon.ico")
    make_preview(assets / "preview.png")


if __name__ == "__main__":
    main()
