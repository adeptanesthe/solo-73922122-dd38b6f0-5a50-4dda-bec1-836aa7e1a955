#!/usr/bin/env python3
"""专项实测脚本：尾数三级并列 + 出单中断重办（进程内异常注入版）。

运行：python3 -I scripts/verify_scenarios.py
（仅依赖标准库 + app 包；用 -I 隔离环境，避免当前目录干扰。）

硬杀进程（SIGKILL）级别的中断重办见 scripts/interrupt_redo_demo.py。
"""
from __future__ import annotations

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db as dbmod          # noqa: E402
from app import service              # noqa: E402

PASS = 0
FAIL = 0


def check(title: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {title} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {title} {detail}")


def fresh_db() -> tuple[str, object]:
    tmp = tempfile.mkdtemp(prefix="swing-verify-")
    path = os.path.join(tmp, "verify.db")
    conn = dbmod.connect(path)
    dbmod.init_db(conn)
    day = service.ensure_first_day(conn, "2026-12-01")
    return path, conn, day


def price_closed(conn, day_id, base="1.2345", adj="0", thr="999"):
    service.close_day(conn, day_id)
    b = service.parse_price(base, "基础净值")
    a = 0 if adj in ("0", "0.0") else service.parse_price(adj, "调价额")
    t = service.parse_positive_int(thr, "门槛")
    service.save_pricing(conn, day_id, b, a, t)


# ----------------------------------------------------------------------
# 场景一：尾数并列的三级排序
# ----------------------------------------------------------------------
def scenario_tie_matrix() -> None:
    print("\n== 场景一：尾数并列 → 尾数降序 / 单号数值升序 / 数值相同按受理先后 ==")
    path, conn, day = fresh_db()
    did = day["day_id"]
    # 净值 1.2345=12345 micro；尾=(45*份额)%100；份额 3/23/43 尾数均为 35。
    # 受理顺序即 order_id 顺序；单号字符串保留前导零，数值比较用 CAST。
    service.submit_order(conn, "0009", "sub", "3")    # 受理① 数值9 尾35
    service.submit_order(conn, "0007", "sub", "23")  # 受理② 数值7 尾35
    service.submit_order(conn, "7", "sub", "43")     # 受理③ 数值7 尾35
    price_closed(conn, did)

    result = service.confirm_day(conn, did)
    amap = {r["order_no"]: r for r in result["allocations"]}

    print("  逐笔算款（单位：micro/分）：")
    for no in ("0009", "0007", "7"):
        r = amap[no]
        print(f"    单号 {no:>5} 受理序 order_id={r['order_id']} 份额={r['shares']:>2} "
              f"raw={r['raw_micros']:>6} 舍尾={r['floor_cents']:>4} 尾={r['remainder']:>2} "
              f"补1分={'是' if r['extra'] else '否'} 确认={r['amount_cents']} 分"
              f"（{r['amount_cents']/100:.2f} 元）")
    total_cents = sum(r["amount_cents"] for r in result["allocations"])
    print(f"  本类总 raw={sum(r['raw_micros'] for r in result['allocations'])} micro "
          f"→ 全日总款四舍五入 {service.half_up_div(851805)} 分；分单合计 {total_cents} 分")

    check("三笔尾数相同(35)", all(r["remainder"] == 35 for r in result["allocations"]))
    check("余分只有 1 分", amap["0007"]["extra"] == 1
          and amap["0009"]["extra"] == 0 and amap["7"]["extra"] == 0)
    check("数值同为7时按受理先后：先受理的 0007 拿到余分",
          amap["0007"]["amount_cents"] == 2840,
          f"0007={amap['0007']['amount_cents']}")
    check("后受理的 7 保持舍尾 5308", amap["7"]["amount_cents"] == 5308)
    check("数值较大的 0009 保持舍尾 370", amap["0009"]["amount_cents"] == 370)
    check("分单合计=全日四舍五入总额 8518", total_cents == 8518)
    # 申购/赎回各自独立分单由 tests/test_service.py::test_08 与
    # scripts/memory_bench.py 的双类库内校验覆盖。
    conn.close()
    print(f"  临时库：{path}")


# ----------------------------------------------------------------------
# 场景二：提交前注入异常 → 回滚 → 重开连接（模拟重启）→ 重办 → 再办照旧
# ----------------------------------------------------------------------
def scenario_interrupt_hook() -> None:
    print("\n== 场景二：出单中途异常（提交前钩子抛错）→ 待确认 → 重启重办 → 再办不重写 ==")
    path, conn, day = fresh_db()
    did = day["day_id"]
    for no, sh in (("9001", 100), ("9002", 120), ("9003", 60)):
        service.submit_order(conn, no, "sub", sh)
    price_closed(conn, did, adj="0.0012", thr="100")  # 净申购280>=100 -> 上调1.2357

    def boom(*_a):
        raise RuntimeError("simulated crash during confirmation (before commit)")

    crashed = False
    try:
        service.issue_day(conn, did, crash_hook=boom)
    except RuntimeError as e:
        crashed = True
        print(f"  注入异常已抛出：{e}")
    check("中途异常向上传播", crashed)

    status = service.get_day(conn, did)["status"]
    n_conf = len(service.list_confirmations(conn, did))
    check("失败后日状态仍为 closed（待确认）", status == "closed", f"status={status}")
    check("失败后无确认单（事务整体回滚）", n_conf == 0, f"confirmations={n_conf}")

    # 模拟进程重启：关闭连接，重新打开同一 SQLite 卷文件
    conn.close()
    conn2 = dbmod.connect(path)
    dbmod.init_db(conn2)
    result = service.issue_day(conn2, did)
    check("重启后重办成功（非 replay）", not result["replayed"])
    check("重办后日状态 confirmed",
          service.get_day(conn2, did)["status"] == "confirmed")
    confirms = service.list_confirmations(conn2, did)
    check("重办后确认单 3 笔", len(confirms) == 3, f"n={len(confirms)}")
    check("统一净值按全日净申购+原门槛=1.2357",
          result["final_nav"] == 12357, f"nav={result['final_nav']}")

    before = [(c["order_no"], c["amount_cents"], c["confirmed_at"])
              for c in confirms]
    again = service.issue_day(conn2, did)
    after = [(c["order_no"], c["amount_cents"], c["confirmed_at"])
             for c in service.list_confirmations(conn2, did)]
    check("再办已出单日返回 replayed", again["replayed"] is True)
    check("再办不重写确认单（内容与时间戳不变、仍 3 笔）", before == after)
    conn2.close()
    print(f"  临时库：{path}")


def main() -> int:
    scenario_tie_matrix()
    scenario_interrupt_hook()
    print(f"\n专项实测结果：PASS={PASS} FAIL={FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
