#!/usr/bin/env python3
"""检查标签每页 4 张是否有溢出/裁切（改模板后跑一遍）。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import label_batch as lb

orders = lb.load_orders()
labels = [orders[i:i + 4] for i in range(0, len(orders), 4)]
worst = []

MEASURE = r"""
() => [...document.querySelectorAll('.sheet .label')].map((lab, i) => {
  const r = lab.getBoundingClientRect();
  const bad = [];
  lab.querySelectorAll('*').forEach(el => {
    const b = el.getBoundingClientRect();
    if (b.height === 0) return;
    if (b.bottom > r.bottom - 2 || b.right > r.right - 2) {
      bad.push((el.className || el.tagName) + ':' + Math.round(b.bottom - r.bottom));
    }
  });
  // 列内溢出 / 压到 footer：.body-grid 的子块伸到 footer 顶边以下也算失败
  const foot = lab.querySelector('.footer');
  const ftop = foot ? foot.getBoundingClientRect().top : Infinity;
  lab.querySelectorAll('.body-grid *').forEach(el => {
    const b = el.getBoundingClientRect();
    if (b.height > 0 && b.bottom > ftop + 0.5) {
      bad.push('OVERLAP ' + (el.className || el.tagName) + ':' + Math.round(b.bottom - ftop));
    }
  });
  const rec = lab.querySelector('.recipient');
  const rsc = rec ? rec.scrollHeight - rec.clientHeight : 0;
  if (rsc > 1) bad.push('column-overflow:' + rsc);
  return {i, client: lab.clientHeight, scroll: lab.scrollHeight, bad: bad.slice(0, 5)};
})
"""

from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    b = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    pg = b.new_page(viewport={"width": 1100, "height": 1400})
    for n, page in enumerate(labels, 1):
        pg.goto("file://" + lb.TEMPLATE)
        pg.evaluate(lb.FILL_JS, page + [{} for _ in range(4 - len(page))])
        res = pg.evaluate(MEASURE)
        for r in res:
            if r["scroll"] > r["client"] + 1 or r["bad"]:
                worst.append({"page": n, **r})
    b.close()

print(json.dumps({"pages": len(labels), "overflow": len(worst),
                  "detail": worst[:5]}, ensure_ascii=False))
