"""业务规则测试：在临时 SQLite 库上直接驱动服务层。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import init_db  # noqa: E402
from app import services  # noqa: E402


class GalleryTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.conn = init_db(self.tmp.name)

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.tmp.name + suffix)
            except FileNotFoundError:
                pass

    # -- 小工具 --
    def clock(self):
        return services.now(self.conn)

    def set_clock(self, value):
        self.conn.execute("UPDATE clock SET now_min = ? WHERE id = 1", (value,))
        self.conn.commit()

    def case(self, name="柜"):
        return services.create_case(self.conn, name)

    def exhibit(self, name, limit, case_id=None):
        return services.create_exhibit(self.conn, name, limit, case_id)

    def used(self, exhibit_id):
        return services._used_total(self.conn, exhibit_id)

    def remaining(self, exhibit_id):
        row = self.conn.execute(
            "SELECT limit_lux_min FROM exhibit WHERE id = ?", (exhibit_id,)
        ).fetchone()
        return row["limit_lux_min"] - self.used(exhibit_id)

    def sessions(self):
        return self.conn.execute(
            "SELECT * FROM light_session ORDER BY id"
        ).fetchall()

    def usages(self, session_id):
        return self.conn.execute(
            "SELECT * FROM usage_record WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()


class TestAutoOffAndBilling(GalleryTestBase):
    def test_integer_minutes_auto_off_at_limit(self):
        """再亮一分钟会超限即熄灯：100 lx·min 上限、50 lx → 亮 2 分钟。"""
        c = self.case()
        e = self.exhibit("卷轴", 100, c)
        services.turn_on(self.conn, c, 50)
        s = self.sessions()[-1]
        self.assertEqual(s["start_min"], 0)
        self.assertEqual(s["end_min"], 2)  # 预先算好的计划熄灯时刻
        self.assertEqual(s["settled"], 0)
        # 快进跨过熄灯时刻
        settled = services.advance_clock(self.conn, 10)
        self.assertEqual(settled, 1)
        self.assertEqual(self.clock(), 10)
        s = self.sessions()[-1]
        self.assertEqual(s["end_min"], 2)          # 只记实际亮灯的 2 分钟
        self.assertEqual(s["settled"], 1)
        self.assertEqual(self.used(e), 100)        # 50 lx × 2 min
        self.assertTrue(s["auto_ended"])
        self.assertIn("卷轴", s["end_reason"])
        # 已熄灯的柜保持关闭：再次快进不会产生新记录
        services.advance_clock(self.conn, 5)
        self.assertEqual(len(self.sessions()), 1)

    def test_manual_off_bills_actual_minutes(self):
        c = self.case()
        e1 = self.exhibit("甲", 100000, c)
        e2 = self.exhibit("乙", 100000, c)
        services.turn_on(self.conn, c, 100)
        services.advance_clock(self.conn, 3)
        services.turn_off(self.conn, c)
        s = self.sessions()[-1]
        self.assertEqual((s["start_min"], s["end_min"]), (0, 3))
        self.assertEqual(s["end_reason"], "手动关灯")
        self.assertEqual(self.used(e1), 300)
        self.assertEqual(self.used(e2), 300)
        # 每件展品只记一笔总账，而非逐分钟三笔
        self.assertEqual(len(self.usages(s["id"])), 2)

    def test_move_during_lit_session_billing_splits_by_presence(self):
        """亮灯期间移柜：按各展品实际在柜区间记账，历史账不被扫改。"""
        c1, c2 = self.case("A"), self.case("B")
        e = self.exhibit("册页", 10000, c1)
        services.turn_on(self.conn, c1, 100)
        services.advance_clock(self.conn, 4)   # t=4
        services.move_exhibit(self.conn, e, c2)
        services.advance_clock(self.conn, 3)   # t=7
        services.turn_off(self.conn, c1)
        s1 = self.sessions()[0]
        # 展品只在 [0,4) 在 A 柜
        self.assertEqual(self.usages(s1["id"])[0]["present_minutes"], 4)
        self.assertEqual(self.used(e), 400)

        services.turn_on(self.conn, c2, 200)
        services.advance_clock(self.conn, 2)   # t=9
        services.turn_off(self.conn, c2)
        s2 = self.sessions()[1]
        self.assertEqual(self.usages(s2["id"])[0]["present_minutes"], 2)
        self.assertEqual(self.used(e), 400 + 400)

    def test_move_in_tightens_deadline_move_out_relaxes(self):
        c = self.case()
        e1 = self.exhibit("余量多", 1000, c)
        services.turn_on(self.conn, c, 100)   # 可撑 10 分钟 → deadline 10
        self.assertEqual(self.sessions()[-1]["end_min"], 10)
        e2 = self.exhibit("余量少", 300, None)
        self.set_clock(2)
        services.move_exhibit(self.conn, e2, c)   # t=2，余量 300 → deadline 5
        self.assertEqual(self.sessions()[-1]["end_min"], 5)
        services.move_exhibit(self.conn, e2, None)  # 移出后按剩余展品现余量放松
        # t=2 时剩余展品余量仍为 1000，可再亮 10 分钟 → 期限回到 12
        self.assertEqual(self.sessions()[-1]["end_min"], 12)
        # 移出的展品历史账不受影响
        self.assertEqual(self.used(e2), 0)


class TestCorrection(GalleryTestBase):
    def _correction_scenario(self):
        """换柜后更正的标准场景。"""
        c1, c2 = self.case("A"), self.case("B")
        e = self.exhibit("纸本", 100000, c1)
        services.turn_on(self.conn, c1, 100)
        services.advance_clock(self.conn, 5)       # t=5
        services.move_exhibit(self.conn, e, c2)    # 换柜
        services.advance_clock(self.conn, 2)       # t=7
        services.turn_off(self.conn, c1)           # 原区间 [0,7)，在柜 [0,5)
        return c1, c2, e, self.sessions()[0]

    def test_correct_keeps_interval_and_appends_delta(self):
        c1, c2, e, s = self._correction_scenario()
        original_usage = self.used(e)
        self.assertEqual(original_usage, 500)       # 100 lx × 5 min
        services.correct_session(self.conn, s["id"], 130)
        s2 = self.conn.execute(
            "SELECT * FROM light_session WHERE id = ?", (s["id"],)
        ).fetchone()
        # 原亮灯区间保留
        self.assertEqual((s2["start_min"], s2["end_min"]), (0, 7))
        self.assertEqual(s2["lux"], 130)
        rows = self.usages(s["id"])
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]["correction_id"])           # 原始账保留
        self.assertIsNotNone(rows[1]["correction_id"])
        self.assertEqual(rows[1]["present_minutes"], 5)        # 原在柜时间
        self.assertEqual(rows[1]["delta_lux_min"], 5 * 30)     # 照度差补记
        self.assertEqual(self.used(e), 500 + 150)

    def test_correct_downward_writes_negative_delta(self):
        c1, c2, e, s = self._correction_scenario()
        services.correct_session(self.conn, s["id"], 80)
        rows = self.usages(s["id"])
        self.assertEqual(rows[1]["delta_lux_min"], 5 * -20)
        self.assertEqual(self.used(e), 500 - 100)

    def test_correct_recomputes_current_case_deadline_and_can_shut_off(self):
        """更正后受光展品现柜亮灯：重算熄灯时刻，余量不够下一分钟立即熄灯。"""
        c1, c2, e, s = self._correction_scenario()
        # 展品现柜 B 开灯，余量 99500、100 lx
        services.turn_on(self.conn, c2, 100)
        lit = self.sessions()[-1]
        self.assertIsNotNone(lit["end_min"])
        # 把原记录照度从 100 更正为 20000：补差 5×19900=99500，余量归零
        services.correct_session(self.conn, s["id"], 20000)
        lit = self.conn.execute(
            "SELECT * FROM light_session WHERE id = ?", (lit["id"],)
        ).fetchone()
        self.assertEqual(lit["settled"], 1)                    # 已被立即熄灯
        self.assertEqual(lit["end_min"], self.clock())
        self.assertIn("照度更正", lit["end_reason"])
        self.assertEqual(self.remaining(e), 0)
        # 已熄灯的柜保持关闭
        self.assertIsNone(services._active_session(self.conn, c2))

    def test_correct_only_ended_sessions(self):
        c = self.case()
        self.exhibit("x", 100000, c)
        services.turn_on(self.conn, c, 100)
        with self.assertRaises(services.ServiceError):
            services.correct_session(self.conn, self.sessions()[-1]["id"], 200)


class TestImmediateShutoff(GalleryTestBase):
    def test_turn_on_shuts_immediately_when_next_minute_exceeds(self):
        c = self.case()
        e = self.exhibit("脆弱件", 80, c)
        # 先制造 50 lx·min 已受光（10 lx × 5 分钟，手动关灯）
        services.turn_on(self.conn, c, 10)
        services.advance_clock(self.conn, 5)
        services.turn_off(self.conn, c)
        self.assertEqual(self.remaining(e), 30)
        # 50 lx 再亮一分钟 → 50 > 30，立即熄灯、零记账
        services.turn_on(self.conn, c, 50)
        s = self.sessions()[-1]
        self.assertEqual(s["start_min"], s["end_min"])
        self.assertEqual(s["settled"], 1)
        self.assertIn("开灯即熄灯", s["end_reason"])
        self.assertEqual(self.used(e), 50)
        self.assertEqual(len(self.usages(s["id"])), 0)


class TestFastForwardIsSetBased(GalleryTestBase):
    def test_long_fast_forward_does_not_loop_per_minute_or_per_exhibit(self):
        """快进 1000 分钟与 10 分钟的 SQL 执行数应相同（与分钟数无关）。"""
        def build_and_run(minutes):
            c = self.case("C")
            for i in range(3):
                self.exhibit(f"件{i}", 500, c)
            services.turn_on(self.conn, c, 100)  # 5 分钟后到期
            counts = []
            self.conn.set_trace_callback(lambda _sql: counts.append(1))
            services.advance_clock(self.conn, minutes)
            self.conn.set_trace_callback(None)
            return len(counts)

        n_short = build_and_run(10)
        # 新库重来一遍，快进 1000 分钟
        self.tearDown()
        self.setUp()
        n_long = build_and_run(1000)
        self.assertEqual(n_short, n_long, "SQL 执行数不应随快进分钟数增长")

    def test_due_case_emptied_before_settle_bills_nothing(self):
        """到期残留且整段无在柜展品：快进结算不报错、不记账，按搬空原因熄灯。"""
        c1, c2 = self.case("A"), self.case("B")
        e = self.exhibit("流动件", 500, c1)
        services.turn_on(self.conn, c1, 100)   # deadline 5
        # 立刻把展品移走：本段实际在柜 0 分钟
        services.move_exhibit(self.conn, e, c2)
        s = self.sessions()[-1]
        self.assertIsNone(s["end_min"])        # 搬空后无自动期限
        # 手工模拟“曾有期限、搬空时未及重算”的到期残留
        self.conn.execute(
            "UPDATE light_session SET end_min = 5, auto_ended = 1 WHERE id = ?",
            (s["id"],),
        )
        self.conn.commit()
        settled = services.advance_clock(self.conn, 10)
        self.assertEqual(settled, 1)
        s = self.sessions()[-1]
        self.assertEqual(s["settled"], 1)
        self.assertIn("搬空", s["end_reason"])
        self.assertEqual(len(self.usages(s["id"])), 0)
        self.assertEqual(self.used(e), 0)

    def test_fast_forward_settles_multiple_cases_in_one_pass(self):
        c1, c2 = self.case("A"), self.case("B")
        e1 = self.exhibit("a", 200, c1)
        e2 = self.exhibit("b", 300, c2)
        services.turn_on(self.conn, c1, 100)   # deadline 2
        services.turn_on(self.conn, c2, 100)   # deadline 3
        settled = services.advance_clock(self.conn, 50)
        self.assertEqual(settled, 2)
        self.assertEqual(self.used(e1), 200)
        self.assertEqual(self.used(e2), 300)
        # 两个柜都保持关闭
        self.assertIsNone(services._active_session(self.conn, c1))
        self.assertIsNone(services._active_session(self.conn, c2))


class TestEmptyCase(GalleryTestBase):
    def test_empty_case_stays_lit_and_bills_nothing(self):
        c = self.case()
        services.turn_on(self.conn, c, 500)
        s = self.sessions()[-1]
        self.assertIsNone(s["end_min"])
        self.assertEqual(s["settled"], 0)
        services.advance_clock(self.conn, 100)
        services.turn_off(self.conn, c)
        self.assertEqual(len(self.usages(s["id"])), 0)
        # 展品之后入柜，熄灯时刻按入柜时余量重算
        e = self.exhibit("新来的", 300, None)
        services.turn_on(self.conn, c, 100)
        self.set_clock(150)
        services.move_exhibit(self.conn, e, c)
        self.assertEqual(self.sessions()[-1]["end_min"], 153)


if __name__ == "__main__":
    unittest.main(verbosity=2)
