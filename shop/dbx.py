"""加密数据库连接（SQLCipher，文件级整库加密，数据内容一字不改）。

密钥在 data/.dbkey（64 位十六进制原始密钥，权限 600）。缺文件/格式不对一律抛错，
绝不静默退回明文连接——宁可服务起不来，也不让明文落盘。
"""
import os
from pathlib import Path

KEYFILE = Path(os.environ.get("AFU_DB_KEYFILE")
               or (Path(__file__).resolve().parent.parent / "data" / ".dbkey"))


def secret():
    try:
        k = KEYFILE.read_text().strip()
    except OSError as e:
        raise RuntimeError("dbx: 读不到密钥文件 %s (%s)" % (KEYFILE, e))
    if len(k) != 64:
        raise RuntimeError("dbx: 密钥文件 %s 长度 %d，应为 64 位 hex" % (KEYFILE, len(k)))
    int(k, 16)
    return k


class _Enc:
    """延迟导入 sqlcipher3，避免 import 顺序影响 flask 启动。"""
    @staticmethod
    def mod():
        import sqlcipher3
        return sqlcipher3


def connect(path, **kw):
    sc = _Enc.mod()
    c = sc.connect(str(path), **kw)
    c.execute('PRAGMA key = "x\'%s\'"' % secret())
    # 立刻读一次元数据校验密钥；错密钥在这里就炸
    c.execute("SELECT count(*) FROM sqlite_master").fetchone()
    return c


def Row():
    return _Enc.mod().Row
