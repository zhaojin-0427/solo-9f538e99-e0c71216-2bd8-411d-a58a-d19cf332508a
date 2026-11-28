"""Flask 路由：展灯管理页。"""
from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import services
from .db import get_db

bp = Blueprint("main", __name__)


def _int(form, field, label):
    raw = form.get(field, "").strip()
    if raw == "":
        raise services.ServiceError(f"请填写{label}")
    try:
        return int(raw)
    except ValueError:
        raise services.ServiceError(f"{label}必须是整数")


def _optional_int(form, field):
    raw = form.get(field, "").strip()
    if raw == "":
        return None
    return int(raw)


@bp.route("/")
def index():
    conn = get_db()
    data = services.dashboard(conn)
    detail_id = request.args.get("session", type=int)
    detail = None
    if detail_id is not None:
        detail = {
            "session": conn.execute(
                "SELECT s.*, c.name AS case_name FROM light_session s "
                "JOIN display_case c ON c.id = s.case_id WHERE s.id = ?",
                (detail_id,),
            ).fetchone(),
            "usages": services.session_usages(conn, detail_id),
            "corrections": conn.execute(
                "SELECT * FROM correction WHERE session_id = ? ORDER BY id",
                (detail_id,),
            ).fetchall(),
        }
    return render_template("index.html", **data, detail=detail)


@bp.route("/cases", methods=["POST"])
def create_case():
    try:
        services.create_case(get_db(), request.form.get("name", ""))
        flash("展柜已创建", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/exhibits", methods=["POST"])
def create_exhibit():
    try:
        limit = _int(request.form, "limit_lux_min", "累计曝光上限")
        case_id = _optional_int(request.form, "case_id")
        services.create_exhibit(
            get_db(), request.form.get("name", ""), limit, case_id
        )
        flash("展品已登记", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/exhibits/<int:exhibit_id>/move", methods=["POST"])
def move(exhibit_id):
    try:
        target = _optional_int(request.form, "case_id")
        services.move_exhibit(get_db(), exhibit_id, target)
        flash("移柜完成，历史灯账不变", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/cases/<int:case_id>/on", methods=["POST"])
def turn_on(case_id):
    try:
        lux = _int(request.form, "lux", "照度")
        services.turn_on(get_db(), case_id, lux)
        flash("已开灯", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/cases/<int:case_id>/off", methods=["POST"])
def turn_off(case_id):
    try:
        services.turn_off(get_db(), case_id)
        flash("已手动关灯", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/clock/advance", methods=["POST"])
def advance():
    try:
        minutes = _int(request.form, "minutes", "快进分钟数")
        settled = services.advance_clock(get_db(), minutes)
        flash(f"时钟快进 {minutes} 分钟，到期熄灯 {settled} 个柜", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/sessions/<int:session_id>/correct", methods=["POST"])
def correct(session_id):
    try:
        new_lux = _int(request.form, "new_lux", "更正照度")
        services.correct_session(get_db(), session_id, new_lux)
        flash("已按原在柜时间补记照度差，并重算现柜熄灯时刻", "ok")
    except (services.ServiceError, ValueError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index", session=session_id))


# ---------------------------------------------------------------- 盘点改位

@bp.route("/inventory/open", methods=["POST"])
def inventory_open():
    try:
        case_ids = [
            int(raw) for raw in request.form.getlist("case_ids")
            if raw.strip().isdigit()
        ]
        services.open_inventory(get_db(), case_ids)
        flash("盘点单已开：请逐柜提交实见展品编号（空柜也要确认）", "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/inventory/cases/<int:case_id>", methods=["POST"])
def inventory_mark(case_id):
    try:
        raw = request.form.get("exhibit_ids", "").replace("，", ",")
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        try:
            ids = [int(p) for p in parts]
        except ValueError:
            raise services.ServiceError("实见展品编号必须是整数编号，用逗号分隔")
        services.mark_inventory_case(get_db(), case_id, ids)
        flash("该柜清点已提交" + ("（空柜）" if not ids else ""), "ok")
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))


@bp.route("/inventory/confirm", methods=["POST"])
def inventory_confirm():
    try:
        result = services.confirm_inventory(get_db())
        flash(
            f"盘点已确认：对上 {result['matched_count']} 件，改位 "
            f"{result['relocated_count']} 件，待核 {result['pending_count']} 件",
            "ok",
        )
    except services.ServiceError as exc:
        flash(str(exc), "err")
    return redirect(url_for("main.index"))
