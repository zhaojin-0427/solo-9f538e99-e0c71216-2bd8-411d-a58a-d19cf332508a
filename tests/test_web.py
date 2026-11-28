"""网页冒烟测试：全流程走 Flask 测试客户端。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.db import init_db  # noqa: E402


class WebSmokeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        init_db(self.tmp.name)
        self.app = create_app(self.tmp.name)
        self.client = self.app.test_client()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.tmp.name + suffix)
            except FileNotFoundError:
                pass

    def test_full_flow_over_http(self):
        # 建柜、建展品
        r = self.client.post("/cases", data={"name": "一号柜"}, follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        r = self.client.post(
            "/exhibits",
            data={"name": "古卷", "limit_lux_min": "200", "case_id": "1"},
            follow_redirects=True,
        )
        self.assertIn("古卷", r.get_data(as_text=True))

        # 开灯 100 lx，快进 3 分钟（应在第 2 分钟自动熄灯）
        self.client.post("/cases/1/on", data={"lux": "100"}, follow_redirects=True)
        r = self.client.post("/clock/advance", data={"minutes": "3"},
                             follow_redirects=True)
        self.assertIn("到期熄灯 1 个柜", r.get_data(as_text=True))
        html = r.get_data(as_text=True)
        self.assertIn("照度上限自动熄灯", html)
        self.assertIn("古卷", html)

        # 更正已结束记录：100 -> 120 lx
        r = self.client.post("/sessions/1/correct", data={"new_lux": "120"},
                             follow_redirects=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("更正补差", r.get_data(as_text=True))

        # 手动开灯后立即关灯、移柜
        self.client.post("/cases/1/on", data={"lux": "50"}, follow_redirects=True)
        # 余量 200-240=-40，开灯即熄灯
        r = self.client.get("/")
        self.assertIn("开灯即熄灯", r.get_data(as_text=True))
        self.client.post("/exhibits/1/move", data={"case_id": ""},
                         follow_redirects=True)
        r = self.client.get("/")
        self.assertIn("（柜外）", r.get_data(as_text=True))

    def test_bad_input_flashes_error(self):
        self.client.post("/cases", data={"name": "空柜"})
        r = self.client.post("/cases/1/on", data={"lux": "0"},
                             follow_redirects=True)
        self.assertIn("照度必须是正整数", r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
