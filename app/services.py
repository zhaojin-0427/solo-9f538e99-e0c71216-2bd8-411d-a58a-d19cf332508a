"""展灯管理核心业务规则。

时间单位：整数分钟。所有写库动作在单个函数内整体提交。
设计要点：
- 亮灯期间不逐分钟记账，熄灯时按整段区间、以集合方式给当时在柜的展品记一笔；
- 快进只结算“已到期”的展柜，不逐分钟推进，也不逐件读写展品；
- 更正只追加补差记录，原亮灯区间与原账都保留。
"""
from __future__ import annotations

import sqlite3


class ServiceError(Exception):
    """业务规则错误，直接展示给馆员。"""


# ---------------------------------------------------------------- 基础工具

def now(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT now_min FROM clock WHERE id = 1").fetchone()[0])


def _set_clock(conn: sqlite3.Connection, value: int) -> None:
    conn.execute("UPDATE clock SET now_min = ? WHERE id = 1", (value,))


def _get_exhibit(conn: sqlite3.Connection, exhibit_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM exhibit WHERE id = ?", (exhibit_id,)).fetchone()
    if row is None:
        raise ServiceError("展品不存在")
    return row


def _get_case(conn: sqlite3.Connection, case_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM display_case WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        raise ServiceError("展柜不存在")
    return row


def _active_session(conn: sqlite3.Connection, case_id: int) -> sqlite3.Row | None:
    """进行中的亮灯记录：尚未结算（settled=0）。

    进行中时 end_min 为计划熄灯时刻（可能为 NULL=空柜），
    结算后 end_min 才是实际熄灯时刻。
    """
    return conn.execute(
        "SELECT * FROM light_session WHERE case_id = ? AND settled = 0",
        (case_id,),
    ).fetchone()


def _used_total(conn: sqlite3.Connection, exhibit_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(delta_lux_min), 0) FROM usage_record WHERE exhibit_id = ?",
        (exhibit_id,),
    ).fetchone()
    return int(row[0])


# ----------------------------------------------------- 集合式在柜时长与结算

_PRESENCE_SQL = """
WITH scope AS (
    SELECT id AS exhibit_id FROM exhibit WHERE case_id = :case_id
    UNION
    SELECT exhibit_id FROM movement WHERE case_id = :case_id
),
boundary AS (
    SELECT s.exhibit_id,
           COALESCE((SELECT at_min FROM movement m2
                     WHERE m2.exhibit_id = s.exhibit_id AND m2.at_min < :end
                     ORDER BY m2.at_min DESC, m2.id DESC LIMIT 1), -1) AS last_before,
           COALESCE((SELECT at_min FROM movement m3
                     WHERE m3.exhibit_id = s.exhibit_id AND m3.at_min > :end
                     ORDER BY m3.at_min ASC, m3.id ASC LIMIT 1), :end) AS next_at
    FROM scope s
),
events AS (
    SELECT exhibit_id, last_before AS at_min FROM boundary
    UNION
    SELECT exhibit_id, next_at      FROM boundary
    UNION
    SELECT exhibit_id, at_min FROM movement
    WHERE exhibit_id IN (SELECT exhibit_id FROM boundary)
),
spans AS (
    SELECT e.exhibit_id,
           e.at_min AS span_start,
           LEAD(e.at_min) OVER (PARTITION BY e.exhibit_id ORDER BY e.at_min) AS span_end,
           (SELECT m4.case_id FROM movement m4
            WHERE m4.exhibit_id = e.exhibit_id AND m4.at_min <= e.at_min
            ORDER BY m4.at_min DESC, m4.id DESC LIMIT 1) AS case_at_start
    FROM events e
)
SELECT exhibit_id,
       SUM(MAX(0, MIN(span_end, :end) - MAX(span_start, :start))) AS present_minutes
FROM spans
WHERE span_end IS NOT NULL
  AND case_at_start = :case_id
  AND span_start < :end AND span_end > :start
GROUP BY exhibit_id
HAVING present_minutes > 0
"""


def _presence_rows(conn: sqlite3.Connection, case_id: int,
                   start: int, end: int) -> list[sqlite3.Row]:
    """集合查询：[start, end) 内该柜各展品的在柜分钟（含移柜切分）。"""
    return conn.execute(
        _PRESENCE_SQL,
        {"case_id": case_id, "start": start, "end": end},
    ).fetchall()


def _bill_session(conn: sqlite3.Connection, session: sqlite3.Row,
                  end_min: int, correction_id: int | None = None) -> None:
    """按 [start_min, end_min) 整段结算：集合查询在柜展品，各记一笔总账。"""
    present = _presence_rows(
        conn, session["case_id"], session["start_min"], end_min
    )
    if not present:
        return
    lux = session["lux"]
    at = now(conn)
    conn.executemany(
        """
        INSERT INTO usage_record
            (session_id, exhibit_id, present_minutes, lux,
             delta_lux_min, correction_id, at_min)
        VALUES (:session_id, :exhibit_id, :minutes, :lux,
                :minutes * :lux, :correction_id, :at)
        """,
        [
            {
                "session_id": session["id"],
                "exhibit_id": r["exhibit_id"],
                "minutes": int(r["present_minutes"]),
                "lux": lux,
                "correction_id": correction_id,
                "at": at,
            }
            for r in present
        ],
    )
    # 批量重算受光展品的累计用量，不逐件读写
    conn.execute(
        """
        UPDATE exhibit
           SET used_total = (
               SELECT COALESCE(SUM(u.delta_lux_min), 0)
               FROM usage_record u
               WHERE u.exhibit_id = exhibit.id
           )
         WHERE id IN (SELECT exhibit_id FROM usage_record WHERE session_id = ?)
        """,
        (session["id"],),
    )


def _end_session(conn: sqlite3.Connection, session: sqlite3.Row,
                 end_min: int, reason: str, auto: bool) -> None:
    _bill_session(conn, session, end_min)
    conn.execute(
        "UPDATE light_session SET end_min = ?, end_reason = ?, "
        "auto_ended = ?, settled = 1 WHERE id = ?",
        (end_min, reason, 1 if auto else 0, session["id"]),
    )


# ------------------------------------------------------- 熄灯时刻（集合计算）

def _deadline_for_lit_case(conn: sqlite3.Connection, case_id: int,
                           lux: int) -> int | None:
    """依据当前各展品余量，算出该亮灯柜的熄灯时刻；空柜返回 None。"""
    t = now(conn)
    rows = conn.execute(
        """
        SELECT e.id, e.used_total AS used, e.limit_lux_min
          FROM exhibit e
         WHERE e.case_id = ?
        """,
        (case_id,),
    ).fetchall()
    if not rows:
        return None
    candidates = [
        t + max(0, (r["limit_lux_min"] - int(r["used"])) // lux)
        for r in rows
    ]
    return min(candidates)


def _recalc_lit_case(conn: sqlite3.Connection, case_id: int,
                     reason_prefix: str) -> None:
    """移柜/更正后重算某个亮灯柜的熄灯时刻；撑不到下一分钟立即熄灯。

    reason_prefix 用于说明触发原因（移柜 / 更正）。
    """
    session = _active_session(conn, case_id)
    if session is None:
        return
    t = now(conn)
    deadline = _deadline_for_lit_case(conn, case_id, session["lux"])
    if deadline is None:
        # 柜已空：没有在柜展品，不再有自动熄灯时刻
        conn.execute(
            "UPDATE light_session SET auto_ended = 0, end_min = NULL, end_reason = NULL "
            "WHERE id = ?",
            (session["id"],),
        )
        return
    if deadline <= t:
        # 余量撑不到下一分钟的展品名（remaining < lux）
        tight = conn.execute(
            """
            SELECT e.name
              FROM exhibit e
             WHERE e.case_id = ?
               AND (e.limit_lux_min - e.used_total) < ?
            """,
            (case_id, session["lux"]),
        ).fetchall()
        reason = reason_prefix + "触发熄灯：" + "、".join(r["name"] for r in tight)
        _end_session(conn, session, t, reason, auto=True)
        return
    # 按当前在柜展品的现余量整体重算：移入/上调照度会收紧，
    # 移出/下调照度会放松，期限直接采用重算结果
    conn.execute(
        "UPDATE light_session SET end_min = ?, auto_ended = 1 WHERE id = ?",
        (deadline, session["id"]),
    )


# --------------------------------------------------------------- 基础档案

def create_case(conn: sqlite3.Connection, name: str) -> int:
    name = name.strip()
    if not name:
        raise ServiceError("展柜名称不能为空")
    try:
        cur = conn.execute("INSERT INTO display_case(name) VALUES (?)", (name,))
        conn.commit()
    except sqlite3.IntegrityError:
        raise ServiceError("展柜名称已存在")
    return int(cur.lastrowid)


def create_exhibit(conn: sqlite3.Connection, name: str,
                   limit_lux_min: int, case_id: int | None) -> int:
    name = name.strip()
    if not name:
        raise ServiceError("展品名称不能为空")
    if limit_lux_min is None or limit_lux_min <= 0:
        raise ServiceError("累计曝光上限必须是正整数（勒克斯·分钟）")
    if case_id is not None:
        _get_case(conn, case_id)
    t = now(conn)
    try:
        cur = conn.execute(
            "INSERT INTO exhibit(name, limit_lux_min, case_id) VALUES (?, ?, ?)",
            (name, limit_lux_min, case_id),
        )
    except sqlite3.IntegrityError:
        raise ServiceError("展品名称已存在")
    exhibit_id = int(cur.lastrowid)
    if case_id is not None:
        conn.execute(
            "INSERT INTO movement(exhibit_id, case_id, at_min) VALUES (?, ?, ?)",
            (exhibit_id, case_id, t),
        )
        _recalc_lit_case(conn, case_id, "展品入柜")
    conn.commit()
    return exhibit_id


def move_exhibit(conn: sqlite3.Connection, exhibit_id: int,
                 target_case_id: int | None) -> None:
    """把展品移入展柜或移出（target_case_id=None）。移柜不改写历史灯账。"""
    exhibit = _get_exhibit(conn, exhibit_id)
    if target_case_id is not None:
        _get_case(conn, target_case_id)
    if exhibit["case_id"] == target_case_id:
        raise ServiceError("展品已在该位置，无需移动")
    t = now(conn)
    source_case_id = exhibit["case_id"]
    conn.execute(
        "UPDATE exhibit SET case_id = ? WHERE id = ?",
        (target_case_id, exhibit_id),
    )
    conn.execute(
        "INSERT INTO movement(exhibit_id, case_id, at_min) VALUES (?, ?, ?)",
        (exhibit_id, target_case_id, t),
    )
    # 源柜若亮着：已走的不追账，仅按剩余展品重算熄灯时刻
    if source_case_id is not None:
        _recalc_lit_case(conn, source_case_id, "展品移出")
    # 目标柜若亮着：新展品的余量可能更快触顶
    if target_case_id is not None:
        _recalc_lit_case(conn, target_case_id, "展品入柜")
    conn.commit()


# ------------------------------------------------------------- 开关灯/快进

def turn_on(conn: sqlite3.Connection, case_id: int, lux: int) -> None:
    _get_case(conn, case_id)
    if lux is None or lux <= 0:
        raise ServiceError("照度必须是正整数（勒克斯）")
    rnd = _open_inventory_round(conn)
    if rnd is not None and conn.execute(
        "SELECT 1 FROM inventory_case WHERE round_id = ? AND case_id = ?",
        (rnd["id"], case_id),
    ).fetchone() is not None:
        raise ServiceError("该展柜在本轮盘点中，盘点中的柜暂不能开灯")
    if _active_session(conn, case_id) is not None:
        raise ServiceError("该展柜已在亮灯中")
    t = now(conn)
    cur = conn.execute(
        "INSERT INTO light_session(case_id, lux, start_min, auto_ended) "
        "VALUES (?, ?, ?, 0)",
        (case_id, lux, t),
    )
    session = conn.execute(
        "SELECT * FROM light_session WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    deadline = _deadline_for_lit_case(conn, case_id, lux)
    if deadline is None:
        # 空柜：无在柜展品，不会自动熄灯
        pass
    elif deadline <= t:
        # 现柜有展品的余量撑不到下一分钟：立即熄灯，零分钟、零记账
        tight = conn.execute(
            """
            SELECT e.name
              FROM exhibit e
             WHERE e.case_id = ?
               AND (e.limit_lux_min - e.used_total) < ?
            """,
            (case_id, lux),
        ).fetchall()
        reason = "开灯即熄灯：" + "、".join(r["name"] for r in tight)
        _end_session(conn, session, t, reason, auto=True)
    else:
        conn.execute(
            "UPDATE light_session SET end_min = ?, auto_ended = 1 WHERE id = ?",
            (deadline, session["id"]),
        )
    conn.commit()


def turn_off(conn: sqlite3.Connection, case_id: int) -> None:
    session = _active_session(conn, case_id)
    if session is None:
        raise ServiceError("该展柜当前未亮灯")
    t = now(conn)
    _end_session(conn, session, t, "手动关灯", auto=False)
    conn.commit()


def _settle_due_cases(conn: sqlite3.Connection, target_time: int) -> int:
    """快进到期结算：只动已到期的柜，按集合读写，返回结算柜数。"""
    due = conn.execute(
        "SELECT * FROM light_session "
        "WHERE settled = 0 AND auto_ended = 1 AND end_min <= ?",
        (target_time,),
    ).fetchall()
    for session in due:
        end_min = int(session["end_min"])
        # 一次集合查询拿到各展品在本段的实际在柜分钟，原因与记账共用，不逐件读写
        present = _presence_rows(
            conn, session["case_id"], session["start_min"], end_min
        )
        if not present:
            # 到期前展品已全部移走：无账可记，正常熄灯
            _end_session(conn, session, end_min, "展柜已搬空，自动熄灯", auto=True)
            continue
        ids = [r["exhibit_id"] for r in present]
        placeholders = ",".join("?" * len(ids))
        remaining = {
            r["id"]: int(r["limit_lux_min"]) - int(r["used_total"])
            for r in conn.execute(
                f"SELECT id, limit_lux_min, used_total FROM exhibit "
                f"WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        }
        minutes_map = {r["exhibit_id"]: int(r["present_minutes"]) for r in present}
        triggers = [
            eid for eid in ids
            if remaining[eid] - minutes_map[eid] * int(session["lux"]) <= 0
        ]
        if triggers:
            name_ids = triggers
        else:
            # 兜底：取本段后余量最少的在柜展品（整数分钟边界下可能仍有正余量）
            name_ids = [min(
                ids,
                key=lambda eid: remaining[eid]
                - minutes_map[eid] * int(session["lux"]),
            )]
        placeholders2 = ",".join("?" * len(name_ids))
        names = [
            r["name"] for r in conn.execute(
                f"SELECT name FROM exhibit WHERE id IN ({placeholders2})",
                name_ids,
            ).fetchall()
        ]
        reason = "照度上限自动熄灯：" + "、".join(names)
        _end_session(conn, session, end_min, reason, auto=True)
    return len(due)


def advance_clock(conn: sqlite3.Connection, minutes: int) -> int:
    """快进演练时钟：只结算到期柜；跨过熄灯时刻也只记实际亮灯的分钟。"""
    if minutes is None or minutes <= 0:
        raise ServiceError("快进分钟数必须是正整数")
    t = now(conn)
    target = t + minutes
    settled = _settle_due_cases(conn, target)
    _set_clock(conn, target)
    conn.commit()
    return settled


# ----------------------------------------------------------------- 更正

def correct_session(conn: sqlite3.Connection, session_id: int,
                    new_lux: int) -> None:
    """更正已结束亮灯记录：保留原区间，按原在柜时间 × 照度差补记用量。"""
    session = conn.execute(
        "SELECT * FROM light_session WHERE id = ?", (session_id,)
    ).fetchone()
    if session is None:
        raise ServiceError("亮灯记录不存在")
    if session["settled"] == 0:
        raise ServiceError("只能更正已结束的亮灯记录")
    if new_lux is None or new_lux <= 0:
        raise ServiceError("更正照度必须是正整数（勒克斯）")
    old_lux = int(session["lux"])
    if new_lux == old_lux:
        raise ServiceError("新照度与原照度相同，无需更正")
    t = now(conn)
    cur = conn.execute(
        "INSERT INTO correction(session_id, old_lux, new_lux, at_min) "
        "VALUES (?, ?, ?, ?)",
        (session_id, old_lux, new_lux, t),
    )
    correction_id = int(cur.lastrowid)
    # 原账保留，按原在柜时间与照度差整体补记一笔（可为负值）
    conn.execute(
        """
        INSERT INTO usage_record
            (session_id, exhibit_id, present_minutes, lux,
             delta_lux_min, correction_id, at_min)
        SELECT session_id, exhibit_id, present_minutes, :new_lux,
               present_minutes * (:new_lux - :old_lux), :cid, :at
          FROM usage_record
         WHERE session_id = :sid AND correction_id IS NULL
        """,
        {
            "new_lux": new_lux,
            "old_lux": old_lux,
            "cid": correction_id,
            "at": t,
            "sid": session_id,
        },
    )
    conn.execute("UPDATE light_session SET lux = ? WHERE id = ?",
                 (new_lux, session_id))
    # 批量重算受光展品现累计用量
    conn.execute(
        """
        UPDATE exhibit
           SET used_total = (
               SELECT COALESCE(SUM(u.delta_lux_min), 0)
               FROM usage_record u
               WHERE u.exhibit_id = exhibit.id
           )
         WHERE id IN (SELECT exhibit_id FROM usage_record WHERE correction_id = ?)
        """,
        (correction_id,),
    )
    # 重算受光展品“现柜”的熄灯时刻；已熄灯的柜保持关闭
    affected_cases = conn.execute(
        """
        SELECT DISTINCT e.case_id FROM exhibit e
         WHERE e.case_id IS NOT NULL
           AND e.id IN (SELECT exhibit_id FROM usage_record
                        WHERE correction_id = ?)
        """,
        (correction_id,),
    ).fetchall()
    for row in affected_cases:
        _recalc_lit_case(conn, row["case_id"], "照度更正")
    conn.commit()


# ------------------------------------------------------------------ 盘点改位
#
# 规则要点：
# 1. 一个时刻只有一张进行中盘点单，一次只办一轮；
# 2. 盘点开始后，某柜只要有移柜流水（含同一分钟移出又移回），该柜此前提交的
#    清点即失效，必须对该柜重新清点；
# 3. 确认时只要有任何柜未清点或清点已失效，整批拒绝并列出仍需清点的柜，
#    不写入任何改位；
# 4. 确认只读本轮各柜的清点状态，以及与差异有关的展品记录；正常对上的展品
#    不逐件重读明细；
# 5. 展品仅在一柜见到、且系统记在本轮另一柜：按确认时的演练时刻改记柜位，
#    并追加移柜流水，历史灯账不动；
# 6. 全轮未见、在多柜见到、或原柜不在本轮的展品列为待核，保留原柜位。

def _open_inventory_round(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM inventory_round WHERE status = 'open' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """盘点写操作取写锁：失效判定与写入按同一生效顺序串行，避免并发交错。

    旧清点失效的判定依据是开单/提交清点时记下的移柜流水序号；移柜本身也写
    movement，因此“确认”与“移柜”按事务实际提交顺序生效。
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _end_without_writing(conn: sqlite3.Connection) -> None:
    """盘点写操作未落地时回滚并结束事务，避免连接停留在半开事务里。"""
    if conn.in_transaction:
        conn.rollback()


def _movement_seq(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM movement").fetchone()[0])


# 某柜自 seq 之后是否有展品进出：
# - 移入该柜：movement.case_id = 该柜；
# - 移出该柜：该展品上一条移柜流水的目标柜就是该柜。
# 同一分钟先移出再移回会留下两条流水，任一条即足以判定失效。
_CASE_MOVED_SQL = """
SELECT 1 FROM movement m
 WHERE m.id > :seq
   AND (
        m.case_id = :case_id
        OR (SELECT m2.case_id FROM movement m2
             WHERE m2.exhibit_id = m.exhibit_id AND m2.id < m.id
             ORDER BY m2.id DESC LIMIT 1) = :case_id
   )
 LIMIT 1
"""


def _case_count_invalidated(conn: sqlite3.Connection, case_id: int,
                            observed_move_seq: int) -> bool:
    return conn.execute(
        _CASE_MOVED_SQL, {"case_id": case_id, "seq": observed_move_seq}
    ).fetchone() is not None


def _inventory_case_observations(conn: sqlite3.Connection, round_id: int) -> dict[int, list[str]]:
    """本轮各柜实见展品名（供页面展示；确认时不走这里）。"""
    rows = conn.execute(
        """
        SELECT io.case_id, e.name
          FROM inventory_obs io
          JOIN exhibit e ON e.id = io.exhibit_id
         WHERE io.round_id = ?
         ORDER BY e.name
        """,
        (round_id,),
    ).fetchall()
    result: dict[int, list[str]] = {}
    for r in rows:
        result.setdefault(int(r["case_id"]), []).append(r["name"])
    return result


def _inventory_results(conn: sqlite3.Connection, round_id: int) -> tuple[list, list]:
    relocations = conn.execute(
        """
        SELECT r.*, e.name AS exhibit_name,
               c1.name AS from_name, c2.name AS to_name
          FROM inventory_relocation r
          JOIN exhibit e ON e.id = r.exhibit_id
          LEFT JOIN display_case c1 ON c1.id = r.from_case_id
          JOIN display_case c2 ON c2.id = r.to_case_id
         WHERE r.round_id = ?
         ORDER BY r.id
        """,
        (round_id,),
    ).fetchall()
    pending = conn.execute(
        """
        SELECT p.*, e.name AS exhibit_name, c.name AS kept_case_name
          FROM inventory_pending p
          JOIN exhibit e ON e.id = p.exhibit_id
          LEFT JOIN display_case c ON c.id = p.kept_case_id
         WHERE p.round_id = ?
         ORDER BY p.id
        """,
        (round_id,),
    ).fetchall()
    return relocations, pending


def inventory_state(conn: sqlite3.Connection) -> dict | None:
    """进行中盘点单的快照；没有则返回 None。"""
    rnd = _open_inventory_round(conn)
    if rnd is None:
        return None
    round_id = int(rnd["id"])
    observations = _inventory_case_observations(conn, round_id)
    rows = conn.execute(
        """
        SELECT ic.*, c.name AS case_name,
               (SELECT COUNT(*) FROM inventory_obs io
                 WHERE io.round_id = ic.round_id AND io.case_id = ic.case_id)
               AS observed_count
          FROM inventory_case ic
          JOIN display_case c ON c.id = ic.case_id
         WHERE ic.round_id = ?
         ORDER BY ic.id
        """,
        (round_id,),
    ).fetchall()
    case_entries = []
    pending_case_names = []
    for ic in rows:
        invalidated = _case_count_invalidated(
            conn, int(ic["case_id"]), int(ic["observed_move_seq"])
        )
        needs_count = invalidated or not ic["observed"]
        case_entries.append({
            "inv_case": ic,
            "invalidated": invalidated,
            "needs_count": needs_count,
            "observed_names": observations.get(int(ic["case_id"]), []),
            "observed_count": int(ic["observed_count"]),
        })
        if needs_count:
            pending_case_names.append(ic["case_name"])
    return {
        "round": rnd,
        "cases": case_entries,
        "pending_case_names": pending_case_names,
        "case_ids": [int(ic["case_id"]) for ic in rows],
    }


def latest_inventory(conn: sqlite3.Connection) -> dict | None:
    """最近一次已确认盘点单的结果（供页面回看）。"""
    rnd = conn.execute(
        "SELECT * FROM inventory_round WHERE status = 'confirmed' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if rnd is None:
        return None
    relocations, pending = _inventory_results(conn, int(rnd["id"]))
    return {"round": rnd, "relocations": relocations, "pending": pending}


def open_inventory(conn: sqlite3.Connection, case_ids: list[int]) -> int:
    """开一张盘点单：只纳入未亮灯的柜；一次只办一轮。"""
    _begin_immediate(conn)
    try:
        return _open_inventory(conn, case_ids)
    except Exception:
        _end_without_writing(conn)
        raise


def _open_inventory(conn: sqlite3.Connection, case_ids: list[int]) -> int:
    if _open_inventory_round(conn) is not None:
        raise ServiceError("已有进行中的盘点单，请先确认该轮")
    if not case_ids:
        raise ServiceError("请至少选择一个展柜")
    unique_ids: list[int] = []
    for cid in case_ids:
        if cid not in unique_ids:
            unique_ids.append(cid)
    for cid in unique_ids:
        case = _get_case(conn, cid)
        if _active_session(conn, cid) is not None:
            raise ServiceError(
                f"展柜 {case['name']} 正在亮灯；盘点中的柜暂不能开灯，请先熄灯再开单"
            )
    t = now(conn)
    cur = conn.execute(
        "INSERT INTO inventory_round(opened_at_min, status) VALUES (?, 'open')",
        (t,),
    )
    round_id = int(cur.lastrowid)
    seq = _movement_seq(conn)
    conn.executemany(
        "INSERT INTO inventory_case(round_id, case_id, observed_move_seq) "
        "VALUES (?, ?, ?)",
        [(round_id, cid, seq) for cid in unique_ids],
    )
    conn.commit()
    return round_id


def mark_inventory_case(conn: sqlite3.Connection, case_id: int,
                        exhibit_ids: list[int]) -> None:
    """逐柜提交实见展品编号；空列表表示确认空柜。重复提交以最后一次为准。"""
    _begin_immediate(conn)
    try:
        _mark_inventory_case(conn, case_id, exhibit_ids)
    except Exception:
        _end_without_writing(conn)
        raise


def _mark_inventory_case(conn: sqlite3.Connection, case_id: int,
                         exhibit_ids: list[int]) -> None:
    rnd = _open_inventory_round(conn)
    if rnd is None:
        raise ServiceError("当前没有进行中的盘点单")
    inv_case = conn.execute(
        "SELECT * FROM inventory_case WHERE round_id = ? AND case_id = ?",
        (rnd["id"], case_id),
    ).fetchone()
    if inv_case is None:
        raise ServiceError("该展柜不在本轮盘点范围内")
    case = _get_case(conn, case_id)
    if _active_session(conn, case_id) is not None:
        raise ServiceError(f"展柜 {case['name']} 正在亮灯，暂不能提交清点")
    unique_ids: list[int] = []
    for eid in exhibit_ids:
        if eid not in unique_ids:
            unique_ids.append(eid)
    for eid in unique_ids:
        _get_exhibit(conn, eid)
    t = now(conn)
    conn.execute(
        "DELETE FROM inventory_obs WHERE round_id = ? AND case_id = ?",
        (rnd["id"], case_id),
    )
    if unique_ids:
        conn.executemany(
            "INSERT INTO inventory_obs(round_id, case_id, exhibit_id) VALUES (?, ?, ?)",
            [(rnd["id"], case_id, eid) for eid in unique_ids],
        )
    conn.execute(
        "UPDATE inventory_case SET observed = 1, observed_at_min = ?, "
        "observed_move_seq = ? WHERE id = ?",
        (t, _movement_seq(conn), inv_case["id"]),
    )
    conn.commit()


def confirm_inventory(conn: sqlite3.Connection) -> dict:
    """确认改位：有柜未清点/清点失效则整批拒绝；否则只按差异改位并记流水。"""
    _begin_immediate(conn)
    try:
        return _confirm_inventory(conn)
    except Exception:
        _end_without_writing(conn)
        raise


def _confirm_inventory(conn: sqlite3.Connection) -> dict:
    rnd = _open_inventory_round(conn)
    if rnd is None:
        raise ServiceError("当前没有进行中的盘点单")
    round_id = int(rnd["id"])
    inv_cases = conn.execute(
        """
        SELECT ic.*, c.name AS case_name
          FROM inventory_case ic
          JOIN display_case c ON c.id = ic.case_id
         WHERE ic.round_id = ?
         ORDER BY ic.id
        """,
        (round_id,),
    ).fetchall()
    needs_count = [
        ic["case_name"] for ic in inv_cases
        if not ic["observed"]
        or _case_count_invalidated(conn, int(ic["case_id"]),
                                   int(ic["observed_move_seq"]))
    ]
    if needs_count:
        # 整批拒绝：此时尚未写入任何改位记录
        raise ServiceError(
            "以下展柜还需清点：" + "、".join(needs_count)
            + "；本次改位全部未执行"
        )
    case_ids = [int(ic["case_id"]) for ic in inv_cases]

    # ---- 差异核定（只读本轮清点状态与差异展品，正常对上的不取明细） ----
    multi_ids = [
        int(r["exhibit_id"]) for r in conn.execute(
            """
            SELECT exhibit_id FROM inventory_obs
             WHERE round_id = ?
             GROUP BY exhibit_id
            HAVING COUNT(DISTINCT case_id) > 1
            """,
            (round_id,),
        ).fetchall()
    ]
    multi_placeholders = ",".join("?" * len(multi_ids)) if multi_ids else "NULL"
    multi_rows = conn.execute(
        f"""
        SELECT io.exhibit_id, io.case_id, e.name AS exhibit_name,
               c.name AS case_name
          FROM inventory_obs io
          JOIN exhibit e ON e.id = io.exhibit_id
          JOIN display_case c ON c.id = io.case_id
         WHERE io.round_id = ? AND io.exhibit_id IN ({multi_placeholders})
         ORDER BY io.exhibit_id, io.case_id
        """,
        [round_id, *multi_ids],
    ).fetchall() if multi_ids else []

    # 只在一柜见到、但系统柜位不同的展品：确属差异才读取。
    # 先在参数化查询里取出差异候选，再以 NULL 占位符处理“无多柜展品”的情况。
    mismatch_rows = conn.execute(
        """
        SELECT io.exhibit_id, io.case_id AS seen_case_id,
               e.name AS exhibit_name, e.case_id AS system_case_id,
               c1.name AS seen_case_name, c2.name AS system_case_name
          FROM inventory_obs io
          JOIN exhibit e ON e.id = io.exhibit_id
          JOIN display_case c1 ON c1.id = io.case_id
          LEFT JOIN display_case c2 ON c2.id = e.case_id
         WHERE io.round_id = ?
           AND e.case_id IS NOT io.case_id
         ORDER BY io.exhibit_id
        """,
        (round_id,),
    ).fetchall()
    mismatch_rows = [
        r for r in mismatch_rows if int(r["exhibit_id"]) not in set(multi_ids)
    ]
    # 本轮柜中系统记有、但全轮未见：待核（保留原柜位）
    unseen_rows = conn.execute(
        """
        SELECT e.id AS exhibit_id, e.name AS exhibit_name,
               e.case_id AS system_case_id, c.name AS system_case_name
          FROM exhibit e
          LEFT JOIN display_case c ON c.id = e.case_id
         WHERE e.case_id IN ({})
           AND NOT EXISTS (
               SELECT 1 FROM inventory_obs io
                WHERE io.round_id = ? AND io.exhibit_id = e.id
           )
         ORDER BY e.id
        """.format(",".join("?" * len(case_ids))),
        [*case_ids, round_id],
    ).fetchall()
    total_seen = int(conn.execute(
        "SELECT COUNT(DISTINCT exhibit_id) FROM inventory_obs WHERE round_id = ?",
        (round_id,),
    ).fetchone()[0])
    # 对上 = 全轮只在系统原柜见到（既非多柜见到，也非差异）
    matched_count = total_seen - len(multi_ids) - len(mismatch_rows)

    t = now(conn)
    relocated = []
    pending = []
    # 待核：多柜见到
    multi_found: dict[int, list[str]] = {}
    for r in multi_rows:
        multi_found.setdefault(int(r["exhibit_id"]), []).append(r["case_name"])
    for eid, names in multi_found.items():
        system_case = conn.execute(
            "SELECT case_id FROM exhibit WHERE id = ?", (eid,)
        ).fetchone()[0]
        pending.append({
            "exhibit_id": eid,
            "reason": "multi_case",
            "kept_case_id": system_case,
            "detail": "在 " + "、".join(names) + " 均见到",
        })
    # 差异：仅一柜见到
    for r in mismatch_rows:
        system_case_id = r["system_case_id"]
        if system_case_id is not None and int(system_case_id) in case_ids:
            relocated.append({
                "exhibit_id": int(r["exhibit_id"]),
                "from_case_id": int(system_case_id),
                "to_case_id": int(r["seen_case_id"]),
            })
        else:
            pending.append({
                "exhibit_id": int(r["exhibit_id"]),
                "reason": "origin_outside",
                "kept_case_id": system_case_id,
                "detail": "实见于 " + r["seen_case_name"]
                          + "，原柜为 " + (r["system_case_name"] or "柜外"),
            })
    # 待核：全轮未见（仅限系统记在本轮柜的展品）
    for r in unseen_rows:
        pending.append({
            "exhibit_id": int(r["exhibit_id"]),
            "reason": "unseen",
            "kept_case_id": r["system_case_id"],
            "detail": "全轮未见，原柜为 " + (r["system_case_name"] or "柜外"),
        })

    if relocated:
        # 按确认时的演练时刻改记柜位并写入移柜流水；历史灯账不动
        conn.executemany(
            "UPDATE exhibit SET case_id = ? WHERE id = ?",
            [(r["to_case_id"], r["exhibit_id"]) for r in relocated],
        )
        conn.executemany(
            "INSERT INTO movement(exhibit_id, case_id, at_min) VALUES (?, ?, ?)",
            [(r["exhibit_id"], r["to_case_id"], t) for r in relocated],
        )
        conn.executemany(
            "INSERT INTO inventory_relocation"
            "(round_id, exhibit_id, from_case_id, to_case_id, at_min) "
            "VALUES (?, ?, ?, ?, ?)",
            [(round_id, r["exhibit_id"], r["from_case_id"],
              r["to_case_id"], t) for r in relocated],
        )
    if pending:
        conn.executemany(
            "INSERT INTO inventory_pending"
            "(round_id, exhibit_id, reason, kept_case_id, detail) "
            "VALUES (?, ?, ?, ?, ?)",
            [(round_id, p["exhibit_id"], p["reason"],
              p["kept_case_id"], p["detail"]) for p in pending],
        )
    conn.execute(
        "UPDATE inventory_round SET status = 'confirmed', confirmed_at_min = ?, "
        "matched_count = ?, relocated_count = ?, pending_count = ? WHERE id = ?",
        (t, matched_count, len(relocated), len(pending), round_id),
    )
    conn.commit()
    return {
        "matched_count": matched_count,
        "relocated_count": len(relocated),
        "pending_count": len(pending),
    }


# ----------------------------------------------------------------- 看板数据

def dashboard(conn: sqlite3.Connection) -> dict:
    t = now(conn)
    cases = conn.execute(
        """
        SELECT c.*,
               s.id AS session_id, s.lux, s.start_min,
               s.end_min AS auto_end_min,
               (SELECT COUNT(*) FROM exhibit e WHERE e.case_id = c.id) AS exhibit_count
          FROM display_case c
          LEFT JOIN light_session s
            ON s.case_id = c.id AND s.settled = 0
         ORDER BY c.id
        """
    ).fetchall()
    exhibits = conn.execute(
        """
        SELECT e.*, c.name AS case_name,
               COALESCE((SELECT SUM(delta_lux_min) FROM usage_record u
                         WHERE u.exhibit_id = e.id), 0) AS used
          FROM exhibit e
          LEFT JOIN display_case c ON c.id = e.case_id
         ORDER BY e.id
        """
    ).fetchall()
    sessions = conn.execute(
        """
        SELECT s.*, c.name AS case_name
          FROM light_session s
          JOIN display_case c ON c.id = s.case_id
         ORDER BY s.id DESC
         LIMIT 20
        """
    ).fetchall()
    return {
        "now": t,
        "cases": cases,
        "exhibits": exhibits,
        "sessions": sessions,
        "inventory": inventory_state(conn),
        "last_inventory": latest_inventory(conn),
    }


def session_usages(conn: sqlite3.Connection, session_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT u.*, e.name AS exhibit_name,
               CASE WHEN u.correction_id IS NULL THEN '原始记账' ELSE '更正补差' END AS kind
          FROM usage_record u
          JOIN exhibit e ON e.id = u.exhibit_id
         WHERE u.session_id = ?
         ORDER BY u.id
        """,
        (session_id,),
    ).fetchall()
