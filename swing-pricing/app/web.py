"""Flask 路由与页面。同一套 service 同时供 HTML 表单和 JSON API 调用，
自动化演练直接打 /api/* 即可。
"""
from __future__ import annotations

import os

from flask import (Flask, abort, flash, jsonify, redirect, render_template,
                   request, url_for)

from . import db as dbmod
from . import service


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SWING_SECRET", "drill-secret-key")
    app.config["DB_PATH"] = db_path or dbmod.DEFAULT_DB_PATH

    def get_db():
        conn = dbmod.connect(app.config["DB_PATH"])
        dbmod.init_db(conn)
        service.seed_if_empty(conn)
        return conn

    app.jinja_env.filters["price"] = service.price_text
    app.jinja_env.filters["money"] = service.money_text
    app.jinja_env.filters["kind_cn"] = service._kind_cn
    app.jinja_env.filters["status_cn"] = service._status_cn

    # ---------------- 页面 ----------------
    @app.get("/")
    def index():
        conn = get_db()
        try:
            days = [dict(d) for d in service.list_days(conn)]
            open_day = service.get_open_day(conn)
            enriched = []
            for d in days:
                # 列表页只需计数/份额汇总：走 SQL 聚合，不逐笔加载。
                d["summary"] = service.day_aggregates(conn, d["day_id"])
                enriched.append(d)
            return render_template("index.html", days=enriched, open_day=open_day)
        finally:
            conn.close()

    @app.get("/days/<int:day_id>")
    def day_detail(day_id: int):
        conn = get_db()
        try:
            day = service.get_day(conn, day_id)
            summary = service.day_summary(conn, day)
            confirms = service.list_confirmations(conn, day_id)
            open_day = service.get_open_day(conn)
            return render_template("day.html", day=day, summary=summary,
                                   confirms=confirms, open_day=open_day)
        finally:
            conn.close()

    @app.get("/days/<int:day_id>/result")
    def day_result(day_id: int):
        """出单结果页：先展示出单结果与统一净值（仅聚合数据，内存有界），
        财务再从这里点开原日详情核对逐笔款。"""
        conn = get_db()
        try:
            day = service.get_day(conn, day_id)
            if day["status"] != "confirmed":
                flash("该日尚未出单，请先在工作日详情完成出单", "error")
                return redirect(url_for("day_detail", day_id=day_id))
            stats = service.result_view(conn, day)
            return render_template("confirm_result.html", day=day, stats=stats)
        finally:
            conn.close()

    @app.post("/orders")
    def create_order():
        conn = get_db()
        try:
            try:
                _, note = service.submit_order(
                    conn, request.form.get("order_no", ""),
                    request.form.get("kind", ""),
                    request.form.get("shares", ""))
                flash(note, "ok")
            except service.Rejected as e:
                flash(str(e), "error")
            except service.ServiceError as e:
                flash(str(e), "error")
            return redirect(url_for("index"))
        finally:
            conn.close()

    @app.post("/days/<int:day_id>/close")
    def close_day(day_id: int):
        conn = get_db()
        try:
            try:
                service.close_day(conn, day_id)
                flash("已封单，新申请自动归次日", "ok")
            except service.ServiceError as e:
                flash(str(e), "error")
            return redirect(url_for("day_detail", day_id=day_id))
        finally:
            conn.close()

    @app.post("/days/<int:day_id>/pricing")
    def save_pricing(day_id: int):
        conn = get_db()
        try:
            try:
                base = service.parse_price(request.form.get("base_nav", ""), "基础净值")
                adj = service.parse_price(request.form.get("adjustment", ""), "每份调价额")
                # 调价额允许 0：parse_price 只收正数，0 单独放行
                adj_raw = request.form.get("adjustment", "").strip()
                if adj_raw in ("0", "0.0", "0.00", "0.000", "0.0000"):
                    adj = 0
                threshold = service.parse_positive_int(
                    request.form.get("threshold", ""), "净份额门槛")
                service.save_pricing(conn, day_id, base, adj, threshold)
                flash("定价参数已保存", "ok")
            except service.ServiceError as e:
                flash(str(e), "error")
            return redirect(url_for("day_detail", day_id=day_id))
        finally:
            conn.close()

    @app.post("/days/<int:day_id>/confirm")
    def confirm_day(day_id: int):
        conn = get_db()
        try:
            try:
                # 在线出单走内存有界的流式引擎；成功（含已出单重办）后
                # PRG 到独立的出单结果页，先看结果与统一净值。
                result = service.issue_day(conn, day_id)
                if result.get("replayed"):
                    flash(result.get("message", "当日已出单，确认单照旧"), "ok")
                else:
                    direction = {"up": "上调", "down": "下调"}.get(
                        result["direction"], "未达门槛，不调价")
                    flash(f"出单完成：统一净值 {service.price_text(result['final_nav'])} 元/份"
                          f"（{direction}），确认款与已出单状态已一起生效", "ok")
            except service.ServiceError as e:
                flash(str(e), "error")
                return redirect(url_for("day_detail", day_id=day_id))
            return redirect(url_for("day_result", day_id=day_id))
        finally:
            conn.close()

    # ---------------- JSON API（演练/自动化） ----------------
    @app.post("/api/orders")
    def api_create_order():
        data = request.get_json(silent=True) or request.form
        conn = get_db()
        try:
            try:
                row, note = service.submit_order(
                    conn, data.get("order_no", ""), data.get("kind", ""),
                    data.get("shares", ""))
                return jsonify({"ok": True, "note": note,
                                "order": dict(row)})
            except service.ServiceError as e:
                return jsonify({"ok": False, "error": str(e),
                                "rejected": isinstance(e, service.Rejected)}), 409
        finally:
            conn.close()

    @app.get("/api/days")
    def api_days():
        conn = get_db()
        try:
            out = []
            for d in service.list_days(conn):
                item = dict(d)
                item["summary"] = service.day_summary(conn, d)
                out.append(item)
            return jsonify(out)
        finally:
            conn.close()

    @app.get("/api/days/<int:day_id>")
    def api_day(day_id: int):
        conn = get_db()
        try:
            d = service.get_day(conn, day_id)
            item = dict(d)
            item["summary"] = service.day_summary(conn, d)
            item["confirmations"] = [dict(c) for c in
                                      service.list_confirmations(conn, day_id)]
            return jsonify(item)
        finally:
            conn.close()

    @app.post("/api/days/<int:day_id>/close")
    def api_close(day_id: int):
        conn = get_db()
        try:
            service.close_day(conn, day_id)
            return jsonify({"ok": True})
        except service.ServiceError as e:
            return jsonify({"ok": False, "error": str(e)}), 409
        finally:
            conn.close()

    @app.post("/api/days/<int:day_id>/pricing")
    def api_pricing(day_id: int):
        data = request.get_json(silent=True) or request.form
        conn = get_db()
        try:
            try:
                base = service.parse_price(data.get("base_nav", ""), "基础净值")
                adj_raw = str(data.get("adjustment", "")).strip()
                adj = 0 if adj_raw in ("0", "0.0", "0.00", "0.000", "0.0000") \
                    else service.parse_price(adj_raw, "每份调价额")
                threshold = service.parse_positive_int(
                    data.get("threshold", ""), "净份额门槛")
                service.save_pricing(conn, day_id, base, adj, threshold)
                return jsonify({"ok": True})
            except service.ServiceError as e:
                return jsonify({"ok": False, "error": str(e)}), 409
        finally:
            conn.close()

    @app.post("/api/days/<int:day_id>/confirm")
    def api_confirm(day_id: int):
        conn = get_db()
        try:
            try:
                # 在线出单走流式磁盘引擎，响应为紧凑结果（含分类汇总）；
                # 逐笔确认款仍由 GET /api/days/<id> 的 confirmations 提供，
                # 字段格式与旧版一致。
                result = service.issue_day(conn, day_id)
                return jsonify({"ok": True, **result})
            except service.ServiceError as e:
                return jsonify({"ok": False, "error": str(e)}), 409
        finally:
            conn.close()

    @app.errorhandler(404)
    def not_found(_e):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "not found"}), 404
        abort(404)

    return app
