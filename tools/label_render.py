#!/usr/bin/env python3
"""订单标签 → PDF。读 data/labels/<x>.json，填进 data/label_template.html，无头 chromium 打印成 A4 PDF。
用法: label_render.py <payload.json> <out.pdf>
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TEMPLATE = os.path.join(ROOT, "data", "label_template.html")

FILL_JS = r"""
(labels) => {
  const nodes = [...document.querySelectorAll('.sheet .label')];
  nodes.forEach((lab, i) => {
    const d = labels[i] || {};
    const set = (aria, val) => {
      const el = lab.querySelector('[aria-label="' + aria + '"]');
      if (el) el.value = val == null ? '' : String(val);
    };
    set('订单编号', d.order);
    set('中文取件码', d.code);
    set('登记姓名', d.name);
    set('所在班级', d.klass);
    set('联系电话', d.tel);
    set('下单日期', d.odate);
    set('下单时间', d.otime);
    set('内部备注', d.note);
    set('合计金额', d.total);
    const rows = lab.querySelector('.itemRows');
    let items = Array.isArray(d.items) ? d.items.filter(r => r && (r[0] || r[1])) : [];
    const want = Math.max(1, Math.min(items.length, 14));
    while (rows.children.length > want) rows.removeChild(rows.lastElementChild);
    while (rows.children.length < want) {
      const r = document.createElement('div');
      r.className = 'item-row';
      r.innerHTML = '<input type="text" aria-label="商品名称"><input class="qty" type="text" aria-label="商品数量"><input class="price" type="text" aria-label="商品单价">';
      rows.appendChild(r);
    }
    [...rows.children].forEach((row, k) => {
      const it = items[k] || ['', '', ''];
      const a = row.querySelector('[aria-label="商品名称"]');
      const b = row.querySelector('[aria-label="商品数量"]');
      const c = row.querySelector('[aria-label="商品单价"]');
      if (a) a.value = it[0] == null ? '' : String(it[0]);
      if (b) b.value = it[1] == null ? '' : String(it[1]);
      if (c) c.value = it[2] == null ? '' : String(it[2]);
    });
    // 长商品名自动缩字，避免输入框里被裁掉
    lab.querySelectorAll('.item-row input, .total-row input, .field input').forEach(el => {
      let px = parseFloat(getComputedStyle(el).fontSize);
      const min = px * 0.7;
      while (el.scrollWidth > el.clientWidth + 1 && px > min) {
        px -= 0.4;
        el.style.fontSize = px + 'px';
      }
    });
  });
  return nodes.length;
}
"""


def main():
    payload_path, out_path = sys.argv[1], sys.argv[2]
    with open(payload_path, encoding="utf-8") as f:
        data = json.load(f)
    labels = (data.get("labels") or [])
    if len(labels) < 4:
        labels = labels + [{} for _ in range(4 - len(labels))]
    labels = labels[:4]

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        pg = b.new_page(viewport={"width": 1100, "height": 1400})
        pg.goto("file://" + TEMPLATE)
        pg.evaluate(FILL_JS, labels)
        pg.pdf(path=out_path, format="A4", print_background=True,
               margin={"top": "0", "right": "0", "bottom": "0", "left": "0"},
               prefer_css_page_size=True)
        b.close()
    print(json.dumps({"ok": True, "out": out_path, "bytes": os.path.getsize(out_path)}))


if __name__ == "__main__":
    main()
