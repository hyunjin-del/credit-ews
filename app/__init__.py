"""Flask 앱을 만드는 파일입니다. run.py가 여기의 create_app()을 불러 사이트를 띄웁니다."""
from flask import Flask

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

    from .routes import bp
    app.register_blueprint(bp)
    return app
