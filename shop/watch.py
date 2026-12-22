"""手表版（320×249）：服务端渲染 + htmx 局部导航 + Pico 打底。

布局：_frame 出外壳，_list_body/_detail_body/_ok_body 出内容；
资产（Pico / htmx / watch.css）都在 static/ 下本地托管，不走 CDN。
"""
import os
import re

from flask import Blueprint, request, redirect, Response, session
from urllib.parse import quote

from .store import Catalog, Ledger, reserve, specs_of, User, Appeal, now
from .web import esc, _reserve_gate, _rl_ok

bp = Blueprint("watch", __name__)

PER_PAGE = 3

ASSET = "/s"
STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


def _v(rel):
    """静态资源版本号（按 mtime）—— CDN 缓存 4h，改了文件要换 URL。"""
    try:
        return str(int(os.path.getmtime(os.path.join(STATIC, rel))))
    except Exception:
        return "0"

_SHELL = (
    "<!doctype html><html lang=zh-CN><head><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>{title}</title>"
    "<link rel=stylesheet href='{pico}'>"
    "<link rel=stylesheet href='{css}'>"
    "<script defer src='{js}' onload=\"htmx.config.responseHandling="
    "[{{code:'204',swap:false}},{{code:'[23]..',swap:true}},"
    "{{code:'[45]..',swap:true,error:false}},{{code:'...',swap:false}}]\"></script>"
    "</head><body{attr}>{body}</body></html>"
)


def _u(path):
    """带上反向代理前缀（公网挂在 /shop 下）。本地直连时前缀为空。"""
    return (request.headers.get("X-Forwarded-Prefix") or "").rstrip("/") + path


