"""订单标签：/admin/label 填 → 导出 PDF 落到 LABEL_OUT_DIR。"""
import json
import os
import subprocess
import sys
import time

from flask import Blueprint, Response, jsonify, request

from .web import _guard, is_admin, esc

bp = Blueprint("label", __name__, url_prefix="/admin/label")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "data", "label_template.html")
PAYLOADS = os.path.join(ROOT, "data", "labels")
OUT_DIR = os.environ.get("LABEL_OUT_DIR", os.path.join(ROOT, "out", "labels"))
RENDER = os.path.join(ROOT, "tools", "label_render.py")
PY = os.environ.get("PYTHON", sys.executable)
BASE_URL = os.environ.get("LABEL_BASE_URL", "/label-out/")

INJECT = r"""
<script>
(function(){
  var KEY = 'order-label-v2';
  var labelsEls = function(){ return [].slice.call(document.querySelectorAll('.sheet .label')); };
  function collect(){
    return labelsEls().map(function(lab){
      var q = function(a){ var e = lab.querySelector('[aria-label="'+a+'"]'); return e ? e.value : ''; };
      var items = [].slice.call(lab.querySelectorAll('.item-row')).map(function(r){
        var a = r.querySelector('[aria-label="商品名称"]'), b = r.querySelector('[aria-label="商品数量"]'), c = r.querySelector('[aria-label="商品单价"]');
        return [a ? a.value : '', b ? b.value : '', c ? c.value : ''];
      }).filter(function(p){ return (p[0]||'').trim() || (p[1]||'').trim() || (p[2]||'').trim(); });
      return {order:q('订单编号'), code:q('中文取件码'), name:q('登记姓名'), klass:q('所在班级'),
              tel:q('联系电话'), odate:q('下单日期'), otime:q('下单时间'),
              note:q('内部备注'), total:q('合计金额'), items:items};
    });
  }
  function apply(data){
    labelsEls().forEach(function(lab, i){
      var d = data[i] || {};
      var s = function(a, v){ var e = lab.querySelector('[aria-label="'+a+'"]'); if (e) e.value = v || ''; };
      s('订单编号', d.order); s('中文取件码', d.code); s('登记姓名', d.name);
      s('所在班级', d.klass); s('联系电话', d.tel); s('下单日期', d.odate); s('下单时间', d.otime); s('内部备注', d.note);
      s('合计金额', d.total);
      var rows = lab.querySelector('.itemRows');
      var items = (d.items && d.items.length) ? d.items : [['','',''],['','',''],['','',''],['','',''],['','','']];
      while (rows.children.length > items.length) rows.removeChild(rows.lastElementChild);
      while (rows.children.length < items.length) {
        var r = document.createElement('div'); r.className = 'item-row';
        r.innerHTML = '<input type="text" aria-label="商品名称"><input class="qty" type="text" aria-label="商品数量"><input class="price" type="text" aria-label="商品单价">';
        rows.appendChild(r);
      }
      [].slice.call(rows.children).forEach(function(row, k){
        var it = items[k] || ['','',''];
        var a = row.querySelector('[aria-label="商品名称"]'), b = row.querySelector('[aria-label="商品数量"]'), c = row.querySelector('[aria-label="商品单价"]');
        if (a) a.value = it[0] || ''; if (b) b.value = it[1] || ''; if (c) c.value = it[2] || '';
      });
    });
  }
  try { var saved = localStorage.getItem(KEY); if (saved) apply(JSON.parse(saved)); } catch (e) {}
  var timer = null;
  document.addEventListener('input', function(){
    clearTimeout(timer);
    timer = setTimeout(function(){ try { localStorage.setItem(KEY, JSON.stringify(collect())); } catch (e) {} }, 300);
  });
  var bar = document.querySelector('.toolbar > div:last-child');
  var btn = document.createElement('button');
  btn.textContent = '导出到服务器'; btn.id = 'saveSrv'; btn.type = 'button';
  var out = document.createElement('div');
  out.id = 'srvOut'; out.style.cssText = 'max-width:900px;margin:0 auto 10px;padding:0 18px;font-size:13px;line-height:1.6';
  if (bar) bar.appendChild(document.createTextNode(' ')); if (bar) bar.appendChild(btn);
  var tb = document.querySelector('.toolbar'); if (tb) tb.parentNode.insertBefore(out, tb.nextSibling);
  btn.addEventListener('click', function(){
    btn.disabled = true; out.textContent = '正在生成 PDF…';
    fetch('label/export', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({labels: collect()})})
      .then(function(r){ return r.text().then(function(t){ var j; try { j = JSON.parse(t); } catch(e){ throw new Error('HTTP ' + r.status + '：' + t.slice(0,200)); } return j; }); })
      .then(function(j){
        btn.disabled = false;
        if (!j.ok) { out.textContent = '导出失败：' + (j.err || JSON.stringify(j)); return; }
        out.innerHTML = '已导出：<a href="' + j.url + '" target="_blank" rel="noopener">' + j.url + '</a>';
      })
      .catch(function(e){ btn.disabled = false; out.textContent = '导出失败：' + e.message; });
  });
})();
</script>
"""


def _editor_html():
    with open(TEMPLATE, encoding="utf-8") as f:
        html = f.read()
    return html.replace("</body>", INJECT + "\n</body>")


@bp.get("")
@bp.get("/")
def label_page():
    g = _guard()
    if g:
        return g
    return Response(_editor_html(), mimetype="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-store"})


def _s(v, n=120):
    return str(v if v is not None else "")[:n]


@bp.post("/export")
def label_export():
    if not is_admin():
        return jsonify(ok=False, err="auth"), 401
    data = request.get_json(silent=True) or {}
    raw = data.get("labels") or []
    labels = []
    for d in raw[:4]:
        d = d if isinstance(d, dict) else {}
        items = []
        for it in (d.get("items") or [])[:14]:
            if isinstance(it, (list, tuple)) and len(it) >= 2:
                items.append([_s(it[0], 60), _s(it[1], 12),
                              _s(it[2] if len(it) > 2 else "", 16)])
        labels.append({"order": _s(d.get("order"), 40), "code": _s(d.get("code"), 30),
                       "name": _s(d.get("name"), 30), "klass": _s(d.get("klass"), 12),
                       "tel": _s(d.get("tel"), 20), "odate": _s(d.get("odate"), 20),
                       "otime": _s(d.get("otime"), 24), "note": _s(d.get("note"), 200),
                       "total": _s(d.get("total"), 20), "items": items})
    os.makedirs(PAYLOADS, exist_ok=True)
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    payload_path = os.path.join(PAYLOADS, "label-%s.json" % stamp)
    with open(payload_path, "w", encoding="utf-8") as f:
        json.dump({"labels": labels, "at": stamp}, f, ensure_ascii=False, indent=1)
    out_name = "四联标签_%s.pdf" % stamp
    out_path = os.path.join(OUT_DIR, out_name)
    try:
        r = subprocess.run([PY, RENDER, payload_path, out_path], capture_output=True,
                           text=True, timeout=90)
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, err="render: %s" % e), 500
    if r.returncode != 0 or not os.path.exists(out_path):
        return jsonify(ok=False, err=(r.stderr or r.stdout or "render failed")[-600:]), 500
    return jsonify(ok=True, url=BASE_URL + out_name, file=out_name,
                   bytes=os.path.getsize(out_path), at=stamp)
