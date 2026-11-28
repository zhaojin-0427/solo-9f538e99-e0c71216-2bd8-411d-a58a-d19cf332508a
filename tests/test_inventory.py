"""盘点改位规则测试：逐柜清点、失效判定、整批拒绝、差异改位、待核与重启。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import init_db  # noqa: E402
from app import services  # noqa: E402


class InventoryTestBase(unittest.TestCase):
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

    def case(self, name):
        return services.create_case(self.conn, name)

    def exhibit(self, name, limit, case_id=None):
        return services.create_exhibit(self.conn, name, limit, case_id)

    def set_clock(self, value):
        self.conn.execute("UPDATE clock SET now_min = ? WHERE id = 1", (value,))
        self.conn.commit()

    def assert_case(self, exhibit_id, case_id):
        row = self.conn.execute(
            "SELECT case_id FROM exhibit WHERE id = ?", (exhibit_id,)
        ).fetchone()
        self.assertEqual(row["case_id"], case_id)

    def movements(self, exhibit_id):
        return self.conn.execute(
            "SELECT * FROM movement WHERE exhibit_id = ? ORDER BY id", (exhibit_id,)
        ).fetchall()

    def state(self):
        return services.inventory_state(self.conn)

    def assert_needs_count(self, *case_names):
        state = self.state()
        names = set()
        for entry in state["cases"]:
            if entry["needs_count"]:
                names.add(entry["inv_case"]["case_name"])
        self.assertEqual(names, set(case_names))


class TestOpenAndLighting(InventoryTestBase):
    def test_only_one_round_and_only_unlit_cases(self):
        a, b = self.case("A"), self.case("B")
        self.exhibit("甲", 100000, a)
        services.turn_on(self.conn, a, 10)
        with self.assertRaises(services.ServiceError) as ctx:
            services.open_inventory(self.conn, [a, b])
        self.assertIn("正在亮灯", str(ctx.exception))
        services.turn_off(self.conn, a)
        services.open_inventory(self.conn, [a, b])
        with self.assertRaises(services.ServiceError) as ctx:
            services.open_inventory(self.conn, [b])
        self.assertIn("已有进行中的盘点单", str(ctx.exception))

    def test_cases_in_round_cannot_be_turned_on_until_confirmed(self):
        a, b = self.case("A"), self.case("B")
        e = self.exhibit("甲", 100000, a)
        services.open_inventory(self.conn, [a])
        with self.assertRaises(services.ServiceError) as ctx:
            services.turn_on(self.conn, a, 50)
        self.assertIn("盘点中", str(ctx.exception))
        # 非本轮柜可正常开灯
        services.turn_on(self.conn, b, 50)
        # 盘点中仍可登记展品和移柜
        new_id = self.exhibit("新入", 100000, b)
        services.move_exhibit(self.conn, e, b)
        self.assertEqual(self.movements(e)[-1]["case_id"], b)
        self.assert_case(new_id, b)
        # 清点结束后可再开灯
        services.mark_inventory_case(self.conn, a, [])
        services.confirm_inventory(self.conn)
        services.turn_on(self.conn, a, 50)   # 无异常


class TestCaseMarking(InventoryTestBase):
    def test_empty_case_must_still_be_confirmed(self):
        a, b = self.case("A"), self.case("B")
        services.open_inventory(self.conn, [a, b])
        services.mark_inventory_case(self.conn, a, [])
        self.assert_needs_count("B")
        with self.assertRaises(services.ServiceError) as ctx:
            services.confirm_inventory(self.conn)
        self.assertIn("B", str(ctx.exception))
        # 拒绝后仍可补清点再确认
        services.mark_inventory_case(self.conn, b, [])
        result = services.confirm_inventory(self.conn)
        self.assertEqual(result["relocated_count"], 0)

    def test_remark_requires_newer_movement_free_window(self):
        a = self.case("A")
        e = self.exhibit("甲", 100000, a)
        services.open_inventory(self.conn, [a])
        services.mark_inventory_case(self.conn, a, [e])
        self.assert_needs_count()        # 已清点且有效
        services.move_exhibit(self.conn, e, None)   # 同一分钟移出
        self.assert_needs_count("A")
        services.move_exhibit(self.conn, e, a)      # 同一分钟又移回
        self.assert_needs_count("A")
        services.mark_inventory_case(self.conn, a, [e])
        self.assert_needs_count()
        services.mark_inventory_case(self.conn, a, [])
        self.assert_needs_count()


class TestInvalidationByMovement(InventoryTestBase):
    def test_move_out_and_back_in_same_minute_invalidates_old_count(self):
        """移出又移回（同一分钟）也失效；旧清点不能用来确认。"""
        a, b = self.case("A"), self.case("B")
        e = self.exhibit("纸本", 100000, a)
        services.open_inventory(self.conn, [a, b])
        services.mark_inventory_case(self.conn, a, [e])
        services.mark_inventory_case(self.conn, b, [])
        self.assert_needs_count()
        services.move_exhibit(self.conn, e, b)
        services.move_exhibit(self.conn, e, a)
        # 纸本进出 B 柜、又回落 A 柜：A、B 的旧清点都已失效
        self.assert_needs_count("A", "B")
        with self.assertRaises(services.ServiceError) as ctx:
            services.confirm_inventory(self.conn)
        message = str(ctx.exception)
        self.assertIn("还需清点", message)
        self.assertIn("A", message)
        self.assertIn("B", message)
        # 拒绝整批：没有任何改位、系统柜位与流水都不变
        self.assert_case(e, a)
        self.assertEqual(int(self.conn.execute(
            "SELECT COUNT(*) FROM inventory_relocation").fetchone()[0]), 0)
        round_row = self.conn.execute(
            "SELECT status FROM inventory_round ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(round_row["status"], "open")
        # 重盘 A 与 B 后可确认；A 现见纸本、B 为空，系统柜位不变
        services.mark_inventory_case(self.conn, a, [e])
        services.mark_inventory_case(self.conn, b, [])
        result = services.confirm_inventory(self.conn)
        self.assertEqual(result["relocated_count"], 0)
        self.assert_case(e, a)

    def test_move_into_round_case_invalidates_that_case_too(self):
        a, b = self.case("A"), self.case("B")
        e = self.exhibit("外来", 100000, None)
        services.open_inventory(self.conn, [a])
        services.mark_inventory_case(self.conn, a, [])
        services.move_exhibit(self.conn, e, a)    # 盘点中仍可移柜，但该柜清点失效
        self.assert_needs_count("A")
        with self.assertRaises(services.ServiceError):
            services.confirm_inventory(self.conn)

    def test_move_in_unrelated_cases_does_not_invalidate(self):
        a, b, c = self.case("A"), self.case("B"), self.case("C")
        e = self.exhibit("无关", 100000, c)
        services.open_inventory(self.conn, [a, b])
        services.mark_inventory_case(self.conn, a, [])
        services.mark_inventory_case(self.conn, b, [])
        services.move_exhibit(self.conn, e, None)  # C -> 柜外，不在本轮
        self.assert_needs_count()
        services.confirm_inventory(self.conn)


class TestConfirmRelocation(InventoryTestBase):
    def test_single_case_seen_elsewhere_relocates_at_confirm_time(self):
        a, b = self.case("A"), self.case("B")
        paper = self.exhibit("纸本", 100000, a)
        services.open_inventory(self.conn, [a, b])
        self.set_clock(42)
        services.mark_inventory_case(self.conn, a, [])       # A 空
        services.mark_inventory_case(self.conn, b, [paper])  # B 见到纸本
        result = services.confirm_inventory(self.conn)
        self.assertEqual(result["relocated_count"], 1)
        self.assertEqual(result["matched_count"], 0)
        self.assert_case(paper, b)
        last_move = self.movements(paper)[-1]
        self.assertEqual(last_move["case_id"], b)
        self.assertEqual(last_move["at_min"], 42)       # 确认时的演练时刻
        row = self.conn.execute(
            "SELECT * FROM inventory_relocation WHERE exhibit_id = ?", (paper,)
        ).fetchone()
        self.assertEqual((row["from_case_id"], row["to_case_id"], row["at_min"]),
                         (a, b, 42))
        # 历史灯账不受影响
        self.assertEqual(services._used_total(self.conn, paper), 0)

    def test_matched_and_conflicting_exhibits_are_classified(self):
        a, b, c = self.case("A"), self.case("B"), self.case("C")
        matched = self.exhibit("对上", 100000, a)
        moved = self.exhibit("换柜", 100000, a)
        multi = self.exhibit("两柜都见", 100000, a)
        unseen = self.exhibit("全轮未见", 100000, a)
        origin_out = self.exhibit("原柜不在本轮", 100000, c)
        services.open_inventory(self.conn, [a, b])
        services.mark_inventory_case(self.conn, a, [matched, multi])
        services.mark_inventory_case(
            self.conn, b, [moved, multi, origin_out]
        )
        result = services.confirm_inventory(self.conn)
        self.assertEqual(result["matched_count"], 1)     # 只有“对上”
        self.assertEqual(result["relocated_count"], 1)   # 只有“换柜”
        self.assertEqual(result["pending_count"], 3)
        self.assert_case(matched, a)
        self.assert_case(moved, b)
        self.assert_case(multi, a)          # 多柜见到：保留原柜位
        self.assert_case(unseen, a)         # 全轮未见：保留原柜位
        self.assert_case(origin_out, c)     # 原柜不在本轮：保留原柜位
        reasons = {
            r["exhibit_id"]: r["reason"] for r in self.conn.execute(
                "SELECT * FROM inventory_pending"
            ).fetchall()
        }
        self.assertEqual(reasons, {
            multi: "multi_case", unseen: "unseen", origin_out: "origin_outside",
        })

    def test_exhibit_outside_round_cases_is_untouched(self):
        """系统记在本轮柜之外、且未在任何本轮柜见到的展品不在本轮待核范围。"""
        a, c = self.case("A"), self.case("C")
        other = self.exhibit("别柜的", 100000, c)
        services.open_inventory(self.conn, [a])
        services.mark_inventory_case(self.conn, a, [])
        result = services.confirm_inventory(self.conn)
        self.assertEqual(result["pending_count"], 0)
        self.assert_case(other, c)


class TestConfirmOnlyReadsDiffs(unittest.TestCase):
    def _count_sql(self, n_matched):
        """独立新库上开单、清点、确认，返回确认期实际执行的 SQL 条数。"""
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        conn = init_db(tmp.name)
        try:
            a = services.create_case(conn, "A")
            ids = [
                services.create_exhibit(conn, f"对上{i}", 100000, a)
                for i in range(n_matched)
            ]
            services.open_inventory(conn, [a])
            services.mark_inventory_case(conn, a, ids)
            counts = []
            conn.set_trace_callback(lambda sql: counts.append(sql))
            services.confirm_inventory(conn)
            conn.set_trace_callback(None)
        finally:
            conn.close()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(tmp.name + suffix)
                except FileNotFoundError:
                    pass
        return len(counts)

    def test_confirm_does_not_reread_matched_exhibit_details(self):
        """正常对上的展品再多也不重读其明细：确认期 SQL 数不随对上件数增长。"""
        self.assertEqual(
            self._count_sql(2), self._count_sql(50),
            "确认期 SQL 数不应随对上展品数增长",
        )


class TestRestartPersistence(InventoryTestBase):
    def test_round_survives_restart_and_can_continue(self):
        a, b = self.case("A"), self.case("B")
        paper = self.exhibit("纸本", 100000, a)
        services.open_inventory(self.conn, [a, b])
        services.mark_inventory_case(self.conn, a, [])
        # 模拟重启：关闭连接后重新打开同一个库文件
        self.conn.close()
        self.conn = init_db(self.tmp.name)
        state = self.state()
        self.assertIsNotNone(state)
        self.assertEqual(
            {e["inv_case"]["case_name"]: e["needs_count"] for e in state["cases"]},
            {"A": False, "B": True},
        )
        services.mark_inventory_case(self.conn, b, [paper])
        result = services.confirm_inventory(self.conn)
        self.assertEqual(result["relocated_count"], 1)
        self.assert_case(paper, b)


if __name__ == "__main__":
    unittest.main(verbosity=2)