def _frame(title, body, status=200, boost=True):
    html = _SHELL.format(
        title=esc(title),
        pico=_u(ASSET + "/vendor/pico.classless.min.css?v=" + _v("vendor/pico.classless.min.css")),
        css=_u(ASSET + "/watch.css?v=" + _v("watch.css")),
        js=_u(ASSET + "/vendor/htmx.min.js?v=" + _v("vendor/htmx.min.js")),
        attr=" hx-boost=true" if boost else "",
        body=_ban_bar() + body,
    )
    resp = Response(html, status, mimetype="text/html; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _ban_user():
    """当前会话里的被封账号（12-21 加）；正常或未登录返回 None。"""
    uid = session.get("uid")
    if not uid:
        return None
    try:
        u = User.get_by_id(uid)
    except Exception:
        return None
    return u if (u and u.get("banned")) else None


def _ban_bar():
    """手表版顶部固定警告条（12-21 加）：登录态被封时每页都顶上一条，带申诉入口。"""
    u = _ban_user()
    if not u:
        return ""
    why = (u.get("ban_reason") or "").strip()
    return ("<div style='position:sticky;top:0;z-index:9;background:#d1242f;color:#fff;"
            "padding:4px 6px;font-size:11px;line-height:1.35'>"
            "<b>账号已被封禁</b>%s<span style='display:block'>仅可查看历史订单，"
            "<a href='%s/w/appeal' style='color:#fff;text-decoration:underline'>申诉</a></span></div>"
            % (("：" + esc(why)) if why else "", _u("")))


def _price(p):
    """¥主价 + 划线原价。"""
    out = "<span class=p><i>¥</i>%.2f</span>" % float(p.get("price") or 0)
    try:
        o = float(p.get("orig_price") or 0)
        if o > float(p.get("price") or 0):
            out += "<s>¥%.2f</s>" % o
    except Exception:
        pass
    return out


def _status_cls(text, left=None):
    if text in ("已截止", "登记已满"):
        return "st off"
    if left is not None and left <= 3:
        return "st low"
    return "st"


def _list_body(items, pg, pages):
    out = [
        "<header class=hd><b>商品预订</b><span>%d/%d · 共 %d 款</span></header>"
        % (pg, pages, len(items))
    ]
    chunk = items[(pg - 1) * PER_PAGE: pg * PER_PAGE]
    out.append("<main>")
    if not chunk:
        out.append("<p class=empty>暂无商品</p>")
    for p in chunk:
        d, ok, st = Catalog.status(p)
        out.append(
            "<a class=li href='%s'><span class=t>%s</span>"
            "<span class=m>%s<%s>%s</span></a>"
            % (_u("/w/p/%d" % int(p["id"])), esc(p.get("title", "")), _price(p),
               "span class='%s'" % _status_cls(st, d.get("left")), esc(st))
        )
    out.append("</main>")
    if pages > 1:
        nav = []
        if pg > 1:
            nav.append("<a href='%s'>上一页</a>" % _u("/w?p=%d" % (pg - 1)))
        nav.append("<span class=c>第 %d / %d 页</span>" % (pg, pages))
        if pg < pages:
            nav.append("<a href='%s'>下一页</a>" % _u("/w?p=%d" % (pg + 1)))
        out.append("<nav class=pg>%s</nav>" % "".join(nav))
    return "".join(out)


def _detail_body(p, err="", pre=None, uid=None):
    d, ok, st = Catalog.status(p)
    out = ["<a class=bk href='%s/w'>‹ 返回列表</a>" % _u(""),
           "<main><h1>%s</h1>" % esc(p.get("title", ""))]
    if p.get("subtitle"):
        out.append("<div class=sub>%s</div>" % esc(p.get("subtitle")))
    out.append("<div class=row>%s<span class='%s'>%s</span></div>"
               % (_price(p), _status_cls(st, d.get("left")), esc(st)))
    if p.get("desc"):
        out.append("<div class=desc>%s</div>" % esc(str(p["desc"])[:120]))
    if not ok:
        out.append("<div class=lk>该商品%s，请选择其他商品</div>" % esc(st))
        out.append("</main>")
        return "".join(out)

    pre = pre or {}
    if err:
        out.append("<div class=err>%s</div>" % esc(err))
    if not uid:
        out.append("<div class=lk>下单前请先登录</div>")
        out.append("<a class=subbtn href='%s/w/login?next=%s'>去登录</a>"
                   % (_u(""), quote("/w/p/%d" % int(p["id"]), safe="")))
        out.append("<div class=note>没有账号？请先用手机版页面注册，账号通用。</div>")
        out.append("</main>")
        return "".join(out)
    u = User.get_by_id(uid)
    if u and u.get("banned"):
        out.append("<div class=lk>账号已被封禁，仅可查看历史订单，无法下单。</div>")
        out.append("<a class=subbtn href='%s/w/appeal'>提交申诉</a>" % _u(""))
        out.append("</main>")
        return "".join(out)
    out.append("<form method=post action='%s/w/reserve' hx-boost=false>" % _u(""))
    out.append("<input type=hidden name=id value='%d'>" % int(p["id"]))
    specs = [s["name"] for s in specs_of(p)]
    if specs:
        out.append("<label>%s</label>" % esc(p.get("spec_label") or "规格"))
        chosen = pre.get("spec") or specs[0]
        for s in specs:
            on = " on" if chosen == s else ""
            ck = " checked" if chosen == s else ""
            out.append("<label class='opt%s'><input type=radio name=spec value='%s'%s>%s</label>"
                       % (on, esc(s), ck, esc(s)))
    out.append("<label>数量</label>")
    out.append("<input type=number name=qty min=1 max=99 value='%s'>" % esc(pre.get("qty") or "1"))
    out.append("<button class=subbtn type=submit>确认预订</button></form>")
    out.append("<div class=note>现货商品 · 仅受理预订登记，不收取货款；提交后按登记顺序预留。</div>")
    out.append("</main>")
    return "".join(out)


def _ok_body(code, word="", klass=""):
    if word:
        head = ("<div class=sub>取件码</div>"
                "<div class=code>%s</div><div class=sub>订单编号 %s</div>" % (esc(word), esc(code)))
    else:
        head = "<div class=sub>取件码</div><div class=code>%s</div>" % esc(code)
    return (
        "<header class=hd><b>预订已登记</b><span>商品已预留</span></header>"
        "<main>%s"
        "<div class=sub>请将取件码发送至负责人，按登记顺序预留并取货。</div>"
        "<div class=note>本页仅受理预订登记，不收取货款。</div>"
        "<a class=lkp href='%s/w'>返回商品列表</a>"
        "<a class=lkp href='%s/w/mine'>查看我的预订</a></main>"
        % (head, _u(""), _u(""))
    )


def _login_body(err="", pre=None, nxt="/w"):
    """手表版登录页（12-18 加：手表版下单也必须登录）。"""
    pre = pre or {}
    out = ["<header class=hd><b>登录</b><span>下单前请先登录</span></header>",
           "<main><form method=post action='%s/w/login' hx-boost=false>" % _u(""),
           "<input type=hidden name=next value='%s'>" % esc(nxt)]
    if err:
        out.append("<div class=err>%s</div>" % esc(err))
    out.append("<label>手机号</label>")
    out.append("<input type=text name=phone maxlength=11 inputmode=numeric placeholder='11 位手机号' value='%s'>"
               % esc(pre.get("phone") or ""))
    out.append("<label>密码</label>")
    out.append("<input type=password name=password placeholder='登录密码'>")
    out.append("<button class=subbtn type=submit>登录</button></form>")
    out.append("<div class=note>没有账号？请先用手机版页面注册，账号通用。</div>")
    out.append("<a class=lkp href='%s/w'>返回商品列表</a></main>" % _u(""))
    return "".join(out)


@bp.get("/w/login")
def watch_login_page():
    nxt = (request.args.get("next") or "/w").strip()
    if not nxt.startswith("/w"):
        nxt = "/w"
    if session.get("uid"):
        return redirect(_u(nxt))
    return _frame("登录", _login_body(pre={"phone": request.args.get("phone") or ""}, nxt=nxt))


@bp.post("/w/login")
def watch_login():
    phone = (request.form.get("phone") or "").strip()[:11]
    password = request.form.get("password") or ""
    nxt = (request.form.get("next") or "/w").strip()
    if not nxt.startswith("/w"):
        nxt = "/w"
    if not re.fullmatch(r"1[3-9]\d{9}", phone):
        return _frame("登录", _login_body("请填写 11 位手机号", {"phone": phone}, nxt), 400)
    if not password:
        return _frame("登录", _login_body("请填写密码", {"phone": phone}, nxt), 400)
    from .web import _rl_log, _client_ip
    from . import ratelimit as rl
    try:
        if rl.count(phone, "login_fail", 300) >= 6:
            _rl_log("login_ph", _client_ip())
            return _frame("登录", _login_body("该手机号登录错误次数过多，请 5 分钟后再试",
                                             {"phone": phone}, nxt), 429)
    except Exception:
        pass
    ok, res = User.login(phone, password)
    if not ok:
        try:
            rl.mark(phone, "login_fail")
        except Exception:
            pass
        return _frame("登录", _login_body("手机号或密码错误", {"phone": phone}, nxt), 401)
    try:
        rl.clear(phone, "login_fail")
    except Exception:
        pass
    session["uid"] = res["id"]
    session.permanent = True
    return redirect(_u(nxt))


@bp.get("/w")
def watch_list():
    items = Catalog.all()
    try:
        pg = max(1, int(request.args.get("p") or 1))
    except Exception:
        pg = 1
    pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)
    pg = min(pg, pages)
    return _frame("商品预订", _list_body(items, pg, pages))


