# -*- coding: utf-8 -*-
"""生成 Agent Mini 的 AM 图标（圆角方块 + 深色 AM），导出多尺寸 .ico"""
from PIL import Image, ImageDraw, ImageFont
import os

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agentmini.ico")
S = 512
BG = (242, 244, 248, 255)      # 浅灰蓝底
FG = (28, 34, 48, 255)         # 近黑的深色字
SHADOW = (28, 34, 48, 60)

img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# 圆角方块，圆角半径约 22%（接近 iOS/macOS 图标比例）
r = int(S * 0.22)
d.rounded_rectangle([0, 0, S - 1, S - 1], radius=r, fill=BG)

# 字号自适应：让 "AM" 宽度约占画布 66%
font_path = r"C:\Windows\Fonts\arialbd.ttf"
target_w = int(S * 0.66)
size = 10
font = ImageFont.truetype(font_path, size)
while size < S:
    f = ImageFont.truetype(font_path, size)
    bbox = d.textbbox((0, 0), "AM", font=f)
    if (bbox[2] - bbox[0]) >= target_w:
        font = f
        break
    size += 4
    font = f

bbox = d.textbbox((0, 0), "AM", font=font)
tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
x = (S - tw) / 2 - bbox[0]
y = (S - th) / 2 - bbox[1]

# 轻微投影，和附图那种描边感接近
d.text((x + 4, y + 6), "AM", font=font, fill=SHADOW)
d.text((x, y), "AM", font=font, fill=FG)

img.save(OUT, format="ICO",
         sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)])
img.resize((256, 256), Image.LANCZOS).save(OUT.replace(".ico", "_preview.png"))
# 手机"添加到主屏幕"用图（180×180，无圆角，系统会自己切）
img.resize((180, 180), Image.LANCZOS).save(
    os.path.join(os.path.dirname(OUT), "apple-touch-icon.png"))
print("saved:", OUT, os.path.getsize(OUT), "bytes")