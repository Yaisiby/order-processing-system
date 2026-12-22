"""商品页 / JSON API / 后台（台账 + 商品管理 + 店铺设置）。"""
import os, sys, csv, io, json, hmac, hashlib, time, uuid, re
import urllib.parse
from flask import (Blueprint, request, jsonify, send_from_directory, Response,
                   make_response, redirect, g, session)

from .store import (ROOT, Catalog, Ledger, Shop, Notices, reserve, reserve_cart, waitlist_add,
                    Waitlist, Wants, Coupons, admin_password, next_open,
                    specs_of, spec_price, _push, Visits, User, SMS,
                    mail_recipients, _mail_cells, Appeal, now)
from . import queue as qgate
from . import ratelimit as rl
from . import audit

bp = Blueprint("web", __name__)
STATIC = os.path.join(ROOT, "static")
IMG_DIR = os.path.join(STATIC, "img")
ALLOWED_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".webp": "image/webp"}


def _cookie():
    return hmac.new(admin_password().encode(), b"afu-shop-admin", hashlib.sha256).hexdigest()[:32]


def is_admin():
    pw = admin_password()
    return bool(pw) and hmac.compare_digest(request.cookies.get("shopadmin", ""), _cookie())


def base_url():
    """对外站点根地址。优先取环境变量 SITE_BASE_URL，否则按当前请求推。"""
    v = (os.environ.get("SITE_BASE_URL") or "").strip().rstrip("/")
    if v:
        return v
    try:
        return request.url_root.rstrip("/")
    except Exception:
        return ""


def _is_https():
    """直连 TLS 或经反代（X-Forwarded-Proto）都算 https。"""
    if request.is_secure:
        return True
    return (request.headers.get("X-Forwarded-Proto", "") or "").split(",")[0].strip().lower() == "https"


@bp.before_app_request
def _cookie_secure_flag():
    """session cookie 的 Secure 跟着本次请求的协议走：https 请求才发 Secure，http 内网访问照旧可用。"""
    try:
        from flask import current_app
        current_app.config["SESSION_COOKIE_SECURE"] = _is_https()
    except Exception:
        pass
    return None


def esc(s):
    return (str(s if s is not None else "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def money(n):
    try:
        return "%.2f" % float(n)
    except Exception:
        return "0"


def _klass_ok(klass):
    """班级：3 位数字，年级 1/2/3 + 班号 01-10（101…310）。"""
    import re
    return bool(re.fullmatch(r"[1-3](0[1-9]|10)", str(klass or "").strip()))


def _phone_ok(contact):
    """手机号：11 位，1 开头。"""
    import re
    return bool(re.fullmatch(r"1[3-9]\d{9}", str(contact or "").strip()))


def _static_v(rel):
    """静态资源版本号（按 mtime）——浏览器和 CDN 会缓存 shop.css，改了文件要换 URL。"""
    try:
        return str(int(os.path.getmtime(os.path.join(STATIC, rel))))
    except Exception:
        return "0"


@bp.after_app_request
def sec_headers(resp):
    """统一安全响应头（12-18 加）。"""
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Permissions-Policy",
                            "geolocation=(), microphone=(), camera=(), interest-cohort=()")
    p = request.path
    if p.startswith(("/admin", "/edit", "/assets", "/api/")):
        resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    return resp


@bp.after_app_request
def _prefix_links(resp):
    """挂在子路径前缀下时（X-Forwarded-Prefix），把后台的绝对链接和跳转补上前缀。
    否则 /admin 下的 href/action/redirect 都以 /admin 开头，反代到子路径后全被解析到根路径 → 一堆 404。"""
    pfx = (request.headers.get("X-Forwarded-Prefix") or "").rstrip("/")
    if not pfx:
        return resp
    loc = resp.headers.get("Location")
    if loc and loc.startswith("/") and not loc.startswith(pfx + "/") and not loc.startswith("//"):
        resp.headers["Location"] = pfx + loc
    ct = resp.headers.get("Content-Type", "")
    if "text/html" in ct and not resp.direct_passthrough:
        try:
            body = resp.get_data(as_text=True)
            new = re.sub(
                r"""(\b(?:href|action)\s*=\s*['"])(/(?:admin|assets|edit)(?=['"?#/]))""",
                lambda m: m.group(1) + pfx + m.group(2), body)
            if new != body:
                resp.set_data(new)
        except Exception:
            pass
    return resp


@bp.app_errorhandler(404)
def _err404(e):  # noqa: ARG001
    if request.path.startswith(("/s/", "/api/")):
        return jsonify(ok=False, err="not found"), 404
    home = ((request.headers.get("X-Forwarded-Prefix") or "").rstrip("/") + "/")
    body = (
        "<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>页面不存在</title><style>"
        "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "font:14px/1.6 -apple-system,'PingFang SC','Microsoft YaHei',sans-serif;color:#111;background:#fff}"
        ".b{max-width:320px;padding:24px;text-align:center}"
        "h1{font-size:17px;margin:0 0 6px}p{color:#5b6168;margin:0 0 16px}"
        "a{display:inline-block;border:1px solid #111;padding:7px 18px;color:#111;text-decoration:none}"
        "a:hover{background:#111;color:#fff}</style></head><body><div class=b>"
        "<h1>页面不存在</h1><p>链接可能已失效，或商品已下架。</p>"
        "<a href='%s'>返回商品列表</a></div></body></html>" % esc(home)
    )
    return Response(body, 404, mimetype="text/html; charset=utf-8")


@bp.app_errorhandler(500)
def _err500(e):  # noqa: ARG001
    import traceback
    print("[500] %s %s\n%s" % (request.method, request.path, traceback.format_exc()),
          file=sys.stderr, flush=True)
    if request.path.startswith(("/s/", "/api/")):
        return jsonify(ok=False, err="服务器内部错误"), 500
    home = ((request.headers.get("X-Forwarded-Prefix") or "").rstrip("/") + "/")
    body = (
        "<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>服务繁忙</title><style>"
        "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "font:14px/1.6 -apple-system,'PingFang SC','Microsoft YaHei',sans-serif;color:#111;background:#fff}"
        ".b{max-width:320px;padding:24px;text-align:center}"
        "h1{font-size:17px;margin:0 0 6px}p{color:#5b6168;margin:0 0 16px}"
        "a{display:inline-block;border:1px solid #111;padding:7px 18px;color:#111;text-decoration:none}"
        "</style></head><body><div class=b><h1>服务繁忙</h1>"
        "<p>服务器出了点问题，请稍后刷新重试。</p><a href='%s'>重新加载</a></div></body></html>"
        % esc(home)
    )
    return Response(body, 500, mimetype="text/html; charset=utf-8")


@bp.after_app_request
def nocache(resp):
    p = request.path
    if p.startswith(("/admin", "/api/")) or p == "/":
        resp.headers["Cache-Control"] = "no-store"
    elif p.startswith(("/s/img/", "/s/thumb/")):
        # 文件名是内容哈希，改了图就是新文件，可以放心长缓存（阿福 12-17：500并发下单压测后加的）
        resp.headers["Cache-Control"] = "public, max-age=2592000, immutable"
    elif p.startswith("/s/"):
        resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@bp.get("/healthz")
def healthz():
    return jsonify(ok=True)


_SKIP_PREFIX = ("/admin", "/api/", "/s/", "/assets", "/edit", "/healthz", "/w/probe")

# ---------------------------------------------------------------- 排队闸门
# 放行速率 queue_rate>0 时生效：未持有效 afu_pass 凭据的访客，进首页 → 跳 /queue；
# 下单接口 → 429。静态资源/接口/后台不拦。凭据在每次放行请求里滑动续期。
_QUEUE_GATED = ("/", "/api/reserve", "/api/reserve_cart")
_QUEUE_OPEN = ("/queue", "/api/queue/", "/admin", "/edit", "/healthz", "/s/", "/assets")


@bp.before_app_request
def _queue_gate():
    if request.method != "GET" and request.path not in ("/api/reserve", "/api/reserve_cart"):
        return None
    if not qgate.enabled():
        return None
    p = request.path
    if p.startswith(_QUEUE_OPEN) or is_admin():
        return None
    if p not in _QUEUE_GATED:
        return None
    if qgate.pass_ok(request.cookies.get(qgate.COOKIE)):
        g.refresh_pass = qgate.make_pass()
        return None
    if p == "/":
        # 队列空闲 → 当场放行（省掉 /queue 这一跳的隧道往返）；真排队才跳排队页
        rate, burst = qgate.setting()
        try:
            tk = qgate.try_fast_admit(rate, burst)
        except Exception as e:  # noqa: BLE001
            print("[queue] fast admit 失败: %r" % (e,), file=sys.stderr)
            tk = None
        if tk is not None:
            g.refresh_pass = qgate.make_pass(tk)
            return None
        resp = redirect("/queue", code=302)
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return jsonify(ok=False, err="正在排队，请稍候", queue=True), 429


def _queue_page():
    return """<!doctype html><html lang=zh-CN><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>排队入场</title><style>
body{margin:0;background:#f6f6f4;color:#111;font:14px/1.6 -apple-system,"Segoe UI","PingFang SC",sans-serif}
.box{max-width:400px;margin:10vh auto;padding:22px 24px;background:#fff;border:1px solid #e2e2de;border-radius:6px}
h1{font-size:16px;margin:0 0 2px}.s{color:#666;font-size:12px;margin:0 0 18px}
.row{display:flex;gap:28px}.k{font-size:12px;color:#666}.v{font-size:34px;font-weight:600;line-height:1.15}
.u{font-size:12px;font-weight:400;color:#666;margin-left:3px}
.bar{height:3px;background:#e6e6e2;margin:16px 0 6px;overflow:hidden}.bar i{display:block;height:100%;width:0;background:#111;transition:width .5s}
.f{font-size:12px;color:#888}.e{color:#a00;font-size:12px}
</style></head><body><div class=box>
<h1>当前访问人数较多，正在排队</h1><p class=s>系统按先后顺序放行，请保持本页打开。</p>
<div class=row><div><div class=k>前方等待</div><div class=v><span id=n>—</span><span class=u>人</span></div></div>
<div><div class=k>预计等候</div><div class=v><span id=t>—</span><span class=u>秒</span></div></div></div>
<div class=bar><i id=b></i></div><div class=f id=m>正在取号…</div><div class=e id=e></div>
</div><script>
var tk=sessionStorage.getItem('afu_qt'),t0=Date.now();
function $(i){return document.getElementById(i)}
function draw(d){$('n').textContent=d.ahead;$('t').textContent=d.eta;$('m').textContent=d.admitted?'已放行，正在进入预订页…':'队列长度 '+d.waiting+' 人 · 每秒放行 '+d.rate+' 人';
 $('b').style.width=Math.min(100,Math.max(6,100-d.ahead*4))+'%';}
function poll(){fetch('api/queue/status?t='+encodeURIComponent(tk||''),{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
 if(!d.ok){throw new Error(d.err||'状态查询失败')}
 draw(d); if(d.admitted){setTimeout(function(){location.href='./'},600);return}
 setTimeout(poll,1500)}).catch(function(x){$('e').textContent=String(x.message||x);setTimeout(poll,3000)})}
fetch('api/queue/join'+(tk?'?t='+encodeURIComponent(tk):''),{method:'POST',cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
 if(!d.ok){throw new Error(d.err||'取号失败')}
 tk=String(d.ticket);sessionStorage.setItem('afu_qt',tk);draw(d);if(d.admitted){setTimeout(function(){location.href='./'},600);return}
 setTimeout(poll,1500)}).catch(function(x){$('e').textContent='取号失败：'+String(x.message||x)})
</script></body></html>"""


@bp.get("/queue")
def queue_page():
    if not qgate.enabled():
        return redirect("/", code=302)
    return Response(_queue_page(), mimetype="text/html")


@bp.post("/api/queue/join")
def api_queue_join():
    rate, burst = qgate.setting()
    if rate <= 0:
        return jsonify(ok=True, admitted=True, ticket=0, ahead=0, eta=0, waiting=0, rate=0)
    try:
        ticket, ahead, eta, admitted, waiting = qgate.join(rate, burst)
        if admitted:
            g.refresh_pass = qgate.make_pass(ticket)
        return jsonify(ok=True, admitted=bool(admitted), ticket=ticket, ahead=ahead,
                       eta=eta, waiting=waiting, rate=rate)
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, err="排队服务繁忙：%s" % e), 503


@bp.get("/api/queue/status")
def api_queue_status():
    rate, burst = qgate.setting()
    try:
        ticket = int(request.args.get("t") or 0)
    except ValueError:
        ticket = 0
    if rate <= 0:
        return jsonify(ok=True, admitted=True, ahead=0, eta=0, waiting=0, rate=0)
    if ticket <= 0:
        return jsonify(ok=False, err="缺少号码"), 400
    ahead, eta, admitted, waiting = qgate.status(ticket, rate, burst)
    if admitted:
        g.refresh_pass = qgate.make_pass()
    return jsonify(ok=True, admitted=bool(admitted), ahead=ahead, eta=eta,
                   waiting=waiting, rate=rate)


def _client_ip():
    xf = request.headers.get("X-Forwarded-For", "")
    return (xf.split(",")[0].strip() or request.remote_addr or "")[:64]


# ---------------------------------------------------------------- 下单限流
# 阿福 12-18 加：防脚本换名字/手机号刷单。按 IP 计数，落 data/rate.db（多 worker 共享）。
RL_TRY_MIN, RL_TRY_HOUR = 40, 400      # 每 IP 下单尝试次数（1 分钟 / 1 小时）
RL_UNIT_5MIN, RL_UNIT_HOUR = 40, 150   # 每 IP 成功下单件数（5 分钟 / 1 小时）


def _rl_log(kind, ip):
    print("[rl] block=%s ip=%s path=%s ua=%s" % (
        kind, ip, request.path, request.headers.get("User-Agent", "")[:80]),
        file=sys.stderr, flush=True)


