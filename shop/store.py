#!/usr/bin/env python3
"""数据层：店铺配置 + 商品目录 + 预订台账（SQLite）。"""
import os, json, random, sqlite3, time, subprocess, tempfile, threading, fcntl, contextlib, re, string, hashlib, sys, copy

from . import dbx

_vlock = threading.Lock()


@contextlib.contextmanager
def _xlock():
    """跨进程 + 跨线程的互斥锁（flock），用于预订编号生成。"""
    with _vlock:
        try:
            os.makedirs(DATA, exist_ok=True)
            lf = open(os.path.join(DATA, ".reserve.lock"), "a+")
        except Exception:
            yield
            return
        try:
            fcntl.flock(lf, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(lf, fcntl.LOCK_UN)
            finally:
                lf.close()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
DB = os.path.join(DATA, "shop.db")
PRODUCTS_FILE = os.path.join(DATA, "products.json")
SHOP_FILE = os.path.join(DATA, "shop.json")
PASS_FILE = os.path.join(ROOT, "pass.txt")
IMG_DIR = os.path.join(ROOT, "static", "img")
PUSH = os.environ.get("SHOP_PUSH_CMD", "")
WORDLIB = os.environ.get("SHOP_WORDLIB", "")

_schema_done = False
_WORDPOOL = {"mtime": None, "words": None}


def _word_pool():
    """取件主码词库（成语 + 五言诗句），按文件 mtime 缓存。"""
    try:
        files = [os.path.join(WORDLIB, n) for n in ("idioms.txt", "poems5.txt")]
        mt = max(os.path.getmtime(f) for f in files)
        if _WORDPOOL["mtime"] == mt and _WORDPOOL["words"]:
            return _WORDPOOL["words"]
        words = []
        for f in files:
            with open(f, encoding="utf-8") as fh:
                words += [w.strip() for w in fh.read().split() if w.strip()]
        _WORDPOOL["mtime"], _WORDPOOL["words"] = mt, words
        return words
    except Exception:
        return []


def _pick_word(used):
    """从词库随机取一个未被用过的词，库空或全用过返回空串。"""
    cand = [w for w in _word_pool() if w not in used]
    return random.choice(cand) if cand else ""

DEFAULT_SHOP = {
    "name": "义卖预订", "tagline": "校内义卖 · 线上预订登记 · 现场取货结算",
    "notice": "本页仅受理预订登记，不收取货款；请于取货现场结算。",
    "pickup": {"place": "待公布", "time": "待公布", "deadline": "待公布"},
    "seller": {"name": "待公布", "contact": ""},
    "host": "主办方",
    "categories": ["全部"], "rules": [], "faq": [], "footer": "",
}


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S.") + "%06d" % (time.time_ns() // 1000 % 1000000)


def _cn_ts(txt):
    """把文案时间解析成时间戳（0=解析不了）。支持 "12月26日 20:00" / "2026-12-26 20:00"。"""
    txt = str(txt or "").strip()
    if not txt:
        return 0
    try:
        import re
        m = re.search(r"(\d{1,2})月(\d{1,2})日\s*(\d{1,2})[:：](\d{2})", txt)
        if m:
            mo, da, hh, mm = (int(x) for x in m.groups())
            return int(time.mktime((time.localtime().tm_year, mo, da, hh, mm, 0, 0, 0, -1)))
        m = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})", txt)
        if m:
            y, mo, da, hh, mm = (int(x) for x in m.groups())
            return int(time.mktime((y, mo, da, hh, mm, 0, 0, 0, -1)))
    except Exception:
        return 0
    return 0


def shop_deadline_ts(cfg=None):
    """全店预订截止时间戳（0=没设）。取 shop.json 的 pickup.deadline 文案。"""
    cfg = cfg if cfg is not None else Shop.config()
    return _cn_ts((cfg.get("pickup") or {}).get("deadline"))


def shop_open_ts(cfg=None):
    """全店预订开放时间戳（0=没设，一直可订）。取 shop.json 的 pickup.open 文案。
    若设了 pickup.open_gate，则以 open_gate 为准（前台文案仍显示 open）。"""
    pk = (cfg if cfg is not None else Shop.config()).get("pickup") or {}
    ts = _cn_ts(pk.get("open_gate"))
    return ts or _cn_ts(pk.get("open"))


def shop_open_text(cfg=None):
    cfg = cfg if cfg is not None else Shop.config()
    return str(((cfg.get("pickup") or {}).get("open")) or "").strip()


def category_open_text(cat, cfg=None):
    """某个分类单独的开定时间文案（空=没设，走全店时间）。取 shop.json 的 category_open[分类]。"""
    cfg = cfg if cfg is not None else Shop.config()
    co = cfg.get("category_open") or {}
    if not isinstance(co, dict):
        return ""
    return str(co.get(str(cat or "").strip()) or "").strip()


def category_open_ts(cat, cfg=None):
    return _cn_ts(category_open_text(cat, cfg))


def before_cat_open(cat, cfg=None):
    ts = category_open_ts(cat, cfg)
    return bool(ts and time.time() < ts)


def item_open_text(p):
    """单个商品自己的开放时间文案（空=没设，走分类/全店时间）。取商品字段 open。"""
    return str((p or {}).get("open") or "").strip()


def before_item_open(p):
    ts = _cn_ts(item_open_text(p))
    return bool(ts and time.time() < ts)


def past_shop_deadline(cfg=None):
    ts = shop_deadline_ts(cfg)
    return bool(ts and time.time() > ts)


def before_shop_open(cfg=None):
    ts = shop_open_ts(cfg)
    return bool(ts and time.time() < ts)


def next_open(cfg=None):
    """下一次开放预订（全店/分类/单品里最靠前的未来开放点），没有则 None。
    给前台页顶倒计时用：{"ts": 时间戳, "text": 原文案}。"""
    cfg = cfg if cfg is not None else Shop.config()
    now_ts = time.time()
    cands = []
    t = shop_open_ts(cfg)
    if t:
        cands.append((t, shop_open_text(cfg)))
    co = cfg.get("category_open") or {}
    if isinstance(co, dict):
        for _c, txt in co.items():
            ts = _cn_ts(txt)
            if ts:
                cands.append((ts, str(txt).strip()))
    try:
        for p in Catalog.all():
            if item_ungated(p):
                continue
            ts = _cn_ts(item_open_text(p))
            if ts:
                cands.append((ts, item_open_text(p)))
    except Exception:  # noqa: BLE001
        pass
    fut = [(ts, txt) for ts, txt in cands if ts > now_ts]
    if not fut:
        return None
    ts, txt = min(fut, key=lambda x: x[0])
    return {"ts": int(ts), "text": txt}


def item_ungated(p):
    """商品级豁免：no_gate=真 时无视全店/分类开放时间（临时样品用）。"""
    try:
        return bool((p or {}).get("no_gate"))
    except Exception:
        return False


