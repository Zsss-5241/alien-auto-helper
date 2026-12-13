# -*- coding: utf-8 -*-
"""生成全新原创软件图标（深空靛蓝圆角徽章 + 琥珀金自动闪电标）。"""

import os
from PIL import Image, ImageDraw


def generate_icon(ico_path: str, png_path: str = "") -> None:
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # 圆角底板
    margin = 14
    draw.rounded_rectangle(
        (margin, margin, size - margin, size - margin),
        radius=54,
        fill=(30, 41, 78, 255),
        outline=(79, 108, 214, 255),
        width=6,
    )
    # 内环高光
    draw.ellipse((46, 46, size - 46, size - 46), fill=(41, 56, 108, 255), outline=(96, 165, 250, 220), width=5)

    # 居中金色闪电符号（代表全自动快跑）
    bolt = [
        (140, 62),
        (92, 134),
        (126, 134),
        (114, 194),
        (166, 118),
        (132, 118),
    ]
    draw.polygon(bolt, fill=(250, 204, 21, 255))

    os.makedirs(os.path.dirname(ico_path), exist_ok=True)
    img.save(ico_path, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    if png_path:
        img.resize((64, 64), Image.Resampling.LANCZOS).save(png_path, format="PNG")


if __name__ == "__main__":
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    generate_icon(
        os.path.join(root, "assets", "app.ico"),
        os.path.join(root, "assets", "tray.png"),
    )
    print("Icon generated.")
