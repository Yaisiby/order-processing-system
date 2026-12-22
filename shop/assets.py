"""商品素材库：Shop 页用图的统一入口（上传 / 归类 / 挂到商品 / 设首图 / 删除）。"""
import os, hashlib, time
from flask import Blueprint, request, jsonify, send_from_directory, Response

from .store import Catalog, Shop, db
from .web import is_admin, STATIC, IMG_DIR, ALLOWED_EXT

bp = Blueprint("assets", __name__)
THUMB_DIR = os.path.join(IMG_DIR, ".thumb")
THUMB_W = 420

# 入库体积上限：手机 5000 万像素原图 ~10MB，统一压到 1MB 左右（长边≤3000）
KEEP_BYTES = 1_150_000
TARGET_BYTES = 1_020_000
MAX_EDGE = 3000
MIN_EDGE = 1600


def _compress(blob, ext):
    """大图压到 ~1MB：长边 ≤3000，JPEG 质量逐档降到达标为止。小图原样保留。"""
    if len(blob) <= KEEP_BYTES:
        return blob, ext
    try:
        import io
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(blob))
        im.draft("RGB", (MAX_EDGE * 2, MAX_EDGE * 2))   # JPEG 先按比例粗解码，省内存
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        long_edge = max(im.size)
        best = None
        edge = min(long_edge, MAX_EDGE)
        while edge >= MIN_EDGE:
            sc = edge / float(long_edge)
            if sc < 1:
                cur = im.resize((max(1, int(round(im.width * sc))),
                                 max(1, int(round(im.height * sc)))), Image.LANCZOS)
            else:
                cur = im
            for q in (88, 82, 76, 70):
                buf = io.BytesIO()
                cur.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
                b = buf.getvalue()
                if best is None or len(b) < len(best):
                    best = b
                if len(b) <= TARGET_BYTES:
                    return b, ".jpg"
            edge = int(edge * 0.85)
        if best and len(best) < len(blob):
            return best, ".jpg"
    except Exception:
        pass
    return blob, ext

SCHEMA = ("""CREATE TABLE IF NOT EXISTS assets(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file TEXT UNIQUE,
    orig TEXT DEFAULT '',
    bytes INTEGER DEFAULT 0,
    sha TEXT DEFAULT '',
    cat TEXT DEFAULT '',
    pid INTEGER DEFAULT 0,
    note TEXT DEFAULT '',
    created_at TEXT DEFAULT '')""")


def _db():
    c = db()
    c.execute(SCHEMA)
    c.commit()
    return c


def _used_map():
    """图片文件 → 引用它的商品 id 列表。"""
    m = {}
    for p in Catalog.all():
        for f in (p.get("images") or []):
            m.setdefault(str(f), []).append(int(p.get("id", 0)))
    return m


def _row(r, used):
    d = dict(r)
    d["used"] = used.get(d["file"], [])
    exist = os.path.exists(os.path.join(IMG_DIR, d["file"] or ""))
    d["missing"] = not exist
    d["thumb"] = ((".thumb/%s.webp" % os.path.splitext(d["file"])[0])
                  if os.path.exists(os.path.join(THUMB_DIR, os.path.splitext(d["file"])[0] + ".webp"))
                  else d["file"])
    return d


def _sync():
    """把商品图集里还没入库的图片补进素材表（edit 页后台上传的走的是另一条路）。"""
    c = _db()
    try:
        known = {r["file"] for r in c.execute("SELECT file FROM assets")}
        for p in Catalog.all():
            for f in (p.get("images") or []):
                if f in known:
                    continue
                path = os.path.join(IMG_DIR, str(f))
                if not os.path.exists(path):
                    continue
                c.execute(
                    "INSERT OR IGNORE INTO assets(file,orig,bytes,sha,cat,pid,note,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (f, f, os.path.getsize(path), "", p.get("cat", "") or "",
                     int(p.get("id", 0)), "", time.strftime("%Y-%m-%d %H:%M:%S")))
                known.add(f)
        c.commit()
    finally:
        c.close()


def _list():
    _sync()
    c = _db()
    try:
        rows = c.execute("SELECT * FROM assets ORDER BY id DESC").fetchall()
    finally:
        c.close()
    used = _used_map()
    items = [_row(r, used) for r in rows]
    # 排序（12-20 加）：未挂商品的最新在前；已挂的按商品 id 升序、图库内升序
    # —— 这样第二批 A/B/C/D 就是正序，不会倒着显示成 D/C/B/A
    def _k(a):
        pid = int(a.get("pid") or 0)
        return (0, 0, -int(a.get("id") or 0)) if not pid else (1, pid, int(a.get("id") or 0))
    items.sort(key=_k)
    return items


