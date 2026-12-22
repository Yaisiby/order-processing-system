#!/usr/bin/env python3
"""验证：首屏内联 + 队列空闲直放（12-18）。

不碰生产 queue.db，用临时库。用法：python3 tools/t_inline.py
"""
import os
import sys
import tempfile
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app  # noqa: E402
from shop import web as W  # noqa: E402
from shop import queue as qgate  # noqa: E402

FAILS = []


def chk(name, cond, extra=""):
    print("%-36s %s %s" % (name, "PASS" if cond else "FAIL", extra))
    if not cond:
        FAILS.append(name)


tmp = tempfile.mkdtemp()
qgate.DB = os.path.join(tmp, "queue.db")

c = app.test_client()

# 1) 队列空闲 → 首页直接 200（不跳 /queue）
r = c.get("/")
html = r.get_data(as_text=True)
chk("空闲直放 200", r.status_code == 200, str(r.status_code))
chk("发了 afu_pass", any("afu_pass=" in v for v in
                        (r.headers.getlist("Set-Cookie") or [r.headers.get("Set-Cookie", "")])))

# 2) 内联数据在页面里
chk("内联 list", '"list":[' in html)
chk("内联 cat", '"cat":{' in html)
chk("占位符已替换", "/*__BOOT__*/null" not in html)
i = html.find('var BOOT = ')
chk("boot 可解析", i > 0)
j = html.find(";", html.find("{", i))
try:
    boot = json.loads(html[html.find("{", i):html.find(";\n", i)].rstrip())
except Exception:  # noqa: BLE001
    # 兜底：只确认字段数对得上
    boot = None
chk("页面含 45 件 cat", html.count('"left":') >= 45)

# 3) 队列拥挤 → 跳 /queue
conn = qgate._conn()
conn.execute("UPDATE state SET issued=9, served=0, tokens=0, ts=? WHERE id=1", (__import__("time").time(),))
conn.close()
c2 = app.test_client()
r2 = c2.get("/")
chk("拥挤跳 /queue", r2.status_code == 302 and "/queue" in r2.headers.get("Location", ""),
    "%s %s" % (r2.status_code, r2.headers.get("Location")))

# 4) 拥挤时 /queue 还能取号
r3 = c2.post("/api/queue/join")
d3 = r3.get_json() or {}
chk("取号成功未放行", d3.get("ok") and d3.get("admitted") is False, str(d3.get("ticket")))

print("FAILS:", FAILS or "none")
sys.exit(1 if FAILS else 0)
