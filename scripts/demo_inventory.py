"""交付演练：移柜后用旧清点确认被拒绝，重盘后按实见位置改位。

运行：
    PYTHONPATH=.pydeps python3 -I scripts/demo_inventory.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".pydeps"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.db import init_db  # noqa: E402
from app import services  # noqa: E402


def line(title):
    print(f"\n=== {title} ===")


def show_cases(conn, case_ids):
    for name, cid in case_ids:
        rows = conn.execute(
            "SELECT id, name FROM exhibit WHERE case_id = ? ORDER BY id", (cid,)
        ).fetchall()
        print(f"  {name}（系统柜位）：" + ("、".join(
            f"#{r['id']} {r['name']}" for r in rows) or "空"))


def main():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    conn = init_db(tmp.name)
    case_ids = []

    try:
        line("建档：A/B 两柜；纸本 #1 系统记在 A 柜，实际已被人放到 B 柜；绢本 #2 在 A 柜且已亮灯结束")
        a = services.create_case(conn, "A柜")
        b = services.create_case(conn, "B柜")
        case_ids = [("A柜", a), ("B柜", b)]
        paper = services.create_exhibit(conn, "纸本-17", 100000, a)
        silk = services.create_exhibit(conn, "绢本-08", 100000, a)
        show_cases(conn, case_ids)

        line("清点前移柜一次：把纸本从 A 移到 B（仅模拟实物位置，随后又移回 A 让系统保持旧柜位）")
        services.move_exhibit(conn, paper, b)
        services.move_exhibit(conn, paper, a)
        show_cases(conn, case_ids)
        print("  同一分钟内移出又移回：系统柜位仍为 A，但两次移柜流水已留下。")

        line("开盘点单（只含未亮灯柜），逐柜提交：A 见绢本、B 见纸本")
        services.open_inventory(conn, [a, b])
        t_open = services.now(conn)
        services.mark_inventory_case(conn, a, [silk])
        services.mark_inventory_case(conn, b, [paper])
        print(f"  盘点单开于第 {t_open} 分钟，两柜清点均有效。")

        line("在确认前再移柜一次：纸本从 B 移回 A —— A、B 的旧清点随即失效")
        services.move_exhibit(conn, paper, b)
        services.move_exhibit(conn, paper, a)
        state = services.inventory_state(conn)
        print("  仍需清点的柜：" + "、".join(state["pending_case_names"]))

        line("拿旧清点确认：整批拒绝，列出还需清点的柜，不写任何改位")
        try:
            services.confirm_inventory(conn)
            raise AssertionError("旧清点不应被接受")
        except services.ServiceError as exc:
            print(f"  拒绝结果：{exc}")
        show_cases(conn, case_ids)
        print("  系统柜位未变；改位记录数：",
              conn.execute("SELECT COUNT(*) FROM inventory_relocation").fetchone()[0])
        print("  盘点单状态：",
              conn.execute("SELECT status FROM inventory_round ORDER BY id DESC LIMIT 1")
              .fetchone()["status"])

        line("重盘：A 见绢本、B 见纸本；确认改位")
        services.mark_inventory_case(conn, a, [silk])
        services.mark_inventory_case(conn, b, [paper])
        t_confirm = services.now(conn)
        services.advance_clock(conn, 7)     # 确认时的演练时刻
        t_confirm = services.now(conn)
        result = services.confirm_inventory(conn)
        print(f"  确认结果：对上 {result['matched_count']} 件，"
              f"改位 {result['relocated_count']} 件，待核 {result['pending_count']} 件")
        show_cases(conn, case_ids)
        mv = conn.execute(
            "SELECT * FROM movement WHERE exhibit_id = ? ORDER BY id DESC LIMIT 1",
            (paper,),
        ).fetchone()
        print(f"  纸本最近一条移柜流水：目标 {mv['case_id']}（B柜），"
              f"时刻第 {mv['at_min']} 分钟（确认时演练时刻 {t_confirm}）")
        last = services.latest_inventory(conn)
        for x in last["relocations"]:
            print(f"  改位：{x['exhibit_name']} {x['from_name']} → {x['to_name']}")
        for x in last["pending"]:
            print(f"  待核：{x['exhibit_name']}（{x['reason']}，保留 {x['kept_case_name']}）")
        assert [x["exhibit_name"] for x in last["relocations"]] == ["纸本-17"]

        line("重启：关闭连接后重新打开同一库文件，结果与柜位仍在")
        conn.close()
        conn = init_db(tmp.name)
        last = services.latest_inventory(conn)
        print("  最近一次确认：", last["round"]["status"],
              f"改位 {last['round']['relocated_count']} 件")
        show_cases(conn, case_ids)
        assert conn.execute(
            "SELECT case_id FROM exhibit WHERE id = ?", (paper,)
        ).fetchone()[0] == b

        print("\n演练通过。")
    finally:
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(tmp.name + suffix)
            except FileNotFoundError:
                pass


if __name__ == "__main__":
    main()