def _reserve_gate():
    """下单接口的按 IP 限流。返回错误文案（拦下）或 None（放行）。"""
    ip = _client_ip()
    try:
        if not rl.hit(ip, "try", RL_TRY_MIN, 60) or not rl.hit(ip, "try", RL_TRY_HOUR, 3600):
            _rl_log("try", ip)
            return "提交过于频繁，请稍后再试"
        if (rl.count(ip, "ok", 300) >= RL_UNIT_5MIN
                or rl.count(ip, "ok", 3600) >= RL_UNIT_HOUR):
            _rl_log("okcap", ip)
            return "同一网络下单过于集中，请稍后再试"
    except Exception as e:  # noqa: BLE001 限流自身出错不拦正常下单
        print("[rl] err %s" % e, file=sys.stderr, flush=True)
    return None


def _rl_ok(ip, units):
    try:
        rl.mark(ip, "ok", units)
    except Exception as e:  # noqa: BLE001
        print("[rl] mark err %s" % e, file=sys.stderr, flush=True)


@bp.before_app_request
def _log_visit():
    g.pv = ""
    g.new_vid = ""
    if request.method != "GET":
        return None
    p = request.path
    if p.startswith(_SKIP_PREFIX):
        return None
    pv = uuid.uuid4().hex
    vid = request.cookies.get("afu_vid") or ""
    g.new_vid = ""
    if not vid:
        vid = uuid.uuid4().hex[:16]
        g.new_vid = vid
    g.pv = pv
    g.vid = vid
    try:
        Visits.log(pv, vid, _client_ip(), request.headers.get("User-Agent", ""), p,
                   request.headers.get("Referer", ""),
                   request.headers.get("Accept-Language", ""),
                   request.headers.get("CF-IPCountry", ""),
                   "js" if p == "/" else "srv")
    except Exception:
        pass
    return None


@bp.after_app_request
def _visit_cookie(resp):
    nv = getattr(g, "new_vid", "")
    if nv:
        resp.set_cookie("afu_vid", nv, max_age=365 * 86400, samesite="Lax")
    rp = getattr(g, "refresh_pass", "")
    if rp:
        resp.set_cookie(qgate.COOKIE, rp, max_age=qgate.PASS_TTL, samesite="Lax")
    return resp


@bp.get("/")
def index():
    try:
        with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
            html = f.read()
    except Exception:
        return send_from_directory(STATIC, "index.html")
    # 首屏内联（12-18 加）：店铺设置 + 列表 + 全部商品详情一次塞进 HTML，
    # 省掉经过 CF 隧道每个请求约 1s 的往返——点开详情 0 网络请求。
    try:
        taken = Catalog.taken_map()
        cfg = Shop.config()
        cfg["next_open"] = next_open(cfg)
        boot = {"shop": cfg, "list": _list_items(taken, cfg), "cat": _cat_map(taken, cfg),
                "mails": Notices.visible(_mail_phone()), "ts": int(time.time())}
        blob = json.dumps(boot, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    except Exception as e:  # noqa: BLE001
        blob = "null"
        print("[index] boot 内联失败: %r" % (e,), file=sys.stderr)
    return Response(html.replace("__PV__", getattr(g, "pv", "") or "")
                        .replace("__P__", (request.headers.get("X-Forwarded-Prefix") or "").rstrip("/"))
                        .replace("__CSSV__", _static_v("shop.css"))
                        .replace("__SMSCFG__", "1" if SMS.configured() else "0")
                        .replace("/*__BOOT__*/null", blob),
                    mimetype="text/html")


@bp.get("/robots.txt")
def robots_txt():
    body = ("User-agent: *\nAllow: /$\nDisallow: /admin\nDisallow: /edit\n"
            "Disallow: /api/\nDisallow: /w/\nSitemap: %s/sitemap.xml\n" % base_url())
    return Response(body, mimetype="text/plain")


@bp.get("/sitemap.xml")
def sitemap_xml():
    base = base_url()
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           '<url><loc>%s/</loc></url></urlset>' % base)
    return Response(xml, mimetype="application/xml")


# ---------------------------------------------------------------- 前台 API

@bp.get("/api/shop")
def api_shop():
    cfg = Shop.config()
    cfg["next_open"] = next_open(cfg)
    return jsonify(ok=True, shop=cfg, mails=Notices.visible(_mail_phone()))


def _mail_phone():
    """当前登录账号的手机号（没登录返回空串）；定向邮件按它下发。"""
    try:
        u = _current_user()
    except Exception:  # noqa: BLE001
        u = None
    return str((u or {}).get("phone") or "")


def _want_ctx():
    """(想要数 {pid: n}, 当前用户点过想要的 pid 集合)。未登录只给计数。"""
    try:
        counts = Wants.counts()
    except Exception as e:  # noqa: BLE001
        print("[want] counts err %s" % e, file=sys.stderr, flush=True)
        counts = {}
    u = _current_user()
    try:
        mine = Wants.by_user(u["id"]) if u else set()
    except Exception:  # noqa: BLE001
        mine = set()
    return counts, mine


def _list_items(taken=None, cfg=None):
    """列表 payload（/api/products 与首页首屏内联共用）。"""
    if taken is None:
        taken = Catalog.taken_map()
    if cfg is None:
        cfg = Shop.config()
    wcounts, wmine = _want_ctx()
    items = []
    for idx, p in enumerate(Catalog.all()):
        d = Catalog.decorate(p, taken.get(int(p.get("id", 0)), 0), cfg)
        prices = [s["price"] if s["price"] is not None else d["price"] for s in d["specs"]]
        sold_out = bool(d["closed"] or d.get("not_open") or d["left"] == 0)
        pid = int(d["id"])
        items.append({"id": d["id"], "title": d.get("title", ""), "price": d["price"],
                      "orig_price": d["orig_price"], "left": d["left"], "stock": d.get("stock"),
                      "closed": d["closed"], "not_open": d.get("not_open", False),
                      "open_text": d.get("open_text", ""), "image": d["image"], "tag": d["tag"],
                      "cat": d["cat"], "price_from": min(prices) if prices else None,
                      "multi_price": len(set(prices)) > 1,
                      "wants": wcounts.get(pid, 0), "wanted": pid in wmine,
                      "pinned": bool(p.get("pinned")), "_i": idx, "_out": sold_out})
    # 排序（12-20 改，小伊：未开售放上面、售光放下面）：置顶 > 未开售 > 可预订 > 已截止/售罄；同级保持 json 原顺序
    def _rank(x):
        if x["not_open"]:
            return 0
        if x["closed"] or x["left"] == 0:
            return 2
        return 1
    items.sort(key=lambda x: (0 if x["pinned"] else 1, _rank(x), x["_i"]))
    for x in items:
        x.pop("_i", None)
        x.pop("_out", None)
    return items


def _cat_map(taken=None, cfg=None):
    """id -> 完整商品详情（含图/规格/卖点/说明），首屏内联用。"""
    if taken is None:
        taken = Catalog.taken_map()
    if cfg is None:
        cfg = Shop.config()
    wcounts, wmine = _want_ctx()
    out = {}
    for p in Catalog.all():
        pid = int(p.get("id", 0))
        d = Catalog.decorate(p, taken.get(pid, 0), cfg)
        d["wants"] = wcounts.get(pid, 0)
        d["wanted"] = pid in wmine
        out[str(pid)] = d
    return out


@bp.get("/api/products")
def api_products():
    items = _list_items()
    return jsonify(ok=True, count=len(items), products=items)


@bp.get("/api/product")
def api_product():
    try:
        pid = int(request.args.get("id", "0"))
    except Exception:
        return jsonify(ok=False, err="商品编号无效"), 400
    p = Catalog.find(pid)
    if not p:
        return jsonify(ok=False, err="商品不存在"), 404
    wcounts, wmine = _want_ctx()
    d = Catalog.decorate(p)
    d["wants"] = wcounts.get(pid, 0)
    d["wanted"] = pid in wmine
    return jsonify(ok=True, product=d)


@bp.post("/api/want")
def api_want():
    """未开放商品页的爱心（12-19 加）：点一次想要，再点取消。按账号去重计数。"""
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="请先登录"), 401
    be = _ban_err(u)
    if be:
        return be
    d = request.get_json(silent=True) or {}
    try:
        pid = int(d.get("id") or 0)
    except Exception:
        pid = 0
    if not Catalog.find(pid):
        return jsonify(ok=False, err="商品不存在"), 404
    try:
        wanted, n = Wants.toggle(pid, u["id"])
    except Exception as e:  # noqa: BLE001
        print("[want] err %s" % e, file=sys.stderr, flush=True)
        return jsonify(ok=False, err="操作失败，请稍后重试"), 500
    return jsonify(ok=True, id=pid, wanted=wanted, wants=n)


@bp.post("/api/reserve")
def api_reserve():
    blocked = _reserve_gate()
    if blocked:
        return jsonify(ok=False, err=blocked), 429
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="请先登录"), 401
    be = _ban_err(u)
    if be:
        return be
    d = request.get_json(silent=True) or {}
    spec = (d.get("spec") or "").strip()[:80]
    note = (d.get("note") or "").strip()[:200]
    try:
        qty = max(1, min(99, int(d.get("qty") or 1)))
    except Exception:
        qty = 1
    try:
        pid = int(d.get("id") or 0)
    except Exception:
        pid = 0
    ok, res = reserve(pid, u["name"], u["phone"], spec, qty, note,
                      request.headers.get("X-Forwarded-For", request.remote_addr or ""),
                      request.headers.get("User-Agent", ""), u.get("klass", ""),
                      user_id=u["id"])
    if not ok:
        return jsonify(ok=False, err=res), (404 if res == "商品不存在" else 400)
    p = Catalog.find(pid)
    _rl_ok(_client_ip(), qty)
    unit = spec_price(p or {}, spec)
    total = round(unit * qty, 2)
    off = 0.0
    if d.get("use_coupon"):
        off = Coupons.redeem(u["phone"], res, cap=total)
        if off:
            Ledger.set_discount(res, off)
            total = round(total - off, 2)
    return jsonify(ok=True, code=res, word=Ledger.word_of(res),
                   unit_price=unit, total=total, coupon_off=off)


@bp.post("/api/reserve_cart")
def api_reserve_cart():
    blocked = _reserve_gate()
    if blocked:
        return jsonify(ok=False, err=blocked), 429
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="请先登录"), 401
    be = _ban_err(u)
    if be:
        return be
    d = request.get_json(silent=True) or {}
    note = (d.get("note") or "").strip()[:200]
    ok, res = reserve_cart(d.get("items") or [], u["name"], u["phone"], note,
                           request.headers.get("X-Forwarded-For", request.remote_addr or ""),
                           request.headers.get("User-Agent", ""), u.get("klass", ""),
                           user_id=u["id"])
    if not ok:
        return jsonify(ok=False, err=res), (404 if res == "商品不存在" else 400)
    off = 0.0
    if d.get("use_coupon") and res.get("lines"):
        off = Coupons.redeem(u["phone"], res["lines"][0]["code"],
                             batch=res.get("batch", ""), cap=res.get("total", 0))
        if off:
            Ledger.set_discount(res["lines"][0]["code"], off)
            res["lines"][0]["discount"] = off
            res["lines"][0]["total"] = round(res["lines"][0]["total"] - off, 2)
            res["total"] = round(res["total"] - off, 2)
    _rl_ok(_client_ip(), sum(int(x.get("qty") or 1) for x in res["lines"]))
    return jsonify(ok=True, word=res["word"], batch=res["batch"], total=res["total"],
                   lines=res["lines"], coupon_off=off)


@bp.get("/api/coupons")
def api_coupons():
    """我的代金券（12-22 加）：登录后按手机号查，未用的排前面。"""
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="请先登录"), 401
    rows = Coupons.by_phone(u["phone"])
    return jsonify(ok=True, count=len(rows), items=[{
        "id": r["id"], "amount": r["amount"], "title": r["title"] or "代金券",
        "used": bool(r["used_at"] or ""), "used_at": r["used_at"] or "",
        "created_at": r["created_at"] or "",
    } for r in rows])


@bp.post("/api/waitlist")
def api_waitlist():
    """候补登记（12-19 加）：商品登记已满时提交意向，不占库存、不算预订。"""
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="请先登录"), 401
    be = _ban_err(u)
    if be:
        return be
    d = request.get_json(silent=True) or {}
    spec = (d.get("spec") or "").strip()[:80]
    note = (d.get("note") or "").strip()[:200]
    try:
        qty = max(1, min(99, int(d.get("qty") or 1)))
    except Exception:
        qty = 1
    try:
        pid = int(d.get("id") or 0)
    except Exception:
        pid = 0
    ok, res = waitlist_add(pid, u["name"], u["phone"], spec, qty, note,
                           request.headers.get("X-Forwarded-For", request.remote_addr or ""),
                           request.headers.get("User-Agent", ""), u.get("klass", ""),
                           user_id=u["id"])
    if not ok:
        return jsonify(ok=False, err=res), (404 if res == "商品不存在" else 400)
    return jsonify(ok=True, code=res)


@bp.get("/api/mine")
def api_mine():
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="请先登录"), 401
    rows = Ledger.by_user_id(u["id"])
    wl = Waitlist.by_user(u["id"])
    return jsonify(ok=True, count=len(rows), items=[{
        "code": r["code"], "word": r["word"], "title": r["ptitle"], "spec": r["spec"], "qty": r["qty"],
        "unit_price": r["unit_price"], "discount": r["discount"] or 0,
        "total": round((r["unit_price"] or 0) * r["qty"] - (r["discount"] or 0), 2),
        "status": r["status"], "created_at": r["created_at"], "note": r["note"],
        "can_cancel": (r["status"] or "已登记") == "已登记",
    } for r in rows], waitlist=[{
        "code": r["code"], "title": r["ptitle"], "spec": r["spec"], "qty": r["qty"],
        "status": r["status"], "created_at": r["created_at"], "note": r["note"],
    } for r in wl])