@bp.get("/w/p/<int:pid>")
def watch_detail(pid):
    p = Catalog.find(pid)
    if not p:
        return _frame(
            "商品不存在",
            "<header class=hd><b>商品不存在</b></header>"
            "<main><p class=empty>该编号对应的商品不存在</p>"
            "<a class=lkp href='%s/w'>返回列表</a></main>" % _u(""),
            404,
        )
    return _frame(p.get("title", ""), _detail_body(p, uid=session.get("uid")))


@bp.post("/w/reserve")
def watch_reserve():
    try:
        pid = int(request.form.get("id") or 0)
    except Exception:
        pid = 0
    spec = (request.form.get("spec") or "").strip()[:80]
    pre = {"spec": spec, "qty": request.form.get("qty") or "1"}
    try:
        qty = max(1, min(99, int(request.form.get("qty") or 1)))
    except Exception:
        qty = 1
    p = Catalog.find(pid)
    if not p:
        return watch_detail(pid)
    uid = session.get("uid")
    if not uid:
        return redirect(_u("/w/login?next=%s" % quote("/w/p/%d" % pid, safe="")))
    u = User.get_by_id(uid)
    if u and u.get("banned"):
        return _frame(p.get("title", ""), _detail_body(p, uid=uid), 403)
    if not u:
        session.pop("uid", None)
        return redirect(_u("/w/login?next=%s" % quote("/w/p/%d" % pid, safe="")))
    blocked = _reserve_gate()
    if blocked:
        return _frame(p.get("title", ""), _detail_body(p, blocked, pre, uid), 429)
    ok, res = reserve(pid, u["name"], u["phone"], spec, qty, "",
                      request.headers.get("X-Forwarded-For", request.remote_addr or ""),
                      request.headers.get("User-Agent", ""), u.get("klass", ""),
                      user_id=u["id"])
    if not ok:
        return _frame(p.get("title", ""), _detail_body(p, res, pre, uid), 400)
    from .web import _client_ip
    _rl_ok(_client_ip(), qty)
    session["last_code"] = res
    return redirect(_u("/w/ok"))


