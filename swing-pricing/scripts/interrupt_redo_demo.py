#!/usr/bin/env python3
"""中断重办的**进程级**实测：

1. 造一个含 N 笔单据、已封单已定价的库（复用 memory_bench.build_db）；
2. 启动全新子进程执行出单，崩溃钩子在“确认单已写、日状态已改、但事务
   尚未提交”时直接对自身发 SIGKILL（模拟进程被杀死/掉电，无任何回滚
   代码执行）；
3. 父进程检查：子进程确为信号死亡；重新打开同一 SQLite 文件后，日仍
   closed、无确认单（SQLite WAL/回滚恢复把未提交事务撤销）——即“仍待
   确认”；
4. 再启动一个全新子进程（模拟重启后重办）：出单成功、确认单 N 笔、
   金额自洽；同一进程内再办一次返回 replayed 且逐行校验和不变
   （“再办已出单日不重写确认单”）；
5. 父进程最后独立开连接复核库内状态。

运行：python3 scripts/interrupt_redo_demo.py [N，默认 20]
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, ROOT)
sys.path.insert(0, SCRIPT_DIR)

from app import db as dbmod          # noqa: E402
from app import service              # noqa: E402
from memory_bench import build_db    # noqa: E402  (scripts/ 已在 sys.path)


def _checksum(conn, day_id: int) -> list:
    rows = conn.execute(
        "SELECT o.order_no AS order_no, c.amount_cents AS amount_cents, "
        "c.confirmed_at AS confirmed_at "
        "FROM confirmations c JOIN orders o ON o.order_id=c.order_id "
        "WHERE c.day_id=? ORDER BY CAST(o.order_no AS INTEGER), o.order_id",
        (day_id,)).fetchall()
    return [(r["order_no"], r["amount_cents"], r["confirmed_at"]) for r in rows]


# ----------------------------------------------------------------------
# 子进程模式
# ----------------------------------------------------------------------
def kill_worker(db_path: str) -> int:
    conn = dbmod.connect(db_path)
    dbmod.init_db(conn)
    day_id = service.get_day(conn, 1)["day_id"]

    def kill_hook(_day_id, _summary):
        sys.stderr.write("[kill-worker] 确认单与日状态已写入、尚未提交，"
                         "现在硬终止进程（不执行回滚/清理）\n")
        sys.stderr.flush()
        # 首选真实 SIGKILL；部分沙箱/容器禁止 kill 系统调用（EPERM），
        # 此时用 os._exit(137) 等价硬终止：Python 不跑 finally/atexit，
        # sqlite 连接也不做关闭回滚，数据库恢复完全依赖 SQLite 自身。
        try:
            os.kill(os.getpid(), signal.SIGKILL)
        except PermissionError:
            os._exit(137)

    service.issue_day(conn, day_id, crash_hook=kill_hook)
    return 0  # 不会到达


def redo_worker(db_path: str) -> int:
    conn = dbmod.connect(db_path)
    dbmod.init_db(conn)
    day_id = service.get_day(conn, 1)["day_id"]

    first = service.issue_day(conn, day_id)
    rows_before = _checksum(conn, day_id)
    chk = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(c.amount_cents),0) AS cents, "
        "COALESCE(SUM(c.raw_micros),0) AS raw "
        "FROM confirmations c WHERE c.day_id=?", (day_id,)).fetchone()

    second = service.issue_day(conn, day_id)   # 再办：应 replay、不重写
    rows_after = _checksum(conn, day_id)
    day = service.get_day(conn, day_id)
    info = {
        "first_replayed": first.get("replayed"),
        "first_final_nav": first.get("final_nav"),
        "first_kinds": first.get("kinds"),
        "confirm_rows": int(chk["n"]),
        "sum_amount_cents": int(chk["cents"]),
        "sum_raw_micros": int(chk["raw"]),
        "second_replayed": second.get("replayed"),
        "checksum_unchanged": rows_before == rows_after,
        "rows": rows_after,
        "day_status": day["status"],
    }
    print("@@REDO@@" + json.dumps(info, ensure_ascii=False))
    conn.close()
    ok = (info["first_replayed"] is False and info["second_replayed"] is True
          and info["checksum_unchanged"] and info["day_status"] == "confirmed"
          and info["confirm_rows"] > 0)
    return 0 if ok else 2


# ----------------------------------------------------------------------
# 父进程驱动
# ----------------------------------------------------------------------
def main() -> int:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    workdir = tempfile.mkdtemp(prefix="swing-kill-demo-")
    db_path = os.path.join(workdir, "kill_demo.db")
    for suffix in ("", "-wal", "-shm"):
        p = db_path + suffix
        if os.path.exists(p):
            os.remove(p)
    print(f"工作目录：{workdir}")
    print(f"[1/4] 造库：{n} 笔单据（申购/赎回各半，大量同尾），已封单已定价 1.2345")
    build_db(db_path, n)

    print("[2/4] 启动子进程出单，提交前硬终止（SIGKILL，或沙箱下等价 os._exit(137)）…")
    proc = subprocess.run(
        [sys.executable, os.path.abspath(__file__), "kill", "--db", db_path],
        capture_output=True, text=True, timeout=120)
    death_mode = {-9: "SIGKILL(-9)", 137: "os._exit(137)"}.get(
        proc.returncode, f"rc={proc.returncode}")
    print(f"      子进程结束方式：{death_mode}")
    if proc.stderr.strip():
        print("      stderr:", proc.stderr.strip().splitlines()[-1])
    kill_ok = proc.returncode in (-9, 137)

    print("[3/4] 父进程重新打开同一 SQLite 文件（等价重启后首次打开）…")
    conn = dbmod.connect(db_path)
    dbmod.init_db(conn)
    day = service.get_day(conn, 1)
    n_conf = conn.execute(
        "SELECT COUNT(*) AS n FROM confirmations WHERE day_id=1").fetchone()["n"]
    print(f"      日状态={day['status']}（期望 closed），确认单={n_conf}（期望 0）")
    recover_ok = day["status"] == "closed" and n_conf == 0
    conn.close()

    print("[4/4] 启动全新子进程重办（模拟重启后出单），并在同进程再办一次 …")
    proc2 = subprocess.run(
        [sys.executable, os.path.abspath(__file__), "redo", "--db", db_path],
        capture_output=True, text=True, timeout=300)
    line = next((ln for ln in proc2.stdout.splitlines()
                 if ln.startswith("@@REDO@@")), None)
    if proc2.returncode != 0 or line is None:
        print("      重办子进程失败 rc=", proc2.returncode)
        print(proc2.stdout[-2000:])
        print(proc2.stderr[-3000:])
        return 1
    info = json.loads(line[len("@@REDO@@"):])
    print(f"      首次重办 replayed={info['first_replayed']} "
          f"nav={info['first_final_nav']} 确认行数={info['confirm_rows']} "
          f"金额合计={info['sum_amount_cents']} 分")
    for kind, st in info["first_kinds"].items():
        print(f"        {kind}: {st['orders']} 笔 总款四舍五入={st['total_cents']} 分 "
              f"补发余分={st['extra_count']}")
    print(f"      再办一次 replayed={info['second_replayed']}，"
          f"逐行校验和不变={info['checksum_unchanged']}，日状态={info['day_status']}")

    # 父进程独立复核
    conn = dbmod.connect(db_path)
    day = service.get_day(conn, 1)
    rows = _checksum(conn, 1)
    total = conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) AS s FROM confirmations WHERE day_id=1"
    ).fetchone()["s"]
    conn.close()
    parent_ok = (day["status"] == "confirmed" and len(rows) == n
                 and total == info["sum_amount_cents"]
                 and rows == [tuple(x) for x in info["rows"]])

    print("\n== 实测结论 ==")
    results = [
        ("中断进程在提交前被硬终止（SIGKILL 或等价 os._exit）", kill_ok),
        ("崩溃后未提交事务被 SQLite 恢复撤销（仍 closed、0 确认单）", recover_ok),
        ("新进程重启重办成功并生成全部确认单",
         info["first_replayed"] is False and info["confirm_rows"] == n),
        ("再办已出单日返回 replayed 且不重写（逐行校验和不变）",
         info["second_replayed"] is True and info["checksum_unchanged"]),
        ("父进程独立复核库内状态一致", parent_ok),
    ]
    ok_all = True
    for title, ok in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {title}")
        ok_all &= ok
    print(f"\n中断重办实测：{'全部通过' if ok_all else '存在失败'}（库目录 {workdir}）")
    return 0 if ok_all else 1


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "kill":
        sys.exit(kill_worker(sys.argv[sys.argv.index("--db") + 1]))
    if len(sys.argv) >= 2 and sys.argv[1] == "redo":
        sys.exit(redo_worker(sys.argv[sys.argv.index("--db") + 1]))
    sys.exit(main())
