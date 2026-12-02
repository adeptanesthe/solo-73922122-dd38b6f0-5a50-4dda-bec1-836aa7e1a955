"""领域服务测试：跨日重送、封单流转、摆动定价、四舍五入/同尾数、出单中断。

运行：python3 -I tests/test_service.py
（依赖仅标准库；运行时把仓库根目录加入 sys.path）
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db as dbmod          # noqa: E402
from app import service              # noqa: E402


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.conn = dbmod.connect(self.db_path)
        dbmod.init_db(self.conn)
        # 固定起始日，保证可重复
        self.day = service.ensure_first_day(self.conn, "2026-12-01")
        self.day_id = self.day["day_id"]

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def reopen(self):
        self.conn.close()
        self.conn = dbmod.connect(self.db_path)
        return self.conn

    # ---------- 基础录入与校验 ----------
    def test_01_basic_validation(self):
        # 非数字单号
        with self.assertRaises(service.ServiceError):
            service.submit_order(self.conn, "A1", "sub", "10")
        # 份额必须正整数
        with self.assertRaises(service.ServiceError):
            service.submit_order(self.conn, "3001", "sub", "0")
        with self.assertRaises(service.ServiceError):
            service.submit_order(self.conn, "3002", "sub", "1.5")
        with self.assertRaises(service.ServiceError):
            service.submit_order(self.conn, "3003", "sub", "-3")
        row, note = service.submit_order(self.conn, "3004", "red", "20")
        self.assertEqual(row["kind"], "red")
        self.assertEqual(row["shares"], 20)

    def test_02_price_parsing_precision(self):
        # 最多 4 位小数（0.01 分）
        self.assertEqual(service.parse_price("1.2345", "净值"), 12345)
        self.assertEqual(service.parse_price("0.0001", "净值"), 1)
        # 定点精确：0.1 这类二进制浮点易失真的值也必须精确
        self.assertEqual(service.parse_price("0.1", "净值"), 1000)
        self.assertEqual(service.parse_price("100", "净值"), 1000000)
        with self.assertRaises(service.ServiceError):
            service.parse_price("1.23456", "净值")   # 精度超限
        with self.assertRaises(service.ServiceError):
            service.parse_price("1e3", "净值")       # 科学计数法不收
        with self.assertRaises(service.ServiceError):
            service.parse_price("0", "净值")          # 必须为正
        with self.assertRaises(service.ServiceError):
            service.parse_price("-1", "净值")
        with self.assertRaises(service.ServiceError):
            service.parse_price("abc", "净值")

    # ---------- 场景一：跨日重送 ----------
    def test_03_cross_day_resend(self):
        # 开放日录入 4001 / 申购 100
        row1, _ = service.submit_order(self.conn, "4001", "sub", "100")
        self.assertEqual(row1["day_id"], self.day_id)

        # 封单 -> 自动建次日
        service.close_day(self.conn, self.day_id)
        d1 = service.get_day(self.conn, self.day_id)
        self.assertEqual(d1["status"], "closed")
        day2 = service.get_open_day(self.conn)
        self.assertIsNotNone(day2)
        self.assertEqual(day2["day_date"], "2026-12-02")

        # 封单后新申请归次日
        row2, note2 = service.submit_order(self.conn, "4002", "red", "50")
        self.assertEqual(row2["day_id"], day2["day_id"])
        self.assertIn("2026-12-02", note2)

        # 同号同内容重送：仍只算原日（D1）一笔，次日不新增
        row3, note3 = service.submit_order(self.conn, "4001", "sub", "100")
        self.assertEqual(row3["day_id"], self.day_id)
        self.assertEqual(row3["order_id"], row1["order_id"])
        self.assertIn("重复报送", note3)
        d1_orders = service.list_orders(self.conn, self.day_id)
        d2_orders = service.list_orders(self.conn, day2["day_id"])
        self.assertEqual(len(d1_orders), 1)
        self.assertEqual(len(d2_orders), 1)

        # 同号改内容：退回（份额不同 / 类型不同都退）
        with self.assertRaises(service.Rejected):
            service.submit_order(self.conn, "4001", "sub", "200")
        with self.assertRaises(service.Rejected):
            service.submit_order(self.conn, "4001", "red", "100")
        # 退回后库里仍只有原记录
        self.assertEqual(len(service.list_orders(self.conn, self.day_id)), 1)

    # ---------- 摆动方向 ----------
    def _pricing(self, base="1.2345", adj="0.0012", thr="100"):
        b = service.parse_price(base, "基础净值")
        a = 0 if adj in ("0", "0.0") else service.parse_price(adj, "调价额")
        t = service.parse_positive_int(thr, "门槛")
        service.save_pricing(self.conn, self.day_id, b, a, t)

    def test_04_swing_up(self):
        for no, sh in (("5001", 80), ("5002", 70)):
            service.submit_order(self.conn, no, "sub", sh)
        service.submit_order(self.conn, "5003", "red", "10")
        service.close_day(self.conn, self.day_id)
        self._pricing(thr="100")          # 净申购 = 140 >= 100 -> 上调
        result = service.confirm_day(self.conn, self.day_id)
        self.assertEqual(result["final_nav"], 12345 + 12)   # 1.2357
        self.assertEqual(result["direction"], "up")

    def test_05_swing_down(self):
        service.submit_order(self.conn, "5101", "sub", "10")
        for no, sh in (("5102", "80"), ("5103", "70")):
            service.submit_order(self.conn, no, "red", sh)
        service.close_day(self.conn, self.day_id)
        self._pricing(thr="100")          # 净赎回 140 >= 100 -> 下调
        result = service.confirm_day(self.conn, self.day_id)
        self.assertEqual(result["final_nav"], 12345 - 12)   # 1.2333
        self.assertEqual(result["direction"], "down")

    def test_06_no_swing_and_positive_guard(self):
        service.submit_order(self.conn, "5201", "sub", "60")
        service.submit_order(self.conn, "5202", "red", "40")
        service.close_day(self.conn, self.day_id)
        self._pricing(thr="100")          # 净申购 20 < 100 -> 基础净值
        result = service.confirm_day(self.conn, self.day_id)
        self.assertEqual(result["final_nav"], 12345)
        self.assertIsNone(result["direction"])

        # 定价为正的护栏：基础净值须大于调价额
        with self.assertRaises(service.ServiceError):
            service.save_pricing(self.conn, self.day_id, 10, 10, 5)
        with self.assertRaises(service.ServiceError):
            service.save_pricing(self.conn, self.day_id, 10, 11, 5)

    # ---------- 场景二：四舍五入 + 同尾数并列 ----------
    def test_07_tie_remainder_half_up(self):
        # 净值 1.2345 元 = 12345 micro；shares 3 与 23 的尾数：
        # 3*12345=37035 -> 余35；23*12345=283935 -> 余35（同尾数）
        service.submit_order(self.conn, "6001", "sub", "3")
        service.submit_order(self.conn, "6002", "sub", "23")
        service.close_day(self.conn, self.day_id)
        self._pricing(adj="0", thr="999")   # 不触发摆动
        result = service.confirm_day(self.conn, self.day_id)
        total_raw = 37035 + 283935          # 320970 micro
        self.assertEqual(service.half_up_div(total_raw), 3210)  # 3209.70 -> 3210.00 元
        amap = {r["order_no"]: r["amount_cents"] for r in result["allocations"]}
        # 舍尾：370 与 2839，合计 3209，余 1 分；同尾数 -> 单号小者 6001 得
        self.assertEqual(amap["6001"], 371)
        self.assertEqual(amap["6002"], 2839)
        self.assertEqual(sum(amap.values()), 3210)

        # 半进位边界：raw=...50 -> 进 1
        self.assertEqual(service.half_up_div(150), 2)   # 1.50 分 -> 2 分
        self.assertEqual(service.half_up_div(149), 1)

    def test_08_allocation_independent_per_kind(self):
        # 申购、赎回各自按本类总款分单，互不挤占余分
        service.submit_order(self.conn, "7001", "sub", "3")
        service.submit_order(self.conn, "7002", "sub", "23")
        service.submit_order(self.conn, "8001", "red", "7")    # 7*12345=86415 余15
        service.submit_order(self.conn, "8002", "red", "27")   # 同余15
        service.close_day(self.conn, self.day_id)
        self._pricing(adj="0", thr="999")
        result = service.confirm_day(self.conn, self.day_id)
        subs = {r["order_no"]: r for r in result["allocations"] if r["kind"] == "sub"}
        reds = {r["order_no"]: r for r in result["allocations"] if r["kind"] == "red"}
        self.assertEqual(subs["7001"]["amount_cents"] + subs["7002"]["amount_cents"], 3210)
        # 赎回 raw 合计 86415+333315=419730 -> 4197.30 -> 4197 分，无余分
        red_total = reds["8001"]["amount_cents"] + reds["8002"]["amount_cents"]
        self.assertEqual(red_total, 4197)
        self.assertEqual(reds["8001"]["amount_cents"], 864)
        self.assertEqual(reds["8002"]["amount_cents"], 3333)

    # ---------- 场景三：出单中断与重办、重启 ----------
    def test_09_interrupt_and_replay(self):
        for no, sh in (("9001", 100), ("9002", 120), ("9003", 60)):
            service.submit_order(self.conn, no, "sub", sh)
        service.close_day(self.conn, self.day_id)
        self._pricing(thr="100")

        # 钩子在写入确认单后、提交前抛错 -> 整事务回滚
        def boom(*_a):
            raise RuntimeError("simulated crash during confirmation")

        with self.assertRaises(RuntimeError):
            service.confirm_day(self.conn, self.day_id, crash_hook=boom)

        # 中断后：状态仍 closed、无确认单（未生效）
        self.assertEqual(service.get_day(self.conn, self.day_id)["status"], "closed")
        self.assertEqual(service.list_confirmations(self.conn, self.day_id), [])

        # 模拟重启：重新打开连接后重办
        conn2 = self.reopen()
        result = service.confirm_day(conn2, self.day_id)
        self.assertFalse(result["replayed"])
        confirms = service.list_confirmations(conn2, self.day_id)
        self.assertEqual(len(confirms), 3)
        self.assertEqual(service.get_day(conn2, self.day_id)["status"], "confirmed")

        # 再办一次：已生效确认单照旧，不重复
        again = service.confirm_day(conn2, self.day_id)
        self.assertTrue(again["replayed"])
        self.assertEqual(len(service.list_confirmations(conn2, self.day_id)), 3)

    def test_10_seed_and_reopen_persistence(self):
        # 另开一个空库验证合成单据
        path = os.path.join(self.tmp.name, "seed.db")
        c = dbmod.connect(path)
        dbmod.init_db(c)
        self.assertTrue(service.seed_if_empty(c))
        self.assertFalse(service.seed_if_empty(c))   # 幂等
        days = service.list_days(c)
        self.assertEqual(len(days), 1)
        orders = service.list_orders(c, days[0]["day_id"])
        self.assertEqual(len(orders), len(service.SYNTHETIC))
        c.close()

    # ---------- 新规则：尾数并列三级排序（数值相同按受理先后）----------
    def test_11_tie_same_remainder_numeric_then_acceptance(self):
        # 净值 1.2345 = 12345 micro，尾 = (45*份额) % 100；
        # 份额 3/23/43 的尾数都为 35。
        # 三笔同尾数；单号数值：0009->9、0007->7、7->7。
        # 数值同为 7 的两笔："0007" 先受理（order_id 小），"7" 后受理。
        # 总 raw = 69*12345 = 851805 -> 总额 8518 分；
        # 舍尾合计 370+2839+5308 = 8517，余 1 分 -> 唯一补发名额归
        # 排序最前者：同数值 7 中受理更早的 "0007"。
        service.submit_order(self.conn, "0009", "sub", "3")    # 先受理
        service.submit_order(self.conn, "0007", "sub", "23")  # 第二受理
        service.submit_order(self.conn, "7", "sub", "43")     # 第三受理
        service.close_day(self.conn, self.day_id)
        self._pricing(adj="0", thr="999")

        result = service.confirm_day(self.conn, self.day_id)
        amap = {r["order_no"]: r for r in result["allocations"]}
        self.assertEqual(amap["0009"]["remainder"], 35)
        self.assertEqual(amap["0007"]["remainder"], 35)
        self.assertEqual(amap["7"]["remainder"], 35)
        # 单号数值升序：7 组在 9 前；数值相同按受理先后：0007 在 7 前
        self.assertEqual(amap["0007"]["amount_cents"], 2839 + 1)  # 2840
        self.assertEqual(amap["7"]["amount_cents"], 5308)
        self.assertEqual(amap["0009"]["amount_cents"], 370)
        self.assertEqual(sum(r["amount_cents"] for r in result["allocations"]),
                         8518)
        # 库内确认单与返回明细一致
        db_map = {c["order_no"]: c["amount_cents"]
                  for c in service.list_confirmations(self.conn, self.day_id)}
        self.assertEqual(db_map, {"0009": 370, "0007": 2840, "7": 5308})

    def test_12_streaming_engine_matches_pure_oracle(self):
        # 较大单量（含大量同尾数）：流式 SQL 引擎必须与 _allocate 纯参考
        # 实现的三级排序/分单结果逐笔一致。
        n_sub, n_red = 400, 160
        for i in range(n_sub):
            # 份额在 1..20 循环：尾数只有 20 种、每种大量并列
            service.submit_order(self.conn, f"{100000 + i:06d}", "sub", (i % 20) + 1)
        for i in range(n_red):
            service.submit_order(self.conn, f"{200000 + i:06d}", "red", (i % 17) + 1)
        service.close_day(self.conn, self.day_id)
        self._pricing(adj="0", thr="1000000000")   # 不触发摆动，统一净值=12345

        result = service.confirm_day(self.conn, self.day_id)
        self.assertEqual(result["final_nav"], 12345)

        orders = service.list_orders(self.conn, self.day_id)
        oracle = {}
        for kind in ("sub", "red"):
            kind_items = [o for o in orders if o["kind"] == kind]
            for r in service._allocate(kind_items, 12345):
                oracle[r["order_no"]] = r["amount_cents"]
        actual = {r["order_no"]: r["amount_cents"]
                  for r in result["allocations"]}
        self.assertEqual(actual, oracle)
        self.assertEqual(len(actual), n_sub + n_red)

        # 紧凑入口 + 结果视图的聚合数字与库内一致
        view = service.result_view(
            self.conn, service.get_day(self.conn, self.day_id))
        self.assertEqual(view["order_count"], n_sub + n_red)
        self.assertEqual(view["kinds"]["sub"]["orders"], n_sub)
        self.assertEqual(view["kinds"]["red"]["orders"], n_red)
        self.assertEqual(view["total_cents"],
                         sum(actual.values()))

    def test_13_issue_day_compact_replay_no_rewrite(self):
        for no, sh in (("9101", 100), ("9102", 120), ("9103", 60)):
            service.submit_order(self.conn, no, "sub", sh)
        service.close_day(self.conn, self.day_id)
        self._pricing(thr="100")

        first = service.issue_day(self.conn, self.day_id)
        self.assertFalse(first["replayed"])
        self.assertNotIn("allocations", first)          # 在线路径不物化明细
        self.assertEqual(first["final_nav"], 12345 + 12)
        self.assertEqual(first["kinds"]["sub"]["orders"], 3)

        rows_before = service.list_confirmations(self.conn, self.day_id)
        checksum_before = [(c["order_no"], c["amount_cents"], c["confirmed_at"])
                           for c in rows_before]
        again = service.issue_day(self.conn, self.day_id)
        self.assertTrue(again["replayed"])
        rows_after = service.list_confirmations(self.conn, self.day_id)
        checksum_after = [(c["order_no"], c["amount_cents"], c["confirmed_at"])
                          for c in rows_after]
        # 再办已出单日：不重写确认单（行内容与受理时间戳完全不变）
        self.assertEqual(checksum_after, checksum_before)
        self.assertEqual(len(rows_after), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
