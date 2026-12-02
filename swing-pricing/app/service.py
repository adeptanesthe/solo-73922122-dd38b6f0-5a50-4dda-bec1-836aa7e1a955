"""领域服务：封单、留单、摆动定价、四舍五入分单、确认。

线程/事务约定：每个业务操作独立取连接、独立事务；确认（出单）在单事务内
完成，任何一步异常整体回滚，已生效的确认单不会丢，未生效的单据可重办。

内存约定（见 REPORT.md）：出单主路径 ``issue_day`` 流式读取当日单据
（``fetchmany`` 分批），逐笔算款后把分单所需记录写入 SQLite TEMP 表
（``PRAGMA temp_store=FILE``，落在本地临时盘）；申购/赎回各自的余分补发
排名与确认单写入都由 SQL 集合操作完成，Python 侧不保留全量单据/分配列表，
故算款→写确认单→结果汇总的额外工作内存与当日笔数无关。
``confirm_day`` 是保留旧返回格式（含 ``allocations`` 全量明细）的兼容入口，
供既有测试与脚本直接调用；网页/API 在线路径使用紧凑的 ``issue_day``。
"""
from __future__ import annotations

import datetime as _dt
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Optional

from . import db

# 流式扫描/批量写入的批大小：Python 侧任一时刻只持有一个批次。
STREAM_BATCH = 2000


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
    尾数从大到小补；同尾数按单号数值升序；单号数值也相同（如 "7" 与
    "0007"）按受理先后（order_id 升序）。

    这是**纯 Python 参考实现/校验预言机**，供小数据量测试与核对脚本使用；
    线上出单主路径 ``_confirm_core`` 用 TEMP 表 + SQL 完成同一算法，
    不把全量单据读进进程内存。items 需含 order_id/order_no/shares。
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
    if leftover > len(results):
        raise ServiceError("分单内部错误：余分数超过本类笔数")
    # 尾数大者先补；同尾数单号数值升序；数值相同按受理先后（order_id）。
    ranked = sorted(
        results,
        key=lambda r: (-r["remainder"], int(r["order_no"]), r["order_id"]))
    for r in ranked[:leftover]:
        r["extra"] = 1
    for r in results:
        r.setdefault("extra", 0)
        r["amount_cents"] = r["floor_cents"] + r["extra"]
    if sum(r["amount_cents"] for r in results) != total_cents:
        raise ServiceError("分单内部错误：分配合计与四舍五入总额不一致")
    return results


# ----------------------------------------------------------------------
# 出单（确认）—— 流式 + 本地临时盘
# ----------------------------------------------------------------------
# 三级并列排序键（与 _allocate 纯参考实现完全一致）：
#   1) 尾数（raw_micros % 100，单位 micro，即不到 1 分的尾）降序
#   2) 单号数值 CAST(order_no AS INTEGER) 升序（前导零单号也按数值比）
#   3) 单号数值相同（如 "7" / "0007"）按受理先后 order_id 升序
_RANK_ORDER = "rem_micros DESC, CAST(order_no AS INTEGER) ASC, order_id ASC"


def _day_share_totals(conn: sqlite3.Connection, day_id: int) -> dict:
    """全日份额聚合：直接用 SQL 求和，不把单据拉进进程。"""
    row = conn.execute(
        "SELECT COUNT(*) AS n, "
        "COALESCE(SUM(CASE WHEN kind='sub' THEN shares ELSE 0 END), 0) AS sub_shares, "
        "COALESCE(SUM(CASE WHEN kind='red' THEN shares ELSE 0 END), 0) AS red_shares "
        "FROM orders WHERE day_id=?", (day_id,)).fetchone()
    sub_shares = int(row["sub_shares"])
    red_shares = int(row["red_shares"])
    return {
        "order_count": int(row["n"]),
        "sub_shares": sub_shares,
        "red_shares": red_shares,
        "net_sub": sub_shares - red_shares,
    }


