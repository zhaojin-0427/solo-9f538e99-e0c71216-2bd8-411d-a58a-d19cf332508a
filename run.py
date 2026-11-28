"""本地开发入口：python run.py（自动建库到 data/gallery.db）。"""
import os

from app.db import init_db
from app import create_app

DB_PATH = os.environ.get("DATABASE_PATH", "data/gallery.db")
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
init_db(DB_PATH)

app = create_app(DB_PATH)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