PROBE_LOG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "jsprobe.log")


@bp.get("/w/probe")
def watch_probe():
    """一次性 JS 能力探测（不带 htmx，保持最简页面）。"""
    body = (
        "<header class=hd><b>JS 探测</b><span>看手表行不行</span></header>"
        "<main><div id=r class=note style='font-size:13px;color:#0e0f12'>未跑脚本</div>"
        "<script>(function(){var o={};"
        "o.js=1;o.vw=innerWidth;o.vh=innerHeight;o.dpr=devicePixelRatio||1;"
        "o.fetch=typeof fetch;o.ws=typeof WebSocket;o.ls=(function(){try{localStorage.x=1;return localStorage.x}catch(e){return 'err:'+e.name}})();"
        "o.ua=navigator.userAgent;o.href=location.href;"
        "o.css=typeof CSS!=='undefined'&&CSS.supports&&CSS.supports('display','flex');"
        "o.text=document.getElementById('r').textContent='脚本已运行 '+o.vw+'x'+o.vh+' dpr'+o.dpr;"
        "try{fetch('__P__/w/probe_report',{method:'POST',credentials:'omit',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:'d='+encodeURIComponent(JSON.stringify(o))}).then(function(r){document.getElementById('r').textContent+=' 回报'+r.status}).catch(function(e){document.getElementById('r').textContent+=' 回报失败'})}catch(e){document.getElementById('r').textContent+=' fetch抛错 '+e}"
        "})()</script></main>"
    ).replace("__P__", _u(""))
    return _frame("JS 探测", body, boost=False)


