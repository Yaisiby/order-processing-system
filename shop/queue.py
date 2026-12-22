"""入场排队闸门：到店并发超过放行速率时，把访客挡在排队页，显示前方人数与预计时间。

配置走 shop.json：queue_rate（人/秒，0 或缺省=关闭）、queue_burst（免排队瞬时名额，默认 30）。
模型＝令牌桶（tokens 上限 burst，按 rate 回填）+ 票号队列（issued / served 严格先进先出）。
状态存 data/queue.db（SQLite WAL，多 worker 共享）；放行后发 afu_pass 签名 cookie，滑动续期。
"""
import os, time, sqlite3, hmac, hashlib, math

from . import dbx

from .store import ROOT, Shop

DB = os.path.join(ROOT, "data", "queue.db")
COOKIE = "afu_pass"
PASS_TTL = 600  # 放行凭据有效期（秒），每次放行请求滑动续期


def setting():
    cfg = Shop.config()
    try:
        rate = float(cfg.get("queue_rate") or 0)
    except Exception:
        rate = 0.0
    try:
        burst = int(cfg.get("queue_burst") if cfg.get("queue_burst") is not None else 30)
    except Exception:
        burst = 30
    return max(0.0, rate), max(0, burst)


def enabled():
    return setting()[0] > 0


def _secret():
    from .store import admin_password
    return ("afu-queue:" + (admin_password() or "afu")).encode()


def _conn():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = dbx.connect(DB, timeout=10, isolation_level=None)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=8000")
    _init(c)
    return c


def _init(c):
    c.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK (id=1), "
              "issued INTEGER NOT NULL, served INTEGER NOT NULL, "
              "tokens REAL NOT NULL, ts REAL NOT NULL)")
    # tokens=-1 作冷启动哨兵：第一次用时按 queue_burst 灌满
    c.execute("INSERT OR IGNORE INTO state (id, issued, served, tokens, ts) VALUES (1, 0, 0, -1, ?)",
              (time.time(),))


def _drain(served, issued, tokens, ts, now, rate, burst):
    """回填令牌并把已在等的人按票号放行。返回 (served, tokens)。"""
    if tokens < 0:
        tokens = float(burst)
        ts = now
    tokens = min(float(burst), tokens + rate * (now - ts))
    n = min(int(tokens), issued - served)
    if n > 0:
        served += n
        tokens -= n
    return served, tokens


def join(rate, burst):
    """取号。返回 (ticket, ahead, eta_s, admitted)。"""
    now = time.time()
    c = _conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        issued, served, tokens, ts = c.execute(
            "SELECT issued, served, tokens, ts FROM state WHERE id=1").fetchone()
        served, tokens = _drain(served, issued, tokens, ts, now, rate, burst)
        issued += 1
        ticket = issued
        if served == issued - 1 and tokens >= 1:
            served += 1
            tokens -= 1
            admitted = True
        else:
            admitted = False
        c.execute("UPDATE state SET issued=?, served=?, tokens=?, ts=? WHERE id=1",
                  (issued, served, tokens, now))
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()
    waiting = max(0, issued - served)
    if admitted:
        return ticket, 0, 0, True, waiting
    ahead = max(0, ticket - served - 1)
    eta = max(1, int(math.ceil(max(0.0, ticket - served - tokens) / rate)))
    return ticket, ahead, eta, False, waiting


def status(ticket, rate, burst):
    """只读估算。返回 (ahead, eta_s, admitted, waiting)。"""
    now = time.time()
    c = _conn()
    try:
        issued, served, tokens, ts = c.execute(
            "SELECT issued, served, tokens, ts FROM state WHERE id=1").fetchone()
    finally:
        c.close()
    if tokens < 0:
        tokens = float(burst)
        ts = now
    tokens = min(float(burst), tokens + rate * (now - ts))
    n = min(int(tokens), issued - served)
    served += n
    tokens -= n
    waiting = max(0, issued - served)
    if ticket <= served:
        return 0, 0, True, waiting
    ahead = ticket - served - 1
    eta = max(1, int(math.ceil(max(0.0, ticket - served - tokens) / rate)))
    return ahead, eta, False, waiting


def try_fast_admit(rate, burst):
    """无人排队且有令牌时直接放行（返回票号），省掉跳 /queue 的一整次往返；否则 None。"""
    now = time.time()
    c = _conn()
    try:
        issued, served, tokens, ts = c.execute(
            "SELECT issued, served, tokens, ts FROM state WHERE id=1").fetchone()
    finally:
        c.close()
    if tokens < 0:
        tokens, ts = float(burst), now
    tokens = min(float(burst), tokens + rate * (now - ts))
    served2, _t = _drain(served, issued, tokens, ts, now, rate, burst)
    if issued - served2 > 0 or _t < 1:
        return None
    ticket, ahead, eta, admitted, waiting = join(rate, burst)
    return ticket if admitted else None


def make_pass(ticket=None):
    exp = int(time.time()) + PASS_TTL
    sig = hmac.new(_secret(), ("pass:%d" % exp).encode(), hashlib.sha256).hexdigest()[:24]
    return "%d.%s" % (exp, sig)


def pass_ok(val):
    try:
        exp_s, sig = (val or "").split(".", 1)
        exp = int(exp_s)
    except Exception:
        return False
    if exp < int(time.time()):
        return False
    want = hmac.new(_secret(), ("pass:%d" % exp).encode(), hashlib.sha256).hexdigest()[:24]
    return hmac.compare_digest(want, sig)
