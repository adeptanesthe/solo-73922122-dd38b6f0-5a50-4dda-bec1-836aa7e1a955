"""领域服务：封单、留单、摆动定价、四舍五入分单、确认。

线程/事务约定：每个业务操作独立取连接、独立事务；确认（出单）在单事务内
完成，任何一步异常整体回滚，已生效的确认单不会丢，未生效的单据可重办。
"""
from __future__ import annotations

import datetime as _dt
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Optional

from . import db


# ----------------------------------------------------------------------
# 异常
# ----------------------------------------------------------------------
class ServiceError(Exception):
    """所有可预期的业务校验错误。"""


class Rejected(ServiceError):
    """同号改内容：退回。"""


# ----------------------------------------------------------------------
# 数值与展示
# ----------------------------------------------------------------------
def parse_price(text: str, field: str) -> int:
    """把页面输入的元/份净值解析为 micro 整数（1 micro = 0.01 分 = 1e-4 元）。

    用 Decimal 精确解析，只接受精确到 0.01 分的正数（小数位最多 4 位），
    超出精度或非正数一律拒绝；不接受科学计数法等非定点写法。
    """
    s = str(text).strip()
    if not s or any(ch in s for ch in "eE"):
        raise ServiceError(f"{field}必须是定点数字")
    try:
        value = Decimal(s)
    except (InvalidOperation, ValueError):
        raise ServiceError(f"{field}必须是数字")
    if not value.is_finite() or value <= 0:
        raise ServiceError(f"{field}必须为正数")
    if "." in s:
        decimals = len(s.split(".", 1)[1])
        if decimals > 4:
            raise ServiceError(f"{field}只能精确到 0.01 分（最多 4 位小数）")
    micros = int(value * 10000)
    if micros <= 0:
        raise ServiceError(f"{field}必须为正数")
    return micros


def parse_positive_int(text: str, field: str) -> int:
    try:
        s = str(text).strip()
        if not s or not s.isdigit():
            raise ValueError
        n = int(s)
    except (TypeError, ValueError):
        raise ServiceError(f"{field}必须是正整数")
    if n <= 0:
        raise ServiceError(f"{field}必须是正整数")
    return n


def parse_order_no(text: str) -> str:
    """柜台只接受数字单号，保留前导零但统一为字符串比较。"""
    s = str(text).strip()
    if not s or not s.isdigit():
        raise ServiceError("单号必须是数字")
    return s


def price_text(micros: Optional[int]) -> str:
    """micro -> 元，保留 4 位小数（精确到 0.01 分）。"""
    if micros is None:
        return "—"
    return f"{micros / 10000:.4f}"


def money_text(cents: Optional[int]) -> str:
    """分 -> 元，保留 2 位小数。"""
    if cents is None:
        return "—"
    return f"{cents / 100:.2f}"


def half_up_div(total_micros: int) -> int:
    """总款（micro，1e-4 元）四舍五入到分（1e-2 元），正整数半进位。"""
    return (total_micros + 50) // 100


# ----------------------------------------------------------------------
# 时间
# ----------------------------------------------------------------------
def _now() -> str:
    return _dt.datetime.now().replace(microsecond=0).isoformat()


def _next_day(day_date: str) -> str:
    d = _dt.date.fromisoformat(day_date)
    return (d + _dt.timedelta(days=1)).isoformat()