def db():
    global _schema_done
    os.makedirs(DATA, exist_ok=True)
    c = dbx.connect(DB, timeout=15)
    c.row_factory = dbx.Row()
    c.execute("PRAGMA busy_timeout=15000")
    if not _schema_done:
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        c.execute("""CREATE TABLE IF NOT EXISTS reservations(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE, name TEXT, klass TEXT DEFAULT '', contact TEXT, spec TEXT,
            qty INTEGER, note TEXT, ip TEXT, ua TEXT, created_at TEXT,
            pid INTEGER DEFAULT 0, ptitle TEXT DEFAULT '',
            unit_price REAL DEFAULT 0, status TEXT DEFAULT '已登记', word TEXT DEFAULT '',
            batch TEXT DEFAULT '')""")
        cols = {r["name"] for r in c.execute("PRAGMA table_info(reservations)")}
        for col, ddl in (("pid", "INTEGER DEFAULT 0"), ("ptitle", "TEXT DEFAULT ''"),
                         ("unit_price", "REAL DEFAULT 0"), ("status", "TEXT DEFAULT '已登记'"),
                         ("klass", "TEXT DEFAULT ''"), ("word", "TEXT DEFAULT ''"),
                         ("batch", "TEXT DEFAULT ''"), ("discount", "REAL DEFAULT 0")):
            if col not in cols:
                c.execute("ALTER TABLE reservations ADD COLUMN %s %s" % (col, ddl))
        if "user_id" not in cols:
            c.execute("ALTER TABLE reservations ADD COLUMN user_id INTEGER DEFAULT 0")
        c.execute("""CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT UNIQUE, name TEXT, klass TEXT DEFAULT '',
            password_hash TEXT, salt TEXT, created_at TEXT)""")
        ucols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        for col, ddl in (("banned", "INTEGER DEFAULT 0"),
                         ("ban_reason", "TEXT DEFAULT ''"),
                         ("banned_at", "TEXT DEFAULT ''")):
            if col not in ucols:
                c.execute("ALTER TABLE users ADD COLUMN %s %s" % (col, ddl))
        c.execute("""CREATE TABLE IF NOT EXISTS appeals(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER DEFAULT 0, phone TEXT DEFAULT '', name TEXT DEFAULT '',
            content TEXT DEFAULT '', status TEXT DEFAULT '待处理',
            created_at TEXT DEFAULT '', handled_at TEXT DEFAULT '')""")
        c.execute("""CREATE TABLE IF NOT EXISTS sms_codes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT, code TEXT, expire_at INTEGER, used INTEGER DEFAULT 0,
            created_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS waitlist(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE, pid INTEGER DEFAULT 0, ptitle TEXT DEFAULT '',
            spec TEXT DEFAULT '', qty INTEGER DEFAULT 1,
            name TEXT DEFAULT '', klass TEXT DEFAULT '', contact TEXT DEFAULT '',
            note TEXT DEFAULT '', ip TEXT DEFAULT '', ua TEXT DEFAULT '',
            user_id INTEGER DEFAULT 0, status TEXT DEFAULT '候补中',
            created_at TEXT DEFAULT '')""")
        c.execute("""CREATE TABLE IF NOT EXISTS coupons(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT DEFAULT '', user_id INTEGER DEFAULT 0,
            amount REAL DEFAULT 0, title TEXT DEFAULT '', note TEXT DEFAULT '',
            used_batch TEXT DEFAULT '', used_code TEXT DEFAULT '', used_at TEXT DEFAULT '',
            created_at TEXT DEFAULT '')""")
        c.execute("""CREATE TABLE IF NOT EXISTS wants(
            pid INTEGER NOT NULL, user_id INTEGER NOT NULL, created_at TEXT DEFAULT '',
            PRIMARY KEY(pid, user_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS visits(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pv TEXT UNIQUE, ts TEXT, vid TEXT DEFAULT '', ip TEXT DEFAULT '',
            ua TEXT DEFAULT '', path TEXT DEFAULT '', ref TEXT DEFAULT '',
            lang TEXT DEFAULT '', country TEXT DEFAULT '', source TEXT DEFAULT '',
            scr TEXT DEFAULT '', dpr REAL DEFAULT 0, tz TEXT DEFAULT '',
            plat TEXT DEFAULT '', blob TEXT DEFAULT '', dur INTEGER DEFAULT 0,
            scroll INTEGER DEFAULT 0, updated TEXT DEFAULT '')""")
        c.commit()
        _schema_done = True
    return c


NOTICES_FILE = os.path.join(DATA, "notices.json")
_PHONE_RE = re.compile(r"1[3-9]\d{9}")


def _mail_cells(txt):
    """把「138…，139…／207 王」这类输入拆成去重的值列表。"""
    out = []
    for part in re.split(r"[,，、;；\s]+", str(txt or "").strip()):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out


def mail_recipients(phones="", names="", klasses="", pids=None):
    """按 手机号 / 姓名 / 班级 / 商品 算收件人（12-21 加）。

    同维度多值 OR，不同维度之间 AND；只算已注册账号——邮件靠登录态下发，
    没注册手机号的人再多订单也收不到。返回 (手机号列表, 未注册手机号列表)。
    """
    wp = set(_mail_cells(phones))
    wn = set(_mail_cells(names))
    wk = set(_mail_cells(klasses))
    wpids = {int(x) for x in (pids or []) if str(x).strip().isdigit()}
    c = db()
    try:
        users = [dict(r) for r in c.execute("SELECT id,phone,name,klass FROM users")]
        links = [dict(r) for r in c.execute("SELECT user_id,contact,name,klass,pid FROM reservations")]
        links += [dict(r) for r in c.execute("SELECT user_id,contact,name,klass,pid FROM waitlist")]
    finally:
        c.close()
    by_user, by_phone = {}, {}
    for r in links:
        for p in _PHONE_RE.findall(str(r.get("contact") or "")):
            by_phone.setdefault(p, []).append(r)
        if r.get("user_id"):
            by_user.setdefault(int(r["user_id"]), []).append(r)
    hits = []
    for u in users:
        phone = str(u.get("phone") or "")
        if wp and phone not in wp:
            continue
        rows = by_user.get(int(u["id"]), []) + by_phone.get(phone, [])
        nms = ({str(u.get("name") or "")} | {str(r.get("name") or "") for r in rows}) - {""}
        kls = ({str(u.get("klass") or "")} | {str(r.get("klass") or "") for r in rows}) - {""}
        if wn and not (wn & nms):
            continue
        if wk and not (wk & kls):
            continue
        if wpids and not (wpids & {int(r.get("pid") or 0) for r in rows}):
            continue
        hits.append(phone)
    unreg = [p for p in wp if _PHONE_RE.fullmatch(p) and p not in {str(u.get("phone") or "") for u in users}]
    return sorted(set(hits)), unreg