def _thumb(src_path, file):
    """生成 420px webp 缩略图；失败静默（前端回退原图）。"""
    try:
        from PIL import Image
        os.makedirs(THUMB_DIR, exist_ok=True)
        im = Image.open(src_path)
        im = im.convert("RGB")
        im.thumbnail((THUMB_W, THUMB_W * 3))
        out = os.path.join(THUMB_DIR, os.path.splitext(file)[0] + ".webp")
        im.save(out, "WEBP", quality=80, method=4)
    except Exception:
        pass


def _product_options():
    return [{"id": int(p.get("id", 0)), "title": p.get("title", ""),
             "cat": p.get("cat", "")} for p in Catalog.all()]


@bp.get("/assets")
def assets_page():
    if not is_admin():
        return Response("需要口令：/edit?pw=xxx 或 /admin?pw=xxx", 401, mimetype="text/plain")
    resp = send_from_directory(STATIC, "assets.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.get("/api/assets")
def api_assets():
    if not is_admin():
        return jsonify(ok=False, err="unauthorized"), 401
    items = _list()
    cfg = Shop.config()
    return jsonify(ok=True, items=items, products=_product_options(),
                   cats=cfg.get("categories") or [])


@bp.post("/api/asset/upload")
def api_asset_upload():
    if not is_admin():
        return jsonify(ok=False, err="unauthorized"), 401
    up = request.files.get("image")
    if not up or not up.filename:
        return jsonify(ok=False, err="没有文件"), 400
    ext = os.path.splitext(up.filename)[1].lower()
    if ext == ".jpeg":
        ext = ".jpg"
    if ext not in (".jpg", ".png", ".webp"):
        return jsonify(ok=False, err="只支持 jpg / png / webp"), 400
    blob = up.read()
    if not blob:
        return jsonify(ok=False, err="空文件"), 400
    blob, ext = _compress(blob, ext)
    sha = hashlib.sha256(blob).hexdigest()
    cat = (request.form.get("cat") or "").strip()[:20]
    try:
        pid = int(request.form.get("pid") or 0)
    except Exception:
        pid = 0
    note = (request.form.get("note") or "").strip()[:240]
    c = _db()
    try:
        hit = c.execute("SELECT * FROM assets WHERE sha=? LIMIT 1", (sha,)).fetchone()
        if hit:
            used = _used_map()
            return jsonify(ok=True, dup=True, item=_row(hit, used))
        name = sha[:16] + ext
        os.makedirs(IMG_DIR, exist_ok=True)
        path = os.path.join(IMG_DIR, name)
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(blob)
            _thumb(path, name)
        cur = c.execute(
            "INSERT INTO assets(file,orig,bytes,sha,cat,pid,note,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (name, up.filename[:120], len(blob), sha, cat, pid, note,
             time.strftime("%Y-%m-%d %H:%M:%S")))
        c.commit()
        r = c.execute("SELECT * FROM assets WHERE id=?", (cur.lastrowid,)).fetchone()
    finally:
        c.close()
    return jsonify(ok=True, item=_row(r, _used_map()))


@bp.post("/api/asset/update")
def api_asset_update():
    if not is_admin():
        return jsonify(ok=False, err="unauthorized"), 401
    d = request.get_json(silent=True) or {}
    try:
        aid = int(d.get("id") or 0)
    except Exception:
        aid = 0
    sets, args = [], []
    new_pid = None
    if "cat" in d:
        sets.append("cat=?"); args.append((d.get("cat") or "").strip()[:20])
    if "pid" in d:
        try:
            new_pid = int(d.get("pid") or 0)
            sets.append("pid=?"); args.append(new_pid)
        except Exception:
            pass
    if "note" in d:
        sets.append("note=?"); args.append((d.get("note") or "").strip()[:240])
    if not aid or not sets:
        return jsonify(ok=False, err="没有可改的字段"), 400
    c = _db()
    try:
        c.execute("UPDATE assets SET %s WHERE id=?" % ",".join(sets), args + [aid])
        c.commit()
        r = c.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone()
    finally:
        c.close()
    if not r:
        return jsonify(ok=False, err="素材不存在"), 404
    if new_pid is not None:
        _classify(r["file"], new_pid)
    return jsonify(ok=True, item=_row(r, _used_map()))


