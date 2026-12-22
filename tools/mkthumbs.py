#!/usr/bin/env python3
"""列表页缩略图：static/img/* -> static/thumb/<同名>.jpg（宽 360，q75，按需补齐）。"""
import glob
import os
import sys

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMG = os.path.join(ROOT, "static", "img")
TH = os.path.join(ROOT, "static", "thumb")
MAXW = 360

os.makedirs(TH, exist_ok=True)
made = skipped = 0
for f in sorted(glob.glob(os.path.join(IMG, "*"))):
    name = os.path.basename(f)
    if os.path.splitext(name)[1].lower() not in (".jpg", ".jpeg", ".png", ".webp"):
        continue
    out = os.path.join(TH, os.path.splitext(name)[0] + ".jpg")
    if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(f):
        skipped += 1
        continue
    try:
        im = Image.open(f).convert("RGB")
        if im.width > MAXW:
            im = im.resize((MAXW, round(im.height * MAXW / im.width)), Image.LANCZOS)
        im.save(out, "JPEG", quality=75, optimize=True, progressive=True)
        made += 1
    except Exception as e:
        print("FAIL", name, e, file=sys.stderr)
print(f"made={made} skipped={skipped}")
