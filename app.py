#!/usr/bin/env python3
"""入口：只负责起服务。业务在 shop/ 包里（store=数据层, web=页面与API, watch=手表版）。"""
import os

from shop import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8101")), threaded=True)
