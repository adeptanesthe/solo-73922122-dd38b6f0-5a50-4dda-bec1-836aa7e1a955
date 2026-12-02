"""HTTP 端到端测试：走 Flask 测试客户端，覆盖出单期间受理次日单与当日查询。

运行：python3 -I tests/test_web.py
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.web import create_app          # noqa: E402


class WebCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "web.db")
        # 种子合成单据落在固定日 2026-12-01；测试自身单号用 3xxx 避开冲突
        self.app = create_app(self.db_path)
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_flow_over_http(self):
        # 首页可渲染（种子数据已自动入库）
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("摆动定价", r.get_data(as_text=True))

        days = self.client.get("/api/days").get_json()
        d1 = next(d for d in days if d["day_date"] == "2026-12-01")
        self.assertEqual(d1["status"], "open")
        self.assertEqual(d1["summary"]["order_count"], 6)

        # JSON 录单
        r = self.client.post("/api/orders", json={"order_no": "3001", "kind": "sub", "shares": "100"})
        self.assertTrue(r.get_json()["ok"])
        # 同号同内容重送 -> 409? 不，幂等成功
        r = self.client.post("/api/orders", json={"order_no": "3001", "kind": "sub", "shares": "100"})
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertIn("重复报送", body["note"])
        # 同号改内容 -> 409 退回
        r = self.client.post("/api/orders", json={"order_no": "3001", "kind": "sub", "shares": "101"})
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.get_json()["rejected"])

        # 封单
        r = self.client.post(f"/api/days/{d1['day_id']}/close")
        self.assertTrue(r.get_json()["ok"])
        # 出单期间（closed）仍可受理：新单归次日，且当日单可查询
        r = self.client.post("/api/orders", json={"order_no": "3002", "kind": "red", "shares": "25"})
        self.assertTrue(r.get_json()["ok"])
        days = self.client.get("/api/days").get_json()
        d1n = next(d for d in days if d["day_date"] == "2026-12-01")
        d2 = next(d for d in days if d["day_date"] == "2026-12-02")
        self.assertEqual(d1n["status"], "closed")
        self.assertEqual(d2["status"], "open")
        # 3002 落在次日
        detail2 = self.client.get(f"/api/days/{d2['day_id']}").get_json()
        self.assertTrue(any(o["order_no"] == "3002" for o in detail2["summary"]["orders"]))
        # 当日（D1）留单查询不受影响
        detail1 = self.client.get(f"/api/days/{d1['day_id']}").get_json()
        self.assertGreaterEqual(detail1["summary"]["order_count"], 6)
        self.assertEqual(detail1["confirmations"], [])

        # 定价参数 + 出单
        r = self.client.post(f"/api/days/{d1['day_id']}/pricing",
                             json={"base_nav": "1.2345", "adjustment": "0.0012",
                                   "threshold": "50"})
        self.assertTrue(r.get_json()["ok"])
        r = self.client.post(f"/api/days/{d1['day_id']}/confirm")
        result = r.get_json()
        self.assertTrue(result["ok"])
        # 合成单据：申购 355、赎回 100，净申购 255 >= 50 -> 上调 1.2357
        self.assertEqual(result["final_nav"], 12357)
        self.assertEqual(result["direction"], "up")

        # 确认单同日一起可查，金额合计与逐单分配自洽
        detail1 = self.client.get(f"/api/days/{d1['day_id']}").get_json()
        self.assertEqual(detail1["status"], "confirmed")
        self.assertEqual(len(detail1["confirmations"]), detail1["summary"]["order_count"])
        for c in detail1["confirmations"]:
            self.assertEqual(c["final_nav"], 12357)

        # 已出单日再次确认：照旧不重复
        r = self.client.post(f"/api/days/{d1['day_id']}/confirm")
        self.assertTrue(r.get_json()["replayed"])
        detail1b = self.client.get(f"/api/days/{d1['day_id']}").get_json()
        self.assertEqual(len(detail1b["confirmations"]),
                         len(detail1["confirmations"]))

        # 次日页面仍可录单（出单期间受理能力持续）
        r = self.client.post("/api/orders", json={"order_no": "3003", "kind": "sub", "shares": "9"})
        self.assertTrue(r.get_json()["ok"])

        # 非法定价被拒（精度超 0.01 分 / 非正）
        r = self.client.post(f"/api/days/{d2['day_id']}/close")
        self.assertTrue(r.get_json()["ok"])
        r = self.client.post(f"/api/days/{d2['day_id']}/pricing",
                             json={"base_nav": "1.00005", "adjustment": "0.0001",
                                   "threshold": "10"})
        self.assertEqual(r.status_code, 409)
        r = self.client.post(f"/api/days/{d2['day_id']}/pricing",
                             json={"base_nav": "1.0000", "adjustment": "1.0000",
                                   "threshold": "10"})
        self.assertEqual(r.status_code, 409)  # 下调后非正

    def test_result_page_after_form_confirm(self):
        # 封单 + 定价（合成单净申购 255 >= 50 -> 上调 1.2357）
        days = self.client.get("/api/days").get_json()
        d1 = next(d for d in days if d["day_date"] == "2026-12-01")
        did = d1["day_id"]
        self.assertTrue(self.client.post(f"/api/days/{did}/close").get_json()["ok"])
        self.assertTrue(self.client.post(
            f"/api/days/{did}/pricing",
            json={"base_nav": "1.2345", "adjustment": "0.0012",
                  "threshold": "50"}).get_json()["ok"])

        # 工作日列表对 closed 日给出直接出单表单
        home = self.client.get("/").get_data(as_text=True)
        self.assertIn(f'action="/days/{did}/confirm"', home)

        # 表单出单：302 PRG 到独立结果页（不再直接落详情页）
        r = self.client.post(f"/days/{did}/confirm", follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertIn(f"/days/{did}/result", r.headers["Location"])

        page = self.client.get(f"/days/{did}/result")
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn("出单结果", text)
        self.assertIn("1.2357", text)          # 统一净值先展示
        self.assertIn("核对逐笔款", text)       # 可点开原日详情
        self.assertIn("已出单", text)

        # 原日详情含逐笔确认表与锚点
        detail = self.client.get(f"/days/{did}")
        dtext = detail.get_data(as_text=True)
        self.assertEqual(detail.status_code, 200)
        self.assertIn('id="confirmations"', dtext)
        self.assertIn("1001", dtext)           # 合成单号逐笔可见

        # 结果页对未出单日会跳回详情
        d2 = next(d for d in self.client.get("/api/days").get_json()
                  if d["day_date"] == "2026-12-02")
        r2 = self.client.get(f"/days/{d2['day_id']}/result",
                              follow_redirects=False)
        self.assertEqual(r2.status_code, 302)
        self.assertIn(f"/days/{d2['day_id']}", r2.headers["Location"])

    def test_html_forms_render(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        days = self.client.get("/api/days").get_json()
        r = self.client.get(f"/days/{days[0]['day_id']}")
        self.assertEqual(r.status_code, 200)
        # 表单提交后 PRG 重定向回首页
        r = self.client.post("/orders", data={"order_no": "3999", "kind": "sub",
                                               "shares": "10"}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)


if __name__ == "__main__":
    unittest.main(verbosity=2)