class Notices:
    """官方邮件：只能由后台发的公告，前台像游戏内邮箱一样只读地收。
    存 data/notices.json，新的在前，最多留 60 条。
    没有 to 字段 = 所有人可见；有 to=[手机号…] = 只投给这些账号（12-21 加）。"""

    MAX = 60

    @staticmethod
    def all():
        try:
            with open(NOTICES_FILE, encoding="utf-8") as f:
                rows = json.load(f)
            if not isinstance(rows, list):
                return []
            rows = [r for r in rows if isinstance(r, dict) and r.get("id")]
            return sorted(rows, key=lambda r: int(r.get("id") or 0), reverse=True)
        except Exception:
            return []

    @staticmethod
    def visible(phone=""):
        """前台可见：所有人可见的 + 点名发给这个手机号的（未登录只给前者）。
        to=["*"] = 全体登录账号可见，未登录看不到（12-21 加）。"""
        phone = str(phone or "").strip()
        out = []
        for r in Notices.all():
            to = [str(x) for x in (r.get("to") or [])]
            if not to:
                out.append(r)
            elif "*" in to:
                if phone:
                    out.append(r)
            elif phone and phone in to:
                out.append(r)
        return out

    @staticmethod
    def add(title, body, to=None, target=""):
        title = (title or "").strip()[:60] or "官方通知"
        body = (body or "").strip()[:2000]
        if not body:
            raise ValueError("正文不能为空")
        rows = Notices.all()
        nid = max([int(r.get("id") or 0) for r in rows] + [0]) + 1
        row = {"id": nid, "title": title, "body": body,
               "at": time.strftime("%Y-%m-%d %H:%M")}
        if to:
            row["to"] = [str(x) for x in to]
            row["target"] = (target or "").strip()[:80]
        rows.insert(0, row)
        _atomic_write(NOTICES_FILE, json.dumps(rows[:Notices.MAX], ensure_ascii=False, indent=1))
        return nid

    @staticmethod
    def delete(nid):
        rows = [r for r in Notices.all() if int(r.get("id") or 0) != int(nid)]
        _atomic_write(NOTICES_FILE, json.dumps(rows, ensure_ascii=False, indent=1))
        return True


class Shop:
    """店铺配置（店名 / 取货信息 / 规则 / FAQ）。"""

    _cache = {"key": None, "raw": None}

    @staticmethod
    def config():
        try:
            st = os.stat(SHOP_FILE)
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key is not None and Shop._cache["key"] == key and Shop._cache["raw"]:
            return json.loads(Shop._cache["raw"])
        cfg = json.loads(json.dumps(DEFAULT_SHOP))
        try:
            with open(SHOP_FILE, encoding="utf-8") as f:
                got = json.load(f)
            if isinstance(got, dict):
                cfg.update(got)
        except Exception:
            pass
        Shop._cache = {"key": key, "raw": json.dumps(cfg, ensure_ascii=False)}
        return cfg

    @staticmethod
    def save(cfg):
        _atomic_write(SHOP_FILE, json.dumps(cfg, ensure_ascii=False, indent=1))
        Shop._cache = {"key": None, "raw": None}


def _atomic_write(path, text):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def specs_of(p):
    """规格统一成 [{name, price, img?}]；price 为空表示用商品主价；img 可省（规格缩略图文件名）。"""
    out = []
    for s in (p.get("specs") or []):
        if isinstance(s, dict):
            name = str(s.get("name") or "").strip()
            price = s.get("price")
            img = str(s.get("img") or "").strip()
        else:
            name, price, img = str(s).strip(), None, ""
        if not name:
            continue
        try:
            price = round(float(price), 2) if price not in (None, "") else None
        except Exception:
            price = None
        d = {"name": name, "price": price}
        if img:
            d["img"] = img
        out.append(d)
    return out


def spec_price(p, spec_name):
    for s in specs_of(p):
        if s["name"] == spec_name and s["price"] is not None:
            return s["price"]
    try:
        return round(float(p.get("price") or 0), 2)
    except Exception:
        return 0.0


class Catalog:
    """products.json 的读写与库存计算。"""

    _cache = {"mtime": None, "items": None}

    @staticmethod
    def all():
        try:
            mt = os.path.getmtime(PRODUCTS_FILE)
            if Catalog._cache["mtime"] == mt and Catalog._cache["items"] is not None:
                return [dict(x) for x in Catalog._cache["items"]]
            with open(PRODUCTS_FILE, encoding="utf-8") as f:
                d = json.load(f)
            items = d if isinstance(d, list) else []
            Catalog._cache = {"mtime": mt, "items": items}
            return [dict(x) for x in items]
        except Exception:
            return []

    @staticmethod
    def save(items):
        _atomic_write(PRODUCTS_FILE, json.dumps(items, ensure_ascii=False, indent=1))
        Catalog._cache = {"mtime": None, "items": None}

    @staticmethod
    def find(pid):
        for p in Catalog.all():
            if int(p.get("id", 0)) == int(pid):
                return p
        return None

    @staticmethod
    def next_id():
        return max([int(p.get("id", 0)) for p in Catalog.all()] or [0]) + 1

    @staticmethod
    def taken(p):
        c = db()
        try:
            return c.execute(
                "SELECT COALESCE(SUM(qty),0) AS n FROM reservations "
                "WHERE pid=? AND status<>'已取消'", (int(p),)).fetchone()["n"]
        finally:
            c.close()

    @staticmethod
    def taken_map():
        """一次查询拿所有商品的已订数量：{pid: n}。"""
        c = db()
        try:
            return {r["pid"]: r["n"] for r in c.execute(
                "SELECT pid, COALESCE(SUM(qty),0) AS n FROM reservations "
                "WHERE status<>'已取消' GROUP BY pid")}
        except Exception:
            return {}
        finally:
            c.close()

    @staticmethod
    def decorate(p, taken=None, cfg=None):
        cfg = cfg if cfg is not None else Shop.config()
        t = Catalog.taken(p.get("id", 0)) if taken is None else taken
        out = dict(p)
        out["taken"] = t
        stock = int(p.get("stock") or 0)
        out["left"] = max(0, stock - t) if stock else None
        out["closed"] = bool((p.get("deadline_ts") and time.time() > p["deadline_ts"])
                             or past_shop_deadline(cfg))
        ug = item_ungated(p)
        pcat = p.get("cat")
        cat_open = (not ug) and before_cat_open(pcat, cfg)
        it_open = (not ug) and before_item_open(p)
        out["not_open"] = (not ug) and (before_shop_open(cfg) or cat_open or it_open)
        out["open_text"] = "" if ug else ((item_open_text(p) if it_open else ((category_open_text(pcat, cfg) if cat_open else "") or shop_open_text(cfg))))
        out["specs"] = specs_of(p)
        try:
            price = round(float(p.get("price") or 0), 2)
        except Exception:
            price = 0.0
        out["price"] = price
        try:
            orig = round(float(p.get("orig_price") or 0), 2)
        except Exception:
            orig = 0.0
        out["orig_price"] = orig if orig > price else 0
        out["cat"] = str(p.get("cat") or "其他")
        out["tag"] = str(p.get("tag") or "")
        try:
            out["per_limit"] = max(0, int(p.get("per_limit") or 0))
        except Exception:
            out["per_limit"] = 0
        out["image"] = (p.get("images") or [None])[0]
        return out

    @staticmethod
    def status(p):
        """(装饰后数据, 可预订?, 状态文案) —— 列表/详情共用口径。"""
        d = Catalog.decorate(p)
        if d["closed"]:
            return d, False, "已截止"
        if d.get("not_open"):
            return d, False, "未开放"
        if d["left"] == 0:
            return d, False, "登记已满"
        if d["left"] is None:
            return d, True, "可预订"
        return d, True, "剩余库存 %d 件" % d["left"]

    @staticmethod
    def upsert(item):
        """新增或覆盖一条商品，返回该条。"""
        items = Catalog.all()
        pid = int(item.get("id") or 0)
        if not pid:
            pid = Catalog.next_id()
            item["id"] = pid
        for i, p in enumerate(items):
            if int(p.get("id", 0)) == pid:
                merged = dict(p)
                merged.update(item)
                items[i] = merged
                break
        else:
            items.append(item)
        Catalog.save(items)
        return item

    @staticmethod
    def remove(pid):
        items = Catalog.all()
        keep = [p for p in items if int(p.get("id", 0)) != int(pid)]
        if len(keep) == len(items):
            return False
        Catalog.save(keep)
        return True


