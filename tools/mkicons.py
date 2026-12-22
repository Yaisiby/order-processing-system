#!/usr/bin/env python3
"""站点图标：favicon.ico / icon-192.png / apple-touch-icon.png / og.png。

设计：白底、黑色 S 字母标（URW NimbusSans-Bold），细横线托底。
不用渐变、不用发光。12-18 生成。
"""
import os
from PIL import Image, ImageDraw, ImageFont

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
F_BOLD = "/usr/share/fonts/opentype/urw-base35/NimbusSans-Bold.otf"
F_CJK = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
INK = (17, 17, 17)
BG = (255, 255, 255)


def mark(size, pad_ratio=0.20, rounded=False):
    """方形 S 标。"""
    S = size * 4  # 4x 超采样
    im = Image.new("RGB", (S, S), BG)
    d = ImageDraw.Draw(im)
    f = ImageFont.truetype(F_BOLD, int(S * (1 - 2 * pad_ratio) * 1.02))
    bb = d.textbbox((0, 0), "S", font=f)
    w, h = bb[2] - bb[0], bb[3] - bb[1]
    x = (S - w) / 2 - bb[0]
    y = (S - h) / 2 - bb[1]
    d.text((x, y), "S", font=f, fill=INK)
    # 底部细横线
    lw = max(2, int(S * 0.018))
    lx0, lx1 = int(S * 0.30), int(S * 0.70)
    ly = int(S * 0.845)
    d.rectangle([lx0, ly, lx1, ly + lw], fill=INK)
    im = im.resize((size, size), Image.LANCZOS)
    if rounded:
        mask = Image.new("L", (size * 4, size * 4), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, size * 4 - 1, size * 4 - 1], radius=int(size * 4 * 0.22), fill=255)
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        out.paste(im, (0, 0), mask.resize((size, size), Image.LANCZOS))
        return out
    return im


def og():
    W, H = 1200, 630
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    fs = ImageFont.truetype(F_BOLD, 132)
    fc = ImageFont.truetype(F_CJK, 40)
    fsub = ImageFont.truetype(F_CJK, 30)
    # 左：S 标
    m = mark(200)
    im.paste(m, (96, 112))
    # 右：字标
    d.text((336, 128), "义卖预订", font=fs, fill=INK)
    d.rectangle([96, 372, 96 + 1008, 375], fill=INK)
    d.text((96, 404), "义卖预订", font=fc, fill=INK)
    d.text((96, 466), "线上预订登记 · 现场取货结算", font=fsub, fill=(91, 97, 104))
    return im


def main():
    os.makedirs(STATIC, exist_ok=True)
    for size, name, rnd in ((512, "icon-512.png", True), (192, "icon-192.png", True),
                            (180, "apple-touch-icon.png", False)):
        mark(size, rounded=rnd).save(os.path.join(STATIC, name))
    # favicon.ico 多尺寸
    ico = mark(256)
    ico.save(os.path.join(STATIC, "favicon.ico"),
             sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
    og().save(os.path.join(STATIC, "og.png"), optimize=True)
    print("done")


if __name__ == "__main__":
    main()
