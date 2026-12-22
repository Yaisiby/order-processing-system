#!/usr/bin/env python3
"""初始化演示数据：密钥文件、示例商品、占位图、管理员口令。

用法：python3 tools/init_demo.py
已有的文件不会被覆盖（重复执行是安全的）。
"""
import json
import os
import secrets
import sys

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
IMG = os.path.join(ROOT, "static", "img")
THUMB = os.path.join(ROOT, "static", "thumb")

DEMO = [
    ("示例亚克力立牌", "立牌", 25),
    ("示例亚克力立牌", "立牌", 28),
    ("示例徽章", "吧唧", 8),
    ("示例徽章", "吧唧", 8),
    ("示例色纸", "色纸", 15),
    ("示例明信片", "小卡", 6),
    ("示例挂件", "挂件", 18),
    ("示例票根", "镭射票", 12),
]
COLORS = [(238, 240, 245), (232, 236, 243), (244, 239, 234), (236, 240, 236),
          (240, 234, 240), (234, 238, 242), (243, 240, 233), (236, 238, 246)]


def _font(size):
    for p in ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def make_image(path, label, color):
    w, h = 800, 800
    im = Image.new("RGB", (w, h), color)
    d = ImageDraw.Draw(im)
    d.rectangle([24, 24, w - 24, h - 24], outline=(198, 202, 210), width=2)
    f = _font(64)
    d.text((w // 2, h // 2), label, font=f, fill=(96, 102, 114), anchor="mm")
    im.save(path, "JPEG", quality=82, optimize=True)


def main():
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(IMG, exist_ok=True)
    os.makedirs(THUMB, exist_ok=True)

    keyfile = os.path.join(DATA, ".dbkey")
    if not os.path.exists(keyfile):
        with open(keyfile, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(keyfile, 0o600)
        print("写入 data/.dbkey")

    passfile = os.path.join(ROOT, "pass.txt")
    if not os.path.exists(passfile):
        pw = "demo-" + secrets.token_hex(4)
        with open(passfile, "w") as f:
            f.write(pw)
        os.chmod(passfile, 0o600)
        print("管理员口令：" + pw)

    prod_file = os.path.join(DATA, "products.json")
    if not os.path.exists(prod_file):
        items = []
        for i, (name, cat, price) in enumerate(DEMO, 1):
            fn = "demo%02d.jpg" % i
            make_image(os.path.join(IMG, fn), "%s %d" % (cat, i), COLORS[(i - 1) % len(COLORS)])
            items.append({
                "id": i, "title": "%s%d款" % (name, i), "subtitle": "", "price": price,
                "orig_price": None, "stock": 10, "deadline": "", "deadline_ts": 0,
                "images": [fn], "spec_label": "规格", "specs": [], "bullets": [],
                "desc": "", "tag": "", "cat": cat,
            })
        with open(prod_file, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=1)
        print("写入 8 款示例商品")

    os.system("%s %s" % (sys.executable, os.path.join(ROOT, "tools", "mkthumbs.py")))


if __name__ == "__main__":
    main()
