#!/usr/bin/env python3
"""把 shop.db 里所有「已登记」订单批量排成四联标签 PDF。
每 4 单 = 1 页 A4，页单独 PDF + 合并整份 PDF，落到 LABEL_OUT_DIR。
用法: label_batch.py [stamp]
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from shop import dbx  # noqa: E402
DB = os.path.join(ROOT, "data", "shop.db")
TEMPLATE = os.path.join(ROOT, "data", "label_template.html")
PAYLOADS = os.path.join(ROOT, "data", "labels")
OUT_DIR = os.environ.get("LABEL_OUT_DIR", os.path.join(ROOT, "out", "labels"))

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


def mask_tel(v):
    """138****5678：中间 4 位打码。"""
    s = re.sub(r"\D", "", v or "")
    if len(s) == 11:
        return s[:3] + "****" + s[7:]
    if len(s) > 6:
        return s[:2] + "****" + s[-2:]
    return s


def _join_codes(codes):
    """连号合并成 YS1219-057~059；不连号用 / 连写。"""
    codes = [c for c in codes if c]
    if not codes:
        return ""
    pref = os.path.commonprefix(codes)
    cut = pref.rfind("-") + 1
    if cut > 0 and len(codes) > 1 and all(c.startswith(pref[:cut]) for c in codes):
        head = pref[:cut]
        tails = [c[len(head):] for c in codes]
        if all(t.isdigit() for t in tails) and len(set(tails)) == len(tails):
            nums = sorted(int(t) for t in tails)
            if nums == list(range(nums[0], nums[-1] + 1)):
                w = len(tails[0])
                return "%s%0*d~%0*d" % (head, w, nums[0], w, nums[-1])
        return head + "/".join(tails)
    return "/".join(codes)


def load_orders():
    """按取件码归并：购物车多款共用一把主码 → 合成一张标签，商品占多行。
    没有主码的老单（word 为空）各自独立。"""
    con = dbx.connect(DB)
    con.row_factory = dbx.Row()
    rows = con.execute(
        "select id,code,name,klass,contact,ptitle,spec,qty,unit_price,discount,note,word,created_at from reservations "
        "where status='已登记' order by id"
    ).fetchall()
    con.close()
    groups, order = {}, []
    for r in rows:
        item = r["ptitle"] or ""
        if r["spec"]:
            item += "（%s）" % r["spec"]
        key = r["word"] or ("#%s" % r["id"])
        if key not in groups:
            groups[key] = {
                "order": [], "code": r["word"] or "",
                "name": r["name"] or "", "klass": r["klass"] or "",
                "tel": mask_tel(r["contact"]), "note": r["note"] or "",
                "items": [], "ids": [], "total": 0.0,
                "odate": "", "otime": "", "_ts": None,
            }
            order.append(key)
        g = groups[key]
        ts = r["created_at"] or ""
        if ts and (g["_ts"] is None or ts < g["_ts"]):
            g["_ts"] = ts
        g["order"].append(r["code"] or "")
        g["ids"].append(r["id"])
        qty = r["qty"] or 1
        unit = r["unit_price"] or 0
        g["items"].append([item, str(qty), "¥%.2f" % unit])
        g["total"] += unit * qty - (r["discount"] or 0)
    out = []
    for k in order:
        g = groups[k]
        g["order"] = _join_codes(g["order"])
        g["total"] = "¥%.2f" % g["total"]
        ts = g.pop("_ts") or ""
        if " " in ts:
            g["odate"], g["otime"] = ts.split(" ", 1)
        elif ts:
            g["odate"] = ts
        out.append(g)
    return out


def main():
    stamp = sys.argv[1] if len(sys.argv) > 1 else time.strftime("%Y%m%d-%H%M%S")
    orders = load_orders()
    pages = [orders[i:i + 4] for i in range(0, len(orders), 4)]
    os.makedirs(PAYLOADS, exist_ok=True)
    pdir = os.path.join(OUT_DIR, "batch-%s" % stamp)
    os.makedirs(pdir, exist_ok=True)

    payload = os.path.join(PAYLOADS, "batch-%s.json" % stamp)
    with open(payload, "w", encoding="utf-8") as f:
        json.dump({"stamp": stamp, "count": len(orders), "labels": orders}, f,
                  ensure_ascii=False, indent=1)

    from playwright.sync_api import sync_playwright

    files = []
    with sync_playwright() as p:
        b = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        pg = b.new_page(viewport={"width": 1100, "height": 1400})
        for n, page in enumerate(pages, 1):
            labels = page + [{} for _ in range(4 - len(page))]
            out_pdf = os.path.join(pdir, "page-%02d.pdf" % n)
            pg.goto("file://" + TEMPLATE)
            pg.evaluate(FILL_JS, labels)
            pg.pdf(path=out_pdf, format="A4", print_background=True,
                   margin={"top": "0", "right": "0", "bottom": "0", "left": "0"},
                   prefer_css_page_size=True)
            files.append(out_pdf)
        b.close()

    merged = os.path.join(OUT_DIR, "四联标签_%d单_%d页_%s.pdf" % (len(orders), len(pages), stamp))
    r = subprocess.run(["pdfunite"] + files + [merged], capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr, file=sys.stderr)
        sys.exit(1)
    # ASCII 别名：中文文件名在部分手机浏览器/微信里 percent-encode 会 404
    shutil.copy2(merged, os.path.join(OUT_DIR, "latest.pdf"))
    alias_dir = os.path.join(OUT_DIR, "batch-latest")
    shutil.rmtree(alias_dir, ignore_errors=True)
    shutil.copytree(pdir, alias_dir)

    print(json.dumps({"ok": True, "orders": len(orders), "pages": len(pages),
                      "merged": merged, "dir": pdir, "payload": payload}, ensure_ascii=False))


if __name__ == "__main__":
    main()