class Visits:
    """访问记录：每次页面访问一行（pv 唯一），前端 JS 回来补设备详情。"""

    @staticmethod
    def log(pv, vid, ip, ua, path, ref, lang, country, source):
        c = db()
        try:
            c.execute("INSERT OR IGNORE INTO visits(pv,ts,vid,ip,ua,path,ref,lang,country,source)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (pv, now(), vid, ip[:64], ua[:240], path[:160], ref[:300],
                       lang[:80], country[:8], source))
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def enrich(pv, d):
        """前端回传：合并进 blob，并把常用字段提到列上。pv 不存在则补建一行。"""
        if not pv:
            return False
        with _vlock:
            return Visits._enrich(pv, d)

    @staticmethod
    def _enrich(pv, d):
        c = db()
        try:
            r = c.execute("SELECT scr,dpr,tz,plat,blob FROM visits WHERE pv=?", (pv,)).fetchone()
            old = {}
            if r:
                try:
                    old = json.loads(r["blob"] or "{}")
                except Exception:
                    old = {}
                if not isinstance(old, dict):
                    old = {}
            old.update({k: v for k, v in d.items() if k != "pv"})
            blob = json.dumps(old, ensure_ascii=False)[:4000]
            if r:
                def pick(key, col):
                    if key in d and d.get(key) not in (None, ""):
                        return d.get(key)
                    return r[col]
                try:
                    dpr = float(pick("dpr", "dpr") or 0)
                except Exception:
                    dpr = 0.0
                c.execute("UPDATE visits SET scr=?,dpr=?,tz=?,plat=?,blob=?,updated=? WHERE pv=?",
                          (str(pick("screen", "scr") or "")[:40], dpr,
                           str(pick("tz", "tz") or "")[:60], str(pick("platform", "plat") or "")[:60],
                           blob, now(), pv))
            else:
                c.execute("INSERT OR IGNORE INTO visits(pv,ts,vid,ip,ua,path,scr,dpr,tz,plat,"
                          "blob,source,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (pv, now(), str(d.get("vid") or ""), str(d.get("ip") or ""),
                           str(d.get("ua") or "")[:240], str(d.get("path") or "")[:160],
                           str(d.get("screen") or "")[:40], float(d.get("dpr") or 0),
                           str(d.get("tz") or "")[:60], str(d.get("platform") or "")[:60],
                           blob, "js", now()))
            c.commit()
            return True
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def leave(pv, dur, scroll):
        if not pv:
            return False
        c = db()
        try:
            c.execute("UPDATE visits SET dur=?,scroll=?,updated=? WHERE pv=?",
                      (max(0, int(dur)), max(0, min(100, int(scroll))), now(), pv))
            c.commit()
            return True
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def rows(limit=300, offset=0):
        c = db()
        try:
            return c.execute("SELECT * FROM visits ORDER BY id DESC LIMIT ? OFFSET ?",
                             (int(limit), int(offset))).fetchall()
        except Exception:
            return []
        finally:
            c.close()

    @staticmethod
    def stats():
        c = db()
        try:
            n = c.execute("SELECT COUNT(*) AS n FROM visits").fetchone()["n"]
            uv = c.execute("SELECT COUNT(DISTINCT vid) AS n FROM visits WHERE vid<>''").fetchone()["n"]
            uip = c.execute("SELECT COUNT(DISTINCT ip) AS n FROM visits WHERE ip<>''").fetchone()["n"]
            today = time.strftime("%Y-%m-%d")
            tn = c.execute("SELECT COUNT(*) AS n FROM visits WHERE ts LIKE ?", (today + "%",)).fetchone()["n"]
            resv = c.execute("SELECT COUNT(*) AS n FROM reservations").fetchone()["n"]
            return n, uv, uip, tn, resv
        except Exception:
            return 0, 0, 0, 0, 0
        finally:
            c.close()


class Ledger:
    @staticmethod
    def rows(order="DESC"):
        c = db()
        try:
            return c.execute("SELECT * FROM reservations ORDER BY id %s" % order).fetchall()
        finally:
            c.close()

    @staticmethod
    def stats():
        rows = Ledger.rows()
        return len(rows), sum(r["qty"] for r in rows), rows

    @staticmethod
    def by_contact(contact):
        c = db()
        try:
            return c.execute(
                "SELECT * FROM reservations WHERE contact=? ORDER BY id DESC LIMIT 50",
                (contact,)).fetchall()
        finally:
            c.close()

    @staticmethod
    def by_user_id(uid):
        c = db()
        try:
            return c.execute(
                "SELECT * FROM reservations WHERE user_id=? ORDER BY id DESC LIMIT 50",
                (int(uid),)).fetchall()
        finally:
            c.close()

    @staticmethod
    def word_of(code):
        c = db()
        try:
            r = c.execute("SELECT word FROM reservations WHERE code=?", (code,)).fetchone()
            return (r["word"] or "") if r else ""
        except Exception:
            return ""
        finally:
            c.close()

    @staticmethod
    def set_status(code, status):
        c = db()
        try:
            cur = c.execute("UPDATE reservations SET status=? WHERE code=?", (status, code))
            c.commit()
            return cur.rowcount > 0
        finally:
            c.close()

    @staticmethod
    def set_discount(code, amt):
        """代金券抵扣额记到订单行上（12-22 加）：金额 = 单价×数量 − 抵扣。"""
        c = db()
        try:
            cur = c.execute(
                "UPDATE reservations SET discount=COALESCE(discount,0)+? WHERE code=?",
                (round(float(amt or 0), 2), code))
            c.commit()
            return cur.rowcount > 0
        finally:
            c.close()

    @staticmethod
    def get(code):
        c = db()
        try:
            return c.execute("SELECT * FROM reservations WHERE code=?", (code,)).fetchone()
        finally:
            c.close()

    @staticmethod
    def cancel_by_user(code, uid):
        """买家自助取消（12-18 加）。只能取消自己的、且仍是「已登记」的单。

        返回 (True, "已取消") 或 (False, 错误文案)。
        """
        code = (code or "").strip()
        if not code:
            return False, "缺少订单编号"
        c = db()
        try:
            c.execute("BEGIN IMMEDIATE")
            r = c.execute("SELECT * FROM reservations WHERE code=?", (code,)).fetchone()
            if not r or int(r["user_id"] or 0) != int(uid):
                c.rollback()
                return False, "订单不存在"
            st = r["status"] or "已登记"
            if st == "已取消":
                c.rollback()
                return False, "订单已取消"
            if st != "已登记":
                c.rollback()
                return False, "订单已取货，无法取消"
            c.execute("UPDATE reservations SET status='已取消' WHERE code=?", (code,))
            c.commit()
            return True, "已取消"
        except Exception:
            try:
                c.rollback()
            except Exception:
                pass
            raise
        finally:
            c.close()

    @staticmethod
    def klass_summary():
        """按班级汇总（12-18 加）：[(班级, 单数, 件数, 金额)]，只算未取消的。"""
        c = db()
        try:
            return c.execute(
                "SELECT COALESCE(NULLIF(klass,''),'未填') AS k, COUNT(*) AS n, "
                "COALESCE(SUM(qty),0) AS q, "
                "COALESCE(SUM((unit_price)*qty - COALESCE(discount,0)),0) AS amt "
                "FROM reservations WHERE status<>'已取消' GROUP BY k ORDER BY k").fetchall()
        except Exception:
            return []
        finally:
            c.close()


