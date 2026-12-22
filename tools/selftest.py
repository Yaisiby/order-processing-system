#!/usr/bin/env python3
"""订单处理系统 回归自测（12-18）：买家自助取消闭环 + 后台筛选 + 安全项。

不落脏数据：测试账号/订单跑完即删。用法：python3 tools/selftest.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app  # noqa: E402
from shop import web as W  # noqa: E402
from shop.store import Ledger, db  # noqa: E402

PH = "13900001111"
FAILS = []


def chk(name, cond, extra=""):
    print("%-34s %s %s" % (name, "PASS" if cond else "FAIL", extra))
    if not cond:
        FAILS.append(name)


def cleanup():
    c = db()
    try:
        c.execute("DELETE FROM reservations WHERE contact=?", (PH,))
        c.execute("DELETE FROM users WHERE phone=?", (PH,))
        c.commit()
    finally:
        c.close()
    # 清掉自测触发的登录/注册限流计数，否则第二次跑会被自己拦
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from shop import dbx
        rdb = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "rate.db")
        rc = dbx.connect(rdb)
        rc.execute("DELETE FROM hits WHERE bucket LIKE 'login%' OR bucket LIKE 'reg%'")
        rc.commit()
        rc.close()
    except Exception as e:  # noqa: BLE001
        print("rate.db 清理失败：%s" % e)


cleanup()
c = app.test_client()

# 1) 注册 / 登录
r = c.post("/api/auth/register", json={"phone": PH, "name": "回归测试", "klass": "101",
                                       "password": "test123456"})
chk("注册", r.status_code == 200 and r.get_json().get("ok"), r.get_data(as_text=True)[:80])
r = c.post("/api/auth/login", json={"phone": PH, "password": "test123456"})
uid = (r.get_json().get("user") or {}).get("id")
chk("登录", r.status_code == 200 and uid, str(uid))

# 2) 造两条自己的订单（绕过"未开放"闸门，直接入库）
cc = db()
try:
    for i, (code, word) in enumerate((("TST-001", "测试甲"), ("TST-002", "测试乙"))):
        cc.execute(
            "INSERT INTO reservations(code,word,name,contact,klass,ptitle,spec,qty,unit_price,"
            "status,note,created_at,user_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'),?)",
            (code, word, "回归测试", PH, "101", "自测商品", "", 1, 8.0, "已登记", "", uid))
    cc.commit()
finally:
    cc.close()

# 3) /api/mine 能看到两条，且可取消
r = c.get("/api/mine")
j = r.get_json() or {}
items = j.get("items") or []
chk("我的订单=2", len(items) == 2, str(len(items)))
chk("can_cancel=True", all(i["can_cancel"] for i in items))

# 4) 取消自己的一单
r = c.post("/api/mine/cancel", json={"code": "TST-001"})
chk("自助取消", r.status_code == 200 and r.get_json().get("ok"), r.get_data(as_text=True)[:80])
r = c.post("/api/mine/cancel", json={"code": "TST-001"})
chk("重复取消被拒", r.status_code == 400, r.get_data(as_text=True)[:60])

# 5) 不能取消别人的单
cc = db()
try:
    cc.execute("INSERT INTO reservations(code,word,name,contact,klass,ptitle,spec,qty,unit_price,"
               "status,note,created_at,user_id) VALUES('OTH-001','别人单','张三','13700000000','102',"
               "'别人的商品','',1,8.0,'已登记','',datetime('now','localtime'),999999)")
    cc.commit()
finally:
    cc.close()
r = c.post("/api/mine/cancel", json={"code": "OTH-001"})
chk("越权取消被拒", r.status_code == 400, r.get_data(as_text=True)[:60])
cc = db()
try:
    cc.execute("DELETE FROM reservations WHERE code='OTH-001'")
    cc.commit()
finally:
    cc.close()

# 6) 未登录不能取消
c2 = app.test_client()
r = c2.post("/api/mine/cancel", json={"code": "TST-002"})
chk("未登录取消被拒", r.status_code == 401)

# 7) 后台：台账搜索 / 筛选 / 核销按钮 / 班级汇总
W.is_admin = lambda: True
W._guard = lambda: None
r = c.get("/admin?q=TST-002")
b = r.get_data(as_text=True)
chk("台账搜索命中", r.status_code == 200 and "TST-002" in b and "TST-001" not in b)
chk("核销按钮存在", ">核销<" in b)
r = c.get("/admin?st=已取消")
chk("状态筛选", r.status_code == 200 and "TST-001" in r.get_data(as_text=True))
r = c.get("/admin?tab=klass")
b = r.get_data(as_text=True)
chk("班级汇总页", r.status_code == 200 and "班级汇总" in b and "101" in b)

# 8) 安全项
r = c2.get("/")
h = r.headers
chk("X-Content-Type-Options", h.get("X-Content-Type-Options") == "nosniff")
chk("Referrer-Policy", h.get("Referrer-Policy") == "strict-origin-when-cross-origin")
chk("X-Frame-Options", h.get("X-Frame-Options") == "SAMEORIGIN")
r = c2.get("/s/index.html.bak-pw2-20261218-200359")
chk("bak 文件 404", r.status_code == 404, str(r.status_code))
r = c2.get("/s/nope.png")
chk("静态 404 是 JSON", r.status_code == 404 and "not found" in r.get_data(as_text=True))
r = c2.get("/definitely-not-a-page")
chk("页面 404 是中文页", r.status_code == 404 and "页面不存在" in r.get_data(as_text=True))
r = c2.get("/w/p/1")
wb = r.get_data(as_text=True)
chk("手表匿名不给下单", r.status_code == 200 and "<form" not in wb and "确认预订" not in wb)
r = c2.post("/w/reserve", data={"id": "1", "qty": "1"})
chk("手表匿名 POST 被拦", r.status_code == 302 and "/w/login" in (r.headers.get("Location") or ""),
    "%s %s" % (r.status_code, r.headers.get("Location")))

# 9) 登录限流
c3 = app.test_client()
codes = []
for _ in range(8):
    codes.append(c3.post("/api/auth/login", json={"phone": PH, "password": "wrong"}).status_code)
chk("登录限流生效", 429 in codes, str(codes))

cleanup()
print("\n%s  失败项：%s" % ("全部通过" if not FAILS else "有失败", FAILS or "无"))
sys.exit(1 if FAILS else 0)
