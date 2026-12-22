"""afu 商品预定站点。app 工厂：注册 web（页面/API/台账）与 watch（手表版）。"""
import os

from flask import Flask

from . import web, watch, assets, label


def create_app():
    app = Flask(__name__, static_url_path="/s", static_folder=web.STATIC)
    _sec = os.environ.get("SHOP_SECRET")
    if not _sec:
        _f = os.path.join(os.path.dirname(__file__), '..', 'data', '.session_secret')
        try:
            _sec = open(_f).read().strip()
        except Exception:
            _sec = os.urandom(24).hex()
            try:
                os.makedirs(os.path.dirname(_f), exist_ok=True)
                with open(_f, 'w') as f:
                    f.write(_sec)
            except Exception:
                pass
    app.secret_key = _sec
    app.permanent_session_lifetime = 90 * 86400
    app.register_blueprint(web.bp)
    app.register_blueprint(assets.bp)
    app.register_blueprint(watch.bp)
    app.register_blueprint(label.bp)
    return app
