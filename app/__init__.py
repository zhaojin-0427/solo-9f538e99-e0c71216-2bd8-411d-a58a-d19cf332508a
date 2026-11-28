"""Flask 应用工厂。"""
import os

from flask import Flask

from . import db, routes


def create_app(database: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DATABASE"] = database or os.environ.get(
        "DATABASE_PATH", "/data/gallery.db"
    )
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret")
    db.ensure_schema(app.config["DATABASE"])
    db.init_app(app)
    app.register_blueprint(routes.bp)
    return app