@bp.post("/api/mine/cancel")
def api_mine_cancel():
    """买家自助取消（12-18 加）：只能取消自己名下仍是「已登记」的订单。"""
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="请先登录"), 401
    be = _ban_err(u)
    if be:
        return be
    d = request.get_json(silent=True) or {}
    code = (d.get("code") or "").strip()[:40]
    try:
        ok, msg = Ledger.cancel_by_user(code, u["id"])
    except Exception as e:  # noqa: BLE001
        print("[cancel] err %s" % e, file=sys.stderr, flush=True)
        return jsonify(ok=False, err="取消失败，请稍后重试"), 500
    if not ok:
        return jsonify(ok=False, err=msg), 400
    return jsonify(ok=True, code=code, status="已取消")


def _body():
    d = request.get_json(silent=True)
    if isinstance(d, dict):
        return d
    try:
        d = json.loads(request.get_data(as_text=True) or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


@bp.post("/api/visit")
def api_visit():
    d = _body()
    pv = str(d.get("pv") or "")[:40]
    if not pv:
        return jsonify(ok=False, err="no pv"), 400
    Visits.enrich(pv, d)
    return jsonify(ok=True)


@bp.post("/api/visit/leave")
def api_visit_leave():
    d = _body()
    pv = str(d.get("pv") or "")[:40]
    if not pv:
        return jsonify(ok=False, err="no pv"), 400
    try:
        dur = int(d.get("dur") or 0)
    except Exception:
        dur = 0
    try:
        scroll = int(d.get("scroll") or 0)
    except Exception:
        scroll = 0
    Visits.leave(pv, dur, scroll)
    return jsonify(ok=True)


# ---------------------------------------------------------------- 账号体系

def _current_user():
    uid = session.get("uid")
    if uid:
        u = User.get_by_id(uid)
        # 12-21 改：封号不再踢下线——保留登录态，可看历史订单；写操作由 _ban_err 拦
        return u
    return None


def _ban_msg(u):
    """被封账号的提示文案（带原因）；没封返回空串。"""
    if not u or not u.get("banned"):
        return ""
    why = (u.get("ban_reason") or "").strip()
    return "账号已被封禁" + ("：" + why if why else "")


def _ban_err(u):
    """写操作闸门（12-21）：被封账号可登录、可看订单，不能下单/候补/想要/取消。"""
    m = _ban_msg(u)
    if not m:
        return None
    return jsonify(ok=False, err=m + "，仅可查看历史订单"), 403


def _auth_gate(phone, kind):
    """登录/注册限流（12-18 加）：按 IP + 按手机号双计数。返回错误文案或 None。

    校内 WiFi 大量同学共用一个出口 IP，所以 IP 维度放宽、手机号维度收紧。
    """
    ip = _client_ip()
    try:
        if kind == "login":
            if not rl.hit(ip, "login_ip", 30, 300):
                _rl_log("login_ip", ip)
                return "登录过于频繁，请 5 分钟后再试"
            if phone and not rl.hit(phone, "login_ph", 6, 300):
                _rl_log("login_ph", ip)
                return "该手机号登录错误次数过多，请 5 分钟后再试"
        else:
            if not rl.hit(ip, "reg_ip", 6, 3600):
                _rl_log("reg_ip", ip)
                return "注册过于频繁，请 1 小时后再试"
            if phone and not rl.hit(phone, "reg_ph", 2, 3600):
                _rl_log("reg_ph", ip)
                return "该手机号注册过于频繁，请 1 小时后再试"
    except Exception as e:  # noqa: BLE001 限流自身出错不拦正常用户
        print("[rl] auth err %s" % e, file=sys.stderr, flush=True)
    return None


@bp.post("/api/auth/sms/send")
def api_auth_sms_send():
    d = request.get_json(silent=True) or {}
    phone = (d.get("phone") or "").strip()
    blocked = _auth_gate(phone, "sms")
    if blocked:
        return jsonify(ok=False, err=blocked), 429
    ok, res = SMS.send(phone)
    if not ok:
        return jsonify(ok=False, err=res), 400
    return jsonify(ok=True, msg="验证码已发送")


@bp.post("/api/auth/register")
def api_auth_register():
    d = request.get_json(silent=True) or {}
    phone = (d.get("phone") or "").strip()
    code = (d.get("code") or "").strip()
    name = (d.get("name") or "").strip()[:40]
    klass = (d.get("klass") or "").strip()[:40]
    password = (d.get("password") or "").strip()
    if not _phone_ok(phone):
        return jsonify(ok=False, err="请填写 11 位手机号"), 400
    # 12-21：一个手机号只有一个账号。注册页填到已注册的手机号 = 直接登录，
    # 按登录限流（不吃注册配额），密码不对就让他走登录。
    if User.get_by_phone(phone):
        blocked = _auth_gate(phone, "login")
        if blocked:
            return jsonify(ok=False, err=blocked), 429
        if not password:
            return jsonify(ok=False, err="该手机号已注册，请填写密码直接登录"), 400
        ip = _client_ip()
        try:
            if rl.count(phone, "login_fail", 300) >= 6:
                return jsonify(ok=False, err="该手机号登录错误次数过多，请 5 分钟后再试"), 429
            if rl.count(ip, "login_fail", 300) >= 30:
                return jsonify(ok=False, err="登录过于频繁，请 5 分钟后再试"), 429
        except Exception as e:  # noqa: BLE001
            print("[rl] register-relogin err %s" % e, file=sys.stderr, flush=True)
        ok, res = User.login(phone, password)
        if not ok:
            try:
                rl.mark(phone, "login_fail")
                rl.mark(ip, "login_fail")
            except Exception:
                pass
            return jsonify(ok=False, err="该手机号已注册，但密码不对，请点下方「已有账号？登录」"), 400
        try:
            rl.clear(phone, "login_fail")
        except Exception:
            pass
        session["uid"] = res["id"]
        session.permanent = True
        return jsonify(ok=True, relogin=True, user=_user_payload(res))
    blocked = _auth_gate(phone, "register")
    if blocked:
        return jsonify(ok=False, err=blocked), 429
    if SMS.configured():
        if not code:
            return jsonify(ok=False, err="请填写验证码"), 400
    if not name:
        return jsonify(ok=False, err="请填写姓名"), 400
    if not _klass_ok(klass):
        return jsonify(ok=False, err="班级请填 3 位数字，如 101、207、310"), 400
    if not password or len(password) < 6:
        return jsonify(ok=False, err="密码至少 6 位"), 400
    # 短信通道未接好时走「手机号+密码」注册，不校验验证码
    if SMS.configured() and not SMS.verify(phone, code):
        return jsonify(ok=False, err="验证码错误或已过期"), 400
    ok, res = User.register(phone, name, klass, password)
    if not ok:
        return jsonify(ok=False, err=res), 400
    session["uid"] = res["id"]
    session.permanent = True
    return jsonify(ok=True, user={"id": res["id"], "name": res["name"],
                    "phone": res["phone"], "klass": res.get("klass", "")})


@bp.post("/api/auth/login")
def api_auth_login():
    d = request.get_json(silent=True) or {}
    phone = (d.get("phone") or "").strip()
    password = (d.get("password") or "").strip()
    if not _phone_ok(phone):
        return jsonify(ok=False, err="请填写 11 位手机号"), 400
    if not password:
        return jsonify(ok=False, err="请填写密码"), 400
    ip = _client_ip()
    try:
        if rl.count(phone, "login_fail", 300) >= 6:
            _rl_log("login_ph", ip)
            return jsonify(ok=False, err="该手机号登录错误次数过多，请 5 分钟后再试"), 429
        if rl.count(ip, "login_fail", 300) >= 30:
            _rl_log("login_ip", ip)
            return jsonify(ok=False, err="登录过于频繁，请 5 分钟后再试"), 429
        rl.hit(ip, "login_try", 120, 300)  # 只为限量，不拦人
    except Exception as e:  # noqa: BLE001
        print("[rl] login err %s" % e, file=sys.stderr, flush=True)
    ok, res = User.login(phone, password)
    if not ok:
        try:
            rl.mark(phone, "login_fail")
            rl.mark(ip, "login_fail")
        except Exception:
            pass
        return jsonify(ok=False, err="手机号或密码错误"), 401
    try:
        rl.clear(phone, "login_fail")
    except Exception:
        pass
    session["uid"] = res["id"]
    session.permanent = True
    # 12-21：被封账号也能登录（可看历史订单，写操作被拦），把封禁状态一并带回前端画警告条
    return jsonify(ok=True, user=_user_payload(res))


def _user_payload(u):
    return {"id": u["id"], "name": u["name"], "phone": u["phone"], "klass": u.get("klass", ""),
            "banned": bool(u.get("banned")), "ban_reason": (u.get("ban_reason") or "")}


@bp.get("/api/auth/me")
def api_auth_me():
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="未登录"), 401
    return jsonify(ok=True, user=_user_payload(u))


@bp.post("/api/appeal")
def api_appeal():
    """申诉通道（12-21 加）：被封账号从顶部警告条提交，写 appeals 表；后台账号管理里看。"""
    u = _current_user()
    if not u:
        return jsonify(ok=False, err="请先登录"), 401
    if not _ban_msg(u):
        return jsonify(ok=False, err="账号未被封禁，无需申诉"), 400
    content = (request.get_json(silent=True) or {}).get("content")
    content = str(content or "").strip()
    if len(content) < 5:
        return jsonify(ok=False, err="申诉内容请写清情况（至少 5 个字）"), 400
    if len(content) > 500:
        content = content[:500]
    last = Appeal.last_of(u["id"])
    if last and last.get("status") == "待处理" and (last.get("created_at") or "")[:16] == now()[:16]:
        return jsonify(ok=False, err="已收到你的申诉，请等待处理"), 429
    if not Appeal.add(u["id"], u.get("phone", ""), u.get("name", ""), content):
        return jsonify(ok=False, err="提交失败，请稍后重试"), 500
    audit.log("appeal", "%s %s" % (u.get("phone"), content[:60]))
    return jsonify(ok=True, msg="申诉已提交，负责人会在后台查看")


@bp.post("/api/auth/logout")
def api_auth_logout():
    session.pop("uid", None)
    return jsonify(ok=True)


# ---------------------------------------------------------------- 后台

