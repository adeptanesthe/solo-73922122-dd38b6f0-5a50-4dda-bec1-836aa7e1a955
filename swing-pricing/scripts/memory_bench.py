#!/usr/bin/env python3
"""出单内存对比基准（任务验收用）。

回答一个问题：财务在网页点“出单”后，服务进程从算款、写确认单到结果汇总
的**额外工作内存**是否与当日笔数无关？

做法：
  - 每个单量 N 用独立的全新 SQLite 库（固定净值 1.2345、不触发摆动，
    单据份额循环制造大量尾数并列），由驱动进程批量造数；
  - 每个 N × 模式都在**全新子进程**里跑 worker，worker 内：
      * ``core``  ：调用在线路径 ``service.issue_day``（流式 + TEMP 临时盘，
                    返回紧凑汇总，不物化逐笔列表）—— 对应网页出单/结果页；
      * ``legacy``：调用兼容入口 ``service.confirm_day``（提交后重建
                    ``allocations`` 全量列表）—— 仅作对照，说明旧返回形态
                    的内存随笔数增长；
  - 采集 worker 的峰值 RSS（ru_maxrss，Linux 单位 KB）与 tracemalloc
    Python 分配峰值；
  - 用 SQL 聚合 + 窗口函数独立校验：每类总额==半进位总额、补发数==余分、
    三级排名（尾数 desc / 单号数值 asc / order_id asc）与补发名单完全一致。

用法：
  python3 scripts/memory_bench.py
  python3 scripts/memory_bench.py --ns 1000,10000,100000,300000 --modes core
  python3 scripts/memory_bench.py worker --db /tmp/x.db --mode core --n 10000
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import db as dbmod          # noqa: E402
from app import service              # noqa: E402

NAV_MICROS = 12345                   # 1.2345 元/份
DAY_DATE = "2026-12-01"


# ----------------------------------------------------------------------
# 造数
# ----------------------------------------------------------------------
def build_db(path: str, n: int) -> None:
    """造一个已封单、已录定价的工作日，含 n 笔单据（申购/赎回约各半）。

    份额按小周期循环，使尾数只有少数几种、大量并列，专门压三级排序。
    单号为纯数字字符串、全局唯一、按受理顺序递增。
    """
    conn = dbmod.connect(path)
    dbmod.init_db(conn)
    cur = conn.execute(
        "INSERT INTO days(day_date, status, base_nav, adjustment, threshold, "
        "created_at) VALUES (?, 'closed', ?, 0, 1000000000, ?)",
        (DAY_DATE, NAV_MICROS, "2026-12-01T09:00:00"))
    day_id = cur.lastrowid
    n_sub = n // 2
    n_red = n - n_sub
    rows = []
    for i in range(n_sub):
        rows.append((f"{10_000_000 + i:08d}", day_id, "sub",
                     (i % 20) + 1, "2026-12-01T09:05:00"))
    for i in range(n_red):
        rows.append((f"{20_000_000 + i:08d}", day_id, "red",
                     (i % 17) + 1, "2026-12-01T09:05:01"))
    conn.executemany(
        "INSERT INTO orders(order_no, day_id, kind, shares, created_at) "
        "VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


# ----------------------------------------------------------------------
# 库内正确性校验（聚合 + 窗口函数独立复算排名）
# ----------------------------------------------------------------------
def verify_db(conn, day_id: int) -> dict:
    checks: dict = {"kinds": {}}
    all_ok = True
    for kind in ("sub", "red"):
        r = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(o.shares),0) AS shares, "
            "COALESCE(SUM(c.raw_micros),0) AS raw, "
            "COALESCE(SUM(c.amount_cents),0) AS cents, "
            "COALESCE(SUM(c.raw_micros / 100),0) AS floors, "
            "COALESCE(SUM(CASE WHEN c.amount_cents - c.raw_micros/100 = 1 "
            "            THEN 1 ELSE 0 END),0) AS extras "
            "FROM confirmations c JOIN orders o ON o.order_id=c.order_id "
            "WHERE c.day_id=? AND o.kind=?", (day_id, kind)).fetchone()
        expect_cents = service.half_up_div(int(r["raw"]))
        leftover = expect_cents - int(r["floors"])
        ok = (int(r["cents"]) == expect_cents
              and int(r["extras"]) == leftover
              and int(r["n"]) > 0 if r["n"] else True)
        # 空类不算失败：上面 n>0 判断仅在有单据时生效
        if int(r["n"]) == 0:
            ok = True
        all_ok &= ok
        checks["kinds"][kind] = {
            "orders": int(r["n"]), "shares": int(r["shares"]),
            "raw_micros": int(r["raw"]), "expect_cents": expect_cents,
            "allocated_cents": int(r["cents"]),
            "floor_sum": int(r["floors"]), "leftover": leftover,
            "extra_rows": int(r["extras"]), "totals_ok": ok}

    # 用窗口函数按规格三级键重排名，逐笔比对“是否补 1 分”。
    bad = conn.execute(
        "WITH ranked AS ("
        "  SELECT c.order_id AS order_id, o.kind AS kind, "
        "         c.amount_cents - c.raw_micros/100 AS extra, "
        "         ROW_NUMBER() OVER (PARTITION BY o.kind "
        "           ORDER BY (c.raw_micros % 100) DESC, "
        "                    CAST(o.order_no AS INTEGER) ASC, "
        "                    o.order_id ASC) AS rn "
        "  FROM confirmations c JOIN orders o ON o.order_id=c.order_id "
        "  WHERE c.day_id=?"
        "), lim AS ("
        "  SELECT kind, SUM(CASE WHEN extra=1 THEN 1 ELSE 0 END) AS L "
        "  FROM ranked GROUP BY kind"
        ") "
        "SELECT COUNT(*) FROM ranked JOIN lim USING(kind) "
        "WHERE (rn <= L AND extra <> 1) OR (rn > L AND extra <> 0)",
        (day_id,)).fetchone()[0]
    checks["ranking_mismatches"] = int(bad)
    checks["ok"] = bool(all_ok and bad == 0)
    return checks


# ----------------------------------------------------------------------
# worker（每个 N × 模式一个全新进程）
# ----------------------------------------------------------------------
def proc_rss_mb() -> dict:
    """读取 /proc/self/status 的当前 RSS 与历史峰值 HWM（单位 MB）。"""
    info = {}
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmHWM:")):
                    key, val = line.split(":", 1)
                    info[key.strip()] = round(int(val.split()[0]) / 1024, 1)
    except OSError:
        pass
    return info


def run_worker(db_path: str, mode: str, n: int) -> dict:
    import tracemalloc

    conn = dbmod.connect(db_path)
    dbmod.init_db(conn)
    day_id = service.get_day(conn, 1)["day_id"]

    tracemalloc.start()
    t0 = time.perf_counter()
    if mode == "core":
        result = service.issue_day(conn, day_id)
        _keep = result  # 紧凑汇总
    elif mode == "legacy":
        result = service.confirm_day(conn, day_id)
        _keep = result["allocations"]  # 旧格式全量明细，故意保留到测量结束
    else:
        raise ValueError(f"unknown mode {mode}")
    elapsed = time.perf_counter() - t0
    _cur, peak_py = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # 流水线自身的 RSS/HWM：在库内校验（含窗口排序）之前采样，
    # 使 RSS 数字只覆盖 连接+算款+写确认单+结果汇总。
    rss_pipeline = proc_rss_mb()

    checks = verify_db(conn, day_id)
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    conn.close()
    return {
        "n": n, "mode": mode,
        "elapsed_s": round(elapsed, 3),
        "peak_python_kb": round(peak_py / 1024, 1),
        "rss_pipeline_mb": rss_pipeline.get("VmRSS"),
        "hwm_pipeline_mb": rss_pipeline.get("VmHWM"),
        "rss_max_kb": int(rss_kb),
        "rss_max_mb": round(rss_kb / 1024, 1),
        "sqlite_version": __import__("sqlite3").sqlite_version,
        "checks": checks,
    }


def worker_main(args) -> int:
    info = run_worker(args.db, args.mode, args.n)
    print("@@BENCH@@" + json.dumps(info, ensure_ascii=False))
    return 0 if info["checks"]["ok"] else 2


# ----------------------------------------------------------------------
# 驱动
# ----------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="出单内存对比基准")
    ap.add_argument("--ns", default="1000,10000,100000,300000",
                    help="逗号分隔的单量列表（驱动模式）")
    ap.add_argument("--modes", default="core",
                    help="逗号分隔：core（在线流式路径）,legacy（旧全量返回对照）")
    ap.add_argument("--workdir",
                    default=os.path.join(tempfile.gettempdir(),
                                         "swing-mem-bench"))
    sub = ap.add_subparsers(dest="cmd")
    p_w = sub.add_parser("worker", help="子进程工作模式（由驱动调用）")
    p_w.add_argument("--db", required=True)
    p_w.add_argument("--mode", choices=["core", "legacy"], required=True)
    p_w.add_argument("--n", type=int, required=True)

    args = ap.parse_args()
    if args.cmd == "worker":
        return worker_main(args)

    ns = [int(x) for x in args.ns.split(",") if x.strip()]
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]

    # 每个 (n, mode) 独立建库，避免出单后状态互相影响。
    workdir = args.workdir
    os.makedirs(workdir, exist_ok=True)
    results = []
    for n in ns:
        for mode in modes:
            db_path = os.path.join(workdir, f"bench_n{n}_{mode}.db")
            for suffix in ("", "-wal", "-shm"):
                p = db_path + suffix
                if os.path.exists(p):
                    os.remove(p)
            t0 = time.perf_counter()
            build_db(db_path, n)
            build_s = time.perf_counter() - t0
            proc = subprocess.run(
                [sys.executable, os.path.abspath(__file__), "worker",
                 "--db", db_path, "--mode", mode, "--n", str(n)],
                capture_output=True, text=True, timeout=900)
            line = next((ln for ln in proc.stdout.splitlines()
                         if ln.startswith("@@BENCH@@")), None)
            if proc.returncode != 0 or line is None:
                print(f"[FAIL] N={n} mode={mode} rc={proc.returncode}")
                print(proc.stdout[-3000:])
                print(proc.stderr[-3000:])
                return 1
            info = json.loads(line[len("@@BENCH@@"):])
            info["build_db_s"] = round(build_s, 3)
            results.append(info)
            c = info["checks"]
            print(f"N={n:>7} {mode:<6} 造库={build_s:>6.1f}s "
                  f"出单={info['elapsed_s']:>7}s 流水线HWM="
                  f"{info.get('hwm_pipeline_mb'):>6}MB "
                  f"全程峰值RSS={info['rss_max_mb']:>8}MB "
                  f"Py峰值={info['peak_python_kb']:>10}KB "
                  f"排名不一致={c['ranking_mismatches']} "
                  f"校验={'OK' if c['ok'] else 'FAIL'}", flush=True)

    out_path = os.path.join(workdir, "results.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"\n结构化结果已写入 {out_path}")

    def table(title, mode):
        rows = [r for r in results if r["mode"] == mode]
        if not rows:
            return
        print(f"\n== {title} ==")
        print("   （全新子进程；流水线HWM=出单调用结束前 /proc VmHWM，"
              "Py峰值=tracemalloc 出单区间）")
        base_hwm = rows[0].get("hwm_pipeline_mb") or rows[0]["rss_max_mb"]
        base_py = rows[0]["peak_python_kb"]
        for r in rows:
            hwm = r.get("hwm_pipeline_mb") or r["rss_max_mb"]
            print(f"  N={r['n']:>7}  流水线HWM={hwm:>7.1f} MB "
                  f"({hwm/base_hwm:5.2f}x)  "
                  f"Py峰值={r['peak_python_kb']:>9.1f} KB "
                  f"({r['peak_python_kb']/base_py:5.2f}x)  "
                  f"全程RSS={r['rss_max_mb']:>7.1f} MB  "
                  f"耗时={r['elapsed_s']:.3f}s")

    table("在线出单路径 issue_day（流式+临时盘，对应网页点出单→结果页）", "core")
    table("对照：兼容入口 confirm_day（提交后重建全量 allocations）", "legacy")

    ok = all(r["checks"]["ok"] for r in results)
    print("\n全部库内校验：", "PASS" if ok else "FAIL")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
