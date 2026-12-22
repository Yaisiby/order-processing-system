"""后台审计：谁在什么时候看过/导出/改过什么。写进加密的 shop.db 的 admin_audit 表。

审计失败只往 stderr 打一行，不影响业务。
"""
import os
import sys
import time

from . import dbx

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "shop.db")

_DDL = ("""CREATE TABLE IF NOT EXISTS admin_audit(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, ip TEXT, ua TEXT, action TEXT, detail TEXT)""")


def _req():
    try:
        from flask import request, has_request_context
        if not has_request_context():
            return "", ""
        ip = (request.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip() or request.remote_addr or ""
        ua = request.headers.get("User-Agent", "") or ""
        return ip[:64], ua[:300]
    except Exception:
        return "", ""


def log(action, detail=""):
    ip, ua = _req()
    try:
        c = dbx.connect(DB, timeout=5, isolation_level=None)
        c.execute(_DDL)
        c.execute("INSERT INTO admin_audit(ts,ip,ua,action,detail) VALUES(?,?,?,?,?)",
                  (time.strftime("%Y-%m-%d %H:%M:%S"), ip, ua, str(action)[:60], str(detail)[:300]))
        c.close()
    except Exception as e:  # noqa: BLE001
        print("[audit] 写审计失败: %r" % (e,), file=sys.stderr)


def rows(limit=200):
    try:
        c = dbx.connect(DB, timeout=5)
        c.execute(_DDL)
        rs = c.execute("SELECT ts,ip,ua,action,detail FROM admin_audit ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        c.close()
        return [tuple(r) for r in rs]
    except Exception as e:  # noqa: BLE001
        print("[audit] 读审计失败: %r" % (e,), file=sys.stderr)
        return []