_ADMIN_CSS = (
    ":root{--ink:#111;--sub:#5b6168;--mute:#8a8f98;--line:#e6e6e6;--soft:#f6f6f6;--acc:#d1242f}"
    "*{box-sizing:border-box}"
    "body{font:14px/1.6 -apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;"
    "margin:0;color:var(--ink);background:#fff;font-variant-numeric:tabular-nums}"
    "a{color:var(--ink);text-decoration:none}a:hover{text-decoration:underline}"
    "header{position:sticky;top:0;z-index:5;background:#fff;border-bottom:1px solid var(--ink)}"
    ".top{max-width:1160px;margin:0 auto;height:46px;padding:0 20px;display:flex;"
    "align-items:center;gap:22px}"
    ".top .nm{font-weight:700;font-size:14px}"
    "nav{display:flex;gap:18px;height:46px;align-items:center}"
    "nav a{font-size:13px;color:var(--sub);height:46px;display:flex;align-items:center;"
    "border-bottom:2px solid transparent}"
    "nav a:hover{color:var(--ink);text-decoration:none}"
    "nav a.on{color:var(--ink);font-weight:700;border-bottom-color:var(--ink)}"
    ".top .sp{flex:1}"
    ".top .ext{font-size:12px;color:var(--mute)}"
    "main{max-width:1160px;margin:0 auto;padding:20px}"
    "h1{font-size:18px;font-weight:700;margin:0 0 4px;letter-spacing:.3px}"
    "h2{font-size:13px;font-weight:700;margin:26px 0 10px;padding-bottom:6px;"
    "border-bottom:1px solid var(--line);letter-spacing:.5px}"
    "p.s{color:var(--sub);font-size:12px;margin:0 0 14px}"
    "p.s b{color:var(--ink)}p.s a{margin-left:12px}"
    ".tw{overflow-x:auto;border:1px solid var(--line)}"
    "table{border-collapse:collapse;width:100%;font-size:13px;min-width:900px}"
    "th,td{padding:8px 10px;text-align:left;vertical-align:middle;"
    "border-bottom:1px solid var(--line)}"
    "th{color:var(--sub);font-weight:500;white-space:nowrap;background:var(--soft);font-size:12px}"
    "td.empty{color:var(--mute);text-align:center;padding:28px 10px}"
    "tbody tr:last-child td{border-bottom:none}"
    "tbody tr:hover{background:#fafafa}"
    "td.num{text-align:right;white-space:nowrap}"
    "code{font:12px/1 ui-monospace,Menlo,Consolas,monospace;color:var(--ink)}"
    ".dot{display:inline-block;width:6px;height:6px;border-radius:50%;margin-right:6px;"
    "background:var(--mute);vertical-align:middle}"
    ".dot.c{background:#1a7f37}.dot.x{background:var(--acc)}"
    ".st-c{font-weight:600}.st-x{color:var(--mute)}"
    ".cpnoff{color:var(--acc);font-size:11px}"
    ".op{display:flex;gap:6px;align-items:center}"
    ".op input{width:auto;padding:4px 6px;font-size:12px}"
    "input,textarea,select{font-family:inherit;font-size:13px;line-height:1.5;border:1px solid #cfd3d8;padding:7px 9px;"
    "width:100%;background:#fff;color:var(--ink);border-radius:0}"
    "input:focus,textarea:focus,select:focus{outline:none;border-color:var(--ink)}"
    "textarea{resize:vertical}"
    "button,.btn{font-family:inherit;font-size:13px;border:1px solid var(--ink);background:var(--ink);color:#fff;"
    "padding:7px 16px;cursor:pointer;white-space:nowrap;border-radius:0}"
    "button:hover{opacity:.88}"
    "button.g,.btn.g{background:#fff;color:var(--ink)}"
    "button.d{border-color:var(--acc);color:var(--acc);background:#fff}"
    "select.sm{width:auto;padding:4px 6px;font-size:12px}"
    "button.sm{padding:4px 10px;font-size:12px}"
    ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:14px}"
    ".grid.f2{grid-template-columns:1fr 1fr;align-items:end}"
    ".grid label{display:block;font-size:12px;color:var(--sub);margin-bottom:4px}"
    ".card{border:1px solid var(--line);padding:12px}"
    ".card img{width:100%;aspect-ratio:1/1;object-fit:cover;display:block;background:var(--soft)}"
    ".card .n{font-size:13px;font-weight:600;margin:8px 0 3px;line-height:1.45;height:2.9em;"
    "overflow:hidden}"
    ".card .p{font-size:12px;color:var(--sub)}"
    ".card .n .tg{display:inline-block;background:var(--ink);color:#fff;font-size:10px;"
    "font-weight:600;padding:1px 5px;margin-left:4px;vertical-align:1px}"
    ".card .p b{color:var(--ink);font-size:14px}"
    ".card .op{margin-top:10px;display:flex;gap:6px}"
    ".msg{background:var(--soft);border-left:3px solid var(--ink);padding:9px 12px;"
    "font-size:13px;margin:0 0 14px}"
    "form.card{max-width:560px}"
    ".lf{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 12px}"
    ".lf input[type=text],.lf input:not([type]){width:auto}"
    ".lf .rs{font-size:12px;color:var(--sub);margin-left:auto}"
    "tfoot th{background:var(--soft);font-weight:700;color:var(--ink)}"
    "th.num{text-align:right}"
    "@media(max-width:640px){main{padding:14px}.top{padding:0 14px;gap:14px}"
    "nav{gap:12px}nav a{font-size:12px}}"
    # 手表（320×249）/极窄屏：表格转卡片、顶栏单行横滑
    "@media(max-width:480px){"
    "body{font-size:13px}"
    "input,textarea,select{font-size:16px;-webkit-text-size-adjust:100%}"
    ".top{flex-wrap:nowrap;height:34px;padding:0 10px;gap:12px;align-items:center}"
    ".top .nm{font-size:12px;flex:none}.top .sp,.top .ext{display:none}"
    "nav{flex:1;min-width:0;height:34px;gap:13px;overflow-x:auto;align-items:center;"
    "-webkit-overflow-scrolling:touch;scrollbar-width:none}"
    "nav::-webkit-scrollbar{display:none}"
    "nav a{height:34px;padding:0;font-size:12px;white-space:nowrap;display:flex;align-items:center}"
    "main{padding:8px 10px}"
    "h1{display:none}h2{font-size:12px;margin:10px 0 6px}"
    "p.s{font-size:11px;line-height:1.65;margin:0 0 8px}"
    "p.s a{margin-left:0}p.s a.btn{display:none}"
    ".lf{display:grid;grid-template-columns:1fr 1fr;gap:5px;margin:0 0 9px}"
    ".lf input[name=q]{grid-column:1/-1}"
    ".lf input,.lf select,.lf input[type=text]{width:100%!important;max-width:none!important;"
    "padding:4px 7px;font-size:16px}"
    ".lf input[type=checkbox]{width:auto!important}"
    ".lf label,.lf .rs{display:none}"
    ".lf button,.lf .btn{width:auto;padding:4px 10px;font-size:12px}"
    ".tw{border:0;overflow:visible}"
    "table{min-width:0!important;font-size:12px}"
    "thead{display:none}"
    "tbody tr{display:flex;flex-wrap:wrap;align-items:center;gap:2px 9px;"
    "border:1px solid var(--line);padding:6px 8px 5px;margin:0 0 7px}"
    "tbody tr:hover{background:transparent}"
    "tbody tr td{display:block;border:0;padding:0;text-align:left}"
    "tbody tr td:before{content:''}"
    "tbody tr td.num{text-align:left}"
    "td[data-l='取件码'],td[data-l='候补编号'],td[data-l='时间']{order:1}"
    "td[data-l='姓名']{order:2}td[data-l='班级']{order:3}"
    "td[data-l='状态']{order:4}"
    "td[data-l='金额']{order:5}td[data-l='×']{order:6}td[data-l='单'],td[data-l='件']{order:6}"
    "td[data-l='商品']{order:7;flex:1 1 100%}"
    "td[data-l='访客']{order:2}td[data-l='来源']{order:3}td[data-l='页面']{order:4}"
    "td[data-l='停留']{order:5;flex:1 1 auto}"
    "td[data-l='操作']{order:9;flex:1 1 100%}"
    "tfoot tr{display:block;border:0;border-top:2px solid var(--ink);padding:6px 8px}"
    "tfoot th{display:inline-block;background:transparent;border:0;padding:0 10px 0 0}"
    "td.empty{display:block!important;padding:16px 0;text-align:center}"
    "td.sk{display:none}"
    ".op{flex-wrap:wrap}"
    ".op input{width:120px;font-size:16px;padding:4px 6px}"
    ".grid,.grid.f2{grid-template-columns:1fr}"
    ".card .n{height:auto}form.card{max-width:none}"
    "}"
)


def _page(title, body, cur=None):
    return ("<!doctype html><html lang=zh-CN><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>%s · 管理后台</title><style>%s</style>"
            "<header><div class=top><span class=nm>%s</span>%s"
            "<span class=sp></span><a class=ext href='./'>查看前台 ↗</a></div></header>"
            "<main>%s</main></html>" % (esc(title), _ADMIN_CSS, esc(Shop.config().get("name") or ""), _nav(cur), body))


def _nav(cur):
    tabs = [("预订台账", "ledger"), ("候补名单", "waitlist"), ("班级汇总", "klass"), ("商品管理", "goods"), ("素材库", "assets"),
            ("官方邮件", "mails"), ("代金券", "coupons"), ("账号管理", "users"),
            ("页面编辑", "edit"), ("访问记录", "visits"), ("审计日志", "audit"), ("店铺设置", "setting")]
    out = []
    for t, k in tabs:
        href = {"edit": "edit", "assets": "assets", "ledger": "/admin"}.get(k, "/admin?tab=" + k)
        out.append("<a class='%s' href='%s'>%s</a>" % ("on" if t == cur else "", href, t))
    out.append("<a href='/admin/label'>订单标签</a>")
    return "<nav>%s</nav>" % "".join(out)


def _guard():
    pw = request.args.get("pw") or request.form.get("pw")
    if pw and hmac.compare_digest(pw, admin_password()):
        t = request.args.get("tab") or ""
        audit.log("admin_login", "ok " + (t or "ledger"))
        r = make_response(redirect("/assets" if t == "assets" else ("/admin" + (("?tab=" + t) if t else ""))))
        r.set_cookie("shopadmin", _cookie(), max_age=90 * 86400, httponly=True, samesite="Lax",
                     secure=_is_https())
        return r
    if pw:
        audit.log("admin_login", "FAIL 口令错误")
    if not is_admin():
        return Response("需要口令：/admin?pw=xxx", 401, mimetype="text/plain")
    return None


@bp.get("/admin")
def admin():
    g = _guard()
    if g:
        return g
    tab = request.args.get("tab") or "ledger"
    if tab in ("ledger", "klass", "waitlist"):
        audit.log("view_" + tab, "q=%s st=%s kl=%s" % (request.args.get("q", ""), request.args.get("st", ""),
                                                     request.args.get("kl", "")))
    if tab == "goods":
        return _page("商品管理", _goods_html(request.args.get("msg", "")), "商品管理")
    if tab == "mails":
        return _page("官方邮件", _mails_html(request.args.get("msg", "")), "官方邮件")
    if tab == "coupons":
        return _page("代金券", _coupons_html(request.args.get("msg", "")), "代金券")
    if tab == "users":
        return _page("账号管理", _users_html(), "账号")
    if tab == "setting":
        return _page("店铺设置", _setting_html(request.args.get("msg", "")), "店铺设置")
    if tab == "visits":
        return _page("访问记录", _visits_html(), "访问记录")
    if tab == "klass":
        return _page("班级汇总", _klass_html(), "班级汇总")
    if tab == "waitlist":
        return _page("候补名单", _waitlist_html(), "候补名单")
    if tab == "audit":
        return _page("审计日志", _audit_html(), "审计日志")
    return _page("预订台账", _ledger_html(), "预订台账")


def _audit_html():
    """审计日志：谁在什么时候登录后台、看了哪张表、导了哪个 CSV。"""
    rs = audit.rows(300)
    trs = []
    for ts, ip, ua, action, detail in rs:
        trs.append("<tr><td data-l='时间'>%s</td><td data-l='IP'>%s</td>"
                   "<td data-l='动作'><b>%s</b></td><td data-l='详情'>%s</td>"
                   "<td data-l='UA'>%s</td></tr>"
                   % (esc(ts), esc(ip), esc(action), esc(detail), esc((ua or "")[:90])))
    if not trs:
        trs = ["<tr><td class=empty colspan=5>暂无记录</td></tr>"]
    return ("<h1>审计日志</h1><p class=s>最近 300 条后台登录、查看台账/班级/候补、CSV 导出、状态与商品改动；"
            "记录写在加密库 admin_audit 表里</p>"
            "<div class=tw><table><thead><tr><th>时间</th><th>IP</th><th>动作</th><th>详情</th><th>UA</th>"
            "</tr></thead><tbody>%s</tbody></table></div>" % "".join(trs))


_LEDGER_COLS = ("id", "code", "word", "name", "klass", "contact", "ptitle", "spec", "qty",
                "unit_price", "status", "note", "created_at", "batch")


def _ledger_html():
    """预订台账（12-18 改）：搜索 / 状态筛选 / 班级筛选 / 一键核销 / 按班级汇总入口。"""
    q = (request.args.get("q") or "").strip()[:40]
    f_st = (request.args.get("st") or "").strip()
    f_kl = (request.args.get("kl") or "").strip()[:8]
    show_x = request.args.get("x") == "1"
    back_qs = urllib.parse.urlencode({"tab": "ledger", "q": q, "st": f_st, "kl": f_kl, "x": "1" if show_x else ""})
    back = "/admin?" + back_qs
    rows = Ledger.rows()

    all_n = len(rows)
    live = [r for r in rows if (r["status"] or "已登记") != "已取消"]
    x_n = all_n - len(live)
    done_n = sum(1 for r in live if r["status"] == "已取货")
    live_qty = sum(int(r["qty"] or 0) for r in live)
    live_amt = sum((r["unit_price"] or 0) * (r["qty"] or 0) - (r["discount"] or 0) for r in live)

    def keep(r):
        st = r["status"] or "已登记"
        if f_st and st != f_st:
            return False
        if f_kl and (r["klass"] or "") != f_kl:
            return False
        if not show_x and not f_st and st == "已取消":
            return False
        if q:
            blob = " ".join(str(r[k] or "") for k in _LEDGER_COLS if k in r.keys()).lower()
            if q.lower() not in blob:
                return False
        return True

    rows = [r for r in rows if keep(r)]
    rows.sort(key=lambda r: r["id"], reverse=True)

    klasses = sorted({(r["klass"] or "") for r in Ledger.rows() if (r["klass"] or "")})
    kl_opts = "".join("<option value='%s'%s>%s</option>" % (esc(k), " selected" if k == f_kl else "", esc(k))
                      for k in klasses)
    st_opts = "".join("<option value='%s'%s>%s</option>" % (s, " selected" if s == f_st else "", s)
                      for s in ("已登记", "已取货", "已取消"))

    cells = []
    for r in rows:
        st = r["status"] or "已登记"
        cls = "st-x" if st == "已取消" else ("st-c" if st == "已取货" else "")
        dot = "x" if st == "已取消" else ("c" if st == "已取货" else "")
        amount = "%.2f" % ((r["unit_price"] or 0) * r["qty"] - (r["discount"] or 0))
        if (r["discount"] or 0):
            amount += "<span class='cpnoff'> 券-%.2f</span>" % (r["discount"] or 0)
        word = r["word"] if "word" in r.keys() and r["word"] else ""
        cells.append(
            "<tr><td data-l='取件码'><b>%s</b></td><td class=sk data-l='编号'><code>%s</code></td>"
            "<td class=sk data-l='时间'>%s</td><td data-l='商品'>%s</td><td data-l='姓名'>%s</td>"
            "<td data-l='班级'>%s</td><td class=sk data-l='联系'>%s</td><td class=sk data-l='规格'>%s</td>"
            "<td class=num data-l='×'>%d</td><td class=num data-l='金额'>¥%s</td>"
            "<td class='%s' data-l='状态'><span class='dot %s'></span>%s</td><td class=sk data-l='备注'>%s</td>"
            "<td data-l='操作'><form method=post action='/admin/status' class=op>"
            "<input type=hidden name=code value='%s'>"
            "<input type=hidden name=back value='%s'>"
            "<select name=status class=sm onchange='this.form.submit()'>%s</select>"
            "<button type=submit name=status value='已取货' class='sm g' title='标记为已取货'"
            "%s>核销</button>"
            "</form></td></tr>" % (
                esc(word) if word else "<span style='color:#c3c7cc'>—</span>",
                esc(r["code"]), esc((r["created_at"] or "")[:23]), esc(r["ptitle"]), esc(r["name"]),
                esc(r["klass"]) if "klass" in r.keys() else "",
                esc(r["contact"]), esc(r["spec"]), r["qty"], amount, cls, dot, esc(st),
                esc(r["note"]) or "<span style='color:#c3c7cc'>—</span>",
                esc(r["code"]), esc(back),
                "".join("<option%s>%s</option>" % (" selected" if s == st else "", s)
                        for s in ("已登记", "已取货", "已取消")),
                " disabled" if st != "已登记" else ""))
    head = (
        "<h1>预订台账</h1>"
        "<p class=s>共 <b>%d</b> 单 · 有效 <b>%d</b> 单 / <b>%d</b> 件 / ¥<b>%s</b> · 已取货 <b>%d</b> · 已取消 <b>%d</b>"
        " · 在售商品 <b>%d</b> 个"
        "<a class='btn sm g' href='admin.csv'>导出 CSV</a>"
        "<a class='btn sm g' href='/admin?tab=klass'>按班级汇总</a></p>"
        % (all_n, len(live), live_qty, money(live_amt), done_n, x_n, len(Catalog.all())))
    filt = (
        "<form method=get action='/admin' class=lf>"
        "<input type=hidden name=tab value=ledger>"
        "<input name=q value='%s' placeholder='搜姓名 / 手机号 / 编号 / 取件码 / 商品' style='max-width:260px'>"
        "<select name=st class=sm><option value=''>全部状态</option>%s</select>"
        "<select name=kl class=sm><option value=''>全部班级</option>%s</select>"
        "<label style='font-size:12px;color:#5b6168;white-space:nowrap'>"
        "<input type=checkbox name=x value=1%s> 显示已取消</label>"
        "<button type=submit class=sm>筛选</button>"
        "<a class='btn sm g' href='/admin?tab=ledger'>清空</a>"
        "<span class=rs>命中 <b>%d</b> 行</span>"
        "</form>" % (esc(q), st_opts, kl_opts, " checked" if show_x else "", len(rows)))
    table = (
        "<div class=tw><table><thead><tr><th>取件码</th><th>编号</th><th>时间</th><th>商品</th><th>姓名</th>"
        "<th>班级</th><th>联系方式</th><th>规格</th><th>数量</th><th>金额</th><th>状态</th><th>备注</th>"
        "<th>操作</th></tr></thead><tbody>%s</tbody></table></div>"
        % ("".join(cells) or "<tr><td colspan=13 class=empty>没有符合条件的记录</td></tr>"))
    return head + filt + table


