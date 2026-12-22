#!/usr/bin/env python3
"""预订页 · 外部承载量实测（纯标准库，拷到任何设备 python3 loadtest.py 就能跑）

两段，都是真实用户走的路：
  gate  排队准入：N 个虚拟用户同时取号 → 轮询 → 放行，测出真实放行速度和等待分布
  site  放行后承载：带放行 cookie 并发打首页 / 接口，测 QPS、延迟分位、错误分布

用法：
  python3 loadtest.py --url http://127.0.0.1:5000 --users 100
  python3 loadtest.py --mode gate --users 200
  python3 loadtest.py --mode site --conc 32 --reqs 300            # 没 cookie 会先自动取一次号
  python3 loadtest.py --mode site --cookie pass.txt --conc 32 --reqs 300 --path /api/products

注意：gate 会往线上队列真实取号（自排队后自动消化）；site 会写访问记录。
"""
import argparse
import asyncio
import json
import os
import ssl
import sys
import time
from urllib.parse import urlsplit

UA = "Mozilla/5.0 (Linux; Android 14) Chrome/120.0 Mobile Safari/537.36 loadtest/1.0"


class Target:
    def __init__(self, url):
        u = urlsplit(url)
        self.scheme = u.scheme or "http"
        self.host = u.hostname
        self.port = u.port or (443 if self.scheme == "https" else 80)
        self.prefix = (u.path or "").rstrip("/")
        self.host_header = u.netloc

    def path(self, p):
        p = p if p.startswith("/") else "/" + p
        return self.prefix + p if (self.prefix and not p.startswith("/api/")) else p


async def request(t, method, path, cookie=None, timeout=30):
    """返回 (status, headers_multidict_raw, body_text)。一次连接一个请求。"""
    ctx = ssl.create_default_context() if t.scheme == "https" else None
    r, w = await asyncio.wait_for(
        asyncio.open_connection(t.host, t.port, ssl=ctx), timeout=timeout)
    try:
        h = f"{method} {t.path(path)} HTTP/1.1\r\nHost: {t.host_header}\r\n"
        h += f"User-Agent: {UA}\r\nAccept: */*\r\nConnection: close\r\n"
        if method == "POST":
            h += "Content-Length: 0\r\n"
        if cookie:
            h += f"Cookie: {cookie}\r\n"
        h += "\r\n"
        w.write(h.encode())
        await w.drain()
        raw = await asyncio.wait_for(r.read(), timeout=timeout)
    finally:
        try:
            w.close()
        except Exception:
            pass
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = int(lines[0].split(b" ")[1]) if b" " in lines[0] else 0
    return status, [x.decode("latin1") for x in lines[1:]], body.decode("utf-8", "replace")


def find_pass(header_lines):
    for line in header_lines:
        if line.lower().startswith("set-cookie:") and "afu_pass=" in line:
            return line.split("afu_pass=", 1)[1].split(";", 1)[0].strip()
    return None


async def one_user(t, idx, max_wait):
    """模拟一个普通访客：取号 → 轮询 → 拿放行 cookie → 打首页确认。"""
    t0 = time.time()
    got = None
    try:
        st, hd, body = await request(t, "POST", "/api/queue/join")
        got = find_pass(hd)
        if got:
            return {"ok": True, "wait": time.time() - t0, "code": st, "pass": got}
        d = json.loads(body)
        if d.get("admitted"):
            st2, hd2, _ = await request(t, "POST", "/api/queue/join")
            got = find_pass(hd2)
        tk = d.get("ticket") or 0
        if tk <= 0:
            return {"ok": bool(got), "wait": time.time() - t0, "code": st,
                    "err": "无号码:%s" % (body[:80] if not got else "")}
        end = time.time() + max_wait
        while time.time() < end:
            await asyncio.sleep(0.6 + (idx % 5) * 0.1)
            st, hd, body = await request(t, "GET", "/api/queue/status?t=%d" % tk)
            got = find_pass(hd)
            if got:
                break
            try:
                if json.loads(body).get("admitted"):
                    st, hd, _ = await request(t, "GET", "/api/queue/status?t=%d" % tk)
                    got = find_pass(hd)
                    if got:
                        break
            except Exception:
                pass
        if not got:
            return {"ok": False, "wait": time.time() - t0, "code": st, "err": "放行超时"}
        st, hd, _ = await request(t, "GET", "/", cookie="afu_pass=" + got)
        return {"ok": st == 200, "wait": time.time() - t0, "code": st, "pass": got}
    except Exception as e:
        return {"ok": False, "wait": time.time() - t0, "err": type(e).__name__ + ":" + str(e)[:60]}


def pct(sorted_vals, p):
    if not sorted_vals:
        return float("nan")
    return sorted_vals[min(len(sorted_vals) - 1, int(len(sorted_vals) * p))]


