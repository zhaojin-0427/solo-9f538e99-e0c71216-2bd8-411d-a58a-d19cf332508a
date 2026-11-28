"""交付前演练：换柜后更正的完整链路（不依赖测试框架，可直接运行）。

运行：
    PYTHONPATH=.pydeps:. python3 -I scripts/demo_correction.py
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


def main():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    conn = init_db(tmp.name)

    line("建档：A/B 两柜；纸本上限 100000 lx·min，先入 A 柜")
    a = services.create_case(conn, "A柜")
    b = services.create_case(conn, "B柜")
    paper = services.create_exhibit(conn, "纸本-17", 100000, a)
    other = services.create_exhibit(conn, "绢本-08", 100000, a)

    line("A 柜以 100 lx 开灯，快进 5 分钟后把纸本换到 B 柜，再快进 2 分钟手动关灯")
    services.turn_on(conn, a, 100)
    services.advance_clock(conn, 5)          # t=5
    services.move_exhibit(conn, paper, b)    # 移柜不结算、不改历史
    services.advance_clock(conn, 2)          # t=7
    services.turn_off(conn, a)               # 区间 [0,7)
    s1 = conn.execute("SELECT * FROM light_session WHERE id=1").fetchone()
    print(f"亮灯区间保留：[{s1['start_min']}, {s1['end_min']})，原因：{s1['end_reason']}")
    for u in services.session_usages(conn, s1["id"]):
        print(f"  原始账：{u['exhibit_name']} 在柜 {u['present_minutes']} 分钟 "
              f"× {u['lux']} lx = {u['delta_lux_min']} lx·min")
    print(f"纸本累计已受光：{services._used_total(conn, paper)}（只算在 A 的 5 分钟）")

    line("更正：该段照度实际为 130 lx（原 100），保留原区间补差")
    services.correct_session(conn, s1["id"], 130)
    s1b = conn.execute("SELECT * FROM light_session WHERE id=1").fetchone()
    print(f"区间仍为：[{s1b['start_min']}, {s1b['end_min']})，照度字段更新为 {s1b['lux']} lx")
    for u in services.session_usages(conn, s1["id"]):
        print(f"  {u['kind']}：{u['exhibit_name']} 在柜 {u['present_minutes']} 分钟 "
              f"× 记账照度 {u['lux']} lx → {u['delta_lux_min']:+d} lx·min")
    print(f"纸本累计已受光：{services._used_total(conn, paper)}（500 + 5×30 = 650）")

    line("纸本现柜 B 以 100 lx 开灯，再把原记录大幅更正到 20000 lx")
    services.turn_on(conn, b, 100)
    lit_before = conn.execute("SELECT * FROM light_session WHERE id=2").fetchone()
    print(f"更正前 B 柜计划熄灯时刻：{lit_before['end_min']}（当前时钟 {services.now(conn)}）")
    services.correct_session(conn, s1["id"], 20000)   # 补差 5×19900=99500
    lit_after = conn.execute("SELECT * FROM light_session WHERE id=2").fetchone()
    print(f"纸本余量：{100000 - services._used_total(conn, paper)}")
    print(f"更正后 B 柜 settled={lit_after['settled']}，end_min={lit_after['end_min']}，"
          f"原因：{lit_after['end_reason']}")
    assert lit_after["settled"] == 1 and lit_after["end_min"] == services.now(conn)
    print("已熄灯的柜保持关闭：", services._active_session(conn, b) is None)

    line("快进 1000 分钟：只结算到期柜，不逐分钟推进；已关闭柜不复活")
    c = services.create_case(conn, "C柜")
    fresh = services.create_exhibit(conn, "新卷", 500, c)  # 200 lx → 2.5 取整 2 分钟
    services.turn_on(conn, c, 200)
    n = services.advance_clock(conn, 1000)
    print(f"快进结算柜数：{n}，当前时钟：{services.now(conn)}，新卷累计 {services._used_total(conn, fresh)} lx·min")
    rows = conn.execute("SELECT id, settled, start_min, end_min, end_reason "
                        "FROM light_session ORDER BY id").fetchall()
    for r in rows:
        print(f"  灯段 #{r['id']}: settled={r['settled']} "
              f"[{r['start_min']},{r['end_min']}) {r['end_reason'] or ''}")
    assert n == 1 and services._active_session(conn, b) is None

    conn.close()
    os.unlink(tmp.name)
    print("\n演练通过。")


if __name__ == "__main__":
    main()