def _klass_html():
    """按班级汇总（12-18 加）。"""
    ks = Ledger.klass_summary()
    tot_n = sum(int(r["n"]) for r in ks)
    tot_q = sum(int(r["q"]) for r in ks)
    tot_a = sum(float(r["amt"] or 0) for r in ks)
    cells = "".join(
        "<tr><td data-l='班级'><b>%s</b></td><td class=num data-l='单'>%d</td>"
        "<td class=num data-l='件'>%d</td><td class=num data-l='金额'>¥%s</td>"
        "<td data-l='操作'><a class='btn sm g' href='/admin?tab=ledger&kl=%s'>看明细</a></td></tr>"
        % (esc(r["k"]), int(r["n"]), int(r["q"]), money(r["amt"] or 0), esc(r["k"])) for r in ks)
    return (
        "<h1>班级汇总</h1><p class=s>只统计未取消的订单 · 共 <b>%d</b> 个班级 / <b>%d</b> 单 / <b>%d</b> 件 / ¥<b>%s</b>"
        "<a class='btn sm g' href='/admin?tab=ledger'>返回台账</a></p>"
        "<div class=tw><table style='min-width:520px'><thead><tr><th>班级</th><th>单数</th><th>件数</th>"
        "<th>金额</th><th>操作</th></tr></thead><tbody>%s</tbody>"
        "<tfoot><tr><th>合计</th><th class=num>%d</th><th class=num>%d</th><th class=num>¥%s</th><th></th></tr></tfoot>"
        "</table></div>"
        % (len(ks), tot_n, tot_q, money(tot_a),
           cells or "<tr><td colspan=5 class=empty>暂无预订记录</td></tr>", tot_n, tot_q, money(tot_a)))


def _waitlist_html():
    """候补名单（12-19 加）：商品登记已满时登记的意向名单。"""
    rows = Waitlist.rows()
    live = [r for r in rows if (r["status"] or "候补中") == "候补中"]
    cells = []
    for r in rows:
        st = r["status"] or "候补中"
        cells.append(
            "<tr><td data-l='候补编号'><code>%s</code></td><td class=sk data-l='时间'>%s</td>"
            "<td data-l='商品'>%s</td><td class=num data-l='×'>%d</td>"
            "<td class=sk data-l='规格'>%s</td><td data-l='姓名'>%s</td><td data-l='班级'>%s</td>"
            "<td class=sk data-l='联系'>%s</td>"
            "<td class='%s' data-l='状态'><span class='dot %s'></span>%s</td>"
            "<td data-l='操作'><form method=post action='/admin/wlstatus' class=op>"
            "<input type=hidden name=code value='%s'>"
            "<select name=status class=sm onchange='this.form.submit()'>%s</select>"
            "</form></td></tr>" % (
                esc(r["code"]), esc((r["created_at"] or "")[:19]), esc(r["ptitle"]),
                int(r["qty"] or 0), esc(r["spec"]), esc(r["name"]), esc(r["klass"] or ""),
                esc(r["contact"]),
                "" if st == "候补中" else "st-c", "" if st == "候补中" else "c", esc(st),
                esc(r["code"]),
                "".join("<option%s>%s</option>" % (" selected" if s == st else "", s)
                        for s in ("候补中", "已通知", "已成交", "已取消"))))
    return (
        "<h1>候补名单</h1>"
        "<p class=s>共 <b>%d</b> 条 · 候补中 <b>%d</b> 条 · 候补不占库存，转正需在预订单里手工登记</p>"
        "<div class=tw><table style='min-width:760px'><thead><tr><th>候补编号</th><th>时间</th>"
        "<th>商品</th><th>数量</th><th>规格</th><th>姓名</th><th>班级</th><th>联系方式</th>"
        "<th>状态</th><th>操作</th></tr></thead><tbody>%s</tbody></table></div>"
        % (len(rows), len(live),
           "".join(cells) or "<tr><td colspan=10 class=empty>暂无候补记录</td></tr>"))


@bp.post("/admin/wlstatus")
def admin_wlstatus():
    if not is_admin():
        return Response("unauthorized", 401)
    code = (request.form.get("code") or "").strip()
    status = (request.form.get("status") or "").strip()
    if status not in ("候补中", "已通知", "已成交", "已取消"):
        return redirect("/admin?tab=waitlist&msg=状态值无效")
    Waitlist.set_status(code, status)
    audit.log("set_waitlist", "%s → %s" % (code, status))
    return redirect("/admin?tab=waitlist&msg=" + urllib.parse.quote("已更新 %s → %s" % (code, status)))


def _users_html():
    """账号管理（12-21 加）：封禁 / 解封。"""
    q = (request.args.get("q") or "").strip()[:40]
    f_b = (request.args.get("b") or "").strip()
    msg = request.args.get("msg") or ""
    rows = User.rows()
    n_all = len(rows)
    n_ban = sum(1 for r in rows if r.get("banned"))

    def keep(r):
        if f_b == "1" and not r.get("banned"):
            return False
        if f_b == "0" and r.get("banned"):
            return False
        if q:
            blob = " ".join(str(r.get(k) or "") for k in ("phone", "name", "klass")).lower()
            if q.lower() not in blob:
                return False
        return True

    rows = [r for r in rows if keep(r)]
    back = "/admin?" + urllib.parse.urlencode({"tab": "users", "q": q, "b": f_b})
    cells = []
    for r in rows:
        banned = bool(r.get("banned"))
        if banned:
            why = (r.get("ban_reason") or "").strip()
            st = ("<span class='dot x'></span><b style='color:#d1242f'>已封禁</b>"
                  + (" <span style='font-size:11px;color:#5b6168'>%s</span>" % esc(why) if why else ""))
            op = ("<form method=post action='/admin/users/ban' class=op>"
                  "<input type=hidden name=uid value='%d'><input type=hidden name=back value='%s'>"
                  "<input type=hidden name=action value=unban>"
                  "<button type=submit class='sm g'>解封</button></form>")
        else:
            st = "<span class='dot c'></span>正常"
            op = ("<form method=post action='/admin/users/ban' class=op>"
                  "<input type=hidden name=uid value='%d'><input type=hidden name=back value='%s'>"
                  "<input type=hidden name=action value=ban>"
                  "<input name=reason placeholder='原因（可空）' maxlength=40>"
                  "<button type=submit class='sm d'>封禁</button></form>")
        cells.append(
            "<tr><td data-l='手机号'><b>%s</b></td><td data-l='姓名'>%s</td>"
            "<td data-l='班级'>%s</td><td class='sk num' data-l='订单'>%d</td>"
            "<td class=sk data-l='时间'>%s</td><td data-l='状态'>%s</td>"
            "<td data-l='操作'>%s</td></tr>"
            % (esc(r.get("phone")), esc(r.get("name")), esc(r.get("klass") or ""),
               int(r.get("orders") or 0), esc((r.get("created_at") or "")[:19]), st,
               op % (int(r["id"]), esc(back))))
    opts = "".join("<option value='%s'%s>%s</option>" % (v, " selected" if f_b == v else "", t)
                   for v, t in (("", "全部状态"), ("0", "正常"), ("1", "已封禁")))
    head = (
        "<h1>账号管理</h1>"
        "<p class=s>共 <b>%d</b> 个账号 · 正常 <b>%d</b> · 已封禁 <b>%d</b> · "
        "封禁后仍可登录、查看历史订单，但不能下单 / 候补 / 想要 / 取消；已有订单与取件码保留</p>"
        % (n_all, n_all - n_ban, n_ban))
    if msg:
        head += "<div class=msg>%s</div>" % esc(msg)
    filt = (
        "<form method=get action='/admin' class=lf>"
        "<input type=hidden name=tab value=users>"
        "<input name=q value='%s' placeholder='搜手机号 / 姓名 / 班级' style='max-width:220px'>"
        "<select name=b class=sm>%s</select>"
        "<button type=submit class=sm>筛选</button>"
        "<a class='btn sm g' href='/admin?tab=users'>清空</a>"
        "<span class=rs>命中 <b>%d</b> 人</span></form>" % (esc(q), opts, len(rows)))
    table = (
        "<div class=tw><table style='min-width:680px'><thead><tr><th>手机号</th><th>姓名</th>"
        "<th>班级</th><th class=num>有效订单</th><th>注册时间</th><th>状态</th><th>操作</th>"
        "</tr></thead><tbody>%s</tbody></table></div>"
        % ("".join(cells) or "<tr><td colspan=7 class=empty>没有符合条件的账号</td></tr>"))

    # 申诉列表（12-21 加）：被封账号从前台顶部警告条提交
    aps = Appeal.rows(100)
    n_pend = sum(1 for a in aps if (a.get("status") or "待处理") == "待处理")
    aps_back = "/admin?tab=users"
    a_cells = []
    for a in aps:
        st = (a.get("status") or "待处理")
        if st == "待处理":
            st_html = "<span class='dot x'></span><b style='color:#d1242f'>待处理</b>"
            op = ("<form method=post action='/admin/appeals/status' class=op>"
                  "<input type=hidden name=id value='%d'><input type=hidden name=back value='%s'>"
                  "<input type=hidden name=status value='已处理'>"
                  "<button type=submit class='sm'>标记已处理</button></form>")
        else:
            st_html = ("<span class='dot c'></span>%s <span style='font-size:11px;color:#5b6168'>%s</span>"
                       % (esc(st), esc((a.get("handled_at") or "")[:16])))
            op = ("<form method=post action='/admin/appeals/status' class=op>"
                  "<input type=hidden name=id value='%d'><input type=hidden name=back value='%s'>"
                  "<input type=hidden name=status value='待处理'>"
                  "<button type=submit class='sm g'>改回待处理</button></form>")
        a_cells.append(
            "<tr><td data-l='时间' class=sk>%s</td><td data-l='手机号'><b>%s</b></td>"
            "<td data-l='姓名'>%s</td><td data-l='申诉内容' style='white-space:pre-wrap'>%s</td>"
            "<td data-l='状态'>%s</td><td data-l='操作'>%s</td></tr>"
            % (esc((a.get("created_at") or "")[:16]), esc(a.get("phone")),
               esc(a.get("name")), esc(a.get("content")),
               st_html, op % (int(a["id"]), esc(aps_back))))
    a_table = (
        "<h2>封禁申诉</h2>"
        "<p class=s>共 <b>%d</b> 条 · 待处理 <b>%d</b>；被解封后申诉自动失效，账号可立即恢复正常下单</p>"
        "<div class=tw><table style='min-width:620px'><thead><tr><th>时间</th><th>手机号</th><th>姓名</th>"
        "<th>申诉内容</th><th>状态</th><th>操作</th></tr></thead><tbody>%s</tbody></table></div>"
        % (len(aps), n_pend,
           "".join(a_cells) or "<tr><td colspan=6 class=empty>暂无申诉</td></tr>"))
    return head + filt + table + a_table


@bp.post("/admin/appeals/status")
def admin_appeals_status():
    """申诉处理标记（12-21 加）。"""
    if not is_admin():
        return Response("unauthorized", 401)
    back = (request.form.get("back") or "").strip()
    if not back.startswith("/admin"):
        back = "/admin?tab=users"
    try:
        aid = int(request.form.get("id") or 0)
    except Exception:
        aid = 0
    st = (request.form.get("status") or "待处理").strip()
    if st not in ("待处理", "已处理"):
        st = "待处理"
    Appeal.set_status(aid, st)
    audit.log("appeal_status", "%s → %s" % (aid, st))
    return redirect(back + ("&" if "?" in back else "?") + "msg="
                    + urllib.parse.quote("申诉 #%d 已标记为 %s" % (aid, st)))