def _kind_confirmation_stats(conn: sqlite3.Connection, day_id: int) -> dict:
    """已出单日的分类汇总（结果页/重放返回用），全部为 SQL 聚合。"""
    rows = conn.execute(
        "SELECT o.kind AS kind, COUNT(*) AS n, "
        "COALESCE(SUM(o.shares), 0) AS shares, "
        "COALESCE(SUM(c.raw_micros), 0) AS raw_micros, "
        "COALESCE(SUM(c.amount_cents), 0) AS amount_cents, "
        "COALESCE(SUM(CASE WHEN c.amount_cents - c.raw_micros / 100 = 1 "
        "            THEN 1 ELSE 0 END), 0) AS extra_count, "
        "MAX(c.confirmed_at) AS confirmed_at "
        "FROM confirmations c JOIN orders o ON o.order_id = c.order_id "
        "WHERE c.day_id=? GROUP BY o.kind", (day_id,)).fetchall()
    stats = {}
    for r in rows:
        stats[r["kind"]] = {
            "orders": int(r["n"]),
            "shares": int(r["shares"]),
            "total_raw_micros": int(r["raw_micros"]),
            "total_cents": int(r["amount_cents"]),
            "extra_count": int(r["extra_count"]),
            "confirmed_at": r["confirmed_at"],
        }
    for kind in ("sub", "red"):
        stats.setdefault(kind, {
            "orders": 0, "shares": 0, "total_raw_micros": 0,
            "total_cents": 0, "extra_count": 0, "confirmed_at": None})
    return stats


def result_view(conn: sqlite3.Connection, day: sqlite3.Row) -> dict:
    """出单结果页视图模型：只有聚合数字，不加载逐笔明细。"""
    day_id = day["day_id"]
    shares = _day_share_totals(conn, day_id)
    kinds = _kind_confirmation_stats(conn, day_id)
    confirmed_at = None
    for k in ("sub", "red"):
        if kinds[k]["confirmed_at"]:
            confirmed_at = kinds[k]["confirmed_at"]
    return {
        **shares,
        "final_nav": day["final_nav"],
        "direction": day["swing_direction"],
        "threshold": day["threshold"],
        "kinds": kinds,
        "total_cents": kinds["sub"]["total_cents"] + kinds["red"]["total_cents"],
        "total_raw_micros": (kinds["sub"]["total_raw_micros"]
                             + kinds["red"]["total_raw_micros"]),
        "confirmed_at": confirmed_at,
    }


def _confirmed_replay(conn: sqlite3.Connection, day: sqlite3.Row) -> dict:
    """已出单日重办：只读既有结果，不写任何确认单。"""
    stats = result_view(conn, day)
    return {
        "day_id": day["day_id"],
        "replayed": True,
        "message": "当日已出单，确认单照旧，未重复入账",
        "final_nav": day["final_nav"],
        "direction": day["swing_direction"],
        "net_sub": day["net_sub_shares"],
        "order_count": stats["order_count"],
        "sub_shares": stats["sub_shares"],
        "red_shares": stats["red_shares"],
        "kinds": stats["kinds"],
        "total_cents": stats["total_cents"],
        "total_raw_micros": stats["total_raw_micros"],
        "confirmed_at": stats["confirmed_at"],
    }


