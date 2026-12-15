"""Flask 앱을 만드는 파일입니다. run.py가 여기의 create_app()을 불러 사이트를 띄웁니다."""
from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import Config
from .db import Database
from .service import CompanyService


def create_app(overrides: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_object(Config)
    if overrides:  # 테스트할 때 설정을 바꾸기 위해 씁니다
        app.config.update(overrides)

    db = Database(app.config["DATABASE_PATH"])
    app.extensions["service"] = CompanyService(
        app.config, db, client=app.config.get("DART_CLIENT"), nts=app.config.get("NTS_CLIENT")
    )

    if app.config.get("ON_RENDER"):
        # Render는 앞단 프록시를 거쳐 들어오므로, 실제 접속 주소·https 여부를 프록시 정보에서 읽습니다.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    from . import auth, fi, mg, monitor, report_routes, savings, unlisted, watchlist
    auth.init_app(app)
    report_routes.init_app(app)
    unlisted.init_app(app)
    savings.init_app(app)
    mg.init_app(app)
    fi.init_app(app)
    watchlist.init_app(app)
    monitor.init_app(app)

    from .routes import bp
    app.register_blueprint(bp)
    return app