@bp.post("/admin/users/ban")
def admin_users_ban():
    """封禁 / 解封账号（12-21 加）。"""
    if not is_admin():
        return Response("unauthorized", 401)
    back = (request.form.get("back") or "").strip()
    if not back.startswith("/admin"):
        back = "/admin?tab=users"
    try:
        uid = int(request.form.get("uid") or 0)
    except Exception:
        uid = 0
    act = (request.form.get("action") or "").strip()
    u = User.get_by_id(uid) if uid else None
    if not u:
        m = "账号不存在"
    elif act == "ban":
        reason = (request.form.get("reason") or "").strip()[:80]
        User.set_banned(uid, True, reason)
        audit.log("ban_user", "%s %s %s" % (u.get("phone"), u.get("name"), reason))
        m = "已封禁 %s（%s）" % (u.get("name"), u.get("phone"))
    elif act == "unban":
        User.set_banned(uid, False)
        audit.log("unban_user", "%s %s" % (u.get("phone"), u.get("name")))
        m = "已解封 %s（%s）" % (u.get("name"), u.get("phone"))
    else:
        m = "操作无效"
    return redirect(back + ("&" if "?" in back else "?") + "msg=" + urllib.parse.quote(m))


@bp.post("/admin/status")
def admin_status():
    if not is_admin():
        return Response("unauthorized", 401)
    code = (request.form.get("code") or "").strip()
    status = (request.form.get("status") or "").strip()
    back = (request.form.get("back") or "").strip()
    if not back.startswith("/admin"):
        back = "/admin?tab=ledger"
    if status not in ("已登记", "已取货", "已取消"):
        return redirect("/admin?msg=状态值无效")
    Ledger.set_status(code, status)
    audit.log("set_status", "%s → %s" % (code, status))
    sep = "&" if "?" in back else "?"
    return redirect(back + sep + "msg=" + urllib.parse.quote("已更新 %s → %s" % (code, status)))


def _ua_parse(ua):
    """粗解析 UA：返回 (浏览器, 系统, 设备)。"""
    s = ua or ""
    br = "其他"
    for k, v in (("MicroMessenger", "微信"), ("QQ/", "QQ"), ("Edg/", "Edge"), ("OPR/", "Opera"),
                 ("Chrome/", "Chrome"), ("CriOS", "Chrome"), ("Firefox/", "Firefox"),
                 ("Safari/", "Safari"), ("curl/", "curl"), ("python-requests", "脚本")):
        if k in s:
            br = v
            break
    if "MicroMessenger" in s:
        br = "微信"
    os_ = "其他"
    for k, v in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                 ("HarmonyOS", "Harmony"), ("Windows", "Windows"), ("Mac OS X", "macOS"),
                 ("Linux", "Linux"), ("Darwin", "Darwin")):
        if k in s:
            os_ = v
            break
    if "DarockBrowser" in s:
        br = "Darock"
    dev = "手机" if os_ in ("iPhone", "Android", "Harmony") else ("平板" if os_ == "iPad" else "电脑")
    return br, os_, dev


def _host_of(ref):
    try:
        from urllib.parse import urlparse
        h = urlparse(ref or "").netloc
        return h or "站内"
    except Exception:
        return "站内"


def _visits_html():
    n, uv, uip, tn, resv = Visits.stats()
    rows = Visits.rows(300)
    cells = []
    for r in rows:
        br, os_, dev = _ua_parse(r["ua"])
        blob = r["blob"] or ""
        pretty = blob
        try:
            pretty = json.dumps(json.loads(blob), ensure_ascii=False, indent=1)
        except Exception:
            pass
        extra = ""
        if blob:
            try:
                b = json.loads(blob)
                keys = (("tz", "时区"), ("langs", "语言"), ("win", "窗口"), ("mem", "内存GB"),
                        ("cores", "核数"), ("conn", "网络"), ("gpu", "GPU"), ("canvas", "画布指纹"),
                        ("touch", "触控点"), ("qs", "参数"), ("battery", "电量"))
                extra = " · ".join("%s %s" % (lab, b.get(k)) for k, lab in keys if b.get(k))
            except Exception:
                extra = ""
        detail = ("<details><summary>看</summary><code style='white-space:pre-wrap;font-size:11px'>%s</code>"
                  "<div style='font-size:11px;color:#8a8f98;margin-top:4px'>UA %s</div>"
                  "<div style='font-size:11px;color:#8a8f98'>Ref %s · Lang %s · 国家 %s</div></details>"
                  % (esc(pretty or "（无 JS 回传）"), esc(r["ua"]), esc(r["ref"]),
                     esc(r["lang"]), esc(r["country"])))
        cells.append(
            "<tr><td data-l='时间'>%s</td><td data-l='访客'><code>%s</code></td>"
            "<td class=sk data-l='IP'>%s</td><td class=sk data-l='设备'>%s / %s / %s</td>"
            "<td class=sk data-l='屏幕'>%s%s</td><td class=sk data-l='时区'>%s</td>"
            "<td data-l='来源'>%s</td><td data-l='页面'>%s</td>"
            "<td class=num data-l='停留'>%ss / %d%%</td>"
            "<td class=sk data-l='详情'>%s</td></tr>" % (
                esc(r["ts"]), esc((r["vid"] or "")[:8]), esc(r["ip"]),
                esc(br), esc(os_), esc(dev),
                esc(r["scr"] or "—"), (" · " + esc(extra)) if extra else "",
                esc(r["tz"] or "—"), esc(_host_of(r["ref"]) if r["ref"] else "直接"),
                esc(r["path"]), int(r["dur"] or 0), int(r["scroll"] or 0),
                detail)
        )
    return (
        "<h1>访问记录</h1><p class=s>总访问 <b>%d</b> · 独立访客 <b>%d</b> · 独立 IP <b>%d</b>"
        " · 今日 <b>%d</b> · 已产生预订 <b>%d</b> 单"
        "<a class='btn sm g' href='admin/visits.csv'>导出 CSV</a></p>"
        "<p class=s>独立访客靠 afu_vid 长期 cookie 算；设备详情由前端 JS 回传，无 JS 的只记 IP/UA/来源。</p>"
        "<div class=tw><table><thead><tr><th>时间</th><th>访客</th><th>IP</th><th>浏览器/系统/设备</th>"
        "<th>屏幕 · 特征</th><th>时区</th><th>来源</th><th>页面</th><th>停留</th><th>完整信息</th>"
        "</tr></thead><tbody>%s</tbody></table></div>"
        % (n, uv, uip, tn, resv,
           "".join(cells) or "<tr><td colspan=10 class=empty>暂无访问记录</td></tr>"))


@bp.get("/admin/visits.csv")
def admin_visits_csv():
    if not is_admin():
        return Response("unauthorized", 401)
    audit.log("export_csv", "visits.csv 访问记录（含 IP/UA）")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["时间", "访客ID", "IP", "国家", "浏览器", "系统", "设备", "UA", "页面", "来源",
                "语言头", "屏幕", "DPR", "时区", "平台", "停留秒", "滚动%", "详情JSON"])
    for r in Visits.rows(5000):
        br, os_, dev = _ua_parse(r["ua"])
        w.writerow([r["ts"], r["vid"], r["ip"], r["country"], br, os_, dev, r["ua"], r["path"],
                    r["ref"], r["lang"], r["scr"], r["dpr"], r["tz"], r["plat"], r["dur"],
                    r["scroll"], r["blob"]])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=visits.csv"})


def _goods_html(msg=""):
    items = Catalog.all()
    cards = []
    for p in items:
        d = Catalog.decorate(p)
        img = ("<img src='/s/img/%s' alt=''>" % esc(d["image"])) if d["image"] else "<img alt=''>"
        st = "已截止" if d["closed"] else ("未开放" if d.get("not_open") else ("登记已满" if d["left"] == 0 else "在售"))
        dot = "x" if (d["closed"] or d.get("not_open") or d["left"] == 0) else "c"
        cards.append(
            "<div class=card>%s<div class=n>%s%s</div>"
            "<div class=p><b>¥%s</b> · 库存 %s · 已订 %d · <span class='dot %s'></span>%s</div>"
            "<div class=op><a class='btn sm g' href='/admin?tab=goods&edit=%d'>编辑</a>"
            "<form method=post action='/admin/goods/del' onsubmit=\"return confirm('删除 %s ？')\">"
            "<input type=hidden name=id value='%d'>"
            "<button type=submit class='sm d'>删除</button></form></div></div>"
            % (img, esc(d.get("title")), " <span class='tg'>置顶</span>" if p.get("pinned") else "",
               money(d["price"]), esc(d.get("stock")), d["taken"], dot, st,
               d["id"], esc(d.get("title")), d["id"]))
    edit = None
    if request.args.get("edit"):
        edit = Catalog.find(int(request.args.get("edit")))
    return (
        "<h1>商品管理</h1><p class=s>共 %d 个商品 · 新增或改完立即生效，不用重启</p>%s%s"
        "<h2>%s</h2>%s<h2>全部商品</h2><div class=grid>%s</div>"
        % (len(items), ("<div class=msg>%s</div>" % esc(msg)) if msg else "",
           "<p class=s><a href='/admin?tab=goods'>+ 新增商品</a></p>",
           "编辑商品 #%d" % edit["id"] if edit else "新增商品",
           _goods_form(edit), "".join(cards) or "<p class=s>暂无商品</p>"))


def _goods_form(p):
    p = p or {}
    specs = specs_of(p)
    spec_txt = "\n".join("%s%s" % (s["name"], ("=%s" % s["price"]) if s["price"] is not None else "")
                         for s in specs)
    cfg = Shop.config()
    cats = cfg.get("categories") or ["其他"]
    cur = p.get("cat") or "其他"
    cat_opts = "".join("<option%s>%s</option>" % (" selected" if c == cur else "", esc(c))
                       for c in dict.fromkeys(list(cats) + [cur]))
    img = ("<img src='/s/img/%s' alt='' style='max-width:120px;display:block;margin-bottom:6px'>"
           % esc((p.get("images") or [""])[0])) if (p.get("images") or [""])[0] else ""
    return (
        "<form method=post action='/admin/goods' enctype='multipart/form-data' class=card "
        "style='max-width:520px'>"
        "<input type=hidden name=id value='%s'>"
        "<div class='grid f2'>"
        "<div><label>商品名 *</label><input name=title required value='%s'></div>"
        "<div><label>分类</label><select name=cat>%s</select></div>"
        "<div><label>主价（元）*</label><input name=price required value='%s'></div>"
        "<div><label>划线原价（可空）</label><input name=orig_price value='%s'></div>"
        "<div><label>库存（0=不限）</label><input name=stock value='%s'></div>"
        "<div><label>每人限购（0=不限）</label><input name=per_limit value='%s'></div>"
        "<div><label>角标（可空，如 热销）</label><input name=tag value='%s'></div>"
        "<div><label>预订截止（可空，例 2026-12-20 20:00）</label>"
        "<input name=deadline value='%s'></div>"
        "<div><label>副标题</label><input name=subtitle value='%s'></div>"
        "<div><label>排序</label><select name=pinned>%s</select></div>"
        "</div>"
        "<div style='margin-top:10px'><label style='font-size:12px;color:#666'>规格（每行一个，"
        "可写 名称=价格，例：加厚款=39.9；不写价格则用主价）</label>"
        "<textarea name=specs rows=3>%s</textarea></div>"
        "<div style='margin-top:10px'><label style='font-size:12px;color:#666'>卖点（每行一条）</label>"
        "<textarea name=bullets rows=3>%s</textarea></div>"
        "<div style='margin-top:10px'><label style='font-size:12px;color:#666'>商品说明</label>"
        "<textarea name=desc rows=4>%s</textarea></div>"
        "<div style='margin-top:10px'>%s<label style='font-size:12px;color:#666'>商品图（jpg/png/webp）</label>"
        "<input type=file name=image accept='image/*'></div>"
        "<div style='margin-top:14px'><button type=submit>保存</button> "
        "<a class='btn g' href='/admin?tab=goods' style='margin-left:8px'>取消</a></div>"
        "</form>" % (
            esc(p.get("id") or ""), esc(p.get("title")), cat_opts, esc(p.get("price")),
            esc(p.get("orig_price") or ""), esc(p.get("stock") if p.get("stock") is not None else ""),
            esc(p.get("per_limit") or ""),
            esc(p.get("tag") or ""), esc(p.get("deadline") or ""), esc(p.get("subtitle") or ""),
            "<option value='0'%s>按添加顺序</option><option value='1'%s>置顶</option>"
            % ("" if p.get("pinned") else " selected", " selected" if p.get("pinned") else ""),
            esc(spec_txt), esc("\n".join(p.get("bullets") or [])), esc(p.get("desc") or ""), img))