# ----------------------------------------------------------------------
# 工作日
# ----------------------------------------------------------------------
def list_days(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM days ORDER BY day_date DESC"))


def get_day(conn: sqlite3.Connection, day_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM days WHERE day_id = ?", (day_id,)).fetchone()
    if row is None:
        raise ServiceError("工作日不存在")
    return row


def get_open_day(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM days WHERE status = 'open' ORDER BY day_date LIMIT 1"
    ).fetchone()


def ensure_first_day(conn: sqlite3.Connection, day_date: Optional[str] = None) -> sqlite3.Row:
    """取当前开放日；没有任何工作日时按 day_date（默认今天）建一个。"""
    row = get_open_day(conn)
    if row is not None:
        return row
    day_date = day_date or _dt.date.today().isoformat()
    cur = conn.execute(
        "INSERT INTO days(day_date, status, created_at) VALUES (?, 'open', ?)",
        (day_date, _now()))
    conn.commit()
    return get_day(conn, cur.lastrowid)


def close_day(conn: sqlite3.Connection, day_id: int) -> None:
    """封单：open -> closed，并自动创建次日开放日承接新申请。"""
    with conn:
        day = get_day(conn, day_id)
        if day["status"] != "open":
            raise ServiceError(f"该日状态为{_status_cn(day['status'])}，不能封单")
        conn.execute("UPDATE days SET status='closed' WHERE day_id=?", (day_id,))
        nxt = _next_day(day["day_date"])
        conn.execute(
            "INSERT OR IGNORE INTO days(day_date, status, created_at) "
            "VALUES (?, 'open', ?)", (nxt, _now()))


def save_pricing(conn: sqlite3.Connection, day_id: int,
                 base_nav: int, adjustment: int, threshold: int) -> None:
    """财务录入基础净值/每份调价额/门槛；仅封单日可录，定价须为正。"""
    with conn:
        day = get_day(conn, day_id)
        if day["status"] == "open":
            raise ServiceError("尚未封单，不能录入定价参数")
        if day["status"] == "confirmed":
            raise ServiceError("当日已出单，定价参数不可更改")
        if adjustment < 0:
            raise ServiceError("每份调价额不能为负")
        if base_nav - adjustment <= 0:
            raise ServiceError("下调后净值必须为正（基础净值须大于调价额）")
        conn.execute(
            "UPDATE days SET base_nav=?, adjustment=?, threshold=? WHERE day_id=?",
            (base_nav, adjustment, threshold, day_id))


def _status_cn(status: str) -> str:
    return {"open": "开放中", "closed": "已封单", "confirmed": "已出单"}[status]


# ----------------------------------------------------------------------
# 留单
# ----------------------------------------------------------------------
def submit_order(conn: sqlite3.Connection, order_no: str, kind: str,
                 shares_text: str) -> tuple[sqlite3.Row, str]:
    """柜台录入。返回 (order_row, note)；同号同内容幂等，同号改内容退回。"""
    order_no = parse_order_no(order_no)
    if kind not in ("sub", "red"):
        raise ServiceError("类型只能是申购或赎回")
    shares = parse_positive_int(shares_text, "份额")

    with conn:
        day = ensure_first_day(conn)
        existing = conn.execute(
            "SELECT o.*, d.day_date FROM orders o JOIN days d ON d.day_id=o.day_id "
            "WHERE o.order_no=?", (order_no,)).fetchone()
        if existing is not None:
            if existing["kind"] == kind and existing["shares"] == shares:
                return existing, f"单号 {order_no} 已于 {existing['day_date']} 受理，重复报送不重复入账"
            raise Rejected(
                f"单号 {order_no} 已在 {existing['day_date']} 存在"
                f"（{_kind_cn(existing['kind'])} {existing['shares']} 份），内容不一致，退回")
        cur = conn.execute(
            "INSERT INTO orders(order_no, day_id, kind, shares, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (order_no, day["day_id"], kind, shares, _now()))
        row = conn.execute(
            "SELECT o.*, d.day_date FROM orders o JOIN days d ON d.day_id=o.day_id "
            "WHERE o.order_id=?", (cur.lastrowid,)).fetchone()
        return row, f"已受理，归属开放日 {day['day_date']}"


def list_orders(conn: sqlite3.Connection, day_id: Optional[int] = None) -> list[sqlite3.Row]:
    if day_id is None:
        return list(conn.execute(
            "SELECT o.*, d.day_date FROM orders o JOIN days d ON d.day_id=o.day_id "
            "ORDER BY o.order_id"))
    return list(conn.execute(
        "SELECT o.*, d.day_date FROM orders o JOIN days d ON d.day_id=o.day_id "
        "WHERE o.day_id=? ORDER BY o.order_id", (day_id,)))


# ----------------------------------------------------------------------
# 出单（确认）
# ----------------------------------------------------------------------
def _allocate(items: list[sqlite3.Row], final_nav: int) -> list[dict]:
    """一类单据（申购或赎回）按总款四舍五入到分，逐单先舍尾、余分按
    尾数从大到小补，同尾数按单号升序。items 已按单号升序取数。
    """
    results = []
    total_micros = 0
    for o in items:
        raw = o["shares"] * final_nav
        total_micros += raw
        results.append({
            "order_id": o["order_id"],
            "order_no": o["order_no"],
            "kind": o["kind"],
            "shares": o["shares"],
            "raw_micros": raw,
            "floor_cents": raw // 100,
            "remainder": raw % 100,
        })
    total_cents = half_up_div(total_micros)
    leftover = total_cents - sum(r["floor_cents"] for r in results)
    if leftover < 0:
        raise ServiceError("分单内部错误：舍尾总额超过四舍五入总额")
    # 尾数大者先补；同尾数单号升序（results 本身单号升序，稳定排序即可）
    ranked = sorted(results, key=lambda r: (-r["remainder"], int(r["order_no"])))
    for r in ranked[:leftover]:
        r["extra"] = 1
    for r in results:
        r.setdefault("extra", 0)
        r["amount_cents"] = r["floor_cents"] + r["extra"]
    if sum(r["amount_cents"] for r in results) != total_cents:
        raise ServiceError("分单内部错误：分配合计与四舍五入总额不一致")
    return results


def confirm_day(conn: sqlite3.Connection, day_id: int,
                crash_hook=None) -> dict:
    """封单日出单。单事务：未生效的确认单整体回滚，重办幂等。

    crash_hook: 测试钩子，在确认单写入后、提交前调用；抛异常即模拟出单中断。
    """
    with conn:
        day = get_day(conn, day_id)
        if day["status"] == "open":
            raise ServiceError("尚未封单，不能出单")
        if day["status"] == "confirmed":
            return {"day_id": day_id, "replayed": True,
                    "message": "当日已出单，确认单照旧，未重复入账"}
        if day["base_nav"] is None or day["adjustment"] is None or day["threshold"] is None:
            raise ServiceError("财务尚未录齐基础净值、调价额和门槛")

        orders = list(conn.execute(
            "SELECT * FROM orders WHERE day_id=? ORDER BY CAST(order_no AS INTEGER)",
            (day_id,)).fetchall())
        sub_shares = sum(o["shares"] for o in orders if o["kind"] == "sub")
        red_shares = sum(o["shares"] for o in orders if o["kind"] == "red")
        net_sub = sub_shares - red_shares

        if net_sub >= day["threshold"]:
            final_nav, direction = day["base_nav"] + day["adjustment"], "up"
        elif -net_sub >= day["threshold"]:
            final_nav, direction = day["base_nav"] - day["adjustment"], "down"
        else:
            final_nav, direction = day["base_nav"], None
        if final_nav <= 0:
            raise ServiceError("出单净值非正，拒绝出单")

        allocations = []
        for kind in ("sub", "red"):
            kind_items = [o for o in orders if o["kind"] == kind]
            if kind_items:
                allocations.extend(_allocate(kind_items, final_nav))

        now = _now()
        for r in allocations:
            conn.execute(
                "INSERT INTO confirmations"
                "(order_id, day_id, final_nav, amount_cents, raw_micros, confirmed_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (r["order_id"], day_id, final_nav, r["amount_cents"],
                 r["raw_micros"], now))
        conn.execute(
            "UPDATE days SET status='confirmed', final_nav=?, swing_direction=?, "
            "net_sub_shares=? WHERE day_id=?",
            (final_nav, direction, net_sub, day_id))

        if crash_hook is not None:
            crash_hook(day_id, allocations)

    return {
        "day_id": day_id,
        "replayed": False,
        "final_nav": final_nav,
        "direction": direction,
        "net_sub": net_sub,
        "allocations": allocations,
    }


def list_confirmations(conn: sqlite3.Connection, day_id: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT c.*, o.order_no, o.kind, o.shares "
        "FROM confirmations c JOIN orders o ON o.order_id=c.order_id "
        "WHERE c.day_id=? ORDER BY CAST(o.order_no AS INTEGER)", (day_id,)))


# ----------------------------------------------------------------------
# 汇总（页面用）
# ----------------------------------------------------------------------
def day_summary(conn: sqlite3.Connection, day: sqlite3.Row) -> dict:
    orders = list_orders(conn, day["day_id"])
    sub = sum(o["shares"] for o in orders if o["kind"] == "sub")
    red = sum(o["shares"] for o in orders if o["kind"] == "red")
    return {
        "sub_shares": sub,
        "red_shares": red,
        "net_sub": sub - red,
        "order_count": len(orders),
        "orders": [dict(o) for o in orders],
    }


def _kind_cn(kind: str) -> str:
    return "申购" if kind == "sub" else "赎回"


# ----------------------------------------------------------------------
# 合成单据
# ----------------------------------------------------------------------
SYNTHETIC = [
    # day_date, 单号, 类型, 份额
    ("2026-12-01", "1001", "sub", 100),
    ("2026-12-01", "1002", "sub", 120),
    ("2026-12-01", "1003", "sub", 80),
    ("2026-12-01", "1004", "sub", 55),
    ("2026-12-01", "2001", "red", 60),
    ("2026-12-01", "2002", "red", 40),
]


def seed_if_empty(conn: sqlite3.Connection) -> bool:
    """空库时写入内置合成单据与对应开放日；已有数据则不动。"""
    existing = conn.execute("SELECT COUNT(*) AS n FROM days").fetchone()["n"]
    if existing:
        return False
    with conn:
        for day_date, *_ in SYNTHETIC:
            conn.execute(
                "INSERT OR IGNORE INTO days(day_date, status, created_at) "
                "VALUES (?, 'open', ?)", (day_date, _now()))
        for day_date, order_no, kind, shares in SYNTHETIC:
            day_id = conn.execute(
                "SELECT day_id FROM days WHERE day_date=?", (day_date,)
            ).fetchone()["day_id"]
            conn.execute(
                "INSERT INTO orders(order_no, day_id, kind, shares, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (order_no, day_id, kind, shares, _now()))
    return True