def _push(title, body):
    try:
        if os.path.exists(PUSH):
            subprocess.Popen([PUSH, body, title], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _reserve_core(pid, name, contact, spec, qty, note, ip, ua, klass, word, batch, user_id=None):
    """建一条预订（调用方必须已持 _xlock）。返回 (ok, code_or_err)。"""
    p = Catalog.find(pid)
    if not p:
        return False, "商品不存在"
    if (p.get("deadline_ts") and time.time() > p["deadline_ts"]) or past_shop_deadline():
        return False, "预订登记已截止"
    if before_shop_open() and not item_ungated(p):
        return False, "预订登记尚未开放" + ("，%s 开始" % shop_open_text() if shop_open_text() else "")
    if before_cat_open(p.get("cat")) and not item_ungated(p):
        return False, "「%s」尚未开放，%s 开始" % (p.get("title", ""), category_open_text(p.get("cat")))
    if before_item_open(p) and not item_ungated(p):
        return False, "「%s」尚未开放，%s 开始" % (p.get("title", ""), item_open_text(p))
    spec = (spec or "").strip()[:80]
    names = [s["name"] for s in specs_of(p)]
    if names and spec not in names:
        return False, "请先选择规格"
    unit = spec_price(p, spec)
    c = db()
    try:
        t = c.execute("SELECT COALESCE(SUM(qty),0) AS n FROM reservations "
                      "WHERE pid=? AND status<>'已取消'", (int(pid),)).fetchone()["n"]
        stock = int(p.get("stock") or 0)
        if stock and t + qty > stock:
            return False, "剩余 %d 件" % max(0, stock - t)
        try:
            pl = max(0, int(p.get("per_limit") or 0))
        except Exception:
            pl = 0
        if pl:
            if qty > pl:
                return False, "每人限购 %d 件" % pl
            if user_id:
                mine = c.execute(
                    "SELECT COALESCE(SUM(qty),0) AS n FROM reservations "
                    "WHERE pid=? AND status<>'已取消' AND user_id=?",
                    (int(pid), int(user_id))).fetchone()["n"]
            else:
                mine = c.execute(
                    "SELECT COALESCE(SUM(qty),0) AS n FROM reservations "
                    "WHERE pid=? AND status<>'已取消' AND lower(trim(contact))=?",
                    (int(pid), (contact or "").strip().lower())).fetchone()["n"]
            if mine + qty > pl:
                return False, "每人限购 %d 件，已订购 %d 件" % (pl, mine)
        n = c.execute("SELECT COALESCE(MAX(id),0)+1 AS n FROM reservations").fetchone()["n"]
        day = time.strftime("YS%m%d")
        code = day + "-%03d" % n
        for _ in range(5000):
            if not c.execute("SELECT 1 FROM reservations WHERE code=?",
                             (code,)).fetchone():
                break
            n += 1
            code = day + "-%03d" % n
        if word is None:
            used_words = {r["word"] for r in c.execute(
                "SELECT word FROM reservations WHERE word<>''")}
            word = _pick_word(used_words)
        c.execute("INSERT INTO reservations(code,name,klass,contact,spec,qty,note,ip,ua,created_at,"
                  "pid,ptitle,unit_price,status,word,batch,user_id) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (code, name, (klass or "").strip()[:40], contact, spec, qty, note, ip, ua[:120],
                   now(), int(pid), p.get("title", ""), unit, "已登记", word, batch or "",
                   int(user_id or 0)))
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
    return True, code


def reserve(pid, name, contact, spec, qty, note="", ip="", ua="", klass="",
            word=None, batch="", user_id=None):
    """建一条预订。返回 (ok, code_or_err)。库存校验+编号+入库全在锁内。"""
    with _xlock():
        ok, res = _reserve_core(pid, name, contact, spec, qty, note, ip, ua, klass, word, batch, user_id)
    if ok and not batch:
        p = Catalog.find(pid) or {}
        _push("新预订 " + (Ledger.word_of(res) or res),
              "%s ×%d %s %s %s %s · 编号 %s" % (p.get("title", ""), qty, (spec or "").strip(),
                                             name, klass or "", contact, res))
    return ok, res