@bp.post("/admin/goods")
def admin_goods():
    if not is_admin():
        return Response("unauthorized", 401)
    f = request.form
    try:
        pid = int(f.get("id") or 0)
    except Exception:
        pid = 0
    old = Catalog.find(pid) if pid else None

    def num(k, default=0.0):
        v = (f.get(k) or "").strip()
        try:
            return round(float(v), 2)
        except Exception:
            return default

    title = (f.get("title") or "").strip()[:60]
    if not title:
        return redirect("/admin?tab=goods&msg=商品名称不能为空")
    specs = []
    for line in (f.get("specs") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "|" in line:
            line, _, im = line.partition("|")
        else:
            im = ""
        if "=" in line:
            n, _, pr = line.partition("=")
            s = {"name": n.strip(), "price": _f(pr) if pr.strip() else None}
        else:
            s = {"name": line.strip()}
        if im.strip():
            s["img"] = im.strip()
        specs.append(s)
    item = {
        "id": pid, "title": title, "subtitle": (f.get("subtitle") or "").strip()[:80],
        "no_gate": bool((old or {}).get("no_gate")),
        "cat": (f.get("cat") or "其他").strip()[:20],
        "price": num("price"), "orig_price": num("orig_price"),
        "stock": int(num("stock")), "per_limit": max(0, int(num("per_limit"))), "tag": (f.get("tag") or "").strip()[:12],
        "pinned": (f.get("pinned") or "0").strip() == "1",
        "deadline": (f.get("deadline") or "").strip()[:20],
        "spec_label": ((f.get("spec_label") or (old or {}).get("spec_label") or "规格").strip() or "规格")[:12],
        "specs": specs,
        "bullets": [b.strip() for b in (f.get("bullets") or "").splitlines() if b.strip()][:8],
        "desc": (f.get("desc") or "").strip()[:2000],
        "images": list((old or {}).get("images") or []),
    }
    dl = item["deadline"]
    item["deadline_ts"] = 0
    if dl:
        try:
            item["deadline_ts"] = int(time.mktime(time.strptime(dl, "%Y-%m-%d %H:%M")))
        except Exception:
            item["deadline"] = ""
    up = request.files.get("image")
    if up and up.filename:
        ext = os.path.splitext(up.filename)[1].lower()
        if ext not in ALLOWED_EXT:
            return redirect("/admin?tab=goods&msg=图片仅支持 jpg / png / webp 格式")
        os.makedirs(IMG_DIR, exist_ok=True)
        name = "%s%s" % (uuid.uuid4().hex[:16], ext)
        up.save(os.path.join(IMG_DIR, name))
        item["images"] = [name]
    saved = Catalog.upsert(item)
    audit.log("save_goods", "#%s %s" % (saved["id"], saved["title"]))
    return redirect("/admin?tab=goods&msg=已保存 #%d %s" % (saved["id"], saved["title"]))


def _f(s):
    try:
        return round(float(str(s).strip()), 2)
    except Exception:
        return None


@bp.post("/admin/goods/del")
def admin_goods_del():
    if not is_admin():
        return Response("unauthorized", 401)
    try:
        pid = int(request.form.get("id") or 0)
    except Exception:
        pid = 0
    ok = Catalog.remove(pid)
    audit.log("del_goods", "#%d %s" % (pid, "ok" if ok else "不存在"))
    return redirect("/admin?tab=goods&msg=" + ("已删除 #%d" % pid if ok else "商品不存在"))


def _setting_html(msg=""):
    c = Shop.config()
    return (
        "<h1>店铺设置</h1><p class=s>改完立即生效，前台刷新就能看到</p>%s"
        "<form method=post action='/admin/setting' class=card style='max-width:520px'>"
        "<div class='grid f2'>"
        "<div><label>店名</label><input name=name value='%s'></div>"
        "<div><label>一句话介绍</label><input name=tagline value='%s'></div>"
        "<div><label>取货地点</label><input name=place value='%s'></div>"
        "<div><label>取货时间</label><input name=time value='%s'></div>"
        "<div><label>开放说明（预订开始时间，空=立刻可订）</label><input name=open value='%s'></div>"
        "<div><label>实际放行时间（隐藏，可选；空=同上）</label><input name=open_gate value='%s'></div>"
        "<div><label>截止说明</label><input name=deadline value='%s'></div>"
        "<div><label>主办单位</label><input name=host value='%s'></div>"
        "<div><label>负责人</label><input name=seller_name value='%s'></div>"
        "<div><label>负责人联系方式</label><input name=seller_contact value='%s'></div>"
        "<div><label>分类（逗号分隔）</label><input name=categories value='%s'></div>"
        "</div>"
        "<div style='margin-top:10px'><label style='font-size:12px;color:#666'>顶部公告</label>"
        "<input name=notice value='%s'></div>"
        "<div style='margin-top:10px'><label style='font-size:12px;color:#666'>"
        "分类单独开定（每行 分类|时间，留空=跟随全店开放时间）</label><textarea name=cat_open rows=2>%s</textarea></div>"
        "<div style='margin-top:10px'><label style='font-size:12px;color:#666'>取货规则（每行一条）</label><textarea name=rules rows=3>%s</textarea></div>"
        "<div style='margin-top:10px'><label style='font-size:12px;color:#666'>"
        "常见问题（每行 问|答）</label><textarea name=faq rows=4>%s</textarea></div>"
        "<div style='margin-top:10px'><label style='font-size:12px;color:#666'>页脚</label>"
        "<input name=footer value='%s'></div>"
        "<div class='grid f2' style='margin-top:10px'>"
        "<div><label>放行速率（人/秒，0=关闭排队）</label><input name=queue_rate value='%s'></div>"
        "<div><label>免排队名额（瞬时入场上限）</label><input name=queue_burst value='%s'></div>"
        "</div>"
        "<div style='margin-top:14px'><button type=submit>保存设置</button></div>"
        "</form>" % (
            ("<div class=msg>%s</div>" % esc(msg)) if msg else "",
            esc(c.get("name")), esc(c.get("tagline")),
            esc((c.get("pickup") or {}).get("place")), esc((c.get("pickup") or {}).get("time")),
            esc((c.get("pickup") or {}).get("open")),
            esc((c.get("pickup") or {}).get("open_gate")),
            esc((c.get("pickup") or {}).get("deadline")),
            esc(c.get("host")), esc((c.get("seller") or {}).get("name")), esc((c.get("seller") or {}).get("contact")),
            esc("，".join(c.get("categories") or [])),
            esc(c.get("notice")),
            esc("\n".join("%s|%s" % (k, v) for k, v in (c.get("category_open") or {}).items())),
            esc("\n".join(c.get("rules") or [])),
            esc("\n".join("%s|%s" % (x.get("q", ""), x.get("a", "")) for x in (c.get("faq") or []))),
            esc(c.get("footer")),
            esc(c.get("queue_rate") or 0), esc(c.get("queue_burst", 30))))


@bp.post("/admin/setting")
def admin_setting():
    if not is_admin():
        return Response("unauthorized", 401)
    audit.log("set_shop", "改店铺设置")
    f = request.form
    c = Shop.config()
    c["name"] = (f.get("name") or "").strip()[:40] or c.get("name")
    c["tagline"] = (f.get("tagline") or "").strip()[:80]
    c["notice"] = (f.get("notice") or "").strip()[:120]
    c["footer"] = (f.get("footer") or "").strip()[:80]
    c["pickup"] = {"place": (f.get("place") or "").strip()[:60],
                   "time": (f.get("time") or "").strip()[:60],
                   "open": (f.get("open") or "").strip()[:60],
                   "open_gate": (f.get("open_gate") or "").strip()[:60] or (c.get("pickup") or {}).get("open_gate", ""),
                   "deadline": (f.get("deadline") or "").strip()[:60]}
    c["host"] = (f.get("host") or "").strip()[:30]
    c["seller"] = {"name": (f.get("seller_name") or "").strip()[:30],
                   "contact": (f.get("seller_contact") or "").strip()[:40]}
    cats = [x.strip() for x in (f.get("categories") or "").replace("，", ",").split(",") if x.strip()]
    c["categories"] = cats or ["全部"]
    co = {}
    for line in (f.get("cat_open") or "").splitlines():
        if "|" in line:
            k, _, v = line.partition("|")
            k, v = k.strip(), v.strip()
            if k and v:
                co[k] = v[:60]
    c["category_open"] = co
    c["rules"] = [x.strip() for x in (f.get("rules") or "").splitlines() if x.strip()][:8]
    faq = []
    for line in (f.get("faq") or "").splitlines():
        if "|" in line:
            q, _, a = line.partition("|")
            faq.append({"q": q.strip(), "a": a.strip()})
    c["faq"] = faq[:10]
    try:
        c["queue_rate"] = max(0.0, min(500.0, float((f.get("queue_rate") or "0").strip() or 0)))
    except ValueError:
        c["queue_rate"] = c.get("queue_rate") or 0
    try:
        c["queue_burst"] = max(0, min(5000, int(float((f.get("queue_burst") or "30").strip() or 30))))
    except ValueError:
        c["queue_burst"] = c.get("queue_burst", 30)
    Shop.save(c)
    return redirect("/admin?tab=setting&msg=设置已保存")


# ---------------------------------------------------------------- 官方邮件（公告）

_MAIL_CSS = (
    "<style>"
    ".mk{margin-top:6px}"
    ".mk label.sm{display:block;font-size:12px;color:#5b6168;margin:10px 0 4px}"
    ".pgrid{max-height:190px;overflow:auto;border:1px solid #dfe3e8;border-radius:6px;padding:6px;"
    "display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:2px 8px;font-size:12px}"
    ".pgrid label{display:flex;gap:5px;align-items:center;padding:3px 2px;font-weight:400}"
    ".pgrid span.n{color:#8a8f98;flex:none}"
    ".hint{font-size:12px;color:#8a8f98;margin-top:6px;line-height:1.6}"
    "</style>")


def _mask_phone(p):
    p = str(p or "")
    return p[:3] + "****" + p[-4:] if len(p) >= 11 else p


def _mail_who(r):
    to = [str(x) for x in (r.get("to") or [])]
    if not to:
        return "发给 全部"
    if "*" in to:
        return "发给 全部登录账号"
    tag = "（%s）" % r.get("target") if r.get("target") else ""
    lst = "、".join(_mask_phone(x) for x in to[:4]) + ("…" if len(to) > 4 else "")
    return "发给 %d 人%s · %s" % (len(to), tag, lst)


def _coupons_html(msg=""):
    """代金券管理（12-23 加）：看台账 / 按手机号发放 / 改金额 / 撤销核销 / 删除。"""
    rows = Coupons.all()
    used_n = sum(1 for r in rows if (r["used_at"] or ""))
    live_amt = sum(float(r["amount"] or 0) for r in rows if not (r["used_at"] or ""))
    trs = []
    for r in rows:
        used = bool(r["used_at"] or "")
        st = ("<span class='dot r'></span>已用" if used else "<span class='dot g'></span>未用")
        trs.append(
            "<tr><td data-l='编号'><code>#%d</code></td>"
            "<td data-l='手机号'>%s</td><td class=num data-l='金额'>¥%s</td>"
            "<td data-l='名称'>%s</td><td data-l='状态'>%s</td>"
            "<td class=sk data-l='核销'><code>%s</code> %s</td><td class=sk data-l='发放时间'>%s</td>"
            "<td data-l='操作'><form method=post action='/admin/coupons/op' class=op "
            "onsubmit=\"return this.act.value!='del'||confirm('删除这张券？')\">"
            "<input type=hidden name=id value='%d'>"
            "<input name=phone value='%s' style='width:96px' maxlength=20>"
            "<input name=amount value='%s' type=number step=0.01 min=0 style='width:62px'>"
            "<button class='sm' type=submit name=act value=save>改</button>"
            "%s<button class='sm d' type=submit name=act value=del>删</button></form></td></tr>"
            % (int(r["id"]), esc(r["phone"]), esc("%g" % float(r["amount"] or 0)),
               esc(r["title"] or "代金券"), st,
               esc(r["used_code"] or "—"), esc((r["used_at"] or "")[:16]),
               esc((r["created_at"] or "")[:16]), int(r["id"]),
               esc(r["phone"]), esc("%g" % float(r["amount"] or 0)),
               ("<button class='sm g' type=submit name=act value=release>恢复未用</button>" if used else "")))
    if not trs:
        trs = ["<tr><td class=empty colspan=8>还没有代金券</td></tr>"]
    return (
        "<h1>代金券</h1><p class=s>共 <b>%d</b> 张 · 未用 <b>%d</b> 张 / ¥<b>%g</b> · 已用 <b>%d</b> 张；"
        "按手机号发，前台结算时自动出现「使用代金券」</p>%s"
        "<form method=post action='/admin/coupons/add' class=card style='max-width:720px'>"
        "<div class=grid f2>"
        "<div><label>手机号（多个用逗号隔开）</label><input name=phone maxlength=400 placeholder='如 13800000000,13900000000'></div>"
        "<div><label>金额（元）</label><input name=amount type=number step=0.01 min=0 value='2'></div>"
        "<div><label>名称</label><input name=title maxlength=30 value='代金券'></div>"
        "<div><label>备注（内部，可不填）</label><input name=note maxlength=60></div>"
        "</div><div style='margin-top:12px'><button type=submit>发放</button></div></form>"
        "<div class=tw><table><thead><tr><th>编号</th><th>手机号</th><th>金额</th><th>名称</th>"
        "<th>状态</th><th>核销</th><th>发放时间</th><th>操作</th></tr></thead>"
        "<tbody>%s</tbody></table></div>"
        % (len(rows), sum(1 for r in rows if not (r["used_at"] or "")), live_amt, used_n,
           ("<div class=msg>%s</div>" % esc(msg)) if msg else "", "".join(trs)))


@bp.post("/admin/coupons/add")
def admin_coupons_add():
    if not is_admin():
        return Response("unauthorized", 401)
    f = request.form
    raw = (f.get("phone") or "").replace("，", ",").replace("、", ",").replace("\n", ",").replace(" ", ",")
    phones = [x.strip() for x in raw.split(",") if x.strip()]
    if not phones:
        return redirect("/admin?tab=coupons&msg=" + urllib.parse.quote("手机号不能空"))
    try:
        amount = round(float(f.get("amount") or 0), 2)
    except ValueError:
        amount = 0.0
    if amount <= 0:
        return redirect("/admin?tab=coupons&msg=" + urllib.parse.quote("金额必须大于 0"))
    title = (f.get("title") or "").strip()[:30] or "代金券"
    note = (f.get("note") or "").strip()[:60]
    for p in phones:
        Coupons.add(p, amount, title=title, note=note)
    audit.log("add_coupons", "%d 张 ¥%g（%s）" % (len(phones), amount, ",".join(phones)[:80]))
    return redirect("/admin?tab=coupons&msg=" + urllib.parse.quote(
        "已发放 %d 张 ¥%g 代金券" % (len(phones), amount)))


@bp.post("/admin/coupons/op")
def admin_coupons_op():
    if not is_admin():
        return Response("unauthorized", 401)
    f = request.form
    cid = (f.get("id") or "").strip()
    act = (f.get("act") or "").strip()
    if not cid.isdigit() or not Coupons.get(cid):
        return redirect("/admin?tab=coupons&msg=" + urllib.parse.quote("券不存在"))
    cid = int(cid)
    if act == "del":
        Coupons.delete(cid)
        audit.log("del_coupon", "#%d" % cid)
        msg = "已删除 #%d" % cid
    elif act == "release":
        Coupons.release(cid)
        audit.log("release_coupon", "#%d" % cid)
        msg = "#%d 已恢复为未用" % cid
    else:
        phone = (f.get("phone") or "").strip()
        try:
            amount = round(float(f.get("amount") or 0), 2)
        except ValueError:
            amount = 0.0
        old = Coupons.get(cid)
        if not phone or amount <= 0:
            return redirect("/admin?tab=coupons&msg=" + urllib.parse.quote("手机号和金额都要有效"))
        Coupons.update(cid, phone, amount, old["title"], old["note"])
        audit.log("edit_coupon", "#%d → %s ¥%g" % (cid, phone, amount))
        msg = "#%d 已改为 %s ¥%g" % (cid, phone, amount)
    return redirect("/admin?tab=coupons&msg=" + urllib.parse.quote(msg))


def _mails_html(msg=""):
    rows = Notices.all()
    cards = []
    for r in rows:
        to = [str(x) for x in (r.get("to") or [])]
        cards.append(
            "<div class=card style='max-width:720px;margin-bottom:10px'>"
            "<div class=op style='justify-content:space-between'>"
            "<div><b>%s</b> <span style='font-size:12px;color:#8a8f98'>%s · #%s</span>"
            "<div style='font-size:12px;color:%s;margin-top:3px'>%s</div></div>"
            "<form method=post action='/admin/mails/del' style='margin:0'>"
            "<input type=hidden name=id value='%s'>"
            "<button class='sm d' type=submit>撤回</button></form></div>"
            "<div style='white-space:pre-wrap;margin-top:8px;font-size:13px'>%s</div></div>"
            % (esc(r.get("title")), esc(r.get("at")), esc(r.get("id")),
               "#a15c00" if to else "#8a8f98", esc(_mail_who(r)),
               esc(r.get("id")), esc(r.get("body"))))
    prods = []
    for p in Catalog.all():
        pid = int(p.get("id") or 0)
        prods.append("<label><input type=checkbox name=pid value='%d'><span class=n>%d</span>%s</label>"
                     % (pid, pid, esc(str(p.get("title") or "")[:20])))
    return (
        _MAIL_CSS +
        "<h1>官方邮件</h1><p class=s>前台只读，页顶「邮件」里收。不填条件=发给所有人；填条件=只投给符合条件的账号</p>"
        "%s"
        "<form method=post action='/admin/mails' class=card style='max-width:720px'>"
        "<div><label style='display:block;font-size:12px;color:#5b6168;margin-bottom:4px'>标题</label>"
        "<input name=title maxlength=60 placeholder='例：预订已开放'></div>"
        "<div style='margin-top:10px'><label style='display:block;font-size:12px;color:#5b6168;margin-bottom:4px'>正文</label>"
        "<textarea id=mailBody name=body rows=6 maxlength=2000 placeholder='每行一条也行'></textarea>"
        "<input id=mailBodyW maxlength=2000 placeholder='正文' style='display:none'>"
        "<div class=hint id=mailBodyTip style='display:none'>手表上回车 = 换行</div></div>"
        "<div class=mk><label class=sm>收件人 · 手机号（多个用逗号隔开）</label>"
        "<input name=phones maxlength=400 placeholder='留空=不限'></div>"
        "<div class=mk><label class=sm>收件人 · 姓名</label>"
        "<input name=names maxlength=200 placeholder='留空=不限'></div>"
        "<div class=mk><label class=sm>收件人 · 班级</label>"
        "<input name=klasses maxlength=200 placeholder='如 207，多个用逗号隔开'></div>"
        "<div class=mk><label class=sm>收件人 · 买过/候补过哪些商品（可多选，留空=不限）</label>"
        "<div class=pgrid>%s</div></div>"
        "<div class=hint>各条件同时满足才命中；只算用手机号注册并登录的账号，没注册的人收不到。</div>"
        "<div style='margin-top:12px;display:flex;gap:8px'>"
        "<button class='sm g' type=submit name=act value=preview>预览收件人</button>"
        "<button type=submit name=act value=send>发送</button></div></form>"
        "<script>(function(){var ta=document.getElementById('mailBody'),inp=document.getElementById('mailBodyW'),"
        "tip=document.getElementById('mailBodyTip');if(!ta||!inp)return;"
        "if(window.matchMedia&&window.matchMedia('(max-width:480px)').matches){"
        "ta.style.display='none';inp.style.display='block';tip.style.display='block';"
        "ta.removeAttribute('name');inp.setAttribute('name','body');"
        "inp.addEventListener('input',function(){ta.value=inp.value;});"
        "inp.addEventListener('keydown',function(e){if(e.key==='Enter'||e.keyCode===13){"
        "e.preventDefault();inp.value+='\\n';ta.value=inp.value;}});"
        "inp.addEventListener('keypress',function(e){if(e.key==='Enter'||e.keyCode===13){"
        "e.preventDefault();}});"
        "}})();</script>"
        "<h2>已发送（%d）</h2>%s"
        % (("<div class=msg>%s</div>" % esc(msg)) if msg else "",
           "".join(prods) if prods else "<span style='color:#8a8f98'>暂无商品</span>",
           len(rows),
           "".join(cards) if cards else "<p class=s>还没有发过邮件</p>"))


@bp.post("/admin/mails")
def admin_mails_add():
    if not is_admin():
        return Response("unauthorized", 401)
    f = request.form
    phones, names, klasses = f.get("phones", ""), f.get("names", ""), f.get("klasses", "")
    pids = [x for x in f.getlist("pid") if str(x).strip().isdigit()]
    targeted = bool(_mail_cells(phones) or _mail_cells(names) or _mail_cells(klasses) or pids)
    to, unreg = ([], [])
    target = ""
    if targeted:
        to, unreg = mail_recipients(phones, names, klasses, pids)
        bits = []
        if _mail_cells(phones):
            bits.append("手机号 " + "、".join(_mask_phone(x) for x in _mail_cells(phones)[:6]))
        if _mail_cells(names):
            bits.append("姓名 " + "、".join(_mail_cells(names)[:6]))
        if _mail_cells(klasses):
            bits.append("班级 " + "、".join(_mail_cells(klasses)[:6]))
        if pids:
            bits.append("商品 #" + "、".join(pids[:8]))
        target = " · ".join(bits)
        if not to:
            extra = ("（未注册：%s）" % "、".join(_mask_phone(x) for x in unreg[:5])) if unreg else ""
            return redirect("/admin?tab=mails&msg=" + "没有匹配到已注册账号，未发送" + extra)
    if f.get("act") == "preview":
        if targeted:
            msg = "匹配 %d 人：%s" % (len(to), "、".join(_mask_phone(x) for x in to[:10]) + ("…" if len(to) > 10 else ""))
        else:
            msg = "没填条件 = 发给全部（已注册 %d 个账号）" % len(mail_recipients()[0])
        if unreg:
            msg += "；未注册收不到 %d 个" % len(unreg)
        audit.log("preview_mail", target or "all")
        return redirect("/admin?tab=mails&msg=" + msg + "（未发送）")
    try:
        nid = Notices.add(f.get("title"), f.get("body"), to=to or None, target=target)
    except ValueError as e:
        return redirect("/admin?tab=mails&msg=" + str(e))
    audit.log("send_mail", "#%d %s → %s" % (nid, (f.get("title") or "")[:40],
                                            (target + " = %d 人" % len(to)) if targeted else "全部"))
    return redirect("/admin?tab=mails&msg=" + ("已发送第 %d 封，投给 %d 人" % (nid, len(to)) if targeted
                                               else "已发送第 %d 封" % nid))


@bp.post("/admin/mails/del")
def admin_mails_del():
    if not is_admin():
        return Response("unauthorized", 401)
    try:
        nid = int(request.form.get("id") or 0)
    except Exception:
        nid = 0
    Notices.delete(nid)
    audit.log("del_mail", "#%d" % nid)
    return redirect("/admin?tab=mails&msg=已撤回第 %d 封" % nid)


# ---------------------------------------------------------------- 所见即所得编辑器

@bp.get("/edit")
def edit_page():
    pw = request.args.get("pw")
    if pw and hmac.compare_digest(pw, admin_password()):
        audit.log("admin_login", "ok edit")
        r = make_response(redirect("/edit"))
        r.set_cookie("shopadmin", _cookie(), max_age=90 * 86400, httponly=True, samesite="Lax",
                     secure=_is_https())
        return r
    if pw:
        audit.log("admin_login", "FAIL 口令错误")
    if not is_admin():
        return Response("需要口令：/edit?pw=xxx", 401, mimetype="text/plain")
    return send_from_directory(STATIC, "edit.html")


@bp.post("/api/edit/image")
def api_edit_image():
    if not is_admin():
        return jsonify(ok=False, err="unauthorized"), 401
    up = request.files.get("image")
    if not up or not up.filename:
        return jsonify(ok=False, err="没有文件"), 400
    ext = os.path.splitext(up.filename)[1].lower()
    if ext not in ALLOWED_EXT:
        return jsonify(ok=False, err="图片仅支持 jpg / png / webp"), 400
    os.makedirs(IMG_DIR, exist_ok=True)
    name = "%s%s" % (uuid.uuid4().hex[:16], ext)
    up.save(os.path.join(IMG_DIR, name))
    return jsonify(ok=True, name=name)


@bp.post("/api/edit/save")
def api_edit_save():
    if not is_admin():
        return jsonify(ok=False, err="unauthorized"), 401
    d = request.get_json(silent=True) or {}
    try:
        pid = int(d.get("id") or 0)
    except Exception:
        pid = 0
    old = Catalog.find(pid)
    if not old:
        return jsonify(ok=False, err="商品不存在"), 404
    title = (d.get("title") or "").strip()[:60]
    if not title:
        return jsonify(ok=False, err="商品名称不能为空"), 400

    def fnum(v):
        try:
            return round(float(str(v).strip()), 2)
        except Exception:
            return 0.0

    specs = []
    for s in (d.get("specs") or []):
        nm = (s.get("name") or "").strip()[:40]
        if not nm:
            continue
        pr = s.get("price")
        it = {"name": nm, "price": None if pr in (None, "") else _f(pr)}
        im = str(s.get("img") or "").strip()[:80]
        if im:
            it["img"] = im
        specs.append(it)
    item = dict(old)
    item.update({
        "id": pid, "title": title,
        "no_gate": bool(d.get("no_gate", (old or {}).get("no_gate"))),
        "subtitle": (d.get("subtitle") or "").strip()[:80],
        "cat": (d.get("cat") or "").strip()[:20] or "其他",
        "price": fnum(d.get("price")), "orig_price": fnum(d.get("orig_price")),
        "stock": max(0, int(fnum(d.get("stock")))),
        "per_limit": max(0, int(fnum(d.get("per_limit")))),
        "tag": (d.get("tag") or "").strip()[:12],
        "deadline": (d.get("deadline") or "").strip()[:20],
        "spec_label": (d.get("spec_label") or "").strip()[:12] or "规格",
        "specs": specs,
        "bullets": [str(b).strip()[:120] for b in (d.get("bullets") or []) if str(b).strip()][:8],
        "desc": (d.get("desc") or "").strip()[:2000],
        "images": [str(x) for x in (d.get("images") or []) if x][:9],
    })
    dl = item["deadline"]
    item["deadline_ts"] = 0
    if dl:
        try:
            item["deadline_ts"] = int(time.mktime(time.strptime(dl, "%Y-%m-%d %H:%M")))
        except Exception:
            item["deadline"] = ""
    saved = Catalog.upsert(item)

    def same(k):
        a, b = old.get(k), item.get(k)
        if k == "specs":
            return specs_of(old) == specs_of(item)
        if k in ("price", "orig_price", "stock", "deadline_ts"):
            try:
                return float(a or 0) == float(b or 0)
            except Exception:
                return False
        return a == b

    labels = (("title", "标题"), ("subtitle", "副标题"), ("price", "价格"), ("orig_price", "原价"),
              ("stock", "库存"), ("per_limit", "限购"), ("tag", "角标"), ("cat", "分类"), ("deadline", "截止"),
              ("specs", "规格"), ("bullets", "卖点"), ("desc", "说明"), ("images", "图片"))
    changed = [lab for k, lab in labels if not same(k)]
    summary = "；".join(changed) if changed else "无改动"
    snippet = "%s ¥%s" % (item["title"], money(item["price"]))
    if "标题" in changed or "价格" in changed:
        snippet = "「%s」→「%s」¥%s" % (str(old.get("title", "")), item["title"], money(item["price"]))
    try:
        with open(os.path.join(ROOT, "data", "edits.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "id": pid,
                                "changed": changed, "title": item["title"]},
                               ensure_ascii=False) + "\n")
    except Exception:
        pass
    _push("商品已提交 #%d" % pid, "%s｜改了：%s" % (snippet, summary))
    return jsonify(ok=True, id=pid, changed=changed, product=Catalog.decorate(saved))


@bp.get("/admin.csv")
def admin_csv():
    if not is_admin():
        return Response("unauthorized", 401)
    audit.log("export_csv", "reservations.csv 全量台账（含姓名/联系）")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["主码", "编号", "时间", "商品", "姓名", "班级", "联系方式", "规格", "数量", "单价", "抵扣", "金额", "状态", "备注"])
    for r in Ledger.rows("ASC"):
        amt = (r["unit_price"] or 0) * r["qty"] - (r["discount"] or 0)
        w.writerow([r["word"] if "word" in r.keys() else "", r["code"], r["created_at"], r["ptitle"], r["name"],
                    r["klass"] if "klass" in r.keys() else "", r["contact"], r["spec"],
                    r["qty"], money(r["unit_price"] or 0), money(r["discount"] or 0), money(amt),
                    r["status"] or "已登记", r["note"]])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=reservations.csv"})