def _confirm_core(conn: sqlite3.Connection, day_id: int,
                  crash_hook=None) -> dict:
    """出单核心（内存有界）。单事务：确认款与日状态一起提交/回滚。

    流程：
      1. SQL 聚合全日份额 → 按原门槛定统一净值（整数 micro 运算）；
      2. 分批流式扫描当日单据，逐笔算 raw/舍尾/尾数，批量写入 TEMP 表
         （``temp_store=FILE``，落在本地临时盘），同时只累计每类总 micro
         与舍尾分合计等标量；
      3. 每类按全日总款半进位得总额，余分 L = 总额 − 舍尾合计；
      4. 用 ``ORDER BY 三级键 LIMIT L`` 的 Winner 子查询，把确认金额
         集合式写入 confirmations（排序在 SQLite 内完成、大可落临时盘）；
      5. 同一事务更新 days 为 confirmed；crash_hook 在提交前调用，
         抛异常即整体回滚（模拟中途失败）。
    """
    with conn:
        day = get_day(conn, day_id)
        if day["status"] == "open":
            raise ServiceError("尚未封单，不能出单")
        if day["status"] == "confirmed":
            return _confirmed_replay(conn, day)
        if day["base_nav"] is None or day["adjustment"] is None \
                or day["threshold"] is None:
            raise ServiceError("财务尚未录齐基础净值、调价额和门槛")

        totals = _day_share_totals(conn, day_id)
        sub_shares, red_shares = totals["sub_shares"], totals["red_shares"]
        net_sub = totals["net_sub"]

        # 仍用全日净申购份额与原门槛定统一净值（规则不变）。
        if net_sub >= day["threshold"]:
            final_nav, direction = day["base_nav"] + day["adjustment"], "up"
        elif -net_sub >= day["threshold"]:
            final_nav, direction = day["base_nav"] - day["adjustment"], "down"
        else:
            final_nav, direction = day["base_nav"], None
        if final_nav <= 0:
            raise ServiceError("出单净值非正，拒绝出单")

        # ---- 流式算款 + 落临时盘（Python 侧只留一个批次与标量合计）----
        conn.execute("DROP TABLE IF EXISTS temp.tmp_alloc")
        conn.execute(
            "CREATE TEMP TABLE tmp_alloc ("
            "order_id INTEGER PRIMARY KEY, order_no TEXT NOT NULL, "
            "kind TEXT NOT NULL, shares INTEGER NOT NULL, "
            "raw_micros INTEGER NOT NULL, floor_cents INTEGER NOT NULL, "
            "rem_micros INTEGER NOT NULL)")

        # kind -> [total_micros, sum_floor_cents, count]
        accum = {"sub": [0, 0, 0], "red": [0, 0, 0]}
        stream = conn.execute(
            "SELECT order_id, order_no, kind, shares "
            "FROM orders WHERE day_id=? ORDER BY order_id", (day_id,))
        while True:
            batch = stream.fetchmany(STREAM_BATCH)
            if not batch:
                break
            spill_rows = []
            for oid, order_no, kind, shares in batch:
                raw = int(shares) * final_nav
                floor_cents, rem_micros = divmod(raw, 100)
                acc = accum[kind]
                acc[0] += raw
                acc[1] += floor_cents
                acc[2] += 1
                spill_rows.append(
                    (oid, order_no, kind, int(shares), raw,
                     floor_cents, rem_micros))
            conn.executemany(
                "INSERT INTO tmp_alloc"
                "(order_id, order_no, kind, shares, raw_micros, "
                " floor_cents, rem_micros) VALUES (?,?,?,?,?,?,?)",
                spill_rows)
        stream.close()

        now = _now()
        kinds_out: dict[str, dict] = {}
        kind_shares = {"sub": sub_shares, "red": red_shares}
        for kind in ("sub", "red"):
            total_micros, sum_floor, n = accum[kind]
            if n == 0:
                kinds_out[kind] = {
                    "orders": 0, "shares": 0,
                    "total_raw_micros": 0, "floor_sum_cents": 0,
                    "total_cents": 0, "leftover_cents": 0,
                    "extra_count": 0}
                continue
            total_cents = half_up_div(total_micros)
            leftover = total_cents - sum_floor
            if leftover < 0:
                raise ServiceError("分单内部错误：舍尾总额超过四舍五入总额")
            if leftover > n:
                raise ServiceError("分单内部错误：余分数超过本类笔数")

            # 余分补发名单：三级排序取前 leftover 笔；LEFT JOIN 后
            # 每笔金额 = 舍尾 + 是否命中（0/1）。确认单写入与日状态同事务。
            ins = conn.execute(
                "INSERT INTO confirmations"
                "(order_id, day_id, final_nav, amount_cents, raw_micros, "
                " confirmed_at) "
                "SELECT a.order_id, ?, ?, "
                "       a.floor_cents + CASE WHEN w.order_id IS NOT NULL "
                "                            THEN 1 ELSE 0 END, "
                "       a.raw_micros, ? "
                "FROM tmp_alloc a "
                "LEFT JOIN ("
                "  SELECT order_id FROM tmp_alloc "
                "  WHERE kind = ? ORDER BY " + _RANK_ORDER + " LIMIT ?"
                ") w ON w.order_id = a.order_id "
                "WHERE a.kind = ?",
                (day_id, final_nav, now, kind, leftover, kind))
            if ins.rowcount != n:
                raise ServiceError(
                    f"分单内部错误：{_kind_cn(kind)}写入 {ins.rowcount} 笔，"
                    f"应为 {n} 笔")

            # 库内自洽校验：本类分配合计必须等于全日总款四舍五入值。
            chk = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(c.amount_cents),0) AS cents "
                "FROM confirmations c JOIN orders o ON o.order_id=c.order_id "
                "WHERE c.day_id=? AND o.kind=?", (day_id, kind)).fetchone()
            if int(chk["n"]) != n or int(chk["cents"]) != total_cents:
                raise ServiceError("分单内部错误：分配合计与四舍五入总额不一致")

            kinds_out[kind] = {
                "orders": n,
                "shares": kind_shares[kind],
                "total_raw_micros": total_micros,
                "floor_sum_cents": sum_floor,
                "total_cents": total_cents,
                "leftover_cents": leftover,
                "extra_count": leftover,
            }

        conn.execute(
            "UPDATE days SET status='confirmed', final_nav=?, "
            "swing_direction=?, net_sub_shares=? WHERE day_id=?",
            (final_nav, direction, net_sub, day_id))

        summary = {
            "day_id": day_id,
            "replayed": False,
            "final_nav": final_nav,
            "direction": direction,
            "net_sub": net_sub,
            "order_count": totals["order_count"],
            "sub_shares": sub_shares,
            "red_shares": red_shares,
            "confirmed_at": now,
            "kinds": kinds_out,
        }

        # 测试/演练钩子：确认单已写、日状态已改，但尚未提交；抛错即回滚。
        if crash_hook is not None:
            crash_hook(day_id, summary)

        conn.execute("DROP TABLE IF EXISTS temp.tmp_alloc")

    return summary


