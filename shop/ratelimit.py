"""按 IP 的滑动窗口限流（落 sqlite，4 个 gunicorn worker 共享同一份计数）。

数据在 data/rate.db，表 hits(ip, bucket, ts)。每次 hit() 是一次短事务：
删该 (ip,bucket) 已过期的行 → 数窗口内剩余 → 没超限就写一条并放行。

用法：
    from . import ratelimit as rl
    if not rl.hit(ip, "reserve", 40, 60):
        return jsonify(ok=False, err="操作过于频繁，请稍后再试"), 429
成功类事件只想计数不想被拦时用 rl.mark(ip, "ok")，判限用 rl.count(ip, "ok", 600)。
"""
import os
import random
import sqlite3
import time

from . import dbx

DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "rate.db")
_ready = False


def _conn():
    global _ready
    c = dbx.connect(DB, timeout=10, isolation_level=None)
    c.execute("PRAGMA busy_timeout=10000")
    if not _ready:
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        c.execute("CREATE TABLE IF NOT EXISTS hits(ip TEXT, bucket TEXT, ts REAL, w REAL DEFAULT 1)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_hits ON hits(ip, bucket, ts)")
        _ready = True
    return c


def _count(c, ip, bucket, window):
    return int(c.execute("SELECT COALESCE(SUM(w),0) FROM hits WHERE ip=? AND bucket=? AND ts>=?",
                         (ip, bucket, time.time() - window)).fetchone()[0])


def count(ip, bucket, window):
    c = _conn()
    try:
        return _count(c, ip, bucket, window)
    finally:
        c.close()


def hit(ip, bucket, limit, window):
    """记一次并判限。窗口内已有 >= limit 次 → 返回 False（不计数）。"""
    ip = ip or "-"
    c = _conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM hits WHERE ip=? AND bucket=? AND ts<?", (ip, bucket, time.time() - window))
        if _count(c, ip, bucket, window) >= limit:
            c.execute("COMMIT")
            return False
        c.execute("INSERT INTO hits(ip,bucket,ts,w) VALUES(?,?,?,1)", (ip, bucket, time.time()))
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()
    _maybe_prune()
    return True


def mark(ip, bucket, n=1):
    """只记录不计限（成功事件用）。n=权重（购物车一张单里的件数）。"""
    c = _conn()
    try:
        c.execute("INSERT INTO hits(ip,bucket,ts,w) VALUES(?,?,?,?)",
                  (ip or "-", bucket, time.time(), max(1, int(n or 1))))
    except Exception:
        pass
    finally:
        c.close()
    _maybe_prune()


def clear(ip, bucket):
    """清掉某个 (ip/bucket) 的计数（登录成功后清失败次数用）。"""
    c = _conn()
    try:
        c.execute("DELETE FROM hits WHERE ip=? AND bucket=?", (ip or "-", bucket))
    except Exception:
        pass
    finally:
        c.close()


def _maybe_prune():
    """偶发清理一天前的行，别让表无限长。"""
    if random.random() > 0.01:
        return
    c = _conn()
    try:
        c.execute("DELETE FROM hits WHERE ts<?", (time.time() - 86400,))
    except Exception:
        pass
    finally:
        c.close()