def _classify(f, pid):
    """素材改归类时同步商品图集：贴到目标商品（尾部追加），从其它商品摘掉；pid=0 即摘掉。"""
    items = Catalog.all()
    touched = False
    for p in items:
        imgs = list(p.get("images") or [])
        if int(p.get("id", 0)) == int(pid):
            if f not in imgs:
                p["images"] = imgs + [f]
                touched = True
        elif f in imgs:
            p["images"] = [x for x in imgs if x != f]
            touched = True
    if touched:
        Catalog.save(items)


def _edit_images(pid, fn):
    items = Catalog.all()
    for p in items:
        if int(p.get("id", 0)) == int(pid):
            old = list(p.get("images") or [])
            p["images"] = fn(old)
            Catalog.save(items)
            return p, old, p["images"]
    return None, None, None


@bp.post("/api/asset/attach")
def api_asset_attach():
    if not is_admin():
        return jsonify(ok=False, err="unauthorized"), 401
    d = request.get_json(silent=True) or {}
    try:
        aid = int(d.get("id") or 0)
        pid = int(d.get("pid") or 0)
    except Exception:
        return jsonify(ok=False, err="参数无效"), 400
    mode = d.get("mode") or "main"
    c = _db()
    try:
        a = c.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone()
    finally:
        c.close()
    if not a:
        return jsonify(ok=False, err="素材不存在"), 404
    f = a["file"]
    if mode == "remove":
        p, old, new = _edit_images(pid, lambda L: [x for x in L if x != f])
        if not p:
            return jsonify(ok=False, err="商品不存在"), 404
        return jsonify(ok=True, images=new)
    if mode == "main":
        p, old, new = _edit_images(pid, lambda L: [f] + [x for x in L if x != f])
    else:
        p, old, new = _edit_images(pid, lambda L: (L if f in L else L + [f]))
    if not p:
        return jsonify(ok=False, err="商品不存在"), 404
    if not a["pid"]:
        c = _db()
        try:
            c.execute("UPDATE assets SET pid=?, cat=CASE WHEN cat='' THEN ? ELSE cat END WHERE id=?",
                      (pid, p.get("cat", "") or "", aid))
            c.commit()
        finally:
            c.close()
    return jsonify(ok=True, images=new)


@bp.post("/api/asset/delete")
def api_asset_delete():
    if not is_admin():
        return jsonify(ok=False, err="unauthorized"), 401
    d = request.get_json(silent=True) or {}
    try:
        aid = int(d.get("id") or 0)
    except Exception:
        aid = 0
    c = _db()
    try:
        a = c.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone()
        if not a:
            return jsonify(ok=False, err="素材不存在"), 404
        c.execute("DELETE FROM assets WHERE id=?", (aid,))
        c.commit()
    finally:
        c.close()
    f = a["file"]
    # 从所有商品的图集里摘掉
    items = Catalog.all()
    touched = False
    for p in items:
        imgs = list(p.get("images") or [])
        if f in imgs:
            p["images"] = [x for x in imgs if x != f]
            touched = True
    if touched:
        Catalog.save(items)
    still = os.path.exists(os.path.join(IMG_DIR, f)) and (f in _used_map())
    if not still:
        for path in (os.path.join(IMG_DIR, f),
                     os.path.join(THUMB_DIR, os.path.splitext(f)[0] + ".webp")):
            try:
                os.unlink(path)
            except Exception:
                pass
    return jsonify(ok=True, deleted=aid)


@bp.get("/api/assets/orphans")
def api_assets_orphans():
    """列 static/img 里没入库、也没被任何商品引用的孤儿文件（只读）。"""
    if not is_admin():
        return jsonify(ok=False, err="unauthorized"), 401
    c = _db()
    try:
        known = {r["file"] for r in c.execute("SELECT file FROM assets")}
    finally:
        c.close()
    used = set(_used_map().keys()) | known
    out = []
    try:
        for n in sorted(os.listdir(IMG_DIR)):
            p = os.path.join(IMG_DIR, n)
            if os.path.isfile(p) and n not in used:
                out.append({"file": n, "bytes": os.path.getsize(p)})
    except Exception:
        pass
    return jsonify(ok=True, orphans=out)