def issue_day(conn: sqlite3.Connection, day_id: int,
              crash_hook=None) -> dict:
    """网页/API 出单入口：内存有界，返回紧凑结果（不含逐笔列表）。

    事务原子性与中断重办语义见 :func:`_confirm_core`。
    """
    return _confirm_core(conn, day_id, crash_hook=crash_hook)


def _legacy_allocations(conn: sqlite3.Connection, day_id: int) -> list[dict]:
    """从已提交的确认单重建旧版 ``allocations`` 明细结构。

    仅兼容入口 :func:`confirm_day` 与既有测试使用；在线路径不调用。
    排序：先申购后赎回，类内按单号数值、再按受理先后。
    """
    allocations = []
    for kind in ("sub", "red"):
        rows = conn.execute(
            "SELECT o.order_id, o.order_no, o.kind, o.shares, "
            "c.raw_micros, c.amount_cents "
            "FROM confirmations c JOIN orders o ON o.order_id = c.order_id "
            "WHERE c.day_id=? AND o.kind=? "
            "ORDER BY CAST(o.order_no AS INTEGER) ASC, o.order_id ASC",
            (day_id, kind)).fetchall()
        for o in rows:
            raw = int(o["raw_micros"])
            floor_cents, rem_micros = divmod(raw, 100)
            amount_cents = int(o["amount_cents"])
            allocations.append({
                "order_id": o["order_id"],
                "order_no": o["order_no"],
                "kind": o["kind"],
                "shares": o["shares"],
                "raw_micros": raw,
                "floor_cents": floor_cents,
                "remainder": rem_micros,
                "extra": amount_cents - floor_cents,
                "amount_cents": amount_cents,
            })
    return allocations


def confirm_day(conn: sqlite3.Connection, day_id: int,
                crash_hook=None) -> dict:
    """出单（确认）—— 保留旧契约的兼容入口。

    内部走与网页完全相同的流式磁盘引擎；提交后再从库内重建旧版
    ``allocations`` 全量明细返回（既有测试 test_07/08/09 与直接调用方
    依赖该字段）。网页表单与 JSON API 在线路径改用 :func:`issue_day`，
    不物化逐笔列表。已出单日调用返回 ``replayed: True`` 且不写确认单。
    """
    result = issue_day(conn, day_id, crash_hook=crash_hook)
    if result.get("replayed"):
        return {
            "day_id": day_id,
            "replayed": True,
            "message": result.get(
                "message", "当日已出单，确认单照旧，未重复入账"),
        }
    result["allocations"] = _legacy_allocations(conn, day_id)
    return result


def list_confirmations(conn: sqlite3.Connection, day_id: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT c.*, o.order_no, o.kind, o.shares "
        "FROM confirmations c JOIN orders o ON o.order_id=c.order_id "
        "WHERE c.day_id=? "
        "ORDER BY CAST(o.order_no AS INTEGER), o.order_id", (day_id,)))


# ----------------------------------------------------------------------
# 汇总（页面用）
# ----------------------------------------------------------------------
def day_aggregates(conn: sqlite3.Connection, day_id: int) -> dict:
    """工作日列表用的轻量汇总：单条 SQL 聚合，不加载当日单据明细。"""
    row = conn.execute(
        "SELECT COUNT(*) AS order_count, "
        "COALESCE(SUM(CASE WHEN kind='sub' THEN shares ELSE 0 END), 0) AS sub_shares, "
        "COALESCE(SUM(CASE WHEN kind='red' THEN shares ELSE 0 END), 0) AS red_shares "
        "FROM orders WHERE day_id=?", (day_id,)).fetchone()
    sub = int(row["sub_shares"])
    red = int(row["red_shares"])
    return {
        "order_count": int(row["order_count"]),
        "sub_shares": sub,
        "red_shares": red,
        "net_sub": sub - red,
    }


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