@bp.post("/w/probe_report")
def watch_probe_report():
    import time
    line = "%s %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), request.form.get("d", "")[:400],
                           (request.headers.get("User-Agent") or "")[:120])
    try:
        with open(PROBE_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        return Response("log fail %s" % e, 500)
    return ("ok", 200)


@bp.get("/w/appeal")
def watch_appeal():
    """手表版申诉页（12-21 加）：被封账号填一段说明提交。"""
    u = _ban_user()
    if not u:
        return _frame("申诉", "<header class=hd><b>申诉</b></header><main>"
                              "<p class=empty>当前账号未被封禁，无需申诉。</p>"
                              "<a class=lkp href='%s/w'>返回商品列表</a></main>" % _u(""), 400)
    last = Appeal.last_of(u["id"])
    tip = ""
    if last:
        tip = "<div class=note>上次申诉 %s（%s）</div>" % (
            esc((last.get("created_at") or "")[:16]), esc(last.get("status") or "待处理"))
    body = ("<header class=hd><b>提交申诉</b><span>说明情况</span></header>"
            "<main><form method=post action='%s/w/appeal' hx-boost=false>"
            "<label>申诉内容</label>"
            "<textarea name=content rows=3 maxlength=500 placeholder='请写明申诉理由'></textarea>"
            "<button class=subbtn type=submit>提交申诉</button></form>%s"
            "<div class=note>负责人会在后台看到你的申诉，解封后即可正常下单。</div>"
            "<a class=lkp href='%s/w'>返回商品列表</a></main>" % (_u(""), tip, _u("")))
    return _frame("申诉", body)


@bp.post("/w/appeal")
def watch_appeal_post():
    u = _ban_user()
    if not u:
        return _frame("申诉", "<header class=hd><b>申诉</b></header><main>"
                              "<p class=empty>当前账号未被封禁，无需申诉。</p>"
                              "<a class=lkp href='%s/w'>返回商品列表</a></main>" % _u(""), 400)
    content = (request.form.get("content") or "").strip()[:500]
    if len(content) < 5:
        body = ("<header class=hd><b>提交申诉</b><span>内容太短</span></header>"
                "<main><div class=err>申诉内容至少 5 个字</div>"
                "<form method=post action='%s/w/appeal' hx-boost=false>"
                "<label>申诉内容</label>"
                "<textarea name=content rows=3 maxlength=500>%s</textarea>"
                "<button class=subbtn type=submit>提交申诉</button></form>"
                "<a class=lkp href='%s/w'>返回商品列表</a></main>"
                % (_u(""), esc(content), _u("")))
        return _frame("申诉", body, 400)
    last = Appeal.last_of(u["id"])
    if last and (last.get("status") or "待处理") == "待处理" and (last.get("created_at") or "")[:16] == now()[:16]:
        body = ("<header class=hd><b>申诉已提交</b></header><main>"
                "<p class=empty>已收到你的申诉，请等待处理。</p>"
                "<a class=lkp href='%s/w'>返回商品列表</a></main>" % _u(""))
        return _frame("申诉", body, 200)
    Appeal.add(u["id"], u.get("phone", ""), u.get("name", ""), content)
    body = ("<header class=hd><b>申诉已提交</b></header><main>"
            "<p class=empty>负责人会在后台看到你的申诉，解封后即可正常下单。</p>"
            "<a class=lkp href='%s/w'>返回商品列表</a></main>" % _u(""))
    return _frame("申诉", body)


@bp.get("/w/mine")
def watch_mine():
    """手表版我的预订（12-21 加）：只读列表，被封账号也能看历史订单。"""
    uid = session.get("uid")
    if not uid:
        return redirect(_u("/w/login?next=/w/mine"))
    rows = Ledger.by_user_id(uid)
    out = ["<header class=hd><b>我的预订</b><a class=act href='%s/w'>返回</a></header><main>" % _u("")]
    if not rows:
        out.append("<p class=empty>还没有预订记录</p>")
    for r in rows:
        out.append(
            "<div class=card><b>%s</b><div class=note>%s%s × %s · %s 元</div>"
            "<div class=note>编号 %s · 取件码 %s · %s</div><div class=note>%s · %s</div></div>"
            % (esc(r["ptitle"]), esc(r["code"]), ((" · " + esc(r["spec"])) if r["spec"] else ""),
               int(r["qty"]), ("%.2f" % ((r["unit_price"] or 0) * r["qty"] - (r["discount"] or 0))),
               esc(r["code"]), esc(r["word"] or "—"), esc(r["status"] or "已登记"),
               esc((r["created_at"] or "")[:16]), esc(r["note"] or "")))
    out.append("</main>")
    return _frame("我的预订", "".join(out))


@bp.get("/w/ok")
def watch_ok():
    """取件码只从会话里取（12-18 改：不再走 URL 参数，避免取件码进日志/转发链）。"""
    code = (session.get("last_code") or "").strip()[:30]
    if not code:
        return redirect(_u("/w"))
    return _frame("预订成功", _ok_body(code, Ledger.word_of(code)))