async def phase_gate(t, users, max_wait):
    print(f"[gate] {t.host} 同时进 {users} 人，取号+轮询，最长等 {max_wait}s")
    t0 = time.time()
    res = await asyncio.gather(*(one_user(t, i, max_wait) for i in range(users)))
    wall = time.time() - t0
    ok = [r for r in res if r.get("ok")]
    waits = sorted(r["wait"] for r in ok)
    errs = {}
    for r in res:
        if not r.get("ok"):
            k = r.get("err") or ("HTTP %s" % r.get("code"))
            errs[k] = errs.get(k, 0) + 1
    print(f"[gate] 放行 {len(ok)}/{users}，总耗时 {wall:.1f}s，实测 {len(ok)/max(wall,0.01):.1f} 人/秒（含免排队名额）")
    if waits:
        print("[gate] 等待 p50=%.1fs p90=%.1fs max=%.1fs" % (pct(waits, .5), pct(waits, .9), waits[-1]))
    if errs:
        print("[gate] 失败：", errs)
    passes = [r["pass"] for r in ok if r.get("pass")]
    if passes:
        with open("pass.txt", "w") as f:
            f.write(passes[0] + "\n")
        print("[gate] 已把一枚放行 cookie 写到 ./pass.txt")
    return passes[0] if passes else None


async def phase_site(t, cookie, conc, reqs, paths, timeout):
    print(f"[site] {t.host} 并发 {conc}，总请求 {reqs}，路径 {paths}")
    sem = asyncio.Semaphore(conc)
    lats, errs = [], {}
    cookies = [cookie] * conc if cookie else [None] * conc

    async def job(i):
        async with sem:
            ck = ("afu_pass=" + cookies[i % conc]) if cookies[i % conc] else None
            p = paths[i % len(paths)]
            s = time.time()
            try:
                st, hd, _ = await request(t, "GET", p, cookie=ck, timeout=timeout)
                if st == 200:
                    lats.append(time.time() - s)
                else:
                    k = "HTTP %d" % st
                    errs[k] = errs.get(k, 0) + 1
                    if st == 302 and ck is None:
                        errs["need_cookie"] = errs.get("need_cookie", 0) + 1
            except Exception as e:
                k = type(e).__name__
                errs[k] = errs.get(k, 0) + 1

    t0 = time.time()
    await asyncio.gather(*(job(i) for i in range(reqs)))
    wall = time.time() - t0
    lats.sort()
    print(f"[site] OK {len(lats)}/{reqs}，墙钟 {wall:.2f}s，吞吐 {len(lats)/max(wall,0.01):.1f} req/s")
    if lats:
        print("[site] 延迟 p50=%.0fms p90=%.0fms p99=%.0fms max=%.0fms" % (
            pct(lats, .5) * 1000, pct(lats, .9) * 1000, pct(lats, .99) * 1000, lats[-1] * 1000))
    if errs:
        print("[site] 非 200：", errs)


def main():
    ap = argparse.ArgumentParser(description="预订页承载量实测")
    ap.add_argument("--url", default="http://127.0.0.1:5000")
    ap.add_argument("--mode", choices=["gate", "site", "both"], default="both")
    ap.add_argument("--users", type=int, default=100, help="gate: 同时进多少虚拟用户")
    ap.add_argument("--max-wait", type=int, default=180, help="gate: 单个用户最长等多少秒")
    ap.add_argument("--conc", type=int, default=32, help="site: 并发")
    ap.add_argument("--reqs", type=int, default=300, help="site: 总请求数")
    ap.add_argument("--path", default="/", help="site: 路径，可逗号分隔，如 /,/api/products")
    ap.add_argument("--cookie", default="", help="site: 放行 cookie 文件（默认 ./pass.txt 若存在）")
    ap.add_argument("--timeout", type=int, default=30)
    a = ap.parse_args()

    t = Target(a.url)
    cookie = ""
    if a.mode in ("site", "both"):
        cf = a.cookie or ("pass.txt" if os.path.exists("pass.txt") else "")
        if cf and os.path.exists(cf):
            cookie = open(cf).read().strip()
    paths = [p.strip() for p in a.path.split(",") if p.strip()]

    got_cookie = None
    if a.mode in ("gate", "both"):
        got_cookie = asyncio.run(phase_gate(t, a.users, a.max_wait))
    if a.mode in ("site", "both"):
        if got_cookie:
            cookie = got_cookie          # 新取到的优先；pass.txt 里可能是上一轮已过期的
        if not cookie and not got_cookie:
            # 没 cookie 就先自己取一次号，免得 302
            print("[site] 没找到放行 cookie，先取一次号…")
            got_cookie = asyncio.run(phase_gate(t, 1, 60))
            cookie = got_cookie or ""
        if cookie:
            st, _, _ = asyncio.run(request(t, "GET", "/", cookie="afu_pass=" + cookie, timeout=a.timeout))
            if st == 302:
                print("[site] 手上 cookie 被闸门打回，重取一次号…")
                cookie = asyncio.run(phase_gate(t, 1, 60)) or ""
        if not cookie:
            print("[site] 取号失败，无法测页面承载（队列可能未放行）。")
            sys.exit(1)
        asyncio.run(phase_site(t, cookie, a.conc, a.reqs, paths, a.timeout))


if __name__ == "__main__":
    main()