def reserve_cart(items, name, contact, note="", ip="", ua="", klass="", user_id=None):
    """购物车：多款商品共用同一个取件主码，各款各自一条台账。
    items=[{id, spec, qty}]。整单持同一把锁，任意一款失败整单撤销。
    返回 (ok, {word, batch, total, lines}）。"""
    if not isinstance(items, list) or not items:
        return False, "购物车是空的"
    if len(items) > 20:
        return False, "单次最多 20 款"
    merged, order = {}, []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            pid = int(it.get("id") or 0)
        except Exception:
            pid = 0
        spec = (it.get("spec") or "").strip()[:80]
        try:
            q = max(1, min(99, int(it.get("qty") or 1)))
        except Exception:
            q = 1
        k = (pid, spec)
        if k not in merged:
            merged[k] = {"id": pid, "spec": spec, "qty": 0}
            order.append(k)
        merged[k]["qty"] += q
    cleaned = [merged[k] for k in order]
    if not cleaned:
        return False, "购物车是空的"
    lines = []
    with _xlock():
        # 校验 + 选词 + 入库全在锁内：两人抢同一款时，后到的看到的是已扣后的库存
        for it in cleaned:
            p = Catalog.find(it["id"])
            if not p:
                return False, "商品不存在"
            if (p.get("deadline_ts") and time.time() > p["deadline_ts"]) or past_shop_deadline():
                return False, "预订登记已截止"
            if before_shop_open() and not item_ungated(p):
                return False, "预订登记尚未开放" + ("，%s 开始" % shop_open_text() if shop_open_text() else "")
            if before_cat_open(p.get("cat")) and not item_ungated(p):
                return False, "「%s」尚未开放，%s 开始" % (p.get("title", ""), category_open_text(p.get("cat")))
            if before_item_open(p) and not item_ungated(p):
                return False, "「%s」尚未开放，%s 开始" % (p.get("title", ""), item_open_text(p))
            names = [s["name"] for s in specs_of(p)]
            if names and it["spec"] not in names:
                return False, "「%s」请先选择规格" % p.get("title", "")
        c = db()
        try:
            used = {r["word"] for r in c.execute("SELECT word FROM reservations WHERE word<>''")}
        finally:
            c.close()
        word = _pick_word(used)
        batch = ("G" + time.strftime("%Y%m%d%H%M%S") + "%06d" % (time.time_ns() // 1000 % 1000000))
        for it in cleaned:
            ok, res = _reserve_core(it["id"], name, contact, it["spec"], it["qty"], note, ip, ua,
                                    klass, word, batch, user_id)
            if not ok:
                if lines:  # 撤销本单已建的行，留痕
                    c = db()
                    try:
                        c.execute("UPDATE reservations SET status='已取消' WHERE batch=?", (batch,))
                        c.commit()
                    except Exception:
                        pass
                    finally:
                        c.close()
                return False, res if res else "提交失败"
            p = Catalog.find(it["id"])
            unit = spec_price(p or {}, it["spec"])
            lines.append({"code": res, "word": word, "title": p.get("title", ""), "spec": it["spec"],
                          "qty": it["qty"], "unit_price": unit, "discount": 0,
                          "total": round(unit * it["qty"], 2)})
    total = round(sum(x["total"] for x in lines), 2)
    items_txt = "、".join("%s%s×%d" % (x["title"], ("·" + x["spec"]) if x["spec"] else "", x["qty"])
                         for x in lines)
    _push("新预订 " + (word or lines[0]["code"]) + "（%d 款）" % len(lines),
          "%s · %s %s %s · 编号 %s" % (items_txt, name, klass or "", contact, lines[0]["code"]))
    return True, {"word": word, "batch": batch, "total": total, "lines": lines}


def waitlist_add(pid, name, contact, spec, qty, note="", ip="", ua="", klass="",
                 user_id=None):
    """登记候补（商品登记已满时）。返回 (ok, code_or_err)。
    同一账号对同一商品规格重复提交 → 返回原候补编号（幂等，不重复占位）。"""
    with _xlock():
        p = Catalog.find(pid)
        if not p:
            return False, "商品不存在"
        if (p.get("deadline_ts") and time.time() > p["deadline_ts"]) or past_shop_deadline():
            return False, "预订登记已截止"
        if before_shop_open() and not item_ungated(p):
            return False, "预订登记尚未开放" + ("，%s 开始" % shop_open_text() if shop_open_text() else "")
        if before_cat_open(p.get("cat")) and not item_ungated(p):
            return False, "「%s」尚未开放，%s 开始" % (p.get("title", ""), category_open_text(p.get("cat")))
        if before_item_open(p) and not item_ungated(p):
            return False, "「%s」尚未开放，%s 开始" % (p.get("title", ""), item_open_text(p))
        spec = (spec or "").strip()[:80]
        names = [s["name"] for s in specs_of(p)]
        if names and spec not in names:
            return False, "请先选择规格"
        c = db()
        try:
            t = c.execute("SELECT COALESCE(SUM(qty),0) AS n FROM reservations "
                          "WHERE pid=? AND status<>'已取消'", (int(pid),)).fetchone()["n"]
            stock = int(p.get("stock") or 0)
            if not stock or t < stock:
                return False, "该商品尚有余量，可直接预订"
            if user_id:
                old = c.execute(
                    "SELECT code FROM waitlist WHERE pid=? AND spec=? AND user_id=? "
                    "AND status='候补中' ORDER BY id LIMIT 1",
                    (int(pid), spec, int(user_id))).fetchone()
            else:
                old = c.execute(
                    "SELECT code FROM waitlist WHERE pid=? AND spec=? "
                    "AND lower(trim(contact))=? AND status='候补中' ORDER BY id LIMIT 1",
                    (int(pid), spec, (contact or "").strip().lower())).fetchone()
            if old:
                return True, old["code"]
            n = c.execute("SELECT COALESCE(MAX(id),0)+1 AS n FROM waitlist").fetchone()["n"]
            day = time.strftime("WL%m%d")
            code = day + "-%03d" % n
            for _ in range(5000):
                if not c.execute("SELECT 1 FROM waitlist WHERE code=?", (code,)).fetchone():
                    break
                n += 1
                code = day + "-%03d" % n
            c.execute("INSERT INTO waitlist(code,pid,ptitle,spec,qty,name,klass,contact,"
                      "note,ip,ua,user_id,status,created_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (code, int(pid), p.get("title", ""), spec, qty, name, (klass or "").strip()[:40],
                       contact, note, ip, ua[:120], int(user_id or 0), "候补中", now()))
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()
    p = Catalog.find(pid) or {}
    _push("新候补 " + code,
          "%s %s ×%d %s %s %s · 编号 %s" % (p.get("title", ""), (spec or "").strip(), qty,
                                            name, klass or "", contact, code))
    return True, code


class Coupons:
    """代金券（12-22 加）：按手机号发放，结算时抵扣一次，用完核销。"""

    @staticmethod
    def by_phone(phone):
        c = db()
        try:
            return c.execute("SELECT * FROM coupons WHERE phone=? ORDER BY id",
                             (str(phone or ""),)).fetchall()
        finally:
            c.close()

    @staticmethod
    def all():
        c = db()
        try:
            return c.execute("SELECT * FROM coupons ORDER BY id DESC").fetchall()
        finally:
            c.close()

    @staticmethod
    def available(phone):
        for r in Coupons.by_phone(phone):
            if not (r["used_at"] or ""):
                return r
        return None

    @staticmethod
    def add(phone, amount, title="", note="", user_id=0):
        c = db()
        try:
            c.execute("INSERT INTO coupons(phone,user_id,amount,title,note,created_at) "
                      "VALUES(?,?,?,?,?,?)",
                      (str(phone or ""), int(user_id or 0), round(float(amount), 2),
                       title, note, now()))
            c.commit()
        finally:
            c.close()

    @staticmethod
    def get(cid):
        c = db()
        try:
            return c.execute("SELECT * FROM coupons WHERE id=?", (int(cid),)).fetchone()
        finally:
            c.close()

    @staticmethod
    def update(cid, phone, amount, title="", note=""):
        c = db()
        try:
            c.execute("UPDATE coupons SET phone=?, amount=?, title=?, note=? WHERE id=?",
                      (str(phone or ""), round(float(amount), 2), title or "", note or "", int(cid)))
            c.commit()
        finally:
            c.close()

    @staticmethod
    def delete(cid):
        c = db()
        try:
            n = c.execute("DELETE FROM coupons WHERE id=?", (int(cid),)).rowcount
            c.commit()
            return n > 0
        finally:
            c.close()

    @staticmethod
    def release(cid):
        """已核销的券改回未用（误用/退款补救），返回是否成功。"""
        c = db()
        try:
            n = c.execute("UPDATE coupons SET used_at='', used_code='', used_batch='' WHERE id=?",
                          (int(cid),)).rowcount
            c.commit()
            return n > 0
        finally:
            c.close()

    @staticmethod
    def redeem(phone, code, batch="", cap=None):
        """核销一张未用券，返回抵扣金额（0=没有可用券）。"""
        phone = str(phone or "")
        if not phone:
            return 0.0
        c = db()
        try:
            c.execute("BEGIN IMMEDIATE")
            r = c.execute("SELECT * FROM coupons WHERE phone=? AND COALESCE(used_at,'')='' "
                          "ORDER BY id LIMIT 1", (phone,)).fetchone()
            if not r:
                c.rollback()
                return 0.0
            amt = float(r["amount"] or 0)
            if cap is not None:
                amt = min(amt, max(0.0, float(cap)))
            c.execute("UPDATE coupons SET used_at=?, used_code=?, used_batch=? WHERE id=?",
                      (now(), code or "", batch or "", r["id"]))
            c.commit()
            return round(amt, 2)
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()


class Waitlist:
    """候补名单（12-19 加）：商品登记已满时登记的意向名单。"""

    @staticmethod
    def rows(order="DESC"):
        c = db()
        try:
            return c.execute("SELECT * FROM waitlist ORDER BY id %s" % order).fetchall()
        finally:
            c.close()

    @staticmethod
    def by_user(uid):
        c = db()
        try:
            return c.execute("SELECT * FROM waitlist WHERE user_id=? ORDER BY id DESC LIMIT 50",
                             (int(uid),)).fetchall()
        finally:
            c.close()

    @staticmethod
    def set_status(code, status):
        c = db()
        try:
            cur = c.execute("UPDATE waitlist SET status=? WHERE code=?", (status, code))
            c.commit()
            return cur.rowcount > 0
        finally:
            c.close()

    @staticmethod
    def remove(code):
        c = db()
        try:
            cur = c.execute("DELETE FROM waitlist WHERE code=?", (code,))
            c.commit()
            return cur.rowcount > 0
        finally:
            c.close()


class Wants:
    """想要（12-19 加）：未开放商品页的爱心计数，按账号去重。"""

    @staticmethod
    def counts():
        c = db()
        try:
            return {r["pid"]: r["n"] for r in c.execute(
                "SELECT pid, COUNT(*) AS n FROM wants GROUP BY pid")}
        finally:
            c.close()

    @staticmethod
    def by_user(uid):
        c = db()
        try:
            return {r["pid"] for r in c.execute(
                "SELECT pid FROM wants WHERE user_id=?", (int(uid),))}
        finally:
            c.close()

    @staticmethod
    def count(pid):
        c = db()
        try:
            return c.execute("SELECT COUNT(*) AS n FROM wants WHERE pid=?",
                             (int(pid),)).fetchone()["n"]
        finally:
            c.close()

    @staticmethod
    def toggle(pid, user_id):
        """点一次想要 / 再点一次取消。返回 (wanted, count)。"""
        with _xlock():
            c = db()
            try:
                old = c.execute("SELECT 1 FROM wants WHERE pid=? AND user_id=?",
                                (int(pid), int(user_id))).fetchone()
                if old:
                    c.execute("DELETE FROM wants WHERE pid=? AND user_id=?",
                              (int(pid), int(user_id)))
                    wanted = False
                else:
                    c.execute("INSERT OR IGNORE INTO wants(pid,user_id,created_at) VALUES(?,?,?)",
                              (int(pid), int(user_id), now()))
                    wanted = True
                c.commit()
                n = c.execute("SELECT COUNT(*) AS n FROM wants WHERE pid=?",
                              (int(pid),)).fetchone()["n"]
            except Exception:
                c.rollback()
                raise
            finally:
                c.close()
        return wanted, n


def admin_password():
    try:
        return open(PASS_FILE).read().strip()
    except Exception:
        return ""


def _phone_ok(contact):
    return bool(re.fullmatch(r"1[3-9]\d{9}", str(contact or "").strip()))


def _hash_pw(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                               salt.encode("utf-8") if isinstance(salt, str) else salt,
                               100000).hex()


def _mk_salt():
    return os.urandom(16).hex()


class User:
    @staticmethod
    def get_by_phone(phone):
        c = db()
        try:
            r = c.execute("SELECT * FROM users WHERE phone=?", (str(phone).strip(),)).fetchone()
            return dict(r) if r else None
        finally:
            c.close()

    @staticmethod
    def get_by_id(uid):
        c = db()
        try:
            r = c.execute("SELECT * FROM users WHERE id=?", (int(uid),)).fetchone()
            return dict(r) if r else None
        finally:
            c.close()

    @staticmethod
    def register(phone, name, klass, password):
        phone = str(phone or "").strip()
        name = str(name or "").strip()[:40]
        klass = str(klass or "").strip()[:40]
        if not phone:
            return False, "请填写手机号"
        if not name:
            return False, "请填写姓名"
        if not _phone_ok(phone):
            return False, "手机号格式错误"
        ex_u = User.get_by_phone(phone)
        if ex_u:
            return False, "该账号已被封禁，无法重新注册" if ex_u.get("banned") else "该手机号已注册"
        if not password or len(password) < 6:
            return False, "密码至少 6 位"
        salt = _mk_salt()
        pw_hash = _hash_pw(password, salt)
        c = db()
        try:
            c.execute("INSERT INTO users(phone,name,klass,password_hash,salt,created_at) VALUES(?,?,?,?,?,?)",
                      (phone, name, klass, pw_hash, salt, now()))
            c.commit()
            return True, User.get_by_phone(phone)
        except Exception as e:
            c.rollback()
            return False, "注册失败"
        finally:
            c.close()

    @staticmethod
    def login(phone, password):
        phone = str(phone or "").strip()
        u = User.get_by_phone(phone)
        if not u:
            return False, "手机号或密码错误"
        if _hash_pw(password, u.get("salt", "")) != u.get("password_hash"):
            return False, "手机号或密码错误"
        # 12-21 改：封禁不再拦登录——封号后仍可登录查看历史订单，只冻结写操作
        return True, u

    @staticmethod
    def set_banned(uid, banned, reason=""):
        """封禁 / 解封（12-21 加）。封禁只标记，不动已有订单。"""
        c = db()
        try:
            c.execute("UPDATE users SET banned=?, ban_reason=?, banned_at=? WHERE id=?",
                      (1 if banned else 0,
                       str(reason or "").strip()[:80] if banned else "",
                       now() if banned else "", int(uid)))
            c.commit()
            return True
        except Exception:
            c.rollback()
            return False
        finally:
            c.close()

    @staticmethod
    def rows():
        """后台账号列表（12-21 加）：带每人有效订单数。"""
        c = db()
        try:
            rs = c.execute(
                "SELECT u.*, (SELECT COUNT(*) FROM reservations r WHERE r.user_id=u.id "
                "AND COALESCE(r.status,'已登记')!='已取消') AS orders FROM users u "
                "ORDER BY u.id DESC").fetchall()
            return [dict(r) for r in rs]
        finally:
            c.close()


class Appeal:
    """申诉（12-21 加）：被封账号从顶部警告条提交，后台「账号管理」查看。"""

    @staticmethod
    def last_of(user_id):
        c = db()
        try:
            r = c.execute("SELECT * FROM appeals WHERE user_id=? ORDER BY id DESC LIMIT 1",
                          (int(user_id),)).fetchone()
            return dict(r) if r else None
        finally:
            c.close()

    @staticmethod
    def add(user_id, phone, name, content):
        c = db()
        try:
            c.execute("INSERT INTO appeals(user_id,phone,name,content,status,created_at) "
                      "VALUES(?,?,?,?,?,?)",
                      (int(user_id), str(phone or ""), str(name or "")[:40],
                       str(content or "")[:500], "待处理", now()))
            c.commit()
            return True
        except Exception:
            c.rollback()
            return False
        finally:
            c.close()

    @staticmethod
    def rows(limit=200):
        c = db()
        try:
            rs = c.execute("SELECT * FROM appeals ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
            return [dict(r) for r in rs]
        finally:
            c.close()

    @staticmethod
    def set_status(aid, status):
        c = db()
        try:
            c.execute("UPDATE appeals SET status=?, handled_at=? WHERE id=?",
                      (str(status or "待处理")[:20], now() if status != "待处理" else "", int(aid)))
            c.commit()
            return True
        except Exception:
            c.rollback()
            return False
        finally:
            c.close()


class SMS:
    CODE_TTL = 300

    @staticmethod
    def configured():
        """短信通道是否可用：有完整阿里云配置，或显式开了日志模式。"""
        if os.environ.get("SHOP_SMS_LOG_ONLY") == "1":
            return True
        conf = _sms_conf()
        return all(conf.get(k) for k in ("access_key_id", "access_key_secret",
                                         "sign_name", "template_code"))

    @staticmethod
    def _code():
        return "".join(random.choices(string.digits, k=6))

    @staticmethod
    def send(phone):
        phone = str(phone or "").strip()
        if not _phone_ok(phone):
            return False, "手机号格式错误"
        now_ts = int(time.time())
        c = db()
        try:
            last = c.execute(
                "SELECT id FROM sms_codes WHERE phone=? AND expire_at>?",
                (phone, now_ts + SMS.CODE_TTL - 60)).fetchone()
            if last:
                return False, "发送过于频繁，请稍后再试"
            code = SMS._code()
            c.execute(
                "INSERT INTO sms_codes(phone,code,expire_at,created_at) VALUES(?,?,?,?)",
                (phone, code, now_ts + SMS.CODE_TTL, now()))
            c.commit()
            _send_sms_provider(phone, code)
            return True, code
        except SMSNotConfigured as e:
            c.execute("DELETE FROM sms_codes WHERE phone=? AND code=?", (phone, code))
            c.commit()
            return False, "短信通道未接好（%s）" % e
        except Exception as e:
            c.rollback()
            return False, "发送失败"
        finally:
            c.close()

    @staticmethod
    def verify(phone, code):
        phone = str(phone or "").strip()
        code = str(code or "").strip()
        c = db()
        try:
            r = c.execute(
                "SELECT * FROM sms_codes WHERE phone=? AND code=? AND used=0 AND expire_at>? "
                "ORDER BY id DESC LIMIT 1",
                (phone, code, int(time.time()))).fetchone()
            if not r:
                return False
            c.execute("UPDATE sms_codes SET used=1 WHERE id=?", (r["id"],))
            c.commit()
            return True
        except Exception:
            return False
        finally:
            c.close()


class SMSNotConfigured(Exception):
    """短信通道未配置（缺 data/sms.json 或环境变量）。"""


def _sms_conf():
    """读短信配置：data/sms.json（优先）或环境变量 ALIYUN_SMS_*。"""
    p = os.path.join(os.path.dirname(__file__), '..', 'data', 'sms.json')
    conf = {}
    try:
        with open(p, 'r', encoding='utf-8') as f:
            conf = json.load(f) or {}
    except Exception:
        conf = {}
    for k, env in (("access_key_id", "ALIYUN_SMS_KEY_ID"),
                   ("access_key_secret", "ALIYUN_SMS_KEY_SECRET"),
                   ("sign_name", "ALIYUN_SMS_SIGN_NAME"),
                   ("template_code", "ALIYUN_SMS_TEMPLATE_CODE")):
        if not conf.get(k) and os.environ.get(env):
            conf[k] = os.environ.get(env)
    return conf


def _pct(s):
    from urllib.parse import quote
    return quote(str(s), safe="~")


def _aliyun_send_sms(phone, code, conf):
    """阿里云 SendSms（2017-05-25），纯标准库签名，不依赖 SDK。"""
    import base64, hashlib, hmac, uuid, urllib.request, urllib.error, urllib.parse
    from datetime import datetime, timezone
    params = {
        "AccessKeyId": conf["access_key_id"],
        "Action": "SendSms",
        "Format": "JSON",
        "PhoneNumbers": phone,
        "RegionId": "cn-hangzhou",
        "SignName": conf["sign_name"],
        "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": str(uuid.uuid4()),
        "SignatureVersion": "1.0",
        "TemplateCode": conf["template_code"],
        "TemplateParam": json.dumps({"code": str(code)}, separators=(",", ":")),
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "Version": "2017-05-25",
    }
    canon = "&".join("%s=%s" % (_pct(k), _pct(params[k])) for k in sorted(params))
    sts = "GET&%2F&" + _pct(canon)
    sig = base64.b64encode(hmac.new(
        (conf["access_key_secret"] + "&").encode(), sts.encode(),
        hashlib.sha1).digest()).decode()
    url = "https://dysmsapi.aliyuncs.com/?Signature=%s&%s" % (_pct(sig), canon)
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw)
        except Exception:
            raise RuntimeError("aliyun sms HTTP %s: %s" % (e.code, raw[:120]))
    if body.get("Code") != "OK":
        raise RuntimeError("aliyun sms: %s %s" % (body.get("Code"), body.get("Message")))


def _send_sms_provider(phone, code):
    """真发短信（阿里云）。缺配置抛 SMSNotConfigured；SHOP_SMS_LOG_ONLY=1 时仅打日志。"""
    if os.environ.get("SHOP_SMS_LOG_ONLY") == "1":
        print("[sms] to=%s code=%s" % (phone, code), file=sys.stderr, flush=True)
        return
    conf = _sms_conf()
    need = ("access_key_id", "access_key_secret", "sign_name", "template_code")
    if not all(conf.get(k) for k in need):
        raise SMSNotConfigured("missing: " + ",".join(k for k in need if not conf.get(k)))
    _aliyun_send_sms(phone, code, conf)